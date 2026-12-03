"""Talks to the web server. The PC only ever makes outbound requests."""
from __future__ import annotations

import logging
import uuid
import time
from typing import Callable, Optional

import requests

log = logging.getLogger("svagent.api")


UPLOAD_CHUNK_BYTES = 1024 * 1024


class Server:
    def __init__(self, base_url: str, token: str, verify_tls: bool = True):
        self.base = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({"X-Api-Token": token, "User-Agent": "svagent"})
        self.session.verify = verify_tls
        self.offset = 0.0           # server clock minus local clock, in seconds
        self.last_error = ""

    def now(self) -> float:
        """Server-corrected time, so cut points line up with the light sensor's clock."""
        return time.time() + self.offset

    def _post(self, path: str, payload: dict, timeout: float = 15) -> Optional[dict]:
        try:
            r = self.session.post(self.base + path, json=payload, timeout=timeout)
            if r.status_code == 401:
                self.last_error = "Server rejected the token (check AGENT_TOKEN)"
                return None
            r.raise_for_status()
            self.last_error = ""
            return r.json()
        except (requests.RequestException, ValueError) as exc:
            self.last_error = str(exc)
            log.warning("POST %s failed: %s", path, exc)
            return None

    def heartbeat(self, payload: dict) -> Optional[dict]:
        t0 = time.time()
        data = self._post("/api/agent/heartbeat", payload)
        t1 = time.time()
        if data and data.get("ok") and "server_time" in data:
            self.offset = float(data["server_time"]) - (t0 + t1) / 2.0
        return data if data and data.get("ok") else None

    def recording(self, payload: dict) -> bool:
        data = self._post("/api/agent/recording", payload)
        return bool(data and data.get("ok"))

    def job(self, payload: dict) -> bool:
        timeout = 390 if payload.get("state") == "done" else 15
        data = self._post("/api/agent/job", payload, timeout=timeout)
        return bool(data and data.get("ok"))

    def upload(self, service_id: int, name: str, path: str,
               progress: Optional[Callable[[int, int], None]] = None, attempts: int = 3) -> dict:
        """Upload bounded, retryable chunks and verify the assembled server file."""
        import os

        expected_bytes = os.path.getsize(path)
        if expected_bytes <= 0:
            raise RuntimeError("Upload failed: the local video file is empty")
        upload_id = uuid.uuid4().hex
        offset = 0
        resyncs = 0
        last_error = "unknown error"
        with open(path, "rb") as source:
            while offset < expected_bytes:
                source.seek(offset)
                chunk = source.read(min(UPLOAD_CHUNK_BYTES, expected_bytes - offset))
                if not chunk:
                    raise RuntimeError("Upload failed: the local video changed or ended before its reported size")
                params = {
                    "service_id": service_id,
                    "name": name,
                    "expected_bytes": expected_bytes,
                    "offset": offset,
                    "upload_id": upload_id,
                }
                for attempt in range(1, attempts + 1):
                    accepted = False
                    resync = False
                    try:
                        r = self.session.put(self.base + "/api/agent/upload", params=params,
                                             data=chunk, headers={"Content-Type": "application/octet-stream"},
                                             timeout=(15, 180))
                        try:
                            response = r.json()
                        except ValueError as exc:
                            body = " ".join(r.text.split())[:200] or "<empty>"
                            content_type = r.headers.get("Content-Type", "unknown")
                            log.error("Upload endpoint returned non-JSON HTTP %s (Content-Type: %s; body: %s)",
                                      r.status_code, content_type, body)
                            raise RuntimeError(
                                f"HTTP {r.status_code} returned a non-JSON upload response "
                                f"(Content-Type: {content_type}); response details are in the agent log"
                            ) from exc
                        if r.status_code == 409 and isinstance(response, dict):
                            received = response.get("received")
                            if not isinstance(received, int) or not 0 <= received <= expected_bytes:
                                raise RuntimeError(f"Server returned an invalid upload offset: {r.text[:200]}")
                            elif response.get("restart"):
                                offset = 0
                                resyncs += 1
                                if progress:
                                    progress(0, expected_bytes)
                                resync = True
                                break
                            elif received != offset:
                                offset = received
                                resyncs += 1
                                if progress:
                                    progress(offset, expected_bytes)
                                resync = True
                                break
                            else:
                                raise RuntimeError(f"Upload offset conflict: {r.text[:200]}")
                        elif r.status_code != 200 or not isinstance(response, dict) or not response.get("ok"):
                            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
                        elif response.get("complete"):
                            if response.get("size") != expected_bytes:
                                raise RuntimeError(
                                    f"Server assembled {response.get('size')} bytes; "
                                    f"the local file contains {expected_bytes}")
                            if progress:
                                progress(expected_bytes, expected_bytes)
                            return response
                        else:
                            received = response.get("received")
                            if not isinstance(received, int) or not offset < received <= expected_bytes:
                                raise RuntimeError(f"Unexpected chunk acknowledgment: {r.text[:200]}")
                            offset = received
                            last_error = ""
                            accepted = True
                            if progress:
                                progress(offset, expected_bytes)
                            break
                    except (requests.RequestException, ValueError, RuntimeError) as exc:
                        last_error = str(exc)
                        if attempt < attempts:
                            log.warning("Upload chunk at byte %d failed (attempt %d): %s", offset, attempt, last_error)
                            time.sleep(min(30, 5 * attempt))
                        else:
                            raise RuntimeError("Upload failed: " + last_error) from exc
                    if accepted or resync:
                        break
                if resyncs > 3:
                    raise RuntimeError("Upload failed: server upload offset kept changing")
                if not accepted and not resync:
                    raise RuntimeError("Upload failed: " + last_error)
        raise RuntimeError("Upload failed: server did not confirm the complete video")
