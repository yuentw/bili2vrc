import queue
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from bili2vrc.api.routes.process import _sse_events
from bili2vrc.services.job_queue import JobQueue, QueuedJob
from bili2vrc.services.process_controller import ProcessController


class CancellationTests(unittest.TestCase):
    def test_quiet_stream_keeps_cancellation_available(self):
        events = Mock()
        events.get.side_effect = [queue.Empty, {"type": "error", "message": "已取消"}, None]
        stream = list(_sse_events(events, "test"))
        self.assertIn("started", stream[0])
        self.assertTrue(stream[1].startswith(":"))
        self.assertIn("已取消", stream[2])

    def test_cancel_queued_job_removes_cookie(self):
        jobs = JobQueue()
        with tempfile.TemporaryDirectory() as tmp:
            cookie = Path(tmp) / "cookie.txt"
            cookie.write_text("fixture")
            job = QueuedJob("queued", queue.Queue(), cookie_path=str(cookie))
            jobs._waiting.append(job)
            jobs._jobs_by_id[job.job_id] = job
            self.assertTrue(jobs.cancel(job.job_id))
            self.assertFalse(cookie.exists())
            self.assertEqual(jobs.queue_status()["total_count"], 0)
            self.assertEqual(job.event_queue.get_nowait()["message"], "已取消")
            self.assertIsNone(job.event_queue.get_nowait())

    def test_cancel_before_process_registration(self):
        controller = ProcessController()
        event = controller.begin("job")
        self.assertFalse(controller.cancel("other"))
        self.assertTrue(controller.cancel("job"))
        self.assertTrue(event.is_set())
        proc = Mock()
        proc.poll.return_value = None
        controller.register_proc(proc)
        proc.kill.assert_called_once()

    def test_cancel_running_captured_command(self):
        controller = ProcessController()
        event = controller.begin("job")
        registered = threading.Event()
        original = controller.register_proc
        results = []

        def register(proc):
            original(proc)
            registered.set()

        def execute():
            results.append(controller.run(
                [sys.executable, "-c", "import time; time.sleep(6)"], timeout=10,
            ))

        with patch.object(controller, "register_proc", side_effect=register):
            worker = threading.Thread(target=execute)
            worker.start()
            self.assertTrue(registered.wait(2))
            self.assertTrue(controller.cancel("job"))
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertTrue(event.is_set())
            self.assertNotEqual(results[0].returncode, 0)
