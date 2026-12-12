"""HTTP API for the anonymised transcript excerpt service.

Endpoints (all bodies are JSON unless noted):

    POST   /sessions                                   -> 201 {id}
    POST   /sessions/{id}/chunks        (raw UTF-8 XML) -> {paragraphs, ...}
    GET    /sessions/{id}                               -> status
    GET    /sessions/{id}/paragraphs                    -> all paragraphs
    GET    /sessions/{id}/paragraphs/{n}                -> one paragraph
    POST   /sessions/{id}/paragraphs/{n}/select         {"version": v}
    POST   /sessions/{id}/paragraphs/{n}/deselect
    GET    /sessions/{id}/links                         -> relation list
    POST   /sessions/{id}/links/{rel}/disable
    POST   /sessions/{id}/links/{rel}/enable
    POST   /sessions/{id}/finish                        -> selected paragraphs
    POST   /sessions/{id}/annotations/chunks?from=k     -> annotation status
    POST   /sessions/{id}/annotations/finish            -> annotation status
    GET    /sessions/{id}/evaluation                    -> coreference pairs
    DELETE /sessions/{id}

The request body of ``/chunks`` is fed to the XML parser exactly as it
arrives, so chunk boundaries are irrelevant: one byte at a time, arbitrary
network chunks and a single whole-body request all produce identical state.
"""

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from coref import AnnotationError, AnnotationStateError  # noqa: E402
from transcript import (  # noqa: E402
    Session,
    SessionStateError,
    StaleVersionError,
    TranscriptError,
    UnknownParagraph,
)

MAX_HEADER = 64 * 1024
READ_SIZE = 64 * 1024
SESSION_TTL = float(os.environ.get("SESSION_TTL_SECONDS", "0") or 0)


class ApiError(Exception):
    def __init__(self, status, code, message, **extra):
        super().__init__(message)
        self.status = status
        self.code = code
        self.extra = extra

    def as_dict(self):
        data = {"code": self.code, "message": str(self)}
        data.update(self.extra)
        return data


# --------------------------------------------------------------------------
# Chunked request-body decoding
# --------------------------------------------------------------------------


class BodyReader:
    """Yields the request body as bytes, decoding chunked transfer encoding."""

    def __init__(self, handler):
        self.rfile = handler.rfile
        self.chunked = "chunked" in handler.headers.get("Transfer-Encoding", "").lower()
        length = handler.headers.get("Content-Length")
        if self.chunked:
            self.remaining = None
        elif length is not None:
            try:
                self.remaining = int(length)
            except ValueError:
                raise ApiError(400, "bad_content_length", "invalid Content-Length")
        else:
            # No framing information: treat the request as having no body
            # rather than blocking until the client closes the socket.
            self.remaining = 0

    def _read(self, size):
        data = self.rfile.read(size)
        if not data:
            raise ConnectionError("client closed the connection mid-body")
        return data

    def chunks(self):
        if self.chunked:
            yield from self._chunked()
        else:
            yield from self._length()

    def _length(self):
        while self.remaining > 0:
            data = self.rfile.read(min(READ_SIZE, self.remaining))
            if not data:
                # The client disappeared before sending everything it
                # promised; let the parser report the resulting truncation.
                return
            self.remaining -= len(data)
            yield data

    def _chunked(self):
        while True:
            line = self.rfile.readline(MAX_HEADER)
            if not line:
                raise ConnectionError("unexpected end of chunked body")
            line = line.strip().split(b";", 1)[0]
            try:
                size = int(line, 16)
            except ValueError:
                raise ApiError(400, "bad_chunk", "malformed chunk size")
            if size == 0:
                # Consume trailers.
                while True:
                    trailer = self.rfile.readline(MAX_HEADER)
                    if trailer in (b"\r\n", b"\n", b""):
                        return
            while size > 0:
                data = self._read(min(READ_SIZE, size))
                size -= len(data)
                yield data
            self.rfile.read(2)  # trailing CRLF


# --------------------------------------------------------------------------
# Session registry
# --------------------------------------------------------------------------


class Registry:
    def __init__(self):
        self.lock = threading.Lock()
        self.sessions = {}
        self.root = tempfile.mkdtemp(prefix="gsb-sessions-")
        self.last_gc = time.time()

    def create(self):
        sid = uuid.uuid4().hex
        path = os.path.join(self.root, sid + ".sqlite3")
        with self.lock:
            self.sessions[sid] = {
                "session": Session(sid, path),
                "path": path,
                "touched": time.time(),
            }
        return sid

    def get(self, sid):
        with self.lock:
            entry = self.sessions.get(sid)
        if entry is None:
            raise ApiError(404, "no_such_session", "unknown session %r" % sid)
        entry["touched"] = time.time()
        return entry["session"]

    def drop(self, sid):
        with self.lock:
            entry = self.sessions.pop(sid, None)
        if entry is None:
            raise ApiError(404, "no_such_session", "unknown session %r" % sid)
        entry["session"].close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(entry["path"] + suffix)
            except OSError:
                pass

    def gc(self):
        if SESSION_TTL <= 0:
            return
        now = time.time()
        if now - self.last_gc < 30:
            return
        with self.lock:
            self.last_gc = now
            stale = [k for k, v in self.sessions.items() if now - v["touched"] > SESSION_TTL]
        for sid in stale:
            try:
                self.drop(sid)
            except ApiError:
                pass

    def shutdown(self):
        with self.lock:
            entries = list(self.sessions.values())
            self.sessions.clear()
        for entry in entries:
            entry["session"].close()
        shutil.rmtree(self.root, ignore_errors=True)


REGISTRY = Registry()


# --------------------------------------------------------------------------
# Request handler
# --------------------------------------------------------------------------

PARA_RE = re.compile(r"^/sessions/([^/]+)/paragraphs/(\d+)$")
SELECT_RE = re.compile(r"^/sessions/([^/]+)/paragraphs/(\d+)/(select|deselect)$")
LINK_RE = re.compile(r"^/sessions/([^/]+)/links/([^/]+)/(enable|disable)$")
CHUNK_RE = re.compile(r"^/sessions/([^/]+)/chunks$")
ANNO_CHUNK_RE = re.compile(r"^/sessions/([^/]+)/annotations/chunks$")
ANNO_FINISH_RE = re.compile(r"^/sessions/([^/]+)/annotations/finish$")
EVAL_RE = re.compile(r"^/sessions/([^/]+)/evaluation$")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "gsb-transcript/1.0"

    # ------------------------------------------------------------------ util

    def log_message(self, fmt, *args):
        if os.environ.get("HTTP_LOG"):
            super().log_message(fmt, *args)

    def _send(self, status, payload, headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _error(self, status, code, message, **extra):
        self._send(status, {"error": {"code": code, "message": message, **extra}})

    def _json_body(self, required=False):
        if self._body_consumed:
            return self._json_payload
        self._body_consumed = True
        length = self.headers.get("Content-Length")
        if length is None:
            if required:
                raise ApiError(400, "missing_body", "request body required")
            return {}
        try:
            size = int(length)
        except ValueError:
            raise ApiError(400, "bad_content_length", "invalid Content-Length")
        if size == 0:
            if required:
                raise ApiError(400, "missing_body", "request body required")
            return {}
        if size > 1024 * 1024:
            raise ApiError(413, "body_too_large", "JSON body too large")
        raw = self.rfile.read(size)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(400, "bad_json", "invalid JSON body: %s" % exc)
        if not isinstance(data, dict):
            raise ApiError(400, "bad_json", "JSON body must be an object")
        self._json_payload = data
        return data

    # ---------------------------------------------------------------- routing

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_PUT(self):
        self._dispatch("PUT")

    def _dispatch(self, method):
        REGISTRY.gc()
        self._body_consumed = False
        self._json_payload = None
        path = urlparse(self.path).path
        try:
            self._route(method, path)
        except ApiError as exc:
            self._reject_body()
            self._error(exc.status, exc.code, str(exc), **exc.extra)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _reject_body(self):
        """Drain a request body that the handler did not consume.

        Responses are sent before draining, so a body that fails to arrive
        cannot hold the response back; the connection is simply closed if it
        is incomplete.
        """
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            self.close_connection = True
            return
        if self._body_consumed:
            return
        try:
            remaining = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.close_connection = True
            return
        if remaining <= 0:
            return
        if remaining > READ_SIZE * 16:
            # Not worth blocking on a large unread body.
            self.close_connection = True
            return
        while remaining > 0:
            data = self.rfile.read(min(READ_SIZE, remaining))
            if not data:
                self.close_connection = True
                return
            remaining -= len(data)

    def _route(self, method, path):
        if path == "/health" and method == "GET":
            return self._send(200, {"status": "ok"})

        if path == "/sessions":
            if method != "POST":
                raise ApiError(405, "method_not_allowed", "use POST")
            self._reject_body()
            sid = REGISTRY.create()
            return self._send(201, {"id": sid}, {"Location": "/sessions/" + sid})

        m = CHUNK_RE.match(path)
        if m and method == "POST":
            return self._ingest(m.group(1))

        m = ANNO_CHUNK_RE.match(path)
        if m and method == "POST":
            query = parse_qs(urlparse(self.path).query)
            resume_from = None
            if "from" in query:
                try:
                    resume_from = int(query["from"][0])
                except (ValueError, IndexError):
                    raise ApiError(
                        400, "bad_from", "'from' must be an integer paragraph number"
                    )
                if resume_from < 1:
                    raise ApiError(
                        400, "bad_from", "'from' must be a positive paragraph number"
                    )
            return self._ingest_annotations(m.group(1), resume_from)

        m = ANNO_FINISH_RE.match(path)
        if m and method == "POST":
            session = REGISTRY.get(m.group(1))
            self._reject_body()
            result = self._wrap(session.finish_annotations)
            return self._send(200, result)

        m = EVAL_RE.match(path)
        if m and method == "GET":
            session = REGISTRY.get(m.group(1))
            result = self._wrap(session.evaluation)
            return self._send(200, result)

        m = SELECT_RE.match(path)
        if m and method == "POST":
            sid, number, action = m.group(1), int(m.group(2)), m.group(3)
            session = REGISTRY.get(sid)
            if action == "select":
                body = self._json_body()
                version = body.get("version")
                if not isinstance(version, int) or isinstance(version, bool):
                    raise ApiError(400, "missing_version", "an integer version is required")
                row = self._wrap(lambda: session.select(number, version))
            else:
                body = self._json_body()
                version = body.get("version")
                if version is not None and (
                    not isinstance(version, int) or isinstance(version, bool)
                ):
                    raise ApiError(400, "bad_version", "version must be an integer")
                row = self._wrap(lambda: session.deselect(number, version))
            return self._send(200, {"paragraph": row})

        m = LINK_RE.match(path)
        if m and method == "POST":
            sid, relation, action = (
                m.group(1),
                unquote(m.group(2)),
                m.group(3),
            )
            session = REGISTRY.get(sid)
            self._reject_body()
            info, updated = self._wrap(
                lambda: session.set_link_active(relation, action == "enable")
            )
            return self._send(200, {"link": info, "reversioned": updated})

        m = PARA_RE.match(path)
        if m and method == "GET":
            session = REGISTRY.get(m.group(1))
            row = self._wrap(lambda: session.get_paragraph(int(m.group(2))))
            return self._send(200, {"paragraph": row})

        if path.endswith("/paragraphs") and method == "GET":
            sid = path[len("/sessions/") : -len("/paragraphs")]
            session = REGISTRY.get(unquote(sid))
            return self._send(200, {"paragraphs": session.list_paragraphs()})

        if path.endswith("/links") and method == "GET":
            sid = path[len("/sessions/") : -len("/links")]
            session = REGISTRY.get(unquote(sid))
            return self._send(200, {"links": session.links()})

        if path.endswith("/finish") and method == "POST":
            sid = path[len("/sessions/") : -len("/finish")]
            session = REGISTRY.get(unquote(sid))
            self._reject_body()
            result = self._wrap(session.finish)
            return self._send(200, result)

        SESSION_RE = r"^/sessions/([^/]+)$"
        m = re.match(SESSION_RE, path)
        if m:
            sid = unquote(m.group(1))
            if method == "GET":
                session = REGISTRY.get(sid)
                return self._send(200, session.status())
            if method == "DELETE":
                self._reject_body()
                REGISTRY.drop(sid)
                return self._send(200, {"deleted": True, "id": sid})

        raise ApiError(404, "not_found", "no such endpoint: %s %s" % (method, path))

    # ---------------------------------------------------------------- ingest

    def _ingest(self, sid):
        session = REGISTRY.get(sid)
        self._body_consumed = True
        reader = BodyReader(self)
        try:
            summary = session.feed_stream(reader.chunks())
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
            raise ApiError(400, "aborted_body", "request body was interrupted")
        except ConnectionError as exc:
            raise ApiError(400, "aborted_body", str(exc))
        except TranscriptError as exc:
            # Malformed/truncated XML makes the excerpt invalid; report it
            # immediately rather than only when /finish is called.
            return self._send(
                getattr(exc, "status", 400), {"error": exc.as_dict()}
            )
        except ApiError:
            raise
        except SessionStateError as exc:
            raise ApiError(409, "invalid_state", str(exc))
        return self._send(200, summary)

    def _ingest_annotations(self, sid, resume_from):
        session = REGISTRY.get(sid)
        self._body_consumed = True
        reader = BodyReader(self)
        try:
            summary = session.feed_annotations_stream(reader.chunks(), resume_from)
        except AnnotationError as exc:
            # A broken/mismatched annotation stream is reported with the
            # paragraph from which the arrays must be re-uploaded.
            return self._send(exc.status, {"error": exc.as_dict()})
        except AnnotationStateError as exc:
            return self._send(exc.status, {"error": exc.as_dict()})
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
            raise ApiError(400, "aborted_body", "request body was interrupted")
        except ConnectionError as exc:
            raise ApiError(400, "aborted_body", str(exc))
        return self._send(200, summary)

    # ------------------------------------------------------------ error glue

    def _wrap(self, fn):
        try:
            return fn()
        except UnknownParagraph as exc:
            raise ApiError(404, "no_such_paragraph", "unknown paragraph %s" % exc.args[0])
        except StaleVersionError as exc:
            raise ApiError(
                exc.status,
                exc.code,
                str(exc),
                paragraph=exc.number,
                current_version=exc.current,
            )
        except AnnotationError as exc:
            raise ApiError(
                exc.status, exc.code, str(exc), resume_from=exc.resume_from, **exc.extra
            )
        except AnnotationStateError as exc:
            raise ApiError(exc.status, exc.code, str(exc), **exc.extra)
        except SessionStateError as exc:
            raise ApiError(exc.status, exc.code, str(exc))
        except TranscriptError as exc:
            raise ApiError(getattr(exc, "status", 422), exc.code, str(exc))
        except KeyError as exc:
            raise ApiError(404, "not_found", "unknown item %s" % (exc.args[0],))


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "0.0.0.0")
    server = Server((host, port), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        REGISTRY.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
