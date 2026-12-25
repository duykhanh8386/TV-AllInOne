"""Copyright decisions and daily publication plans, independent of browser state."""
from __future__ import annotations

import json
import math
import re
import unicodedata
from collections import defaultdict
from datetime import datetime, time, timedelta

from src.video_scan_dates import VIETNAM_TIMEZONE, _status_indicates_draft, _timestamp

COPYRIGHT_LABELS = {
    "clear": "Không có vấn đề bản quyền",
    "limited": "Có thể bị hạn chế thu nhập / có khiếu nại",
    "partial": "Bị chặn một phần",
    "blocked": "Bị chặn",
    "checking": "Đang kiểm tra",
    "unknown": "Chưa xác định",
}
VIDEO_TYPE_LABELS = {
    "draft": "Bản nháp", "private": "Riêng tư", "unlisted": "Không công khai",
    "scheduled": "Đã lên lịch", "public": "Đã công khai", "unknown": "Chưa đọc được loại video",
}
VIDEO_SCOPE_LABELS = {"all": "Tất cả loại video", "unpublished": "Chưa công khai (nháp / riêng tư / không công khai)", **VIDEO_TYPE_LABELS}
SELECTABLE_COPYRIGHT_TYPES = {"clear", "limited", "partial", "blocked"}
PUBLISHING_SCAN_SCHEMA_VERSION = 3


def studio_schedule_result(video):
    proof = getattr(video, "studio_schedule", None)
    if (not isinstance(proof, dict) or proof.get("source") not in {"studio_ui", "content_list"}
            or proof.get("video_id") != getattr(video, "id", None)
            or proof.get("channel_id") != getattr(video, "channel_id", None)
            or type(proof.get("scheduled")) is not bool):
        return None
    if proof["scheduled"] and _timestamp(proof.get("publish_at")) is None:
        return None
    return proof


def _schedule_sources(video):
    proof = studio_schedule_result(video)
    if proof is not None:
        if proof["scheduled"]:
            yield {"timeSec": proof["publish_at"]}
        return
    def meaningful(value):
        if isinstance(value, dict):
            return any(meaningful(child) for key,child in value.items() if key not in {"privacy","targetPrivacy","newPrivacy"})
        if isinstance(value,list):
            return any(meaningful(child) for child in value)
        if isinstance(value, str):
            normalized = value.strip().upper()
            return bool(normalized and normalized != "0" and not any(marker in normalized for marker in ("UNSPECIFIED", "_NONE", "NOT_SCHEDULED")))
        return value not in (None,False,0,"","0")
    candidates = [getattr(video, "scheduled_publishing_details", None), getattr(video, "scheduled_creator_visibility", None)]
    visibility = getattr(video, "visibility", None)
    if isinstance(visibility, dict):
        for key in ("scheduledPublishingDetails", "scheduledCreatorVisibility", "scheduledPublishing", "scheduledVisibility", "schedule"):
            if key in visibility:
                candidates.append(visibility.get(key))
    inactive = ("CANCEL", "DELETE", "COMPLETE", "FAIL", "EXPIRE", "ABORT")
    for value in candidates:
        if isinstance(value, dict) and any(value.get(key) is False for key in ("isScheduled", "scheduled")):
            continue
        if isinstance(value, dict) and isinstance(value.get("scheduledPublishings"), list):
            active_entries = [
                entry for entry in value["scheduledPublishings"]
                if not (isinstance(entry, dict) and any(marker in str(entry.get("status") or "").upper() for marker in inactive))
                and meaningful(entry)
            ]
            if active_entries:
                active_entries.sort(key=lambda entry: 0 if isinstance(entry, dict) and "SCHEDULED" in str(entry.get("status") or "").upper() else 1)
                yield active_entries[0]
                continue
            other_fields = {k: v for k, v in value.items() if k != "scheduledPublishings"}
            if not meaningful(other_fields):
                continue
        if isinstance(value, str) and any(marker in value.upper() for marker in ("UNSPECIFIED", "_NONE")):
            continue
        if meaningful(value):
            yield value


def has_schedule_info(video):
    return any(True for _ in _schedule_sources(video))


def publishing_video_type(video) -> str:
    proof = studio_schedule_result(video)
    if proof is not None and proof["scheduled"]:
        return "scheduled"
    if _status_indicates_draft(getattr(video, "draft_status", None)) or _status_indicates_draft(getattr(video, "video_status", None)):
        return "draft"
    if has_schedule_info(video):
        return "scheduled"
    privacy = str(getattr(video, "privacy", "") or "").upper()
    for kind in ("private", "unlisted", "public"):
        if privacy == kind.upper() or privacy.endswith("_" + kind.upper()):
            return kind
    return "unknown"


def publishing_row_matches(row, *, scope="all", categories=(), channel_filter="all") -> bool:
    kind = row.get("visibility_type", "unknown")
    in_scope = scope == "all" or (scope == "unpublished" and kind in {"draft", "private", "unlisted"}) or scope == kind
    in_channel = not channel_filter or channel_filter == "all" or row.get("channel_id") == channel_filter
    return in_scope and in_channel and (not categories or row.get("copyright") in categories)


def publishing_row_disabled_reason(row) -> str:
    if row.get("status") == "successful":
        return "Đã hoàn tất lên lịch."
    if row.get("availability_reason"):
        return row["availability_reason"]
    if row.get("status") == "skipped":
        return row.get("detail") or "Quét lại để đọc loại video và lý do không thể chọn."
    kind = row.get("visibility_type")
    if kind == "public":
        return "Video đã công khai; không thể lên lịch lần đầu."
    if kind == "scheduled":
        return "Video đã có lịch đăng; giữ lịch hiện tại."
    if kind == "unknown":
        return "Chưa đọc được loại video; quét lại trước khi chọn."
    if row.get("copyright") == "unknown" and row.get("copyright_raw"):
        return ("Chưa xác định bản quyền: YouTube trả về trạng thái chưa có trong tool: "
                + str(row["copyright_raw"]) + ". Quét lại hoặc gửi giá trị này để bổ sung.")
    if row.get("copyright") not in SELECTABLE_COPYRIGHT_TYPES:
        return COPYRIGHT_LABELS.get(row.get("copyright"), "Chưa xác định bản quyền") + "; quét lại để kiểm tra."
    return ""


def publishing_row_selectable(row) -> bool:
    return not publishing_row_disabled_reason(row)

REFERENCE_SELECTION_VERSION = 2


def thumbnail_file_stem(title, video_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", str(video_id)):
        raise ValueError("Video ID không hợp lệ để lưu thumbnail.")
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(title or "")).strip(" .") or "Thumbnail"
    if text.split(".", 1)[0].upper() in {"CON", "PRN", "AUX", "NUL", *("COM" + str(n) for n in range(1, 10)), *("LPT" + str(n) for n in range(1, 10))}:
        text = "_" + text
    while len(text.encode("utf-16-le")) > 160:
        text = text[:-1]
    text = text.rstrip(" .") or "Thumbnail"
    return text + " [" + video_id + "]"


_SOURCE_ID_SUFFIX = re.compile(r"\[([A-Za-z0-9_-]{11})\]\s*(?:\.(?:mp4|m4v|mkv|mov|webm|mp3|wav|m4a|flac|aac|ogg|opus))?\s*$", re.I)
_KEYCAP_EMOJI_RE = re.compile(r"[0-9#*]\ufe0f?\u20e3")
_TAG_SEQUENCE_RE = re.compile(r"[\U0001f3f3\U0001f3f4]\ufe0f?[\U000e0020-\U000e007f]+")
_ZERO_WIDTH_CHARS = frozenset((0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF))


def strip_search_icons(text: str) -> str:
    """Strip emojis/icons/pictographs while preserving all letters, marks, digits, and word punctuation."""
    raw = str(text or "")
    if not raw:
        return ""
    raw = _KEYCAP_EMOJI_RE.sub(" ", raw)
    raw = _TAG_SEQUENCE_RE.sub(" ", raw)
    out: list[str] = []
    for ch in raw:
        cp = ord(ch)
        if (
            cp in _ZERO_WIDTH_CHARS
            or 0xFE00 <= cp <= 0xFE0F
            or 0xE0100 <= cp <= 0xE01EF
            or 0xE0020 <= cp <= 0xE007F
            or 0x1F3FB <= cp <= 0x1F3FF
        ):
            continue
        cat = unicodedata.category(ch)
        if (
            cat in {"So", "Me", "Cc", "Cs"}
            or 0x2190 <= cp <= 0x21FF
            or 0x2300 <= cp <= 0x23FF
            or 0x2460 <= cp <= 0x24FF
            or 0x25A0 <= cp <= 0x27BF
            or 0x27F0 <= cp <= 0x27FF
            or 0x2900 <= cp <= 0x297F
            or 0x2B00 <= cp <= 0x2BFF
            or 0xE000 <= cp <= 0xF8FF
            or 0xF0000 <= cp <= 0x10FFFF
        ):
            out.append(" ")
            continue
        out.append(ch)
    return re.sub(r"\s+", " ", "".join(out)).strip()


def reference_video_id(title: str) -> str:
    """Recognize a downloader's [YouTube ID] suffix, with or without .mp4/.mp3."""
    raw = str(title or "").strip()
    match = _SOURCE_ID_SUFFIX.search(raw)
    if not match:
        match = _SOURCE_ID_SUFFIX.search(strip_search_icons(raw))
    return match[1] if match else ""


def reference_search_query(query: str) -> str:
    raw = str(query or "").strip()
    text = _SOURCE_ID_SUFFIX.sub("", raw).strip()
    text = strip_search_icons(text)
    text = _SOURCE_ID_SUFFIX.sub("", text).strip()
    text = re.sub(r"\.(?:mp4|m4v|mkv|mov|webm|mp3|wav|m4a|flac|aac|ogg|opus)\s*$", "", text, flags=re.I).strip()
    return strip_search_icons(text)


def positive_seconds(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        seconds = float(value)
        return seconds if math.isfinite(seconds) and seconds > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def restriction_details(payload: dict) -> dict:
    return {key: payload[key] for key in (
        "allRestrictions", "copyrightSummary", "claimDetails", "ownedClaimDetails",
        "videoPrechecks", "statusDetails",
    ) if key in payload}


def copyright_check_status(payload: dict) -> str:
    checks = payload.get("videoPrechecks") or {}
    for key in ("videoUploadChecksMonetized", "videoUploadChecksNotMonetized"):
        check = (checks.get(key) or {}).get("copyrightCheck") or {}
        if check.get("checkStatus"):
            return str(check["checkStatus"])
    return ""


def _leaves(value, path=""):
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _leaves(child, path + "." + key.lower())
    elif isinstance(value, list):
        for child in value:
            yield from _leaves(child, path)
    else:
        yield path, str(value).upper()


_NEGATIVE_MARKERS = ("NOT_BLOCKED", "NO_BLOCK", "NO_CLAIM", "NO_RESTRICTION", "NO_ISSUE", "UNBLOCKED")
# Any of these inside one Studio restriction entry means it is about copyright.
_COPYRIGHT_HINTS = ("COPYRIGHT", "CLAIM", "CONTENT_ID", "CONTENTID", "MONETIZ", "REVENUE", "THIRD_PARTY",
                    "RIGHTS_HOLDER", "RIGHTSHOLDER", "BẢN QUYỀN", "HẠN CHẾ THU NHẬP", "QUYỀN SỞ HỮU")
# Whole-word tokens of restrictions unrelated to copyright (age, kids, ads...).
_OTHER_RESTRICTION_TOKENS = {"AGE", "KIDS", "MFK", "COMMUNITY", "GUIDELINE", "GUIDELINES", "SUITABILITY",
                             "ADVERTISER", "INAPPROPRIATE", "TRADEMARK", "DEFAMATION", "LEGAL", "AUDIENCE",
                             "SELF", "CERTIFICATION", "PRIVACY", "SPAM", "ELIGIBILITY"}
_ISSUE_MARKERS = ("HAS_ISSUE", "ISSUES_FOUND", "ISSUE_FOUND", "WITH_ISSUE", "HAS_CLAIM", "CLAIM_FOUND")


def _restriction_entries(details) -> list | None:
    """Studio's restriction rows; None when YouTube did not return the field."""
    if "allRestrictions" not in details:
        return None
    value = details.get("allRestrictions")
    if isinstance(value, dict):
        value = value.get("restrictions", [])
    if value in (None, "", {}):
        return []
    return value if isinstance(value, list) else [value]


def _entry_kind(entry) -> str:
    """'copyright', 'other', 'negative' or 'unrecognized' for one restriction row."""
    texts = [(path + " " + value).upper() for path, value in _leaves(entry)]
    hinted = [text for text in texts if any(hint in text for hint in _COPYRIGHT_HINTS)]
    if hinted:
        if all(any(marker in text for marker in _NEGATIVE_MARKERS) for text in hinted):
            return "negative"
        return "copyright"
    tokens = {token for text in texts for token in re.split(r"[^A-Z0-9]+", text) if token}
    return "other" if tokens & _OTHER_RESTRICTION_TOKENS else "unrecognized"


def _short_json(value, limit=200) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        text = str(value)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _classify_copyright(video) -> tuple[str, str]:
    """Return (category, raw value YouTube sent that this code does not know)."""
    details = getattr(video, "restriction_details", {}) or {}
    leaves = list(_leaves(details))
    status = str(getattr(video, "copyright_check_status", "") or copyright_check_status(details)).upper()
    values = [value for _, value in leaves] + [status]
    # Explicit negative values must not be mistaken for blocking/claims.
    active = [value for value in values if not any(marker in value for marker in _NEGATIVE_MARKERS)]
    if any("BLOCKED_WORLDWIDE" in value or "BLOCKED_GLOBALLY" in value for value in active):
        return "blocked", ""
    if any(value == "TRUE" and path.endswith((".isblockedworldwide", ".isblockedglobally")) for path, value in leaves):
        return "blocked", ""
    if any(any(marker in value for marker in ("PARTIALLY_BLOCKED", "PARTIAL_BLOCK", "BLOCKED_IN_SOME", "BLOCK_SOME", "BLOCKED_IN_SOME_TERRITORIES", "BỊ CHẶN MỘT PHẦN")) for value in active):
        return "partial", ""
    if any(value.endswith(("_BLOCKED", "_BLOCK", "BLOCKED_WORLDWIDE")) or value in {"BLOCKED", "BLOCK", "BỊ CHẶN"} for value in active):
        return "blocked", ""
    if any(any(marker in value for marker in ("LIMITED_MONETIZATION", "MONETIZATION_LIMITED", "COPYRIGHT_CLAIM", "HAS_CLAIM", "CLAIMED", "HẠN CHẾ THU NHẬP", *_ISSUE_MARKERS)) for value in active):
        return "limited", ""
    # Structured claims with IDs are positive evidence even without a label.
    if any("claim" in path and path.endswith((".claimid", ".claim_id")) and value for path, value in leaves):
        return "limited", ""
    if any(value == "TRUE" and path.endswith((".hasclaims", ".hascopyrightclaims", ".hascopyrightclaim", ".hascopyright", ".iscopyrightclaimed")) for path, value in leaves):
        return "limited", ""
    entries = _restriction_entries(details)
    kinds = [(_entry_kind(entry), entry) for entry in entries or []]
    # Studio's "Có thể bị hạn chế thu nhập" row is a copyright restriction
    # entry (e.g. RESTRICTION_TYPE_COPYRIGHT) not covered by the labels above.
    if any(kind == "copyright" for kind, _ in kinds):
        return "limited", ""
    if (any(any(marker in value for marker in ("IN_PROGRESS", "PENDING", "CHECKING", "NOT_STARTED")) for value in active)
            or status.endswith("_STARTED")):
        return "checking", ""
    # Ignore unrelated NONE values (e.g. statusDetails.ageRestriction).
    copyright_values = [value for path, value in leaves if "copyright" in path or "claim" in path] + [status]
    if any(any(marker in value for marker in ("NO_ISSUE", "NO_CLAIM", "NO_RESTRICTION", "CHECK_PASSED", "CHECK_SUCCESS", "CHECK_OK")) or value == "CLEAR" for value in copyright_values):
        return "clear", ""
    if any(value == "FALSE" and path.endswith((".hasclaims", ".hascopyrightclaims", ".hascopyrightclaim", ".hascopyright")) for path, value in leaves):
        return "clear", ""
    unrecognized = [entry for kind, entry in kinds if kind == "unrecognized"]
    if unrecognized:
        return "unknown", _short_json(unrecognized)
    # Finished check and Studio's restriction list holds nothing about
    # copyright (empty, or only age/kids/ads rows): no copyright problem.
    if entries is not None and "COMPLETE" in status:
        return "clear", ""
    if entries is None and "COMPLETE" in status:
        return "unknown", status + " (YouTube không trả về danh sách hạn chế)"
    if status:
        return "unknown", status
    return "unknown", "YouTube chưa trả về kết quả kiểm tra bản quyền"


def copyright_category(video) -> str:
    """A finished check alone is not evidence that a video is claim-free."""
    return _classify_copyright(video)[0]


def copyright_unrecognized(video) -> str:
    """The raw value that made a video 'unknown', for the row detail and logs."""
    return _classify_copyright(video)[1]


def first_song(title: str, description: str) -> str:
    """Prefer the first timestamped track, preserving accents and song wording without icons."""
    for line in str(description or "").splitlines():
        clean_line = strip_search_icons(line)
        if not clean_line:
            continue
        match = re.match(r"^\s*(?:\d{1,3}\s*[.)-]\s*)?(?:[\[\(]?\d{1,2}:\d{2}(?::\d{2})?[\]\)]?)\s*[-–—|.:]?\s*(.+?)\s*$", clean_line)
        if match:
            song = re.sub(r"^[-–—|.:]+\s*", "", match[1]).strip()
            if song:
                return song
        match = re.match(r"^\s*(.+?)\s+\[?\(?\d{1,2}:\d{2}(?::\d{2})?\)?\]?\s*$", clean_line)
        if match:
            song = re.sub(r"^\s*\d+[.)-]\s*", "", match[1]).rstrip(" -–—|.:").strip()
            if song:
                return song
    return reference_search_query(title)


def parse_chatgpt_cookies(text: str) -> list[dict]:
    """Accept a browser JSON export or a Cookie header, only for chatgpt.com."""
    text = str(text or "").strip()
    if not text:
        raise ValueError("Dán cookie ChatGPT trước khi tạo thumbnail.")
    try:
        if text.startswith(("[", "{")):
            raw = json.loads(text)
            raw = raw.get("cookies", []) if isinstance(raw, dict) else raw
        else:
            raw = [{"name": pair.split("=", 1)[0].strip(), "value": pair.split("=", 1)[1].strip()}
                   for pair in re.sub(r"^cookie\s*:\s*", "", text, flags=re.I).split(";") if "=" in pair]
        if not isinstance(raw, list):
            raise ValueError()
        cookies = []
        for item in raw:
            if not isinstance(item, dict):
                raise ValueError()
            domain = str(item.get("domain") or "chatgpt.com").lstrip(".").lower()
            if domain != "chatgpt.com":
                continue
            name, value = str(item.get("name") or ""), str(item.get("value") or "")
            if not name or not value or re.search(r"[\s;=]", name) or "\n" in value or "\r" in value:
                continue
            cookie = {"name": name, "value": value, "path": item.get("path") or "/", "secure": True,
                      "httpOnly": bool(item.get("httpOnly", False))}
            if not name.startswith("__Host-"):
                cookie["domain"] = ".chatgpt.com"
            expiry = item.get("expirationDate", item.get("expiry"))
            if expiry is not None and float(expiry) > 0:
                cookie["expiry"] = int(float(expiry))
            cookies.append(cookie)
        if not cookies:
            raise ValueError()
        return cookies
    except (ValueError, TypeError, KeyError, OverflowError):
        raise ValueError("Cookie không hợp lệ. Dùng JSON export từ chatgpt.com hoặc chuỗi name=value; name=value.") from None


def schedule_timestamp(video) -> float | None:
    if not has_schedule_info(video):
        return None
    for candidate in _schedule_sources(video):
        # Studio has returned both its publication object and the metadata
        # command shape for scheduledPublishingDetails across client versions.
        stamp = _timestamp(candidate)
        nested = (candidate.get("scheduledPublishing") or candidate.get("set") or candidate.get("scheduledCreatorVisibility") or candidate.get("scheduledVisibility")) if isinstance(candidate, dict) else None
        if isinstance(nested, dict):
            nested = nested.get("set", nested)
            stamp = stamp or _timestamp(nested.get("timeSec")) or _timestamp(nested)
        if stamp:
            return stamp
    return _timestamp(getattr(video, "time_published_seconds", None))


def plan_daily(rows: list[dict], start_date: str, hour: str, *, occupied=None, now=None) -> list[dict]:
    """One future slot per channel/day; keep existing/resumed assignments stable."""
    now = now or datetime.now(VIETNAM_TIMEZONE)
    try:
        start = datetime.strptime(start_date, "%Y-%m-%d").date()
        clock = time.fromisoformat(hour)
        if clock.tzinfo or clock.second or clock.microsecond:
            raise ValueError()
    except (ValueError, TypeError):
        raise ValueError("Chọn ngày bắt đầu và giờ đăng hợp lệ (HH:MM).") from None
    initial = datetime.combine(start, clock, VIETNAM_TIMEZONE)
    needs_new_slot = any(row.get("selected") and row.get("status") != "successful" and not row.get("publish_at") for row in rows)
    if initial <= now and needs_new_slot:
        raise ValueError("Ngày và giờ bắt đầu phải ở tương lai (giờ Việt Nam, UTC+7).")
    reserved = defaultdict(set)
    for channel_id, stamps in (occupied or {}).items():
        reserved[channel_id].update(datetime.fromtimestamp(stamp, VIETNAM_TIMEZONE).date() for stamp in stamps)
    for row in rows:
        if row.get("publish_at"):
            day = datetime.fromtimestamp(row["publish_at"], VIETNAM_TIMEZONE).date()
            reserved[row["channel_id"]].add(day)
    cursors = defaultdict(lambda: start)
    plan = []
    for row in rows:
        if not row.get("selected") or row.get("status") == "successful":
            continue
        if row.get("publish_at"):
            stamp = row["publish_at"]
            if stamp <= now.timestamp():
                raise ValueError("Có lịch chưa hoàn tất đã qua giờ đăng. Quét lại và chọn ngày bắt đầu mới.")
        else:
            channel_id = row["channel_id"]
            day = cursors[channel_id]
            while day in reserved[channel_id]:
                day += timedelta(days=1)
            stamp = int(datetime.combine(day, clock, VIETNAM_TIMEZONE).timestamp())
            reserved[channel_id].add(day)
            cursors[channel_id] = day + timedelta(days=1)
        plan.append({"video_id": row["video_id"], "channel_id": row["channel_id"], "publish_at": int(stamp),
                     "publish_label": datetime.fromtimestamp(stamp, VIETNAM_TIMEZONE).strftime("%d/%m/%Y %H:%M")})
    return plan
