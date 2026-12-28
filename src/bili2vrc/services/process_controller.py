import subprocess
import threading


class ProcessController:
    """追蹤進行中的下載/轉檔任務，支援取消並終止子進程"""

    def __init__(self):
        self._lock = threading.Lock()
        self._job_id: str | None = None
        self._cancel_event: threading.Event | None = None
        self._procs: list[subprocess.Popen] = []

    def begin(self, job_id: str, cancel_event: threading.Event | None = None) -> threading.Event:
        with self._lock:
            self._stop_procs()
            self._job_id = job_id
            self._cancel_event = cancel_event or threading.Event()
            self._procs = []
            return self._cancel_event

    def register_proc(self, proc: subprocess.Popen) -> None:
        with self._lock:
            if self._cancel_event and self._cancel_event.is_set():
                self._kill_proc(proc)
            else:
                self._procs.append(proc)

    def run(self, cmd: list[str], *, timeout: float) -> subprocess.CompletedProcess:
        """Run a captured job step with the same cancellation as streaming commands."""
        with subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        ) as proc:
            self.register_proc(proc)
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise
            return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)

    def cancel(self, job_id: str | None = None) -> bool:
        with self._lock:
            if job_id and self._job_id != job_id:
                return False
            if not self._job_id:
                return False
            if self._cancel_event:
                self._cancel_event.set()
            self._stop_procs()
            return True

    def clear(self, job_id: str) -> None:
        with self._lock:
            if self._job_id == job_id:
                self._job_id = None
                self._cancel_event = None
                self._procs = []

    def _stop_procs(self) -> None:
        for proc in self._procs:
            self._kill_proc(proc)
        self._procs = []

    def _kill_proc(self, proc: subprocess.Popen) -> None:
        # The thread that owns the Popen context reaps the child. Never wait
        # inside the cancellation request while the queue lock is held.
        if proc.poll() is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass


process_controller = ProcessController()
