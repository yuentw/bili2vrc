"""Portable filter/encoder tests plus opt-in NVIDIA and Vulkan checks.

Set BILI2VRC_TEST_GPU=1 for the real NVENC and libplacebo tests.
"""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bili2vrc.encoding import hwaccel
from bili2vrc.media import transcode


class EncoderTests(unittest.TestCase):
    def test_tonemap_precedes_subtitles_and_speed(self):
        for algorithm in ("mobius", "bt.2390", "hable"):
            with self.subTest(algorithm=algorithm):
                filters = hwaccel.compose_video_filter(
                    1.5, hwaccel.software_encoder("h264"), tonemap_hdr=True,
                    tonemap_algorithm=algorithm, subtitle_filter="subtitles=test.ass",
                )
                self.assertIn(f"libplacebo=tonemapping={algorithm}", filters)
                self.assertLess(filters.index("libplacebo"), filters.index("subtitles"))
                self.assertLess(filters.index("subtitles"), filters.index("setpts"))

    def test_gpu_retry_keeps_separate_audio_and_speed(self):
        commands = []

        def run(cmd, **kwargs):
            commands.append(cmd)
            if "libx264" in cmd:
                Path(cmd[-1]).write_bytes(b"software output")
                return True, ""
            return False, "simulated hardware failure"

        encoders = [hwaccel._make_encoder("h264_nvenc"), hwaccel.software_encoder("h264")]
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(hwaccel, "get_encoders_to_try", return_value=encoders),
            patch.object(hwaccel, "probe_video_fps", return_value=30),
            patch.object(hwaccel, "decode_hwaccel_args", return_value=["-hwaccel", "auto"]),
            patch.object(transcode, "_run_ffmpeg_transcode", side_effect=run),
            self.assertLogs("bili2vrchat", level="WARNING"),
        ):
            self.assertTrue(transcode.transcode_video(
                "source.mp4", str(Path(folder) / "out.mp4"), lambda *_: None,
                audio_src="audio.m4a", output_codec="h264", playback_speed=2,
            ))
        self.assertEqual(len(commands), 3)
        self.assertNotIn("-hwaccel", commands[1])
        self.assertIn("libx264", commands[2])
        for cmd in commands:
            self.assertEqual([cmd[i+1] for i, arg in enumerate(cmd) if arg == "-i"],
                             ["source.mp4", "audio.m4a"])
            self.assertIn("[1:a:0]atempo=2", cmd[cmd.index("-filter_complex") + 1])


@unittest.skipUnless(os.getenv("BILI2VRC_TEST_GPU") == "1", "requires NVENC and Vulkan")
class HardwareTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.source = str(cls.folder / "hdr.mp4")
        cls.audio = str(cls.folder / "audio.m4a")
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi",
            "-i", "testsrc2=size=640x360:rate=30:duration=1",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=1",
            "-map", "0:v", "-pix_fmt", "yuv420p10le", "-c:v", "libx264",
            "-colorspace", "bt2020nc", "-color_primaries", "bt2020",
            "-color_trc", "smpte2084", cls.source,
            "-map", "1:a", "-c:a", "aac", cls.audio,
        ], check=True, timeout=30)

    def encode(self, codec, **kwargs):
        dst = str(self.folder / "output.mp4")
        # Do not allow a software encoder to mask a failed hardware path.
        encoder = hwaccel._make_encoder(f"{codec}_nvenc")
        with patch.object(hwaccel, "get_encoders_to_try", return_value=[encoder]):
            self.assertTrue(transcode.transcode_video(
                self.source, dst, lambda *_: None, audio_src=self.audio,
                output_codec=codec, **kwargs,
            ))
        streams = json.loads(subprocess.check_output([
            "ffprobe", "-v", "error", "-show_streams", "-of", "json", dst,
        ]))["streams"]
        self.assertEqual([s["codec_name"] for s in streams], [codec, "aac"])
        return streams[0]

    def test_nvenc_h264_and_av1(self):
        for codec in ("h264", "av1"):
            with self.subTest(codec=codec):
                self.encode(codec)

    def test_pq_to_sdr(self):
        for algorithm in ("mobius", "bt.2390", "hable"):
            with self.subTest(algorithm=algorithm):
                video = self.encode("h264", tonemap_hdr=True, tonemap_algorithm=algorithm)
                for key in ("color_space", "color_primaries", "color_transfer"):
                    self.assertEqual(video.get(key), "bt709", key)
