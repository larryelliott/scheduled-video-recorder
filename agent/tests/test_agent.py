"""End-to-end test of the agent against a fake server, with a fake OBS and real ffmpeg.
Run from the agent folder:   python -m unittest discover -s tests -v
"""
import base64
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ["NO_PROXY"] = "127.0.0.1,localhost"

from fake_server import FakeServer  # noqa: E402
from svagent import cleanup, media  # noqa: E402
from svagent.api import SFTP_CHUNK_BYTES, Server  # noqa: E402
from svagent.config import Config  # noqa: E402
from svagent.runner import Agent  # noqa: E402
import paramiko  # noqa: E402

FONT = "C:/Windows/Fonts/arial.ttf" if os.name == "nt" else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def duration(path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
                         capture_output=True, text=True).stdout
    return float(out)


def wait_for(cond, timeout, step=0.5):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(step)
    return cond()


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "up").mkdir()
        self.srv = FakeServer(self.tmp / "up").start()
        self.cfg = Config.load(str(self.tmp / "none.env"), server_url=self.srv.url, agent_token=self.srv.token,
                               fake_obs=True, record_dir=str(self.tmp / "rec"), output_dir=self.tmp / "out",
                               work_dir=self.tmp / "work", state_file=self.tmp / "state.json",
                               log_file=self.tmp / "agent.log", heartbeat_seconds=1.0, x264_preset="ultrafast")
        server = Server(self.srv.url, self.srv.token, sftp_remote_dir="staging",
                        sftp_client_factory=self.srv.sftp_client_factory)
        self.agent = Agent(self.cfg, server=server)
        self.thread = threading.Thread(target=self.agent.run_forever, daemon=True)

    def tearDown(self):
        self.agent.stop_event.set()
        self.agent.obs.stop()
        if self.thread.is_alive():
            self.thread.join(timeout=30)
        if self.agent.job_thread and self.agent.job_thread.is_alive():
            self.agent.job_thread.join(timeout=30)
        self.srv.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_full_service(self):
        now = time.time()
        self.srv.next_service = {"id": 7, "start_utc": int(now) + 60, "rec_start_utc": int(now) - 1,
                                 "rec_stop_utc": int(now) + 3600, "subtitle": "Test", "is_test": 0}
        self.thread.start()
        self.assertTrue(wait_for(lambda: any(e["event"] == "started" for e in self.srv.recording_events), 20), "recording never started")
        started_event = next(e for e in self.srv.recording_events if e["event"] == "started")
        started = started_event["video_started_utc"]
        recording_image = base64.b64decode(started_event["recording_image"])
        self.assertTrue(recording_image.startswith(b"\xff\xd8\xff"), "recording-start notification frame should be a JPEG")
        self.assertTrue(wait_for(lambda: time.time() - started > 22, 40))

        # The light turned on and off: server now offers the job while recording continues.
        self.srv.job = {"service_id": 7, "cut_start_utc": int(started) + 4, "cut_end_utc": int(started) + 16,
                        "output_name": "2026-11-01-Test.mp4",
                        "intro": {"duration": 5, "title": "Test Church's Sermons: 100%", "subtitle": "All Saints Day", "date": "November 1, 2026",
                                  "description": "Line, with comma", "description2": "", "text1": "a", "text2": "", "text3": "", "text4": "bottom",
                                  "background_color": "0x000000", "text_color": "0xFFFFFF", "accent_color": "0x7F0000", "font": FONT}}
        finished = wait_for(lambda: any(e["state"] in ("done", "failed") for e in self.srv.job_events), 120)
        if not finished:
            self.fail(f"job never finished; events={self.srv.job_events}; worker_alive="
                      f"{bool(self.agent.job_thread and self.agent.job_thread.is_alive())}; "
                      f"last_message={self.agent.last_message!r}")
        states = [e["state"] for e in self.srv.job_events]
        self.assertIn("done", states, f"job failed: {[e.get('message') for e in self.srv.job_events if e['state'] == 'failed']}")
        done_event = next(e for e in reversed(self.srv.job_events) if e["state"] == "done")
        intro_image = base64.b64decode(done_event["intro_image"])
        self.assertTrue(intro_image.startswith(b"\xff\xd8\xff"), "YouTube notification intro frame should be a JPEG")
        self.assertEqual(len(self.srv.uploads), 1)
        self.assertEqual(self.srv.uploads[0].stat().st_size, self.srv.upload_expected_bytes[0])
        self.assertLessEqual(max(self.srv.upload_write_sizes), SFTP_CHUNK_BYTES)
        trim_events = [e for e in self.srv.job_events if e.get("phase") == "trim"]
        upload_events = [e for e in self.srv.job_events if e.get("phase") == "upload"]
        self.assertTrue(trim_events, "agent should report trimming progress")
        self.assertTrue(upload_events, "agent should report upload progress")
        self.assertEqual(upload_events[-1]["upload_bytes"], upload_events[-1]["upload_total"])
        self.assertEqual(upload_events[-1]["phase_progress"], 100)
        d = duration(self.srv.uploads[0])
        self.assertAlmostEqual(d, 17.0, delta=1.5, msg=f"uploaded video is {d:.1f}s")
        self.assertTrue((self.cfg.output_dir / "2026-11-01-Test.mp4").is_file())
        self.assertIsNotNone(self.agent.state["recording_sid"], "recording must continue while processing")

        # Window closes: the agent stops recording and reports it.
        self.srv.next_service = None
        self.assertTrue(wait_for(lambda: any(e["event"] == "stopped" for e in self.srv.recording_events), 20), "never stopped")
        self.assertIsNone(self.agent.state["recording_sid"])
        names = {f["name"]: f["kind"] for f in self.srv.last_files}
        self.assertIn("raw", names.values())
        self.assertIn("final", names.values())

    def test_upload_rejects_mismatched_server_acknowledgment(self):
        source = self.tmp / "video.mp4"
        source.write_bytes(b"complete video")
        self.srv.upload_size_override = 3
        server = Server(self.srv.url, self.srv.token, sftp_remote_dir="staging",
                        sftp_client_factory=self.srv.sftp_client_factory)
        with self.assertRaisesRegex(RuntimeError, "Server assembled 3 bytes"):
            server.upload(1, source.name, str(source), attempts=1)
        self.assertEqual(self.srv.upload_expected_bytes, [source.stat().st_size])

    def test_upload_reports_http_details_for_non_json_server_response(self):
        source = self.tmp / "video.mp4"
        source.write_bytes(b"video bytes")
        self.srv.upload_response_override = (502, "text/html", "<html>upstream unavailable</html>")
        server = Server(self.srv.url, self.srv.token, sftp_remote_dir="staging",
                        sftp_client_factory=self.srv.sftp_client_factory)

        with self.assertRaisesRegex(
                RuntimeError,
                r"HTTP 502 returned a non-JSON response \(Content-Type: text/html\); response details are in the agent log"):
            server.upload(1, source.name, str(source), attempts=1)

    def test_large_upload_uses_sftp_and_resumes_after_a_lost_connection(self):
        source = self.tmp / "large.mp4"
        data = bytes(range(256)) * (SFTP_CHUNK_BYTES * 3 // 256 + 1)
        source.write_bytes(data)
        self.srv.drop_sftp_write_offset = SFTP_CHUNK_BYTES
        server = Server(self.srv.url, self.srv.token, sftp_remote_dir="staging",
                        sftp_client_factory=self.srv.sftp_client_factory)

        result = server.upload(1, source.name, str(source), attempts=3)

        self.assertTrue(result["complete"])
        self.assertEqual(result["size"], len(data))
        self.assertEqual(len(self.srv.uploads), 1)
        self.assertEqual(self.srv.uploads[0].read_bytes(), data)
        self.assertGreater(len(self.srv.upload_write_sizes), 3)
        self.assertLessEqual(max(self.srv.upload_write_sizes), SFTP_CHUNK_BYTES)
        self.assertTrue(self.srv.upload_request_content_types)
        self.assertTrue(all(value.startswith("application/json") for value in self.srv.upload_request_content_types))
        self.assertTrue(all("chunk" not in body for body in self.srv.upload_request_bodies))
        self.assertTrue(self.srv.sftp_directory_changes)
        self.assertTrue(all(path == "staging" for path in self.srv.sftp_directory_changes))

    def test_keeps_schedule_when_server_is_down(self):
        now = time.time()
        self.agent.state["last_next"] = {"id": 9, "start_utc": int(now) + 600, "rec_start_utc": int(now) - 5,
                                         "rec_stop_utc": int(now) + 600, "subtitle": "x", "is_test": 0}
        self.srv.stop()  # server unreachable
        self.agent.tick()
        self.assertEqual(self.agent.state["recording_sid"], 9, "agent must follow the last known schedule offline")
        self.assertEqual(self.agent.state["outbox"][0][1]["event"], "started")  # queued for later
        self.agent.obs.stop()


class RecordingPathAndClipping(unittest.TestCase):
    """The failure seen on a real Sunday: the PC did not know the raw file's path while OBS was still recording."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "up").mkdir()
        (self.tmp / "rec").mkdir()
        self.srv = FakeServer(self.tmp / "up").start()
        self.cfg = Config.load(str(self.tmp / "none.env"), server_url=self.srv.url, agent_token=self.srv.token,
                               fake_obs=True, record_dir=str(self.tmp / "rec"), output_dir=self.tmp / "out",
                               work_dir=self.tmp / "work", state_file=self.tmp / "state.json",
                               log_file=self.tmp / "agent.log", heartbeat_seconds=1.0, x264_preset="ultrafast")
        server = Server(self.srv.url, self.srv.token, sftp_client_factory=self.srv.sftp_client_factory)
        self.agent = Agent(self.cfg, server=server)
        # a 45 second raw recording whose name says when it began (like OBS), started 50 s ago
        self.started = int(time.time()) - 50
        name = time.strftime("%Y-%m-%d %H-%M-%S.mp4", time.localtime(self.started))
        self.raw = self.tmp / "rec" / name
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=45",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=45", "-c:v", "libx264", "-preset", "ultrafast",
                        "-pix_fmt", "yuv420p", "-c:a", "aac", str(self.raw)], check=True)

    def tearDown(self):
        self.srv.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def job(self, start, end):
        return {"service_id": 5, "cut_start_utc": start, "cut_end_utc": end, "output_name": "Sermon.mp4",
                "intro": {"duration": 3, "title": "T", "subtitle": "S", "date": "", "description": "", "description2": "",
                          "text1": "", "text2": "", "text3": "", "text4": "", "background_color": "0x000000",
                          "text_color": "0xFFFFFF", "accent_color": "0x7F0000", "font": FONT}}

    def run_job(self, job):
        self.agent.process_job(job)
        return [e["state"] for e in self.srv.job_events], [e.get("message") for e in self.srv.job_events if e["state"] == "failed"]

    def test_unknown_path_while_still_recording(self):
        # segment never learned its path and is still open (stopped_utc None), exactly like the failing Sunday
        self.agent.state["segments"]["5"] = [{"path": None, "started_utc": self.started, "stopped_utc": None}]
        states, failed = self.run_job(self.job(self.started + 5, self.started + 15))
        self.assertIn("done", states, failed)
        self.assertAlmostEqual(duration(self.srv.uploads[0]), 13.0, delta=1.5)  # 10 s sermon + 3 s intro
        self.assertEqual(self.agent.state["segments"]["5"][0]["path"], str(self.raw))

    def test_recording_that_began_after_the_light_came_on_is_clipped_not_rejected(self):
        self.agent.state["segments"]["5"] = [{"path": str(self.raw), "started_utc": self.started, "stopped_utc": None}]
        states, failed = self.run_job(self.job(self.started - 10, self.started + 20))  # first 10 s were not recorded
        self.assertIn("done", states, failed)
        self.assertAlmostEqual(duration(self.srv.uploads[0]), 23.0, delta=1.5)  # 20 s kept + 3 s intro

    def test_wrong_record_dir_in_env_does_not_hide_the_recording(self):
        """The failing Sunday: RECORD_DIR pointed at the finished-video folder while OBS saved elsewhere."""
        wrong = self.tmp / "out"
        wrong.mkdir(exist_ok=True)
        self.agent.cfg.record_dir = str(wrong)
        self.agent.state["obs_record_dir"] = str(self.tmp / "rec")  # what OBS itself reported
        dirs = self.agent.record_dirs()
        self.assertEqual(dirs[0], str(self.tmp / "rec"))
        self.assertNotIn(str(wrong), dirs)
        self.agent.state["segments"]["5"] = [{"path": None, "started_utc": self.started, "stopped_utc": None}]
        states, failed = self.run_job(self.job(self.started + 5, self.started + 15))
        self.assertIn("done", states, failed)

    def test_message_names_the_recordings_it_has(self):
        self.agent.state["segments"]["5"] = [{"path": str(self.raw), "started_utc": self.started, "stopped_utc": self.started + 30}]
        states, failed = self.run_job(self.job(self.started + 3600, self.started + 3700))
        self.assertIn("failed", states)
        self.assertIn(" to ", failed[0])
        self.assertIn("Recordings the PC has for this service", failed[0])


class Units(unittest.TestCase):
    def test_sftp_remote_directory_loads_from_agent_env(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            env = tmp / ".env"
            env.write_text("UPLOAD_SFTP_REMOTE_DIR=/home/restricted/staging\n", encoding="utf-8")
            cfg = Config.load(str(env))
            self.assertEqual(cfg.upload_sftp_remote_dir, "/home/restricted/staging")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_sftp_connection_rejects_unknown_host_keys(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            key = tmp / "agent-key"
            key.write_text("test key")
            server = Server("https://example.test", "token", sftp_host="ssh.example.test",
                            sftp_username="restricted", sftp_key_file=str(key))
            with patch("paramiko.SSHClient") as ssh_factory:
                ssh = ssh_factory.return_value
                ssh.open_sftp.return_value = object()
                server._connect_sftp()
                policy = ssh.set_missing_host_key_policy.call_args.args[0]
                self.assertIsInstance(policy, paramiko.RejectPolicy)
                ssh.connect.assert_called_once()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_cleanup_keeps_new_pinned_and_protected(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            now = time.time()
            for name, age_days in [("old.mp4", 20), ("new.mp4", 1), ("pinned.mp4", 30), ("live.mp4", 30), ("notes.txt", 40)]:
                p = tmp / name
                p.write_bytes(b"x")
                os.utime(p, (now - age_days * 86400,) * 2)
            removed = cleanup.delete_expired([(str(tmp), "final")], 14, {"pinned.mp4"}, {str((tmp / "live.mp4").resolve())}, now)
            self.assertEqual(removed, ["old.mp4"])
            inv = {f["name"] for f in cleanup.inventory([(str(tmp), "final")])}
            self.assertEqual(inv, {"new.mp4", "pinned.mp4", "live.mp4"})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_raw_folder_only_touches_obs_named_or_recorded_files(self):
        """A shared Videos folder must not lose unrelated videos."""
        tmp = Path(tempfile.mkdtemp())
        try:
            now = time.time()
            names = ["2026-01-04 10-20-01.mp4", "Family holiday.mp4", "2026-01-11 10-20-05.mp4"]
            for name in names:
                p = tmp / name
                p.write_bytes(b"x")
                os.utime(p, (now - 30 * 86400,) * 2)
            known = {cleanup.norm(str(tmp / "Family holiday.mp4"))}  # pretend the agent recorded this one itself
            inv = {f["name"] for f in cleanup.inventory([(str(tmp), "raw")])}
            self.assertEqual(inv, {"2026-01-04 10-20-01.mp4", "2026-01-11 10-20-05.mp4"})
            removed = cleanup.delete_expired([(str(tmp), "raw")], 14, set(), set(), now)
            self.assertEqual(sorted(removed), ["2026-01-04 10-20-01.mp4", "2026-01-11 10-20-05.mp4"])
            self.assertTrue((tmp / "Family holiday.mp4").exists())
            removed = cleanup.delete_expired([(str(tmp), "raw")], 14, set(), set(), now, known_raw=known)
            self.assertEqual(removed, ["Family holiday.mp4"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_intro_text_with_awkward_characters(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            intro = {"duration": 2, "title": "It's 100%: a \"test\", with commas", "subtitle": "C:\\path\\x", "date": "", "description": "",
                     "description2": "", "text1": "", "text2": "", "text3": "", "text4": "", "background_color": "0x000000",
                     "text_color": "0xFFFFFF", "accent_color": "0x7F0000", "font": FONT}
            media.render_intro("ffmpeg", intro, {"width": 1280, "height": 720, "fps": "30000/1001", "audio_rate": 44100}, "i.mp4", tmp)
            self.assertAlmostEqual(duration(tmp / "i.mp4"), 2.0, delta=0.2)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
