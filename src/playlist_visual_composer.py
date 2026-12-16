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
from collections import Counter, deque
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
from src.video_publishing import reference_search_query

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
CONCRETE_SINGER_TEXT_LAYOUTS: tuple[str, ...] = (
    "singer_left_right_stage",
    "singer_right_left_stage",
    "singer_center_split_stage",
    "singer_bottom_left_header_top",
    "singer_bottom_right_header_top",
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

_TITLE_PRIMARY_FONTS: tuple[str, ...] = (
    "SCRIPTBL.TTF",       # Script MT Bold (lush calligraphic brush script)
    "segoescb.ttf",       # Segoe Script Bold
    "BRUSHSCI.TTF",       # Brush Script MT
    "HARLOWSI.TTF",       # Harlow Solid Italic
    "FORTE.TTF",          # Forte
    "LCALLIG.TTF",        # Lucida Calligraphy
    "MTCORSVA.TTF",       # Monotype Corsiva
    "Gabriola.ttf",       # Gabriola
    "PRISTINA.TTF",       # Pristina
    "COOPBL.TTF",         # Cooper Black
    "BOOKOSBI.TTF",       # Bookman Old Style Bold Italic
    "SCHLBKBI.TTF",       # Century Schoolbook Bold Italic
    "GARABD.TTF",         # Garamond Bold
    "georgiaz.ttf",       # Georgia Bold Italic
    "ELEPHNTI.TTF",       # Elephant Italic
    "ROCKBI.TTF",         # Rockwell Bold Italic
    "GOTHICBI.TTF",       # Century Gothic Bold Italic
    "GILBI___.TTF",       # Gill Sans MT Bold Italic
    "palabi.ttf",         # Palatino Linotype Bold Italic (supports full Vietnamese)
    "cambriaz.ttf",       # Cambria Bold Italic (supports full Vietnamese)
    "constanz.ttf",       # Constantia Bold Italic (supports full Vietnamese)
    "SitkaVF-Italic.ttf", # Sitka Italic (supports full Vietnamese)
    "Candaraz.ttf",       # Candara Bold Italic (supports full Vietnamese)
    "corbelz.ttf",        # Corbel Bold Italic (supports full Vietnamese)
    "timesbi.ttf",        # Times New Roman Bold Italic (supports full Vietnamese)
)
_TITLE_FALLBACK_FONTS: tuple[str, ...] = (
    "bahnschrift.ttf",
    "seguibli.ttf",
    "segoeuib.ttf",
    "LeelaUIb.ttf",
    "LeelawUI.ttf",
    "LEELAWAD.TTF",
    "tahomabd.ttf",
    "arialbd.ttf",
)
_TITLE_FONT_CANDIDATES: tuple[str, ...] = _TITLE_PRIMARY_FONTS + _TITLE_FALLBACK_FONTS

_SCRIPT_TITLE_FAMILIES: frozenset[str] = frozenset({
    "script mt bold",
    "segoe script",
    "brush script mt",
    "harlow solid italic",
    "forte",
    "lucida calligraphy",
    "monotype corsiva",
    "gabriola",
    "pristina",
})

_SONG_PRIMARY_FONTS: tuple[str, ...] = (
    "Candarab.ttf",
    "corbelb.ttf",
    "GOTHICB.TTF",
    "GILB____.TTF",
    "seguisbi.ttf",
    "calibrib.ttf",
    "bahnschrift.ttf",
    "palab.ttf",
    "constanb.ttf",
    "cambriab.ttf",
    "BOOKOSB.TTF",
    "georgiab.ttf",
    "SitkaVF.ttf",
    "trebucbd.ttf",
)
_SONG_FALLBACK_FONTS: tuple[str, ...] = (
    "segoeuib.ttf",
    "LeelaUIb.ttf",
    "LeelawUI.ttf",
    "LEELAWAD.TTF",
    "tahomabd.ttf",
    "arialbd.ttf",
)
_SONG_FONT_CANDIDATES: tuple[str, ...] = _SONG_PRIMARY_FONTS + _SONG_FALLBACK_FONTS

_TYPOGRAPHY_PRESETS: tuple[dict[str, bool], ...] = (
    {"title_italic": True, "subtitle_italic": False, "song_italic": False, "song_bold": True},
    {"title_italic": False, "subtitle_italic": True, "song_italic": True, "song_bold": True},
    {"title_italic": True, "subtitle_italic": True, "song_italic": True, "song_bold": False},
    {"title_italic": False, "subtitle_italic": False, "song_italic": False, "song_bold": True},
    {"title_italic": True, "subtitle_italic": False, "song_italic": True, "song_bold": True},
    {"title_italic": False, "subtitle_italic": False, "song_italic": False, "song_bold": False},
)

_FONT_METRICS_CACHE: dict[str, FontMetrics] = {}

_NUMBER_PREFIX_RE = re.compile(r"^\s*(?:[•\-\*]\s*)?\d{1,3}\s*[\.\)\-:]\s*")
_COPY_INDEX_SUFFIX_RE = re.compile(r"\s*\(\d{1,2}\)\s*$")
_HASHTAG_RE = re.compile(r"#\S+")
_LONG_PAREN_LIST_RE = re.compile(r"\([^)]{18,}\)")
_DESC_TIMESTAMP_RE = re.compile(
    r"^\s*(?:[-•\*]\s*)?(?:\d{1,3}\s*[\.\)\-:]\s*)?(?:\[?\(?\d{1,2}:\d{2}(?::\d{2})?\)?\]?)\s*[-–—:|]*\s*(.+?)\s*$"
)
_DESC_TRAILING_TIME_RE = re.compile(
    r"^\s*(?:[-•\*]\s*)?(?:\d{1,3}\s*[\.\)\-:]\s*)?(.+?)\s*[-–—:|]*\s*(?:\[?\(?\d{1,2}:\d{2}(?::\d{2})?\)?\]?)\s*$"
)
_DESC_NUMBERED_TRACK_RE = re.compile(r"^\s*(?:[-•\*]\s*)?\d{1,2}\s*[\.\)\-]\s+(.+?)\s*$")


@dataclass(frozen=True)
class FontMetrics:
    path: str
    family_name: str
    units_per_em: int
    advance_by_glyph: tuple[int, ...]
    cmap: dict[int, int]


@dataclass(frozen=True)
class SingerPlacement:
    image_path: str
    x: int
    y: int
    width: int
    height: int
    box_x: int
    box_y: int
    box_width: int
    box_height: int
    scaled_width: int = 0
    scaled_height: int = 0
    crop_x: int = 0
    crop_y: int = 0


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
    title_lines: tuple[str, ...] = ()
    singer_placement: SingerPlacement | None = None
    title_italic: bool = False
    subtitle_italic: bool = False
    song_italic: bool = False
    song_bold: bool = True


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


def _strip_missing_font_symbols(text: str) -> str:
    kept: list[str] = []
    for ch in unicodedata.normalize("NFC", str(text or "")):
        if ord(ch) >= 0x1F000 or ch in {"\ufe0e", "\ufe0f", "\u200d"}:
            kept.append(" ")
        elif unicodedata.category(ch) == "So" and ch not in {"©", "®", "™"}:
            kept.append(" ")
        else:
            kept.append(ch)
    return " ".join("".join(kept).split())


def clean_fallback_video_title(
    reference_title: str = "",
    mp3_name: str = "",
    stem: str = "",
) -> str:
    """Distill a clean on-screen video title from YouTube SEO title or MP3 filename."""
    candidates = [
        str(reference_title or "").strip(),
        str(mp3_name or "").strip(),
        str(stem or "").strip(),
    ]
    for raw in candidates:
        if not raw:
            continue
        text = reference_search_query(raw)
        text = _COPY_INDEX_SUFFIX_RE.sub("", text).strip()
        text = _HASHTAG_RE.sub(" ", text)
        text = _strip_missing_font_symbols(text)
        # Keep the lead song/mix clause when noisy SEO tails are separated by pipes or double slashes.
        clauses = [part.strip(" -–—:|•.,") for part in re.split(r"\s*(?:\||//)\s*", text) if part.strip(" -–—:|•.,")]
        if clauses:
            lead = next((c for c in clauses if len(c) >= 4), clauses[0])
            text = lead
        if len(text) > 52:
            shortened = _LONG_PAREN_LIST_RE.sub("", text).strip(" -–—:|•.,")
            if len(shortened) >= 4:
                text = shortened
        text = " ".join(text.split()).strip(" -–—:|•.,")
        if len(text) > 62:
            cut = text[:60].rsplit(" ", 1)[0].strip(" -–—:|•.,")
            text = cut if len(cut) >= 12 else text[:60].rstrip()
        if text:
            return text
    return "Music Mix"


def extract_songs_from_description(description: str, *, max_songs: int = 16) -> list[str]:
    """Extract track names from timestamped or numbered YouTube descriptions locally."""
    if not description:
        return []
    timestamped: list[str] = []
    numbered: list[str] = []
    for raw_line in str(description).replace("\r\n", "\n").replace("\r", "\n").splitlines():
        line = re.sub(r"https?://\S+", "", raw_line).strip()
        if not line:
            continue
        m_ts = _DESC_TIMESTAMP_RE.match(line) or _DESC_TRAILING_TIME_RE.match(line)
        if m_ts:
            track = _NUMBER_PREFIX_RE.sub("", m_ts.group(1)).strip(" -–—:|•.")
            track = _strip_missing_font_symbols(track)
            if len(track) >= 2:
                timestamped.append(track)
            continue
        m_num = _DESC_NUMBERED_TRACK_RE.match(line)
        if m_num:
            track = _strip_missing_font_symbols(m_num.group(1).strip(" -–—:|•."))
            if len(track) >= 2:
                numbered.append(track)

    chosen = timestamped if len(timestamped) >= 3 else (numbered if len(numbered) >= 3 else [])
    deduped: list[str] = []
    seen: set[str] = set()
    for item in chosen:
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            deduped.append(item)
            if len(deduped) >= max_songs:
                break
    return deduped


def wrap_balanced_title_lines(text: str, *, max_line_chars: int = 26) -> tuple[str, ...]:
    """Wrap a long single-line title into at most 2 visually balanced lines at word spaces."""
    clean = " ".join(str(text or "").split())
    if not clean:
        return ()
    if len(split_graphemes(clean)) <= max_line_chars or " " not in clean:
        return (clean,)
    target_mid = len(clean) / 2.0
    space_indices = [idx for idx, ch in enumerate(clean) if ch == " " and 0 < idx < len(clean) - 1]
    if not space_indices:
        return (clean,)
    best_idx = min(space_indices, key=lambda idx: abs(idx - target_mid))
    left = clean[:best_idx].strip()
    right = clean[best_idx + 1 :].strip()
    if not left or not right:
        return (clean,)
    return (left, right)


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
    cache_key = str(font_path).casefold()
    cached = _FONT_METRICS_CACHE.get(cache_key)
    if cached is not None:
        return cached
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
    metrics = FontMetrics(
        path=str(font_path),
        family_name=family,
        units_per_em=units_per_em,
        advance_by_glyph=tuple(advances),
        cmap=cmap,
    )
    _FONT_METRICS_CACHE[cache_key] = metrics
    return metrics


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


def _fit_text_ellipsis(
    font: FontMetrics,
    text: str,
    font_size: float,
    max_width: float,
    *,
    spacing: float = 0.0,
) -> str:
    if measure_text_width(font, text, font_size, spacing=spacing) <= max_width:
        return text
    clusters = split_graphemes(text)
    while len(clusters) > 3:
        clusters.pop()
        candidate = "".join(clusters).rstrip() + "…"
        if measure_text_width(font, candidate, font_size, spacing=spacing) <= max_width:
            return candidate
    return text


def _pick_compatible_font(
    candidates: tuple[str, ...],
    sample_text: str,
    rng: random.Random,
    *,
    fallback_candidates: tuple[str, ...] = (),
    exclude_family: str = "",
    top_pool: int | None = None,
) -> FontMetrics:
    dirs = _font_search_dirs()
    clean_sample = " ".join(str(sample_text or "").split())

    def _resolve_compatible(names: tuple[str, ...]) -> tuple[list[Path], list[Path]]:
        installed: list[Path] = []
        seen: set[str] = set()
        for name in names:
            for base in dirs:
                p = base / name
                if p.is_file():
                    key = str(p).casefold()
                    if key not in seen:
                        seen.add(key)
                        installed.append(p)
                    break
        compatible = (
            [p for p in installed if font_supports_text(p, clean_sample)]
            if clean_sample
            else list(installed)
        )
        return installed, compatible

    installed_primary, compatible_primary = _resolve_compatible(candidates)
    chosen_paths = compatible_primary
    if not chosen_paths and fallback_candidates:
        installed_fallback, compatible_fallback = _resolve_compatible(fallback_candidates)
        chosen_paths = compatible_fallback or installed_primary or installed_fallback
    elif not chosen_paths:
        chosen_paths = installed_primary

    pool = chosen_paths if top_pool is None else chosen_paths[:top_pool]
    if not pool:
        return FontMetrics(path="", family_name="Segoe UI", units_per_em=2048, advance_by_glyph=(), cmap={})

    loaded_pool: list[FontMetrics] = []
    seen_families: set[str] = set()
    for p in pool:
        fm = load_font_metrics(p)
        fam_key = fm.family_name.casefold()
        if fam_key not in seen_families:
            seen_families.add(fam_key)
            loaded_pool.append(fm)

    if exclude_family:
        contrasting = [fm for fm in loaded_pool if fm.family_name.casefold() != exclude_family.casefold()]
        if contrasting:
            loaded_pool = contrasting
    return rng.choice(loaded_pool)


def _split_songs_into_two(songs: list[str]) -> tuple[list[str], list[str]]:
    if len(songs) <= 1:
        return list(songs), []
    mid = (len(songs) + 1) // 2
    return songs[:mid], songs[mid:]


def _fit_singer_hero_placement(
    image_path: str,
    singer_size: tuple[int, int],
    singer_box: tuple[int, int, int, int],
) -> SingerPlacement:
    """Scale singer uniformly up toward 40-50% of frame area inside `singer_box` without touching text."""
    bx, by, bw, bh = singer_box
    sw, sh = float(singer_size[0]), float(singer_size[1])
    s_fit = min(bw / sw, bh / sh)
    # Target ~43% of 1920x1080; allow gentle bottom leg trim and max 15% total horizontal trim on wide bands.
    target_area = 0.435 * CANVAS_WIDTH * CANVAS_HEIGHT
    max_scale = min((bw * 1.15) / sw, (bh * 1.55) / sh)
    chosen_s = s_fit
    if max_scale > s_fit:
        steps = 40
        for step in range(steps + 1):
            cand_s = s_fit + (max_scale - s_fit) * (step / float(steps))
            vis_w_f = min(float(bw), sw * cand_s)
            vis_h_f = min(float(bh), sh * cand_s)
            chosen_s = cand_s
            if vis_w_f * vis_h_f >= target_area:
                break

    scaled_w = max(2, (int(round(sw * chosen_s)) // 2) * 2)
    scaled_h = max(2, (int(round(sh * chosen_s)) // 2) * 2)
    vis_w = max(2, min(bw, scaled_w) // 2 * 2)
    vis_h = max(2, min(bh, scaled_h) // 2 * 2)
    crop_x = max(0, ((scaled_w - vis_w) // 2 // 2) * 2)
    crop_y = 0
    draw_x = bx + (bw - vis_w) // 2
    draw_y = by + bh - vis_h
    return SingerPlacement(
        image_path=str(image_path or ""),
        x=draw_x,
        y=draw_y,
        width=vis_w,
        height=vis_h,
        box_x=bx,
        box_y=by,
        box_width=bw,
        box_height=bh,
        scaled_width=scaled_w,
        scaled_height=scaled_h,
        crop_x=crop_x,
        crop_y=crop_y,
    )


def build_text_placement_plan(
    *,
    title: str,
    subtitle: str = "",
    song_lines: list[str],
    layout_mode: str = "random",
    animation_mode: str = "random",
    singer_image_path: str = "",
    singer_size: tuple[int, int] | None = None,
    rng: random.Random | None = None,
) -> TextPlacementPlan:
    """Choose balanced camera-safe coordinates, font sizes, palette, and animation."""
    chooser = rng or random.Random()
    clean_title = " ".join(str(title or "").split())
    clean_sub = " ".join(str(subtitle or "").split())
    has_singer = bool(singer_size and singer_size[0] > 0 and singer_size[1] > 0)
    if has_singer:
        if layout_mode in CONCRETE_SINGER_TEXT_LAYOUTS:
            chosen_layout = layout_mode
        else:
            singer_aspect = singer_size[0] / float(singer_size[1])
            if singer_aspect >= 1.32:
                chosen_pool = ("singer_bottom_left_header_top", "singer_bottom_right_header_top")
            elif singer_aspect <= 0.78:
                chosen_pool = ("singer_left_right_stage", "singer_right_left_stage")
            else:
                chosen_pool = ("singer_left_right_stage", "singer_right_left_stage", "singer_bottom_left_header_top", "singer_bottom_right_header_top", "singer_center_split_stage")
            chosen_layout = chooser.choice(chosen_pool)
    else:
        chosen_layout = layout_mode if layout_mode in CONCRETE_TEXT_LAYOUTS else chooser.choice(CONCRETE_TEXT_LAYOUTS)
    chosen_anim = animation_mode if animation_mode in CONCRETE_TEXT_ANIMATIONS else chooser.choice(CONCRETE_TEXT_ANIMATIONS)
    palette = chooser.choice(_COLOR_PALETTES)
    typo = chooser.choice(_TYPOGRAPHY_PRESETS)

    combined_title_sample = f"{clean_title} {clean_sub}".strip()
    song_sample = " ".join(song_lines[:10])
    title_font = _pick_compatible_font(
        _TITLE_PRIMARY_FONTS,
        combined_title_sample or song_sample,
        chooser,
        fallback_candidates=_TITLE_FALLBACK_FONTS,
    )
    song_font = _pick_compatible_font(
        _SONG_PRIMARY_FONTS,
        song_sample or combined_title_sample,
        chooser,
        fallback_candidates=_SONG_FALLBACK_FONTS,
        exclude_family=title_font.family_name,
    )

    # Geometry per layout preset on 1920x1080 avoiding top-left/top-right HUD & bottom timecode bar.
    title_lines = wrap_balanced_title_lines(
        clean_title,
        max_line_chars=22 if chosen_layout in ("left_showcase", "right_showcase", "singer_left_right_stage", "singer_right_left_stage") else 26,
    )
    two_line_title = len(title_lines) > 1
    singer_box: tuple[int, int, int, int] | None = None

    if has_singer:
        sub_y = 66
        title_y = 202 if two_line_title else (178 if clean_sub else 156)
        y_col_min = 340
        if chosen_layout == "singer_left_right_stage":
            singer_box = (0, 36, 930, 1044)
            title_x, title_max_w, sub_x = 1220, 1220, 1220
            if len(song_lines) > 8:
                left_rows, right_rows = _split_songs_into_two(song_lines)
                raw_columns = [
                    (0, 4, 800, 505, y_col_min, 885, left_rows),
                    (1, 4, 1335, 505, y_col_min, 885, right_rows),
                ]
            else:
                raw_columns = [(0, 4, 880, 940, y_col_min, 885, list(song_lines))] if song_lines else []
        elif chosen_layout == "singer_right_left_stage":
            singer_box = (990, 36, 930, 1044)
            title_x, title_max_w, sub_x = 700, 1220, 700
            if len(song_lines) > 8:
                left_rows, right_rows = _split_songs_into_two(song_lines)
                raw_columns = [
                    (0, 4, 80, 505, y_col_min, 885, left_rows),
                    (1, 4, 615, 505, y_col_min, 885, right_rows),
                ]
            else:
                raw_columns = [(0, 4, 100, 940, y_col_min, 885, list(song_lines))] if song_lines else []
        elif chosen_layout == "singer_center_split_stage":
            singer_box = (450, 180, 1020, 900)
            title_x, title_max_w, sub_x = 960, 1440, 960
            split_cols = _split_songs_into_two(song_lines)
            col_specs = ((0, 4, 80, 560), (1, 6, 1840, 560))
            raw_columns = [
                (spec[0], spec[1], spec[2], spec[3], y_col_min, 885, rows)
                for spec, rows in zip(col_specs, split_cols)
                if rows
            ]
        elif chosen_layout == "singer_bottom_left_header_top":
            singer_box = (0, 276, 1260, 804)
            title_x, title_max_w, sub_x = 960, 1440, 960
            if len(song_lines) > 8:
                left_rows, right_rows = _split_songs_into_two(song_lines)
                raw_columns = [
                    (0, 4, 830, 490, y_col_min, 885, left_rows),
                    (1, 4, 1350, 490, y_col_min, 885, right_rows),
                ]
            else:
                raw_columns = [(0, 4, 1120, 720, y_col_min, 885, list(song_lines))] if song_lines else []
        else:  # singer_bottom_right_header_top
            singer_box = (660, 276, 1260, 804)
            title_x, title_max_w, sub_x = 960, 1440, 960
            if len(song_lines) > 8:
                left_rows, right_rows = _split_songs_into_two(song_lines)
                raw_columns = [
                    (0, 4, 80, 490, y_col_min, 885, left_rows),
                    (1, 4, 600, 490, y_col_min, 885, right_rows),
                ]
            else:
                raw_columns = [(0, 4, 80, 720, y_col_min, 885, list(song_lines))] if song_lines else []
    elif not song_lines:
        if chosen_layout == "split_center_top":
            title_x, title_y, title_max_w = 960, (205 if clean_sub else 185), 1440
            sub_x, sub_y = 960, 96
        elif chosen_layout == "left_showcase":
            title_x, title_y, title_max_w = 600, (745 if two_line_title else 765), 1040
            sub_x, sub_y = 600, 645
        elif chosen_layout == "right_showcase":
            title_x, title_y, title_max_w = 1320, (745 if two_line_title else 765), 1040
            sub_x, sub_y = 1320, 645
        elif chosen_layout == "center_top_left_list":
            title_x, title_y, title_max_w = 600, (235 if clean_sub else 210), 1040
            sub_x, sub_y = 600, 125
        else:  # center_top_right_list
            title_x, title_y, title_max_w = 960, (755 if two_line_title else 780), 1440
            sub_x, sub_y = 960, 665
        raw_columns = []
    elif chosen_layout == "split_center_top":
        title_x, title_y, title_max_w = 960, (202 if two_line_title else (178 if clean_sub else 156)), 1440
        sub_x, sub_y = 960, 68
        y_col_min = 345
        col_specs = (
            ("left", 4, 115, 720, y_col_min, 885),
            ("right", 6, 1805, 720, y_col_min, 885),
        )
        split_cols = _split_songs_into_two(song_lines)
        raw_columns = [
            (col_idx, spec[1], spec[2], spec[3], spec[4], spec[5], rows)
            for col_idx, (spec, rows) in enumerate(zip(col_specs, split_cols))
            if rows
        ]
    elif chosen_layout == "left_showcase":
        title_x, title_y, title_max_w = 595, (238 if two_line_title else 216), 960
        sub_x, sub_y = 595, 108
        y_col_min = 375
        if len(song_lines) > 8:
            left_rows, right_rows = _split_songs_into_two(song_lines)
            raw_columns = [
                (0, 4, 115, 465, y_col_min, 885, left_rows),
                (1, 4, 605, 465, y_col_min, 885, right_rows),
            ]
        else:
            raw_columns = [(0, 4, 115, 860, y_col_min, 885, list(song_lines))] if song_lines else []
    elif chosen_layout == "right_showcase":
        title_x, title_y, title_max_w = 1325, (238 if two_line_title else 216), 960
        sub_x, sub_y = 1325, 108
        y_col_min = 375
        if len(song_lines) > 8:
            left_rows, right_rows = _split_songs_into_two(song_lines)
            raw_columns = [
                (0, 4, 850, 465, y_col_min, 885, left_rows),
                (1, 4, 1340, 465, y_col_min, 885, right_rows),
            ]
        else:
            raw_columns = [(0, 4, 945, 860, y_col_min, 885, list(song_lines))] if song_lines else []
    elif chosen_layout == "center_top_left_list":
        title_x, title_y, title_max_w = 960, (202 if two_line_title else (178 if clean_sub else 156)), 1440
        sub_x, sub_y = 960, 68
        y_col_min = 345
        if len(song_lines) > 8:
            left_rows, right_rows = _split_songs_into_two(song_lines)
            raw_columns = [
                (0, 4, 115, 465, y_col_min, 885, left_rows),
                (1, 4, 605, 465, y_col_min, 885, right_rows),
            ]
        else:
            raw_columns = [(0, 4, 115, 860, y_col_min, 885, list(song_lines))] if song_lines else []
    else:  # center_top_right_list
        title_x, title_y, title_max_w = 960, (202 if two_line_title else (178 if clean_sub else 156)), 1440
        sub_x, sub_y = 960, 68
        y_col_min = 345
        if len(song_lines) > 8:
            left_rows, right_rows = _split_songs_into_two(song_lines)
            raw_columns = [
                (0, 4, 850, 465, y_col_min, 885, left_rows),
                (1, 4, 1340, 465, y_col_min, 885, right_rows),
            ]
        else:
            raw_columns = [(0, 4, 945, 860, y_col_min, 885, list(song_lines))] if song_lines else []

    # Title auto-fit size (large lush editorial scale, script boost, strict vertical non-overlap clamp)
    target_title = chooser.randint(80, 96) if two_line_title else chooser.randint(114, 138)
    if title_font.family_name.casefold() in _SCRIPT_TITLE_FAMILIES:
        target_title = round(target_title * (1.10 if two_line_title else 1.12))
    if title_lines:
        ref_w = max(1.0, max(measure_text_width(title_font, line, 100.0, spacing=2.0) for line in title_lines))
        max_fit_title = int(math.floor((title_max_w * 0.95) / ref_w * 100.0))
        title_size = max(52, min(target_title, max_fit_title))
    else:
        title_size = target_title

    sub_size = max(26, min(38, round(title_size * 0.30)))
    if clean_sub:
        ref_sub_w = max(1.0, measure_text_width(song_font, clean_sub, 100.0, spacing=3.0))
        sub_size = max(24, min(sub_size, int(math.floor((title_max_w * 0.72) / ref_sub_w * 100.0))))

    if title_lines and raw_columns:
        first_col_y_min = min(col[4] for col in raw_columns)
        min_title_top = (sub_y + sub_size * 0.55 + 10.0) if clean_sub else 34.0
        max_title_bottom = float(first_col_y_min) - 12.0
        line_factor = 0.56 + 0.56 * (len(title_lines) - 1)
        v_max_title = max(48, int(math.floor((max_title_bottom - min_title_top) / (2.0 * line_factor))))
        title_size = min(title_size, v_max_title)
        half_title_box = title_size * line_factor
        y_lo = int(math.ceil(min_title_top + half_title_box))
        y_hi = int(math.floor(max_title_bottom - half_title_box))
        if y_lo <= y_hi:
            title_y = max(y_lo, min(title_y, y_hi))
        else:
            title_y = int(round((min_title_top + max_title_bottom) / 2.0))

    # Song list auto-fit size across all columns
    target_song = chooser.randint(33, 39)
    song_size = target_song
    if raw_columns:
        max_fit_candidates = [target_song]
        for _col_idx, _an, _ax, max_w, y_min, y_max, rows in raw_columns:
            if not rows:
                continue
            avail_h = max(80, y_max - y_min)
            h_fit = int(math.floor(avail_h / (len(rows) * 1.28)))
            max_fit_candidates.append(h_fit)
            widths_100 = sorted(measure_text_width(song_font, row, 100.0, spacing=0.7) for row in rows)
            p75_w = widths_100[min(len(widths_100) - 1, int(len(widths_100) * 0.75))]
            eff_w_100 = min(p75_w, 1480.0)
            if eff_w_100 > 0:
                w_fit = int(math.floor((max_w * 0.96) / eff_w_100 * 100.0))
                max_fit_candidates.append(w_fit)
        song_size = max(25, min(40, min(max_fit_candidates)))

    fitted_columns: list[tuple[int, int, int, int, int, int, tuple[str, ...]]] = []
    for col_idx, align_an, anchor_x, max_w, y_min, y_max, rows in raw_columns:
        clipped_rows = tuple(
            _fit_text_ellipsis(song_font, row, song_size, max_w * 0.96, spacing=0.7)
            for row in rows
        )
        row_step = max(
            round(song_size * 1.20),
            min(round(song_size * 1.44), (y_max - y_min) // max(1, len(clipped_rows))),
        )
        total_h = row_step * len(clipped_rows)
        y_top = max(y_min + round(song_size * 0.58), y_max - total_h + row_step // 2)
        fitted_columns.append((col_idx, align_an, anchor_x, y_top, row_step, max_w, clipped_rows))

    singer_placement: SingerPlacement | None = None
    if singer_box is not None and singer_size is not None:
        singer_placement = _fit_singer_hero_placement(singer_image_path, singer_size, singer_box)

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
        title_lines=title_lines,
        singer_placement=singer_placement,
        title_italic=typo["title_italic"],
        subtitle_italic=typo["subtitle_italic"],
        song_italic=typo["song_italic"],
        song_bold=typo["song_bold"],
    )


def compute_plan_bounding_boxes(
    plan: TextPlacementPlan,
) -> dict[str, list[tuple[float, float, float, float]]]:
    """Compute exact 2D bounding rectangles for singer cutout, subtitle, title, and song rows."""
    boxes: dict[str, list[tuple[float, float, float, float]]] = {
        "singer": [],
        "subtitle": [],
        "title": [],
        "song_rows": [],
    }
    if plan.singer_placement is not None:
        sp = plan.singer_placement
        boxes["singer"].append((float(sp.x), float(sp.y), float(sp.x + sp.width), float(sp.y + sp.height)))
    if plan.subtitle_text:
        sw = min(float(plan.title_max_width), measure_text_width(plan.song_font, plan.subtitle_text.upper(), plan.subtitle_size, spacing=3.0))
        sh = plan.subtitle_size * 1.1
        boxes["subtitle"].append(
            (plan.subtitle_x - sw / 2.0, plan.subtitle_y - sh / 2.0, plan.subtitle_x + sw / 2.0, plan.subtitle_y + sh / 2.0)
        )
    active_lines = plan.title_lines or ((plan.title_text,) if plan.title_text else ())
    if active_lines:
        tw = min(
            float(plan.title_max_width),
            max(measure_text_width(plan.title_font, ln, plan.title_size, spacing=2.0) for ln in active_lines),
        )
        half_h = (len(active_lines) - 1) * (plan.title_size * 1.12) / 2.0 + plan.title_size * 0.56
        boxes["title"].append(
            (plan.title_x - tw / 2.0, plan.title_y - half_h, plan.title_x + tw / 2.0, plan.title_y + half_h)
        )
    for _col_idx, align_an, anchor_x, y_top, row_step, max_col_w, rows in plan.song_columns:
        for r_idx, row_text in enumerate(rows):
            ry = y_top + r_idx * row_step
            rw = min(float(max_col_w), measure_text_width(plan.song_font, row_text, plan.song_size, spacing=0.7))
            rh_half = plan.song_size * 0.54
            if align_an == 6:
                rx1, rx2 = anchor_x - rw, float(anchor_x)
            else:
                rx1, rx2 = float(anchor_x), anchor_x + rw
            boxes["song_rows"].append((rx1, ry - rh_half, rx2, ry + rh_half))
    return boxes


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
    lines = plan.title_lines or ((plan.title_text,) if plan.title_text else ())
    if not lines:
        return []
    line_gap = plan.title_size * 1.12
    y_start = float(plan.title_y) - (len(lines) - 1) * line_gap / 2.0
    out: list[tuple[str, float, float]] = []
    for line_idx, line in enumerate(lines):
        clusters = split_graphemes(line)
        if not clusters:
            continue
        line_y = y_start + line_idx * line_gap
        widths = [measure_grapheme_advance(plan.title_font, g, plan.title_size) for g in clusters]
        total_w = sum(widths) + max(0, len(widths) - 1) * 2.0
        cursor = float(plan.title_x) - total_w / 2.0
        for g, w in zip(clusters, widths):
            cx = cursor + w / 2.0
            if g.strip():
                out.append((g, cx, line_y))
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
    align_an: int = 5,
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
            fade_parts.append(f"\\fad({min(380, seg_ms)},0)")
        elif s == steps - 1:
            fade_parts.append(f"\\fad(0,{min(380, seg_ms)})")
        tags = "".join(fade_parts)
        events.append(
            _dialogue_line(
                layer,
                sa,
                sb,
                style,
                f"{{\\an{align_an}\\move({xa:.1f},{ya:.1f},{xb:.1f},{yb:.1f},0,{seg_ms}){tags}{extra_tags}}}{escaped}",
            )
        )


def _build_periodic_transforms(
    start_ms: int,
    end_ms: int,
    half_period_ms: int,
    odd_tag: str,
    even_tag: str,
) -> str:
    """Build continuous alternating ASS \\t(a,b,...) animation transforms over [start_ms, end_ms]."""
    if end_ms <= start_ms + 120:
        return ""
    step = max(220, int(half_period_ms))
    parts: list[str] = []
    cur = int(start_ms)
    flip = True
    while cur < end_ms:
        nxt = min(end_ms, cur + step)
        parts.append(f"\\t({cur},{nxt},{odd_tag if flip else even_tag})")
        flip = not flip
        cur = nxt
    return "".join(parts)


def build_playlist_ass_script(
    plan: TextPlacementPlan,
    *,
    duration_seconds: float,
) -> str:
    """Generate a UTF-8 ASS subtitle script with continuous motion across all animation styles."""
    dur = max(1.5, float(duration_seconds))
    cycle_count = max(1, round(dur / 9.0)) if dur >= 9.0 else 1
    cycle_len = dur / cycle_count

    pal = plan.palette
    t_italic = -1 if plan.title_italic else 0
    s_italic = -1 if plan.subtitle_italic else 0
    r_italic = -1 if plan.song_italic else 0
    r_bold = -1 if plan.song_bold else 0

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
        f"Style: TitleGlow,{plan.title_font.family_name},{plan.title_size},&H48{pal['title_glow']},&H000000FF,&H55{pal['title_glow']},&H00000000,-1,{t_italic},0,0,100,100,2,0,1,10,0,5,30,30,30,1",
        f"Style: TitleMain,{plan.title_font.family_name},{plan.title_size},&H00{pal['title_primary']},&H000000FF,&H00{pal['outline']},&HA8000000,-1,{t_italic},0,0,100,100,2,0,1,4.0,3.0,5,30,30,30,1",
        f"Style: Subtitle,{plan.song_font.family_name},{plan.subtitle_size},&H00{pal['subtitle']},&H000000FF,&H00{pal['outline']},&H90000000,-1,{s_italic},0,0,100,100,3,0,1,2.6,2.0,5,30,30,30,1",
        f"Style: SongMain,{plan.song_font.family_name},{plan.song_size},&H00{pal['song_primary']},&H000000FF,&H00{pal['outline']},&HA0000000,{r_bold},{r_italic},0,0,100,100,0.7,0,1,2.8,2.2,4,30,30,30,1",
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
        fad_in = min(450, cyc_ms // 7)
        fad_out = min(450, cyc_ms // 7)
        hold_end = max(fad_in + 200, cyc_ms - fad_out)

        # Subtitle label (e.g. PLAYLIST) pulses smoothly across the entire cycle
        if plan.subtitle_text:
            esc_sub = ass_escape_text(plan.subtitle_text.upper())
            sub_beats = _build_periodic_transforms(
                0,
                cyc_ms,
                750,
                r"\fscx108\fscy108",
                r"\fscx94\fscy94",
            )
            events.append(
                _dialogue_line(
                    1,
                    t0,
                    t1,
                    "Subtitle",
                    f"{{\\an5\\pos({plan.subtitle_x},{plan.subtitle_y})\\fad({fad_in},{fad_out})\\fscx95\\fscy95{sub_beats}}}{esc_sub}",
                )
            )

        # Title layer animations (continuous live motion across all 10 modes)
        if plan.title_text:
            active_lines = plan.title_lines or (plan.title_text,)
            esc_title = r"\N".join(ass_escape_text(ln) for ln in active_lines)
            tx1 = max(20, plan.title_x - plan.title_max_width // 2 - 40)
            tx2 = min(CANVAS_WIDTH - 20, plan.title_x + plan.title_max_width // 2 + 40)
            half_title_h = round(plan.title_size * (0.88 if len(active_lines) <= 1 else 1.48))
            ty1 = max(10, plan.title_y - half_title_h)
            ty2 = min(CANVAS_HEIGHT - 10, plan.title_y + half_title_h)

            if anim == "fade_in_out":
                sub_count = 2 if (t1 - t0) >= 4.0 else 1
                sub_len = (t1 - t0) / sub_count
                for sub_idx in range(sub_count):
                    st0 = t0 + sub_idx * sub_len
                    st1 = t1 if sub_idx == sub_count - 1 else (st0 + sub_len)
                    sms = max(500, int(round((st1 - st0) * 1000)))
                    sfad = min(650, sms // 3)
                    pulses = _build_periodic_transforms(
                        0, sms, max(500, sms // 2),
                        r"\fscx108\fscy108\blur13",
                        r"\fscx95\fscy95\blur7",
                    )
                    events.append(
                        _dialogue_line(
                            0,
                            st0,
                            st1,
                            "TitleGlow",
                            f"{{\\an5\\move({plan.title_x},{plan.title_y + 10},{plan.title_x},{plan.title_y - 10},0,{sms})\\fad({sfad},{sfad})\\blur8\\fscx94\\fscy94{pulses}}}{esc_title}",
                        )
                    )
                    main_pulses = _build_periodic_transforms(
                        0, sms, max(500, sms // 2),
                        r"\fscx107\fscy107",
                        r"\fscx96\fscy96",
                    )
                    events.append(
                        _dialogue_line(
                            1,
                            st0,
                            st1,
                            "TitleMain",
                            f"{{\\an5\\move({plan.title_x},{plan.title_y + 10},{plan.title_x},{plan.title_y - 10},0,{sms})\\fad({sfad},{sfad})\\fscx95\\fscy95{main_pulses}}}{esc_title}",
                        )
                    )
            elif anim == "wave":
                glyphs = _title_glyph_centers(plan)
                amp = max(12.0, plan.title_size * 0.22)
                for idx, (glyph, cx, cy) in enumerate(glyphs):
                    phase = idx * 0.55
                    _append_segmented_motion_glyph(
                        events,
                        glyph=glyph,
                        t0=t0,
                        t1=t1,
                        step_sec=0.18,
                        pos_fn=lambda elapsed, cx=cx, cy=cy, phase=phase, amp=amp: (
                            cx,
                            cy + amp * math.sin(2.0 * math.pi * 0.65 * elapsed - phase),
                        ),
                    )
            elif anim == "bounce":
                glyphs = _title_glyph_centers(plan)
                amp = max(14.0, plan.title_size * 0.26)
                for idx, (glyph, cx, cy) in enumerate(glyphs):
                    phase = idx * 0.48
                    _append_segmented_motion_glyph(
                        events,
                        glyph=glyph,
                        t0=t0,
                        t1=t1,
                        step_sec=0.16,
                        pos_fn=lambda elapsed, cx=cx, cy=cy, phase=phase, amp=amp: (
                            cx,
                            cy - amp * abs(math.sin(math.pi * 0.95 * elapsed - phase)),
                        ),
                    )
            elif anim == "zoom_pulse":
                glow_beats = _build_periodic_transforms(
                    0, cyc_ms, 700,
                    r"\fscx114\fscy114\blur14",
                    r"\fscx86\fscy86\blur8",
                )
                main_beats = _build_periodic_transforms(
                    0, cyc_ms, 700,
                    r"\fscx112\fscy112",
                    r"\fscx88\fscy88",
                )
                events.append(
                    _dialogue_line(
                        0,
                        t0,
                        t1,
                        "TitleGlow",
                        f"{{\\an5\\pos({plan.title_x},{plan.title_y})\\fad({fad_in},{fad_out})\\blur9\\fscx86\\fscy86{glow_beats}}}{esc_title}",
                    )
                )
                events.append(
                    _dialogue_line(
                        1,
                        t0,
                        t1,
                        "TitleMain",
                        f"{{\\an5\\pos({plan.title_x},{plan.title_y})\\fad({fad_in},{fad_out})\\fscx88\\fscy88{main_beats}}}{esc_title}",
                    )
                )
            elif anim == "char_spin_lr":
                glyphs = _title_glyph_centers(plan)
                step_ms = max(40, min(95, 1100 // max(1, len(glyphs))))
                wave_period = 2800
                for idx, (glyph, cx, cy) in enumerate(glyphs):
                    tags = f"\\an5\\pos({cx:.1f},{cy:.1f})\\fad({fad_in},{fad_out})\\frz0"
                    angle = 0
                    w_start = 80
                    while w_start < cyc_ms - 550:
                        d1 = min(cyc_ms - 450, w_start + idx * step_ms)
                        d2 = min(cyc_ms - 80, d1 + 480)
                        if d2 <= d1 + 60:
                            break
                        angle += 360
                        mid_spin = (d1 + d2) // 2
                        tags += (
                            f"\\t({d1},{d2},\\frz{angle})"
                            f"\\t({d1},{mid_spin},\\fscx122\\fscy122)\\t({mid_spin},{d2},\\fscx100\\fscy100)"
                        )
                        w_start += wave_period
                    events.append(_dialogue_line(1, t0, t1, "TitleMain", f"{{{tags}}}{ass_escape_text(glyph)}"))
            elif anim == "flip_3d_lr":
                glyphs = _title_glyph_centers(plan)
                step_ms = max(40, min(95, 1100 // max(1, len(glyphs))))
                wave_period = 2800
                for idx, (glyph, cx, cy) in enumerate(glyphs):
                    d1 = min(max(0, cyc_ms - 600), 60 + idx * step_ms)
                    d2 = min(cyc_ms - 100, d1 + 500)
                    tags = (
                        f"\\an5\\pos({cx:.1f},{cy:.1f})\\fad(120,{fad_out})"
                        f"\\fry-90\\alpha&HE0&\\t({d1},{d1 + 80},\\alpha&H00&)\\t({d1},{d2},\\fry0)"
                    )
                    angle = 0
                    w_start = 2600
                    while w_start < cyc_ms - 600:
                        s1 = min(cyc_ms - 500, w_start + idx * step_ms)
                        s2 = min(cyc_ms - 80, s1 + 520)
                        if s2 <= s1 + 60:
                            break
                        angle += 360
                        tags += f"\\t({s1},{s2},\\fry{angle})"
                        w_start += wave_period
                    events.append(_dialogue_line(1, t0, t1, "TitleMain", f"{{{tags}}}{ass_escape_text(glyph)}"))
            elif anim == "wipe_lr_tb":
                wipe_end = min(hold_end, 1300)
                glow_pulse = _build_periodic_transforms(
                    wipe_end + 100, cyc_ms - 200, 750,
                    rf"\fscx108\fscy108\blur13\1c&H{pal['subtitle']}&",
                    rf"\fscx97\fscy97\blur8\1c&H{pal['title_glow']}&",
                )
                main_pulse = _build_periodic_transforms(
                    wipe_end + 100, cyc_ms - 200, 750,
                    rf"\fscx107\fscy107\1c&H{pal['subtitle']}&",
                    rf"\fscx98\fscy98\1c&H{pal['title_primary']}&",
                )
                events.append(
                    _dialogue_line(
                        0,
                        t0,
                        t1,
                        "TitleGlow",
                        f"{{\\an5\\pos({plan.title_x},{plan.title_y})\\fad({fad_in},{fad_out})\\blur8\\clip({tx1},{ty1},{tx1},{ty2})\\t(80,{wipe_end},\\clip({tx1},{ty1},{tx2},{ty2})){glow_pulse}}}{esc_title}",
                    )
                )
                events.append(
                    _dialogue_line(
                        1,
                        t0,
                        t1,
                        "TitleMain",
                        f"{{\\an5\\pos({plan.title_x},{plan.title_y})\\fad({fad_in},{fad_out})\\clip({tx1},{ty1},{tx1},{ty2})\\t(80,{wipe_end},\\clip({tx1},{ty1},{tx2},{ty2})){main_pulse}}}{esc_title}",
                    )
                )
            elif anim == "curtain_tb_lr":
                wipe_end = min(hold_end, 1150)
                glow_pulse = _build_periodic_transforms(
                    wipe_end + 100, cyc_ms - 200, 800,
                    r"\fscx108\fscy108\blur13",
                    r"\fscx95\fscy95\blur7",
                )
                main_pulse = _build_periodic_transforms(
                    wipe_end + 100, cyc_ms - 200, 800,
                    r"\fscx107\fscy107",
                    r"\fscx96\fscy96",
                )
                events.append(
                    _dialogue_line(
                        0,
                        t0,
                        t1,
                        "TitleGlow",
                        f"{{\\an5\\pos({plan.title_x},{plan.title_y})\\fad({fad_in},{fad_out})\\blur8\\clip({tx1},{ty1},{tx2},{ty1})\\t(80,{wipe_end},\\clip({tx1},{ty1},{tx2},{ty2})){glow_pulse}}}{esc_title}",
                    )
                )
                events.append(
                    _dialogue_line(
                        1,
                        t0,
                        t1,
                        "TitleMain",
                        f"{{\\an5\\pos({plan.title_x},{plan.title_y})\\fad({fad_in},{fad_out})\\clip({tx1},{ty1},{tx2},{ty1})\\t(80,{wipe_end},\\clip({tx1},{ty1},{tx2},{ty2})){main_pulse}}}{esc_title}",
                    )
                )
            elif anim == "focus_glide":
                glide_end = min(hold_end, 1000)
                focus_pulses = _build_periodic_transforms(
                    glide_end + 120, cyc_ms - 350, 900,
                    r"\fscx107\fscy107\blur3",
                    r"\fscx96\fscy96\blur0",
                )
                events.append(
                    _dialogue_line(
                        1,
                        t0,
                        t1,
                        "TitleMain",
                        f"{{\\an5\\move({plan.title_x},{plan.title_y - 26},{plan.title_x},{plan.title_y + 12},0,{cyc_ms})\\fad({fad_in},{fad_out})\\blur14\\fscx110\\fscy110\\t(0,{glide_end},\\blur0\\fscx100\\fscy100){focus_pulses}}}{esc_title}",
                    )
                )
            else:  # neon_sway
                glow_sway = _build_periodic_transforms(
                    0, cyc_ms, 700,
                    r"\frz6\blur15\fscx108\fscy108",
                    r"\frz-6\blur8\fscx95\fscy95",
                )
                main_sway = _build_periodic_transforms(
                    0, cyc_ms, 700,
                    r"\frz6\fscx107\fscy107",
                    r"\frz-6\fscx96\fscy96",
                )
                events.append(
                    _dialogue_line(
                        0,
                        t0,
                        t1,
                        "TitleGlow",
                        f"{{\\an5\\pos({plan.title_x},{plan.title_y})\\fad({fad_in},{fad_out})\\blur11\\frz-6\\fscx96\\fscy96{glow_sway}}}{esc_title}",
                    )
                )
                events.append(
                    _dialogue_line(
                        1,
                        t0,
                        t1,
                        "TitleMain",
                        f"{{\\an5\\pos({plan.title_x},{plan.title_y})\\fad({fad_in},{fad_out})\\frz-6\\fscx96\\fscy96{main_sway}}}{esc_title}",
                    )
                )

        # Song rows (sequentially revealed & continuously animated all cycle long)
        for col_idx, align_an, anchor_x, y_top, row_step, max_col_w, rows in plan.song_columns:
            stagger = max(65, min(160, 1400 // max(1, len(rows))))
            col_start_offset = col_idx * 140
            for r_idx, row_text in enumerate(rows):
                ry = y_top + r_idx * row_step
                esc_row = ass_escape_text(row_text)
                delay = min(max(0, cyc_ms - 900), col_start_offset + r_idx * stagger)
                if align_an == 6:
                    rx1 = max(10, anchor_x - max_col_w - 20)
                    rx2 = min(CANVAS_WIDTH - 10, anchor_x + 20)
                else:
                    rx1 = max(10, anchor_x - 20)
                    rx2 = min(CANVAS_WIDTH - 10, anchor_x + max_col_w + 20)
                ry1 = max(10, ry - round(row_step * 0.52))
                ry2 = min(CANVAS_HEIGHT - 10, ry + round(row_step * 0.52))

                if anim in ("wipe_lr_tb", "curtain_tb_lr"):
                    w_end = min(cyc_ms - 350, delay + 620)
                    clip0 = (
                        (f"({rx2},{ry1},{rx2},{ry2})" if align_an == 6 else f"({rx1},{ry1},{rx1},{ry2})")
                        if anim == "wipe_lr_tb"
                        else f"({rx1},{ry1},{rx2},{ry1})"
                    )
                    wave_start = min(cyc_ms - 250, w_end + 80 + r_idx * 70)
                    karaoke_wave = _build_periodic_transforms(
                        wave_start, cyc_ms - 180, 700,
                        rf"\fscx106\fscy106\1c&H{pal['subtitle']}&",
                        rf"\fscx98\fscy98\1c&H{pal['song_primary']}&",
                    )
                    events.append(
                        _dialogue_line(
                            1,
                            t0,
                            t1,
                            "SongMain",
                            f"{{\\an{align_an}\\pos({anchor_x},{ry})\\fad(120,{fad_out})\\clip{clip0}\\t({delay},{w_end},\\clip({rx1},{ry1},{rx2},{ry2})){karaoke_wave}}}{esc_row}",
                        )
                    )
                elif anim in ("wave", "bounce"):
                    amp_y = max(4.0, plan.song_size * 0.16)
                    amp_x = max(7.0, plan.song_size * 0.25)
                    _append_segmented_motion_glyph(
                        events,
                        glyph=row_text,
                        t0=t0,
                        t1=t1,
                        step_sec=0.24,
                        style="SongMain",
                        align_an=align_an,
                        pos_fn=lambda elapsed, ax=anchor_x, ry=ry, p=(r_idx * 0.48 + col_idx * 0.8), amp_x=amp_x, amp_y=amp_y, bounce=(anim == "bounce"), is_right=(align_an == 6): (
                            ax + ((-1 if is_right else 1) * amp_x * abs(math.sin(math.pi * 0.65 * elapsed - p)))
                            if bounce
                            else ax + (amp_x * 0.65 * math.sin(2.0 * math.pi * 0.45 * elapsed - p)),
                            ry - amp_y * abs(math.sin(math.pi * 0.65 * elapsed - p))
                            if bounce
                            else ry + amp_y * math.sin(2.0 * math.pi * 0.45 * elapsed - p),
                        ),
                    )
                elif anim == "zoom_pulse":
                    pulse_start = min(cyc_ms - 350, delay + 120)
                    row_beats = _build_periodic_transforms(
                        pulse_start, cyc_ms - 160, 720,
                        rf"\fscx108\fscy108\1c&H{pal['subtitle']}&",
                        rf"\fscx93\fscy93\1c&H{pal['song_primary']}&",
                    )
                    events.append(
                        _dialogue_line(
                            1,
                            t0,
                            t1,
                            "SongMain",
                            f"{{\\an{align_an}\\pos({anchor_x},{ry})\\fad(150,{fad_out})\\fscx90\\fscy90{row_beats}}}{esc_row}",
                        )
                    )
                elif anim in ("char_spin_lr", "flip_3d_lr"):
                    s_end = min(cyc_ms - 300, delay + 480)
                    intro = f"\\frz-8\\t({delay},{s_end},\\frz0)" if anim == "char_spin_lr" else f"\\fry-75\\t({delay},{s_end},\\fry0)"
                    ripple_start = min(cyc_ms - 250, s_end + 120 + (r_idx % 4) * 90)
                    ripple = _build_periodic_transforms(
                        ripple_start, cyc_ms - 180, 750,
                        rf"\frz1.8\fscx105\fscy105\1c&H{pal['subtitle']}&" if anim == "char_spin_lr" else rf"\fry18\fscx105\fscy105\1c&H{pal['subtitle']}&",
                        rf"\frz-1.2\fscx98\fscy98\1c&H{pal['song_primary']}&" if anim == "char_spin_lr" else rf"\fry0\fscx98\fscy98\1c&H{pal['song_primary']}&",
                    )
                    events.append(
                        _dialogue_line(
                            1,
                            t0,
                            t1,
                            "SongMain",
                            f"{{\\an{align_an}\\pos({anchor_x},{ry})\\alpha&HE0&\\fad(120,{fad_out})\\t({delay},{min(cyc_ms - 100, delay + 220)},\\alpha&H00&){intro}{ripple}}}{esc_row}",
                        )
                    )
                elif anim == "focus_glide":
                    g_end = min(cyc_ms - 350, delay + 580)
                    dx = 26 if align_an == 6 else -26
                    drift_x = -8 if align_an == 6 else 8
                    blur_pulses = _build_periodic_transforms(
                        g_end + 120, cyc_ms - 200, 850,
                        r"\fscx105\fscy105\blur2",
                        r"\fscx97\fscy97\blur0",
                    )
                    events.append(
                        _dialogue_line(
                            1,
                            t0,
                            t1,
                            "SongMain",
                            f"{{\\an{align_an}\\move({anchor_x + dx},{ry},{anchor_x + drift_x},{ry},{delay},{cyc_ms})\\fad(140,{fad_out})\\blur8\\t({delay},{g_end},\\blur0){blur_pulses}}}{esc_row}",
                        )
                    )
                else:  # fade_in_out, neon_sway
                    fade_start = min(cyc_ms - 350, delay + 260)
                    sway_seq = _build_periodic_transforms(
                        fade_start, cyc_ms - 160, 720,
                        rf"\frz2.5\fscx106\fscy106\1c&H{pal['subtitle']}&" if anim == "neon_sway" else rf"\fscx106\fscy106\1c&H{pal['subtitle']}&",
                        rf"\frz-2.5\fscx96\fscy96\1c&H{pal['song_primary']}&" if anim == "neon_sway" else rf"\fscx96\fscy96\1c&H{pal['song_primary']}&",
                    )
                    init_rot = r"\frz-2.5" if anim == "neon_sway" else ""
                    events.append(
                        _dialogue_line(
                            1,
                            t0,
                            t1,
                            "SongMain",
                            f"{{\\an{align_an}\\pos({anchor_x},{ry})\\alpha&HE8&\\fad(150,{fad_out})\\t({delay},{min(cyc_ms - 200, delay + 360)},\\alpha&H00&){init_rot}{sway_seq}}}{esc_row}",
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


def probe_image_dimensions(image_path: Path) -> tuple[int, int]:
    """Return (width, height) for a PNG/WebP/JPG image via PNG IHDR fast-path or ffprobe."""
    p = Path(image_path)
    try:
        header = p.read_bytes()[:24]
        if header.startswith(b"\x89PNG\r\n\x1a\n") and len(header) >= 24:
            w, h = struct.unpack_from(">II", header, 16)
            if w > 0 and h > 0:
                return w, h
    except OSError:
        pass
    proc = run_owned_process(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "json", str(p),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    import json as _json
    streams = (_json.loads(proc.stdout) or {}).get("streams") or []
    if not streams:
        raise ValueError(f"Không đọc được kích thước ảnh ca sĩ: {p}")
    w = int(streams[0].get("width") or 0)
    h = int(streams[0].get("height") or 0)
    if w <= 0 or h <= 0:
        raise ValueError(f"Kích thước ảnh ca sĩ không hợp lệ: {p}")
    return w, h


def _color_manhattan(rgba: bytearray, off: int, rgb: tuple[int, int, int]) -> int:
    return abs(rgba[off] - rgb[0]) + abs(rgba[off + 1] - rgb[1]) + abs(rgba[off + 2] - rgb[2])


def prepare_singer_cutout_png(
    raw_image_path: str | Path,
    output_png_path: str | Path,
) -> dict[str, object] | None:
    """Validate/remove solid outer background on singer cutout if needed, then tight-crop RGBA PNG."""
    check_stopped()
    src = Path(normalize_path(str(raw_image_path)))
    if not src.is_file():
        return None
    dest = Path(normalize_path(str(output_png_path)))
    dest.parent.mkdir(parents=True, exist_ok=True)
    orig_w, orig_h = probe_image_dimensions(src)
    work_w = max(2, (min(960, orig_w) // 2) * 2)
    work_h = max(2, (round(orig_h * work_w / float(orig_w)) // 2) * 2)

    with tempfile.TemporaryDirectory(prefix="tv-aio-singer-") as tmp_dir:
        work_dir = Path(tmp_dir)
        raw_rgba_path = work_dir / "singer_raw.rgba"
        crop_rgba_path = work_dir / "singer_crop.rgba"
        tmp_png_path = dest.with_suffix(".tmp.png")
        run_owned_process(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(src),
                "-vf", f"scale={work_w}:{work_h},format=rgba",
                "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgba",
                str(raw_rgba_path),
            ],
            check=True,
        )
        rgba = bytearray(raw_rgba_path.read_bytes())
        expected = work_w * work_h * 4
        if len(rgba) < expected:
            return None

        perimeter: list[tuple[int, int]] = []
        for x in range(work_w):
            perimeter.append((x, 0))
            if x < work_w // 6 or x >= (work_w * 5) // 6:
                perimeter.append((x, work_h - 1))
        for y in range(1, work_h - 1):
            perimeter.append((0, y))
            perimeter.append((work_w - 1, y))

        trans_count = sum(1 for px, py in perimeter if rgba[(py * work_w + px) * 4 + 3] < 32)
        if trans_count < len(perimeter) * 0.35:
            # Estimate dominant 1-2 quantized colors along the outer border.
            buckets: Counter[tuple[int, int, int]] = Counter()
            for px, py in perimeter:
                off = (py * work_w + px) * 4
                buckets[((rgba[off] // 16) * 16 + 8, (rgba[off + 1] // 16) * 16 + 8, (rgba[off + 2] // 16) * 16 + 8)] += 1
            bg_palette = [col for col, _cnt in buckets.most_common(2)]
            if not bg_palette:
                return None

            def _matches_bg(off: int) -> bool:
                return any(_color_manhattan(rgba, off, ref_c) <= 56 for ref_c in bg_palette)

            matched_border = sum(1 for px, py in perimeter if _matches_bg((py * work_w + px) * 4))
            if matched_border < len(perimeter) * 0.55:
                return None

            visited = bytearray(work_w * work_h)
            queue: deque[tuple[int, int]] = deque()
            for px, py in perimeter:
                idx = py * work_w + px
                if not visited[idx] and _matches_bg(idx * 4):
                    visited[idx] = 1
                    queue.append((px, py))

            bg_mask = bytearray(work_w * work_h)
            while queue:
                cx, cy = queue.popleft()
                c_idx = cy * work_w + cx
                bg_mask[c_idx] = 1
                rgba[c_idx * 4 + 3] = 0
                for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
                    if 0 <= nx < work_w and 0 <= ny < work_h:
                        n_idx = ny * work_w + nx
                        if not visited[n_idx] and _matches_bg(n_idx * 4):
                            visited[n_idx] = 1
                            queue.append((nx, ny))

            # Subtle 1px alpha feather on foreground pixels touching the removed outer background.
            for y in range(work_h):
                row_off = y * work_w
                for x in range(work_w):
                    idx = row_off + x
                    if bg_mask[idx] or rgba[idx * 4 + 3] <= 24:
                        continue
                    touch_bg = (
                        (x > 0 and bg_mask[idx - 1])
                        or (x + 1 < work_w and bg_mask[idx + 1])
                        or (y > 0 and bg_mask[idx - work_w])
                        or (y + 1 < work_h and bg_mask[idx + work_w])
                    )
                    if touch_bg:
                        rgba[idx * 4 + 3] = min(rgba[idx * 4 + 3], 185)

        min_x, min_y = work_w, work_h
        max_x, max_y = -1, -1
        opaque_pixels = 0
        for y in range(work_h):
            row_off = y * work_w
            for x in range(work_w):
                a = rgba[(row_off + x) * 4 + 3]
                if a > 24:
                    if x < min_x:
                        min_x = x
                    if x > max_x:
                        max_x = x
                    if y < min_y:
                        min_y = y
                    if y > max_y:
                        max_y = y
                    if a > 128:
                        opaque_pixels += 1

        if max_x <= min_x or max_y <= min_y:
            return None
        opaque_ratio = opaque_pixels / float(work_w * work_h)
        if opaque_ratio < 0.015 or opaque_ratio > 0.90:
            return None

        pad = 2
        cx1 = max(0, min_x - pad)
        cy1 = max(0, min_y - pad)
        cx2 = min(work_w - 1, max_x + pad)
        cy2 = min(work_h - 1, max_y + pad)
        crop_w = ((cx2 - cx1 + 1) // 2) * 2
        crop_h = ((cy2 - cy1 + 1) // 2) * 2
        if crop_w < 20 or crop_h < 20:
            return None

        cropped = bytearray(crop_w * crop_h * 4)
        stride = crop_w * 4
        for row in range(crop_h):
            src_start = ((cy1 + row) * work_w + cx1) * 4
            dst_start = row * stride
            cropped[dst_start : dst_start + stride] = rgba[src_start : src_start + stride]
        crop_rgba_path.write_bytes(cropped)

        try:
            run_owned_process(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{crop_w}x{crop_h}",
                    "-i", str(crop_rgba_path),
                    "-frames:v", "1", str(tmp_png_path),
                ],
                check=True,
            )
            os.replace(tmp_png_path, dest)
        finally:
            try:
                tmp_png_path.unlink(missing_ok=True)
            except OSError:
                pass
    return {"path": str(dest), "width": crop_w, "height": crop_h}


def compose_master_playlist_video(
    *,
    source_video_path: str | Path,
    output_path: str | Path,
    effect_paths: Iterable[str | Path] = (),
    singer_image_path: str | Path | None = None,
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
) -> dict[str, object]:
    """Render a seamless 1080p master clip combining background + optional singer cutout + effects + text."""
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

    singer_file: Path | None = None
    singer_dims: tuple[int, int] | None = None
    if singer_image_path:
        clean_singer = normalize_path(str(singer_image_path))
        if clean_singer and Path(clean_singer).is_file():
            singer_file = Path(clean_singer)
            singer_dims = probe_image_dimensions(singer_file)

    songs = format_song_list_lines(overlay_song_list, auto_number=auto_number_songs) if text_overlay_enabled else []
    clean_title = " ".join(str(overlay_title or "").split()) if text_overlay_enabled else ""
    clean_sub = " ".join(str(overlay_subtitle or "").split()) if text_overlay_enabled else ""
    has_text = bool(text_overlay_enabled and (clean_title or clean_sub or songs))

    plan: TextPlacementPlan | None = None
    if has_text or singer_dims is not None:
        plan = build_text_placement_plan(
            title=clean_title,
            subtitle=clean_sub,
            song_lines=songs,
            layout_mode=text_layout_mode,
            animation_mode=text_animation_mode,
            singer_image_path=str(singer_file) if singer_file else "",
            singer_size=singer_dims,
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
        input_idx = 1

        if singer_file is not None and plan is not None and plan.singer_placement is not None:
            sp = plan.singer_placement
            sc_w = sp.scaled_width or sp.width
            sc_h = sp.scaled_height or sp.height
            crop_expr = f",crop={sp.width}:{sp.height}:{sp.crop_x}:{sp.crop_y}" if (sc_w != sp.width or sc_h != sp.height) else ""
            inputs += ["-loop", "1", "-framerate", str(CANVAS_FPS), "-i", str(singer_file)]
            filters.append(
                f"[{input_idx}:v:0]fps={CANVAS_FPS},scale={sc_w}:{sc_h}{crop_expr},setsar=1,format=rgba,split[sfg][ssh_src]"
            )
            filters.append(
                "[ssh_src]colorchannelmixer=rr=0:gg=0:bb=0:aa=0.42,boxblur=8:2[ssh]"
            )
            filters.append(
                f"[{current_label}][ssh]overlay={sp.x + 8}:{sp.y + 10}:shortest=1:format=auto[vs_sh]"
            )
            filters.append(
                f"[vs_sh][sfg]overlay={sp.x}:{sp.y}:shortest=1:format=auto[vs]"
            )
            current_label = "vs"
            input_idx += 1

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
                f"[{input_idx}:v:0]fps={CANVAS_FPS},scale={CANVAS_WIDTH}:{CANVAS_HEIGHT},setsar=1{key_filter},format=rgba[{ov_label}]"
            )
            filters.append(
                f"[{current_label}][{ov_label}]overlay=0:0:shortest=1:format=auto[{next_label}]"
            )
            current_label = next_label
            input_idx += 1

        ass_filter = ""
        if plan is not None and has_text:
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
        "singer_placed": bool(plan and plan.singer_placement),
    }
