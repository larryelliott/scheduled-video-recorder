"""A tiny stand-in for the PHP server, implementing the agent API in docs/API.md (used by the tests)."""
from __future__ import annotations

import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse


class FakeServer:
    def __init__(self, upload_dir: Path, token: str = "t" * 24):
        self.token = token
        self.upload_dir = upload_dir
        self.next_service = None
        self.job = None
        self.recording_events: list[dict] = []
        self.job_events: list[dict] = []
        self.uploads: list[Path] = []
        self.upload_expected_bytes: list[int] = []
        self.upload_chunk_sizes: list[int] = []
        self.upload_size_override: int | None = None
        self.drop_chunk_response_offset: int | None = None
        self.upload_response_override: tuple[int, str, str] | None = None
        self.upload_sessions: dict[str, Path] = {}
        self.upload_request_content_types: list[str] = []
        self.heartbeats = 0
        self.last_files: list = []
        fs = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):  # quiet
                pass

            def _auth(self) -> bool:
                if self.headers.get("X-Api-Token") != fs.token:
                    self._send(401, {"ok": False, "error": "Bad token"})
                    return False
                return True

            def _send(self, code: int, data: dict) -> None:
                body = json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _store_chunk(self, upload_id: str, name: str, expected: int, offset: int, chunk: bytes) -> None:
                fs.upload_expected_bytes.append(expected)
                fs.upload_chunk_sizes.append(len(chunk))
                stage = fs.upload_sessions.get(upload_id)
                if stage is None:
                    stage = fs.upload_dir / f".{upload_id}.part"
                    fs.upload_sessions[upload_id] = stage
                current = stage.stat().st_size if stage.exists() else 0
                if offset == 0:
                    stage.write_bytes(b"")
                    current = 0
                if offset > current:
                    self._send(409, {"ok": False, "received": current})
                    return
                overlap = min(current - offset, len(chunk))
                if overlap:
                    with open(stage, "rb") as f:
                        f.seek(offset)
                        existing = f.read(overlap)
                    if existing != chunk[:overlap]:
                        self._send(409, {"ok": False, "received": 0, "restart": True})
                        return
                if overlap < len(chunk):
                    with open(stage, "ab") as f:
                        f.write(chunk[overlap:])
                received = stage.stat().st_size
                if fs.upload_response_override is not None:
                    code, content_type, response_body = fs.upload_response_override
                    fs.upload_response_override = None
                    body = response_body.encode()
                    self.send_response(code)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif received == expected:
                    dest = fs.upload_dir / name
                    stage.replace(dest)
                    fs.uploads.append(dest)
                    stored_size = expected if fs.upload_size_override is None else fs.upload_size_override
                    self._send(200, {"ok": True, "complete": True, "size": stored_size, "received": received})
                elif fs.drop_chunk_response_offset == offset:
                    fs.drop_chunk_response_offset = None
                    self.close_connection = True
                else:
                    self._send(200, {"ok": True, "complete": False, "received": received})

            def do_POST(self):
                if not self._auth():
                    return
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n) or b"{}")
                path = urlparse(self.path).path
                if path == "/api/agent/upload/chunk":
                    content_type = self.headers.get("Content-Type", "")
                    fs.upload_request_content_types.append(content_type)
                    if not content_type.startswith("application/json"):
                        self._send(415, {"ok": False, "error": "expected JSON"})
                        return
                    encoded = body.get("chunk")
                    if not isinstance(encoded, str):
                        self._send(400, {"ok": False, "error": "missing chunk"})
                        return
                    try:
                        chunk = base64.b64decode(encoded, validate=True)
                    except (ValueError, TypeError):
                        self._send(400, {"ok": False, "error": "invalid base64"})
                        return
                    if base64.b64encode(chunk).decode("ascii") != encoded or len(chunk) > 256 * 1024:
                        self._send(400, {"ok": False, "error": "invalid chunk encoding or size"})
                        return
                    self._store_chunk(body["upload_id"], body["name"], int(body["expected_bytes"]),
                                      int(body["offset"]), chunk)
                elif path == "/api/agent/heartbeat":
                    fs.heartbeats += 1
                    fs.last_files = body.get("files", [])
                    self._send(200, {"ok": True, "server_time": time.time(), "retention_days": 14, "pinned": [],
                                     "next_service": fs.next_service, "job": fs.job})
                elif path == "/api/agent/recording":
                    fs.recording_events.append(body)
                    self._send(200, {"ok": True})
                elif path == "/api/agent/job":
                    fs.job_events.append(body)
                    if body.get("state") == "done":
                        fs.job = None
                    self._send(200, {"ok": True})
                else:
                    self._send(404, {"ok": False})

            def do_PUT(self):
                if not self._auth():
                    return
                if self.headers.get("Content-Type") != "application/octet-stream":
                    self._send(415, {"ok": False, "error": "Expected application/octet-stream"})
                    return
                q = parse_qs(urlparse(self.path).query)
                n = int(self.headers.get("Content-Length", 0))
                upload_id = q.get("upload_id", [None])[0]
                if upload_id:
                    expected = int(q["expected_bytes"][0])
                    offset = int(q["offset"][0])
                    chunk = self.rfile.read(n)
                    if len(chunk) != n:
                        self._send(400, {"ok": False, "error": "incomplete chunk"})
                        return
                    self._store_chunk(upload_id, q["name"][0], expected, offset, chunk)
                    return

                fs.upload_expected_bytes.append(int(q.get("expected_bytes", [n])[0]))
                dest = fs.upload_dir / q["name"][0]
                with open(dest, "wb") as f:
                    left = n
                    while left > 0:
                        chunk = self.rfile.read(min(65536, left))
                        if not chunk:
                            break
                        f.write(chunk)
                        left -= len(chunk)
                fs.uploads.append(dest)
                stored_size = n if fs.upload_size_override is None else fs.upload_size_override
                self._send(200, {"ok": True, "size": stored_size})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
