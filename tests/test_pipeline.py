"""Offline end-to-end media tests with real FFmpeg and simulated network edges."""

import json
import queue
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from bili2vrc.services import pipeline


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
class PipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        subprocess.run([
            "ffmpeg", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=2",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=2",
            "-map", "0:v", "-c:v", "libx264", str(cls.root / "video.mp4"),
            "-map", "1:a", "-c:a", "aac", str(cls.root / "audio.m4a"),
        ], check=True)

    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(pipeline.config, "TEMP_DIR", str(self.work)))
        self.enterContext(patch.object(pipeline.hwaccel, "get_encoders_to_try", return_value=[
            pipeline.hwaccel.software_encoder("h264"),
        ]))
        self.uploads = []
        self.enterContext(patch.object(pipeline.r2, "upload_file", side_effect=self.upload))
        self.enterContext(patch.object(pipeline.r2, "build_object_url", return_value="mock://result"))
        self.enterContext(patch.object(pipeline, "download_direct", side_effect=self.download))
        self.enterContext(patch.object(pipeline, "apply_faststart", wraps=pipeline.apply_faststart))
        self.commands = []
        original_run = subprocess.run

        def run(cmd, *args, **kwargs):
            self.commands.append(cmd)
            if cmd[0] == "yt-dlp":
                urls = "BVtest\nhttps://example.invalid/video.mp4\nhttps://example.invalid/audio.m4a\n"
                return subprocess.CompletedProcess(cmd, 0, urls, "")
            return original_run(cmd, *args, **kwargs)

        self.enterContext(patch.object(subprocess, "run", side_effect=run))

    def download(self, url, dest, **kwargs):
        shutil.copyfile(self.root / url.rsplit("/", 1)[-1], dest)
        return 0, ""

    def upload(self, path, key, filename, *args, **kwargs):
        self.uploads.append((Path(path).read_bytes(), filename))

    def process(self, *, compat=False, speed=1.0, youtube=False):
        events = queue.Queue()
        with self.assertLogs("bili2vrchat", level="INFO") as logs:
            pipeline.run_process(
                url="https://youtu.be/fixture" if youtube else "https://www.bilibili.com/video/BVtest",
                format_id="123", key_phrase="", ttl=3600, compat_mode=compat, playback_speed=speed,
                bitrate_kbps=2000, encode_quality="balanced", encode_mode="vbr",
                scale_bitrate_with_speed=True, output_codec="h264", encode_crf=None,
                tonemap_hdr=False, tonemap_algorithm="mobius", embed_captions=False,
                caption_lang="", caption_font="", caption_ktv=False, cookie_path=None,
                job_id="test", cancel_event=threading.Event(), event_queue=events,
            )
        self.assertIn("timings job=test", logs.output[-1])
        self.assertIn("total=", logs.output[-1])
        self.assertEqual(list(self.work.iterdir()), [])
        self.assertEqual(len([c for c in self.commands if c[0] == "yt-dlp"]), 0 if youtube else 1)
        return [e for e in events.queue if e]

    def check_output(self, seconds):
        self.assertEqual(len(self.uploads), 1)
        data, filename = self.uploads[0]
        self.assertTrue(filename.startswith("BVtest"), filename)
        self.assertLess(data.index(b"moov"), data.index(b"mdat"))
        path = self.work / "result.mp4"
        path.write_bytes(data)
        streams = json.loads(subprocess.check_output([
            "ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path),
        ]))["streams"]
        self.assertEqual([s["codec_type"] for s in streams], ["video", "audio"])
        for stream in streams:
            self.assertAlmostEqual(float(stream["duration"]), seconds, delta=0.12)

    def test_original_faststart_once(self):
        self.assertEqual(self.process()[-1]["type"], "result")
        pipeline.apply_faststart.assert_not_called()
        self.assertEqual(len([c for c in self.commands if c[0] == "ffmpeg"]), 1)
        self.check_output(2)

    def test_direct_transcode(self):
        events = self.process(compat=True)
        self.assertEqual(events[-1]["type"], "result", events)
        self.assertNotIn("merge", [e.get("step") for e in events])
        self.check_output(2)

    def test_direct_speed_change(self):
        events = self.process(speed=2)
        self.assertEqual(events[-1]["type"], "result", events)
        self.assertNotIn("merge", [e.get("step") for e in events])
        self.check_output(1)

    def test_cdn_retry_reuses_completed_video(self):
        attempts = []

        def download(url, dest, **kwargs):
            attempts.append(Path(dest).name)
            if len(attempts) == 2:
                return 403, "HTTP Error 403"
            return self.download(url, dest, **kwargs)

        with (
            patch.object(pipeline, "download_direct", side_effect=download),
            patch.object(pipeline, "BILIBILI_MAINLAND_HOSTS", ("example.invalid", "backup.invalid")),
        ):
            self.assertEqual(self.process()[-1]["type"], "result")
        self.assertEqual(attempts, ["video.mp4", "audio.m4a", "audio.m4a"])
        self.check_output(2)

    def test_failed_transcode_remuxes_both_tracks(self):
        with patch.object(pipeline, "transcode_video", return_value=False):
            self.assertEqual(self.process(compat=True)[-1]["type"], "result")
        self.check_output(2)

    def test_failed_speed_change_aborts_upload(self):
        with patch.object(pipeline, "transcode_video", return_value=False):
            self.assertEqual(self.process(speed=2)[-1]["type"], "error")
        self.assertFalse(self.uploads)

    def test_ytdlp_path_keeps_faststart(self):
        original_popen = subprocess.Popen

        def popen(cmd, *args, **kwargs):
            if cmd[0] != "yt-dlp":
                return original_popen(cmd, *args, **kwargs)
            shutil.copyfile(self.root / "video.mp4", cmd[cmd.index("-o") + 1])
            proc = unittest.mock.Mock(returncode=0)
            proc.stdout = ["bili2vrc-id=BVtest\n"]
            return proc

        with patch.object(subprocess, "Popen", side_effect=popen):
            self.assertEqual(self.process(youtube=True)[-1]["type"], "result")
        pipeline.apply_faststart.assert_called_once()
        self.assertTrue(self.uploads[0][1].startswith("BVtest"))
