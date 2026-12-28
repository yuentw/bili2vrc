"""Offline end-to-end media tests with real FFmpeg and simulated network edges."""

import json
import queue
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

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

        subprocess.run([
            "ffmpeg", "-v", "error", "-i", str(cls.root / "video.mp4"),
            "-i", str(cls.root / "audio.m4a"), "-c", "copy", "-movflags", "+faststart",
            str(cls.root / "merged.mp4"),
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
        # Cover both single-pass downloads and the backup path without network access.
        self.downloads = []
        self.backup_file = self.root / "merged.mp4"
        original_popen = subprocess.Popen

        def popen(cmd, *args, **kwargs):
            if cmd[0] != "yt-dlp":
                return original_popen(cmd, *args, **kwargs)
            self.downloads.append(cmd)
            shutil.copyfile(self.backup_file, cmd[cmd.index("-o") + 1])
            proc = MagicMock(returncode=0)
            proc.__enter__.return_value = proc
            proc.stdout = ["bili2vrc-id=BVtest\n"]
            return proc

        self.enterContext(patch.object(subprocess, "Popen", side_effect=popen))
        original_run = subprocess.run

        def run(cmd, *args, **kwargs):
            self.commands.append(cmd)
            if cmd[0] == "yt-dlp":
                urls = "BVtest\nhttps://example.invalid/video.mp4\nhttps://example.invalid/audio.m4a\n"
                return subprocess.CompletedProcess(cmd, 0, urls, "")
            return original_run(cmd, *args, **kwargs)

        self.enterContext(patch.object(subprocess, "run", side_effect=run))
        self.enterContext(patch.object(
            pipeline.process_controller, "run",
            side_effect=lambda cmd, timeout: subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
            ),
        ))

    def download(self, url, dest, **kwargs):
        shutil.copyfile(self.root / url.rsplit("/", 1)[-1], dest)
        return 0, ""

    def upload(self, path, key, filename, *args, **kwargs):
        self.uploads.append((Path(path).read_bytes(), filename))

    def process(self, *, compat=False, speed=1.0, youtube=False, captions=False):
        events = queue.Queue()
        with self.assertLogs("bili2vrchat", level="INFO") as logs:
            pipeline.run_process(
                url="https://youtu.be/fixture" if youtube else "https://www.bilibili.com/video/BVtest",
                format_id="123", key_phrase="", ttl=3600, compat_mode=compat, playback_speed=speed,
                bitrate_kbps=2000, encode_quality="balanced", encode_mode="vbr",
                scale_bitrate_with_speed=True, output_codec="h264", encode_crf=None,
                tonemap_hdr=False, tonemap_algorithm="mobius", embed_captions=captions,
                caption_lang="en", caption_font="", caption_ktv=captions, cookie_path=None,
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

        self.assertEqual(len(self.downloads), 1)

    def test_ytdlp_path_keeps_faststart(self):
        self.assertEqual(self.process(youtube=True)[-1]["type"], "result")
        pipeline.apply_faststart.assert_called_once()
        self.check_output(2)

    def test_bad_audio_retries_as_merged_download(self):
        def bad_audio(url, dest, **kwargs):
            shutil.copyfile(self.root / "video.mp4", dest)
            return 0, ""

        with patch.object(pipeline, "download_direct", side_effect=bad_audio):
            events = self.process(compat=True)
        self.assertIn("缺少有效音訊軌", str(events))
        self.assertEqual(len(self.downloads), 1)
        self.check_output(2)

    def test_failed_remux_retries_with_ytdlp(self):
        original = subprocess.run

        def fail_merge(cmd, *args, **kwargs):
            if cmd[0] == "ffmpeg" and "-map" in cmd and "copy" in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "broken input")
            return original(cmd, *args, **kwargs)

        with (
            patch.object(pipeline, "transcode_video", return_value=False),
            patch.object(subprocess, "run", side_effect=fail_merge),
        ):
            events = self.process(compat=True)
        self.assertEqual(events[-1]["type"], "result")
        self.assertEqual(len(self.downloads), 1)
        self.check_output(2)

    def test_backup_reapplies_speed(self):
        real = pipeline.transcode_video

        def fail_direct(*args, **kwargs):
            return False if kwargs["audio_src"] else real(*args, **kwargs)

        with patch.object(pipeline, "transcode_video", side_effect=fail_direct):
            events = self.process(speed=2)
        self.assertEqual(events[-1]["type"], "result")
        self.assertEqual(len(self.downloads), 1)
        cmd = self.downloads[0]
        self.assertTrue(all("123" in option for option in cmd[cmd.index("-f") + 1].split("/")))
        self.check_output(1)

    def test_invalid_output_never_uploaded(self):
        def video_only(src, dst, *args, **kwargs):
            shutil.copyfile(self.root / "video.mp4", dst)
            return True

        with patch.object(pipeline, "transcode_video", side_effect=video_only):
            events = self.process(compat=True)
        self.assertEqual(len(self.downloads), 1)
        self.assertEqual(events[-1]["type"], "error")
        self.assertIn("音訊", events[-1]["message"])
        self.assertFalse(self.uploads)

    def test_wrong_speed_output_never_uploaded(self):
        def ignore_speed(src, dst, *args, **kwargs):
            shutil.copyfile(self.root / "merged.mp4", dst)
            return True

        with patch.object(pipeline, "transcode_video", side_effect=ignore_speed):
            events = self.process(speed=2)
        self.assertIn("時長異常", events[-1]["message"])
        self.assertEqual(len(self.downloads), 1)
        self.assertFalse(self.uploads)

    def test_bad_container_cannot_skip_verification(self):
        self.backup_file = self.root / "broken.mp4"
        self.backup_file.write_bytes(b"invalid media")
        events = self.process(youtube=True)
        self.assertIn("ffprobe", events[-1]["message"])
        self.assertFalse(self.uploads)

    def test_invalid_backup_never_uploaded(self):
        self.backup_file = self.root / "audio.m4a"
        with patch.object(pipeline, "download_direct", return_value=(1, "failure")):
            events = self.process()
        self.assertIn("影像", events[-1]["message"])
        self.assertEqual(len(self.downloads), 1)
        self.assertFalse(self.uploads)

    def test_cancel_never_starts_backup(self):
        def cancelled(src, dst, *args, **kwargs):
            kwargs["cancel_event"].set()
            return False

        with patch.object(pipeline, "transcode_video", side_effect=cancelled):
            events = self.process(speed=2)
        self.assertIn("已取消", events[-1]["message"])
        self.assertFalse(self.downloads)
        self.assertFalse(self.uploads)

    def test_ktv_subtitles_and_speed(self):
        if not pipeline.ffmpeg_has_subtitles_filter():
            self.skipTest("FFmpeg lacks libass")

        def vtt(url, lang, folder, **kwargs):
            path = Path(folder) / "test.vtt"
            path.parent.mkdir()
            path.write_text(
                "WEBVTT\n\n00:00:00.000 --> 00:00:00.600\nFirst\n\n"
                "00:00:00.600 --> 00:00:01.200\nSecond\n\n"
                "00:00:01.200 --> 00:00:02.000\nThird\n", encoding="utf-8",
            )
            return str(path)

        real = pipeline.transcode_video
        ass = []

        def capture(*args, **kwargs):
            ass.append(Path(kwargs["subtitle_path"]).read_text(encoding="utf-8-sig"))
            return real(*args, **kwargs)

        with (
            patch.object(pipeline, "download_caption_vtt", side_effect=vtt),
            patch.object(pipeline, "transcode_video", side_effect=capture),
        ):
            events = self.process(youtube=True, speed=2, captions=True)
        self.assertEqual(events[-1]["type"], "result", events)
        self.assertIn(r"First\NSecond", ass[0])
        self.assertIn(r"Third\NSecond", ass[0])
        self.check_output(1)

    def test_failed_subtitles_never_upload_original(self):
        with (
            patch.object(pipeline, "ffmpeg_has_subtitles_filter", return_value=True),
            patch.object(pipeline, "download_caption_vtt", return_value=None),
        ):
            events = self.process(youtube=True, captions=True)
        self.assertEqual(events[-1]["type"], "error")
        self.assertFalse(self.uploads)

    def test_video_completion_immediately_announces_audio(self):
        def download(url, dest, **kwargs):
            result = self.download(url, dest)
            kwargs["progress"](100)
            return result

        with patch.object(pipeline, "download_direct", side_effect=download):
            events = self.process()
        messages = [e.get("message", "") for e in events]
        video = next(i for i, m in enumerate(messages) if "影像" in m and "100%" in m)
        self.assertIn("音訊（2/2）", messages[video+1])
        self.assertEqual(events[video+3]["step"], "verify")
        self.check_output(2)

    def test_two_consecutive_audio_stalls_use_backup(self):
        attempts = []

        def download(url, dest, **kwargs):
            attempts.append(Path(dest).name)
            if dest.endswith(".m4a"):
                return 1, "HTTP Error timeout: CDN stalled"
            return self.download(url, dest)

        with (
            patch.object(pipeline, "download_direct", side_effect=download),
            patch.object(pipeline, "BILIBILI_MAINLAND_HOSTS", ("example.invalid", "b.invalid", "c.invalid")),
        ):
            self.assertEqual(self.process()[-1]["type"], "result")
        self.assertEqual(attempts, ["video.mp4", "audio.m4a", "audio.m4a"])
        self.assertEqual(len(self.downloads), 1)
        self.check_output(2)
