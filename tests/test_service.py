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


if __name__ == "__main__":
    unittest.main()
