# RECOVERED: reconstructed from CPython 3.12 bytecode
import errno, json, math, os, re, stat, subprocess, sys, tempfile, threading, time
from enum import Enum
from pathlib import Path
from loguru import logger
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from webdriver_manager.chrome import ChromeDriverManager
from src.module.model import ChannelInfo
from src.task_runtime import (
    TaskStopped,
    current_run_context,
    register_driver,
    run_owned_process,
    wait_interruptibly,
)
from src.video_loop_transition import create_dissolve_loop_playlist


FFPROBE_MAX_ATTEMPTS = 3
FFPROBE_RETRY_DELAY_SECONDS = 0.25
FFPROBE_DIAGNOSTIC_LIMIT = 500


class FFprobeErrorCategory(str, Enum):
    FILE_NOT_FOUND = "FILE_NOT_FOUND"
    FILE_NOT_READY = "FILE_NOT_READY"
    TRANSIENT = "TRANSIENT"
    INVALID_MEDIA = "INVALID_MEDIA"
    PERMISSION_ERROR = "PERMISSION_ERROR"
    IO_ERROR = "IO_ERROR"
    FFPROBE_NOT_FOUND = "FFPROBE_NOT_FOUND"
    UNKNOWN_FFPROBE_ERROR = "UNKNOWN_FFPROBE_ERROR"


class FFprobeError(RuntimeError):
    """A duration-read failure with stable, sanitized diagnostics."""

    def __init__(
        self,
        category: FFprobeErrorCategory,
        path: str | Path,
        *,
        reason: str,
        exists: bool,
        size: int | None,
        exit_code: int | None = None,
        stderr: str = "",
        attempt: int = 1,
    ) -> None:
        self.category = category
        self.path = str(path)
        self.reason = reason
        self.exists = exists
        self.size = size
        self.exit_code = exit_code
        self.stderr = stderr
        self.attempt = attempt
        detail = stderr or reason
        super().__init__(
            "Cannot read media metadata: "
            f"category={category.value} path={self.path!r} exists={exists} "
            f"size={size} ffprobe_exit={exit_code} attempt={attempt} "
            f"reason={detail!r}"
        )


_FFPROBE_TRANSIENT_MARKERS = (
    "resource temporarily unavailable",
    "temporarily unavailable",
    "sharing violation",
    "being used by another process",
    "device or resource busy",
    "text file busy",
)
_FFPROBE_INVALID_MEDIA_MARKERS = (
    "invalid data found when processing input",
    "moov atom not found",
    "invalid container",
    "could not find codec parameters",
)
_FFPROBE_NOT_FOUND_MARKERS = (
    "no such file or directory",
    "file not found",
)
_FFPROBE_PERMISSION_MARKERS = ("permission denied", "access is denied")
_FFPROBE_IO_MARKERS = ("input/output error", "i/o error")
_FFPROBE_SECRET_RE = re.compile(
    r"(?i)\b(authorization|cookie|sapisidhash|sessiontoken|token)\b"
    r"\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|\S+)"
)


def _sanitize_ffprobe_text(value, *, limit: int = FFPROBE_DIAGNOSTIC_LIMIT) -> str:
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    compact = " ".join(str(value or "").split())
    compact = _FFPROBE_SECRET_RE.sub(lambda match: f"{match.group(1)}=<redacted>", compact)
    if len(compact) > limit:
        return compact[:limit] + "..."
    return compact


def _classify_ffprobe_stderr(stderr: str) -> FFprobeErrorCategory:
    lowered = stderr.lower()
    if any(marker in lowered for marker in _FFPROBE_NOT_FOUND_MARKERS):
        return FFprobeErrorCategory.FILE_NOT_FOUND
    if any(marker in lowered for marker in _FFPROBE_PERMISSION_MARKERS):
        return FFprobeErrorCategory.PERMISSION_ERROR
    if any(marker in lowered for marker in _FFPROBE_TRANSIENT_MARKERS):
        return FFprobeErrorCategory.TRANSIENT
    if any(marker in lowered for marker in _FFPROBE_INVALID_MEDIA_MARKERS):
        return FFprobeErrorCategory.INVALID_MEDIA
    if any(marker in lowered for marker in _FFPROBE_IO_MARKERS):
        return FFprobeErrorCategory.IO_ERROR
    return FFprobeErrorCategory.UNKNOWN_FFPROBE_ERROR


def _classify_filesystem_error(exc: OSError) -> FFprobeErrorCategory:
    if isinstance(exc, PermissionError):
        return FFprobeErrorCategory.PERMISSION_ERROR
    if exc.errno in {errno.EAGAIN, errno.EBUSY, errno.ETXTBSY}:
        return FFprobeErrorCategory.TRANSIENT
    return FFprobeErrorCategory.IO_ERROR


def _logged_ffprobe_error(error: FFprobeError) -> FFprobeError:
    logger.error("{}", error)
    return error


def _raise_or_retry_ffprobe(
    error: FFprobeError,
    *,
    attempt: int,
    max_attempts: int,
    retry_delay: float,
    sleep,
) -> None:
    retryable = error.category in {
        FFprobeErrorCategory.FILE_NOT_READY,
        FFprobeErrorCategory.TRANSIENT,
    }
    if retryable and attempt < max_attempts:
        logger.warning(
            "FFprobe temporary failure: category={} path={} exists={} size={} "
            "ffprobe_exit={} attempt={}/{} reason={}",
            error.category.value,
            error.path,
            error.exists,
            error.size,
            error.exit_code,
            attempt,
            max_attempts,
            error.stderr or error.reason,
        )
        sleep(max(0.0, retry_delay))
        return
    logger.error("{}", error)
    raise error


def get_video_duration(
    input_file,
    *,
    max_attempts: int = FFPROBE_MAX_ATTEMPTS,
    retry_delay: float = FFPROBE_RETRY_DELAY_SECONDS,
    sleep=wait_interruptibly,
) -> float:
    """Return a positive duration or raise :class:`FFprobeError`.

    Only zero-length/not-ready files and explicitly temporary ffprobe errors
    are retried. Permanent or unknown failures fail immediately.
    """
    path = Path(input_file)
    attempts = max(1, int(max_attempts))

    for attempt in range(1, attempts + 1):
        try:
            file_stat = path.stat()
        except FileNotFoundError as exc:
            raise _logged_ffprobe_error(FFprobeError(
                FFprobeErrorCategory.FILE_NOT_FOUND,
                path,
                reason="path does not exist",
                exists=False,
                size=None,
                attempt=attempt,
            )) from exc
        except OSError as exc:
            error = FFprobeError(
                _classify_filesystem_error(exc),
                path,
                reason=_sanitize_ffprobe_text(exc),
                exists=True,
                size=None,
                attempt=attempt,
            )
            _raise_or_retry_ffprobe(
                error,
                attempt=attempt,
                max_attempts=attempts,
                retry_delay=retry_delay,
                sleep=sleep,
            )
            continue

        if not stat.S_ISREG(file_stat.st_mode):
            raise _logged_ffprobe_error(FFprobeError(
                FFprobeErrorCategory.FILE_NOT_FOUND,
                path,
                reason="path is not a regular file",
                exists=True,
                size=None,
                attempt=attempt,
            ))

        size = file_stat.st_size
        if size <= 0:
            error = FFprobeError(
                FFprobeErrorCategory.FILE_NOT_READY,
                path,
                reason="file size is zero",
                exists=True,
                size=size,
                attempt=attempt,
            )
            _raise_or_retry_ffprobe(
                error,
                attempt=attempt,
                max_attempts=attempts,
                retry_delay=retry_delay,
                sleep=sleep,
            )
            continue

        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "json",
            str(path),
        ]
        try:
            completed = run_owned_process(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except TaskStopped:
            raise
        except FileNotFoundError as exc:
            raise _logged_ffprobe_error(FFprobeError(
                FFprobeErrorCategory.FFPROBE_NOT_FOUND,
                path,
                reason="ffprobe executable was not found",
                exists=True,
                size=size,
                attempt=attempt,
            )) from exc
        except subprocess.CalledProcessError as exc:
            stderr = _sanitize_ffprobe_text(exc.stderr)
            error = FFprobeError(
                _classify_ffprobe_stderr(stderr),
                path,
                reason="ffprobe exited with an error",
                exists=True,
                size=size,
                exit_code=exc.returncode,
                stderr=stderr,
                attempt=attempt,
            )
            _raise_or_retry_ffprobe(
                error,
                attempt=attempt,
                max_attempts=attempts,
                retry_delay=retry_delay,
                sleep=sleep,
            )
            continue
        except PermissionError as exc:
            raise _logged_ffprobe_error(FFprobeError(
                FFprobeErrorCategory.PERMISSION_ERROR,
                path,
                reason=_sanitize_ffprobe_text(exc),
                exists=True,
                size=size,
                attempt=attempt,
            )) from exc
        except OSError as exc:
            raise _logged_ffprobe_error(FFprobeError(
                FFprobeErrorCategory.IO_ERROR,
                path,
                reason=_sanitize_ffprobe_text(exc),
                exists=True,
                size=size,
                attempt=attempt,
            )) from exc

        try:
            result = completed.stdout
            if isinstance(result, bytes):
                result = result.decode("utf-8", errors="replace")
            data = json.loads(result)
        except json.JSONDecodeError as exc:
            raise _logged_ffprobe_error(FFprobeError(
                FFprobeErrorCategory.UNKNOWN_FFPROBE_ERROR,
                path,
                reason=f"ffprobe returned invalid JSON: {_sanitize_ffprobe_text(exc)}",
                exists=True,
                size=size,
                exit_code=completed.returncode,
                attempt=attempt,
            )) from exc
        try:
            duration = float(data["format"]["duration"])
        except (KeyError, TypeError, ValueError) as exc:
            raise _logged_ffprobe_error(FFprobeError(
                FFprobeErrorCategory.INVALID_MEDIA,
                path,
                reason=f"ffprobe did not return a valid duration: {_sanitize_ffprobe_text(exc)}",
                exists=True,
                size=size,
                exit_code=completed.returncode,
                attempt=attempt,
            )) from exc
        if not math.isfinite(duration) or duration <= 0:
            raise _logged_ffprobe_error(FFprobeError(
                FFprobeErrorCategory.INVALID_MEDIA,
                path,
                reason=f"ffprobe returned non-positive duration {duration!r}",
                exists=True,
                size=size,
                exit_code=completed.returncode,
                attempt=attempt,
            ))
        return duration

    raise AssertionError("unreachable ffprobe retry state")


def calculate_total_seconds(iso_duration):
    if not iso_duration:
        logger.error("Video chưa được public!!!")
        return 0
    pattern = re.compile(r"P(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)")
    match = pattern.match(iso_duration)
    if not match:
        return "Invalid ISO 8601 duration format"
    hours = int(match.group(1)) if match.group(1) else 0
    minutes = int(match.group(2)) if match.group(2) else 0
    seconds = int(match.group(3)) if match.group(3) else 0
    total_seconds = hours * 3600 + minutes * 60 + seconds
    return total_seconds


pass
pass
def multiply_audio(input_file: str, output_file: str, times: int, extra_minutes=0, video_duration_seconds=None) -> None:
    """
    Super-fast version: no filters, no temp files.
    - Computes total target duration.
    - Uses -stream_loop to repeat input and -t to trim exactly.
    - Copies compatible MP3 audio without re-encoding; otherwise encodes MP3.
    - If video_duration_seconds is provided, trims the final audio to match video duration.
    """
    if times < 1:
        raise ValueError("Times must be >= 1")
    if extra_minutes < 0:
        raise ValueError("Extra minutes must be >= 0")
    src = input_file
    dst = output_file
    dur = get_video_duration(src)
    if dur <= 0:
        raise RuntimeError("Input duration is zero or could not be read.")
    extra_seconds = extra_minutes * 60
    if video_duration_seconds is not None and video_duration_seconds > 0:
        total_seconds = video_duration_seconds
    else:
        total_seconds = times * (dur + extra_seconds)
    needed_copies = math.ceil(total_seconds / dur)
    stream_loop = max(0, needed_copies - 1)
    base_cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-stats", "-y", "-stream_loop", str(stream_loop), "-i", src, "-t", f"{total_seconds:.6f}"]
    # Match TV Automation's copy-first preparation. The MP3 muxer validates
    # the source codec; AAC/OPUS/etc. fall back to encoding a real MP3.
    if Path(dst).suffix.casefold() == ".mp3":
        cmd_copy = base_cmd + ["-map", "0:a:0", "-vn", "-c:a", "copy", dst]
        try:
            run_owned_process(cmd_copy, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            return
        except subprocess.CalledProcessError:
            logger.debug("Audio cannot be copied into MP3; encoding the selected audio stream")
    cmd_reencode = base_cmd + ["-map", "0:a:0", "-vn", "-c:a", "libmp3lame", "-q:a", "2", dst]
    run_owned_process(cmd_reencode, check=True)


VIDEO_EXTENSIONS = {".avi", ".flv", ".m4v", ".mkv", ".mov", ".webm", ".mp4"}
AUDIO_EXTENSIONS = {
    ".aac",
    ".ac3",
    ".aif",
    ".aiff",
    ".alac",
    ".amr",
    ".ape",
    ".caf",
    ".eac3",
    ".flac",
    ".m4a",
    ".mka",
    ".mp2",
    ".mp3",
    ".oga",
    ".ogg",
    ".opus",
    ".wav",
    ".wma",
}
# The manual Audio Path field historically accepted MP4 files as audio sources.
# Keep those media containers compatible while sharing all real audio formats
# with the folder based workflows.
AUDIO_INPUT_EXTENSIONS = AUDIO_EXTENSIONS | {".m4v", ".mov", ".mp4", ".webm"}

_QSV_PROBE_LOCK = threading.Lock()
_QSV_AVAILABLE: bool | None = None
DEFAULT_VIDEO_BITRATE = "4M"
DEFAULT_VIDEO_MAXRATE = "5M"
DEFAULT_VIDEO_BUFSIZE = "8M"


def _video_quality_args(*, qsv: bool, video_bitrate: str | None) -> list[str]:
    """Return balanced VBR settings while preserving an explicit override."""
    del qsv  # Both encoders use the same bounded average bitrate.
    if video_bitrate:
        return ["-b:v", video_bitrate]
    return [
        "-b:v", DEFAULT_VIDEO_BITRATE,
        "-maxrate", DEFAULT_VIDEO_MAXRATE,
        "-bufsize", DEFAULT_VIDEO_BUFSIZE,
    ]


def has_working_h264_qsv() -> bool:
    """Return whether this machine can actually initialize Intel QSV encoding.

    Listing ``h264_qsv`` is not enough: the FFmpeg build may contain the encoder
    while the machine has no compatible GPU/driver.  Probe one tiny in-memory
    frame once per application run and cache the result.
    """
    global _QSV_AVAILABLE
    if _QSV_AVAILABLE is not None:
        return _QSV_AVAILABLE

    with _QSV_PROBE_LOCK:
        if _QSV_AVAILABLE is not None:
            return _QSV_AVAILABLE
        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=size=64x64:rate=1",
            "-frames:v", "1", "-vf", "format=nv12",
            "-c:v", "h264_qsv", "-f", "null", os.devnull,
        ]
        try:
            run_owned_process(
                command,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            _QSV_AVAILABLE = True
            logger.info("Intel QSV H.264 encoder is available")
        except (OSError, subprocess.SubprocessError):
            _QSV_AVAILABLE = False
            logger.info("Intel QSV unavailable; using CPU libx264")
        return _QSV_AVAILABLE


def list_media_files(folder: str, extensions: set[str]) -> list[Path]:
    """Return sorted media files (by name) directly inside `folder`."""
    folder_path = Path(normalize_path(folder))
    if not folder_path.exists() or not folder_path.is_dir():
        return []
    files = [
        p
        for p in folder_path.iterdir()
        if p.is_file() and p.suffix.lower() in extensions
    ]
    return sorted(files, key=lambda p: p.name.lower())


pass
pass
def build_intermittent_audio(
    music_file: str,
    audio_out: str,
    play_sec: float = 3.0,
    mute_sec: float = 7.0,
    lead_mute_sec: float = 3.0,
) -> float:
    """
    Build a gated (intermittent) audio track spanning the whole music length.

    The track starts with `lead_mute_sec` seconds of silence, then repeats
    `play_sec` seconds audible followed by `mute_sec` seconds silent for the
    whole music length; the final `play_sec` seconds (after `lead_mute_sec`)
    are always audible.

    Returns the music duration in seconds (dùng làm thời lượng đích khi mux —
    video gốc sẽ được loop cho bằng thời lượng này).
    """
    dur = get_video_duration(music_file)
    if not dur or dur <= 0:
        raise RuntimeError(f"Could not read music duration: {music_file}")
    lead = max(0.0, float(lead_mute_sec))
    cycle = play_sec + mute_sec
    tail_start = max(lead, dur - play_sec)
    if lead > 0:
        # Guard t < lead first because FFmpeg mod(negative, cycle) is negative,
        # which would otherwise satisfy lt(mod(...), play_sec).
        volume_expr = (
            f"if(lt(t,{lead}),0,"
            f"if(lt(mod(t-{lead},{cycle}),{play_sec}),1,"
            f"if(gte(t,{tail_start}),1,0)))"
        )
    else:
        volume_expr = f"if(lt(mod(t,{cycle}),{play_sec}),1,if(gte(t,{tail_start}),1,0))"
    filter_complex = f"[0:a]volume=volume='{volume_expr}':eval=frame[aud]"
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-stats", "-y", "-stream_loop", "-1", "-i", music_file,
        "-filter_complex", filter_complex, "-map", "[aud]", "-t", f"{dur:.6f}",
        "-c:a", "aac", "-b:a", "192k", audio_out,
    ]
    run_owned_process(cmd, check=True)
    return dur


pass
pass
pass
def mux_audio_into_video(video_file: str, audio_file: str, video_out: str, duration: float | None = None, video_bitrate: str | None = None, overlay_png: str | None = None, *, loop_transition: bool = False, channel_name: str | None = None, corner_interval: float = 600.0) -> None:
    """
    Nén clip gốc 1 lần rồi loop cho bằng `duration` và ghép `audio_file`.

    Vì clip gốc được lặp lại để phủ 2-3 tiếng, dung lượng file (do đó thời gian
    upload) tỉ lệ với bitrate của clip. Ở đây clip ngắn được nén xuống
    `video_bitrate` (giữ nguyên độ phân giải) MỘT lần — rất nhanh vì clip ngắn —
    sau đó loop-copy nên file dài 2-3 tiếng vẫn nhỏ và tạo nhanh.

    Audio thay thế hoàn toàn tiếng gốc.
    Nếu không có `overlay_png` hợp lệ nhưng có `channel_name`, tự chèn tên kênh
    màu trắng lượn sóng, xoay góc mỗi 10 phút (trên trái → trên phải → dưới trái → dưới phải).
    Khi bật loop_transition, chỉ Cross Dissolve giữa các lần lặp;
    không fade đen ở đầu hoặc cuối video.
    """
    dur = duration if duration is not None else get_video_duration(audio_file)
    if dur <= 0:
        raise RuntimeError(f"Could not determine target duration for {video_file}")
    use_overlay = bool(overlay_png and Path(normalize_path(overlay_png)).is_file())
    watermark_text = " ".join(str(channel_name or "").split())
    use_text_watermark = (not use_overlay) and bool(watermark_text)
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tf:
        compressed_clip = tf.name
    run_context = current_run_context()
    if run_context is not None:
        run_context.register_cleanup_path(compressed_clip)
    transition_work = None
    watermark_work = None
    try:
        def _compress_command(*, qsv: bool) -> list[str]:
            command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-stats", "-y", "-i", video_file]
            if use_overlay:
                command += ["-i", normalize_path(overlay_png)]
                command += [
                    "-filter_complex",
                    "[1:v:0][0:v:0]scale2ref[ovl][base];[base][ovl]overlay=0:0:eof_action=repeat[outv]",
                    "-map", "[outv]",
                ]
            if qsv:
                command += [
                    "-an", "-c:v", "h264_qsv", "-preset", "veryfast",
                    *_video_quality_args(qsv=True, video_bitrate=video_bitrate),
                    "-pix_fmt", "nv12", compressed_clip,
                ]
            else:
                command += [
                    "-an", "-c:v", "libx264", "-preset", "veryfast",
                    *_video_quality_args(qsv=False, video_bitrate=video_bitrate),
                    "-pix_fmt", "yuv420p", compressed_clip,
                ]
            return command

        use_qsv = has_working_h264_qsv()
        if not use_text_watermark:
            try:
                run_owned_process(_compress_command(qsv=use_qsv), check=True)
            except subprocess.CalledProcessError:
                if not use_qsv:
                    raise
                logger.warning("QSV encode failed for {}; retrying with CPU libx264", video_file)
                run_owned_process(_compress_command(qsv=False), check=True)
            video_input = ["-stream_loop", "-1", "-i", compressed_clip]
            if loop_transition:
                transition_work = tempfile.TemporaryDirectory(prefix="tuat-dissolve-")
                playlist = create_dissolve_loop_playlist(
                    compressed_clip,
                    video_duration=get_video_duration(compressed_clip),
                    target_duration=dur,
                    work_dir=transition_work.name,
                    quality_args=_video_quality_args(qsv=False, video_bitrate=video_bitrate),
                )
                if playlist is not None:
                    video_input = ["-f", "concat", "-safe", "0", "-i", str(playlist)]
        else:
            from src.channel_watermark import (
                probe_video_geometry,
                render_corner_clips,
                render_dynamic_corner_clip,
                write_corner_rotation_playlist,
            )

            watermark_work = tempfile.TemporaryDirectory(prefix="tuat-watermark-")
            interval = max(1.0, float(corner_interval))
            w, h, fps, clip_dur = probe_video_geometry(video_file)
            needed_corners = list(range(min(4, max(1, math.ceil(dur / interval)))))
            q_args = _video_quality_args(qsv=False, video_bitrate=video_bitrate)
            video_input = None

            if loop_transition and dur > clip_dur:
                try:
                    run_owned_process(_compress_command(qsv=use_qsv), check=True)
                except subprocess.CalledProcessError:
                    if not use_qsv:
                        raise
                    logger.warning("QSV encode failed for {}; retrying with CPU libx264", video_file)
                    run_owned_process(_compress_command(qsv=False), check=True)
                transition_work = tempfile.TemporaryDirectory(prefix="tuat-dissolve-")
                playlist = create_dissolve_loop_playlist(
                    compressed_clip,
                    video_duration=get_video_duration(compressed_clip),
                    target_duration=dur,
                    work_dir=transition_work.name,
                    quality_args=q_args,
                )
                if playlist is not None:
                    first_src = Path(transition_work.name) / "first.mp4"
                    repeat_src = Path(transition_work.name) / "repeat.mp4"
                    fw, fh, ffps, first_dur = probe_video_geometry(str(first_src))
                    rw, rh, rfps, repeat_dur = probe_video_geometry(str(repeat_src))
                    first_clips = render_corner_clips(
                        str(first_src),
                        channel_name=watermark_text,
                        corners=[0],
                        work_dir=watermark_work.name,
                        output_prefix="first_corner",
                        quality_args=q_args,
                        use_qsv=use_qsv,
                        width=fw,
                        height=fh,
                        frame_rate=ffps,
                        clip_duration=first_dur,
                    )
                    repeat_clips = render_corner_clips(
                        str(repeat_src),
                        channel_name=watermark_text,
                        corners=needed_corners,
                        work_dir=watermark_work.name,
                        output_prefix="repeat_corner",
                        quality_args=q_args,
                        use_qsv=use_qsv,
                        width=rw,
                        height=rh,
                        frame_rate=rfps,
                        clip_duration=repeat_dur,
                    )
                    wm_playlist = write_corner_rotation_playlist(
                        work_dir=watermark_work.name,
                        target_duration=dur,
                        corner_interval=interval,
                        repeat_clips=repeat_clips,
                        repeat_duration=repeat_dur,
                        first_clip=first_clips[0],
                        first_duration=first_dur,
                    )
                    video_input = ["-f", "concat", "-safe", "0", "-i", str(wm_playlist)]

            if video_input is None:
                if clip_dur > 0 and clip_dur < interval:
                    corner_clips = render_corner_clips(
                        video_file,
                        channel_name=watermark_text,
                        corners=needed_corners,
                        work_dir=watermark_work.name,
                        output_prefix="corner",
                        quality_args=q_args,
                        use_qsv=use_qsv,
                        width=w,
                        height=h,
                        frame_rate=fps,
                        clip_duration=clip_dur,
                    )
                    actual_dur = get_video_duration(str(corner_clips[needed_corners[0]])) or clip_dur
                    wm_playlist = write_corner_rotation_playlist(
                        work_dir=watermark_work.name,
                        target_duration=dur,
                        corner_interval=interval,
                        repeat_clips=corner_clips,
                        repeat_duration=actual_dur,
                    )
                    video_input = ["-f", "concat", "-safe", "0", "-i", str(wm_playlist)]
                else:
                    render_dynamic_corner_clip(
                        video_file,
                        channel_name=watermark_text,
                        output_file=compressed_clip,
                        work_dir=watermark_work.name,
                        corner_interval=interval,
                        quality_args=q_args,
                        use_qsv=use_qsv,
                    )
                    video_input = ["-stream_loop", "-1", "-i", compressed_clip]

        base_cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-stats", "-y", *video_input,
            "-i", audio_file, "-map", "0:v:0", "-map", "1:a:0", "-t", f"{dur:.6f}",
        ]
        try:
            run_owned_process(
                base_cmd
                + ["-c:v", "copy", "-c:a", "copy", "-movflags", "+faststart", video_out],
                check=True,
            )
            return
        except subprocess.CalledProcessError:
            pass
        run_owned_process(
            base_cmd
            + [
                "-c:v", "libx264", "-preset", "veryfast",
                *_video_quality_args(qsv=False, video_bitrate=video_bitrate),
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart", video_out,
            ],
            check=True,
        )
    finally:
        if watermark_work is not None:
            try:
                watermark_work.cleanup()
            except OSError as exc:
                logger.warning("Không xóa được thư mục watermark tạm: {}", exc)
        if transition_work is not None:
            try:
                transition_work.cleanup()
            except OSError as exc:
                logger.warning("Không xóa được clip transition tạm: {}", exc)
        try:
            if Path(compressed_clip).exists():
                Path(compressed_clip).unlink()
        except Exception as exc:
            logger.warning(f"Không xóa được clip tạm {compressed_clip}: {exc}")


pass
def get_channels_info(channel_id: str | None = None) -> list[ChannelInfo] | ChannelInfo | None:
    """
    Retrieve channel info from SQLite database.

    Args:
        channel_id: Specific channel ID to fetch. If None, fetch all channels.

    Returns:
        - list[ChannelInfo]: when channel_id is None (may be empty)
        - ChannelInfo: for a specific channel_id
        - None: if the specific channel doesn't exist
    """
    from src.channel_store import channel_store
    channel_store.init_db()
    if channel_id:
        rec = channel_store.get_channel(channel_id)
        if not rec:
            logger.error("Channel ID '%s' not found in database", channel_id)
            return None
        return ChannelInfo(
            id=rec["id"], name=rec.get("name", ""), img_src=rec.get("img_src", ""),
            sapisidhash=rec.get("sapisidhash", ""), delegated_session_id=rec.get("delegated_session_id", ""),
            cookies=rec.get("cookies", []), cookies_expires_at=rec.get("cookies_expires_at"), role=rec.get("role", ""),
            challenge=rec.get("challenge", ""), botguardResponse=rec.get("botguardResponse", ""),
            overlay_png=rec.get("overlay_png", ""),
            owner_email=rec.get("owner_email", ""),
            studio_context=rec.get("studio_context", {}),
            session_token=rec.get("session_token", ""),
            session_token_updated_at=int(rec.get("session_token_updated_at") or 0),
        )
    rows = channel_store.list_channels()
    channels = []
    for r in rows:
        if not r.get("id"):
            continue
        channels.append(ChannelInfo(
            id=r["id"], name=r.get("name", ""), img_src=r.get("img_src", ""),
            sapisidhash=r.get("sapisidhash", ""), delegated_session_id=r.get("delegated_session_id", ""),
            cookies=r.get("cookies", []), cookies_expires_at=r.get("cookies_expires_at"), role=r.get("role", ""),
            challenge=r.get("challenge", ""), botguardResponse=r.get("botguardResponse", ""),
            overlay_png=r.get("overlay_png", ""),
            owner_email=r.get("owner_email", ""),
            studio_context=r.get("studio_context", {}),
            session_token=r.get("session_token", ""),
            session_token_updated_at=int(r.get("session_token_updated_at") or 0),
        ))
    logger.info(f"Total channels loaded: {len(channels)}")
    return channels


def _bundled_chromedriver() -> Path | None:
    if getattr(sys, "frozen", False):
        candidate = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) / "tools" / "chromedriver.exe"
    else:
        candidate = Path(__file__).resolve().parent.parent / "vendor" / "chromedriver" / "chromedriver.exe"
    return candidate if candidate.is_file() else None


def _chrome_major_from_binary() -> int | None:
    """Read Chrome's major version from chrome.exe PE version resource without subprocesses."""
    if os.name != "nt":
        return None
    candidates: list[Path] = []
    for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(env_key)
        if base:
            candidates.append(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe")

    try:
        import ctypes
        from ctypes import wintypes

        class _VSFixedFileInfo(ctypes.Structure):
            _fields_ = [
                ("dwSignature", wintypes.DWORD),
                ("dwStrucVersion", wintypes.DWORD),
                ("dwFileVersionMS", wintypes.DWORD),
                ("dwFileVersionLS", wintypes.DWORD),
                ("dwProductVersionMS", wintypes.DWORD),
                ("dwProductVersionLS", wintypes.DWORD),
            ]

        version_dll = ctypes.windll.version
    except (ImportError, AttributeError, OSError):
        return None

    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            path_str = str(candidate)
            handle = wintypes.DWORD(0)
            size = version_dll.GetFileVersionInfoSizeW(path_str, ctypes.byref(handle))
            if not size:
                continue
            buf = ctypes.create_string_buffer(size)
            if not version_dll.GetFileVersionInfoW(path_str, 0, size, buf):
                continue
            ptr = ctypes.c_void_p()
            length = wintypes.UINT(0)
            if not version_dll.VerQueryValueW(buf, "\\", ctypes.byref(ptr), ctypes.byref(length)):
                continue
            if not ptr.value or length.value < ctypes.sizeof(_VSFixedFileInfo):
                continue
            info = _VSFixedFileInfo.from_address(ptr.value)
            if info.dwSignature != 0xFEEF04BD:
                continue
            major = int(info.dwProductVersionMS >> 16)
            if major > 0:
                return major
        except (OSError, ValueError, ctypes.ArgumentError):
            continue
    return None


def _chrome_major_version() -> int | None:
    if os.name != "nt":
        return None
    try:
        import winreg

        locations = (
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Google\Chrome\BLBeacon"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Google\Chrome\BLBeacon"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Google\Chrome\BLBeacon"),
        )
        for hive, key_path in locations:
            try:
                with winreg.OpenKey(hive, key_path) as key:
                    version, _ = winreg.QueryValueEx(key, "version")
                return int(str(version).split(".", 1)[0])
            except (OSError, ValueError):
                continue
    except ImportError:
        pass
    return _chrome_major_from_binary()


def _driver_major_version(driver_path: Path) -> int | None:
    try:
        output = run_owned_process(
            [str(driver_path), "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        ).stdout
        match = re.search(r"ChromeDriver\s+(\d+)", output)
        return int(match.group(1)) if match else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _valid_webdriver_executable(driver_path: str | Path) -> Path:
    """Validate that a managed ChromeDriver path points to a real executable."""
    resolved = Path(driver_path)
    if not resolved.is_file():
        raise FileNotFoundError(f"ChromeDriver does not exist: {resolved}")
    if os.name == "nt" and resolved.suffix.lower() != ".exe":
        raise RuntimeError(f"Invalid ChromeDriver executable path: {resolved}")
    return resolved


pass
DEVICE_BOUND_SESSION_FEATURES = (
    "DeviceBoundSessions,"
    "EnableBoundSessionCredentials,"
    "DeviceBoundSessionsFederatedRegistration"
)


def create_driver(enable_performance_log: bool = False, *, start_offscreen: bool = False, user_data_dir: str | Path | None = None):
    options = webdriver.ChromeOptions()
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument(f"--disable-features={DEVICE_BOUND_SESSION_FEATURES}")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)
    options.add_argument("--log-level=3")
    options.add_argument("--disable-gpu")
    options.add_argument("--disable-notifications")
    options.add_argument("--lang=en-US")
    options.add_experimental_option("prefs", {"intl.accept_languages": "en-US,en"})
    if user_data_dir is not None:
        profile_dir = Path(user_data_dir).resolve()
        profile_dir.mkdir(parents=True, exist_ok=True)
        options.add_argument(f"--user-data-dir={profile_dir}")
    if start_offscreen:
        options.add_argument("--no-first-run")
        options.add_argument("--disable-infobars")
        options.add_argument("--window-position=-32000,-32000")
    if enable_performance_log:
        options.set_capability("goog:loggingPrefs", {"performance": "ALL"})
    bundled_driver = _bundled_chromedriver()
    chrome_major = _chrome_major_version()
    driver_major = _driver_major_version(bundled_driver) if bundled_driver else None
    if bundled_driver and chrome_major is not None and driver_major == chrome_major:
        try:
            logger.info("Using bundled ChromeDriver {}", bundled_driver)
            return register_driver(
                webdriver.Chrome(
                    service=Service(str(bundled_driver)),
                    options=options,
                )
            )
        except TaskStopped:
            raise
        except Exception as exc:
            logger.warning("Bundled ChromeDriver failed; trying Selenium Manager: {}", exc)
    elif bundled_driver:
        logger.warning(
            "Bundled ChromeDriver major {} does not match Chrome {}; trying Selenium Manager.",
            driver_major,
            chrome_major,
        )

    try:
        return register_driver(webdriver.Chrome(options=options))
    except TaskStopped:
        raise
    except Exception as sm_exc:
        logger.warning("Selenium Manager failed; trying webdriver-manager: {}", sm_exc)

    try:
        wdm_driver = _valid_webdriver_executable(ChromeDriverManager().install())
        return register_driver(
            webdriver.Chrome(
                service=Service(str(wdm_driver)),
                options=options,
            )
        )
    except TaskStopped:
        raise
    except Exception as exc:
        raise RuntimeError(
            "Không thể khởi động ChromeDriver. Hãy cập nhật Chrome hoặc kết nối "
            "Internet để ứng dụng tải driver tương thích."
        ) from exc


def normalize_path(path_text: str) -> str:
    """Trim pasted whitespace while preserving the exact filesystem Unicode."""
    # Emoji joiners/tags and combining accents are part of the actual filename.
    # Removing them or applying NFC can point to a different file on Windows.
    return path_text.strip()


def validate_path_text(path_text: str) -> tuple[(bool, str | None)]:
    """Validate an absolute file path for allowed audio types."""
    if not path_text:
        return False, "Vui lòng nhập đường dẫn tuyệt đối tới file âm thanh"
    path_text = normalize_path(path_text)
    p = Path(path_text)
    if not p.exists() or not p.is_file():
        return False, f"File không tồn tại hoặc không phải là file hợp lệ: {path_text}"
    if p.suffix.lower() not in AUDIO_INPUT_EXTENSIONS:
        allowed = ", ".join(sorted(AUDIO_INPUT_EXTENSIONS))
        return False, f"Định dạng không hợp lệ. Chỉ chấp nhận {allowed}"
    return True, None


pass
def get_request_payload_from_performance_log(driver, url_substring: str, timeout: float = 15.0, poll_interval: float = 0.5):
    """
    Đọc performance log của Chrome, tìm request có URL chứa `url_substring`,
    trả về payload (postData) của request đó.

    Returns:
        - str: postData nếu request có body
        - None: nếu request match nhưng không có body (GET/empty)
    Raises:
        - TimeoutError: nếu hết timeout vẫn không thấy request
    """
    deadline = time.monotonic() + timeout
    run_context = current_run_context()
    can_buffer = not type(driver).__module__.startswith("unittest.mock")
    while time.monotonic() < deadline:
        if run_context is not None:
            run_context.checkpoint()
        buffered = list(getattr(driver, "_tva_perf_log_buffer", None) or ()) if can_buffer else []
        if buffered:
            try:
                driver._tva_perf_log_buffer = []
            except (AttributeError, TypeError):
                pass
            entries = buffered
        else:
            entries = list(driver.get_log("performance") or [])
        for idx, entry in enumerate(entries):
            try:
                msg = json.loads(entry["message"])
                method = msg.get("message", {}).get("method")
                if method != "Network.requestWillBeSent":
                    continue
                params = msg.get("message", {}).get("params", {})
                request = params.get("request", {})
                if url_substring not in request.get("url", ""):
                    continue
                if can_buffer and idx + 1 < len(entries):
                    try:
                        driver._tva_perf_log_buffer = entries[idx + 1 :]
                    except (AttributeError, TypeError):
                        pass
                return request.get("postData")
            except (json.JSONDecodeError, KeyError, TypeError):
                continue
        if run_context is None:
            time.sleep(poll_interval)
        else:
            run_context.wait(poll_interval)
    raise TimeoutError(f"Không tìm thấy request chứa '{url_substring}' sau {timeout}s")


def extract_session_token_from_studio_context(
    studio_context,
    *,
    expected_channel_id: str = "",
) -> str:
    """Extract ``request.sessionInfo.token`` if it belongs to *expected_channel_id*."""
    if not isinstance(studio_context, dict):
        return ""
    clean_expected = str(expected_channel_id or "").strip()
    user = studio_context.get("user")
    if clean_expected and isinstance(user, dict):
        delegation = user.get("delegationContext")
        if isinstance(delegation, dict):
            captured_id = str(delegation.get("externalChannelId") or "").strip()
            if captured_id and captured_id != clean_expected:
                return ""
    request_block = studio_context.get("request")
    if not isinstance(request_block, dict):
        return ""
    session_info = request_block.get("sessionInfo")
    if not isinstance(session_info, dict):
        return ""
    return str(session_info.get("token") or "").strip()


_SESSION_TOKEN_EXCLUDED_ENDPOINTS = (
    "att/esr",
    "get_web_reauth_url",
    "ars/grst",
)


def get_session_token_from_performance_log(
    driver,
    channel_id: str,
    *,
    timeout: float = 2.5,
    poll_interval: float = 0.25,
) -> str:
    """Return the first live Studio ``sessionInfo.token`` matching *channel_id*."""
    get_log = getattr(driver, "get_log", None)
    if not callable(get_log):
        return ""
    clean_channel_id = str(channel_id or "").strip()
    deadline = time.monotonic() + max(0.0, float(timeout))
    run_context = current_run_context()
    can_buffer = not type(driver).__module__.startswith("unittest.mock")
    while True:
        if run_context is not None:
            run_context.checkpoint()
        buffered = list(getattr(driver, "_tva_perf_log_buffer", None) or ()) if can_buffer else []
        if buffered:
            try:
                driver._tva_perf_log_buffer = []
            except (AttributeError, TypeError):
                pass
            entries = buffered
        else:
            try:
                entries = get_log("performance") or []
            except TaskStopped:
                raise
            except Exception:
                return ""
        for entry in entries:
            try:
                msg = json.loads(entry["message"])
                message = msg.get("message", {})
                if message.get("method") != "Network.requestWillBeSent":
                    continue
                request = message.get("params", {}).get("request", {})
                url = str(request.get("url") or "")
                if "studio.youtube.com/youtubei/v1/" not in url:
                    continue
                if any(excluded in url for excluded in _SESSION_TOKEN_EXCLUDED_ENDPOINTS):
                    continue
                if str(request.get("method") or "").upper() != "POST":
                    continue
                post_data = request.get("postData")
                if not post_data:
                    continue
                payload = json.loads(post_data)
                if not isinstance(payload, dict):
                    continue
                token = extract_session_token_from_studio_context(
                    payload.get("context"),
                    expected_channel_id=clean_channel_id,
                )
                if token:
                    return token
            except (json.JSONDecodeError, KeyError, TypeError, AttributeError):
                continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return ""
        wait_time = min(max(0.0, float(poll_interval)), remaining)
        if run_context is None:
            time.sleep(wait_time)
        else:
            run_context.wait(wait_time)
