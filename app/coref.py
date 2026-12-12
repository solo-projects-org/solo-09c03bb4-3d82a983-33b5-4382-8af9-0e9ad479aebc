"""Coreference evaluation of the model transcript against human annotations.

The annotator uploads a UTF-8 JSON document shaped like ``[[1, 2, 1], []]``:
one inner array per paragraph, listing a person id for every ``<persName>``
of that paragraph in document order.  The same person keeps the same id
throughout the transcript.  The two streams -- model XML and annotation
JSON -- may be interleaved and chunked arbitrarily; a paragraph joins the
evaluation as soon as both its ``<p>`` and its inner array have closed.

Every unordered pair of mention sites (across paragraphs too) is classified
by whether the model and the human agree on it being one person:

* same pseudonym, different human ids  -> false merge (误并)
* different pseudonyms, same human id  -> missed merge (漏并)

The model side of a mention is the union-find component of its ref under
the currently active ``<link>`` relations, so adding or toggling a link is
reflected the next time the counts are read -- nothing is cached per link
configuration.

Pair counts are derived from a ``(ref, human id) -> count`` cell map whose
size is bounded by the number of people, so resident memory stays
independent of the paragraph count and of how far apart the two streams
are; the mention rows themselves live in the session's SQLite store.
"""


class AnnotationError(Exception):
    """A broken annotation stream.

    The client re-uploads the arrays starting at ``resume_from`` (1-based;
    re-uploading from paragraph 1, i.e. from the beginning, is always
    allowed).  Statistics from that paragraph onward have already been
    revoked when this error is reported.
    """

    status = 400

    def __init__(self, message, resume_from, code="invalid_annotation", **extra):
        super().__init__(message)
        self.code = code
        self.resume_from = resume_from
        self.extra = extra

    def as_dict(self):
        data = {
            "code": self.code,
            "message": str(self),
            "resume_from": self.resume_from,
        }
        data.update(self.extra)
        return data


class AnnotationStateError(Exception):
    """The annotation route cannot proceed in its current state."""

    status = 409

    def __init__(self, message, code, **extra):
        super().__init__(message)
        self.code = code
        self.extra = extra

    def as_dict(self):
        data = {"code": self.code, "message": str(self)}
        data.update(self.extra)
        return data


class EvaluationVoidError(AnnotationStateError):
    """The transcript is broken, so the whole evaluation is void."""

    def __init__(self, transcript_error):
        if hasattr(transcript_error, "as_dict"):
            detail = transcript_error.as_dict()
        else:  # pragma: no cover - defensive
            detail = {"message": str(transcript_error)}
        super().__init__(
            "the transcript is invalid, so the coreference evaluation is void",
            "evaluation_void",
            transcript_error=detail,
        )


class _SyntaxError(Exception):
    """Internal: the annotation document is not well-formed JSON."""


_WS = frozenset((0x20, 0x09, 0x0A, 0x0D))


class AnnotationParser:
    """Incremental byte parser for ``[[int, ...], ...]`` documents.

    The grammar is fixed: an array of paragraph arrays, each holding integer
    person ids, with optional JSON whitespace and one optional UTF-8 BOM.
    Any other byte is a structural error.  ``on_array`` fires as each inner
    array closes and ``on_complete`` when the top-level array closes; both
    callbacks may raise, which aborts the feed.  Because the parser is a
    pure byte-level state machine, any chunking of the input -- including
    one byte at a time -- produces exactly the same callbacks as a single
    whole-document feed.
    """

    def __init__(self, on_array, on_complete):
        self.on_array = on_array
        self.on_complete = on_complete
        self.state = "bom0"
        self.current = None      # ids of the paragraph array being parsed
        self.token = None        # bytes of the number being parsed
        self.complete = False

    def feed(self, data):
        step = self._step
        for byte in data:
            step(byte)

    # ------------------------------------------------------------- internals

    def _step(self, byte):
        while True:
            state = self.state
            if state == "bom0":
                if byte == 0xEF:
                    self.state = "bom1"
                    return
                self.state = "start"
                continue
            if state == "bom1":
                if byte == 0xBB:
                    self.state = "bom2"
                    return
                raise _SyntaxError("invalid byte order mark")
            if state == "bom2":
                if byte == 0xBF:
                    self.state = "start"
                    return
                raise _SyntaxError("invalid byte order mark")
            if state == "start":
                if byte in _WS:
                    return
                if byte == 0x5B:  # [
                    self.state = "top"
                    return
                raise _SyntaxError("expected '[' to start the annotation document")
            if state == "top":
                if byte in _WS:
                    return
                if byte == 0x5D:  # ]
                    self._close_document()
                    return
                if byte == 0x5B:
                    self.current = []
                    self.state = "first"
                    return
                raise _SyntaxError("expected a paragraph array or ']'")
            if state == "top_more":
                if byte in _WS:
                    return
                if byte == 0x5B:
                    self.current = []
                    self.state = "first"
                    return
                raise _SyntaxError("expected a paragraph array")
            if state == "first":
                if byte in _WS:
                    return
                if byte == 0x5D:
                    self._close_array()
                    return
                self._start_number(byte)
                return
            if state == "next":
                if byte in _WS:
                    return
                self._start_number(byte)
                return
            if state == "num":
                if 0x30 <= byte <= 0x39:
                    self.token.append(byte)
                    return
                self._end_number()
                self.state = "after_num"
                continue  # reprocess the delimiter
            if state == "after_num":
                if byte in _WS:
                    return
                if byte == 0x2C:  # ,
                    self.state = "next"
                    return
                if byte == 0x5D:
                    self._close_array()
                    return
                raise _SyntaxError("expected ',' or ']' after a person id")
            if state == "after_array":
                if byte in _WS:
                    return
                if byte == 0x2C:
                    self.state = "top_more"
                    return
                if byte == 0x5D:
                    self._close_document()
                    return
                raise _SyntaxError("expected ',' or ']' after a paragraph array")
            if state == "done":
                if byte in _WS:
                    return
                raise _SyntaxError("content after the annotation document")
            raise AssertionError("unknown parser state %r" % (state,))

    def _start_number(self, byte):
        if byte == 0x2D or 0x30 <= byte <= 0x39:  # '-' or a digit
            self.token = bytearray((byte,))
            self.state = "num"
            return
        raise _SyntaxError("expected an integer person id")

    def _end_number(self):
        try:
            value = int(bytes(self.token))
        except ValueError:
            raise _SyntaxError("invalid integer person id")
        self.token = None
        self.current.append(value)

    def _close_array(self):
        ids = self.current
        self.current = None
        self.state = "after_array"
        self.on_array(ids)

    def _close_document(self):
        self.state = "done"
        self.complete = True
        self.on_complete()


class CorefEvaluator:
    """Per-session coreference evaluation state.

    All mutating methods are called with ``session.lock`` held (or take it
    themselves); annotation byte feeds are serialised by
    ``session.anno_feed_lock`` so concurrent uploads cannot interleave
    inside the parser.
    """

    def __init__(self, session):
        self.session = session
        self.cells = {}          # (ref, human id) -> evaluated mention count
        self.anno_count = 0      # paragraph arrays accepted so far
        self.married = 0         # evaluated paragraphs (always a prefix)
        self.state = "open"      # open | complete | error
        self.error = None
        self.accepted = 0        # arrays accepted by the current feed call
        self.parser = self._new_parser()

    # ------------------------------------------------------------- plumbing

    def _new_parser(self):
        return AnnotationParser(self._accept_array, self._document_closed)

    def _status(self):
        data = {
            "state": self.state,
            "paragraphs": self.anno_count,
            "evaluated": self.married,
        }
        if self.state == "error" and self.error is not None:
            data["error"] = self.error.as_dict()
        return data

    # ------------------------------------------------------------- ingestion

    def feed_stream(self, chunks, resume_from=None):
        """Consume annotation bytes from an iterable of byte strings.

        With ``resume_from`` the current document is discarded from that
        paragraph onward and the bytes are read as a fresh document whose
        first array belongs to paragraph ``resume_from``.
        """
        session = self.session
        with session.anno_feed_lock:
            with session.lock:
                self._begin(resume_from)
                parser = self.parser
                self.accepted = 0
            try:
                for chunk in chunks:
                    if not chunk:
                        continue
                    parser.feed(chunk)
            except _SyntaxError as exc:
                with session.lock:
                    err = AnnotationError(
                        "invalid annotation document: %s" % exc,
                        resume_from=self.anno_count + 1,
                        code="invalid_annotation",
                    )
                    self._poison(err)
                    raise err
            except AnnotationError as exc:
                with session.lock:
                    self._poison(exc)
                raise
            with session.lock:
                return {
                    "session": session.id,
                    "accepted": self.accepted,
                    "annotations": self._status(),
                }

    def _begin(self, resume_from):
        # session.lock held
        if self.session.state == "error":
            raise EvaluationVoidError(self.session.error)
        if resume_from is not None:
            self._restart(resume_from)
        elif self.state == "error":
            raise AnnotationStateError(
                "the annotation stream is broken; re-upload the arrays "
                "starting at paragraph %s (?from=%s)"
                % (self.error.resume_from, self.error.resume_from),
                "annotation_restart_required",
                resume_from=self.error.resume_from,
            )
        elif self.state == "complete":
            raise AnnotationStateError(
                "the annotation document is already complete; re-upload "
                "with ?from= to replace arrays",
                "annotation_complete",
                resume_from=self.anno_count + 1,
            )

    def _restart(self, resume_from):
        # session.lock held
        if not 1 <= resume_from <= self.anno_count + 1:
            raise AnnotationError(
                "cannot resume from paragraph %s: %s paragraph arrays are "
                "stored, so the resume point must be between 1 and %s"
                % (resume_from, self.anno_count, self.anno_count + 1),
                resume_from=self.anno_count + 1,
                code="bad_resume",
            )
        self._rollback(resume_from)
        self.state = "open"
        self.error = None
        self.parser = self._new_parser()

    def _poison(self, err):
        # session.lock held
        self._rollback(err.resume_from)
        self.state = "error"
        self.error = err
        self.parser = self._new_parser()

    def _rollback(self, paragraph):
        """Discard arrays >= *paragraph* and undo their statistics."""
        # session.lock held
        if paragraph > self.anno_count:
            return
        store = self.session.store
        if paragraph <= self.married:
            store.unmarry_from(paragraph, self.cells)
            self.married = paragraph - 1
        store.delete_anno_from(paragraph)
        self.anno_count = paragraph - 1

    # ---------------------------------------------------- parser callbacks

    def _accept_array(self, ids):
        with self.session.lock:
            session = self.session
            k = self.anno_count + 1
            if session.state == "finalized" and k > session.paragraph_count:
                raise AnnotationError(
                    "paragraph %s: the transcript has only %s paragraphs"
                    % (k, session.paragraph_count),
                    resume_from=k,
                    code="annotation_mismatch",
                    paragraph=k,
                    expected=session.paragraph_count,
                    got=k,
                )
            session.store.add_anno(k, ids)
            self.anno_count = k
            self.accepted += 1
            if k <= session.paragraph_count:
                self._marry(k)

    def _document_closed(self):
        with self.session.lock:
            self.state = "complete"
            if self.session.state == "finalized":
                err = self._final_count_error()
                if err is not None:
                    raise err

    # --------------------------------------------------------- xml hooks

    def on_xml_paragraph(self, number):
        # Called with session.lock held when an XML paragraph closes.
        if self.state == "error" or number > self.anno_count:
            return
        try:
            self._marry(number)
        except AnnotationError as err:
            # The transcript itself is fine; only the annotation route is
            # poisoned, so the XML feed must not fail.
            self._poison(err)

    def on_xml_finish(self):
        with self.session.lock:
            if self.state == "error":
                return
            err = self._final_count_error()
            if err is not None:
                self._poison(err)

    def _final_count_error(self):
        # session.lock held; the transcript is finalized.
        total = self.session.paragraph_count
        if self.anno_count > total:
            return AnnotationError(
                "the annotation lists %s paragraphs but the transcript has %s"
                % (self.anno_count, total),
                resume_from=total + 1,
                code="annotation_mismatch",
                paragraph=total + 1,
                expected=total,
                got=self.anno_count,
            )
        if self.state == "complete" and self.anno_count < total:
            return AnnotationError(
                "the annotation stops at paragraph %s but the transcript "
                "has %s paragraphs" % (self.anno_count, total),
                resume_from=self.anno_count + 1,
                code="annotation_mismatch",
                paragraph=self.anno_count + 1,
                expected=total,
                got=self.anno_count,
            )
        return None

    # ------------------------------------------------------------- marrying

    def _marry(self, paragraph):
        # session.lock held; both sides of the paragraph have closed.
        if paragraph <= self.married:
            return  # defensive: paragraphs marry exactly once
        store = self.session.store
        refs = store.paragraph_refs(paragraph)
        ids = store.get_anno(paragraph)
        if len(refs) != len(ids):
            raise AnnotationError(
                "paragraph %s: the transcript has %s mentions but the "
                "annotation lists %s" % (paragraph, len(refs), len(ids)),
                resume_from=paragraph,
                code="annotation_mismatch",
                paragraph=paragraph,
                expected=len(refs),
                got=len(ids),
            )
        store.add_eval_mentions(paragraph, refs, ids)
        for ref, human in zip(refs, ids):
            key = (ref, human)
            self.cells[key] = self.cells.get(key, 0) + 1
        self.married = paragraph

    # -------------------------------------------------------------- finish

    def finish(self):
        """Declare the annotation upload complete."""
        session = self.session
        with session.anno_feed_lock:
            with session.lock:
                if session.state == "error":
                    raise EvaluationVoidError(session.error)
                if self.state == "error":
                    raise self.error
                if self.state == "complete":
                    return {"session": session.id, "annotations": self._status()}
                err = AnnotationError(
                    "the annotation stream ended before the document was "
                    "complete; re-upload the arrays starting at paragraph %s"
                    % (self.anno_count + 1,),
                    resume_from=self.anno_count + 1,
                    code="truncated_annotation",
                )
                self._poison(err)
                raise err

    # -------------------------------------------------------------- results

    def results(self):
        session = self.session
        with session.lock:
            if session.state == "error":
                raise EvaluationVoidError(session.error)
            false_merges, missed_merges, fm_example, mm_example = self._pair_stats()
            final = session.state == "finalized" and self.state == "complete"
            return {
                "session": session.id,
                "state": "final" if final else "partial",
                "xml": {
                    "state": session.state,
                    "paragraphs": session.paragraph_count,
                },
                "annotations": self._status(),
                "false_merges": {"pairs": false_merges, "example": fm_example},
                "missed_merges": {"pairs": missed_merges, "example": mm_example},
            }

    def _pair_stats(self):
        # session.lock held
        graph = self.session.graph
        by_component = {}   # union-find root -> {human id: [count, a ref]}
        by_human = {}       # human id -> {union-find root: [count, a ref]}
        for (ref, human), count in self.cells.items():
            root = graph.component(ref)
            slot = by_component.setdefault(root, {}).setdefault(human, [0, ref])
            slot[0] += count
            slot = by_human.setdefault(human, {}).setdefault(root, [0, ref])
            slot[0] += count

        false_merges = 0
        fm_example = None
        for humans in by_component.values():
            total = sum(count for count, _ in humans.values())
            false_merges += total * (total - 1) // 2
            false_merges -= sum(
                count * (count - 1) // 2 for count, _ in humans.values()
            )
            if fm_example is None and len(humans) > 1:
                entries = sorted(humans.items())
                human_a, (_, ref_a) = entries[0]
                human_b, (_, ref_b) = entries[1]
                fm_example = self._example(ref_a, human_a, ref_b, human_b)

        missed_merges = 0
        mm_example = None
        for human, components in by_human.items():
            total = sum(count for count, _ in components.values())
            missed_merges += total * (total - 1) // 2
            missed_merges -= sum(
                count * (count - 1) // 2 for count, _ in components.values()
            )
            if mm_example is None and len(components) > 1:
                entries = sorted(components.items())
                _, (_, ref_a) = entries[0]
                _, (_, ref_b) = entries[1]
                mm_example = self._example(ref_a, human, ref_b, human)
        return false_merges, missed_merges, fm_example, mm_example

    def _example(self, ref_a, human_a, ref_b, human_b):
        store = self.session.store
        first = store.first_mention(ref_a, human_a)
        second = store.first_mention(ref_b, human_b)
        if first is None or second is None:  # pragma: no cover - defensive
            return None
        return {
            "first": {"paragraph": first[0], "mention": first[1]},
            "second": {"paragraph": second[0], "mention": second[1]},
        }
