"""Compose local background videos with multi-folder random effects & animated text."""

from __future__ import annotations

import math
import os
import random
import re
import struct
import subprocess
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from loguru import logger

from src.channel_watermark import (
    ffmpeg_escape_filter_path,
    font_supports_text,
    probe_video_geometry,
)
from src.task_runtime import check_stopped, run_owned_process
from src.utils import (
    VIDEO_EXTENSIONS,
    _video_quality_args,
    get_video_duration,
    has_working_h264_qsv,
    normalize_path,
)
from src.video_loop_transition import create_dissolve_loop_playlist

CANVAS_WIDTH = 1920
CANVAS_HEIGHT = 1080
CANVAS_FPS = 30
DEFAULT_MASTER_CLIP_SECONDS = 36.0
MIN_MASTER_CLIP_SECONDS = 3.0

STILL_IMAGE_EXTENSIONS = frozenset({".png", ".webp", ".jpg", ".jpeg", ".bmp"})
EFFECT_MEDIA_EXTENSIONS = frozenset(set(VIDEO_EXTENSIONS) | {".png", ".gif", ".webp"})
_ALPHA_PIX_FMT_PREFIXES = ("argb", "rgba", "bgra", "abgr", "yuva", "ya", "pal8")

TEXT_LAYOUT_MODES: dict[str, str] = {
    "random": "Random cân đối tự động (Khuyên dùng)",
    "split_center_top": "Tiêu đề giữa trên + List 2 bên trái/phải (Mẫu Cứ Đi Rồi Sẽ Đến)",
    "left_showcase": "Tiêu đề & List cụm bên trái (Mẫu YouTube Nhạc Thái)",
    "right_showcase": "Tiêu đề & List cụm bên phải (Mẫu Romantic)",
    "center_top_left_list": "Tiêu đề giữa trên + List bên trái",
    "center_top_right_list": "Tiêu đề giữa trên + List bên phải",
}
CONCRETE_TEXT_LAYOUTS: tuple[str, ...] = tuple(
    key for key in TEXT_LAYOUT_MODES if key != "random"
)

TEXT_ANIMATION_MODES: dict[str, str] = {
    "random": "Random nhiều kiểu đẹp (Khuyên dùng)",
    "fade_in_out": "Fade In / Fade Out mượt + Glow",
    "wave": "Chữ uốn lượn sóng (Wave)",
    "bounce": "Chữ nhấp nhô đàn hồi (Bounce)",
    "zoom_pulse": "Zoom to zoom nhỏ nhịp nhàng",
    "char_spin_lr": "Từng chữ cái xoay tại chỗ (Trái → Phải)",
    "wipe_lr_tb": "Mở dần từ trái sang & từ trên xuống lần lượt",
    "curtain_tb_lr": "Mở màn từ trên xuống dưới theo cột",
    "flip_3d_lr": "Lật chữ 3D từng ký tự (Trái → Phải)",
    "focus_glide": "Trượt mượt lấy nét Cinema (Blur Focus)",
    "neon_sway": "Đung đưa nhịp nhạc & Sáng lấp lánh Neon",
}
CONCRETE_TEXT_ANIMATIONS: tuple[str, ...] = tuple(
    key for key in TEXT_ANIMATION_MODES if key != "random"
)

# Color palettes in ASS &HBBGGRR format (no alpha prefix) for high-contrast video readability.
_COLOR_PALETTES: tuple[dict[str, str], ...] = (
    {
        "name": "crisp_ice",
        "title_primary": "FFFFFF",
        "title_glow": "FFB86C",
        "subtitle": "FFE2A8",
        "song_primary": "FFFFFF",
        "outline": "141414",
    },
    {
        "name": "warm_gold",
        "title_primary": "D8F6FF",
        "title_glow": "38A8FF",
        "subtitle": "9AE4FF",
        "song_primary": "F5FAFF",
        "outline": "121010",
    },
    {
        "name": "sunset_amber",
        "title_primary": "E6F2FF",
        "title_glow": "2878FF",
        "subtitle": "C8ECFF",
        "song_primary": "FFFFFF",
        "outline": "161210",
    },
    {
        "name": "emerald_mint",
        "title_primary": "FFFFFF",
        "title_glow": "8CE070",
        "subtitle": "C8FFDF",
        "song_primary": "F6FFF8",
        "outline": "101812",
    },
    {
        "name": "rose_pearl",
        "title_primary": "F6F0FF",
        "title_glow": "B468FF",
        "subtitle": "E4C6FF",
        "song_primary": "FFFFFF",
        "outline": "181016",
    },
)

_TITLE_FONT_CANDIDATES: tuple[str, ...] = (
    "segoesc.ttf",
    "BRUSHSCI.TTF",
    "georgiai.ttf",
    "georgiab.ttf",
    "palabi.ttf",
    "cambriaz.ttf",
    "BOOKOSBI.TTF",
    "timesbi.ttf",
    "Candaraz.ttf",
    "segoeprb.ttf",
    "LeelawUI.ttf",
    "LEELAWAD.TTF",
    "tahomabd.ttf",
    "segoeuib.ttf",
    "arialbd.ttf",
)

_SONG_FONT_CANDIDATES: tuple[str, ...] = (
    "segoeuib.ttf",
    "segoeui.ttf",
    "bahnschrift.ttf",
    "calibrib.ttf",
    "Candarab.ttf",
    "LeelawUI.ttf",
    "LEELAWAD.TTF",
    "tahomabd.ttf",
    "arialbd.ttf",
)

_NUMBER_PREFIX_RE = re.compile(r"^\s*(?:[•\-\*]\s*)?\d{1,3}\s*[\.\)\-:]\s*")


@dataclass(frozen=True)
class FontMetrics:
    path: str
    family_name: str
    units_per_em: int
    advance_by_glyph: tuple[int, ...]
    cmap: dict[int, int]


@dataclass(frozen=True)
class TextPlacementPlan:
    layout_mode: str
    animation_mode: str
    palette: dict[str, str]
    title_font: FontMetrics
    song_font: FontMetrics
    title_text: str
    subtitle_text: str
    title_x: int
    title_y: int
    title_size: int
    title_max_width: int
    subtitle_x: int
    subtitle_y: int
    subtitle_size: int
    song_size: int
    # List of (column_index, align_an, anchor_x, y_top, row_step, max_col_width, rows)
    song_columns: tuple[tuple[int, int, int, int, int, int, tuple[str, ...]], ...]


def _path_key(value: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(value)))


def normalize_effect_folders(
    folders: Iterable[str] | None, *, min_slots: int = 4
) -> list[str]:
    """Normalize effect folder slots while keeping UI slot structure intact."""
    raw = [normalize_path(str(item or "")) if str(item or "").strip() else "" for item in (folders or [])]
    while len(raw) < min_slots:
        raw.append("")
    return raw


def active_effect_folders(folders: Iterable[str] | None) -> list[str]:
    """Return non-empty normalized effect folder paths in configured order."""
    return [
        normalize_path(str(item))
        for item in (folders or [])
        if str(item or "").strip()
    ]


def list_folder_media(folder: str, extensions: Iterable[str]) -> list[Path]:
    """List sorted regular media files directly inside `folder`."""
    clean = normalize_path(str(folder or ""))
    if not clean:
        return []
    root = Path(clean)
    if not root.exists() or not root.is_dir():
        return []
    allowed = {ext.lower() for ext in extensions}
    files = [
        entry
        for entry in root.iterdir()
        if entry.is_file() and entry.suffix.lower() in allowed
    ]
    return sorted(files, key=lambda entry: entry.name.lower())


def pick_least_used_file(
    candidates: list[Path],
    used_paths: Iterable[str],
    rng: random.Random | None = None,
) -> Path:
    """Pick randomly among least-used candidate files so a batch spreads choices evenly."""
    if not candidates:
        raise ValueError("Danh sách file khả dụng đang trống.")
    chooser = rng or random.Random()
    counts: dict[str, int] = {}
    for used in used_paths:
        text = str(used or "").strip()
        if text:
            key = _path_key(text)
            counts[key] = counts.get(key, 0) + 1
    scored = [(counts.get(_path_key(cand), 0), cand) for cand in candidates]
    min_count = min(score for score, _ in scored)
    least_used = [cand for score, cand in scored if score == min_count]
    return chooser.choice(least_used)


def split_graphemes(text: str) -> list[str]:
    """Split text into visual grapheme clusters, preserving accents and tone marks."""
    normalized = unicodedata.normalize("NFC", str(text or ""))
    clusters: list[str] = []
    current = ""
    for ch in normalized:
        cat = unicodedata.category(ch)
        attached = bool(current) and (
            bool(unicodedata.combining(ch))
            or cat in {"Mn", "Me"}
            or ch in {"\ufe0e", "\ufe0f", "\u200d"}
            or current.endswith("\u200d")
        )
        if attached:
            current += ch
        else:
            if current:
                clusters.append(current)
            current = ch
    if current:
        clusters.append(current)
    return clusters


def format_song_list_lines(raw_text: str, *, auto_number: bool = True) -> list[str]:
    """Parse multi-line song text into clean display rows with optional 01. numbering."""
    rows: list[str] = []
    for raw_line in str(raw_text or "").replace("\r\n", "\n").replace("\r", "\n").splitlines():
        clean = " ".join(raw_line.strip().split())
        if not clean:
            continue
        rows.append(clean)
    if not auto_number:
        return rows
    formatted: list[str] = []
    for idx, line in enumerate(rows, 1):
        if _NUMBER_PREFIX_RE.match(line):
            formatted.append(line)
        else:
            formatted.append(f"{idx:02d}. {line}")
    return formatted


def _font_search_dirs() -> list[Path]:
    dirs: list[Path] = []
    windir = os.environ.get("WINDIR") or r"C:\Windows"
    dirs.append(Path(windir) / "Fonts")
    local_app = os.environ.get("LOCALAPPDATA") or ""
    if local_app:
        dirs.append(Path(local_app) / "Microsoft" / "Windows" / "Fonts")
    if Path("/usr/share/fonts").is_dir():
        dirs.append(Path("/usr/share/fonts"))
    return [d for d in dirs if d.is_dir()]


def _read_ttf_tables(blob: bytes) -> dict[bytes, tuple[int, int]]:
    if len(blob) < 12:
        return {}
    tag = blob[:4]
    if tag == b"ttcf" and len(blob) >= 16:
        num_fonts = struct.unpack_from(">I", blob, 8)[0]
        if num_fonts <= 0:
            return {}
        sfnt = struct.unpack_from(">I", blob, 12)[0]
    elif tag in (b"\x00\x01\x00\x00", b"OTTO", b"true", b"typ1"):
        sfnt = 0
    else:
        return {}
    if sfnt + 12 > len(blob):
        return {}
    num_tables = struct.unpack_from(">H", blob, sfnt + 4)[0]
    tables: dict[bytes, tuple[int, int]] = {}
    for idx in range(num_tables):
        rec = sfnt + 12 + idx * 16
        if rec + 16 > len(blob):
            break
        t_tag = blob[rec : rec + 4]
        off, length = struct.unpack_from(">II", blob, rec + 8)
        if off + length <= len(blob):
            tables[t_tag] = (off, length)
    return tables


def _extract_ttf_family_name(blob: bytes, tables: dict[bytes, tuple[int, int]], fallback: str) -> str:
    if b"name" not in tables:
        return fallback
    off, length = tables[b"name"]
    if length < 6:
        return fallback
    count, string_offset = struct.unpack_from(">HH", blob, off + 2)
    storage_start = off + string_offset
    candidates: list[tuple[int, str]] = []
    for idx in range(count):
        rec = off + 6 + idx * 12
        if rec + 12 > off + length:
            break
        plat_id, enc_id, lang_id, name_id, str_len, str_off = struct.unpack_from(">HHHHHH", blob, rec)
        if name_id not in (1, 16):
            continue
        pos = storage_start + str_off
        if pos + str_len > len(blob):
            continue
        raw = blob[pos : pos + str_len]
        try:
            if plat_id in (0, 3):
                decoded = raw.decode("utf-16-be", errors="ignore").strip("\x00 ").strip()
            else:
                decoded = raw.decode("latin-1", errors="ignore").strip("\x00 ").strip()
        except Exception:
            continue
        if not decoded:
            continue
        # Prefer NameID 16 (Typographic Family) when platform 3 & English, then NameID 1
        priority = (100 if name_id == 1 else 200)
        if plat_id == 3:
            priority += 40
        if lang_id == 0x0409:
            priority += 20
        candidates.append((priority, decoded))
    if not candidates:
        return fallback
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _extract_ttf_cmap(blob: bytes, tables: dict[bytes, tuple[int, int]]) -> dict[int, int]:
    if b"cmap" not in tables:
        return {}
    cmap_off, cmap_len = tables[b"cmap"]
    if cmap_len < 4:
        return {}
    cmap_end = cmap_off + cmap_len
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

    mapping: dict[int, int] = {}
    for key in ((3, 10), (0, 4), (0, 3), (3, 1), (0, 1), (0, 0)):
        sub = subtables.get(key)
        if sub is None:
            continue
        fmt = struct.unpack_from(">H", blob, sub)[0]
        if fmt == 12 and sub + 16 <= cmap_end:
            num_groups = struct.unpack_from(">I", blob, sub + 12)[0]
            for g in range(num_groups):
                pos = sub + 16 + g * 12
                if pos + 12 > cmap_end:
                    break
                start_cp, end_cp, start_gid = struct.unpack_from(">III", blob, pos)
                for cp in range(start_cp, min(end_cp, 0x2FFFF) + 1):
                    mapping[cp] = start_gid + (cp - start_cp)
            if mapping:
                return mapping
        elif fmt == 4 and sub + 14 <= cmap_end:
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
            for i in range(seg_count):
                s_cp, e_cp, delta, ro = starts[i], ends[i], deltas[i], ranges[i]
                if s_cp == 0xFFFF and e_cp == 0xFFFF:
                    continue
                for cp in range(s_cp, e_cp + 1):
                    if ro == 0:
                        gid = (cp + delta) & 0xFFFF
                    else:
                        gid_pos = range_arr + i * 2 + ro + (cp - s_cp) * 2
                        if gid_pos + 2 > cmap_end:
                            gid = 0
                        else:
                            raw_gid = struct.unpack_from(">H", blob, gid_pos)[0]
                            gid = ((raw_gid + delta) & 0xFFFF) if raw_gid else 0
                    if gid > 0:
                        mapping[cp] = gid
            if mapping:
                return mapping
    return mapping


def load_font_metrics(font_path: Path | None) -> FontMetrics:
    """Parse TrueType font family name and horizontal advance widths via stdlib struct."""
    if font_path is None or not font_path.is_file():
        return FontMetrics(path="", family_name="Segoe UI", units_per_em=2048, advance_by_glyph=(), cmap={})
    try:
        blob = font_path.read_bytes()
    except OSError:
        return FontMetrics(path=str(font_path), family_name=font_path.stem, units_per_em=2048, advance_by_glyph=(), cmap={})
    tables = _read_ttf_tables(blob)
    family = _extract_ttf_family_name(blob, tables, font_path.stem)
    units_per_em = 2048
    if b"head" in tables:
        h_off, h_len = tables[b"head"]
        if h_len >= 20:
            units_per_em = max(16, struct.unpack_from(">H", blob, h_off + 18)[0])
    num_h_metrics = 0
    if b"hhea" in tables:
        hh_off, hh_len = tables[b"hhea"]
        if hh_len >= 36:
            num_h_metrics = struct.unpack_from(">H", blob, hh_off + 34)[0]
    advances: list[int] = []
    if b"hmtx" in tables and num_h_metrics > 0:
        hm_off, hm_len = tables[b"hmtx"]
        limit = min(num_h_metrics, hm_len // 4)
        for idx in range(limit):
            adv = struct.unpack_from(">H", blob, hm_off + idx * 4)[0]
            advances.append(adv)
    cmap = _extract_ttf_cmap(blob, tables)
    return FontMetrics(
        path=str(font_path),
        family_name=family,
        units_per_em=units_per_em,
        advance_by_glyph=tuple(advances),
        cmap=cmap,
    )


def _fallback_grapheme_advance(glyph: str, font_size: float) -> float:
    base = next((ch for ch in glyph if not unicodedata.combining(ch)), glyph[:1] or " ")
    if base.isspace():
        factor = 0.34
    elif unicodedata.east_asian_width(base) in {"W", "F"}:
        factor = 1.0
    elif base in "ilI.,'`:;!|":
        factor = 0.32
    elif base in "mwMW@#%&":
        factor = 0.88
    elif base.isupper():
        factor = 0.67
    else:
        factor = 0.56
    return max(1.0, font_size * factor)


def measure_grapheme_advance(font: FontMetrics, glyph: str, font_size: float) -> float:
    """Estimate rendered pixel advance width of a Unicode grapheme at `font_size`."""
    if not glyph:
        return 0.0
    base = next(
        (ch for ch in glyph if not unicodedata.combining(ch) and unicodedata.category(ch) not in {"Mn", "Me"}),
        glyph[:1],
    )
    if font.cmap and font.advance_by_glyph:
        gid = font.cmap.get(ord(base))
        if gid is not None:
            adv_idx = min(gid, len(font.advance_by_glyph) - 1)
            raw_adv = font.advance_by_glyph[adv_idx]
            if raw_adv > 0:
                return max(1.0, (raw_adv / float(font.units_per_em)) * font_size)
    return _fallback_grapheme_advance(glyph, font_size)


def measure_text_width(font: FontMetrics, text: str, font_size: float, *, spacing: float = 0.0) -> float:
    """Estimate pixel width of one line of text."""
    clusters = split_graphemes(text)
    if not clusters:
        return 0.0
    return sum(measure_grapheme_advance(font, g, font_size) for g in clusters) + max(0, len(clusters) - 1) * spacing


def _fit_text_ellipsis(font: FontMetrics, text: str, font_size: float, max_width: float) -> str:
    if measure_text_width(font, text, font_size) <= max_width:
        return text
    clusters = split_graphemes(text)
    while len(clusters) > 3:
        clusters.pop()
        candidate = "".join(clusters).rstrip() + "…"
        if measure_text_width(font, candidate, font_size) <= max_width:
            return candidate
    return text


def _pick_compatible_font(
    candidates: tuple[str, ...],
    sample_text: str,
    rng: random.Random,
    *,
    top_pool: int = 5,
) -> FontMetrics:
    dirs = _font_search_dirs()
    available: list[Path] = []
    seen: set[str] = set()
    for name in candidates:
        for base in dirs:
            p = base / name
            if p.is_file():
                key = str(p).casefold()
                if key not in seen:
                    seen.add(key)
                    available.append(p)
                break
    clean_sample = " ".join(str(sample_text or "").split())
    compatible = (
        [p for p in available if font_supports_text(p, clean_sample)]
        if clean_sample
        else list(available)
    )
    pool = compatible[:top_pool] if compatible else available[:top_pool]
    if not pool:
        return FontMetrics(path="", family_name="Segoe UI", units_per_em=2048, advance_by_glyph=(), cmap={})
    return load_font_metrics(rng.choice(pool))


def _split_songs_into_two(songs: list[str]) -> tuple[list[str], list[str]]:
    if len(songs) <= 1:
        return list(songs), []
    mid = (len(songs) + 1) // 2
    return songs[:mid], songs[mid:]


def build_text_placement_plan(
    *,
    title: str,
    subtitle: str = "",
    song_lines: list[str],
    layout_mode: str = "random",
    animation_mode: str = "random",
    rng: random.Random | None = None,
) -> TextPlacementPlan:
    """Choose balanced camera-safe coordinates, font sizes, palette, and animation."""
    chooser = rng or random.Random()
    clean_title = " ".join(str(title or "").split())
    clean_sub = " ".join(str(subtitle or "").split())
    chosen_layout = layout_mode if layout_mode in CONCRETE_TEXT_LAYOUTS else chooser.choice(CONCRETE_TEXT_LAYOUTS)
    chosen_anim = animation_mode if animation_mode in CONCRETE_TEXT_ANIMATIONS else chooser.choice(CONCRETE_TEXT_ANIMATIONS)
    palette = chooser.choice(_COLOR_PALETTES)

    combined_title_sample = f"{clean_title} {clean_sub}".strip()
    song_sample = " ".join(song_lines[:10])
    title_font = _pick_compatible_font(_TITLE_FONT_CANDIDATES, combined_title_sample or song_sample, chooser)
    song_font = _pick_compatible_font(_SONG_FONT_CANDIDATES, song_sample or combined_title_sample, chooser, top_pool=4)

    # Geometry per layout preset on 1920x1080 avoiding top-left/top-right HUD & bottom timecode bar.
    if chosen_layout == "split_center_top":
        title_x, title_y, title_max_w = 960, (175 if clean_sub else 155), 1020
        sub_x, sub_y = 960, 96
        col_specs = (
            ("left", 4, 125, 670, 320, 860),
            ("right", 6, 1795, 670, 320, 860),
        )
        split_cols = _split_songs_into_two(song_lines)
        raw_columns = [
            (col_idx, spec[1], spec[2], spec[3], spec[4], spec[5], rows)
            for col_idx, (spec, rows) in enumerate(zip(col_specs, split_cols))
            if rows
        ]
    elif chosen_layout == "left_showcase":
        title_x, title_y, title_max_w = 530, (295 if clean_sub else 285), 780
        sub_x, sub_y = 530, 230
        if len(song_lines) > 7:
            left_rows, right_rows = _split_songs_into_two(song_lines)
            raw_columns = [
                (0, 4, 125, 385, 385, 860, left_rows),
                (1, 4, 535, 385, 385, 860, right_rows),
            ]
        else:
            raw_columns = [(0, 4, 125, 760, 385, 860, list(song_lines))] if song_lines else []
    elif chosen_layout == "right_showcase":
        title_x, title_y, title_max_w = 1380, (220 if clean_sub else 205), 780
        sub_x, sub_y = 1380, 155
        if len(song_lines) > 8:
            left_rows, right_rows = _split_songs_into_two(song_lines)
            raw_columns = [
                (0, 4, 975, 390, 320, 860, left_rows),
                (1, 4, 1390, 390, 320, 860, right_rows),
            ]
        else:
            raw_columns = [(0, 4, 1020, 750, 320, 860, list(song_lines))] if song_lines else []
    elif chosen_layout == "center_top_left_list":
        title_x, title_y, title_max_w = 960, (175 if clean_sub else 155), 1020
        sub_x, sub_y = 960, 96
        if len(song_lines) > 8:
            left_rows, right_rows = _split_songs_into_two(song_lines)
            raw_columns = [
                (0, 4, 125, 390, 330, 860, left_rows),
                (1, 4, 540, 390, 330, 860, right_rows),
            ]
        else:
            raw_columns = [(0, 4, 125, 760, 330, 860, list(song_lines))] if song_lines else []
    else:  # center_top_right_list
        title_x, title_y, title_max_w = 960, (175 if clean_sub else 155), 1020
        sub_x, sub_y = 960, 96
        if len(song_lines) > 8:
            left_rows, right_rows = _split_songs_into_two(song_lines)
            raw_columns = [
                (0, 4, 975, 390, 330, 860, left_rows),
                (1, 4, 1390, 390, 330, 860, right_rows),
            ]
        else:
            raw_columns = [(0, 4, 1020, 760, 330, 860, list(song_lines))] if song_lines else []

    # Title auto-fit size (randomized around balanced editorial scale, shrunk cleanly to fit box)
    target_title = chooser.randint(84, 102)
    if clean_title:
        ref_w = max(1.0, measure_text_width(title_font, clean_title, 100.0))
        max_fit_title = int(math.floor((title_max_w * 0.94) / ref_w * 100.0))
        title_size = max(40, min(target_title, max_fit_title))
    else:
        title_size = target_title

    sub_size = max(24, min(36, round(title_size * 0.36)))
    if clean_sub:
        ref_sub_w = max(1.0, measure_text_width(song_font, clean_sub, 100.0))
        sub_size = max(22, min(sub_size, int(math.floor((title_max_w * 0.72) / ref_sub_w * 100.0))))

    # Song list auto-fit size across all columns
    target_song = chooser.randint(27, 33)
    song_size = target_song
    if raw_columns:
        max_fit_candidates = [target_song]
        for _col_idx, _an, _ax, max_w, y_min, y_max, rows in raw_columns:
            if not rows:
                continue
            avail_h = max(80, y_max - y_min)
            h_fit = int(math.floor(avail_h / (len(rows) * 1.42)))
            max_fit_candidates.append(h_fit)
            widest_100 = max(measure_text_width(song_font, row, 100.0) for row in rows)
            if widest_100 > 0:
                w_fit = int(math.floor((max_w * 0.96) / widest_100 * 100.0))
                max_fit_candidates.append(w_fit)
        song_size = max(18, min(34, min(max_fit_candidates)))

    fitted_columns: list[tuple[int, int, int, int, int, int, tuple[str, ...]]] = []
    for col_idx, align_an, anchor_x, max_w, y_min, y_max, rows in raw_columns:
        clipped_rows = tuple(_fit_text_ellipsis(song_font, row, song_size, max_w * 0.97) for row in rows)
        row_step = max(song_size + 10, min(round(song_size * 1.48), (y_max - y_min) // max(1, len(clipped_rows))))
        total_h = row_step * len(clipped_rows)
        y_top = max(y_min, y_max - total_h + row_step // 2)
        fitted_columns.append((col_idx, align_an, anchor_x, y_top, row_step, max_w, clipped_rows))

    return TextPlacementPlan(
        layout_mode=chosen_layout,
        animation_mode=chosen_anim,
        palette=palette,
        title_font=title_font,
        song_font=song_font,
        title_text=clean_title,
        subtitle_text=clean_sub,
        title_x=title_x,
        title_y=title_y,
        title_size=title_size,
        title_max_width=title_max_w,
        subtitle_x=sub_x,
        subtitle_y=sub_y,
        subtitle_size=sub_size,
        song_size=song_size,
        song_columns=tuple(fitted_columns),
    )


def ass_escape_text(value: str) -> str:
    """Escape text for ASS Dialogue payload lines."""
    return (
        str(value or "")
        .replace("\\", r"\\")
        .replace("{", r"\{")
        .replace("}", r"\}")
        .replace("\r\n", r"\N")
        .replace("\n", r"\N")
        .replace("\r", r"\N")
    )


def _ass_time(seconds: float) -> str:
    clamped = max(0.0, float(seconds))
    total_cs = int(round(clamped * 100.0))
    cs = total_cs % 100
    total_s = total_cs // 100
    sec = total_s % 60
    total_m = total_s // 60
    mins = total_m % 60
    hrs = total_m // 60
    return f"{hrs}:{mins:02d}:{sec:02d}.{cs:02d}"


def _dialogue_line(layer: int, start: float, end: float, style: str, body: str) -> str:
    return f"Dialogue: {layer},{_ass_time(start)},{_ass_time(end)},{style},,0,0,0,,{body}"


def _title_glyph_centers(plan: TextPlacementPlan) -> list[tuple[str, float, float]]:
    clusters = split_graphemes(plan.title_text)
    if not clusters:
        return []
    widths = [measure_grapheme_advance(plan.title_font, g, plan.title_size) for g in clusters]
    total_w = sum(widths) + max(0, len(widths) - 1) * 2.0
    cursor = float(plan.title_x) - total_w / 2.0
    out: list[tuple[str, float, float]] = []
    for g, w in zip(clusters, widths):
        cx = cursor + w / 2.0
        if g.strip():
            out.append((g, cx, float(plan.title_y)))
        cursor += w + 2.0
    return out


def _append_segmented_motion_glyph(
    events: list[str],
    *,
    glyph: str,
    t0: float,
    t1: float,
    step_sec: float,
    pos_fn,
    style: str = "TitleMain",
    layer: int = 1,
    extra_tags: str = "",
) -> None:
    """Emit contiguous piecewise linear \\move segments simulating smooth wave/bounce."""
    escaped = ass_escape_text(glyph)
    total = max(0.2, t1 - t0)
    steps = max(2, int(math.ceil(total / step_sec)))
    seg_len = total / steps
    for s in range(steps):
        sa = t0 + s * seg_len
        sb = min(t1, t0 + (s + 1) * seg_len)
        xa, ya = pos_fn(sa - t0)
        xb, yb = pos_fn(sb - t0)
        seg_ms = max(40, int(round((sb - sa) * 1000)))
        fade_parts = []
        if s == 0:
            fade_parts.append(f"\\fad({min(450, seg_ms)},0)")
        elif s == steps - 1:
            fade_parts.append(f"\\fad(0,{min(450, seg_ms)})")
        tags = "".join(fade_parts)
        events.append(
            _dialogue_line(
                layer,
                sa,
                sb,
                style,
                f"{{\\an5\\move({xa:.1f},{ya:.1f},{xb:.1f},{yb:.1f},0,{seg_ms}){tags}{extra_tags}}}{escaped}",
            )
        )


def build_playlist_ass_script(
    plan: TextPlacementPlan,
    *,
    duration_seconds: float,
) -> str:
    """Generate a UTF-8 ASS subtitle script for the configured layout & animation."""
    dur = max(1.5, float(duration_seconds))
    cycle_count = max(1, round(dur / 18.0)) if dur >= 18.0 else 1
    cycle_len = dur / cycle_count

    pal = plan.palette
    styles = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {CANVAS_WIDTH}",
        f"PlayResY: {CANVAS_HEIGHT}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: TitleGlow,{plan.title_font.family_name},{plan.title_size},&H48{pal['title_glow']},&H000000FF,&H55{pal['title_glow']},&H00000000,-1,0,0,0,100,100,2,0,1,8,0,5,30,30,30,1",
        f"Style: TitleMain,{plan.title_font.family_name},{plan.title_size},&H00{pal['title_primary']},&H000000FF,&H00{pal['outline']},&H90000000,-1,0,0,0,100,100,2,0,1,3.2,2.5,5,30,30,30,1",
        f"Style: Subtitle,{plan.song_font.family_name},{plan.subtitle_size},&H00{pal['subtitle']},&H000000FF,&H00{pal['outline']},&H80000000,-1,0,0,0,100,100,3,0,1,2.2,1.5,5,30,30,30,1",
        f"Style: SongMain,{plan.song_font.family_name},{plan.song_size},&H00{pal['song_primary']},&H000000FF,&H00{pal['outline']},&H88000000,-1,0,0,0,100,100,0.4,0,1,2.2,1.8,4,30,30,30,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    events: list[str] = []
    anim = plan.animation_mode

    for cyc in range(cycle_count):
        t0 = cyc * cycle_len
        t1 = dur if cyc == cycle_count - 1 else (cyc + 1) * cycle_len
        cyc_ms = max(600, int(round((t1 - t0) * 1000)))
        fad_in = min(550, cyc_ms // 6)
        fad_out = min(550, cyc_ms // 6)
        mid_ms = cyc_ms // 2
        hold_end = max(fad_in + 200, cyc_ms - fad_out)

        # Subtitle label (e.g. PLAYLIST)
        if plan.subtitle_text:
            esc_sub = ass_escape_text(plan.subtitle_text.upper())
            events.append(
                _dialogue_line(
                    1,
                    t0,
                    t1,
                    "Subtitle",
                    f"{{\\an5\\pos({plan.subtitle_x},{plan.subtitle_y})\\fad({fad_in},{fad_out})\\fscx96\\fscy96\\t(0,{mid_ms},\\fscx103\\fscy103)\\t({mid_ms},{cyc_ms},\\fscx97\\fscy97)}}{esc_sub}",
                )
            )

        # Title layer animations
        if plan.title_text:
            esc_title = ass_escape_text(plan.title_text)
            tx1 = max(20, plan.title_x - plan.title_max_width // 2 - 40)
            tx2 = min(CANVAS_WIDTH - 20, plan.title_x + plan.title_max_width // 2 + 40)
            ty1 = max(10, plan.title_y - round(plan.title_size * 0.85))
            ty2 = min(CANVAS_HEIGHT - 10, plan.title_y + round(plan.title_size * 0.85))

            if anim == "fade_in_out":
                events.append(
                    _dialogue_line(
                        0,
                        t0,
                        t1,
                        "TitleGlow",
                        f"{{\\an5\\pos({plan.title_x},{plan.title_y})\\fad({fad_in + 150},{fad_out + 150})\\blur9\\fscx97\\fscy97\\t(0,{mid_ms},\\fscx104\\fscy104\\blur12)\\t({mid_ms},{cyc_ms},\\fscx98\\fscy98\\blur8)}}{esc_title}",
                    )
                )
                events.append(
                    _dialogue_line(
                        1,
                        t0,
                        t1,
                        "TitleMain",
                        f"{{\\an5\\pos({plan.title_x},{plan.title_y})\\fad({fad_in + 150},{fad_out + 150})}}{esc_title}",
                    )
                )
            elif anim == "wave":
                glyphs = _title_glyph_centers(plan)
                amp = max(6.0, plan.title_size * 0.14)
                for idx, (glyph, cx, cy) in enumerate(glyphs):
                    phase = idx * 0.58
                    _append_segmented_motion_glyph(
                        events,
                        glyph=glyph,
                        t0=t0,
                        t1=t1,
                        step_sec=0.45,
                        pos_fn=lambda elapsed, cx=cx, cy=cy, phase=phase, amp=amp: (
                            cx,
                            cy + amp * math.sin(2.0 * math.pi * 0.55 * elapsed - phase),
                        ),
                    )
            elif anim == "bounce":
                glyphs = _title_glyph_centers(plan)
                amp = max(8.0, plan.title_size * 0.18)
                for idx, (glyph, cx, cy) in enumerate(glyphs):
                    phase = idx * 0.50
                    _append_segmented_motion_glyph(
                        events,
                        glyph=glyph,
                        t0=t0,
                        t1=t1,
                        step_sec=0.35,
                        pos_fn=lambda elapsed, cx=cx, cy=cy, phase=phase, amp=amp: (
                            cx,
                            cy - amp * abs(math.sin(math.pi * 0.85 * elapsed - phase)),
                        ),
                    )
            elif anim == "zoom_pulse":
                q1 = max(200, cyc_ms // 4)
                q2 = max(q1 + 200, cyc_ms // 2)
                q3 = max(q2 + 200, (cyc_ms * 3) // 4)
                events.append(
                    _dialogue_line(
                        0,
                        t0,
                        t1,
                        "TitleGlow",
                        f"{{\\an5\\pos({plan.title_x},{plan.title_y})\\fad({fad_in},{fad_out})\\blur10\\fscx76\\fscy76\\t(0,{q1},\\fscx108\\fscy108)\\t({q1},{q2},\\fscx93\\fscy93)\\t({q2},{q3},\\fscx107\\fscy107)\\t({q3},{cyc_ms},\\fscx80\\fscy80)}}{esc_title}",
                    )
                )
                events.append(
                    _dialogue_line(
                        1,
                        t0,
                        t1,
                        "TitleMain",
                        f"{{\\an5\\pos({plan.title_x},{plan.title_y})\\fad({fad_in},{fad_out})\\fscx78\\fscy78\\t(0,{q1},\\fscx106\\fscy106)\\t({q1},{q2},\\fscx95\\fscy95)\\t({q2},{q3},\\fscx105\\fscy105)\\t({q3},{cyc_ms},\\fscx82\\fscy82)}}{esc_title}",
                    )
                )
            elif anim == "char_spin_lr":
                glyphs = _title_glyph_centers(plan)
                step_ms = max(45, min(110, 1400 // max(1, len(glyphs))))
                for idx, (glyph, cx, cy) in enumerate(glyphs):
                    d1 = min(max(0, cyc_ms - 600), 80 + idx * step_ms)
                    d2 = min(cyc_ms - 100, d1 + 480)
                    mid_spin = (d1 + d2) // 2
                    tags = (
                        f"\\an5\\pos({cx:.1f},{cy:.1f})\\fad({fad_in},{fad_out})"
                        f"\\frz0\\t({d1},{d2},\\frz360)"
                        f"\\t({d1},{mid_spin},\\fscx118\\fscy118)\\t({mid_spin},{d2},\\fscx100\\fscy100)"
                    )
                    if cyc_ms > d2 + 2400:
                        s1 = min(cyc_ms - 900, mid_ms + idx * step_ms)
                        s2 = min(cyc_ms - 150, s1 + 460)
                        tags += f"\\t({s1},{s2},\\frz720)"
                    events.append(_dialogue_line(1, t0, t1, "TitleMain", f"{{{tags}}}{ass_escape_text(glyph)}"))
            elif anim == "flip_3d_lr":
                glyphs = _title_glyph_centers(plan)
                step_ms = max(45, min(105, 1300 // max(1, len(glyphs))))
                for idx, (glyph, cx, cy) in enumerate(glyphs):
                    d1 = min(max(0, cyc_ms - 600), 60 + idx * step_ms)
                    d2 = min(cyc_ms - 100, d1 + 520)
                    tags = (
                        f"\\an5\\pos({cx:.1f},{cy:.1f})\\fad(120,{fad_out})"
                        f"\\fry-90\\alpha&HE0&\\t({d1},{d1 + 80},\\alpha&H00&)\\t({d1},{d2},\\fry0)"
                    )
                    if cyc_ms > d2 + 2500:
                        s1 = min(cyc_ms - 900, mid_ms + idx * step_ms)
                        s2 = min(cyc_ms - 150, s1 + 520)
                        tags += f"\\t({s1},{s2},\\fry360)"
                    events.append(_dialogue_line(1, t0, t1, "TitleMain", f"{{{tags}}}{ass_escape_text(glyph)}"))
            elif anim == "wipe_lr_tb":
                wipe_end = min(hold_end, 1350)
                events.append(
                    _dialogue_line(
                        0,
                        t0,
                        t1,
                        "TitleGlow",
                        f"{{\\an5\\pos({plan.title_x},{plan.title_y})\\fad({fad_in},{fad_out})\\blur8\\clip({tx1},{ty1},{tx1},{ty2})\\t(80,{wipe_end},\\clip({tx1},{ty1},{tx2},{ty2}))}}{esc_title}",
                    )
                )
                events.append(
                    _dialogue_line(
                        1,
                        t0,
                        t1,
                        "TitleMain",
                        f"{{\\an5\\pos({plan.title_x},{plan.title_y})\\fad({fad_in},{fad_out})\\clip({tx1},{ty1},{tx1},{ty2})\\t(80,{wipe_end},\\clip({tx1},{ty1},{tx2},{ty2}))}}{esc_title}",
                    )
                )
            elif anim == "curtain_tb_lr":
                wipe_end = min(hold_end, 1150)
                events.append(
                    _dialogue_line(
                        0,
                        t0,
                        t1,
                        "TitleGlow",
                        f"{{\\an5\\pos({plan.title_x},{plan.title_y})\\fad({fad_in},{fad_out})\\blur8\\clip({tx1},{ty1},{tx2},{ty1})\\t(80,{wipe_end},\\clip({tx1},{ty1},{tx2},{ty2}))}}{esc_title}",
                    )
                )
                events.append(
                    _dialogue_line(
                        1,
                        t0,
                        t1,
                        "TitleMain",
                        f"{{\\an5\\pos({plan.title_x},{plan.title_y})\\fad({fad_in},{fad_out})\\clip({tx1},{ty1},{tx2},{ty1})\\t(80,{wipe_end},\\clip({tx1},{ty1},{tx2},{ty2}))}}{esc_title}",
                    )
                )
            elif anim == "focus_glide":
                glide_end = min(hold_end, 900)
                events.append(
                    _dialogue_line(
                        1,
                        t0,
                        t1,
                        "TitleMain",
                        f"{{\\an5\\move({plan.title_x},{plan.title_y - 26},{plan.title_x},{plan.title_y},0,{glide_end})\\fad({fad_in},{fad_out})\\blur14\\fscx108\\fscy108\\t(0,{glide_end},\\blur0\\fscx100\\fscy100)}}{esc_title}",
                    )
                )
            else:  # neon_sway
                q1 = max(200, cyc_ms // 4)
                q2 = max(q1 + 200, cyc_ms // 2)
                q3 = max(q2 + 200, (cyc_ms * 3) // 4)
                events.append(
                    _dialogue_line(
                        0,
                        t0,
                        t1,
                        "TitleGlow",
                        f"{{\\an5\\pos({plan.title_x},{plan.title_y})\\fad({fad_in},{fad_out})\\blur11\\frz-2\\t(0,{q1},\\frz2\\blur14)\\t({q1},{q2},\\frz-1.5\\blur9)\\t({q2},{q3},\\frz1.5\\blur14)\\t({q3},{cyc_ms},\\frz0\\blur10)}}{esc_title}",
                    )
                )
                events.append(
                    _dialogue_line(
                        1,
                        t0,
                        t1,
                        "TitleMain",
                        f"{{\\an5\\pos({plan.title_x},{plan.title_y})\\fad({fad_in},{fad_out})\\frz-2\\t(0,{q1},\\frz2)\\t({q1},{q2},\\frz-1.5)\\t({q2},{q3},\\frz1.5)\\t({q3},{cyc_ms},\\frz0)}}{esc_title}",
                    )
                )

        # Song rows (sequentially animated per column and top-to-bottom)
        for col_idx, align_an, anchor_x, y_top, row_step, max_col_w, rows in plan.song_columns:
            stagger = max(70, min(190, 1800 // max(1, len(rows))))
            col_start_offset = col_idx * 160
            for r_idx, row_text in enumerate(rows):
                ry = y_top + r_idx * row_step
                esc_row = ass_escape_text(row_text)
                delay = min(max(0, cyc_ms - 800), col_start_offset + r_idx * stagger)
                if align_an == 6:
                    rx1 = max(10, anchor_x - max_col_w - 20)
                    rx2 = min(CANVAS_WIDTH - 10, anchor_x + 20)
                else:
                    rx1 = max(10, anchor_x - 20)
                    rx2 = min(CANVAS_WIDTH - 10, anchor_x + max_col_w + 20)
                ry1 = max(10, ry - round(row_step * 0.52))
                ry2 = min(CANVAS_HEIGHT - 10, ry + round(row_step * 0.52))

                if anim in ("wipe_lr_tb", "curtain_tb_lr"):
                    w_end = min(cyc_ms - 120, delay + 680)
                    if anim == "wipe_lr_tb":
                        clip0 = f"({rx2},{ry1},{rx2},{ry2})" if align_an == 6 else f"({rx1},{ry1},{rx1},{ry2})"
                    else:
                        clip0 = f"({rx1},{ry1},{rx2},{ry1})"
                    events.append(
                        _dialogue_line(
                            1,
                            t0,
                            t1,
                            "SongMain",
                            f"{{\\an{align_an}\\pos({anchor_x},{ry})\\fad(120,{fad_out})\\clip{clip0}\\t({delay},{w_end},\\clip({rx1},{ry1},{rx2},{ry2}))}}{esc_row}",
                        )
                    )
                elif anim in ("wave", "bounce"):
                    amp = max(2.5, plan.song_size * 0.11)
                    _append_segmented_motion_glyph(
                        events,
                        glyph=row_text,
                        t0=t0,
                        t1=t1,
                        step_sec=0.65,
                        style="SongMain",
                        pos_fn=lambda elapsed, ax=anchor_x, ry=ry, p=(r_idx * 0.45 + col_idx * 0.8), amp=amp, bounce=(anim == "bounce"): (
                            ax,
                            ry - amp * abs(math.sin(math.pi * 0.65 * elapsed - p))
                            if bounce
                            else ry + amp * math.sin(2.0 * math.pi * 0.45 * elapsed - p),
                        ),
                        extra_tags=f"\\an{align_an}",
                    )
                elif anim == "zoom_pulse":
                    z_end = min(cyc_ms - 250, delay + 550)
                    z_mid = min(cyc_ms - 120, max(z_end + 300, mid_ms + r_idx * 70))
                    events.append(
                        _dialogue_line(
                            1,
                            t0,
                            t1,
                            "SongMain",
                            f"{{\\an{align_an}\\pos({anchor_x},{ry})\\fad(150,{fad_out})\\fscx86\\fscy86\\t({delay},{z_end},\\fscx104\\fscy104)\\t({z_end},{z_mid},\\fscx97\\fscy97)\\t({z_mid},{cyc_ms},\\fscx101\\fscy101)}}{esc_row}",
                        )
                    )
                elif anim in ("char_spin_lr", "flip_3d_lr"):
                    s_end = min(cyc_ms - 120, delay + 480)
                    tag = "\\frz-6\\t({d},{e},\\frz0)" if anim == "char_spin_lr" else "\\fry-75\\t({d},{e},\\fry0)"
                    events.append(
                        _dialogue_line(
                            1,
                            t0,
                            t1,
                            "SongMain",
                            f"{{\\an{align_an}\\pos({anchor_x},{ry})\\alpha&HE0&\\fad(120,{fad_out})\\t({delay},{min(cyc_ms - 80, delay + 220)},\\alpha&H00&){tag.format(d=delay, e=s_end)}}}{esc_row}",
                        )
                    )
                elif anim == "focus_glide":
                    g_end = min(cyc_ms - 120, delay + 580)
                    dx = 26 if align_an == 6 else -26
                    events.append(
                        _dialogue_line(
                            1,
                            t0,
                            t1,
                            "SongMain",
                            f"{{\\an{align_an}\\move({anchor_x + dx},{ry},{anchor_x},{ry},{delay},{g_end})\\fad(140,{fad_out})\\blur8\\t({delay},{g_end},\\blur0)}}{esc_row}",
                        )
                    )
                else:  # fade_in_out, neon_sway
                    pulse_t1 = min(cyc_ms - 300, delay + 480)
                    pulse_t2 = min(cyc_ms - 150, max(pulse_t1 + 400, mid_ms + r_idx * 90))
                    sway_tag = "\\frz-0.8\\t(0,{m},\\frz0.8)\\t({m},{e},\\frz0)".format(m=mid_ms, e=cyc_ms) if anim == "neon_sway" else ""
                    events.append(
                        _dialogue_line(
                            1,
                            t0,
                            t1,
                            "SongMain",
                            f"{{\\an{align_an}\\pos({anchor_x},{ry})\\alpha&HE8&\\fad(150,{fad_out})\\t({delay},{pulse_t1},\\alpha&H00&\\1c&H{pal['subtitle']}&)\\t({pulse_t1},{pulse_t2},\\1c&H{pal['song_primary']}&){sway_tag}}}{esc_row}",
                        )
                    )

    return "\n".join(styles + events) + "\n"


def probe_overlay_stream(path: Path) -> dict[str, bool]:
    """Inspect whether an overlay file is still image or carries an alpha channel."""
    ext = path.suffix.lower()
    if ext in STILL_IMAGE_EXTENSIONS:
        return {"is_still": True, "has_alpha": True}
    if ext == ".gif":
        return {"is_still": False, "has_alpha": True}
    try:
        proc = run_owned_process(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=pix_fmt", "-of", "json", str(path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        import json as _json
        streams = (_json.loads(proc.stdout) or {}).get("streams") or []
        pix_fmt = str(streams[0].get("pix_fmt") or "").lower() if streams else ""
    except Exception:
        pix_fmt = ""
    has_alpha = pix_fmt.startswith(_ALPHA_PIX_FMT_PREFIXES) or ext == ".mov"
    return {"is_still": False, "has_alpha": has_alpha}


def _normalize_background_for_dissolve(
    source_video: Path,
    work_dir: Path,
    *,
    width: int,
    height: int,
    fps: int,
    quality_args: list[str],
) -> Path:
    normalized = work_dir / "bg_normalized.mp4"
    run_owned_process(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(source_video),
            "-vf", f"fps={fps},scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},setsar=1,format=yuv420p",
            "-an", "-c:v", "libx264", "-preset", "veryfast", *quality_args,
            str(normalized),
        ],
        check=True,
    )
    return normalized


def compose_master_playlist_video(
    *,
    source_video_path: str | Path,
    output_path: str | Path,
    effect_paths: Iterable[str | Path] = (),
    text_overlay_enabled: bool = True,
    overlay_title: str = "",
    overlay_subtitle: str = "",
    overlay_song_list: str = "",
    auto_number_songs: bool = True,
    text_layout_mode: str = "random",
    text_animation_mode: str = "random",
    target_duration: float | None = None,
    loop_transition: bool = True,
    video_bitrate: str | None = None,
    rng: random.Random | None = None,
) -> dict[str, str]:
    """Render a seamless 1080p master clip combining background + effects + text."""
    check_stopped()
    src_video = Path(normalize_path(str(source_video_path)))
    if not src_video.is_file():
        raise FileNotFoundError(f"Không tìm thấy video nền: {src_video}")
    dest = Path(normalize_path(str(output_path)))
    dest.parent.mkdir(parents=True, exist_ok=True)
    part_out = dest.with_name(f".{dest.stem}.part{dest.suffix or '.mp4'}")

    chooser = rng or random.Random()
    if target_duration is not None and float(target_duration) > 0:
        master_duration = max(min(float(target_duration), MIN_MASTER_CLIP_SECONDS), min(float(target_duration), DEFAULT_MASTER_CLIP_SECONDS))
    else:
        master_duration = DEFAULT_MASTER_CLIP_SECONDS

    effect_files: list[Path] = []
    for raw_eff in effect_paths:
        clean_eff = normalize_path(str(raw_eff or ""))
        if clean_eff:
            eff_path = Path(clean_eff)
            if not eff_path.is_file():
                raise FileNotFoundError(f"Không tìm thấy file hiệu ứng: {eff_path}")
            effect_files.append(eff_path)

    songs = format_song_list_lines(overlay_song_list, auto_number=auto_number_songs) if text_overlay_enabled else []
    clean_title = " ".join(str(overlay_title or "").split()) if text_overlay_enabled else ""
    clean_sub = " ".join(str(overlay_subtitle or "").split()) if text_overlay_enabled else ""
    has_text = bool(text_overlay_enabled and (clean_title or clean_sub or songs))

    plan: TextPlacementPlan | None = None
    if has_text:
        plan = build_text_placement_plan(
            title=clean_title,
            subtitle=clean_sub,
            song_lines=songs,
            layout_mode=text_layout_mode,
            animation_mode=text_animation_mode,
            rng=chooser,
        )

    q_args = _video_quality_args(qsv=False, video_bitrate=video_bitrate)
    _w, _h, _fps, bg_dur = probe_video_geometry(str(src_video))

    with tempfile.TemporaryDirectory(prefix="tv-aio-compose-") as tmp_dir:
        work_dir = Path(tmp_dir)
        bg_input_args = ["-stream_loop", "-1", "-i", str(src_video)]
        if loop_transition and 0.45 < bg_dur < master_duration:
            try:
                norm_bg = _normalize_background_for_dissolve(
                    src_video,
                    work_dir,
                    width=CANVAS_WIDTH,
                    height=CANVAS_HEIGHT,
                    fps=CANVAS_FPS,
                    quality_args=q_args,
                )
                norm_dur = get_video_duration(str(norm_bg))
                playlist = create_dissolve_loop_playlist(
                    str(norm_bg),
                    video_duration=norm_dur,
                    target_duration=master_duration,
                    work_dir=tmp_dir,
                    quality_args=q_args,
                )
                if playlist is not None:
                    bg_input_args = ["-f", "concat", "-safe", "0", "-i", str(playlist)]
            except Exception as exc:
                logger.warning("Dissolve normalize fallback for {}: {}", src_video.name, exc)
                bg_input_args = ["-stream_loop", "-1", "-i", str(src_video)]

        inputs: list[str] = list(bg_input_args)
        filters: list[str] = [
            f"[0:v:0]fps={CANVAS_FPS},scale={CANVAS_WIDTH}:{CANVAS_HEIGHT}:force_original_aspect_ratio=increase,"
            f"crop={CANVAS_WIDTH}:{CANVAS_HEIGHT},setsar=1,format=rgba[v0]"
        ]
        current_label = "v0"
        for idx, eff in enumerate(effect_files, 1):
            info = probe_overlay_stream(eff)
            if info["is_still"]:
                inputs += ["-loop", "1", "-framerate", str(CANVAS_FPS), "-i", str(eff)]
            else:
                inputs += ["-stream_loop", "-1", "-i", str(eff)]
            key_filter = "" if info["has_alpha"] else ",colorkey=0x000000:0.10:0.12"
            ov_label = f"ov{idx}"
            next_label = f"v{idx}"
            filters.append(
                f"[{idx}:v:0]fps={CANVAS_FPS},scale={CANVAS_WIDTH}:{CANVAS_HEIGHT},setsar=1{key_filter},format=rgba[{ov_label}]"
            )
            filters.append(
                f"[{current_label}][{ov_label}]overlay=0:0:shortest=1:format=auto[{next_label}]"
            )
            current_label = next_label

        ass_filter = ""
        if plan is not None:
            ass_path = work_dir / "overlay.ass"
            ass_script = build_playlist_ass_script(plan, duration_seconds=master_duration)
            ass_path.write_text(ass_script, encoding="utf-8-sig")
            ass_filter = f"ass='{ffmpeg_escape_filter_path(str(ass_path))}',"

        use_qsv = has_working_h264_qsv()

        def _build_encode_cmd(*, qsv: bool) -> list[str]:
            pix_fmt = "nv12" if qsv else "yuv420p"
            graph = ";".join(filters) + f";[{current_label}]{ass_filter}format={pix_fmt}[outv]"
            cmd = [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-stats", "-y",
                *inputs,
                "-filter_complex", graph,
                "-map", "[outv]",
                "-t", f"{master_duration:.6f}",
                "-an",
            ]
            if qsv:
                cmd += [
                    "-c:v", "h264_qsv", "-preset", "veryfast",
                    *_video_quality_args(qsv=True, video_bitrate=video_bitrate),
                    "-pix_fmt", "nv12", str(part_out),
                ]
            else:
                cmd += [
                    "-c:v", "libx264", "-preset", "veryfast",
                    *_video_quality_args(qsv=False, video_bitrate=video_bitrate),
                    "-pix_fmt", "yuv420p", str(part_out),
                ]
            return cmd

        try:
            try:
                run_owned_process(_build_encode_cmd(qsv=use_qsv), check=True)
            except subprocess.CalledProcessError:
                if not use_qsv:
                    raise
                logger.warning("QSV compose failed for {}; retrying with CPU libx264", dest.name)
                run_owned_process(_build_encode_cmd(qsv=False), check=True)
            os.replace(part_out, dest)
        finally:
            try:
                part_out.unlink(missing_ok=True)
            except OSError:
                pass

    return {
        "video_path": str(dest),
        "layout_mode": plan.layout_mode if plan else "",
        "animation_mode": plan.animation_mode if plan else "",
        "title_font": plan.title_font.family_name if plan else "",
        "song_font": plan.song_font.family_name if plan else "",
    }
