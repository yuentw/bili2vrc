"""Download → transcode → R2 upload pipeline (runs in background thread)."""

import logging
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse

from bili2vrc import config
from bili2vrc.constants import (
    BILIBILI_ARIA2_CONNECTIONS,
    BILIBILI_CDN_ATTEMPTS,
    BILIBILI_MAINLAND_HOSTS,
    BILIBILI_OVERSEAS_HOSTS,
    clamp_playback_speed,
)
from bili2vrc.download.cookies import get_cookie_args
from bili2vrc.download.ranges import download_direct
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
from bili2vrc.media.mp4 import MediaError, apply_faststart, inspect_media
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

    workspace = None
    started = stage_start = time.perf_counter()
    stage = "setup"
    durations: dict[str, float] = {}

    def start_stage(name: str) -> None:
        nonlocal stage, stage_start
        now = time.perf_counter()
        durations[stage] = durations.get(stage, 0.0) + now - stage_start
        stage, stage_start = name, now

    register_proc = process_controller.register_proc

    def emit(step: str, message: str, **extra):
        logger.info("[%s] %s", step, message)
        event_queue.put({"type": "status", "step": step, "message": message, **extra})

    def emit_error(msg: str):
        logger.error("%s", msg)
        event_queue.put({"type": "error", "message": "已取消" if cancelled() else msg})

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

    def merge_original(video: str, audio: str | None, dst: str) -> bool:
        start_stage("merge")
        emit("merge", "合併音訊與影像...")
        cmd = ["ffmpeg", "-y", "-i", video]
        if audio:
            cmd += ["-i", audio, "-map", "0:v:0", "-map", "1:a:0"]
        cmd += ["-c", "copy", "-movflags", "+faststart", dst]
        try:
            result = process_controller.run(cmd, timeout=300)
        except subprocess.TimeoutExpired:
            logger.warning("bilibili merge timed out")
            return False
        if result.returncode == 0 and os.path.isfile(dst):
            return True
        logger.error("bilibili merge failed: %s", (result.stderr or "")[-500:])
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

        # Local paths are independent of the media ID returned during download.
        workspace = tempfile.mkdtemp(prefix="job-", dir=config.TEMP_DIR)
        raw_path = os.path.join(workspace, "source.mp4")
        video_id = job_id
        cookie_args = get_cookie_args(cookie_path)
        start_stage("download")

        def download_progress(track: str, percent: int) -> None:
            event_queue.put({
                "type": "status",
                "step": "download",
                "message": f"B 站{track}下載中  {percent}%",
            })

        def stream_ytdlp(cmd: list[str]) -> tuple[int, str]:
            nonlocal video_id
            with subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            ) as proc:
                register_proc(proc)
                problem = ""
                for line in proc.stdout:
                    if cancelled():
                        proc.terminate()
                        return -1, ""
                    line = line.strip()
                    if not line:
                        continue
                    if line.startswith("bili2vrc-id="):
                        video_id = line.partition("=")[2] or job_id
                        continue
                    logger.info("yt-dlp: %s", line)
                    if "[download]" in line and "%" in line:
                        if is_bilibili and re.search(r"\b100(?:\.0+)?%", line):
                            emit("download", "yt-dlp 已完成一個檔案，等待其餘影音或合併…")
                            continue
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
                        if "Error" in line or "ERROR" in line or "WARNING" in line:
                            problem = line
                        event_queue.put({
                            "type": "status",
                            "step": "download",
                            "message": line[:300],
                        })
            if cancelled():
                return -1, ""
            return proc.returncode or 0, problem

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

        speed = clamp_playback_speed(playback_speed)
        effective_codec = config.normalize_output_codec(output_codec, compat_mode=compat_mode)
        needs_transcode = (
            compat_mode
            or abs(speed - 1.0) > 1e-6
            or effective_codec in ("av1", "h265")
            or tonemap_hdr
        )
        direct_source = False
        video_piece = os.path.join(workspace, "video.mp4")
        audio_input = None
        audio_piece = os.path.join(workspace, "audio.m4a")
        # Every fallback must keep the selected video, even without M4A audio.
        format_selector = f"{format_id}+bestaudio[ext=m4a]/{format_id}+bestaudio/{format_id}"
        direct_urls = []
        if is_bilibili:
            page_referer = url if "bilibili.com" in url else "https://www.bilibili.com/"
            start_stage("resolve")
            resolve_cmd = [
                "yt-dlp", "--get-id", "-g",
                "-f", format_selector,
                "--no-playlist",
                *get_ytdlp_js_args(),
                *cookie_args,
                url,
            ]
            resolve_result = None
            try:
                resolve_result = process_controller.run(resolve_cmd, timeout=60)
            except (OSError, subprocess.TimeoutExpired) as exc:
                logger.warning("bilibili url resolve failed: %s", exc)
            if resolve_result is not None and resolve_result.returncode == 0:
                # --get-id and -g share a single extraction, with the ID first.
                first_line = resolve_result.stdout.partition("\n")[0].strip()
                if first_line and not first_line.startswith("http"):
                    video_id = first_line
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

            start_stage("download")
            consecutive_timeouts = 0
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

                pieces = [(direct_urls[0], video_piece)]
                if len(direct_urls) > 1:
                    pieces.append((direct_urls[1], audio_piece))
                piece_failed = False
                cdn_rejected = False
                for index, (raw_url, dest) in enumerate(pieces, 1):
                    if abort_if_cancelled():
                        return
                    kind = "影像" if index == 1 else "音訊"
                    label = f"{kind}（{index}/{len(pieces)}）"
                    if os.path.isfile(dest):
                        emit("download", f"{label}已完成，沿用暫存檔")
                        continue
                    emit("download", f"正在連線取得 B 站{label}…")
                    exit_code, piece_problem = download_direct(
                        with_host(raw_url, host), dest, referer=page_referer,
                        cancelled=cancelled,
                        progress=lambda pct, track=label: download_progress(track, pct),
                    )
                    if cancelled() or exit_code == -1:
                        emit_error("已取消")
                        return
                    if exit_code != 0 or not os.path.isfile(dest):
                        piece_failed = True
                        timed_out = "timeout" in piece_problem or "timed out" in piece_problem
                        consecutive_timeouts = consecutive_timeouts + 1 if timed_out else 0
                        cdn_rejected = any(
                            token in piece_problem for token in ("403", "567", "timeout", "timed out")
                        )
                        logger.error(
                            "bilibili piece failed: host=%s exit=%s detail=%s",
                            host, exit_code, piece_problem,
                        )
                        break
                    consecutive_timeouts = 0
                if piece_failed:
                    if cdn_rejected and consecutive_timeouts < 2:
                        continue
                    break

                if abort_if_cancelled():
                    return
                audio_input = audio_piece if len(direct_urls) > 1 else None
                direct_source = True
                break

        def download_with_ytdlp() -> bool:
            start_stage("download")
            if is_bilibili:
                emit("download", "改用 yt-dlp 下載 B 站影音…")
            # A rejected Bilibili host keeps failing on the same URL. Fail that
            # attempt quickly, then extract again so the next host can be used.
            dl_cmd = [
                "yt-dlp",
                "-f", format_selector,
                "--merge-output-format", "mp4",
                "--no-playlist",
                "--newline", "--no-quiet", "--no-simulate",
                "--print", "video:bili2vrc-id=%(id)s",
                *get_ytdlp_js_args(),
                "--retries", "1" if is_bilibili else "15",
                "--fragment-retries", "1" if is_bilibili else "15",
                "--retry-sleep", "3",
                "--fixup", "force",
                *cookie_args,
                "-o", raw_path,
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
                    return False
                if attempt > 1:
                    emit(
                        "download",
                        f"B 站 CDN 拒絕，重新取得位址（{attempt}/{cdn_attempts}）...",
                    )
                # Keep completed tracks across retries but never accept a failed merge.
                for name in os.listdir(workspace):
                    path = os.path.join(workspace, name)
                    if path == raw_path or name.endswith((".part", ".ytdl", ".tmp")):
                        os.remove(path)
                attempt_cmd = list(dl_cmd)
                if is_bilibili and attempt > 1:
                    attempt_cmd += ["--no-overwrites"]
                exit_code, last_problem = stream_ytdlp(attempt_cmd)
                if exit_code == -1:
                    emit_error("已取消")
                    return False
                if exit_code == 0 and os.path.isfile(raw_path):
                    return True
                cdn_rejected = "403" in last_problem or "567" in last_problem
                logger.error(
                    "download failed: exit=%s job=%s attempt=%s/%s detail=%s",
                    exit_code, job_id, attempt, cdn_attempts, last_problem,
                )
                if is_bilibili and cdn_rejected and attempt < cdn_attempts:
                    continue
                if last_problem:
                    emit_error(f"yt-dlp 下載失敗：{last_problem[:300]}")
                else:
                    emit_error("yt-dlp 下載失敗，請檢查網址或 cookie")
                return False
            return False

        expect_audio = len(direct_urls) > 1

        def process_source(source_path: str, audio_input: str | None, direct_source: bool) -> str | None:
            output_path = raw_path
            start_stage("verify")
            emit("verify", "驗證下載的影音軌...")
            source = inspect_media(source_path, require_audio=expect_audio and audio_input is None)
            if abort_if_cancelled():
                return
            if audio_input:
                inspect_media(audio_input, audio_only=True)
            if abort_if_cancelled():
                return
            file_size = os.path.getsize(source_path)
            if audio_input:
                file_size += os.path.getsize(audio_input)
            emit("download", f"下載完成  ({format_size(file_size)})")

            caption_ass = None
            caption_fonts_dir = None
            burn_captions = bool(embed_captions)
            if burn_captions and detect_platform(url) != "youtube":
                emit("captions", "非 YouTube，略過字幕")
                burn_captions = False
            if burn_captions:
                start_stage("captions")
                lang = (caption_lang or "").strip()
                if not is_caption_lang(lang):
                    emit_error("字幕語言無效，未上傳")
                    return
                if not ffmpeg_has_subtitles_filter():
                    emit_error("ffmpeg 沒有 subtitles 濾鏡，無法燒錄字幕，未上傳")
                    return
                emit("captions", f"下載字幕（{lang}）...")
                caption_dir = os.path.join(workspace, "captions")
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
                play_width, play_height = probe_video_size(source_path)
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

            if needs_transcode or caption_ass:
                start_stage("transcode")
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
                out_path = os.path.join(workspace, "source" + suffix)
                ok = transcode_video(
                    source_path,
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
                    audio_src=audio_input,
                    source_has_audio=source.has_audio,
                    subtitle_path=caption_ass,
                    subtitle_fonts_dir=caption_fonts_dir,
                    cancel_event=cancel_event,
                    register_proc=register_proc,
                )
                if cancelled():
                    emit_error("已取消")
                    return
                if ok:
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
                        raise MediaError("時間拉伸失敗（未套用倍速）")
                    if direct_source and not merge_original(source_path, audio_input, raw_path):
                        raise MediaError("原始音訊與影像合併失敗")
                    fail_msg = "⚠ 處理失敗，使用原始檔案上傳"
                    logger.warning("transcode fallback to original: %s", output_path)
                    emit("reencode" if compat_mode else "stretch", fail_msg)
            elif direct_source:
                if not merge_original(source_path, audio_input, raw_path):
                    raise MediaError("原始音訊與影像合併失敗")
            else:
                start_stage("faststart")
                logger.info("faststart: %s", os.path.basename(output_path))
                emit("faststart", "準備頁面播放 (faststart)...")
                fs_path = os.path.join(workspace, "source_fs.mp4")
                if apply_faststart(output_path, fs_path):
                    output_path = fs_path
                    file_size = os.path.getsize(output_path)
                    emit("faststart", f"faststart 完成  ({format_size(file_size)})")
                else:
                    emit("faststart", "(faststart 略過，使用原始檔案)")

            if abort_if_cancelled():
                return

            start_stage("verify_output")
            emit("verify", "上傳前驗證輸出影片...")
            final = inspect_media(output_path, require_audio=source.has_audio or bool(audio_input))
            expected = source.duration / speed
            if abs(final.duration - expected) > max(0.5, expected * 0.02):
                raise MediaError(f"輸出時長異常（預期 {expected:.2f} 秒，實際 {final.duration:.2f} 秒）")
            emit("verify", f"輸出驗證通過，時長 {final.duration:.2f} 秒")
            return output_path

        # Retry a bad direct source once with a fresh, merged yt-dlp download.
        # The yt-dlp path retains its own bounded HTTP/CDN retries.
        while True:
            if abort_if_cancelled():
                return
            if not direct_source and not download_with_ytdlp():
                return
            if abort_if_cancelled():
                return
            source_path = video_piece if direct_source else raw_path
            try:
                output_path = process_source(source_path, audio_input, direct_source)
            except MediaError as exc:
                if abort_if_cancelled():
                    return
                if not direct_source:
                    emit_error(f"{exc}，未上傳")
                    return
                logger.warning("direct media failed, retrying with yt-dlp: %s", exc)
                emit("download", f"{exc}，改用 yt-dlp 重新下載...")
                direct_source = False
                audio_input = None
                continue
            if not output_path or abort_if_cancelled():
                return
            break

        # Release intermediate tracks before the network upload.
        for path in {source_path, video_piece, audio_piece}:
            if path and path != output_path and os.path.isfile(path):
                try:
                    os.remove(path)
                except OSError:
                    logger.debug("defer temp cleanup: %s", path)
        start_stage("upload")
        file_size = os.path.getsize(output_path)
        emit("presign", "準備 R2 上傳...")

        safe_key = key_phrase.strip() if key_phrase else ""
        filename = video_id + os.path.basename(output_path).removeprefix("source")
        filename_encoded = urllib.parse.quote(filename, safe="")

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

        if abort_if_cancelled():
            return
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
        if abort_if_cancelled():
            return
        logger.exception("process error: %s", exc)
        emit_error(f"意外錯誤：{exc}")

    finally:
        start_stage("cleanup")
        if workspace:
            shutil.rmtree(workspace, ignore_errors=True)
        if cookie_path and os.path.isfile(cookie_path):
            try:
                os.remove(cookie_path)
                logger.debug("cookie temp removed: %s", cookie_path)
            except Exception as exc:
                logger.warning("cookie temp cleanup failed: %s (%s)", cookie_path, exc)
        start_stage("finished")
        logger.info(
            "timings job=%s %s total=%.3fs", job_id,
            " ".join(f"{name}={seconds:.3f}s" for name, seconds in durations.items()),
            stage_start - started,
        )
        process_controller.clear(job_id)
        event_queue.put(None)
