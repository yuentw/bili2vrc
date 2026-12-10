"""Download → transcode → R2 upload pipeline (runs in background thread)."""

import concurrent.futures
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request

from bili2vrc import config
from bili2vrc.constants import (
    BILIBILI_ARIA2_CONNECTIONS,
    BILIBILI_CDN_ATTEMPTS,
    BILIBILI_MAINLAND_HOSTS,
    BILIBILI_OVERSEAS_HOSTS,
    BILIBILI_RANGE_CHUNK_TIMEOUT,
    BILIBILI_RANGE_PROBE_TIMEOUT,
    clamp_playback_speed,
)
from bili2vrc.download.cookies import get_cookie_args
from bili2vrc.download.ytdlp import get_aria2c_cmd, get_ytdlp_js_args, should_use_aria2c
from bili2vrc.encoding import hwaccel
from bili2vrc.media.captions import (
    download_caption_vtt,
    ffmpeg_has_subtitles_filter,
    is_caption_lang,
    probe_video_size,
    selected_caption_font,
    write_youtube_style_ass,
)
from bili2vrc.media.mp4 import apply_faststart, verify_mp4
from bili2vrc.media.transcode import transcode_video
from bili2vrc.services.process_controller import process_controller
from bili2vrc.storage import r2
from bili2vrc.utils.formatting import format_size
from bili2vrc.utils.platform import detect_platform

logger = logging.getLogger("bili2vrchat")


def run_process(
    url: str,
    format_id: str,
    key_phrase: str,
    ttl: int,
    compat_mode: bool,
    playback_speed: float,
    bitrate_kbps: int,
    encode_quality: str,
    encode_mode: str,
    scale_bitrate_with_speed: bool,
    output_codec: str,
    encode_crf: int | None,
    tonemap_hdr: bool,
    tonemap_algorithm: str,
    embed_captions: bool,
    caption_lang: str,
    caption_font: str,
    caption_ktv: bool,
    cookie_path: str | None,
    job_id: str,
    cancel_event: threading.Event,
    event_queue: queue.Queue,
) -> None:
    """在子執行緒中執行；用 event_queue 回傳進度事件"""

    output_path = None
    video_piece = None
    audio_piece = None
    caption_dir = None
    register_proc = process_controller.register_proc

    def emit(step: str, message: str, **extra):
        logger.info("[%s] %s", step, message)
        event_queue.put({"type": "status", "step": step, "message": message, **extra})

    def emit_error(msg: str):
        logger.error("%s", msg)
        event_queue.put({"type": "error", "message": msg})

    def emit_result(url_str: str):
        logger.info("result url=%s", url_str)
        event_queue.put({"type": "result", "url": url_str})

    def cancelled() -> bool:
        return cancel_event.is_set()

    def abort_if_cancelled() -> bool:
        if cancelled():
            emit_error("已取消")
            return True
        return False

    try:
        logger.info(
            "process start: job=%s url=%s format_id=%s ttl=%s compat=%s speed=%sx mode=%s quality=%s bitrate=%skbps scale_speed=%s tonemap_hdr=%s tonemap_algo=%s captions=%s lang=%s font=%s ktv=%s",
            job_id, url, format_id, ttl, compat_mode, clamp_playback_speed(playback_speed),
            encode_mode, encode_quality, bitrate_kbps, scale_bitrate_with_speed, tonemap_hdr, tonemap_algorithm,
            embed_captions, caption_lang, caption_font, caption_ktv,
        )
        if abort_if_cancelled():
            return

        emit("info", "取得影片資訊...")
        cookie_args = get_cookie_args(cookie_path)

        id_cmd = ["yt-dlp", "--get-id", "--no-playlist", *get_ytdlp_js_args(), *cookie_args, url]
        id_result = subprocess.run(
            id_cmd, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30,
        )
        if abort_if_cancelled():
            return
        video_id = id_result.stdout.strip() or "video"
        video_id = re.sub(r'[\\/:*?"<>|]', "_", video_id)

        output_path = os.path.join(config.TEMP_DIR, f"{video_id}.mp4")
        logger.info("video_id=%s output=%s", video_id, output_path)

        def remove_download_leftovers(keep_finished: bool) -> None:
            for name in os.listdir(config.TEMP_DIR):
                if not name.startswith(video_id):
                    continue
                fragment_path = os.path.join(config.TEMP_DIR, name)
                if name.endswith(".aria2"):
                    try:
                        os.remove(fragment_path[: -len(".aria2")])
                    except OSError:
                        pass
                incomplete = (
                    name == os.path.basename(output_path)
                    or name.endswith((".part", ".ytdl", ".tmp", ".aria2"))
                    or os.path.isfile(fragment_path + ".aria2")
                )
                if keep_finished and not incomplete:
                    try:
                        if os.path.getsize(fragment_path) > 0:
                            continue
                    except OSError:
                        pass
                try:
                    os.remove(fragment_path)
                except OSError:
                    pass

        def stream_ytdlp(cmd: list[str]) -> tuple[int, str]:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            register_proc(proc)
            problem = ""
            for line in proc.stdout:
                if cancelled():
                    proc.terminate()
                    return -1, ""
                line = line.strip()
                if not line:
                    continue
                logger.info("yt-dlp: %s", line)
                if "[download]" in line and "%" in line:
                    match = re.search(r"([\d.]+)%\s+of\s+([\d.]+\w+)\s+at\s+([\d.]+\w+/s)", line)
                    if match:
                        pct, total, speed = match.group(1), match.group(2), match.group(3)
                        event_queue.put({
                            "type": "status",
                            "step": "download",
                            "message": f"下載中  {pct}%  |  {total}  @  {speed}",
                        })
                    else:
                        match2 = re.search(r"([\d.]+)%", line)
                        if match2:
                            event_queue.put({
                                "type": "status",
                                "step": "download",
                                "message": f"下載中  {match2.group(1)}%",
                            })
                elif "[Merger]" in line or "Merging formats" in line:
                    emit("merge", "合併音訊與影像...")
                elif "has already been downloaded" in line:
                    emit("download", "找到暫存檔，略過下載")
                elif "[ffmpeg]" in line:
                    emit("merge", "後製處理 (ffmpeg)...")
                elif (
                    line.startswith("[")
                    or "ERROR" in line
                    or "WARNING" in line
                    or "Retry" in line
                ):
                    if "Error" in line or "WARNING" in line:
                        problem = line
                    event_queue.put({
                        "type": "status",
                        "step": "download",
                        "message": line[:300],
                    })
            proc.wait()
            if cancelled():
                return -1, ""
            return proc.returncode or 0, problem

        remove_download_leftovers(False)

        is_bilibili = detect_platform(url) == "bilibili"
        use_aria2 = should_use_aria2c(url) and not is_bilibili
        logger.info(
            "download: aria2c=%s platform=%s format_id=%s",
            use_aria2, detect_platform(url), format_id,
        )
        if is_bilibili:
            emit("download", f"B 站分段下載，{BILIBILI_ARIA2_CONNECTIONS} 段同時進行...")
        elif use_aria2:
            emit("download", "偵測到 aria2c，啟用 16 執行緒加速下載...")
        else:
            emit("download", "開始下載...")

        downloaded = False
        if is_bilibili:
            page_referer = url if "bilibili.com" in url else "https://www.bilibili.com/"
            video_piece = os.path.join(config.TEMP_DIR, f"{video_id}.video.mp4")
            audio_piece = os.path.join(config.TEMP_DIR, f"{video_id}.audio.m4a")
            resolve_cmd = [
                "yt-dlp", "-g",
                "-f", f"{format_id}+bestaudio[ext=m4a]/bestaudio",
                "--no-playlist",
                *get_ytdlp_js_args(),
                *cookie_args,
                url,
            ]
            resolve_result = None
            try:
                resolve_result = subprocess.run(
                    resolve_cmd, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=60,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                logger.warning("bilibili url resolve failed: %s", exc)
            direct_urls = []
            if resolve_result is not None and resolve_result.returncode == 0:
                direct_urls = [
                    line.strip() for line in resolve_result.stdout.splitlines()
                    if line.strip().startswith("http")
                ]
            elif resolve_result is not None:
                resolve_err = (resolve_result.stderr or "").strip().splitlines()
                logger.warning(
                    "bilibili url resolve failed: %s",
                    resolve_err[-1] if resolve_err else resolve_result.returncode,
                )

            def is_relay(raw_url: str) -> bool:
                parsed = urllib.parse.urlsplit(raw_url)
                hostname = (parsed.hostname or "").lower()
                os_value = (urllib.parse.parse_qs(parsed.query).get("os") or [""])[0].lower()
                return (
                    hostname.startswith("mcdn.")
                    or ".mcdn." in hostname
                    or parsed.path.lower().startswith("/v1/resource/")
                    or os_value == "mcdn"
                )

            def with_host(raw_url: str, host: str | None) -> str:
                if not host or is_relay(raw_url):
                    return raw_url
                parsed = urllib.parse.urlsplit(raw_url)
                return urllib.parse.urlunsplit((parsed.scheme, host, parsed.path, parsed.query, ""))

            host_candidates: list[str | None] = []
            if direct_urls:
                video_host = (urllib.parse.urlsplit(direct_urls[0]).hostname or "").lower()
                overseas = (
                    video_host in BILIBILI_OVERSEAS_HOSTS
                    or video_host.endswith(".akamaized.net")
                    or "akam" in video_host
                )
                if is_relay(direct_urls[0]):
                    host_candidates = [None]
                elif overseas:
                    host_candidates = list(BILIBILI_MAINLAND_HOSTS)
                elif video_host in BILIBILI_MAINLAND_HOSTS:
                    host_candidates = [video_host] + [
                        host for host in BILIBILI_MAINLAND_HOSTS if host != video_host
                    ]
                else:
                    host_candidates = [None]

            def download_direct(target_url: str, dest: str) -> tuple[int, str]:
                # aria2c's first request has no Range, so these CDNs never answer
                # and it stays at 0B with one connection. Ask for the length with
                # Range first, then fetch each slice.
                request_headers = {
                    "Referer": page_referer,
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/131.0.0.0 Safari/537.36"
                    ),
                }
                probe_request = urllib.request.Request(
                    target_url,
                    headers={**request_headers, "Range": "bytes=0-0"},
                )
                try:
                    with urllib.request.urlopen(probe_request, timeout=BILIBILI_RANGE_PROBE_TIMEOUT) as probe_response:
                        content_range = probe_response.headers.get("Content-Range") or ""
                        probe_response.read(1)
                except urllib.error.HTTPError as exc:
                    return exc.code, f"HTTP Error {exc.code}: {exc.reason}"
                except Exception as exc:
                    return 1, f"HTTP Error timeout: {exc}"

                total_text = content_range.rsplit("/", 1)[-1] if "/" in content_range else ""
                if not total_text.isdigit():
                    return 1, "HTTP Error 567: no content range"
                total_bytes = int(total_text)
                if total_bytes <= 0:
                    return 1, "HTTP Error 567: empty file"

                marker_path = dest + ".aria2"
                try:
                    with open(marker_path, "wb") as marker_file:
                        marker_file.write(b"")
                    with open(dest, "wb") as dest_file:
                        if total_bytes > 1:
                            dest_file.seek(total_bytes - 1)
                            dest_file.write(b"\0")
                except OSError as exc:
                    return 1, str(exc)

                connection_count = min(BILIBILI_ARIA2_CONNECTIONS, total_bytes)
                chunk_size = (total_bytes + connection_count - 1) // connection_count
                byte_ranges: list[tuple[int, int]] = []
                cursor = 0
                while cursor < total_bytes:
                    end_byte = min(total_bytes - 1, cursor + chunk_size - 1)
                    byte_ranges.append((cursor, end_byte))
                    cursor = end_byte + 1

                received_bytes = 0
                last_percent = -1
                received_lock = threading.Lock()
                chunk_errors: list[str] = []

                def fetch_chunk(byte_range: tuple[int, int]) -> None:
                    nonlocal received_bytes, last_percent
                    if chunk_errors or cancelled():
                        return
                    start_byte, chunk_end = byte_range
                    chunk_request = urllib.request.Request(
                        target_url,
                        headers={**request_headers, "Range": f"bytes={start_byte}-{chunk_end}"},
                    )
                    try:
                        with urllib.request.urlopen(chunk_request, timeout=BILIBILI_RANGE_CHUNK_TIMEOUT) as chunk_response:
                            payload = chunk_response.read()
                    except urllib.error.HTTPError as exc:
                        chunk_errors.append(f"HTTP Error {exc.code}: {exc.reason}")
                        return
                    except Exception as exc:
                        chunk_errors.append(f"HTTP Error timeout: {exc}")
                        return
                    expected_bytes = chunk_end - start_byte + 1
                    if len(payload) != expected_bytes:
                        chunk_errors.append(f"HTTP Error 567: short read {len(payload)}/{expected_bytes}")
                        return
                    with open(dest, "r+b") as dest_file:
                        dest_file.seek(start_byte)
                        dest_file.write(payload)
                    with received_lock:
                        received_bytes += len(payload)
                        percent = int(received_bytes * 100 / total_bytes)
                        if percent != last_percent:
                            last_percent = percent
                            event_queue.put({
                                "type": "status",
                                "step": "download",
                                "message": f"下載中  {percent}%",
                            })

                with concurrent.futures.ThreadPoolExecutor(max_workers=connection_count) as pool:
                    concurrent.futures.wait([
                        pool.submit(fetch_chunk, byte_range) for byte_range in byte_ranges
                    ])

                if cancelled():
                    return -1, ""
                if chunk_errors:
                    for leftover in (dest, marker_path):
                        try:
                            os.remove(leftover)
                        except OSError:
                            pass
                    return 1, chunk_errors[0]
                try:
                    os.remove(marker_path)
                except OSError:
                    pass
                return 0, ""

            for host_index, host in enumerate(host_candidates, start=1):
                if cancelled():
                    emit_error("已取消")
                    return
                original_host = (urllib.parse.urlsplit(direct_urls[0]).hostname or "").lower()
                if host and (host_index > 1 or host != original_host):
                    emit(
                        "download",
                        f"改走大陸節點 {host}（{host_index}/{len(host_candidates)}）...",
                    )
                logger.info(
                    "bilibili cdn host %s/%s %s",
                    host_index, len(host_candidates), host or original_host,
                )
                remove_download_leftovers(True)

                pieces = [(direct_urls[0], video_piece)]
                if len(direct_urls) > 1:
                    pieces.append((direct_urls[1], audio_piece))
                piece_failed = False
                cdn_rejected = False
                for raw_url, dest in pieces:
                    if (
                        os.path.isfile(dest)
                        and os.path.getsize(dest) > 0
                        and not os.path.isfile(dest + ".aria2")
                    ):
                        emit("download", "找到暫存檔，略過下載")
                        continue
                    exit_code, piece_problem = download_direct(with_host(raw_url, host), dest)
                    if exit_code == -1:
                        emit_error("已取消")
                        return
                    if exit_code != 0 or not os.path.isfile(dest):
                        piece_failed = True
                        cdn_rejected = any(
                            token in piece_problem for token in ("403", "567", "timeout", "timed out")
                        )
                        logger.error(
                            "bilibili piece failed: host=%s exit=%s detail=%s",
                            host, exit_code, piece_problem,
                        )
                        break
                if piece_failed:
                    if cdn_rejected:
                        continue
                    break

                emit("merge", "合併音訊與影像...")
                if len(direct_urls) > 1:
                    merge = subprocess.run(
                        [
                            "ffmpeg", "-y", "-i", video_piece, "-i", audio_piece,
                            "-c", "copy", "-map", "0:v:0", "-map", "1:a:0",
                            "-movflags", "+faststart", output_path,
                        ],
                        capture_output=True, text=True,
                        encoding="utf-8", errors="replace",
                    )
                else:
                    merge = subprocess.run(
                        [
                            "ffmpeg", "-y", "-i", video_piece,
                            "-c", "copy", "-movflags", "+faststart", output_path,
                        ],
                        capture_output=True, text=True,
                        encoding="utf-8", errors="replace",
                    )
                if merge.returncode == 0 and os.path.isfile(output_path):
                    for piece_path in (video_piece, audio_piece):
                        if os.path.isfile(piece_path):
                            try:
                                os.remove(piece_path)
                            except OSError:
                                pass
                    downloaded = True
                    break
                logger.error("bilibili merge failed: %s", (merge.stderr or "")[-500:])
                break

        if not downloaded:
            # A rejected Bilibili host keeps failing on the same URL. Fail that
            # attempt quickly, then extract again so the next host can be used.
            dl_cmd = [
                "yt-dlp",
                "-f", f"{format_id}+bestaudio[ext=m4a]/bestaudio",
                "--merge-output-format", "mp4",
                "--no-playlist",
                "--newline",
                *get_ytdlp_js_args(),
                "--retries", "1" if is_bilibili else "15",
                "--fragment-retries", "1" if is_bilibili else "15",
                "--retry-sleep", "3",
                "--fixup", "force",
                *cookie_args,
                "-o", output_path,
                url,
            ]

            if use_aria2:
                aria2c_exe = get_aria2c_cmd()
                dl_cmd += [
                    "--external-downloader", aria2c_exe,
                    "--external-downloader-args",
                    "aria2c:-x 16 -s 16 -k 1M --min-split-size=1M"
                    " --max-connection-per-server=16"
                    " --retry-wait=3 --max-tries=15",
                ]
            elif is_bilibili:
                # Backup CDN answers HTTP 567 without Range.
                dl_cmd += ["--add-headers", "Range:bytes=0-", "--concurrent-fragments", "1"]
            else:
                dl_cmd += ["--concurrent-fragments", "4"]

            cdn_attempts = BILIBILI_CDN_ATTEMPTS if is_bilibili else 1
            last_problem = ""
            for attempt in range(1, cdn_attempts + 1):
                if cancelled():
                    emit_error("已取消")
                    return
                if attempt > 1:
                    emit(
                        "download",
                        f"B 站 CDN 拒絕，重新取得位址（{attempt}/{cdn_attempts}）...",
                    )
                remove_download_leftovers(True)
                attempt_cmd = list(dl_cmd)
                if is_bilibili and attempt > 1:
                    attempt_cmd += ["--no-overwrites"]
                exit_code, last_problem = stream_ytdlp(attempt_cmd)
                if exit_code == -1:
                    emit_error("已取消")
                    return
                if exit_code == 0 and os.path.isfile(output_path):
                    break
                cdn_rejected = "403" in last_problem or "567" in last_problem
                logger.error(
                    "download failed: exit=%s video_id=%s attempt=%s/%s detail=%s",
                    exit_code, video_id, attempt, cdn_attempts, last_problem,
                )
                if is_bilibili and cdn_rejected and attempt < cdn_attempts:
                    continue
                if last_problem:
                    emit_error(f"yt-dlp 下載失敗：{last_problem[:300]}")
                else:
                    emit_error("yt-dlp 下載失敗，請檢查網址或 cookie")
                return

        if not os.path.isfile(output_path):
            emit_error("下載完成但找不到輸出檔案")
            return

        file_size = os.path.getsize(output_path)
        emit("download", f"下載完成  ({format_size(file_size)})")

        if abort_if_cancelled():
            return

        emit("verify", "驗證影片完整性...")
        verify_ok, verify_msg = verify_mp4(output_path)
        emit("verify", verify_msg)
        if not verify_ok:
            logger.warning("verify failed: %s", verify_msg)

        if abort_if_cancelled():
            return

        caption_ass = None
        caption_fonts_dir = None
        burn_captions = bool(embed_captions)
        if burn_captions and detect_platform(url) != "youtube":
            emit("captions", "非 YouTube，略過字幕")
            burn_captions = False
        if burn_captions:
            lang = (caption_lang or "").strip()
            if not is_caption_lang(lang):
                emit_error("字幕語言無效，未上傳")
                return
            if not ffmpeg_has_subtitles_filter():
                emit_error("ffmpeg 沒有 subtitles 濾鏡，無法燒錄字幕，未上傳")
                return
            emit("captions", f"下載字幕（{lang}）...")
            caption_dir = os.path.join(config.TEMP_DIR, f"{video_id}_caps")
            vtt_path = download_caption_vtt(
                url,
                lang,
                caption_dir,
                cookie_args=cookie_args,
                ytdlp_js_args=get_ytdlp_js_args(),
            )
            if abort_if_cancelled():
                return
            if not vtt_path:
                emit_error("找不到這條字幕，未上傳")
                return
            play_width, play_height = probe_video_size(output_path)
            caption_ass = os.path.join(caption_dir, "captions.ass")
            font_name, caption_fonts_dir, font_path = selected_caption_font(caption_font)
            if (caption_font or "").strip() and font_path is None:
                logger.warning("caption font missing, using default: %s", caption_font)
            if not write_youtube_style_ass(
                vtt_path,
                caption_ass,
                play_width=play_width,
                play_height=play_height,
                font_name=font_name,
                font_path=font_path,
                ktv=bool(caption_ktv),
            ):
                emit_error("字幕是空的，未上傳")
                return
            if caption_ktv and font_path:
                emit("captions", f"KTV 字幕（{font_name}），將燒進畫面")
            elif caption_ktv:
                emit("captions", "KTV 字幕，將同時顯示下一句")
            elif font_path:
                emit("captions", f"字幕字型 {font_name}，將燒進畫面")
            else:
                emit("captions", "字幕已套用 YouTube 樣式，將燒進畫面")

        speed = clamp_playback_speed(playback_speed)
        effective_codec = config.normalize_output_codec(output_codec, compat_mode=compat_mode)
        needs_transcode = (
            compat_mode
            or abs(speed - 1.0) > 1e-6
            or effective_codec in ("av1", "h265")
            or tonemap_hdr
            or bool(caption_ass)
        )

        if needs_transcode:
            tonemap_note = " + HDR→SDR" if tonemap_hdr else ""
            if compat_mode and abs(speed - 1.0) > 1e-6:
                emit("reencode", f"VRChat 相容模式 + 時間拉伸 {speed}x{tonemap_note}...")
            elif compat_mode:
                emit("reencode", f"重新編碼為 H.264 VRChat相容模式{tonemap_note}...")
            elif abs(speed - 1.0) > 1e-6:
                emit("stretch", f"時間拉伸 {speed}x（保留音高）{tonemap_note}...")
            elif tonemap_hdr:
                codec_label = config.OUTPUT_CODEC_LABELS.get(
                    effective_codec, effective_codec.upper(),
                )
                algo_label = hwaccel.TONEMAP_ALGORITHM_LABELS.get(
                    tonemap_algorithm, tonemap_algorithm,
                )
                emit(
                    "reencode",
                    f"HDR→SDR ({algo_label}) 並重新編碼為 {codec_label}...",
                )
            else:
                codec_label = config.OUTPUT_CODEC_LABELS.get(
                    effective_codec, effective_codec.upper(),
                )
                emit("reencode", f"重新編碼為 {codec_label}...")

            if compat_mode:
                suffix = "_compat.mp4"
            elif abs(speed - 1.0) > 1e-6:
                suffix = "_stretch.mp4"
            elif tonemap_hdr:
                suffix = f"_{effective_codec}_sdr.mp4"
            elif caption_ass:
                suffix = f"_{effective_codec}_sub.mp4"
            else:
                suffix = f"_{effective_codec}.mp4"
            out_path = output_path.replace(".mp4", suffix)
            ok = transcode_video(
                output_path,
                out_path,
                emit,
                output_codec=effective_codec,
                playback_speed=speed,
                bitrate_kbps=bitrate_kbps,
                encode_quality=encode_quality,
                encode_mode=encode_mode,
                encode_crf=encode_crf,
                scale_bitrate_with_speed=scale_bitrate_with_speed,
                tonemap_hdr=tonemap_hdr,
                tonemap_algorithm=tonemap_algorithm,
                subtitle_path=caption_ass,
                subtitle_fonts_dir=caption_fonts_dir,
                cancel_event=cancel_event,
                register_proc=register_proc,
            )
            if cancelled():
                emit_error("已取消")
                return
            if ok:
                os.remove(output_path)
                output_path = out_path
                file_size = os.path.getsize(output_path)
                done_step = "stretch" if abs(speed - 1.0) > 1e-6 and not compat_mode else "reencode"
                emit(done_step, f"處理完成  ({format_size(file_size)})")
            else:
                if caption_ass:
                    logger.error("caption burn-in failed; abort upload")
                    emit_error("字幕燒錄失敗，未上傳")
                    return
                if abs(speed - 1.0) > 1e-6:
                    logger.error("speed stretch failed; abort upload")
                    emit_error("時間拉伸失敗（未套用倍速）。請重試，或改選 H264 輸出模式再試")
                    return
                fail_msg = "⚠ 處理失敗，使用原始檔案上傳"
                logger.warning("transcode fallback to original: %s", output_path)
                emit("reencode" if compat_mode else "stretch", fail_msg)
        else:
            logger.info("faststart: %s", os.path.basename(output_path))
            emit("faststart", "準備頁面播放 (faststart)...")
            fs_path = output_path.replace(".mp4", "_fs.mp4")
            if apply_faststart(output_path, fs_path):
                os.remove(output_path)
                output_path = fs_path
                file_size = os.path.getsize(output_path)
                emit("faststart", f"faststart 完成  ({format_size(file_size)})")
            else:
                emit("faststart", "(faststart 略過，使用原始檔案)")

        if abort_if_cancelled():
            return

        emit("presign", "準備 R2 上傳...")

        safe_key = key_phrase.strip() if key_phrase else ""
        filename_encoded = urllib.parse.quote(os.path.basename(output_path))

        try:
            r2_key, key_err = r2.resolve_object_key(safe_key)
            if key_err:
                emit_error(key_err)
                return
            expires_val = r2.expires_value_for_ttl(ttl)
        except RuntimeError as exc:
            emit_error(str(exc))
            return
        except Exception as exc:
            logger.exception("r2 prepare failed")
            emit_error(f"R2 設定錯誤：{exc}")
            return

        logger.info("r2 upload prepare: key=%s size=%s", r2_key, format_size(file_size))

        emit("upload", "上傳至 Cloudflare R2...")

        def on_upload_progress(uploaded: int, total: int) -> None:
            pct = int(uploaded / total * 100) if total > 0 else 0
            emit(
                "upload",
                f"上傳至 R2  {pct}%  ({format_size(uploaded)} / {format_size(total)})",
            )

        try:
            r2.upload_file(
                output_path,
                r2_key,
                filename_encoded,
                expires_val,
                on_progress=on_upload_progress,
                cancel_event=cancel_event,
            )
        except InterruptedError:
            emit_error("已取消")
            return
        except Exception as exc:
            logger.exception("r2 upload failed")
            emit_error(f"上傳失敗：{exc}")
            return

        final_url = r2.build_object_url(r2_key)
        logger.info("process complete: %s", final_url)
        emit("done", f"上傳完成！{r2.ttl_notice(ttl)}")
        emit_result(final_url)

    except Exception as exc:
        logger.exception("process error: %s", exc)
        emit_error(f"意外錯誤：{exc}")

    finally:
        for piece_path in (output_path, video_piece, audio_piece):
            if not piece_path:
                continue
            for suffix in ("", ".part", ".ytdl", ".aria2", ".tmp"):
                leftover = piece_path + suffix
                if not os.path.isfile(leftover):
                    continue
                try:
                    os.remove(leftover)
                    logger.debug("temp removed: %s", leftover)
                except Exception as exc:
                    logger.warning("temp cleanup failed: %s (%s)", leftover, exc)
        if cookie_path and os.path.isfile(cookie_path):
            try:
                os.remove(cookie_path)
                logger.debug("cookie temp removed: %s", cookie_path)
            except Exception as exc:
                logger.warning("cookie temp cleanup failed: %s (%s)", cookie_path, exc)
        if caption_dir and os.path.isdir(caption_dir):
            shutil.rmtree(caption_dir, ignore_errors=True)
        process_controller.clear(job_id)
        event_queue.put(None)
