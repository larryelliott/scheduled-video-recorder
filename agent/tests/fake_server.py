"""A tiny stand-in for the PHP server, implementing the agent API in docs/API.md (used by the tests)."""
from __future__ import annotations

import hashlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse


class FakeSFTPFile:
    def __init__(self, server: "FakeServer", handle):
        self.server = server
        self.handle = handle

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.handle.close()

    def seek(self, offset: int) -> None:
        self.handle.seek(offset)

    def write(self, data: bytes) -> int:
        offset = self.handle.tell()
        if self.server.drop_sftp_write_offset == offset:
            self.server.drop_sftp_write_offset = None
            raise ConnectionResetError("simulated SFTP connection loss")
        self.server.upload_write_sizes.append(len(data))
        return self.handle.write(data)

    def flush(self) -> None:
        self.handle.flush()


class FakeSFTPClient:
    def __init__(self, server: "FakeServer"):
        self.server = server

    def chdir(self, directory: str):
        if directory != self.server.sftp_remote_dir:
            raise OSError("remote staging directory does not exist")
        self.server.sftp_directory_changes.append(directory)

    def _path(self, remote_name: str) -> Path:
        if Path(remote_name).name != remote_name or "/" in remote_name or "\\" in remote_name:
            raise OSError("invalid remote filename")
        return self.server.upload_dir / remote_name

    def stat(self, remote_name: str):
        return self._path(remote_name).stat()

    def open(self, remote_name: str, mode: str):
        return FakeSFTPFile(self.server, open(self._path(remote_name), mode))

    def close(self):
        pass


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
        self.upload_write_sizes: list[int] = []
        self.upload_size_override: int | None = None
        self.drop_sftp_write_offset: int | None = None
        self.upload_response_override: tuple[int, str, str] | None = None
        self.upload_request_content_types: list[str] = []
        self.upload_request_bodies: list[dict] = []
        self.sftp_remote_dir = "staging"
        self.sftp_directory_changes: list[str] = []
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

            def do_POST(self):
                if not self._auth():
                    return
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n) or b"{}")
                path = urlparse(self.path).path
                if path in ("/api/agent/upload/prepare", "/api/agent/upload/complete"):
                    fs.upload_request_content_types.append(self.headers.get("Content-Type", ""))
                    fs.upload_request_bodies.append(body)
                    name = body["name"]
                    upload_id = body["upload_id"]
                    stage_name = "incoming-" + hashlib.sha256(
                        f"{body['service_id']}\0{name}\0{upload_id}".encode()
                    ).hexdigest() + ".part"
                    if path.endswith("/prepare"):
                        fs.upload_expected_bytes.append(int(body["expected_bytes"]))
                        self._send(200, {"ok": True, "remote_name": stage_name})
                        return
                    stage = fs.upload_dir / stage_name
                    if not stage.is_file() or stage.stat().st_size != int(body["expected_bytes"]):
                        self._send(400, {"ok": False, "error": "invalid staged file"})
                        return
                    dest = fs.upload_dir / name
                    stage.replace(dest)
                    fs.uploads.append(dest)
                    stored_size = int(body["expected_bytes"]) if fs.upload_size_override is None else fs.upload_size_override
                    if fs.upload_response_override is not None:
                        code, content_type, response_body = fs.upload_response_override
                        fs.upload_response_override = None
                        response = response_body.encode()
                        self.send_response(code)
                        self.send_header("Content-Type", content_type)
                        self.send_header("Content-Length", str(len(response)))
                        self.end_headers()
                        self.wfile.write(response)
                    else:
                        self._send(200, {"ok": True, "complete": True, "size": stored_size,
                                         "received": int(body["expected_bytes"])})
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

    def sftp_client_factory(self):
        return None, FakeSFTPClient(self)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
