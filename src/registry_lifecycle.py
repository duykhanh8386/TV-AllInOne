"""Dates, ordering and list filters for the persistent audio registry."""
from __future__ import annotations

import math
import unicodedata
from datetime import datetime
from pathlib import Path

DAY_SECONDS = 86400
AUTO_RECOVERY_DAYS = 20
AUTO_RECOVERY_SECONDS = AUTO_RECOVERY_DAYS * DAY_SECONDS


def timestamp(value):
    try:
        number = float(value)
        return number if math.isfinite(number) and number > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def non_negative_int(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value)) if math.isfinite(value) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text.replace(",", ""))
        except ValueError:
            return None
        return max(0, int(number)) if math.isfinite(number) else None
    try:
        number = float(value)
        return max(0, int(number)) if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _video_metadata(state, channel_id, video_id):
    metadata = state.get("registry_metadata") or {}
    channel = metadata.get(channel_id) if isinstance(metadata, dict) else None
    video = channel.get(video_id) if isinstance(channel, dict) else None
    return video if isinstance(video, dict) else {}


def registry_added_at(state, channel_id, video_id):
    metadata = _video_metadata(state, channel_id, video_id)
    channel = (state.get("entries") or {}).get(channel_id)
    entry = channel.get(video_id) if isinstance(channel, dict) else None
    entry = entry if isinstance(entry, dict) else {}
    return timestamp(metadata.get("added_at")) or timestamp(entry.get("registered_at"))


def registry_published_at(state, channel_id, video_id):
    metadata = _video_metadata(state, channel_id, video_id)
    channel = (state.get("entries") or {}).get(channel_id)
    entry = channel.get(video_id) if isinstance(channel, dict) else None
    entry = entry if isinstance(entry, dict) else {}
    return timestamp(metadata.get("published_at")) or timestamp(entry.get("published_at"))


def registry_view_count(state, channel_id, video_id) -> int:
    metadata = _video_metadata(state, channel_id, video_id)
    channel = (state.get("entries") or {}).get(channel_id)
    entry = channel.get(video_id) if isinstance(channel, dict) else None
    entry = entry if isinstance(entry, dict) else {}
    parsed = non_negative_int(metadata.get("view_count"))
    if parsed is not None:
        return parsed
    fallback = non_negative_int(entry.get("view_count"))
    return fallback if fallback is not None else 0


def registry_expired(state, channel_id, video_id, now):
    published = registry_published_at(state, channel_id, video_id)
    if published is None:
        return False
    metadata = _video_metadata(state, channel_id, video_id)
    expired_at = timestamp(metadata.get("expired_at"))
    return (expired_at is not None and now >= expired_at) or (
        now >= published + AUTO_RECOVERY_SECONDS
    )


def sync_registry_metadata(state, now):
    """Keep the original enrollment date and track 20-day expiry from publication."""
    old = state.get("registry_metadata")
    old = old if isinstance(old, dict) else {}
    metadata = {}
    for channel_id, entries in (state.get("entries") or {}).items():
        if not isinstance(entries, dict):
            continue
        previous = old.get(channel_id)
        previous = previous if isinstance(previous, dict) else {}
        for video_id, entry in entries.items():
            if not isinstance(entry, dict):
                continue
            saved = previous.get(video_id)
            saved = dict(saved) if isinstance(saved, dict) else {}
            if timestamp(saved.get("added_at")) is None:
                registered = timestamp(entry.get("registered_at"))
                saved.update(added_at=registered or now, date_estimated=registered is None)
            saved["added_at"] = float(saved["added_at"])
            published = timestamp(saved.get("published_at")) or timestamp(entry.get("published_at"))
            if published is not None:
                saved["published_at"] = float(published)
                if now >= saved["published_at"] + AUTO_RECOVERY_SECONDS:
                    saved["expired_at"] = saved["published_at"] + AUTO_RECOVERY_SECONDS
                else:
                    saved.pop("expired_at", None)
            else:
                saved.pop("published_at", None)
                saved.pop("expired_at", None)
            raw_views = saved.get("view_count") if "view_count" in saved else entry.get("view_count")
            parsed_views = non_negative_int(raw_views)
            if parsed_views is not None:
                saved["view_count"] = parsed_views
            else:
                saved.pop("view_count", None)
            metadata.setdefault(channel_id, {})[video_id] = saved
    changed = metadata != old or "registry_metadata" not in state
    state["registry_metadata"] = metadata
    return changed


def newest_registry_video_ids(state, channel_id, entries):
    # Reverse insertion order breaks equal timestamps in favor of the latest row.
    return sorted(
        reversed(list(entries)),
        key=lambda video_id: (
            registry_published_at(state, channel_id, video_id)
            or registry_added_at(state, channel_id, video_id)
            or 0
        ),
        reverse=True,
    )


def latest_public_registry_video_id(state, channel_id, entries) -> str | None:
    """Return the single most recently published public video in ``entries``, if any."""
    candidates = [
        video_id
        for video_id in reversed(list(entries))
        if registry_published_at(state, channel_id, video_id) is not None
    ]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda video_id: (
            registry_published_at(state, channel_id, video_id) or 0.0,
            registry_view_count(state, channel_id, video_id),
            registry_added_at(state, channel_id, video_id) or 0.0,
        ),
    )


def prioritized_registry_video_ids(state, channel_id, entries, *, reference_entries=None):
    """Order one channel: 1 newest public video first, then remaining videos by highest views."""
    pool = (
        reference_entries
        if reference_entries is not None
        else ((state.get("entries") or {}).get(channel_id) or entries)
    )
    latest_public_id = latest_public_registry_video_id(state, channel_id, pool)
    ordered = []
    if latest_public_id is not None and latest_public_id in entries:
        ordered.append(latest_public_id)
    remaining = sorted(
        (video_id for video_id in reversed(list(entries)) if video_id != latest_public_id),
        key=lambda video_id: (
            registry_view_count(state, channel_id, video_id),
            registry_published_at(state, channel_id, video_id)
            or registry_added_at(state, channel_id, video_id)
            or 0.0,
        ),
        reverse=True,
    )
    ordered.extend(remaining)
    return ordered


def registry_title(entry):
    return str(entry.get("title") or Path(str(entry.get("audio_path") or "")).stem)


def _search_text(value):
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).casefold().split())


def filter_registry_videos(rows, *, query="", min_days=None, max_days=None,
                           start_date="", end_date="", expired_only=False, now):
    """Intersect title/ID/channel search, expiry, elapsed-day range and local dates."""
    needle = _search_text(query)
    result = []
    for row in rows:
        if needle and needle not in _search_text(" ".join(str(row.get(field) or "")
                for field in ("title", "video_id", "channel_id", "name", "audio_path"))):
            continue
        if expired_only and not row.get("expired"):
            continue
        reference = (
            timestamp(row.get("published_at"))
            if "published_at" in row
            else timestamp(row.get("added_at"))
        )
        if any(value not in (None, "") for value in (min_days, max_days, start_date, end_date)):
            if reference is None:
                continue
            age = max(0, now - reference) / DAY_SECONDS
            if min_days is not None and age < float(min_days):
                continue
            if max_days is not None and age >= float(max_days):
                continue
            local_date = datetime.fromtimestamp(reference).date().isoformat()
            if start_date and local_date < start_date or end_date and local_date > end_date:
                continue
        result.append(row)
    return result
