"""Bounded-memory HTTP range downloads for Bilibili media streams."""

import os
import re
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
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

    def fetch(start: int, end: int) -> None:
        nonlocal received, last_percent
        if cancelled() or stop.is_set():
            return
        with request(start, end, BILIBILI_RANGE_CHUNK_TIMEOUT) as response:
            expected = f"bytes {start}-{end}/{total}"
            if response.status != 206 or response.headers.get("Content-Range") != expected:
                raise ValueError("invalid content range")
            remaining = end - start + 1
            buffer = memoryview(bytearray(min(BUFFER_SIZE, remaining)))
            with partial.open("r+b") as output:
                output.seek(start)
                while remaining and not cancelled() and not stop.is_set():
                    size = response.readinto(buffer[:remaining])
                    if not size:
                        raise ValueError("short read")
                    output.write(buffer[:size])
                    remaining -= size
                    with lock:
                        received += size
                        percent = received * 100 // total
                        if percent != last_percent:
                            last_percent = percent
                            progress(percent)

    try:
        if cancelled():
            return -1, ""
        with request(0, 0, BILIBILI_RANGE_PROBE_TIMEOUT) as probe:
            match = re.fullmatch(r"bytes 0-0/([1-9]\d*)", probe.headers.get("Content-Range", ""))
            if probe.status != 206 or not match or not probe.read(1):
                raise ValueError("invalid range probe")
            total = int(match[1])

        with partial.open("wb") as output:
            output.truncate(total)
        workers = min(BILIBILI_ARIA2_CONNECTIONS, total)
        span = (total + workers - 1) // workers
        with ThreadPoolExecutor(max_workers=workers) as pool:
            tasks = [
                pool.submit(fetch, start, min(start + span, total) - 1)
                for start in range(0, total, span)
            ]
            try:
                for task in as_completed(tasks):
                    task.result()
            finally:
                stop.set()

        if cancelled():
            return -1, ""
        if received != total:
            raise ValueError("incomplete stream")
        os.replace(partial, dest)
        return 0, ""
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
        partial.unlink(missing_ok=True)
