"""Incremental transcript ingest and excerpt selection.

A :class:`Session` receives a UTF-8 XML transcript in arbitrary byte chunks.
Every ``<p>`` is anonymised and stored as soon as it closes; editors can then
read it by number, select it (pinned to the version they saw), toggle
``<link>`` relations, and finally collect the selected paragraphs in document
order.

Parsing is done with expat fed raw bytes, so a chunk may end anywhere --
including in the middle of a multi-byte UTF-8 sequence -- and produces exactly
the same result as a single-shot parse.  Because pyexpat defers the last
complete construct of a partial parse, each chunk is split at the last safe
lexical boundary and an empty comment is appended after the complete prefix to
flush pending events; see :mod:`xmlstream`.
"""

import threading
import xml.parsers.expat as expat

from aliases import AliasGraph
from coref import CorefEvaluator
from store import ParagraphStore, render_tokens
from xmlstream import BoundaryScanner


class TranscriptError(Exception):
    """Base class for errors that make the current excerpt invalid."""

    status = 400
    code = "transcript_error"

    def as_dict(self):
        return {"code": self.code, "message": str(self)}


class MalformedXMLError(TranscriptError):
    code = "malformed_xml"

    def __init__(self, message, line=None, column=None, expat_code=None):
        super().__init__(message)
        self.line = line
        self.column = column
        self.expat_code = expat_code

    def as_dict(self):
        data = super().as_dict()
        if self.line is not None:
            data["line"] = self.line
        if self.column is not None:
            data["column"] = self.column
        return data


class TruncatedXMLError(MalformedXMLError):
    code = "truncated_xml"


class SessionStateError(Exception):
    status = 409
    code = "invalid_state"

    def __init__(self, message):
        super().__init__(message)

    def as_dict(self):
        return {"code": self.code, "message": str(self)}


class UnknownParagraph(KeyError):
    pass


class StaleVersionError(Exception):
    status = 409
    code = "stale_version"

    def __init__(self, number, current):
        super().__init__(
            "paragraph %s has moved to version %s; reselect it" % (number, current)
        )
        self.number = number
        self.current = current

    def as_dict(self):
        return {
            "code": self.code,
            "message": str(self),
            "paragraph": self.number,
            "current_version": self.current,
        }


SAMPLE_LIMIT = 200


class _TagError(Exception):
    """Internal: structurally invalid XML document."""

    def __init__(self, message):
        super().__init__(message)


def _normalise_ref(value, what="ref"):
    if value is None:
        raise _TagError("missing %s attribute" % what)
    value = value.strip()
    if not value:
        raise _TagError("empty %s attribute" % what)
    return value[1:] if value.startswith("#") else value


def _normalise_refs(target):
    if target is None:
        raise _TagError("link is missing its target attribute")
    refs = []
    for token in target.split():
        ref = token.strip()
        if ref.startswith("#"):
            ref = ref[1:]
        if not ref:
            raise _TagError("link target contains an empty reference")
        if ref not in refs:
            refs.append(ref)
    if not refs:
        raise _TagError("link target is empty")
    return refs


class Session:
    """One streaming ingest session."""

    def __init__(self, session_id, db_path):
        self.id = session_id
        self.store = ParagraphStore(db_path)
        self.graph = AliasGraph()
        # Serialises chunk ingest; the inner lock guards shared state and the
        # SQLite connection and is only held for bounded parsing slices.
        self.feed_lock = threading.Lock()
        self.lock = threading.RLock()
        self.state = "open"
        self.error = None
        self.paragraph_count = 0
        self._touched = []
        self._created = 0
        self._alias_changes = 0
        self._alias_sample = []
        self._scanner = BoundaryScanner()
        self._pending = b""
        # Coreference evaluation against the human annotation stream; the
        # annotation route has its own feed lock so the two streams can be
        # interleaved freely.
        self.anno_feed_lock = threading.Lock()
        self.coref = CorefEvaluator(self)
        self._create_parser()

    # ------------------------------------------------------------------ setup

    def _create_parser(self):
        parser = expat.ParserCreate()
        parser.buffer_text = False
        parser.StartElementHandler = self._start_element
        parser.EndElementHandler = self._end_element
        parser.CharacterDataHandler = self._characters
        self.parser = parser
        self.stack = []
        self.root_started = False
        self.root_closed = False
        self.buf = []
        self.para_refs = []
        self.person_open = False
        self.cur_link = None

    def close(self):
        try:
            self.parser.Parse(b"", True)
        except Exception:
            pass
        self.store.close()

    # -------------------------------------------------------------- XML events

    def _fail(self, message):
        raise _TagError(message)

    def _start_element(self, name, attrs):
        depth = len(self.stack)
        if depth == 0:
            if self.root_started:
                self._fail("multiple root elements")
            self.root_started = True
        elif depth == 1:
            if name == "p":
                self._begin_paragraph()
            elif name == "link":
                self._begin_link(attrs)
            else:
                self._fail("unexpected element <%s> under the root" % name)
        elif depth == 2:
            top = self.stack[-1]
            if top == "p":
                if name != "persName":
                    self._fail(
                        "paragraphs may contain only text and <persName>, found <%s>"
                        % name
                    )
                if self.person_open:
                    self._fail("nested <persName>")
                raw = attrs.get("ref")
                ref = _normalise_ref(raw)
                self.graph.note_ref(ref)
                self.buf.append(("r", ref))
                self.para_refs.append(ref)
                self.person_open = True
            elif top == "link":
                self._fail("<link> must be empty")
            else:
                self._fail("unexpected element <%s>" % name)
        else:
            self._fail("unexpected element <%s>" % name)
        self.stack.append(name)

    def _end_element(self, name):
        if not self.stack:
            self._fail("unexpected closing tag </%s>" % name)
        expected = self.stack.pop()
        if expected != name:
            self._fail("mismatched </%s>" % name)
        depth = len(self.stack)
        if depth == 1 and expected == "p":
            self._close_paragraph()
        elif depth == 1 and expected == "link":
            self._close_link()
        elif depth == 0:
            self.root_closed = True
        elif depth == 2 and expected == "persName":
            self.person_open = False

    def _characters(self, data):
        if not data:
            return
        depth = len(self.stack)
        if depth == 0:
            # Only whitespace is tolerated after the root element; expat
            # already rejects other trailing content.
            if data.strip():
                self._fail("text after the document element")
        elif depth == 1:
            if data.strip():
                self._fail("text is not allowed directly under the root")
        elif depth == 2:
            top = self.stack[-1]
            if top == "p":
                self.buf.append(("t", data))
            elif top == "link":
                if data.strip():
                    self._fail("<link> must not contain text")
        # depth >= 3: the surface form inside <persName> is discarded.

    def _begin_paragraph(self):
        self.buf = []
        self.para_refs = []
        self.person_open = False

    def _begin_link(self, attrs):
        relation_id = attrs.get("xml:id") or attrs.get("id")
        if relation_id is None or not relation_id.strip():
            self._fail("<link> is missing its xml:id")
        relation_id = relation_id.strip()
        if self.graph.has_edge(relation_id):
            self._fail("duplicate relation id %r" % relation_id)
        refs = _normalise_refs(attrs.get("target"))
        self.cur_link = (relation_id, refs)

    def _close_link(self):
        relation_id, refs = self.cur_link
        self.cur_link = None
        self.graph.add_edge(relation_id, refs)
        self._apply_aliases()

    def _compress(self, pieces):
        tokens = []
        pending = []
        for kind, value in pieces:
            if kind == "t":
                pending.append(value)
            else:
                if pending:
                    tokens.append(["t", "".join(pending)])
                    pending = []
                tokens.append(["r", value])
        if pending:
            tokens.append(["t", "".join(pending)])
        return tokens

    def _close_paragraph(self):
        tokens = self._compress(self.buf)
        refs = list(self.para_refs)
        self.buf = []
        self.para_refs = []
        self.person_open = False
        # note_ref() already assigned an alias to every new reference, so the
        # paragraph can be versioned immediately.  No other paragraph can be
        # affected: discovering a later ref never makes an earlier one's
        # alias move.
        text = render_tokens(tokens, self.graph.aliases)
        self.paragraph_count += 1
        number = self.paragraph_count
        self.store.add_paragraph(number, tokens, text, set(refs))
        # If the annotation for this paragraph already closed, the paragraph
        # joins the coreference evaluation right away.
        self.coref.on_xml_paragraph(number)
        # Keep the per-request summary bounded: memory must not grow with the
        # number of paragraphs even if a whole transcript arrives in one chunk.
        if len(self._touched) < SAMPLE_LIMIT:
            self._touched.append(number)
        self._created += 1

    def _apply_aliases(self):
        changed = self.graph.recompute()
        if not changed:
            return 0
        updated, sample = self.store.apply_alias_changes(
            changed, self.graph.aliases
        )
        self._alias_changes += updated
        if len(self._alias_sample) < SAMPLE_LIMIT:
            room = SAMPLE_LIMIT - len(self._alias_sample)
            self._alias_sample.extend(sample[:room])
        return updated

    # -------------------------------------------------------------- ingesting

    def _record_parse_error(self, exc, finalizing=False):
        if isinstance(exc, expat.ExpatError):
            code = getattr(exc, "code", None)
            truncated_codes = set()
            for name in (
                "XML_ERROR_UNCLOSED_TOKEN",
                "XML_ERROR_PARTIAL_CHAR",
                "XML_ERROR_NO_ELEMENTS",
                "XML_ERROR_UNCLOSED_CDATA_SECTION",
            ):
                value = getattr(expat.errors, name, None)
                if value is not None:
                    truncated_codes.add(expat.errors.codes.get(value, value))
            truncated = code in truncated_codes
            if finalizing and not self.root_closed:
                # The document ended before its root element did.
                truncated = True
            if self.root_closed:
                truncated = False
            cls = TruncatedXMLError if truncated else MalformedXMLError
            err = cls(
                str(exc),
                line=getattr(exc, "lineno", None),
                column=(getattr(exc, "offset", 0) or 0) + 1,
                expat_code=code,
            )
        elif isinstance(exc, _TagError):
            err = MalformedXMLError(str(exc))
        elif isinstance(exc, TranscriptError):
            err = exc
        else:  # pragma: no cover - defensive
            err = MalformedXMLError(str(exc))
        self.state = "error"
        self.error = err
        # An invalid transcript invalidates any excerpt decisions.
        self.store.clear_selections()
        self.buf = []
        self.para_refs = []

    def feed_stream(self, chunks):
        """Consume an iterable of byte strings.

        The iterable is consumed lazily, so a request body can be forwarded
        without buffering it.  Returns a summary of the paragraphs that were
        created or re-versioned by this call.  Raises :class:`TranscriptError`
        when the XML is broken.
        """
        with self.feed_lock:
            with self.lock:
                if self.state == "error":
                    raise self.error
                if self.state == "finalized":
                    raise SessionStateError("session is already finalized")
                self._touched = []
                self._created = 0
                self._alias_changes = 0
                self._alias_sample = []
            try:
                for chunk in chunks:
                    if not chunk:
                        continue
                    with self.lock:
                        if self.state != "open":
                            raise SessionStateError(
                                "session is no longer accepting input"
                            )
                        self._parse_chunk(chunk)
            except (SessionStateError, TranscriptError):
                raise
            except Exception as exc:  # normalise every parser failure
                with self.lock:
                    self._record_parse_error(exc)
                raise self.error
            with self.lock:
                return self._summary()

    # ------------------------------------------------------------- chunk glue

    _FLUSH = b"<!---->"

    def _parse_chunk(self, chunk):
        data = self._pending + chunk
        self._pending = b""
        prefix, tail = self._scanner.split(data)
        if prefix:
            self.parser.Parse(prefix, False)
            # Force expat to release the construct that ends this prefix; it
            # would otherwise stay buffered until the next Parse() call.
            self.parser.Parse(self._FLUSH, False)
        if tail:
            self._pending = tail
        # If the chunk ends inside a multi-byte UTF-8 character, expat keeps
        # the partial character buffered itself -- nothing to do here.

    def feed(self, data):
        return self.feed_stream([data])

    def finish(self):
        """Finish the document and return the selected paragraphs in order."""
        with self.feed_lock:
            with self.lock:
                if self.state == "error":
                    raise self.error
                if self.state == "finalized":
                    return self._excerpt()
                try:
                    if self._pending:
                        # An unfinished construct at EOF is a truncated
                        # document; hand it to expat so it reports the error.
                        pending, self._pending = self._pending, b""
                        self.parser.Parse(pending, False)
                    self.parser.Parse(b"", True)
                except Exception as exc:
                    self._record_parse_error(exc, finalizing=True)
                    raise self.error
                self.state = "finalized"
                # The paragraph count is final now: check it against the
                # annotation side of the coreference evaluation.
                self.coref.on_xml_finish()
                return self._excerpt()

    # ------------------------------------------------------------- selections

    def _ensure_open(self):
        if self.state == "error":
            raise self.error
        if self.state == "finalized":
            raise SessionStateError("session is already finalized")

    def get_paragraph(self, number):
        with self.lock:
            row = self.store.get(number)
            if row is None:
                raise UnknownParagraph(number)
            return row

    def list_paragraphs(self):
        with self.lock:
            return self.store.list_all()

    def select(self, number, version):
        with self.lock:
            self._ensure_open()
            if version is None:
                raise ValueError("a paragraph version is required")
            row = self.store.get(number)
            if row is None:
                raise UnknownParagraph(number)
            if version != row["version"]:
                raise StaleVersionError(number, row["version"])
            return self.store.select(number)

    def deselect(self, number, version=None):
        with self.lock:
            self._ensure_open()
            row = self.store.get(number)
            if row is None:
                raise UnknownParagraph(number)
            if version is not None and version != row["version"]:
                raise StaleVersionError(number, row["version"])
            return self.store.deselect(number)

    # ------------------------------------------------------------------ links

    def links(self):
        with self.lock:
            return self.graph.links()

    def set_link_active(self, relation_id, active):
        with self.lock:
            self._ensure_open()
            if not self.graph.has_edge(relation_id):
                raise KeyError(relation_id)
            if self.graph.is_active(relation_id) == bool(active):
                return self.graph.link_info(relation_id), 0
            self.graph.set_active(relation_id, bool(active))
            updated = self._apply_aliases()
            return self.graph.link_info(relation_id), updated

    # ---------------------------------------------------------- coreference

    def feed_annotations_stream(self, chunks, resume_from=None):
        """Consume annotation JSON bytes (see :mod:`coref`).

        *chunks* is any iterable of byte strings; *resume_from* restarts the
        annotation document at that paragraph, discarding everything from
        that paragraph onward.
        """
        return self.coref.feed_stream(chunks, resume_from)

    def feed_annotations(self, data, resume_from=None):
        return self.feed_annotations_stream([data], resume_from)

    def finish_annotations(self):
        """Declare the annotation upload complete (detects truncation)."""
        return self.coref.finish()

    def evaluation(self):
        """Current coreference pair counts, examples and finality state."""
        return self.coref.results()

    # --------------------------------------------------------------- reporting

    def _summary(self):
        rows = [self.store.get(n) for n in self._touched]
        return {
            "session": self.id,
            "state": self.state,
            "paragraphs": [r for r in rows if r is not None],
            "created": self._created,
            "alias_changes": self._alias_changes,
            "reversioned": self._alias_sample,
            "links": self.graph.links(),
        }

    def _excerpt(self):
        return {
            "session": self.id,
            "paragraphs": self.store.selected(),
            "texts": [row["text"] for row in self.store.selected()],
        }

    def status(self):
        with self.lock:
            data = {
                "id": self.id,
                "state": self.state,
                "paragraph_count": self.paragraph_count,
            }
            if self.error is not None:
                data["error"] = self.error.as_dict()
            return data
