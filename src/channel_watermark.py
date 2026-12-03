"""Render animated wavy channel-name corner watermarks via pure stdlib + FFmpeg."""
from __future__ import annotations

import json
import math
import os
import struct
import subprocess
import unicodedata
from fractions import Fraction
from pathlib import Path

from loguru import logger

from src.task_runtime import run_owned_process
from src.utils import FFprobeError, normalize_path

CORNER_ROTATION_SECONDS = 600.0
CORNER_ORDER = ("top_left", "top_right", "bottom_left", "bottom_right")
BASE_FONT_SIZE_1080P = 45
WAVE_PERIOD_SECONDS = 3.0

_PREFERRED_WATERMARK_FONTS = (
    "BRUSHSCI.TTF",   # Brush Script MT (matches Photoshop 45pt reference)
    "segoesc.ttf",    # Segoe Script
    "segoepr.ttf",    # Segoe Print
    "VIVALDII.TTF",
    "PRISTINA.TTF",
    "FRSCRIPT.TTF",
    "georgiai.ttf",   # Italic fallback with Vietnamese diacritics
    "timesi.ttf",
    "segoeuii.ttf",
    "ariali.ttf",
    "LEELAWAD.TTF",   # Thai & broad fallback
    "LeelawUI.ttf",
    "tahoma.ttf",
    "segoeui.ttf",
    "arial.ttf",
)


def _sfnt_offset(blob: bytes) -> int | None:
    if len(blob) < 12:
        return None
    tag = blob[:4]
    if tag in (b"\x00\x01\x00\x00", b"OTTO", b"true", b"typ1"):
        return 0
    if tag == b"ttcf" and len(blob) >= 16:
        num_fonts = struct.unpack_from(">I", blob, 8)[0]
        if num_fonts > 0:
            return struct.unpack_from(">I", blob, 12)[0]
    return None


def _cmap_lookup_fn(blob: bytes):
    sfnt = _sfnt_offset(blob)
    if sfnt is None or sfnt + 12 > len(blob):
        return None
    num_tables = struct.unpack_from(">H", blob, sfnt + 4)[0]
    cmap_off = cmap_len = None
    for idx in range(num_tables):
        rec = sfnt + 12 + idx * 16
        if rec + 16 > len(blob):
            return None
        if blob[rec : rec + 4] == b"cmap":
            cmap_off, cmap_len = struct.unpack_from(">II", blob, rec + 8)
            break
    if cmap_off is None or cmap_off + 4 > len(blob):
        return None
    cmap_end = min(len(blob), cmap_off + cmap_len)
    num_subtables = struct.unpack_from(">H", blob, cmap_off + 2)[0]
    subtables: dict[tuple[int, int], int] = {}
    for idx in range(num_subtables):
        rec = cmap_off + 4 + idx * 8
        if rec + 8 > cmap_end:
            break
        plat, enc, rel_off = struct.unpack_from(">HHI", blob, rec)
        abs_off = cmap_off + rel_off
        if abs_off + 4 <= cmap_end:
            subtables.setdefault((plat, enc), abs_off)

    for key in ((3, 10), (0, 4), (0, 3), (3, 1), (0, 1), (0, 0)):
        sub = subtables.get(key)
        if sub is None:
            continue
        fmt = struct.unpack_from(">H", blob, sub)[0]
        if fmt == 12 and sub + 16 <= cmap_end:
            num_groups = struct.unpack_from(">I", blob, sub + 12)[0]
            groups = []
            for g in range(num_groups):
                pos = sub + 16 + g * 12
                if pos + 12 > cmap_end:
                    break
                start_cp, end_cp, start_gid = struct.unpack_from(">III", blob, pos)
                groups.append((start_cp, end_cp, start_gid))
            if groups:
                def lookup_fmt12(cp: int, groups=groups) -> bool:
                    lo, hi = 0, len(groups) - 1
                    while lo <= hi:
                        mid = (lo + hi) // 2
                        s, e, gid = groups[mid]
                        if cp < s:
                            hi = mid - 1
                        elif cp > e:
                            lo = mid + 1
                        else:
                            return (gid + (cp - s)) > 0
                    return False

                return lookup_fmt12

        if fmt == 4 and sub + 14 <= cmap_end:
            seg_count = struct.unpack_from(">H", blob, sub + 6)[0] // 2
            end_arr = sub + 14
            start_arr = end_arr + 2 * seg_count + 2
            delta_arr = start_arr + 2 * seg_count
            range_arr = delta_arr + 2 * seg_count
            if range_arr + 2 * seg_count > cmap_end:
                continue
            ends = struct.unpack_from(f">{seg_count}H", blob, end_arr)
            starts = struct.unpack_from(f">{seg_count}H", blob, start_arr)
            deltas = struct.unpack_from(f">{seg_count}h", blob, delta_arr)
            ranges = struct.unpack_from(f">{seg_count}H", blob, range_arr)

            def lookup_fmt4(
                cp: int,
                *,
                ends=ends,
                starts=starts,
                deltas=deltas,
                ranges=ranges,
                range_arr=range_arr,
                blob=blob,
                cmap_end=cmap_end,
            ) -> bool:
                if cp > 0xFFFF:
                    return False
                for i, end_cp in enumerate(ends):
                    if cp <= end_cp:
                        start_cp = starts[i]
                        if cp < start_cp:
                            return False
                        ro = ranges[i]
                        if ro == 0:
                            return ((cp + deltas[i]) & 0xFFFF) > 0
                        gid_pos = range_arr + i * 2 + ro + (cp - start_cp) * 2
                        if gid_pos + 2 > cmap_end:
                            return False
                        gid = struct.unpack_from(">H", blob, gid_pos)[0]
                        if gid == 0:
                            return False
                        return ((gid + deltas[i]) & 0xFFFF) > 0
                return False

            return lookup_fmt4
    return None


def font_supports_text(font_path: Path, text: str) -> bool:
    """Return True when every printable character in `text` has a glyph."""
    try:
        blob = Path(font_path).read_bytes()
    except OSError:
        return False
    lookup = _cmap_lookup_fn(blob)
    if lookup is None:
        return False
    normalized = unicodedata.normalize("NFC", text)
    for ch in normalized:
        if ch.isspace() or ord(ch) <= 0x20 or unicodedata.category(ch) == "Cf":
            continue
        if not lookup(ord(ch)):
            return False
    return True


def _candidate_font_paths() -> list[Path]:
    dirs: list[Path] = []
    windir = os.environ.get("WINDIR") or r"C:\Windows"
    dirs.append(Path(windir) / "Fonts")
    if Path("/usr/share/fonts").is_dir():
        dirs.append(Path("/usr/share/fonts"))
    seen: set[Path] = set()
    found: list[Path] = []
    for base in dirs:
        if not base.is_dir():
            continue
        for name in _PREFERRED_WATERMARK_FONTS:
            p = base / name
            if p.is_file() and p not in seen:
                seen.add(p)
                found.append(p)
            elif base == Path("/usr/share/fonts"):
                for match in sorted(base.rglob(name)):
                    if match.is_file() and match not in seen:
                        seen.add(match)
                        found.append(match)
    return found


def resolve_watermark_font(text: str) -> str:
    """Pick Brush Script MT for compatible text, or the first font covering all glyphs."""
    candidates = _candidate_font_paths()
    if not candidates:
        return ""
    for path in candidates:
        if font_supports_text(path, text):
            return str(path)
    return str(candidates[0])


def ffmpeg_escape_filter_path(path: str) -> str:
    """Escape a Windows/POSIX path for use inside single quotes in FFmpeg filters."""
    return (
        str(path)
        .replace("\\", "/")
        .replace(":", "\\:")
        .replace("'", "\\'")
    )


def probe_video_geometry(video_file: str) -> tuple[int, int, Fraction, float]:
    """Return (width, height, fps_fraction, duration_seconds) for the primary video stream."""
    proc = run_owned_process(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height,avg_frame_rate,duration",
            "-show_entries", "format=duration",
            "-of", "json", video_file,
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
    )
    payload = json.loads(proc.stdout)
    streams = payload.get("streams") or []
    if not streams:
        raise FFprobeError(
            category="INVALID_MEDIA",
            path=video_file,
            reason="No video stream found",
            exists=Path(video_file).exists(),
        )
    stream = streams[0]
    width = max(32, int(stream.get("width") or 1920))
    height = max(32, int(stream.get("height") or 1080))
    try:
        fps = Fraction(stream.get("avg_frame_rate") or "30")
    except (ValueError, ZeroDivisionError):
        fps = Fraction(30)
    if fps <= 0:
        fps = Fraction(30)
    raw_dur = stream.get("duration") or (payload.get("format") or {}).get("duration") or 0
    try:
        duration = float(raw_dur)
    except (TypeError, ValueError):
        duration = 0.0
    if not math.isfinite(duration) or duration < 0:
        duration = 0.0
    return width, height, fps, duration


def watermark_layout(video_w: int, video_h: int) -> dict[str, int | float]:
    """Scale typography, sine wave, and strip bounds proportionally from 1080p 45pt."""
    scale = min(video_w / 1920.0, video_h / 1080.0)
    fontsize = max(12, int(round(BASE_FONT_SIZE_1080P * scale)))
    amp = max(1.5, round(4.5 * scale, 2))
    freq = round(0.032 / max(scale, 0.1), 5)
    pad_x = max(8, int(round(16 * scale)))
    margin_x = max(6, int(round(16 * scale)))
    margin_y = max(4, int(round(10 * scale)))
    shadow = max(1, int(round(2 * scale)))

    raw_w = min(
        max(32, video_w - 2 * margin_x),
        max(int(round(video_w * 0.45)), int(round(480 * scale))),
    )
    strip_w = max(32, min(video_w, raw_w - (raw_w % 2)))
    raw_h = min(
        max(24, video_h - 2 * margin_y),
        int(round(fontsize * 1.9 + 2 * amp + 14)),
    )
    strip_h = max(24, min(video_h, raw_h - (raw_h % 2)))
    return {
        "fontsize": fontsize,
        "amp": amp,
        "freq": freq,
        "pad_x": pad_x,
        "margin_x": margin_x,
        "margin_y": margin_y,
        "shadow": shadow,
        "strip_w": strip_w,
        "strip_h": strip_h,
    }


def _wave_strip_filter(
    *,
    out_label: str,
    align: str,
    font_path: str,
    textfile_path: Path,
    layout: dict[str, int | float],
    frame_rate: Fraction,
    clip_duration: float,
) -> str:
    fps_float = max(1.0, float(frame_rate))
    rate = f"{frame_rate.numerator}/{frame_rate.denominator}"
    clip_frames = max(1, math.ceil(max(0.1, clip_duration) * fps_float))
    target_cycle_frames = max(8.0, WAVE_PERIOD_SECONDS * fps_float)
    if clip_frames >= 12:
        wave_cycles = max(1, round(clip_frames / target_cycle_frames))
        cycle_frames = max(8, round(clip_frames / wave_cycles))
    else:
        cycle_frames = clip_frames
    cycle_dur = cycle_frames / fps_float
    extra_loops = max(1, math.ceil(clip_frames / cycle_frames))

    text_x = f"{layout['pad_x']}" if align == "left" else f"w-tw-{layout['pad_x']}"
    font_opt = f"fontfile='{ffmpeg_escape_filter_path(font_path)}':" if font_path else ""
    text_opt = f"textfile='{ffmpeg_escape_filter_path(str(textfile_path))}'"
    phase = f"X*{layout['freq']}-2*PI*N/{cycle_frames}"
    amp = layout["amp"]

    return (
        f"color=c=black@0.0:s={layout['strip_w']}x{layout['strip_h']}:r={rate}:d={cycle_dur:.6f},format=rgba,"
        f"drawtext={font_opt}{text_opt}:fontsize={layout['fontsize']}:fontcolor=white@0.96:"
        f"shadowcolor=black@0.85:shadowx={layout['shadow']}:shadowy={layout['shadow']}:"
        f"x={text_x}:y=(h-th)/2,"
        f"geq=r='r(X,Y+{amp}*sin({phase}))':g='g(X,Y+{amp}*sin({phase}))':"
        f"b='b(X,Y+{amp}*sin({phase}))':a='alpha(X,Y+{amp}*sin({phase}))',"
        f"loop=loop={extra_loops}:size={cycle_frames}:start=0,setpts=N/({rate}*TB)[{out_label}]"
    )


def _write_textfile(work_dir: Path, channel_name: str, filename: str = "channel_name.txt") -> Path:
    clean = " ".join(str(channel_name or "").split())
    path = work_dir / filename
    path.write_text(clean, encoding="utf-8")
    return path


def _encode_args(
    *, qsv: bool, quality_args: list[str], frame_rate: Fraction
) -> list[str]:
    rate = f"{frame_rate.numerator}/{frame_rate.denominator}"
    if qsv:
        return [
            "-an", "-c:v", "h264_qsv", "-preset", "veryfast", *quality_args,
            "-pix_fmt", "nv12", "-r", rate, "-video_track_timescale", str(frame_rate.numerator),
        ]
    return [
        "-an", "-c:v", "libx264", "-preset", "veryfast", *quality_args,
        "-pix_fmt", "yuv420p", "-r", rate, "-video_track_timescale", str(frame_rate.numerator),
    ]


def render_corner_clips(
    video_file: str,
    *,
    channel_name: str,
    corners: list[int],
    work_dir: str,
    quality_args: list[str],
    use_qsv: bool,
    output_prefix: str = "corner",
    width: int | None = None,
    height: int | None = None,
    frame_rate: Fraction | None = None,
    clip_duration: float | None = None,
) -> dict[int, Path]:
    """Render wavy watermarked clips for the requested corners (0=TL,1=TR,2=BL,3=BR)."""
    unique_corners = sorted(dict.fromkeys(c for c in corners if c in (0, 1, 2, 3)))
    if not unique_corners:
        raise ValueError("Cần ít nhất một góc hợp lệ (0..3) để vẽ chữ tên kênh.")
    if width is None or height is None or frame_rate is None or clip_duration is None:
        p_w, p_h, p_fps, p_dur = probe_video_geometry(video_file)
        width = width or p_w
        height = height or p_h
        frame_rate = frame_rate or p_fps
        clip_duration = clip_duration or p_dur

    folder = Path(work_dir)
    textfile = _write_textfile(folder, channel_name)
    font_path = resolve_watermark_font(channel_name)
    layout = watermark_layout(width, height)
    mx, my = layout["margin_x"], layout["margin_y"]

    parts: list[str] = []
    if len(unique_corners) == 1:
        v_labels = {unique_corners[0]: "0:v:0"}
    else:
        split_labels = "".join(f"[v{c}]" for c in unique_corners)
        parts.append(f"[0:v:0]split={len(unique_corners)}{split_labels}")
        v_labels = {c: f"v{c}" for c in unique_corners}

    left_corners = [c for c in unique_corners if c in (0, 2)]
    right_corners = [c for c in unique_corners if c in (1, 3)]
    wm_labels: dict[int, str] = {}

    if left_corners:
        parts.append(
            _wave_strip_filter(
                out_label="wml" if len(left_corners) == 1 else "wml_src",
                align="left",
                font_path=font_path,
                textfile_path=textfile,
                layout=layout,
                frame_rate=frame_rate,
                clip_duration=clip_duration or 1.0,
            )
        )
        if len(left_corners) == 1:
            wm_labels[left_corners[0]] = "wml"
        else:
            parts.append("[wml_src]split=2[wml0][wml2]")
            wm_labels[0], wm_labels[2] = "wml0", "wml2"

    if right_corners:
        parts.append(
            _wave_strip_filter(
                out_label="wmr" if len(right_corners) == 1 else "wmr_src",
                align="right",
                font_path=font_path,
                textfile_path=textfile,
                layout=layout,
                frame_rate=frame_rate,
                clip_duration=clip_duration or 1.0,
            )
        )
        if len(right_corners) == 1:
            wm_labels[right_corners[0]] = "wmr"
        else:
            parts.append("[wmr_src]split=2[wmr1][wmr3]")
            wm_labels[1], wm_labels[3] = "wmr1", "wmr3"

    coords = {
        0: (f"{mx}", f"{my}"),
        1: (f"W-w-{mx}", f"{my}"),
        2: (f"{mx}", f"H-h-{my}"),
        3: (f"W-w-{mx}", f"H-h-{my}"),
    }
    outputs: dict[int, Path] = {}
    for c in unique_corners:
        ox, oy = coords[c]
        parts.append(
            f"[{v_labels[c]}][{wm_labels[c]}]overlay=x={ox}:y={oy}:eof_action=repeat:shortest=1[out{c}]"
        )
        outputs[c] = folder / f"{output_prefix}_{c}.mp4"

    filter_complex = ";".join(parts)

    def _run(*, qsv: bool) -> None:
        enc = _encode_args(qsv=qsv, quality_args=quality_args, frame_rate=frame_rate)
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-stats", "-y",
            "-i", normalize_path(video_file),
            "-filter_complex", filter_complex,
        ]
        for c in unique_corners:
            cmd += ["-map", f"[out{c}]", *enc, str(outputs[c])]
        run_owned_process(cmd, check=True)

    try:
        _run(qsv=use_qsv)
    except subprocess.CalledProcessError:
        if not use_qsv:
            raise
        logger.warning("QSV watermark encode failed for {}; retrying with CPU libx264", video_file)
        _run(qsv=False)
    return outputs


def render_dynamic_corner_clip(
    video_file: str,
    *,
    channel_name: str,
    output_file: str,
    work_dir: str,
    corner_interval: float,
    quality_args: list[str],
    use_qsv: bool,
) -> None:
    """Render a long clip shifting its wavy corner every `corner_interval` seconds."""
    width, height, frame_rate, clip_duration = probe_video_geometry(video_file)
    folder = Path(work_dir)
    textfile = _write_textfile(folder, channel_name, filename="dynamic_name.txt")
    font_path = resolve_watermark_font(channel_name)
    layout = watermark_layout(width, height)
    mx, my = layout["margin_x"], layout["margin_y"]
    interval = max(1.0, float(corner_interval))

    parts = [
        _wave_strip_filter(
            out_label="wml",
            align="left",
            font_path=font_path,
            textfile_path=textfile,
            layout=layout,
            frame_rate=frame_rate,
            clip_duration=clip_duration or interval,
        ),
        _wave_strip_filter(
            out_label="wmr",
            align="right",
            font_path=font_path,
            textfile_path=textfile,
            layout=layout,
            frame_rate=frame_rate,
            clip_duration=clip_duration or interval,
        ),
        (
            f"[0:v:0][wml]overlay=x={mx}:"
            f"y='if(lt(mod(floor(t/{interval:.6f}),4),2),{my},H-h-{my})':"
            f"enable='eq(mod(floor(t/{interval:.6f}),2),0)':"
            f"eof_action=repeat:shortest=1[step1]"
        ),
        (
            f"[step1][wmr]overlay=x=W-w-{mx}:"
            f"y='if(lt(mod(floor(t/{interval:.6f}),4),2),{my},H-h-{my})':"
            f"enable='eq(mod(floor(t/{interval:.6f}),2),1)':"
            f"eof_action=repeat:shortest=1[outv]"
        ),
    ]
    filter_complex = ";".join(parts)

    def _run(*, qsv: bool) -> None:
        enc = _encode_args(qsv=qsv, quality_args=quality_args, frame_rate=frame_rate)
        run_owned_process(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-stats", "-y",
                "-i", normalize_path(video_file),
                "-filter_complex", filter_complex,
                "-map", "[outv]", *enc, normalize_path(output_file),
            ],
            check=True,
        )

    try:
        _run(qsv=use_qsv)
    except subprocess.CalledProcessError:
        if not use_qsv:
            raise
        logger.warning("QSV dynamic watermark encode failed for {}; retrying with CPU libx264", video_file)
        _run(qsv=False)


def write_corner_rotation_playlist(
    *,
    work_dir: str,
    target_duration: float,
    corner_interval: float,
    repeat_clips: dict[int, Path],
    repeat_duration: float,
    first_clip: Path | None = None,
    first_duration: float = 0.0,
) -> Path:
    """Create an ffconcat playlist cycling corners every `corner_interval` seconds."""
    folder = Path(work_dir)
    playlist = folder / "watermark_loop.ffconcat"
    interval = max(1.0, float(corner_interval))
    step_dur = max(0.05, float(repeat_duration))
    elapsed = 0.0

    with playlist.open("w", encoding="utf-8", newline="\n") as out:
        out.write("ffconcat version 1.0\n")
        if first_clip is not None and first_duration > 0:
            out.write(f"file {first_clip.name}\nduration {first_duration:.9f}\n")
            elapsed += first_duration

        entries = 0
        while elapsed < target_duration or (first_clip is None and entries == 0):
            slot = int((elapsed + 1e-4) // interval) % 4
            clip = repeat_clips.get(slot) or next(iter(repeat_clips.values()))
            out.write(f"file {clip.name}\nduration {step_dur:.9f}\n")
            elapsed += step_dur
            entries += 1
    return playlist
