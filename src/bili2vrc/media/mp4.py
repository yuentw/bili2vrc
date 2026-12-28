import json
import math
import os
import subprocess
from dataclasses import dataclass


class MediaError(Exception):
    """A downloaded track or generated output is not usable."""


@dataclass(frozen=True)
class MediaInfo:
    duration: float
    has_audio: bool


def inspect_media(filepath: str, *, audio_only: bool = False, require_audio: bool = False) -> MediaInfo:
    """Check container metadata and stream types without decoding the entire movie."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-of", "json", "-show_entries",
             "format=duration:stream=codec_type,codec_name,width,height,channels,duration"
             ":stream_disposition=attached_pic", filepath],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        if result.returncode:
            raise MediaError("ffprobe 無法讀取檔案")
        info = json.loads(result.stdout)
        duration = float(info["format"]["duration"])
        if not math.isfinite(duration) or duration <= 0:
            raise MediaError("影片或音訊時長無效")
        video = audio = False
        for stream in info["streams"]:
            if stream.get("codec_name") in (None, "unknown"):
                continue
            track_duration = float(stream.get("duration", duration))
            if not math.isfinite(track_duration) or track_duration <= 0:
                continue
            if stream["codec_type"] == "video" and not stream.get("disposition", {}).get("attached_pic"):
                video |= stream.get("width", 0) > 0 and stream.get("height", 0) > 0
            if stream["codec_type"] == "audio":
                audio |= stream.get("channels", 0) > 0
        if not audio_only and not video:
            raise MediaError("缺少有效影像軌")
        if (audio_only or require_audio) and not audio:
            raise MediaError("缺少有效音訊軌")
        return MediaInfo(duration, audio)
    except subprocess.TimeoutExpired as exc:
        raise MediaError("ffprobe 驗證逾時") from exc
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise MediaError(f"無法驗證媒體資訊：{exc}") from exc


def verify_mp4(filepath: str) -> tuple[bool, str]:
    try:
        media = inspect_media(filepath)
        return True, f"驗證通過，時長 {media.duration:.2f} 秒"
    except MediaError as exc:
        return False, str(exc)


def apply_faststart(src: str, dst: str) -> bool:
    """ffmpeg -c copy -movflags +faststart"""
    try:
        result = subprocess.run(
            ["ffmpeg", "-i", src,
             "-c", "copy",
             "-movflags", "+faststart",
             "-y", dst],
            capture_output=True, timeout=300,
        )
        return result.returncode == 0 and os.path.isfile(dst)
    except Exception:
        return False


def probe_has_audio(filepath: str) -> bool:
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "quiet",
                "-select_streams", "a:0",
                "-show_entries", "stream=index",
                "-of", "csv=p=0",
                filepath,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        return result.returncode == 0 and bool(result.stdout.strip())
    except Exception:
        return False
