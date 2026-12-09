"""Talks to the web server. The PC only ever makes outbound requests."""
from __future__ import annotations

import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Callable, Optional

import requests

log = logging.getLogger("svagent.api")


SFTP_CHUNK_BYTES = 1024 * 1024


class Server:
    def __init__(self, base_url: str, token: str, verify_tls: bool = True, *,
                 sftp_host: str = "", sftp_port: int = 22, sftp_username: str = "",
                 sftp_remote_dir: str = "",
                 sftp_key_file: str = "", sftp_key_passphrase: str = "",
                 sftp_known_hosts: str = "",
                 sftp_client_factory: Optional[Callable[[], tuple[object, object]]] = None):
        self.base = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({"X-Api-Token": token, "User-Agent": "svagent"})
        self.session.verify = verify_tls
        self.sftp_host = sftp_host
        self.sftp_port = sftp_port
        self.sftp_username = sftp_username
        self.sftp_remote_dir = sftp_remote_dir.strip()
        self.sftp_key_file = sftp_key_file
        self.sftp_key_passphrase = sftp_key_passphrase
        self.sftp_known_hosts = sftp_known_hosts
        self.sftp_client_factory = sftp_client_factory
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
            try:
                data = r.json()
            except ValueError:
                content_type = r.headers.get("Content-Type", "unknown")
                body = " ".join(r.text.split())[:200] or "<empty>"
                self.last_error = (
                    f"HTTP {r.status_code} returned a non-JSON response (Content-Type: {content_type}); "
                    "response details are in the agent log"
                )
                log.error("POST %s returned non-JSON HTTP %s (Content-Type: %s; body: %s)",
                          path, r.status_code, content_type, body)
                return None
            if not r.ok:
                detail = data.get("error", r.text[:200]) if isinstance(data, dict) else r.text[:200]
                self.last_error = f"HTTP {r.status_code}: {detail}"
                log.warning("POST %s failed: %s", path, self.last_error)
                return None
            self.last_error = ""
            return data
        except requests.RequestException as exc:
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

    def _connect_sftp(self) -> tuple[object, object]:
        if self.sftp_client_factory is not None:
            ssh, sftp = self.sftp_client_factory()
            try:
                if self.sftp_remote_dir:
                    sftp.chdir(self.sftp_remote_dir)
                return ssh, sftp
            except Exception:
                self._close_sftp(ssh, sftp)
                raise
        if not (self.sftp_host and self.sftp_username and self.sftp_key_file):
            raise RuntimeError(
                "SFTP upload is not configured; set UPLOAD_SFTP_HOST, "
                "UPLOAD_SFTP_USERNAME, and UPLOAD_SFTP_KEY_FILE in the agent .env"
            )
        if not Path(self.sftp_key_file).is_file():
            raise RuntimeError(f"SFTP private key was not found: {self.sftp_key_file}")
        if self.sftp_known_hosts and not Path(self.sftp_known_hosts).is_file():
            raise RuntimeError(f"SFTP known-hosts file was not found: {self.sftp_known_hosts}")

        try:
            import paramiko
        except ImportError as exc:
            raise RuntimeError("Paramiko is missing; reinstall the agent requirements") from exc

        ssh = paramiko.SSHClient()
        connected = False
        try:
            ssh.load_system_host_keys()
            if self.sftp_known_hosts:
                ssh.load_host_keys(self.sftp_known_hosts)
            ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
            ssh.connect(
                hostname=self.sftp_host,
                port=self.sftp_port,
                username=self.sftp_username,
                key_filename=self.sftp_key_file,
                passphrase=self.sftp_key_passphrase or None,
                timeout=15,
                banner_timeout=15,
                auth_timeout=15,
                allow_agent=False,
                look_for_keys=False,
            )
            sftp = ssh.open_sftp()
            if self.sftp_remote_dir:
                sftp.chdir(self.sftp_remote_dir)
            connected = True
            return ssh, sftp
        finally:
            if not connected:
                ssh.close()

    @staticmethod
    def _close_sftp(ssh: object, sftp: object) -> None:
        for connection in (sftp, ssh):
            close = getattr(connection, "close", None)
            if close is not None:
                close()

    def _upload_over_sftp(self, path: str, remote_name: str, expected_bytes: int,
                          progress: Optional[Callable[[int, int], None]], attempts: int) -> None:
        if re.fullmatch(r"incoming-[a-f0-9]{64}\.part", remote_name) is None:
            raise RuntimeError("Server returned an invalid SFTP staging file name")
        try:
            import paramiko
            connection_errors = (paramiko.SSHException, OSError, EOFError, TimeoutError)
        except ImportError:
            connection_errors = (OSError, EOFError, TimeoutError)

        last_error = "unknown SFTP error"
        for attempt in range(1, attempts + 1):
            ssh, sftp = None, None
            try:
                ssh, sftp = self._connect_sftp()
                try:
                    remote_size = int(sftp.stat(remote_name).st_size)
                except OSError:
                    remote_size = 0
                if remote_size > expected_bytes:
                    with sftp.open(remote_name, "wb"):
                        pass
                    remote_size = 0
                if progress:
                    progress(remote_size, expected_bytes)
                mode = "r+b" if remote_size else "wb"
                with open(path, "rb") as source, sftp.open(remote_name, mode) as destination:
                    source.seek(remote_size)
                    destination.seek(remote_size)
                    sent = remote_size
                    while sent < expected_bytes:
                        chunk = source.read(min(SFTP_CHUNK_BYTES, expected_bytes - sent))
                        if not chunk:
                            raise RuntimeError("The local video changed or ended before its reported size")
                        destination.write(chunk)
                        destination.flush()
                        sent += len(chunk)
                        if progress:
                            progress(sent, expected_bytes)
                if os.path.getsize(path) != expected_bytes:
                    raise RuntimeError("The local video changed size during SFTP upload")
                received = int(sftp.stat(remote_name).st_size)
                if received != expected_bytes:
                    raise OSError(f"SFTP staging file has {received} of {expected_bytes} bytes")
                return
            except connection_errors as exc:
                last_error = str(exc)
                if attempt < attempts:
                    log.warning("SFTP upload failed (attempt %d): %s", attempt, last_error)
                    time.sleep(min(30, 5 * attempt))
                else:
                    raise RuntimeError("SFTP upload failed: " + last_error) from exc
            finally:
                if ssh is not None or sftp is not None:
                    self._close_sftp(ssh, sftp)

    def upload(self, service_id: int, name: str, path: str,
               progress: Optional[Callable[[int, int], None]] = None, attempts: int = 3) -> dict:
        """Transfer bytes over restricted SFTP, then verify/register them over the authenticated API."""
        expected_bytes = os.path.getsize(path)
        if expected_bytes <= 0:
            raise RuntimeError("Upload failed: the local video file is empty")
        upload_id = uuid.uuid4().hex
        metadata = {"service_id": service_id, "name": name, "expected_bytes": expected_bytes, "upload_id": upload_id}
        prepared = self._post("/api/agent/upload/prepare", metadata)
        if not prepared or not prepared.get("ok") or not isinstance(prepared.get("remote_name"), str):
            raise RuntimeError(
                "Upload failed: could not prepare the server staging file: " + (self.last_error or "invalid response")
            )
        self._upload_over_sftp(path, prepared["remote_name"], expected_bytes, progress, attempts)
        completed = self._post("/api/agent/upload/complete", metadata, timeout=60)
        if not completed or not completed.get("ok") or not completed.get("complete"):
            raise RuntimeError(
                "Upload failed: server could not verify and register the staged video: "
                + (self.last_error or "invalid response")
            )
        if completed.get("size") != expected_bytes:
            raise RuntimeError(
                f"Server assembled {completed.get('size')} bytes; the local file contains {expected_bytes}"
            )
        if progress:
            progress(expected_bytes, expected_bytes)
        return completed
