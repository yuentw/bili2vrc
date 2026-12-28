"""Bounded-memory HTTP range downloads for Bilibili media streams."""

import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from http.client import HTTPException
from pathlib import Path

from bili2vrc.constants import (
    BILIBILI_ARIA2_CONNECTIONS,
    BILIBILI_RANGE_CHUNK_TIMEOUT,
    BILIBILI_RANGE_PROBE_TIMEOUT,
)

BUFFER_SIZE = 256 * 1024


def download_direct(
    url: str,
    dest: str,
    *,
    referer: str,
    cancelled: Callable[[], bool],
    progress: Callable[[int], None],
) -> tuple[int, str]:
    """Publish only complete streams. A failed CDN can be retried independently."""
    headers = {
        "Referer": referer,
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
    }

    def request(start: int, end: int, timeout: int):
        req = urllib.request.Request(url, headers={**headers, "Range": f"bytes={start}-{end}"})
        return urllib.request.urlopen(req, timeout=timeout)

    stop = threading.Event()
    lock = threading.Lock()
    received = 0
    last_percent = -1
    partial = Path(dest + ".part")

    def probe_size() -> int:
        with request(0, 0, BILIBILI_RANGE_PROBE_TIMEOUT) as probe:
            match = re.fullmatch(r"bytes 0-0/([1-9]\d*)", probe.headers.get("Content-Range", ""))
            if probe.status != 206 or not match or not probe.read(1):
                raise ValueError("invalid range probe")
            return int(match[1])

    def fetch(start: int, end: int) -> None:
        nonlocal received, last_percent, last_activity
        if cancelled() or stop.is_set():
            return
        with request(start, end, BILIBILI_RANGE_CHUNK_TIMEOUT) as response:
            expected = f"bytes {start}-{end}/{total}"
            if response.status != 206 or response.headers.get("Content-Range") != expected:
                raise ValueError("invalid content range")
            offset = start
            while offset <= end and not stop.is_set() and not cancelled():
                # read1 returns available bytes even if a slow peer trickles data.
                data = response.read1(min(BUFFER_SIZE, end - offset + 1))
                if not data:
                    raise ValueError("short read")
                with lock:
                    # A cancelled worker may outlive this attempt until its socket
                    # times out. Never let it touch a closed file or a later retry.
                    if stop.is_set() or cancelled():
                        return
                    output.seek(offset)
                    output.write(data)
                    offset += len(data)
                    received += len(data)
                    last_activity = time.monotonic()
                    percent = min(99, received * 100 // total)
                    if percent != last_percent:
                        last_percent = percent
                        progress(percent)

    def wait_for(tasks, timeout):
        pending = set(tasks)
        while pending:
            if cancelled():
                raise InterruptedError("cancelled")
            done, pending = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
            for task in done:
                task.result()
            if pending and time.monotonic() - last_activity > timeout:
                raise TimeoutError("CDN stalled")

    pool = ThreadPoolExecutor(max_workers=BILIBILI_ARIA2_CONNECTIONS)
    try:
        if cancelled():
            return -1, ""
        last_activity = time.monotonic()
        probe = pool.submit(probe_size)
        wait_for([probe], BILIBILI_RANGE_PROBE_TIMEOUT)
        total = probe.result()
        span = (total + BILIBILI_ARIA2_CONNECTIONS - 1) // BILIBILI_ARIA2_CONNECTIONS
        with partial.open("wb") as output:
            output.truncate(total)
        with partial.open("r+b") as output:
            last_activity = time.monotonic()
            try:
                tasks = [
                    pool.submit(fetch, start, min(start + span, total) - 1)
                    for start in range(0, total, span)
                ]
                wait_for(tasks, BILIBILI_RANGE_CHUNK_TIMEOUT)
            finally:
                with lock:
                    stop.set()

        if cancelled():
            return -1, ""
        if received != total:
            raise ValueError("incomplete stream")
        os.replace(partial, dest)
        progress(100)
        return 0, ""
    except InterruptedError:
        return -1, ""
    except urllib.error.HTTPError as exc:
        exc.close()
        return exc.code, f"HTTP Error {exc.code}: {exc.reason}"
    except (urllib.error.URLError, TimeoutError, ConnectionError, HTTPException) as exc:
        return 1, f"HTTP Error timeout: {exc}"
    except ValueError as exc:
        return 1, f"HTTP Error 567: {exc}"
    except OSError as exc:
        return 1, str(exc)
    finally:
        stop.set()
        pool.shutdown(wait=False, cancel_futures=True)
        partial.unlink(missing_ok=True)
