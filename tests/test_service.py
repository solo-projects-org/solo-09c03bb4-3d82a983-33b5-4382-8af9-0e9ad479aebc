"""End-to-end tests for the transcript excerpt service (stdlib only).

Run with:  python3 -m unittest discover -s tests -v
"""

import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

from transcript import (  # noqa: E402
    MalformedXMLError,
    Session,
    SessionStateError,
    StaleVersionError,
    TranscriptError,
    TruncatedXMLError,
    UnknownParagraph,
)
from coref import (  # noqa: E402
    AnnotationError,
    AnnotationStateError,
    EvaluationVoidError,
)


def make_session():
    return Session("test", os.path.join(tempfile.mkdtemp(), "session.db"))


def feed_all(chunk_size, data, session=None):
    session = session or make_session()
    for i in range(0, len(data), chunk_size):
        session.feed(data[i : i + chunk_size])
    return session


BASIC = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    "<transcript>\n"
    '<p>记者：<persName ref="#lin">老林</persName>，您好。</p>\n'
    '<p><persName ref="#lin2">林师傅</persName>点了点头。</p>\n'
    '<p>另一位是<persName ref="#zhao">赵老师</persName>。</p>\n'
    '<link xml:id="L1" target="#lin #lin2"/>\n'
    '<p>后来<persName ref="#lin">老林</persName>又提起<persName ref="#zhao">赵老师</persName>。</p>\n'
    "</transcript>\n"
)

# Refs are ranked by first appearance: #lin=1, #lin2=2, #zhao=3.  When the
# late <link> merges #lin and #lin2 they share 人物1; #zhao keeps the alias it
# was given (人物3) so that unrelated paragraphs are never re-versioned.
EXPECTED_WHOLE = [
    "记者：人物1，您好。",
    "人物1点了点头。",
    "另一位是人物3。",
    "后来人物1又提起人物3。",
]


class StreamingEquivalenceTests(unittest.TestCase):
    def test_chunk_sizes_match_whole_block(self):
        whole = feed_all(len(BASIC), BASIC.encode())
        reference = [p["text"] for p in whole.list_paragraphs()]
        self.assertEqual(reference, EXPECTED_WHOLE)
        for size in (1, 2, 3, 5, 7, 13, 64, 1000):
            with self.subTest(size=size):
                session = make_session()
                for i in range(0, len(BASIC.encode()), size):
                    session.feed(BASIC.encode()[i : i + size])
                self.assertEqual(
                    [p["text"] for p in session.list_paragraphs()], reference
                )

    def test_byte_at_a_time_with_multibyte_split(self):
        data = "<doc><p>老林和林师傅</p></doc>".encode()
        session = make_session()
        for byte in data:
            session.feed(bytes([byte]))
        self.assertEqual(
            [p["text"] for p in session.list_paragraphs()], ["老林和林师傅"]
        )

    def test_partial_chunk_does_not_expose_paragraph(self):
        session = make_session()
        data = "<doc><p>完</p><p>未完".encode()
        session.feed(data)
        self.assertEqual(len(session.list_paragraphs()), 1)
        self.assertEqual(session.list_paragraphs()[0]["text"], "完")


class AliasTests(unittest.TestCase):
    def test_late_link_renames_only_paragraphs_whose_alias_moved(self):
        session = feed_all(len(BASIC), BASIC.encode())
        # #lin already had the earliest alias, so its paragraphs keep their
        # text and version; #lin2 moved from 人物2 to 人物1 and is re-versioned.
        self.assertEqual(session.get_paragraph(1)["version"], 1)
        self.assertEqual(session.get_paragraph(1)["text"], "记者：人物1，您好。")
        self.assertEqual(session.get_paragraph(2)["version"], 2)
        self.assertEqual(session.get_paragraph(2)["text"], "人物1点了点头。")
        # Paragraphs that never mention #lin2 are untouched.
        self.assertEqual(session.get_paragraph(3)["version"], 1)

    def test_selection_withdrawn_only_for_reversioned_paragraph(self):
        session = feed_all(len(BASIC), BASIC.encode())
        session.select(1, 1)
        session.select(2, 2)
        result = session.finish()
        self.assertEqual(
            result["texts"], ["记者：人物1，您好。", "人物1点了点头。"]
        )
        self.assertEqual([p["number"] for p in result["paragraphs"]], [1, 2])
        # Toggling the relation changes paragraph 2 only.
        session = feed_all(len(BASIC), BASIC.encode())
        session.select(1, 1)
        session.select(2, 2)
        session.set_link_active("L1", False)
        self.assertEqual(session.get_paragraph(1)["selected"], True)
        self.assertEqual(session.get_paragraph(2)["selected"], False)
        self.assertEqual(
            [p["number"] for p in session.finish()["paragraphs"]], [1]
        )

    def test_old_version_invalid_after_change_even_if_alias_restored(self):
        session = feed_all(len(BASIC), BASIC.encode())
        old = session.get_paragraph(2)["version"]
        session.set_link_active("L1", False)
        session.set_link_active("L1", True)
        new = session.get_paragraph(2)["version"]
        self.assertGreater(new, old)
        with self.assertRaises(StaleVersionError):
            session.select(2, old)
        session.select(2, new)
        self.assertEqual(len(session.finish()["paragraphs"]), 1)

    def test_disabling_relation_separates_aliases(self):
        session = feed_all(len(BASIC), BASIC.encode())
        session.set_link_active("L1", False)
        self.assertEqual(session.get_paragraph(2)["text"], "人物2点了点头。")
        self.assertEqual(session.get_paragraph(4)["text"], "后来人物1又提起人物3。")
        session.set_link_active("L1", True)
        self.assertEqual(session.get_paragraph(2)["text"], "人物1点了点头。")

    def test_transitive_components_share_earliest_alias(self):
        xml = (
            "<doc>"
            '<p><persName ref="#a">A</persName></p>'
            '<p><persName ref="#b">B</persName></p>'
            '<p><persName ref="#c">C</persName></p>'
            '<link xml:id="x" target="#b #c"/>'
            '<link xml:id="y" target="#a #c"/>'
            "</doc>"
        )
        session = feed_all(3, xml.encode())
        self.assertEqual(
            [p["text"] for p in session.list_paragraphs()],
            ["人物1", "人物1", "人物1"],
        )
        session.set_link_active("y", False)
        self.assertEqual(session.get_paragraph(1)["text"], "人物1")
        self.assertEqual(session.get_paragraph(2)["text"], "人物2")
        self.assertEqual(session.get_paragraph(3)["text"], "人物2")

    def test_aliases_numbered_by_first_appearance_not_by_link(self):
        xml = (
            "<doc>"
            '<link xml:id="L" target="#late #early"/>'
            '<p><persName ref="#early">x</persName></p>'
            '<p><persName ref="#late">y</persName></p>'
            "</doc>"
        )
        session = feed_all(4, xml.encode())
        self.assertEqual(session.get_paragraph(1)["text"], "人物1")
        self.assertEqual(session.get_paragraph(2)["text"], "人物1")


class SelectionTests(unittest.TestCase):
    def test_deselect(self):
        session = feed_all(4, BASIC.encode())
        session.select(1, 1)
        session.deselect(1)
        self.assertEqual(session.finish()["paragraphs"], [])

    def test_unknown_paragraph(self):
        session = feed_all(4, BASIC.encode())
        with self.assertRaises(UnknownParagraph):
            session.get_paragraph(99)
        with self.assertRaises(UnknownParagraph):
            session.select(99, 1)

    def test_finish_is_idempotent_and_closes_input(self):
        session = feed_all(4, BASIC.encode())
        session.select(1, 1)
        first = session.finish()
        self.assertEqual(first, session.finish())
        with self.assertRaises(SessionStateError):
            session.feed(b"<p>x</p>")

    def test_finish_orders_by_paragraph_number(self):
        session = feed_all(4, BASIC.encode())
        session.select(4, 1)
        session.select(1, 1)
        session.select(3, 1)
        self.assertEqual(
            [p["number"] for p in session.finish()["paragraphs"]], [1, 3, 4]
        )


class ErrorTests(unittest.TestCase):
    def _assert_error(self, xml, chunk_size=1, cls=TranscriptError):
        session = make_session()
        data = xml.encode()
        with self.assertRaises(cls):
            for i in range(0, len(data), chunk_size):
                session.feed(data[i : i + chunk_size])
        return session

    def test_malformed_xml(self):
        session = self._assert_error("<doc><p>a</p><q/></doc>", cls=MalformedXMLError)
        self.assertEqual(session.status()["state"], "error")

    def test_truncated_xml_at_finish(self):
        session = make_session()
        session.feed(b"<doc><p>a</p>")
        with self.assertRaises(TruncatedXMLError):
            session.finish()

    def test_empty_document_is_truncated(self):
        session = make_session()
        with self.assertRaises(TruncatedXMLError):
            session.finish()

    def test_error_voids_excerpt(self):
        session = make_session()
        session.feed(b"<doc><p>a</p>")
        session.select(1, 1)
        with self.assertRaises(TranscriptError):
            session.feed(b"<p>b</p><oops/></doc>")
        with self.assertRaises(TranscriptError):
            session.finish()

    def test_disallowed_markup_inside_paragraph(self):
        self._assert_error(
            '<doc><p><persName ref="#a"><b>x</b></persName></p></doc>',
            cls=MalformedXMLError,
        )
        self._assert_error("<doc><p>a<b>c</b></p></doc>", cls=MalformedXMLError)

    def test_link_requires_id_and_target(self):
        self._assert_error('<doc><link target="#a #b"/></doc>', cls=MalformedXMLError)
        self._assert_error('<doc><link xml:id="L"/></doc>', cls=MalformedXMLError)

    def test_duplicate_relation_id(self):
        self._assert_error(
            '<doc><link xml:id="L" target="#a #b"/>'
            '<link xml:id="L" target="#a #c"/></doc>',
            cls=MalformedXMLError,
        )

    def test_persname_requires_ref(self):
        self._assert_error("<doc><p><persName>x</persName></p></doc>",
                           cls=MalformedXMLError)


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        cls.port = sock.getsockname()[1]
        sock.close()
        cls.proc = subprocess.Popen(
            [sys.executable, "-m", "app.server"],
            cwd=ROOT,
            env=dict(os.environ, PORT=str(cls.port), HOST="127.0.0.1"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                status, _ = cls.request("GET", "/health")
                if status == 200:
                    return
            except OSError:
                time.sleep(0.05)
        cls.proc.terminate()
        raise RuntimeError("server did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)

    @classmethod
    def request(cls, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=30)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            raw = resp.read()
            try:
                payload = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                payload = raw
            return resp.status, payload
        finally:
            conn.close()

    def new_session(self):
        status, payload = self.request("POST", "/sessions")
        self.assertEqual(status, 201)
        return payload["id"]

    def test_full_flow(self):
        sid = self.new_session()
        status, payload = self.request(
            "POST", "/sessions/%s/chunks" % sid, BASIC.encode(),
            {"Content-Type": "application/xml"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["paragraphs"]), 4)

        status, payload = self.request("GET", "/sessions/%s/paragraphs/1" % sid)
        self.assertEqual(status, 200)
        version = payload["paragraph"]["version"]
        self.assertEqual(version, 1)

        status, payload = self.request(
            "POST", "/sessions/%s/paragraphs/1/select" % sid,
            json.dumps({"version": version}).encode(),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)

        status, payload = self.request("POST", "/sessions/%s/finish" % sid)
        self.assertEqual(status, 200)
        self.assertEqual(payload["texts"], ["记者：人物1，您好。"])

    def test_chunked_transfer_and_bytewise_equivalence(self):
        results = []
        for mode in ("whole", "chunked", "bytes"):
            sid = self.new_session()
            data = BASIC.encode()
            if mode == "whole":
                status, _ = self.request("POST", "/sessions/%s/chunks" % sid, data)
            elif mode == "chunked":
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
                conn.putrequest("POST", "/sessions/%s/chunks" % sid)
                conn.putheader("Transfer-Encoding", "chunked")
                conn.endheaders()
                for i in range(0, len(data), 5):
                    part = data[i : i + 5]
                    conn.send(b"%x\r\n" % len(part) + part + b"\r\n")
                conn.send(b"0\r\n\r\n")
                resp = conn.getresponse()
                status = resp.status
                resp.read()
                conn.close()
            else:
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
                conn.putrequest("POST", "/sessions/%s/chunks" % sid)
                conn.putheader("Content-Length", str(len(data)))
                conn.endheaders()
                for i in range(len(data)):
                    conn.send(data[i : i + 1])
                    time.sleep(0.0005)
                resp = conn.getresponse()
                status = resp.status
                resp.read()
                conn.close()
            self.assertEqual(status, 200)
            status, payload = self.request("GET", "/sessions/%s/paragraphs" % sid)
            results.append([p["text"] for p in payload["paragraphs"]])
        self.assertEqual(results[0], EXPECTED_WHOLE)
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0], results[2])

    def test_stale_version_conflict(self):
        sid = self.new_session()
        self.request("POST", "/sessions/%s/chunks" % sid, BASIC.encode())
        status, payload = self.request(
            "POST", "/sessions/%s/links/L1/disable" % sid
        )
        self.assertEqual(status, 200)
        # Disabling the relation moves #lin2 back to 人物2, bumping the
        # version of every paragraph that mentions it.
        status, payload = self.request(
            "POST", "/sessions/%s/paragraphs/2/select" % sid,
            json.dumps({"version": 1}).encode(),
        )
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "stale_version")
        status, payload = self.request(
            "GET", "/sessions/%s/paragraphs/2" % sid
        )
        current = payload["paragraph"]["version"]
        status, payload = self.request(
            "POST", "/sessions/%s/paragraphs/2/select" % sid,
            json.dumps({"version": current}).encode(),
        )
        self.assertEqual(status, 200)

    def test_unknown_session_and_endpoint(self):
        status, payload = self.request("GET", "/sessions/nope")
        self.assertEqual(status, 404)
        status, payload = self.request("GET", "/nothing")
        self.assertEqual(status, 404)

    def test_xml_error_reported(self):
        sid = self.new_session()
        status, payload = self.request(
            "POST", "/sessions/%s/chunks" % sid, b"<doc><p>a</p>"
        )
        self.assertEqual(status, 200)
        status, payload = self.request("POST", "/sessions/%s/finish" % sid)
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "truncated_xml")


# --------------------------------------------------------------------------
# Coreference evaluation
# --------------------------------------------------------------------------

# Four paragraphs, three refs, no relations: 甲=#a, 乙=#b, 丙=#c.
COREF_XML = (
    "<doc>"
    '<p><persName ref="#a">甲</persName></p>'
    '<p><persName ref="#b">乙</persName></p>'
    '<p><persName ref="#a">甲</persName>和<persName ref="#b">乙</persName>。</p>'
    '<p><persName ref="#c">丙</persName>。</p>'
    "</doc>"
)
# The human says #a and #b are the same person (1), #c is another (2).
COREF_ANNO = json.dumps([[1], [1], [1, 2], [2]]).encode()

# Same transcript plus a relation merging #a and #b.
COREF_LINK_XML = (
    "<doc>"
    '<p><persName ref="#a">甲</persName></p>'
    '<p><persName ref="#b">乙</persName></p>'
    '<link xml:id="L1" target="#a #b"/>'
    '<p><persName ref="#a">甲</persName>和<persName ref="#b">乙</persName>。</p>'
    '<p><persName ref="#c">丙</persName>。</p>'
    "</doc>"
)

# BASIC (see above) annotated so that 老林/林师傅 share person 1.
BASIC_ANNO = json.dumps([[1], [1], [2], [1, 2]]).encode()


def feed_pair(xml, anno, xml_size=None, anno_size=None):
    """Feed both streams in chunks of the given sizes, returning the session."""
    session = make_session()
    xml = xml.encode() if isinstance(xml, str) else xml
    xs = xml_size or len(xml) or 1
    for i in range(0, len(xml), xs):
        session.feed(xml[i : i + xs])
    ys = anno_size or len(anno) or 1
    for i in range(0, len(anno), ys):
        session.feed_annotations(anno[i : i + ys])
    return session


def evaluation_of(session):
    result = session.evaluation()
    result.pop("session")
    return result


class CorefTests(unittest.TestCase):
    def test_pair_counts_and_examples(self):
        session = feed_pair(COREF_XML, COREF_ANNO)
        result = session.evaluation()
        # 误并: only 乙's two sites (p2#b->1, p3#b->2) share a pseudonym
        # across human ids.
        self.assertEqual(result["false_merges"]["pairs"], 1)
        self.assertEqual(
            result["false_merges"]["example"],
            {
                "first": {"paragraph": 2, "mention": 1},
                "second": {"paragraph": 3, "mention": 2},
            },
        )
        # 漏并: human 1 spans {#a,#b} (2 pairs) and human 2 spans {#b,#c}
        # (1 pair).
        self.assertEqual(result["missed_merges"]["pairs"], 3)
        self.assertEqual(
            result["missed_merges"]["example"],
            {
                "first": {"paragraph": 1, "mention": 1},
                "second": {"paragraph": 2, "mention": 1},
            },
        )
        self.assertEqual(result["state"], "partial")
        session.finish()
        self.assertEqual(session.evaluation()["state"], "final")

    def test_chunking_and_interleaving_are_irrelevant(self):
        reference = evaluation_of(feed_pair(COREF_LINK_XML, COREF_ANNO))
        for xml_size, anno_size in ((1, 1), (3, 5), (7, 2), (4096, 4096)):
            with self.subTest(xml_size=xml_size, anno_size=anno_size):
                got = evaluation_of(
                    feed_pair(COREF_LINK_XML, COREF_ANNO, xml_size, anno_size)
                )
                self.assertEqual(got, reference)
        # Annotation completely first, XML afterwards.
        session = make_session()
        session.feed_annotations(COREF_ANNO)
        session.feed(COREF_LINK_XML.encode())
        self.assertEqual(evaluation_of(session), reference)
        # Strictly alternating single bytes.
        xml = COREF_LINK_XML.encode()
        session = make_session()
        for i in range(max(len(xml), len(COREF_ANNO))):
            if i < len(xml):
                session.feed(xml[i : i + 1])
            if i < len(COREF_ANNO):
                session.feed_annotations(COREF_ANNO[i : i + 1])
        self.assertEqual(evaluation_of(session), reference)

    def test_link_toggle_updates_pairs(self):
        session = feed_pair(COREF_LINK_XML, COREF_ANNO)
        result = session.evaluation()
        self.assertEqual(
            (result["false_merges"]["pairs"], result["missed_merges"]["pairs"]),
            (3, 1),
        )
        session.set_link_active("L1", False)
        result = session.evaluation()
        self.assertEqual(
            (result["false_merges"]["pairs"], result["missed_merges"]["pairs"]),
            (1, 3),
        )
        session.set_link_active("L1", True)
        result = session.evaluation()
        self.assertEqual(
            (result["false_merges"]["pairs"], result["missed_merges"]["pairs"]),
            (3, 1),
        )

    def test_mismatch_rolls_back_and_resume_restores(self):
        session = feed_pair(COREF_LINK_XML, b"")
        with self.assertRaises(AnnotationError) as ctx:
            session.feed_annotations(b"[[1],[1],[1]]")
        err = ctx.exception
        self.assertEqual(err.code, "annotation_mismatch")
        self.assertEqual(err.resume_from, 3)
        # Statistics from paragraph 3 on were revoked; 1-2 stay evaluated.
        result = session.evaluation()
        self.assertEqual(result["annotations"]["state"], "error")
        self.assertEqual(result["annotations"]["evaluated"], 2)
        self.assertEqual(result["annotations"]["error"]["resume_from"], 3)
        # Continuing without a resume point is rejected.
        with self.assertRaises(AnnotationStateError) as ctx:
            session.feed_annotations(b"[[1,2],[2]]")
        self.assertEqual(ctx.exception.code, "annotation_restart_required")
        # Re-upload from the reported paragraph; the tail is recomputed.
        session.feed_annotations(b"[[1,2],[2]]", resume_from=3)
        result = session.evaluation()
        self.assertEqual(result["annotations"]["state"], "complete")
        self.assertEqual(
            (result["false_merges"]["pairs"], result["missed_merges"]["pairs"]),
            (3, 1),
        )

    def test_extra_arrays_rejected_once_transcript_is_final(self):
        session = feed_pair(COREF_LINK_XML, b"")
        session.finish()
        with self.assertRaises(AnnotationError) as ctx:
            session.feed_annotations(b"[[1],[1],[1,2],[2],[3]]")
        self.assertEqual(ctx.exception.code, "annotation_mismatch")
        self.assertEqual(ctx.exception.resume_from, 5)
        # Re-uploading an empty tail from paragraph 5 completes the document.
        session.feed_annotations(b"[]", resume_from=5)
        self.assertEqual(session.evaluation()["state"], "final")

    def test_short_annotation_detected_when_transcript_finishes(self):
        session = make_session()
        session.feed_annotations(b"[[1],[1]]")
        session.feed(COREF_LINK_XML.encode())
        session.finish()
        result = session.evaluation()
        self.assertEqual(result["annotations"]["state"], "error")
        self.assertEqual(result["annotations"]["error"]["resume_from"], 3)
        session.feed_annotations(b"[[1,2],[2]]", resume_from=3)
        self.assertEqual(session.evaluation()["state"], "final")

    def test_truncated_annotation(self):
        session = feed_pair(COREF_LINK_XML, b"")
        session.feed_annotations(b"[[1],[1")
        with self.assertRaises(AnnotationError) as ctx:
            session.finish_annotations()
        self.assertEqual(ctx.exception.code, "truncated_annotation")
        self.assertEqual(ctx.exception.resume_from, 2)
        session.feed_annotations(b"[[1],[1,2],[2]]", resume_from=2)
        self.assertEqual(
            session.finish_annotations()["annotations"]["state"], "complete"
        )

    def test_bad_resume_point_is_rejected_without_poisoning(self):
        session = make_session()
        session.feed_annotations(b"[[1],[2]")
        with self.assertRaises(AnnotationError) as ctx:
            session.feed_annotations(b"[]", resume_from=9)
        self.assertEqual(ctx.exception.code, "bad_resume")
        # The stream is untouched: the document can simply continue.
        session.feed_annotations(b",[3]]")
        self.assertEqual(session.coref.anno_count, 3)
        self.assertEqual(session.coref.state, "complete")

    def test_invalid_annotation_documents(self):
        cases = [
            (b"[1,2]", 1),
            (b'[["a"]]', 1),
            (b"[[1],]", 2),
            (b"[[1]]x", 2),
            (b"[[1]]]", 2),
        ]
        for bad, resume_from in cases:
            with self.subTest(bad=bad):
                session = make_session()
                with self.assertRaises(AnnotationError) as ctx:
                    session.feed_annotations(bad)
                self.assertEqual(ctx.exception.code, "invalid_annotation")
                self.assertEqual(ctx.exception.resume_from, resume_from)

    def test_xml_error_voids_evaluation(self):
        session = make_session()
        session.feed_annotations(COREF_ANNO)
        with self.assertRaises(TranscriptError):
            session.feed(b"<doc><p>x</p><oops/></doc>")
        with self.assertRaises(EvaluationVoidError):
            session.evaluation()
        with self.assertRaises(EvaluationVoidError):
            session.feed_annotations(b"[]")
        with self.assertRaises(EvaluationVoidError):
            session.finish_annotations()

    def test_reupload_after_finish(self):
        session = feed_pair(COREF_LINK_XML, COREF_ANNO)
        session.finish()
        self.assertEqual(session.evaluation()["state"], "final")
        # A corrected annotation replaces the old one from paragraph 1.
        session.feed_annotations(
            json.dumps([[1], [2], [1, 2], [2]]).encode(), resume_from=1
        )
        result = session.evaluation()
        self.assertEqual(result["state"], "final")
        self.assertEqual(
            (result["false_merges"]["pairs"], result["missed_merges"]["pairs"]),
            (4, 2),
        )

    def test_empty_paragraphs_and_empty_document(self):
        session = make_session()
        session.feed(
            b'<doc><p>no one here</p>'
            b'<p><persName ref="#a">x</persName></p></doc>'
        )
        session.feed_annotations(b"[[], [1]]")
        session.finish()
        result = session.evaluation()
        self.assertEqual(result["state"], "final")
        self.assertEqual(result["false_merges"]["pairs"], 0)
        self.assertIsNone(result["false_merges"]["example"])
        self.assertEqual(result["missed_merges"]["pairs"], 0)
        # An empty transcript matches an empty annotation document.
        session = make_session()
        session.feed(b"<doc></doc>")
        session.feed_annotations(b"[]")
        session.finish()
        self.assertEqual(session.evaluation()["state"], "final")


class HttpCorefTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        cls.port = sock.getsockname()[1]
        sock.close()
        cls.proc = subprocess.Popen(
            [sys.executable, "-m", "app.server"],
            cwd=ROOT,
            env=dict(os.environ, PORT=str(cls.port), HOST="127.0.0.1"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                status, _ = cls.request("GET", "/health")
                if status == 200:
                    return
            except OSError:
                time.sleep(0.05)
        cls.proc.terminate()
        raise RuntimeError("server did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)

    @classmethod
    def request(cls, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=30)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            raw = resp.read()
            try:
                payload = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                payload = raw
            return resp.status, payload
        finally:
            conn.close()

    def new_session(self):
        status, payload = self.request("POST", "/sessions")
        self.assertEqual(status, 201)
        return payload["id"]

    def post_annotations(self, sid, data, resume_from=None, chunk_size=None):
        path = "/sessions/%s/annotations/chunks" % sid
        if resume_from is not None:
            path += "?from=%d" % resume_from
        if chunk_size is None:
            return self.request("POST", path, data)
        status = payload = None
        for i in range(0, len(data), chunk_size):
            status, payload = self.request("POST", path, data[i : i + chunk_size])
        return status, payload

    def evaluation(self, sid):
        status, payload = self.request("GET", "/sessions/%s/evaluation" % sid)
        self.assertEqual(status, 200)
        payload.pop("session")
        return payload

    def test_coref_flow(self):
        sid = self.new_session()
        status, _ = self.request(
            "POST", "/sessions/%s/chunks" % sid, COREF_XML.encode()
        )
        self.assertEqual(status, 200)
        status, payload = self.post_annotations(sid, COREF_ANNO)
        self.assertEqual(status, 200)
        self.assertEqual(payload["annotations"]["state"], "complete")
        result = self.evaluation(sid)
        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["false_merges"]["pairs"], 1)
        self.assertEqual(result["missed_merges"]["pairs"], 3)
        self.assertEqual(
            result["false_merges"]["example"],
            {
                "first": {"paragraph": 2, "mention": 1},
                "second": {"paragraph": 3, "mention": 2},
            },
        )
        status, _ = self.request("POST", "/sessions/%s/finish" % sid)
        self.assertEqual(status, 200)
        self.assertEqual(self.evaluation(sid)["state"], "final")

    def test_annotation_bytewise_equivalence(self):
        reference = None
        for mode in ("whole", "bytes", "chunked"):
            sid = self.new_session()
            self.request("POST", "/sessions/%s/chunks" % sid, COREF_XML.encode())
            if mode == "whole":
                status, _ = self.post_annotations(sid, COREF_ANNO)
            elif mode == "bytes":
                status, _ = self.post_annotations(sid, COREF_ANNO, chunk_size=1)
            else:
                conn = http.client.HTTPConnection(
                    "127.0.0.1", self.port, timeout=30
                )
                conn.putrequest("POST", "/sessions/%s/annotations/chunks" % sid)
                conn.putheader("Transfer-Encoding", "chunked")
                conn.endheaders()
                for i in range(0, len(COREF_ANNO), 3):
                    part = COREF_ANNO[i : i + 3]
                    conn.send(b"%x\r\n" % len(part) + part + b"\r\n")
                conn.send(b"0\r\n\r\n")
                resp = conn.getresponse()
                status = resp.status
                resp.read()
                conn.close()
            self.assertEqual(status, 200)
            result = self.evaluation(sid)
            if reference is None:
                reference = result
            else:
                self.assertEqual(result, reference)

    def test_mismatch_and_resume_over_http(self):
        sid = self.new_session()
        self.request("POST", "/sessions/%s/chunks" % sid, COREF_XML.encode())
        status, payload = self.post_annotations(sid, b"[[1],[1],[1]]")
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "annotation_mismatch")
        self.assertEqual(payload["error"]["resume_from"], 3)
        # Continuing without ?from= is a conflict.
        status, payload = self.post_annotations(sid, b"[[1,2],[2]]")
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "annotation_restart_required")
        status, payload = self.post_annotations(sid, b"[[1,2],[2]]", resume_from=3)
        self.assertEqual(status, 200)
        self.assertEqual(payload["annotations"]["state"], "complete")
        result = self.evaluation(sid)
        self.assertEqual(result["missed_merges"]["pairs"], 3)

    def test_truncated_annotation_over_http(self):
        sid = self.new_session()
        self.request("POST", "/sessions/%s/chunks" % sid, COREF_XML.encode())
        status, _ = self.post_annotations(sid, b"[[1],")
        self.assertEqual(status, 200)
        status, payload = self.request(
            "POST", "/sessions/%s/annotations/finish" % sid
        )
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "truncated_annotation")
        self.assertEqual(payload["error"]["resume_from"], 2)

    def test_link_toggle_updates_evaluation_over_http(self):
        sid = self.new_session()
        self.request("POST", "/sessions/%s/chunks" % sid, BASIC.encode())
        self.post_annotations(sid, BASIC_ANNO)
        result = self.evaluation(sid)
        self.assertEqual(
            (result["false_merges"]["pairs"], result["missed_merges"]["pairs"]),
            (0, 0),
        )
        status, _ = self.request("POST", "/sessions/%s/links/L1/disable" % sid)
        self.assertEqual(status, 200)
        result = self.evaluation(sid)
        self.assertEqual(
            (result["false_merges"]["pairs"], result["missed_merges"]["pairs"]),
            (0, 2),
        )
        self.assertEqual(
            result["missed_merges"]["example"],
            {
                "first": {"paragraph": 1, "mention": 1},
                "second": {"paragraph": 2, "mention": 1},
            },
        )
        self.request("POST", "/sessions/%s/links/L1/enable" % sid)
        result = self.evaluation(sid)
        self.assertEqual(result["missed_merges"]["pairs"], 0)

    def test_xml_error_voids_evaluation_over_http(self):
        sid = self.new_session()
        status, _ = self.request(
            "POST", "/sessions/%s/chunks" % sid, b"<doc><p>a</p><oops/></doc>"
        )
        self.assertEqual(status, 400)
        status, payload = self.request("GET", "/sessions/%s/evaluation" % sid)
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "evaluation_void")


if __name__ == "__main__":
    unittest.main()