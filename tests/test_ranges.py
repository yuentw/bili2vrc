import io
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from bili2vrc.download import ranges


class Response(io.BytesIO):
    status = 206

    def __init__(self, data, content_range):
        super().__init__(data)
        self.headers = {"Content-Range": content_range}

    def readinto(self, buffer):
        if len(buffer) > ranges.BUFFER_SIZE:
            raise AssertionError("oversized read")
        return super().readinto(buffer)


class RangeTests(unittest.TestCase):
    def setUp(self):
        self.data = bytes(range(251)) * 10003
        self.dest = Path(self.enterContext(tempfile.TemporaryDirectory())) / "video.mp4"
        self.progress = []
        self.cancel = threading.Event()

    def download(self, mode="ok"):
        def respond(request, timeout):
            start, end = map(int, request.get_header("Range")[6:].split("-"))
            block = self.data[start:end + 1]
            if end and mode == "truncated":
                block = block[:-1]
            if end and mode == "wrong_range":
                start += 1
            return Response(block, f"bytes {start}-{end}/{len(self.data)}")

        def progress(percent):
            self.progress.append(percent)
            if mode == "cancel":
                self.cancel.set()

        with patch.object(ranges.urllib.request, "urlopen", side_effect=respond):
            return ranges.download_direct(
                "https://example.invalid/video", str(self.dest), referer="https://example.invalid",
                cancelled=self.cancel.is_set, progress=progress,
            )

    def test_bounded_reads_and_exact_content(self):
        self.assertEqual(self.download(), (0, ""))
        self.assertEqual(self.dest.read_bytes(), self.data)
        self.assertEqual(self.progress, sorted(set(self.progress)))
        self.assertEqual(self.progress[-1], 100)
        self.assertGreater(len(self.progress), ranges.BILIBILI_ARIA2_CONNECTIONS)

    def test_bad_response_never_publishes_partial_file(self):
        for mode in ("truncated", "wrong_range"):
            with self.subTest(mode=mode):
                self.assertNotEqual(self.download(mode)[0], 0)
                self.assertEqual(list(self.dest.parent.iterdir()), [])

    def test_cancel_during_read(self):
        self.assertEqual(self.download("cancel")[0], -1)
        self.assertEqual(list(self.dest.parent.iterdir()), [])

    def test_write_failure_is_not_silently_ignored(self):
        original = Path.open

        def fail_writes(path, mode, *args, **kwargs):
            if mode == "r+b":
                raise OSError("disk full")
            return original(path, mode, *args, **kwargs)

        with patch.object(Path, "open", fail_writes):
            self.assertEqual(self.download(), (1, "disk full"))
        self.assertEqual(list(self.dest.parent.iterdir()), [])

    def test_tiny_stream(self):
        self.data = b"x"
        self.assertEqual(self.download(), (0, ""))
        self.assertEqual(self.dest.read_bytes(), b"x")
