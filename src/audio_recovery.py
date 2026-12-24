"""Persistently repair selected audio track types for registered videos."""

from __future__ import annotations

import asyncio
import re
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Callable, Iterable, Mapping

from loguru import logger

from src.audio_language import call_audio_update_with_retry
from src.audio_description_recovery import (
    COMPLETED_REVERIFY_SECONDS, DESCRIPTION_RETRY_SECONDS, DESCRIPTION_VERIFY_SECONDS,
    build_description_recovery_plan, description_entry_complete,
    description_languages, description_work_due, registry_work_due,
    AUDIO_CONTENT_TYPES, audio_entry_complete, audio_work_due, enabled_audio_types,
    build_registry_recovery_plan, registry_entry_complete, track_state_prefix,
    dubbed_upload_submitted, sort_registry_actions,
    resolve_description_audio_path,
)
from src.channel_store import channel_store
from src.module.audio_module import update_audio_module
from src.module.list_videos_module import list_videos_module
from src.module.model import extract_video_view_count_optional
from src.state_manager import state_manager
from src.registry_lifecycle import (
    DAY_SECONDS, latest_public_registry_video_id, prioritized_registry_video_ids,
    registry_added_at, registry_expired, registry_published_at,
    registry_title, registry_view_count, sync_registry_metadata,
)
from src.video_publishing import has_schedule_info
from src.video_scan_dates import _status_indicates_draft, _timestamp
from src.utils import multiply_audio, normalize_path
from src.youtube_caption_api import (
    CaptionAuthenticationError,
    CaptionQuotaExceededError,
    YouTubeCaptionClient,
    get_caption_quota_status,
)


RECOVERY_STATE_NAME = "audio_recovery"
RECOVERY_SCAN_MODE_ALL = "all"
RECOVERY_SCAN_MODE_SELECTED = "selected"
RECOVERY_SCAN_MODES = {
    RECOVERY_SCAN_MODE_ALL,
    RECOVERY_SCAN_MODE_SELECTED,
}
RECOVERY_CONCURRENCY_MODE_CHANNELS = "channels"
RECOVERY_CONCURRENCY_MODE_VIDEOS = "videos"
RECOVERY_CONCURRENCY_MODES = {
    RECOVERY_CONCURRENCY_MODE_CHANNELS,
    RECOVERY_CONCURRENCY_MODE_VIDEOS,
}
RECOVERY_CONCURRENCY_MODE_LABELS = {
    RECOVERY_CONCURRENCY_MODE_CHANNELS: "Quét từng video trên 3 kênh 1 lúc",
    RECOVERY_CONCURRENCY_MODE_VIDEOS: "Quét 3 video trên 1 kênh 1 lúc",
}
DEFAULT_RECOVERY_CONCURRENCY_MODE = RECOVERY_CONCURRENCY_MODE_CHANNELS
RECOVERY_VIDEO_SCOPE_PUBLIC = "public"
RECOVERY_VIDEO_SCOPE_SCHEDULED = "scheduled"
RECOVERY_VIDEO_SCOPE_BOTH = "public_and_scheduled"
RECOVERY_VIDEO_SCOPE_LABELS = {
    RECOVERY_VIDEO_SCOPE_PUBLIC: "Chỉ video công khai",
    RECOVERY_VIDEO_SCOPE_SCHEDULED: "Chỉ video đã lên lịch",
    RECOVERY_VIDEO_SCOPE_BOTH: "Công khai và đã lên lịch",
}
DEFAULT_RECOVERY_INTERVAL_SECONDS = 0
MONITOR_IDLE_POLL_SECONDS = 1.0
MONITOR_SCHEDULE_POLL_SECONDS = 30.0
AUTO_REGISTRY_SCHEDULE_HOURS = (7, 23)
AUTO_REGISTRY_SLOT_GRACE_SECONDS = 15 * 60
MAX_CONCURRENT_RECOVERY_CHANNELS = 3
DEFAULT_RECOVERY_RETRY_COOLDOWN_SECONDS = 0
DEFAULT_INITIAL_RECOVERY_GRACE_SECONDS = 0
DEFAULT_STALE_PROCESSING_SECONDS = 2 * 60 * 60
MIN_STALE_PROCESSING_SCANS = 2
PROCESSING_WARNING_REASON = "processing_timeout"
CAPTION_STATUS_CHECK_INTERVAL_SECONDS = 6 * 60 * 60
CAPTION_REPAIR_VERIFY_SECONDS = 15 * 60
REAUTH_ALERT_REASON = "encoded_reauth_proof_token_missing"
_REFRESH_ALERT_SECRET_RE = re.compile(
    r"(?i)\b(authorization|cookie|sapisidhash|sessiontoken|token)\b"
    r"\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|\S+)"
)
PUBLIC_VIDEO_PRIVACY_VALUES = {
    "PUBLIC",
    "VIDEO_PRIVACY_PUBLIC",
    "PRIVACY_PUBLIC",
}


class AudioMutationGuard:
    """Coordinate video locks and retain legacy channel-wide reservations."""

    def __init__(self, channel_id: str):
        self.channel_id = channel_id
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._manual_owner: threading.Thread | None = None
        self._registry_holders: int = 0
        self._video_holders: dict[str, bool] = {}
        self._video_guards: dict[str, VideoAudioMutationGuard] = {}

    def for_video(self, video_id: str):
        with self._condition:
            if video_id not in self._video_guards:
                self._video_guards[video_id] = VideoAudioMutationGuard(self, video_id)
            return self._video_guards[video_id]

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        deadline = None if timeout < 0 else (time.monotonic() + timeout)
        is_registry = _RUNTIME_CHANNEL_CONTEXT.get() is not None
        with self._condition:
            while True:
                if is_registry:
                    if self._manual_owner is None and not self._video_holders:
                        self._registry_holders += 1
                        return True
                else:
                    if self._manual_owner is None and self._registry_holders == 0 and not self._video_holders:
                        self._manual_owner = threading.current_thread()
                        return True
                if not blocking:
                    return False
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._condition.wait(remaining)
                else:
                    self._condition.wait()

    def release(self) -> None:
        is_registry = _RUNTIME_CHANNEL_CONTEXT.get() is not None
        with self._condition:
            if is_registry:
                if self._registry_holders > 0:
                    self._registry_holders -= 1
                    self._condition.notify_all()
                    return
                raise RuntimeError("release unlocked registry lock")
            else:
                if self._manual_owner is not None:
                    self._manual_owner = None
                    self._condition.notify_all()
                    return
                if self._registry_holders > 0:
                    self._registry_holders -= 1
                    self._condition.notify_all()
                    return
                raise RuntimeError("release unlocked lock")

    def locked(self) -> bool:
        with self._lock:
            return self._manual_owner is not None or self._registry_holders > 0 or bool(self._video_holders)

    def is_manually_locked(self) -> bool:
        """Report only a legacy reservation covering the entire channel."""
        with self._lock:
            return self._manual_owner is not None

    def __enter__(self):
        if not self.acquire():
            raise RuntimeError(f"Could not acquire audio mutation guard for channel {self.channel_id}")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()


class VideoAudioMutationGuard:
    """Exclude every other mutation of this video, including registry workers."""

    def __init__(self, channel: AudioMutationGuard, video_id: str):
        self.channel = channel
        self.video_id = video_id

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        deadline = None if timeout < 0 else time.monotonic() + timeout
        channel = self.channel
        with channel._condition:
            while True:
                if (channel._manual_owner is None and channel._registry_holders == 0
                        and self.video_id not in channel._video_holders):
                    channel._video_holders[self.video_id] = _RUNTIME_CHANNEL_CONTEXT.get() is not None
                    return True
                if not blocking:
                    return False
                if deadline is None:
                    channel._condition.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    channel._condition.wait(remaining)

    def release(self) -> None:
        with self.channel._condition:
            if self.video_id not in self.channel._video_holders:
                raise RuntimeError("release unlocked video lock")
            del self.channel._video_holders[self.video_id]
            self.channel._condition.notify_all()

    def locked(self) -> bool:
        with self.channel._condition:
            return (self.channel._manual_owner is not None or self.channel._registry_holders > 0
                    or self.video_id in self.channel._video_holders)

    def is_manually_locked(self) -> bool:
        with self.channel._condition:
            return self.channel._manual_owner is not None or self.channel._video_holders.get(self.video_id) is False

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *_args):
        self.release()


# Every feature reserves the specific channel/video it mutates. The channel
# object remains available for aggregate status and older whole-channel callers.
_AUDIO_MUTATION_GUARDS: dict[str, AudioMutationGuard] = {}
_AUDIO_MUTATION_GUARDS_LOCK = threading.RLock()

_STATE_LOCK = threading.RLock()
_MONITOR_TASK: asyncio.Task | None = None
_MONITOR_STOP: asyncio.Event | None = None
_RECOVERY_CLEAR_GENERATION = 0

_RUNTIME_STATUS_LOCK = threading.RLock()
_RUNTIME_CHANNEL_CONTEXT: ContextVar[tuple[int, str] | None] = ContextVar(
    "audio_recovery_channel", default=None
)
_RECOVERY_WORKER_POOL: ContextVar[ThreadPoolExecutor | None] = ContextVar(
    "audio_recovery_worker_pool", default=None
)
_RUNTIME_STATUS = {
    "enabled": True,
    "monitor_running": False,
    "active": False,
    "phase": "stopped",
    "message": "Tự động khôi phục audio chưa chạy",
    "cycle_id": 0,
    "cycle_started_at": None,
    "last_cycle_finished_at": None,
    "channel_index": 0,
    "channel_total": 0,
    "channel_concurrency": MAX_CONCURRENT_RECOVERY_CHANNELS,
    "concurrency_mode": DEFAULT_RECOVERY_CONCURRENCY_MODE,
    "video_concurrency": 1,
    "completed_channel_count": 0,
    "completed_pass_count": 0,
    "waiting_channel_count": 0,
    "continuous": False,
    "schedule_hours": list(AUTO_REGISTRY_SCHEDULE_HOURS),
    "next_scheduled_run_at": None,
    "last_scheduled_slot": "",
    "current_schedule_slot": "",
    "_channel_passes": {},
    "_channel_jobs": {},
    "_channel_results": {},
    "channel_id": "",
    "video_id": "",
    "language": "",
    "repair_index": 0,
    "repair_total": 0,
    "repaired": 0,
    "failed": 0,
    "processing_warning_count": 0,
    "captions_repaired": 0,
    "captions_failed": 0,
    "caption_quota_message": "",
    "deferred_video_scope": 0,
    "deferred_visibility_unknown": 0,
    "scan_mode": RECOVERY_SCAN_MODE_ALL,
    "video_scan_scope": RECOVERY_VIDEO_SCOPE_PUBLIC,
    "selected_channel_ids": [],
    "_upload_progress": None,
}


async def _run_recovery_blocking(operation, *args, **kwargs):
    """Reserve worker capacity for registry channels, including their uploads."""
    pool = _RECOVERY_WORKER_POOL.get()
    if pool is None:
        return await asyncio.to_thread(operation, *args, **kwargs)
    context = copy_context()
    return await asyncio.get_running_loop().run_in_executor(
        pool, context.run, partial(operation, *args, **kwargs)
    )


def _update_runtime_status(**changes) -> None:
    with _RUNTIME_STATUS_LOCK:
        context = _RUNTIME_CHANNEL_CONTEXT.get()
        if context is None:
            _RUNTIME_STATUS.update(changes)
            return
        cycle_id, channel_id = context
        if _RUNTIME_STATUS.get("cycle_id") != cycle_id:
            return
        jobs = _RUNTIME_STATUS["_channel_jobs"]
        if channel_id not in jobs:
            _RUNTIME_STATUS["_channel_results"].pop(channel_id, None)
            _RUNTIME_STATUS["completed_channel_count"] = len(_RUNTIME_STATUS["_channel_results"])
            jobs[channel_id] = {"pass_index": _RUNTIME_STATUS["_channel_passes"].get(channel_id, 0) + 1}
        jobs[channel_id].update(changes)
        for key in (
            "repaired", "failed", "processing_warning_count", "captions_repaired",
            "captions_failed", "caption_quota_message",
        ):
            if key in changes:
                _RUNTIME_STATUS[key] = changes[key]


def _finish_channel_runtime_status(cycle_id: int, channel_id: str, result: dict) -> None:
    with _RUNTIME_STATUS_LOCK:
        if _RUNTIME_STATUS.get("cycle_id") == cycle_id:
            _RUNTIME_STATUS["_channel_jobs"].pop(channel_id, None)
            pass_count = _RUNTIME_STATUS["_channel_passes"].get(channel_id, 0) + 1
            _RUNTIME_STATUS["_channel_passes"][channel_id] = pass_count
            result["pass_count"] = pass_count
            _RUNTIME_STATUS["_channel_results"][channel_id] = dict(result)
            _RUNTIME_STATUS["completed_channel_count"] = len(_RUNTIME_STATUS["_channel_results"])
            _RUNTIME_STATUS["completed_pass_count"] += 1


def _with_upload_progress(snapshot: dict) -> dict:
    """Snapshot a progress mapping which may be updated by an upload thread."""
    upload = snapshot.pop("_upload_progress", None)
    upload = upload if isinstance(upload, dict) else {}
    try:
        sent = max(0, int(upload.get("sent") or 0))
    except (TypeError, ValueError):
        sent = 0
    try:
        total = max(0, int(upload.get("total") or 0))
    except (TypeError, ValueError):
        total = 0
    try:
        confirmed = max(0, min(total, int(upload.get("confirmed") or 0)))
    except (TypeError, ValueError):
        confirmed = 0
    snapshot["upload_sent"] = sent
    snapshot["upload_total"] = total
    snapshot["upload_confirmed"] = confirmed
    snapshot["upload_status"] = str(upload.get("status") or "")
    snapshot["upload_studio_state"] = str(upload.get("studio_state") or "")
    snapshot["upload_track_id"] = str(upload.get("track_id") or "")
    snapshot["upload_track_status"] = str(upload.get("track_status") or "")
    snapshot["upload_studio_checked_at"] = upload.get("studio_checked_at") or 0
    snapshot["upload_fraction"] = min(1.0, sent / total) if total else 0.0
    output_path = snapshot.pop("_preparation_output_path", None)
    snapshot["preparation_elapsed_seconds"] = 0
    snapshot["preparation_bytes"] = 0
    if snapshot.get("phase") == "preparing":
        try:
            started_at = float(snapshot.get("preparation_started_at") or time.time())
            snapshot["preparation_elapsed_seconds"] = max(0, int(time.time() - started_at))
        except (ValueError, TypeError):
            pass
        if output_path:
            try:
                snapshot["preparation_bytes"] = Path(output_path).stat().st_size
            except OSError:
                pass
    return snapshot


def get_audio_recovery_runtime_status() -> dict:
    """Return UI-safe live scan/upload progress for the global drawer."""
    with _RUNTIME_STATUS_LOCK:
        snapshot = dict(_RUNTIME_STATUS)
        snapshot.pop("_channel_passes", None)
        jobs = [dict(job) for job in snapshot.pop("_channel_jobs", {}).values()]
        results = snapshot.pop("_channel_results", {})
        snapshot["channel_results"] = [dict(result) for result in results.values()]
    snapshot["channels"] = [_with_upload_progress(job) for job in jobs]
    snapshot["active_channel_count"] = len(jobs)
    if jobs:
        snapshot.pop("_upload_progress", None)
        priority = {"uploading": 3, "preparing": 2, "captioning": 1}
        focus = max(snapshot["channels"], key=lambda job: priority.get(job.get("phase"), 0))
        snapshot.update({
            key: value for key, value in focus.items()
            if key not in {"repaired", "failed", "captions_repaired", "captions_failed",
                           "processing_warning_count", "caption_quota_message", "channel_total"}
        })
        return snapshot
    return _with_upload_progress(snapshot)


def get_audio_mutation_guard(channel_id: str, video_id: str | None = None) -> AudioMutationGuard | VideoAudioMutationGuard:
    clean_channel_id = str(channel_id or "").strip()
    if not clean_channel_id:
        raise ValueError("channel_id is required for an audio mutation guard")
    with _AUDIO_MUTATION_GUARDS_LOCK:
        guard = _AUDIO_MUTATION_GUARDS.get(clean_channel_id)
        if guard is None:
            guard = AudioMutationGuard(clean_channel_id)
            _AUDIO_MUTATION_GUARDS[clean_channel_id] = guard
        if video_id is None:
            return guard
        clean_video_id = str(video_id or "").strip()
        if not clean_video_id:
            raise ValueError("video_id is required for a video mutation guard")
        return guard.for_video(clean_video_id)


def _is_public_video_privacy(value: object) -> bool:
    return str(value or "").strip().upper() in PUBLIC_VIDEO_PRIVACY_VALUES


def _is_currently_public_video(video: object) -> bool:
    if not _is_public_video_privacy(getattr(video, "privacy", "")):
        return False
    if _status_indicates_draft(getattr(video, "draft_status", "")):
        return False
    if _status_indicates_draft(getattr(video, "video_status", "")):
        return False
    # Studio may expose scheduled releases via scheduled_publishing_details,
    # scheduled_creator_visibility (scheduledPublishings), or visibility.
    # Any active schedule means the video is still waiting for its release time.
    if has_schedule_info(video):
        return False
    return True


def _is_currently_scheduled_video(video: object) -> bool:
    if _status_indicates_draft(getattr(video, "draft_status", "")):
        return False
    if _status_indicates_draft(getattr(video, "video_status", "")):
        return False
    return has_schedule_info(video)


def _video_matches_recovery_scope(video: object, video_scan_scope: str) -> bool:
    scope = _normalize_recovery_video_scope(video_scan_scope)
    if scope == RECOVERY_VIDEO_SCOPE_PUBLIC:
        return _is_currently_public_video(video)
    if scope == RECOVERY_VIDEO_SCOPE_SCHEDULED:
        return _is_currently_scheduled_video(video)
    return _is_currently_public_video(video) or _is_currently_scheduled_video(video)


def _get_registered_video_scan_statuses(
    channel_id: str,
    video_ids: Iterable[str],
    *,
    video_scan_scope: str = RECOVERY_VIDEO_SCOPE_PUBLIC,
) -> tuple[dict[str, bool], set[str]]:
    """Resolve whether registered IDs match the selected video scope.

    Returns ``(matches_by_video_id, unresolved_video_ids)``. Draft rows
    are not consistently returned by Studio's unfiltered listing; unresolved
    IDs are therefore deferred just like videos outside the scope and remain
    registered for a later cycle.
    """
    requested = list(
        dict.fromkeys(str(video_id or "").strip() for video_id in video_ids)
    )
    requested = [video_id for video_id in requested if video_id]
    remaining = set(requested)
    matches_by_video_id: dict[str, bool] = {}
    seen_page_tokens: set[str] = set()
    page_token: str | None = None

    while remaining:
        videos, next_page_token = list_videos_module.list_all_videos(
            channel_id,
            limit=50,
            page_token=page_token,
        )
        titles = {}
        published_times = {}
        view_counts = {}
        for video in videos:
            video_id = str(getattr(video, "id", "") or "").strip()
            if not video_id:
                continue
            title = getattr(video, "title", "")
            if isinstance(title, str) and title.strip():
                titles[video_id] = title.strip()
            if _is_currently_public_video(video):
                published_ts = _timestamp(getattr(video, "time_published_seconds", None))
                if published_ts is not None:
                    published_times[video_id] = published_ts
            view_count = extract_video_view_count_optional(video)
            if view_count is not None:
                view_counts[video_id] = view_count
            if video_id not in remaining:
                continue
            matches_by_video_id[video_id] = _video_matches_recovery_scope(
                video, video_scan_scope
            )
            remaining.discard(video_id)

        if titles or published_times or view_counts:
            _sync_registry_video_metadata(
                channel_id,
                titles=titles,
                published_times=published_times,
                view_counts=view_counts,
            )

        if not next_page_token or not remaining:
            break
        clean_page_token = str(next_page_token)
        if clean_page_token in seen_page_tokens:
            raise RuntimeError(
                "YouTube returned a repeated page token while checking "
                "auto-recovery video visibility"
            )
        seen_page_tokens.add(clean_page_token)
        page_token = clean_page_token

    return matches_by_video_id, remaining


def _sync_registry_video_metadata(
    channel_id: str,
    *,
    titles: dict[str, str] | None = None,
    published_times: dict[str, float] | None = None,
    view_counts: dict[str, int] | None = None,
    now: float | None = None,
) -> None:
    """Persist titles, public timestamps, and view counts from visibility scans."""
    current_time = float(now if now is not None else time.time())
    with _STATE_LOCK:
        state = _load_state()
        changed = sync_registry_metadata(state, current_time)
        raw_metadata = state.get("registry_metadata")
        metadata = raw_metadata.get(channel_id, {}) if isinstance(raw_metadata, dict) else {}
        if not isinstance(metadata, dict):
            metadata = {}
        for video_id, title in (titles or {}).items():
            if video_id in metadata and metadata[video_id].get("title") != title:
                metadata[video_id]["title"] = title
                changed = True
        published_updated = False
        for video_id, published_ts in (published_times or {}).items():
            if video_id in metadata and _timestamp(metadata[video_id].get("published_at")) is None:
                valid_published = _timestamp(published_ts)
                if valid_published is not None:
                    metadata[video_id]["published_at"] = valid_published
                    changed = True
                    published_updated = True
        for video_id, view_count in (view_counts or {}).items():
            if video_id in metadata and view_count is not None:
                normalized_views = max(0, int(view_count))
                if metadata[video_id].get("view_count") != normalized_views:
                    metadata[video_id]["view_count"] = normalized_views
                    changed = True
        if published_updated and sync_registry_metadata(state, current_time):
            changed = True
        if changed:
            state_manager.save_state(RECOVERY_STATE_NAME, state)


def _cache_registry_titles(channel_id: str, titles: dict[str, str]) -> None:
    """Remember names from the visibility scan without extra network requests."""
    _sync_registry_video_metadata(channel_id, titles=titles)


def _sync_channel_expirations(channel_id: str, now: float) -> set[str]:
    """Ensure persisted expiry state matches each video's publication window."""
    with _STATE_LOCK:
        state = _load_state()
        if sync_registry_metadata(state, now):
            state_manager.save_state(RECOVERY_STATE_NAME, state)
        entries = (state.get("entries") or {}).get(channel_id) or {}
        if not isinstance(entries, dict):
            return set()
        return {
            video_id for video_id in entries
            if registry_expired(state, channel_id, video_id, now)
        }


def _default_state() -> dict:
    return {
        "enabled": True,
        "audio_content_types": list(AUDIO_CONTENT_TYPES),
        # Existing installations intentionally migrate to the product default:
        # every channel which already has entries in the persistent registry.
        "scan_mode": RECOVERY_SCAN_MODE_ALL,
        "video_scan_scope": RECOVERY_VIDEO_SCOPE_PUBLIC,
        "concurrency_mode": DEFAULT_RECOVERY_CONCURRENCY_MODE,
        "selected_channel_ids": [],
        "disabled_channel_ids": [],
        "disabled_video_ids": {},
        "removed_video_ids": {},
        "interval_seconds": DEFAULT_RECOVERY_INTERVAL_SECONDS,
        "retry_cooldown_seconds": DEFAULT_RECOVERY_RETRY_COOLDOWN_SECONDS,
        "initial_grace_seconds": DEFAULT_INITIAL_RECOVERY_GRACE_SECONDS,
        "stale_processing_seconds": DEFAULT_STALE_PROCESSING_SECONDS,
        "entries": {},
        "channel_refresh_alerts": {},
        "last_scheduled_slot": "",
        "last_scheduled_run_at": None,
        "last_cycle_at": None,
        "last_cycle_result": {},
    }


def _load_state() -> dict:
    raw = state_manager.load_state(RECOVERY_STATE_NAME) or {}
    state = _default_state()
    if isinstance(raw, dict):
        state.update(raw)
    state.pop("scan_start_date", None)
    state.pop("scan_date_type", None)
    state["audio_content_types"] = list(enabled_audio_types(state))
    if not isinstance(state.get("entries"), dict):
        state["entries"] = {}
    state["scan_mode"] = _normalize_recovery_scan_mode(state.get("scan_mode"))
    state["video_scan_scope"] = _normalize_recovery_video_scope(
        state.get("video_scan_scope")
    )
    state["concurrency_mode"] = _normalize_recovery_concurrency_mode(
        state.get("concurrency_mode")
    )
    state["selected_channel_ids"] = _normalize_channel_ids(
        state.get("selected_channel_ids")
    )
    state["disabled_channel_ids"] = _normalize_channel_ids(
        state.get("disabled_channel_ids")
    )
    state["disabled_video_ids"] = _normalize_video_ids_by_channel(
        state.get("disabled_video_ids")
    )
    state["removed_video_ids"] = _normalize_video_ids_by_channel(
        state.get("removed_video_ids")
    )
    if not isinstance(state.get("channel_refresh_alerts"), dict):
        state["channel_refresh_alerts"] = {}
    else:
        # Discard alerts created by the short-lived implementation which
        # required a refresh before every scheduled cycle.  Refresh is now
        # required only after YouTube actually rejects the reauth proof flow.
        state["channel_refresh_alerts"] = {
            str(channel_id): alert
            for channel_id, alert in state["channel_refresh_alerts"].items()
            if isinstance(alert, dict)
            and alert.get("reason") == REAUTH_ALERT_REASON
        }
    # Remove legacy delays for both scanning and audio repair. Every cycle
    # decides from fresh YouTube status, including just-registered tracks.
    state["interval_seconds"] = DEFAULT_RECOVERY_INTERVAL_SECONDS
    state["retry_cooldown_seconds"] = DEFAULT_RECOVERY_RETRY_COOLDOWN_SECONDS
    state["initial_grace_seconds"] = DEFAULT_INITIAL_RECOVERY_GRACE_SECONDS
    state["stale_processing_seconds"] = DEFAULT_STALE_PROCESSING_SECONDS
    state["last_scheduled_slot"] = str(state.get("last_scheduled_slot") or "").strip()
    if sync_registry_metadata(state, time.time()):
        if not state_manager.save_state(RECOVERY_STATE_NAME, state):
            logger.error("Could not persist registry enrollment dates")
    return state


def _normalize_recovery_scan_mode(value: object) -> str:
    mode = str(value or "").strip().casefold()
    if mode not in RECOVERY_SCAN_MODES:
        return RECOVERY_SCAN_MODE_ALL
    return mode


def _normalize_recovery_video_scope(value: object) -> str:
    scope = str(value or "").strip().casefold()
    return scope if scope in RECOVERY_VIDEO_SCOPE_LABELS else RECOVERY_VIDEO_SCOPE_PUBLIC


def _normalize_recovery_concurrency_mode(value: object) -> str:
    mode = str(value or "").strip().casefold()
    if mode not in RECOVERY_CONCURRENCY_MODES:
        return DEFAULT_RECOVERY_CONCURRENCY_MODE
    return mode


def _normalize_channel_ids(channel_ids: object) -> list[str]:
    if isinstance(channel_ids, str):
        values = [channel_ids]
    elif isinstance(channel_ids, Iterable):
        values = channel_ids
    else:
        values = []
    return list(
        dict.fromkeys(
            clean_id
            for channel_id in values
            if (clean_id := str(channel_id or "").strip())
        )
    )


def _scan_preferences_from_state(state: dict) -> dict:
    return {
        "scan_mode": _normalize_recovery_scan_mode(state.get("scan_mode")),
        "video_scan_scope": _normalize_recovery_video_scope(state.get("video_scan_scope")),
        "concurrency_mode": _normalize_recovery_concurrency_mode(state.get("concurrency_mode")),
        "selected_channel_ids": _normalize_channel_ids(
            state.get("selected_channel_ids")
        ),
    }


def _normalize_video_ids_by_channel(value: object) -> dict[str, list[str]]:
    if not isinstance(value, Mapping):
        return {}
    result = {}
    for channel_id, video_ids in value.items():
        clean_channel = str(channel_id or "").strip()
        clean_videos = _normalize_channel_ids(video_ids)
        if clean_channel and clean_videos:
            result[clean_channel] = clean_videos
    return result


def _channel_is_in_recovery_scope(state: dict, channel_id: str) -> bool:
    clean_channel_id = str(channel_id or "").strip()
    if not clean_channel_id or clean_channel_id in _normalize_channel_ids(
        state.get("disabled_channel_ids")
    ):
        return False
    preferences = _scan_preferences_from_state(state)
    if preferences["scan_mode"] == RECOVERY_SCAN_MODE_ALL:
        return True
    return clean_channel_id in set(
        preferences["selected_channel_ids"]
    )


def _video_is_in_recovery_scope(state: dict, channel_id: str, video_id: str) -> bool:
    clean_channel = str(channel_id or "").strip()
    clean_video = str(video_id or "").strip()
    disabled = _normalize_video_ids_by_channel(state.get("disabled_video_ids"))
    entries = (state.get("entries") or {}).get(clean_channel, {})
    return (
        bool(clean_video)
        and isinstance(entries, dict)
        and isinstance(entries.get(clean_video), dict)
        and _channel_is_in_recovery_scope(state, clean_channel)
        and clean_video not in disabled.get(clean_channel, [])
        and not registry_expired(state, clean_channel, clean_video, time.time())
    )


def register_audio_recovery(
    *,
    channel_id: str,
    video_id: str,
    audio_path: str,
    languages: Iterable[str],
    repeat_times: int,
    extra_minutes: float,
    registered_at: float | None = None,
    published_at: float | None = None,
    merge_languages: bool = False,
) -> bool:
    """Persist one successfully matched/uploaded video for later recovery."""
    clean_channel = str(channel_id or "").strip()
    clean_video = str(video_id or "").strip()
    clean_path = str(audio_path or "").strip()
    clean_languages = list(
        dict.fromkeys(
            str(language or "").strip()
            for language in languages
            if str(language or "").strip()
        )
    )
    if not clean_channel or not clean_video or not clean_path or not clean_languages:
        return False

    with _STATE_LOCK:
        state = _load_state()
        channels = state.setdefault("entries", {})
        videos = channels.setdefault(clean_channel, {})
        previous = videos.get(clean_video)
        same_audio_configuration = False
        attempts = previous.get("attempts", {}) if isinstance(previous, dict) else {}
        if isinstance(previous, dict):
            same_audio_configuration = (
                str(previous.get("audio_path") or "") == clean_path
                and int(previous.get("repeat_times") or 1) == max(1, int(repeat_times))
                and float(previous.get("extra_minutes") or 0)
                == max(0.0, float(extra_minutes))
            )
            if merge_languages and same_audio_configuration:
                clean_languages = list(
                    dict.fromkeys(
                        [
                            str(language or "").strip()
                            for language in previous.get("languages") or []
                            if str(language or "").strip()
                        ]
                        + clean_languages
                    )
                )
            languages_changed = (
                list(previous.get("languages") or []) != clean_languages
            )
            if not same_audio_configuration or (
                languages_changed and not merge_languages
            ):
                attempts = {}
        updated_entry = {
            "audio_path": clean_path,
            "languages": clean_languages,
            "repeat_times": max(1, int(repeat_times)),
            "extra_minutes": max(0.0, float(extra_minutes)),
            "registered_at": (
                time.time() if registered_at is None else float(registered_at)
            ),
            "attempts": attempts if isinstance(attempts, dict) else {},
        }
        valid_published = _timestamp(published_at) if published_at is not None else None
        if valid_published is not None:
            updated_entry["published_at"] = valid_published
        elif (
            same_audio_configuration
            and isinstance(previous, dict)
            and _timestamp(previous.get("published_at")) is not None
        ):
            updated_entry["published_at"] = _timestamp(previous.get("published_at"))
        # Re-registering audio must not discard a caption track which is still
        # waiting for YouTube to settle into ``serving`` or ``failed``.
        if isinstance(previous, dict) and isinstance(
            previous.get("caption_monitor"), dict
        ):
            updated_entry["caption_monitor"] = dict(
                previous["caption_monitor"]
            )
        if (
            same_audio_configuration
            and isinstance(previous, dict)
            and isinstance(previous.get("processing_observations"), dict)
        ):
            # Keep the first-seen timestamp across page reloads and tool
            # restarts. A different source/configuration starts a fresh clock.
            updated_entry["processing_observations"] = dict(
                previous["processing_observations"]
            )
        if same_audio_configuration and isinstance(previous, dict):
            for field in ("description_completed_languages", "description_completed_at",
                          "description_next_check_at", "description_attempts",
                          "description_processing_observations", "dubbed_completed_languages",
                          "dubbed_completed_at", "dubbed_next_check_at", "dubbed_attempts",
                          "dubbed_processing_observations", "dubbed_prepared_for_description"):
                if field in previous:
                    updated_entry[field] = previous[field]
            # Newly registered languages must be considered on the next pass.
            if any(language.casefold() not in {str(old).casefold() for old in previous.get("languages") or []}
                   for language in clean_languages):
                updated_entry.pop("description_next_check_at", None)
            if not description_entry_complete(updated_entry):
                updated_entry.pop("description_completed_at", None)
            if any(language.casefold() not in {str(done).casefold() for done in updated_entry.get("dubbed_completed_languages") or []}
                   for language in clean_languages):
                updated_entry.pop("dubbed_next_check_at", None)
                updated_entry.pop("dubbed_completed_at", None)
        videos[clean_video] = updated_entry
        # Enrollment is a fixed window; re-registering or repairing cannot renew it.
        sync_registry_metadata(state, time.time())
        # A new manual submission can enroll a previously removed video again.
        removed = _normalize_video_ids_by_channel(state.get("removed_video_ids"))
        remaining = [video for video in removed.get(clean_channel, []) if video != clean_video]
        if remaining:
            removed[clean_channel] = remaining
        else:
            removed.pop(clean_channel, None)
        state["removed_video_ids"] = removed
        saved = state_manager.save_state(RECOVERY_STATE_NAME, state)
    if saved:
        logger.info(
            "Audio auto-recovery registered: channel={} video={} languages={}",
            clean_channel,
            clean_video,
            ",".join(clean_languages),
        )
    return saved


def invalidate_description_completion(channel_id: str, video_id: str, languages: Iterable[str]) -> bool:
    """Reopen only descriptions a manual task has found failed after completion."""
    pending = {str(language).casefold() for language in languages}
    with _STATE_LOCK:
        state = _load_state()
        entry = (state.get("entries") or {}).get(channel_id, {}).get(video_id)
        if not isinstance(entry, dict):
            return True
        entry["description_completed_languages"] = [
            language for language in entry.get("description_completed_languages") or []
            if str(language).casefold() not in pending
        ]
        entry.pop("description_completed_at", None)
        entry.pop("description_next_check_at", None)
        entry["dubbed_prepared_for_description"] = [
            language for language in entry.get("dubbed_prepared_for_description") or []
            if str(language).casefold() not in pending
        ]
        for language in pending:
            entry.get("description_processing_observations", {}).pop(language, None)
        return state_manager.save_state(RECOVERY_STATE_NAME, state)


def register_caption_monitor(
    *,
    channel_id: str,
    video_id: str,
    source_srt_path: str,
    source_language: str,
    languages: Iterable[str],
    now: float | None = None,
) -> bool:
    """Monitor only submitted caption tracks until YouTube marks them serving."""
    clean_channel = str(channel_id or "").strip()
    clean_video = str(video_id or "").strip()
    clean_languages = list(
        dict.fromkeys(
            str(language or "").strip()
            for language in languages
            if str(language or "").strip()
        )
    )
    if not clean_channel or not clean_video:
        return False
    timestamp = time.time() if now is None else float(now)
    with _STATE_LOCK:
        state = _load_state()
        entry = (
            state.get("entries", {})
            .get(clean_channel, {})
            .get(clean_video)
        )
        if not isinstance(entry, dict):
            return False
        if clean_languages:
            entry["caption_monitor"] = {
                "source_srt_path": str(source_srt_path or "").strip(),
                "source_language": str(source_language or "").strip(),
                "languages": clean_languages,
                "next_check_at": timestamp + CAPTION_REPAIR_VERIFY_SECONDS,
                "last_error": "",
            }
        else:
            entry.pop("caption_monitor", None)
        return state_manager.save_state(RECOVERY_STATE_NAME, state)


def import_add_audio_flow_recovery_state() -> int:
    """Enroll completed legacy Add Audio Flow items in automatic recovery.

    Older Add Audio Flow runs persisted their video/music/language results but
    did not register them with ``audio_recovery``.  Import the latest persisted
    flow snapshot once at application startup.  Existing recovery mappings are
    never overwritten because they may contain a newer manual configuration.
    """
    flow_state = state_manager.load_state("add_audio_flow") or {}
    if not isinstance(flow_state, dict):
        return 0

    channel_id = str(flow_state.get("selected_channel") or "").strip()
    statuses = flow_state.get("statuses") or {}
    if not channel_id or not isinstance(statuses, dict):
        return 0

    with _STATE_LOCK:
        recovery_state = _load_state()
        existing_videos = (
            recovery_state.get("entries", {}).get(channel_id, {}) or {}
        )
        existing_video_ids = set(existing_videos)
        removed_video_ids = set(
            _normalize_video_ids_by_channel(recovery_state.get("removed_video_ids"))
            .get(channel_id, [])
        )

    imported = 0
    for item in statuses.values():
        if not isinstance(item, dict):
            continue
        video_id = str(item.get("video_id") or "").strip()
        audio_path = str(item.get("music_path") or "").strip()
        if (
            not video_id or not audio_path
            or video_id in existing_video_ids
            or video_id in removed_video_ids
        ):
            continue

        language_results = item.get("audio_language_results") or {}
        if not isinstance(language_results, dict):
            continue
        languages = [
            str(language).strip()
            for language, result in language_results.items()
            if str(language).strip()
            and isinstance(result, dict)
            and result.get("status") in ("successful", "already_added")
        ]
        if not languages:
            continue

        if register_audio_recovery(
            channel_id=channel_id,
            video_id=video_id,
            audio_path=audio_path,
            languages=languages,
            repeat_times=1,
            extra_minutes=0,
            # These are already-completed legacy uploads, so make them eligible
            # for the first startup scan instead of applying a new 15m grace.
            registered_at=0,
        ):
            imported += 1
            existing_video_ids.add(video_id)

    if imported:
        logger.info(
            "Imported {} Add Audio Flow video(s) into audio auto-recovery.",
            imported,
        )
    return imported


def clear_audio_recovery_registry() -> bool:
    """Forget every automatic recovery mapping for the add-audio page."""
    global _RECOVERY_CLEAR_GENERATION
    with _STATE_LOCK:
        # A running cycle holds a snapshot of the old registry. Invalidate it
        # so clearing data also stops any remaining automatic recovery work.
        _RECOVERY_CLEAR_GENERATION += 1
        state = _load_state()
        state["entries"] = {}
        state["registry_metadata"] = {}
        state["channel_refresh_alerts"] = {}
        state["last_cycle_at"] = None
        state["last_cycle_result"] = {}
        return state_manager.save_state(RECOVERY_STATE_NAME, state)


def _recovery_was_cleared(generation: int) -> bool:
    with _STATE_LOCK:
        return generation != _RECOVERY_CLEAR_GENERATION


def get_audio_recovery_state() -> dict:
    """Expose a snapshot for diagnostics and tests."""
    with _STATE_LOCK:
        return _load_state()


def is_audio_recovery_enabled() -> bool:
    """Read the global switch independently of individual channel opt-outs."""
    with _STATE_LOCK:
        return bool(_load_state().get("enabled", True))


def set_audio_recovery_enabled(enabled: bool) -> bool:
    """Persist the master switch while keeping all registry entries and scopes."""
    with _STATE_LOCK:
        state = _load_state()
        state["enabled"] = bool(enabled)
        saved = state_manager.save_state(RECOVERY_STATE_NAME, state)
        if saved:
            with _RUNTIME_STATUS_LOCK:
                _RUNTIME_STATUS["enabled"] = bool(enabled)
        return saved


def set_audio_recovery_audio_types(audio_content_types: Iterable[str]) -> bool:
    """Persist independent switches without enabling the master switch."""
    selected = list(audio_content_types)
    if any(kind not in AUDIO_CONTENT_TYPES for kind in selected):
        raise ValueError("Unsupported audio content type")
    with _STATE_LOCK:
        state = _load_state()
        state["audio_content_types"] = [kind for kind in AUDIO_CONTENT_TYPES if kind in selected]
        return state_manager.save_state(RECOVERY_STATE_NAME, state)


def get_audio_recovery_registry_items() -> tuple[list[dict], list[dict]]:
    """List registered channels and videos with their effective scan status."""
    state = get_audio_recovery_state()
    audio_types = enabled_audio_types(state)
    channels = []
    videos = []
    disabled_videos = _normalize_video_ids_by_channel(state.get("disabled_video_ids"))
    now = time.time()
    for channel_id, entries in sorted((state.get("entries") or {}).items()):
        if not isinstance(entries, dict):
            continue
        channel_enabled = _channel_is_in_recovery_scope(state, channel_id)
        excluded = set(disabled_videos.get(channel_id, []))
        channel_videos = []
        latest_public_id = latest_public_registry_video_id(state, channel_id, entries)
        for video_id in prioritized_registry_video_ids(state, channel_id, entries):
            entry = entries[video_id]
            if not isinstance(entry, dict):
                continue
            expired = registry_expired(state, channel_id, video_id, now)
            video_enabled = video_id not in excluded and not expired
            added_at = registry_added_at(state, channel_id, video_id)
            published_at = registry_published_at(state, channel_id, video_id)
            view_count = registry_view_count(state, channel_id, video_id)
            trackers_by_type = {
                kind: entry.get(track_state_prefix(kind) + "_processing_observations")
                for kind in audio_types
            }
            processing_warnings = [
                {
                    "language": tracker.get("language") or language,
                    "audio_content_type": kind,
                    "reason": tracker["warning_reason"],
                    "track_ids": list(tracker.get("track_ids") or []),
                    "first_seen_at": tracker.get("first_seen_at"),
                    "last_seen_at": tracker.get("last_seen_at"),
                    "warned_at": tracker.get("warned_at"),
                }
                for kind in audio_types
                for language, tracker in (trackers_by_type[kind] if isinstance(trackers_by_type[kind], dict) else {}).items()
                if isinstance(tracker, dict)
                and tracker.get("warning_reason") == PROCESSING_WARNING_REASON
            ]
            channel_videos.append({
                "channel_id": channel_id,
                "video_id": video_id,
                "title": state["registry_metadata"][channel_id][video_id].get("title") or registry_title(entry),
                "added_at": added_at,
                "published_at": published_at,
                "view_count": view_count,
                "is_latest_public": video_id == latest_public_id,
                "age_days": max(0, int((now - published_at) / DAY_SECONDS)) if published_at else None,
                "expired": expired,
                "date_estimated": bool(state["registry_metadata"][channel_id][video_id].get("date_estimated")),
                "languages": list(entry.get("languages") or []),
                "description_complete": description_entry_complete(entry),
                "audio_complete": registry_entry_complete(entry, audio_types),
                "dubbed_complete": audio_entry_complete(entry, "dubbed"),
                "dubbed_completed_count": sum(
                    language.casefold() in {str(done).casefold() for done in entry.get("dubbed_completed_languages") or []}
                    for language in description_languages(entry)
                ),
                "dubbed_last_error": next((str(attempt.get("message") or "")
                    for attempt in (entry.get("dubbed_attempts") or {}).values()
                    if isinstance(attempt, dict) and attempt.get("succeeded") is False), ""),
                "description_completed_count": sum(
                    language.casefold() in {str(done).casefold() for done in entry.get("description_completed_languages") or []}
                    for language in description_languages(entry)
                ),
                "description_total": len(description_languages(entry)),
                "audio_path": str(entry.get("audio_path") or ""),
                "description_last_error": next((str(attempt.get("message") or "")
                    for attempt in (entry.get("description_attempts") or {}).values()
                    if isinstance(attempt, dict) and attempt.get("succeeded") is False), ""),
                "processing_warnings": processing_warnings,
                "enabled": (
                    bool(state.get("enabled", True)) and channel_enabled and video_enabled
                ),
                "channel_enabled": channel_enabled,
                "video_enabled": video_enabled,
            })
        videos.extend(channel_videos)
        channels.append({
            "channel_id": channel_id,
            "enabled": bool(state.get("enabled", True)) and channel_enabled,
            "video_count": len(channel_videos),
            "active_video_count": sum(video["enabled"] and not video["audio_complete"] and bool(audio_types) for video in channel_videos),
            "completed_video_count": sum(video["audio_complete"] for video in channel_videos),
            "processing_warning_count": sum(len(video["processing_warnings"]) for video in channel_videos),
        })
    videos.sort(
        key=lambda row: (
            1 if row.get("is_latest_public") else 0,
            row.get("view_count", 0),
            row.get("published_at") or row["added_at"] or 0,
        ),
        reverse=True,
    )
    return channels, videos


def get_audio_recovery_scan_preferences() -> dict:
    """Return the persisted channel and video scopes for automatic recovery."""
    with _STATE_LOCK:
        return _scan_preferences_from_state(_load_state())


def set_audio_recovery_scan_preferences(
    *,
    scan_mode: str | None = None,
    selected_channel_ids: Iterable[str] | None = None,
    video_scan_scope: str | None = None,
    concurrency_mode: str | None = None,
) -> bool:
    """Persist the scan mode without changing registry entries or history.

    ``selected_channel_ids`` is deliberately preserved when switching to the
    all-channels mode, allowing the previous custom list to be restored later.
    """
    with _STATE_LOCK:
        state = _load_state()
        if scan_mode is not None:
            state["scan_mode"] = _normalize_recovery_scan_mode(scan_mode)
        if video_scan_scope is not None:
            state["video_scan_scope"] = _normalize_recovery_video_scope(video_scan_scope)
        if concurrency_mode is not None:
            state["concurrency_mode"] = _normalize_recovery_concurrency_mode(
                concurrency_mode
            )
        if selected_channel_ids is not None:
            state["selected_channel_ids"] = _normalize_channel_ids(
                selected_channel_ids
            )
        return state_manager.save_state(RECOVERY_STATE_NAME, state)


def is_audio_recovery_channel_enabled(channel_id: str) -> bool:
    """Check the latest scope so a deselection takes effect between tracks."""
    clean_channel_id = str(channel_id or "").strip()
    if not clean_channel_id:
        return False
    with _STATE_LOCK:
        state = _load_state()
        return bool(state.get("enabled", True)) and _channel_is_in_recovery_scope(state, clean_channel_id)


def is_audio_recovery_video_enabled(channel_id: str, video_id: str) -> bool:
    """Check live opt-outs before scheduling another video or language."""
    with _STATE_LOCK:
        state = _load_state()
        return bool(state.get("enabled", True)) and _video_is_in_recovery_scope(
            state, channel_id, video_id,
        )


def _enabled_recovery_video_ids(
    channel_id: str, video_ids: Iterable[str], *, now: float | None = None,
) -> list[str]:
    """Filter a batch with one state read, even for large channel registries."""
    check_now = float(now if now is not None else time.time())
    with _STATE_LOCK:
        state = _load_state()
        if not state.get("enabled", True) or not _channel_is_in_recovery_scope(state, channel_id):
            return []
        disabled = _normalize_video_ids_by_channel(state.get("disabled_video_ids"))
        excluded = set(disabled.get(channel_id, []))
        entries = (state.get("entries") or {}).get(channel_id, {})
        if not isinstance(entries, dict):
            return []
        return [
            video_id for video_id in video_ids
            if video_id not in excluded and isinstance(entries.get(video_id), dict)
            and not registry_expired(state, channel_id, video_id, check_now)
        ]


def set_audio_recovery_items_enabled(
    *,
    enabled: bool,
    channel_ids: Iterable[str] = (),
    video_ids_by_channel: Mapping[str, Iterable[str]] | None = None,
) -> bool:
    """Persist bulk opt-outs, keeping registered files, tracks and history intact.

    Channel opt-outs apply even in all-channels mode. Video opt-outs belong to
    their channel and survive re-registration. Enabling a video leaves its
    parent's scan scope unchanged.
    """
    clean_channels = _normalize_channel_ids(channel_ids)
    clean_videos = _normalize_video_ids_by_channel(video_ids_by_channel)
    if not clean_channels and not clean_videos:
        return False
    with _STATE_LOCK:
        state = _load_state()
        if enabled and any(registry_expired(state, channel, video, time.time())
                for channel, video_ids in clean_videos.items() for video in video_ids):
            return False
        disabled_channels = set(state.get("disabled_channel_ids") or [])
        selected_channels = set(state.get("selected_channel_ids") or [])
        if enabled:
            disabled_channels.difference_update(clean_channels)
            if state["scan_mode"] == RECOVERY_SCAN_MODE_SELECTED:
                selected_channels.update(clean_channels)
                state["selected_channel_ids"] = sorted(selected_channels)
        else:
            disabled_channels.update(clean_channels)
        state["disabled_channel_ids"] = sorted(disabled_channels)
        disabled_videos = _normalize_video_ids_by_channel(
            state.get("disabled_video_ids")
        )
        for channel_id, video_ids in clean_videos.items():
            excluded = set(disabled_videos.get(channel_id, []))
            if enabled:
                excluded.difference_update(video_ids)
            else:
                excluded.update(video_ids)
            if excluded:
                disabled_videos[channel_id] = sorted(excluded)
            else:
                disabled_videos.pop(channel_id, None)
        state["disabled_video_ids"] = disabled_videos
        return state_manager.save_state(RECOVERY_STATE_NAME, state)


def remove_audio_recovery_items(
    *,
    channel_ids: Iterable[str] = (),
    video_ids_by_channel: Mapping[str, Iterable[str]] | None = None,
) -> bool:
    """Remove selected registry entries and stop scheduling their recovery.

    Remember removed video IDs so the legacy startup import cannot resurrect
    them. Other registry entries and manual-page history remain intact.
    """
    clean_channels = set(_normalize_channel_ids(channel_ids))
    clean_videos = _normalize_video_ids_by_channel(video_ids_by_channel)
    if not clean_channels and not clean_videos:
        return False
    with _STATE_LOCK:
        state = _load_state()
        entries = state["entries"]
        removed = _normalize_video_ids_by_channel(state.get("removed_video_ids"))
        disabled_videos = _normalize_video_ids_by_channel(state.get("disabled_video_ids"))
        empty_channels = set()

        for channel_id in clean_channels:
            channel_entries = entries.pop(channel_id, {})
            if isinstance(channel_entries, dict):
                removed[channel_id] = sorted(
                    set(removed.get(channel_id, [])) | set(channel_entries)
                )
            disabled_videos.pop(channel_id, None)
            empty_channels.add(channel_id)

        for channel_id, video_ids in clean_videos.items():
            channel_entries = entries.get(channel_id)
            if isinstance(channel_entries, dict):
                for video_id in video_ids:
                    channel_entries.pop(video_id, None)
                if not channel_entries:
                    entries.pop(channel_id, None)
                    empty_channels.add(channel_id)
            removed[channel_id] = sorted(
                set(removed.get(channel_id, [])) | set(video_ids)
            )
            excluded = set(disabled_videos.get(channel_id, [])) - set(video_ids)
            if excluded:
                disabled_videos[channel_id] = sorted(excluded)
            else:
                disabled_videos.pop(channel_id, None)

        state["disabled_channel_ids"] = [
            channel_id for channel_id in state.get("disabled_channel_ids", [])
            if channel_id not in clean_channels
        ]
        state["selected_channel_ids"] = [
            channel_id for channel_id in state.get("selected_channel_ids", [])
            if channel_id not in clean_channels
        ]
        state["disabled_video_ids"] = disabled_videos
        state["removed_video_ids"] = _normalize_video_ids_by_channel(removed)
        alerts = state.get("channel_refresh_alerts") or {}
        for channel_id in empty_channels:
            alerts.pop(channel_id, None)
        state["channel_refresh_alerts"] = alerts
        sync_registry_metadata(state, time.time())
        return state_manager.save_state(RECOVERY_STATE_NAME, state)


def get_channel_refresh_alerts() -> dict[str, dict]:
    """Return channels which must be refreshed before automatic recovery."""
    with _STATE_LOCK:
        alerts = _load_state().get("channel_refresh_alerts") or {}
        return {
            str(channel_id): dict(alert)
            for channel_id, alert in alerts.items()
            if isinstance(alert, dict)
        }


def mark_channel_refresh_required(
    channel_id: str,
    error: BaseException | str,
    *,
    now: float | None = None,
    channel_name: str = "",
    validation_failed: bool = False,
) -> bool:
    """Persist a reload warning after YouTube rejects the reauth proof flow."""
    clean_channel_id = str(channel_id or "").strip()
    if not clean_channel_id:
        return False
    requested_at = float(now if now is not None else time.time())
    clean_channel_name = str(channel_name or "").strip()
    if not clean_channel_name:
        try:
            channel = channel_store.get_channel(clean_channel_id) or {}
            clean_channel_name = str(channel.get("name") or "").strip()
        except Exception:
            clean_channel_name = ""
    error_text = " ".join(str(error or "").split())
    error_text = _REFRESH_ALERT_SECRET_RE.sub(
        lambda match: f"{match.group(1)}=<redacted>", error_text
    )[:500]
    with _STATE_LOCK:
        state = _load_state()
        alerts = state.setdefault("channel_refresh_alerts", {})
        alerts[clean_channel_id] = {
            "requested_at": requested_at,
            "reason": REAUTH_ALERT_REASON,
            "channel_name": clean_channel_name,
            "error": error_text,
            "severity": "error" if validation_failed else "warning",
            "validation_failed": bool(validation_failed),
            "message": (
                "Kiểm tra session token thất bại sau khi load lại kênh."
                if validation_failed
                else "YouTube không cấp token xác thực cho kênh. Vui lòng đăng nhập "
                "và tải lại thông tin kênh để tiếp tục tự động khôi phục audio."
            ),
        }
        saved = state_manager.save_state(RECOVERY_STATE_NAME, state)
    if saved:
        log = logger.error if validation_failed else logger.warning
        log(
            "Audio auto-recovery paused for channel={} name={!r}: session token "
            "validation_failed={}; login/channel reload required.",
            clean_channel_id,
            clean_channel_name,
            bool(validation_failed),
        )
    return saved


def _requires_channel_refresh(error: BaseException) -> bool:
    """Recognize the specific YouTube reauth failure through wrapped errors."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if "encodedreauthprooftoken" in str(current).casefold():
            return True
        current = current.__cause__ or current.__context__
    return False


def acknowledge_channel_refresh(channel_ids: Iterable[str]) -> int:
    """Clear alerts for channels successfully reloaded by ChannelFetcher."""
    refreshed = {str(channel_id or "").strip() for channel_id in channel_ids}
    refreshed.discard("")
    if not refreshed:
        return 0
    with _STATE_LOCK:
        state = _load_state()
        alerts = state.setdefault("channel_refresh_alerts", {})
        removed = sum(1 for channel_id in refreshed if channel_id in alerts)
        for channel_id in refreshed:
            alerts.pop(channel_id, None)
        if removed:
            state_manager.save_state(RECOVERY_STATE_NAME, state)
    if removed:
        logger.info(
            "Channel refresh acknowledged for audio recovery: channels={}",
            ",".join(sorted(refreshed)),
        )
    return removed


def _track_language(track: dict) -> str:
    value = (
        track.get("language")
        or track.get("languageCode")
        or track.get("targetLanguage")
        or ""
    )
    if isinstance(value, dict):
        value = value.get("languageCode") or value.get("code") or value.get("id") or ""
    return str(value).strip()


def _track_has_terminal_failure(track: dict) -> bool:
    """Exclude active PROCESSING tracks; repair only failed/deleted outcomes."""
    terminal_markers = (
        "FAILED",
        "FAILURE",
        "ERROR",
        "REJECTED",
        "INELIGIBLE",
        "NOT_ELIGIBLE",
        "UNPROCESSABLE",
        "UNABLE_TO_PROCESS",
        "DELETED",
        "REMOVED",
    )

    def walk(value) -> bool:
        if isinstance(value, dict):
            return any(walk(child) for child in value.values())
        if isinstance(value, (list, tuple)):
            return any(walk(child) for child in value)
        if not isinstance(value, str):
            return False
        normalized = value.upper()
        return any(marker in normalized for marker in terminal_markers)

    return walk(track)


def _terminal_failure_details(track: dict) -> str:
    """Return concise Studio status/reason values for support diagnostics."""
    terminal_markers = (
        "FAILED",
        "FAILURE",
        "ERROR",
        "REJECTED",
        "INELIGIBLE",
        "NOT_ELIGIBLE",
        "UNPROCESSABLE",
        "UNABLE_TO_PROCESS",
        "DELETED",
        "REMOVED",
    )
    details: list[str] = []

    def walk(value, path: str = "") -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                walk(child, f"{path}.{key}" if path else str(key))
            return
        if isinstance(value, (list, tuple)):
            for index, child in enumerate(value):
                walk(child, f"{path}[{index}]")
            return
        if not isinstance(value, str):
            return
        normalized = value.upper()
        if any(marker in normalized for marker in terminal_markers):
            detail = f"{path}={value}" if path else value
            if detail not in details:
                details.append(detail)

    walk(track)
    return "; ".join(details[:8]) or "terminal status without detail"


def build_audio_recovery_plan(
    payload: dict,
    requested_entries: dict[str, dict],
    requested_order: list[str] | None = None,
    *,
    observation_sink: dict | None = None,
) -> tuple[list[dict], set[str]]:
    """Build repairs only for videos without any healthy creator dub.

    Returns ``(actions, unreadable_video_ids)``. Each action either replaces
    failed track IDs or adds a missing registered language. Any healthy creator dub,
    including languages outside the registry, protects the entire video.
    Original/source audio and published subtitles do not count as healthy dubs.
    """
    requested_order = requested_order or list(requested_entries)
    requested = set(requested_entries)
    groups = payload.get("videoTranslations") or []
    tracks = payload.get("audioTracks") or []
    if not isinstance(groups, list) or not isinstance(tracks, list):
        return [], requested
    terminal_targets, unreadable_ids = (
        update_audio_module._terminal_repair_targets_from_payload(
            payload, requested_order
        )
    )
    valid_groups = [group for group in groups if isinstance(group, dict)]
    group_ids = [
        update_audio_module._translation_group_video_id(group)
        for group in valid_groups
    ]
    if valid_groups and all(group_id is None for group_id in group_ids):
        if len(valid_groups) == len(requested_order):
            group_pairs = list(zip(requested_order, valid_groups))
        elif len(requested_order) == 1:
            group_pairs = [(requested_order[0], valid_groups[0])]
        else:
            group_pairs = []
    else:
        group_pairs = [
            (group_id, group)
            for group_id, group in zip(group_ids, valid_groups)
            if group_id in requested
        ]

    translations_by_video: dict[str, list[dict]] = {}
    translations_by_track: dict[tuple[str, str], dict] = {}
    for video_id, group in group_pairs:
        translations = group.get("translations") or []
        if not isinstance(translations, list) or any(
            not isinstance(item, dict) for item in translations
        ):
            unreadable_ids.add(video_id)
            continue
        clean_items = [item for item in translations if isinstance(item, dict)]
        translations_by_video[video_id] = clean_items
        for item in clean_items:
            audio = item.get("audioTranslation") or {}
            if not isinstance(audio, dict):
                continue
            track_id = str(audio.get("audioTrackId") or "").strip()
            if track_id:
                translations_by_track[(video_id, track_id)] = item

    source_track_ids: dict[str, set[str]] = {}
    creator_track_ids: dict[str, set[str]] = {}
    observations: dict[str, dict[str, set[str]]] = {}
    observation_track_ids: dict[
        str, dict[str, dict[str, set[str]]]
    ] = {}

    def observe(
        video_id: str,
        language: str,
        state: str,
        track_id: str = "",
    ) -> None:
        clean_language = str(language or "").strip().casefold()
        # A healthy track still protects its video when Studio omits the
        # language. Keep that evidence under the empty key; it never produces
        # a language-level repair action.
        if not clean_language and state != "healthy":
            return
        observations.setdefault(video_id, {}).setdefault(
            clean_language, set()
        ).add(state)
        clean_track_id = str(track_id or "").strip()
        if clean_track_id:
            observation_track_ids.setdefault(video_id, {}).setdefault(
                clean_language, {}
            ).setdefault(state, set()).add(clean_track_id)

    if isinstance(tracks, list):
        for track in tracks:
            if not isinstance(track, dict):
                continue
            video_id = str(track.get("videoId") or "").strip()
            if video_id not in requested:
                continue
            track_id = str(track.get("audioTrackId") or "").strip()
            if not update_audio_module._is_creator_dubbed_track(track):
                if track_id:
                    source_track_ids.setdefault(video_id, set()).add(track_id)
                continue
            if track_id:
                creator_track_ids.setdefault(video_id, set()).add(track_id)
            translation = translations_by_track.get((video_id, track_id), {})
            language = (
                update_audio_module._translation_language(track)
                or update_audio_module._translation_language(translation)
                or ""
            )
            if update_audio_module._audio_payload_has_terminal_failure(
                track, assume_audio=True
            ):
                state = "terminal"
            elif update_audio_module._audio_payload_needs_attention(
                track, assume_audio=True
            ):
                state = "inflight"
            elif not track_id and str(track.get("statusLabel") or "").strip() in {"-", "–", "—"}:
                state = "missing"
            else:
                state = "healthy"
            observe(video_id, language, state, track_id)

    # Published tracks are not always repeated in root audioTracks. Treat the
    # language row's audioTranslation as evidence too, otherwise a published
    # language looks "missing" and is uploaded again.
    for video_id, items in translations_by_video.items():
        for item in items:
            audio = item.get("audioTranslation") or {}
            if not isinstance(audio, dict) or not audio:
                continue
            track_id = str(audio.get("audioTrackId") or "").strip()
            if track_id in source_track_ids.get(video_id, set()):
                continue
            if track_id and track_id in creator_track_ids.get(video_id, set()):
                continue
            language = update_audio_module._translation_language(item) or ""
            if update_audio_module._audio_translation_has_terminal_failure(item):
                state = "terminal"
            elif update_audio_module._audio_payload_needs_attention(item):
                state = "inflight"
            elif not track_id and str(audio.get("statusLabel") or "").strip() in {"-", "–", "—"}:
                state = "missing"
            else:
                state = "healthy"
            observe(video_id, language, state, track_id)

    if observation_sink is not None:
        observation_sink.clear()
        for video_id, language_states in observations.items():
            observation_sink[video_id] = {}
            for language_key, states in language_states.items():
                track_ids_by_state = observation_track_ids.get(
                    video_id, {}
                ).get(language_key, {})
                observation_sink[video_id][language_key] = {
                    "states": sorted(states),
                    "inflight_track_ids": sorted(
                        track_ids_by_state.get("inflight", set())
                    ),
                    "terminal_track_ids": sorted(
                        track_ids_by_state.get("terminal", set())
                    ),
                    "healthy_track_ids": sorted(
                        track_ids_by_state.get("healthy", set())
                    ),
                }

    terminal_by_video = {
        video_id: {
            str(action.get("language") or "").casefold(): action
            for action in video_actions
        }
        for video_id, video_actions in terminal_targets.items()
    }
    actions: list[dict] = []
    readable_ids = requested - unreadable_ids
    for video_id, entry in requested_entries.items():
        if video_id not in readable_ids or not isinstance(entry, dict):
            continue
        if any("healthy" in states for states in observations.get(video_id, {}).values()):
            logger.info(
                "Audio auto-recovery preserving healthy dubs for video={}; "
                "only timed-out processing tracks may need replacement.",
                video_id,
            )
            continue
        for language in entry.get("languages") or []:
            clean_language = str(language or "").strip()
            if not clean_language:
                continue
            language_key = clean_language.casefold()
            states = observations.get(video_id, {}).get(language_key, set())
            # One healthy copy wins over an old failed duplicate. An in-flight
            # copy must also be allowed to finish without replacement.
            if "healthy" in states or "inflight" in states:
                continue
            terminal = terminal_by_video.get(video_id, {}).get(language_key)
            if terminal is not None:
                logger.warning(
                    "Audio auto-recovery detected terminal track: video={} "
                    "language={} track_ids={}",
                    video_id,
                    clean_language,
                    ",".join(terminal.get("track_ids") or []) or "none",
                )
                actions.append(
                    {
                        "video_id": video_id,
                        "language": clean_language,
                        "track_ids": list(terminal.get("track_ids") or []),
                        "reason": "terminal",
                    }
                )
                continue
            # The response describes this video, neither collection has a
            # healthy dub, and this language has no active/failed track. Add it
            # directly: a dash/empty row has no Track ID to delete.
            if not states or states == {"missing"}:
                logger.info(
                    "Audio auto-recovery detected missing audio: video={} language={}",
                    video_id, clean_language,
                )
                actions.append({
                    "video_id": video_id,
                    "language": clean_language,
                    "track_ids": [],
                    "reason": "missing",
                })

    return actions, unreadable_ids


def _record_processing_observations(
    *,
    channel_id: str,
    requested_entries: dict[str, dict],
    observations: dict,
    observed_at: float,
    stale_after_seconds: float = DEFAULT_STALE_PROCESSING_SECONDS,
) -> list[dict]:
    """Persist in-flight ages and return exact tracks eligible for replacement.

    Replacement is allowed only when the same exact Audio Track ID remains in
    PROCESSING across multiple scans for the full stale window. A healthy dub
    protects its own language and clears that language's timer. Terminal
    evidence or a changed/missing Track ID clears the language's timer.
    This makes the decision survive app restarts without treating one delayed
    Studio response as a failure.
    """
    warnings: list[dict] = []
    threshold = max(0.0, float(stale_after_seconds))
    timestamp = float(observed_at)

    with _STATE_LOCK:
        state = _load_state()
        channel_entries = state.get("entries", {}).get(channel_id, {})
        if not isinstance(channel_entries, dict):
            return []

        changed = False
        for video_id, requested_entry in requested_entries.items():
            entry = channel_entries.get(video_id)
            if not isinstance(entry, dict) or not isinstance(requested_entry, dict):
                continue
            video_observations = observations.get(video_id) or {}
            registered_languages = {
                str(language).strip().casefold(): str(language).strip()
                for language in requested_entry.get("languages") or []
                if str(language or "").strip()
            }
            raw_trackers = entry.get("processing_observations")
            trackers = raw_trackers if isinstance(raw_trackers, dict) else {}
            if raw_trackers is not trackers:
                entry["processing_observations"] = trackers
                changed = True

            for obsolete_key in set(trackers) - set(registered_languages):
                trackers.pop(obsolete_key, None)
                changed = True

            for language_key, display_language in registered_languages.items():
                observed = video_observations.get(language_key) or {}
                states = set(observed.get("states") or [])
                track_ids = sorted(
                    {
                        str(track_id).strip()
                        for track_id in observed.get("inflight_track_ids") or []
                        if str(track_id or "").strip()
                    }
                )

                # Any good copy protects the language. Explicit terminal
                # failures are handled immediately by the normal repair plan.
                if "healthy" in states or "terminal" in states:
                    if language_key in trackers:
                        trackers.pop(language_key, None)
                        changed = True
                    continue

                # Missing/ambiguous response data is never proof of a stuck
                # track. Reset the clock so a later row must prove staleness.
                if "inflight" not in states or not track_ids:
                    if language_key in trackers:
                        trackers.pop(language_key, None)
                        changed = True
                    continue

                previous = trackers.get(language_key)
                if isinstance(previous, dict):
                    previous_ids = sorted(
                        str(track_id).strip()
                        for track_id in previous.get("track_ids") or []
                        if str(track_id or "").strip()
                    )
                else:
                    previous_ids = []
                if previous_ids == track_ids:
                    try:
                        first_seen_at = float(previous.get("first_seen_at"))
                    except (TypeError, ValueError):
                        first_seen_at = timestamp
                    try:
                        scan_count = int(previous.get("scan_count") or 0) + 1
                    except (TypeError, ValueError):
                        scan_count = 2
                else:
                    first_seen_at = timestamp
                    scan_count = 1

                current = {
                    "language": display_language,
                    "track_ids": track_ids,
                    "first_seen_at": first_seen_at,
                    "last_seen_at": timestamp,
                    "scan_count": scan_count,
                }
                if (
                    scan_count >= MIN_STALE_PROCESSING_SCANS
                    and timestamp - first_seen_at >= threshold
                ):
                    already_warned = (
                        isinstance(previous, dict)
                        and previous_ids == track_ids
                        and previous.get("warning_reason") == PROCESSING_WARNING_REASON
                    )
                    current["warning_reason"] = PROCESSING_WARNING_REASON
                    current["warned_at"] = (
                        previous.get("warned_at", timestamp) if already_warned else timestamp
                    )
                    if not already_warned:
                        logger.warning(
                            "Audio processing timeout; scheduling exact tracks for delete/reupload: "
                            "channel={} video={} language={} track_ids={} reason={} age_seconds={:.0f}",
                            channel_id,
                            video_id,
                            display_language,
                            ",".join(track_ids),
                            PROCESSING_WARNING_REASON,
                            timestamp - first_seen_at,
                        )
                    warnings.append(
                        {
                            "channel_id": channel_id,
                            "video_id": video_id,
                            "language": display_language,
                            "track_ids": track_ids,
                            "reason": PROCESSING_WARNING_REASON,
                            "age_seconds": max(0, int(timestamp - first_seen_at)),
                        }
                    )

                if previous != current:
                    trackers[language_key] = current
                    changed = True

            if not trackers and "processing_observations" in entry:
                entry.pop("processing_observations", None)
                changed = True

        if changed:
            state_manager.save_state(RECOVERY_STATE_NAME, state)

    return warnings


def format_schedule_slot(dt: datetime) -> str:
    """Format a local scheduled Auto Registry slot identifier."""
    return dt.strftime("%Y-%m-%dT%H:00")


def active_schedule_slot(
    now: float | None = None,
    *,
    grace_seconds: float = AUTO_REGISTRY_SLOT_GRACE_SECONDS,
) -> str | None:
    """Return the active 07:00 or 23:00 local slot if *now* is inside its grace window."""
    timestamp = time.time() if now is None else float(now)
    now_dt = datetime.fromtimestamp(timestamp)
    today = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    for day_offset in (-1, 0):
        day = today + timedelta(days=day_offset)
        for hour in AUTO_REGISTRY_SCHEDULE_HOURS:
            slot_dt = day.replace(hour=hour, minute=0, second=0, microsecond=0)
            elapsed = (now_dt - slot_dt).total_seconds()
            if 0 <= elapsed < grace_seconds:
                return format_schedule_slot(slot_dt)
    return None


def next_scheduled_run_timestamp(
    now: float | None = None,
    *,
    last_scheduled_slot: str = "",
) -> float:
    """Return the next due or upcoming 07:00 / 23:00 local timestamp."""
    timestamp = time.time() if now is None else float(now)
    now_dt = datetime.fromtimestamp(timestamp)
    today = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    last_slot = str(last_scheduled_slot or "").strip()
    candidates: list[datetime] = []
    for day_offset in (-1, 0, 1):
        day = today + timedelta(days=day_offset)
        for hour in AUTO_REGISTRY_SCHEDULE_HOURS:
            candidates.append(day.replace(hour=hour, minute=0, second=0, microsecond=0))
    for slot_dt in sorted(candidates):
        slot_key = format_schedule_slot(slot_dt)
        if last_slot and slot_key == last_slot:
            continue
        elapsed = (now_dt - slot_dt).total_seconds()
        if 0 <= elapsed < AUTO_REGISTRY_SLOT_GRACE_SECONDS:
            return slot_dt.timestamp()
        if slot_dt > now_dt:
            return slot_dt.timestamp()
    tomorrow = today + timedelta(days=1)
    return tomorrow.replace(
        hour=AUTO_REGISTRY_SCHEDULE_HOURS[0], minute=0, second=0, microsecond=0
    ).timestamp()


def is_scheduled_slot_due(state: dict, now: float | None = None) -> str | None:
    """Return the due slot key when Auto Registry is enabled and hasn't run this slot."""
    if not state.get("enabled", True):
        return None
    slot = active_schedule_slot(now)
    if not slot:
        return None
    if str(state.get("last_scheduled_slot") or "").strip() == slot:
        return None
    return slot


def _record_scheduled_slot_started(schedule_slot: str, started_at: float) -> None:
    clean_slot = str(schedule_slot or "").strip()
    if not clean_slot:
        return
    with _STATE_LOCK:
        state = _load_state()
        state["last_scheduled_slot"] = clean_slot
        state["last_scheduled_run_at"] = float(started_at)
        state_manager.save_state(RECOVERY_STATE_NAME, state)
    with _RUNTIME_STATUS_LOCK:
        _RUNTIME_STATUS["last_scheduled_slot"] = clean_slot


def _mark_videos_processed_in_slot(
    channel_id: str,
    video_ids: Iterable[str],
    schedule_slot: str,
    processed_at: float,
) -> None:
    clean_slot = str(schedule_slot or "").strip()
    targets = {str(video_id or "").strip() for video_id in video_ids}
    targets.discard("")
    if not clean_slot or not targets:
        return
    with _STATE_LOCK:
        state = _load_state()
        channel_entries = (state.get("entries") or {}).get(channel_id)
        if not isinstance(channel_entries, dict):
            return
        changed = False
        for video_id in targets:
            entry = channel_entries.get(video_id)
            if not isinstance(entry, dict):
                continue
            if entry.get("last_processed_slot") != clean_slot:
                entry["last_processed_slot"] = clean_slot
                entry["last_slot_scanned_at"] = float(processed_at)
                changed = True
        if changed:
            state_manager.save_state(RECOVERY_STATE_NAME, state)


def _registry_entry_eligible_for_slot(entry: dict, audio_types) -> bool:
    if bool(audio_types) and bool(description_languages(entry)):
        return True
    monitor = entry.get("caption_monitor") or {}
    return isinstance(monitor, dict) and bool(monitor.get("languages"))


def _registry_pending_entries(
    state: dict,
    channel_id: str,
    now: float,
    *,
    schedule_slot: str | None = None,
) -> dict:
    entries = (state.get("entries") or {}).get(channel_id) or {}
    if not isinstance(entries, dict):
        return {}
    excluded = set((state.get("disabled_video_ids") or {}).get(channel_id, []))
    audio_types = enabled_audio_types(state)
    clean_slot = str(schedule_slot or "").strip()
    if clean_slot:
        pending = {
            video_id: entry
            for video_id, entry in entries.items()
            if isinstance(entry, dict)
            and video_id not in excluded
            and not registry_expired(state, channel_id, video_id, now)
            and str(entry.get("last_processed_slot") or "").strip() != clean_slot
            and _registry_entry_eligible_for_slot(entry, audio_types)
        }
        return entries if len(pending) == len(entries) else pending
    pending = {
        video_id: entry for video_id, entry in entries.items()
        if isinstance(entry, dict) and video_id not in excluded
        and not registry_expired(state, channel_id, video_id, now)
        and registry_work_due(entry, now, audio_types)
    }
    return entries if len(pending) == len(entries) else pending


def _record_description_observations(
    *, channel_id: str, requested_entries: dict, observations: dict,
    observed_at: float, stale_after_seconds: float, audio_content_type: str = "descriptive",
) -> tuple[list[dict], set[str]]:
    prefix = track_state_prefix(audio_content_type)
    stale_actions = []
    completed_videos = set()
    with _STATE_LOCK:
        state = _load_state()
        for video_id, language_states in observations.items():
            requested = requested_entries.get(video_id) or {}
            entry = (state.get("entries") or {}).get(channel_id, {}).get(video_id)
            if not isinstance(entry, dict) or entry.get("audio_path") != requested.get("audio_path"):
                continue
            languages = {language.casefold(): language for language in description_languages(entry)}
            completed = {str(language).casefold() for language in entry.get(prefix + "_completed_languages") or []}
            trackers = entry.setdefault(prefix + "_processing_observations", {})
            for key, observed in language_states.items():
                if key not in languages:
                    continue
                status = observed["state"]
                if status == "healthy":
                    completed.add(key)
                    trackers.pop(key, None)
                elif status == "processing":
                    # Accepted by YouTube counts as success immediately. Keep
                    # observing it so a later explicit failure can reopen it.
                    if not observed.get("unconfirmed"):
                        completed.add(key)
                    previous = trackers.get(key) or {}
                    ids = observed["track_ids"]
                    same_track = previous.get("track_ids") == ids
                    first_seen = float(previous.get("first_seen_at", observed_at)) if same_track else observed_at
                    tracker = {"language": languages[key], "track_ids": ids,
                               "first_seen_at": first_seen, "last_seen_at": observed_at,
                               "consecutive_scans": int(previous.get("consecutive_scans") or 0) + 1 if same_track else 1}
                    trackers[key] = tracker
                elif status == "terminal" or (status == "missing" and observed.get("reverify")) or key not in completed:
                    completed.discard(key)
                    trackers.pop(key, None)
                if key in completed:
                    previous_attempt = entry.get(prefix + "_attempts", {}).get(key)
                    if isinstance(previous_attempt, dict) and previous_attempt.get("succeeded") is False:
                        previous_attempt.update(succeeded=True, message="YouTube đã nhận audio")
            entry[prefix + "_completed_languages"] = [language for key, language in languages.items() if key in completed]
            if audio_entry_complete(entry, audio_content_type):
                entry[prefix + "_completed_at"] = observed_at
                if trackers:
                    entry[prefix + "_next_check_at"] = observed_at + DESCRIPTION_VERIFY_SECONDS
                else:
                    entry[prefix + "_next_check_at"] = observed_at + COMPLETED_REVERIFY_SECONDS
                completed_videos.add(video_id)
            else:
                entry.pop(prefix + "_completed_at", None)
                entry[prefix + "_next_check_at"] = observed_at + DESCRIPTION_VERIFY_SECONDS
        if not state_manager.save_state(RECOVERY_STATE_NAME, state):
            raise RuntimeError("Không thể lưu trạng thái audio của Auto Registry")
    return stale_actions, completed_videos


def _record_description_attempt(
    channel_id: str, video_id: str, language: str, *, succeeded: bool | None,
    message: str, attempted_at: float, audio_content_type: str = "descriptive", description_pair: bool = False,
) -> None:
    prefix = track_state_prefix(audio_content_type)
    with _STATE_LOCK:
        state = _load_state()
        entry = (state.get("entries") or {}).get(channel_id, {}).get(video_id)
        if not isinstance(entry, dict):
            return
        if succeeded is not True:
            entry[prefix + "_completed_languages"] = [
                done for done in entry.get(prefix + "_completed_languages") or []
                if str(done).casefold() != language.casefold()
            ]
            entry.pop(prefix + "_completed_at", None)
            entry.get(prefix + "_processing_observations", {}).pop(language.casefold(), None)
            if audio_content_type == "dubbed":
                entry["dubbed_prepared_for_description"] = [
                    prepared for prepared in entry.get("dubbed_prepared_for_description") or []
                    if str(prepared).casefold() != language.casefold()
                ]
        if succeeded and description_pair and audio_content_type == "dubbed":
            entry["dubbed_prepared_for_description"] = list(dict.fromkeys(
                [*(entry.get("dubbed_prepared_for_description") or []), language.casefold()]
            ))
        attempts = entry.setdefault(prefix + "_attempts", {})
        previous = attempts.get(language.casefold()) or {}
        attempts[language.casefold()] = {
            "attempted_at": attempted_at, "succeeded": succeeded, "message": str(message),
            "count": int(previous.get("count") or 0) + int(succeeded is None),
        }
        entry[prefix + "_next_check_at"] = attempted_at + DESCRIPTION_RETRY_SECONDS
        if succeeded:
            completed = {str(done).casefold() for done in entry.get(prefix + "_completed_languages") or []}
            completed.add(language.casefold())
            entry[prefix + "_completed_languages"] = [
                lang for lang in description_languages(entry) if lang.casefold() in completed
            ]
            # One later observation confirms whether Studio finished or failed;
            # completion shown to the operator need not wait for that scan.
            entry.setdefault(prefix + "_processing_observations", {})[language.casefold()] = {
                "language": language, "track_ids": [], "first_seen_at": attempted_at,
                "last_seen_at": attempted_at, "consecutive_scans": 0,
            }
            if audio_entry_complete(entry, audio_content_type):
                entry[prefix + "_completed_at"] = attempted_at
        if not state_manager.save_state(RECOVERY_STATE_NAME, state):
            raise RuntimeError("Không thể lưu lần tải audio của Auto Registry")


def _resolve_registry_description_source(channel_id: str, video_id: str, entry: dict, title: str) -> Path:
    path = resolve_description_audio_path(
        channel_id=channel_id, video_id=video_id, entry=entry, title=title,
        page_states={name: state_manager.load_state(name) or {}
                     for name in ("audio_add", "audio_add_only", "add_audio_flow")},
    )
    if str(path) != str(entry.get("audio_path") or ""):
        with _STATE_LOCK:
            state = _load_state()
            live = (state.get("entries") or {}).get(channel_id, {}).get(video_id)
            if not isinstance(live, dict) or live.get("audio_path") != entry.get("audio_path"):
                raise RuntimeError("Ghép file nhạc đã thay đổi; chờ lượt Auto Registry tiếp theo")
            live["audio_path"] = str(path)
            if not state_manager.save_state(RECOVERY_STATE_NAME, state):
                raise RuntimeError("Không thể lưu file nhạc vừa tìm được")
        entry["audio_path"] = str(path)
    return path


def _record_recovery_attempt(
    channel_id: str,
    video_id: str,
    language: str,
    *,
    succeeded: bool,
    message: str,
    attempted_at: float,
) -> None:
    with _STATE_LOCK:
        state = _load_state()
        entry = (
            state.get("entries", {})
            .get(channel_id, {})
            .get(video_id)
        )
        if not isinstance(entry, dict):
            return
        attempts = entry.setdefault("attempts", {})
        attempts[language.casefold()] = {
            "attempted_at": attempted_at,
            "succeeded": bool(succeeded),
            "message": str(message),
        }
        if succeeded:
            entry["last_recovered_at"] = attempted_at
            processing = entry.get("processing_observations")
            if isinstance(processing, dict):
                processing.pop(language.casefold(), None)
                if not processing:
                    entry.pop("processing_observations", None)
        state_manager.save_state(RECOVERY_STATE_NAME, state)


def _save_caption_monitor_state(
    channel_id: str,
    video_id: str,
    *,
    languages: Iterable[str],
    next_check_at: float,
    last_error: str = "",
) -> None:
    with _STATE_LOCK:
        state = _load_state()
        entry = state.get("entries", {}).get(channel_id, {}).get(video_id)
        if not isinstance(entry, dict):
            return
        monitor = entry.get("caption_monitor")
        if not isinstance(monitor, dict):
            return
        clean_languages = list(
            dict.fromkeys(
                str(language or "").strip()
                for language in languages
                if str(language or "").strip()
            )
        )
        if clean_languages:
            monitor["languages"] = clean_languages
            monitor["next_check_at"] = float(next_check_at)
            monitor["last_error"] = str(last_error or "")
        else:
            entry.pop("caption_monitor", None)
        state_manager.save_state(RECOVERY_STATE_NAME, state)


async def _monitor_failed_caption_tracks(
    *,
    channel_id: str,
    entries: dict[str, dict],
    cycle_time: float,
    continue_allowed: Callable[[], bool] | None = None,
    video_continue_allowed: Callable[[str], bool] | None = None,
) -> dict:
    """Verify recently submitted tracks and re-upload only explicit failures."""
    repaired = 0
    failed = 0
    quota_message = ""
    can_continue = continue_allowed or (lambda: True)
    video_can_continue = video_continue_allowed or (lambda _video_id: True)

    for video_id, entry in entries.items():
        if not can_continue():
            break
        if not video_can_continue(video_id):
            continue
        monitor = entry.get("caption_monitor") or {}
        if not isinstance(monitor, dict):
            continue
        languages = [
            str(language).strip()
            for language in monitor.get("languages") or []
            if str(language or "").strip()
        ]
        if not languages:
            continue
        try:
            next_check_at = float(monitor.get("next_check_at") or 0)
        except (TypeError, ValueError):
            next_check_at = 0
        if next_check_at > cycle_time:
            continue
        quota = get_caption_quota_status(now=cycle_time)
        if quota.get("blocked"):
            quota_message = str(quota.get("message") or "Đã hết quota phụ đề.")
            break

        source_path = Path(str(monitor.get("source_srt_path") or ""))
        source_language = str(monitor.get("source_language") or "").strip()
        if not source_path.is_file() or not source_language:
            failed += len(languages)
            _save_caption_monitor_state(
                channel_id,
                video_id,
                languages=languages,
                next_check_at=cycle_time + CAPTION_STATUS_CHECK_INTERVAL_SECONDS,
                last_error="Không còn file SRT nguồn để sửa phụ đề failed.",
            )
            continue
        guard = get_audio_mutation_guard(channel_id, video_id)
        if not guard.acquire(blocking=False):
            continue
        try:
            _update_runtime_status(
                phase="captioning",
                message="Đang kiểm tra phụ đề YouTube vừa đăng",
                channel_id=channel_id,
                video_id=video_id,
                language="",
            )
            client = YouTubeCaptionClient(channel_id)
            tracks = await _run_recovery_blocking(client.list_tracks, video_id)
            tracks_by_language = {
                client.track_language(track).casefold(): track
                for track in tracks
                if client.track_language(track)
            }
            remaining: list[str] = []
            failed_languages: list[str] = []
            for language in languages:
                track = tracks_by_language.get(language.casefold())
                # An absent track was never accepted (for example quota ended
                # before insert). It remains a manual-page checkpoint and is
                # deliberately not auto-inserted.
                if track is None:
                    continue
                status = str((track.get("snippet") or {}).get("status") or "")
                if status.casefold() == "serving":
                    continue
                remaining.append(language)
                if status.casefold() == "failed":
                    failed_languages.append(language)

            if failed_languages:
                source_track = tracks_by_language.get(source_language.casefold())
                if source_track is None:
                    raise RuntimeError(
                        "Không tìm thấy phụ đề nguồn trên YouTube để sửa track failed."
                    )
                source_bytes = source_path.read_bytes()
                source_status = str(
                    (source_track.get("snippet") or {}).get("status") or ""
                ).casefold()
                if source_status == "failed":
                    if not can_continue():
                        break
                    if not video_can_continue(video_id):
                        continue
                    await _run_recovery_blocking(
                        client.upsert_track,
                        video_id=video_id,
                        language=source_language,
                        srt_bytes=source_bytes,
                        existing_tracks=tracks,
                        replace_existing=False,
                    )
                    repaired += 1
                    source_status = "syncing"

                for language in failed_languages:
                    if not can_continue():
                        break
                    if not video_can_continue(video_id):
                        break
                    if language.casefold() == source_language.casefold():
                        continue
                    # YouTube cannot reliably translate from a source track
                    # while that source is itself being reprocessed. Keep the
                    # failed target monitored and retry it after the repaired
                    # source reaches ``serving``.
                    if source_status != "serving":
                        continue
                    _update_runtime_status(language=language)
                    translated = await _run_recovery_blocking(
                        client.download_translation,
                        str(source_track.get("id") or ""),
                        language,
                    )
                    if not can_continue() or not video_can_continue(video_id):
                        break
                    await _run_recovery_blocking(
                        client.upsert_track,
                        video_id=video_id,
                        language=language,
                        srt_bytes=translated,
                        existing_tracks=tracks,
                        replace_existing=False,
                    )
                    repaired += 1

            _save_caption_monitor_state(
                channel_id,
                video_id,
                languages=remaining,
                next_check_at=cycle_time + (
                    CAPTION_REPAIR_VERIFY_SECONDS
                    if failed_languages
                    else CAPTION_STATUS_CHECK_INTERVAL_SECONDS
                ),
            )
        except CaptionQuotaExceededError as exc:
            quota_message = str(exc)
        except Exception as exc:
            failed += 1
            logger.error(
                "Caption status monitor failed: channel={} video={} error={}",
                channel_id,
                video_id,
                exc,
            )
            _save_caption_monitor_state(
                channel_id,
                video_id,
                languages=languages,
                next_check_at=cycle_time + CAPTION_STATUS_CHECK_INTERVAL_SECONDS,
                last_error=str(exc),
            )
            if isinstance(exc, CaptionAuthenticationError):
                break
        finally:
            guard.release()
        if quota_message:
            break

    return {
        "repaired": repaired,
        "failed": failed,
        "quota_message": quota_message,
    }


def _registered_language_count(video_entries: dict[str, dict]) -> int:
    return sum(
        len(entry.get("languages") or [])
        for entry in video_entries.values()
        if isinstance(entry, dict)
    )


def _recovery_channel_error(error: BaseException) -> str:
    message = str(error)
    if any(marker in message.casefold() for marker in (
        "nameresolutionerror", "getaddrinfo failed", "failed to resolve",
    )):
        return "Lỗi DNS: không phân giải được địa chỉ YouTube; chưa kiểm tra được video"
    if _requires_channel_refresh(error):
        return "YouTube không cấp token xác thực; cần đăng nhập và tải lại đúng kênh"
    return _REFRESH_ALERT_SECRET_RE.sub("[redacted]", message)[:400]


def _summarize_channel_result(result: dict) -> None:
    parts = []
    if result["scanned_videos"]:
        parts.append(f"Đã đọc audio {result['scanned_videos']} video")
    if result["submitted"]:
        parts.append(f"YouTube đã xác nhận {result['submitted']} track mới")
    if result.get("published_submitted"):
        parts.append(f"Đã xuất bản {result['published_submitted']} track")
    if result.get("processing_submitted"):
        parts.append(f"Thành công {result['processing_submitted']} track mới (YouTube đang xử lý)")
    if result["healthy_skipped"]:
        parts.append(f"Hoàn tất audio đã chọn: {result['healthy_skipped']} video")
    if result["processing_tracks"]:
        parts.append(f"Thành công {result['processing_tracks']} track (YouTube đang xử lý)")
    if result.get("reason"):
        parts.append(result["reason"])
    if result.get("last_error"):
        parts.append(result["last_error"])
    result["outcome"] = (
        "error" if result["errors"] else
        "deferred" if result.get("reason") else
        "submitted" if result["submitted"] else "scanned"
    )
    result["message"] = " · ".join(parts) or "Đã kết thúc lượt; không có audio cần gửi lại"


async def _schedule_recovery_channels(
    process_channel: Callable,
    initial_entries: dict,
    channel_results: dict,
    *,
    stop_event: asyncio.Event,
    should_stop: Callable[[], bool],
    on_complete: Callable[[], None],
    channel_concurrency: int = MAX_CONCURRENT_RECOVERY_CHANNELS,
    get_time: Callable[[], float] = time.time,
    schedule_slot: str | None = None,
) -> None:
    """Run each eligible channel at most once per round."""
    pending = deque(initial_entries)
    started: set[str] = set()
    running: dict[asyncio.Task, str] = {}
    last_slot_snapshot: tuple[tuple[str, ...], tuple[str, ...]] | None = None
    try:
        while not should_stop():
            latest = get_audio_recovery_state()
            eligible = {
                channel_id: _registry_pending_entries(
                    latest, channel_id, get_time(), schedule_slot=schedule_slot
                )
                for channel_id, entries in (latest.get("entries") or {}).items()
                if latest.get("enabled", True) and isinstance(entries, dict)
                and _channel_is_in_recovery_scope(latest, channel_id)
            }
            eligible = {channel: entries for channel, entries in eligible.items() if entries}
            active_ids = set(running.values())
            pending = deque(
                channel for channel in pending
                if channel in eligible and channel not in active_ids and channel not in started
            )
            known = started | active_ids | set(pending)
            newcomers = [channel for channel in eligible if channel not in known]
            pending.extend(newcomers)

            def launch(channel_id: str) -> None:
                index = list(eligible).index(channel_id) + 1
                task = asyncio.create_task(process_channel(
                    index, channel_id, eligible[channel_id], current_state=latest,
                    current_total=len(eligible),
                ))
                running[task] = channel_id
                started.add(channel_id)

            while pending and len(running) < channel_concurrency:
                launch(pending.popleft())

            slot_snapshot = (tuple(sorted(running.values())), tuple(pending))
            if slot_snapshot != last_slot_snapshot:
                logger.info(
                    "Audio auto-recovery slots: active={}/{} channels={} waiting={} waiting_channels={}",
                    len(running), channel_concurrency,
                    ",".join(slot_snapshot[0]) or "none", len(pending),
                    ",".join(pending) or "none",
                )
                last_slot_snapshot = slot_snapshot

            preferences = _scan_preferences_from_state(latest)
            _update_runtime_status(
                channel_total=len(started | set(pending)),
                waiting_channel_count=len(pending),
                scan_mode=preferences["scan_mode"],
                video_scan_scope=preferences["video_scan_scope"],
                selected_channel_ids=preferences["selected_channel_ids"],
            )
            if not running:
                return

            done, _ = await asyncio.wait(
                running, timeout=MONITOR_IDLE_POLL_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                channel_id = running.pop(task)
                task.result()
                report = channel_results.get(channel_id) or {}
                if report.get("submitted") or report.get("errors") or report.get("reason"):
                    logger.info(
                        "Audio auto-recovery channel pass finished: channel={} submitted={} errors={} active_other_channels={}",
                        channel_id, report.get("submitted", 0), report.get("errors", 0), len(running),
                    )
                on_complete()
            if not pending and not running:
                return
            await asyncio.sleep(0)
    finally:
        # Current uploads own their locks/files until their threads return.
        if running:
            await asyncio.gather(*running)


async def run_audio_recovery_cycle(
    *,
    now: float | None = None,
    stop_event: asyncio.Event | None = None,
    schedule_slot: str | None = None,
) -> dict:
    """Run a single pass per eligible channel and video for the current cycle."""
    clean_schedule_slot = str(schedule_slot or "").strip()
    if not get_audio_recovery_state().get("enabled", True):
        _update_runtime_status(
            enabled=False, active=False, phase="disabled",
            message="Auto Registry đã tắt",
        )
        return {"skipped": "disabled", "repaired": 0, "failed": 0, "schedule_slot": clean_schedule_slot}
    cycle_time = float(now if now is not None else time.time())
    if clean_schedule_slot:
        _record_scheduled_slot_started(clean_schedule_slot, cycle_time)
    with _RUNTIME_STATUS_LOCK:
        cycle_id = int(_RUNTIME_STATUS.get("cycle_id") or 0) + 1
    final_message = "Đã hoàn tất vòng quét tự động"
    repaired = 0
    failed = 0
    captions_repaired = 0
    captions_failed = 0
    caption_quota_message = ""
    caption_quota_by_channel: dict[str, str] = {}
    unreadable_by_channel: dict[str, set[str]] = {}
    scanned_channels = 0
    warnings_by_channel: dict[str, list[dict]] = {}
    channel_results: dict[str, dict] = {}
    deferred_busy = 0
    deferred_initial_grace = 0
    deferred_video_scope = 0
    deferred_visibility_unknown = 0
    scope_skipped_channel_ids: set[str] = set()
    cancelled_by_clear = False
    worker_pool: ThreadPoolExecutor | None = None
    _update_runtime_status(
        enabled=True,
        active=True,
        phase="scanning",
        message="Đang kiểm tra các loại audio đã bật...",
        cycle_id=cycle_id,
        cycle_started_at=cycle_time,
        channel_index=0,
        channel_total=0,
        channel_concurrency=MAX_CONCURRENT_RECOVERY_CHANNELS,
        completed_channel_count=0,
        completed_pass_count=0,
        waiting_channel_count=0,
        continuous=False,
        current_schedule_slot=clean_schedule_slot,
        _channel_passes={},
        _channel_jobs={},
        _channel_results={},
        channel_id="",
        video_id="",
        language="",
        repair_index=0,
        repair_total=0,
        repaired=0,
        failed=0,
        processing_warning_count=0,
        captions_repaired=0,
        captions_failed=0,
        caption_quota_message="",
        deferred_video_scope=0,
        deferred_visibility_unknown=0,
        scan_mode=RECOVERY_SCAN_MODE_ALL,
        video_scan_scope=RECOVERY_VIDEO_SCOPE_PUBLIC,
        selected_channel_ids=[],
        _upload_progress=None,
    )
    with _STATE_LOCK:
        cycle_generation = _RECOVERY_CLEAR_GENERATION
    try:
        state = get_audio_recovery_state()
        if not state.get("enabled", True):
            final_message = "Tự động khôi phục audio đang tắt"
            return {"skipped": "disabled", "repaired": 0, "failed": 0}
        all_entries_by_channel = state.get("entries") or {}
        scan_preferences = _scan_preferences_from_state(state)
        selected_channel_ids = set(scan_preferences["selected_channel_ids"])
        entries_by_channel = {
            channel_id: _registry_pending_entries(
                state, channel_id, cycle_time, schedule_slot=clean_schedule_slot or None
            )
            for channel_id, video_entries in all_entries_by_channel.items()
            if isinstance(video_entries, dict) and _channel_is_in_recovery_scope(state, channel_id)
        }
        scope_skipped_channel_ids.update(
            channel_id for channel_id in all_entries_by_channel
            if not _channel_is_in_recovery_scope(state, channel_id)
        )
        entries_by_channel = {channel: entries for channel, entries in entries_by_channel.items() if entries}
        concurrency_mode = scan_preferences.get(
            "concurrency_mode", DEFAULT_RECOVERY_CONCURRENCY_MODE
        )
        if concurrency_mode == RECOVERY_CONCURRENCY_MODE_VIDEOS:
            channel_concurrency = 1
            video_concurrency = 3
        else:
            channel_concurrency = MAX_CONCURRENT_RECOVERY_CHANNELS
            video_concurrency = 1
        _update_runtime_status(
            channel_concurrency=channel_concurrency,
            concurrency_mode=concurrency_mode,
            video_concurrency=video_concurrency,
            scan_mode=scan_preferences["scan_mode"],
            video_scan_scope=scan_preferences["video_scan_scope"],
            selected_channel_ids=sorted(selected_channel_ids),
        )
        try:
            stale_processing_seconds = max(
                0.0,
                float(
                    state.get(
                        "stale_processing_seconds",
                        DEFAULT_STALE_PROCESSING_SECONDS,
                    )
                ),
            )
        except (TypeError, ValueError):
            stale_processing_seconds = DEFAULT_STALE_PROCESSING_SECONDS
        if not all_entries_by_channel:
            final_message = "Chưa có video được đăng ký tự động khôi phục"
            return {"skipped": "empty", "repaired": 0, "failed": 0}
        if not entries_by_channel:
            final_message = (
                "Danh sách kênh tự động quét chưa có kênh phù hợp" if scope_skipped_channel_ids else
                "Auto Registry: đã đủ audio đã chọn hoặc đang chờ lượt kiểm tra định kỳ tiếp theo"
            )
            return {
                "skipped": "no_selected_channels" if scope_skipped_channel_ids else "complete_or_waiting",
                "repaired": 0,
                "failed": 0,
                "deferred_initial_grace": 0,
                "scan_mode": scan_preferences["scan_mode"],
                "scope_skipped_channel_ids": sorted(scope_skipped_channel_ids),
            }

        channel_total = len(entries_by_channel)
        _update_runtime_status(
            channel_total=channel_total,
            message=f"Đang tự động quét {channel_total} kênh...",
        )
        logger.info("Audio auto-recovery scan started for {} channel(s).", len(entries_by_channel))
        worker_pool = ThreadPoolExecutor(
            max_workers=max(channel_concurrency, video_concurrency, 3),
            thread_name_prefix="audio-recovery",
        )
        semaphore = asyncio.Semaphore(channel_concurrency)
        cycle_cancelled = False

        def should_stop() -> bool:
            nonlocal cancelled_by_clear
            cancelled_by_clear = cancelled_by_clear or _recovery_was_cleared(cycle_generation)
            return (
                cycle_cancelled or cancelled_by_clear
                or (stop_event is not None and stop_event.is_set())
                or not is_audio_recovery_enabled()
            )

        async def process_channel(
            channel_index: int, channel_id: str, video_entries: dict,
            *, current_state: dict | None = None, current_total: int | None = None,
        ) -> None:
            nonlocal repaired, failed, captions_repaired, captions_failed
            nonlocal caption_quota_message, scanned_channels, deferred_busy
            nonlocal deferred_video_scope, deferred_visibility_unknown
            async with semaphore:
                if should_stop():
                    return
                video_semaphore = asyncio.Semaphore(video_concurrency)
                context_token = _RUNTIME_CHANNEL_CONTEXT.set((cycle_id, channel_id))
                pool_token = _RECOVERY_WORKER_POOL.set(worker_pool)
                cycle_time = float(now if now is not None else time.time())
                channel_total = current_total if current_total is not None else len(entries_by_channel)
                pass_state = current_state if current_state is not None else state
                scan_preferences = _scan_preferences_from_state(pass_state)
                audio_types = enabled_audio_types(pass_state)
                refresh_alerts = pass_state.get("channel_refresh_alerts") or {}
                unreadable = unreadable_by_channel[channel_id] = set()
                processing_warnings = warnings_by_channel[channel_id] = []
                owned_mutation_guard: threading.Lock | None = None
                channel_result = {
                    "channel_id": channel_id, "scanned_videos": 0,
                    "submitted": 0, "errors": 0, "healthy_skipped": 0,
                    "cooldown_tracks": 0, "processing_tracks": 0,
                    "scan_performed": False,
                }
                try:
                    _update_runtime_status(
                        phase="scanning",
                        message=f"Đang tự động quét kênh {channel_index}/{channel_total}",
                        channel_index=channel_index,
                        channel_total=channel_total,
                        channel_id=channel_id,
                        video_id="",
                        language="",
                        repair_index=0,
                        repair_total=0,
                        _upload_progress=None,
                    )
                    if should_stop():
                        channel_result["reason"] = "Lượt quét đã bị dừng"
                        return
                    if not is_audio_recovery_channel_enabled(channel_id):
                        channel_result["reason"] = "Kênh đã Deactive hoặc nằm ngoài phạm vi quét"
                        scope_skipped_channel_ids.add(channel_id)
                        logger.info(
                            "Audio auto-recovery skipped deselected channel={}",
                            channel_id,
                        )
                        return
                    if not isinstance(video_entries, dict):
                        channel_result["reason"] = "Danh sách video đăng ký không hợp lệ"
                        return
                    if channel_id in refresh_alerts:
                        channel_result["reason"] = "Tạm dừng: cần đăng nhập và tải lại thông tin kênh"
                        logger.info(
                            "Audio auto-recovery paused for channel={}: waiting for full channel refresh.",
                            channel_id,
                        )
                        return
                    active_entries = {
                        video_id: video_entries[video_id]
                        for video_id in _enabled_recovery_video_ids(
                            channel_id, video_entries, now=cycle_time,
                        )
                    }
                    eligible_entries = {
                        video_id: entry
                        for video_id, entry in active_entries.items()
                        if isinstance(entry, dict)
                        and (
                            (
                                str(entry.get("last_processed_slot") or "").strip() != clean_schedule_slot
                                and _registry_entry_eligible_for_slot(entry, audio_types)
                            )
                            if clean_schedule_slot
                            else registry_work_due(entry, cycle_time, audio_types)
                        )
                    }
                    if not eligible_entries:
                        channel_result["reason"] = "Không có video Active để quét"
                        return

                    # Respect legacy whole-channel reservations. Current audio
                    # pages reserve videos individually and allow this scan.
                    channel_mutation_guard = get_audio_mutation_guard(channel_id)
                    if channel_mutation_guard.is_manually_locked():
                        channel_result["reason"] = "Tạm hoãn: kênh đang chạy tác vụ audio khác"
                        deferred_busy += _registered_language_count(eligible_entries)
                        logger.info(
                            "Audio auto-recovery deferred for channel={}: "
                            "manual audio flow has priority.",
                            channel_id,
                        )
                        return

                    video_ids = prioritized_registry_video_ids(
                        current_state or state,
                        channel_id,
                        eligible_entries,
                        reference_entries=active_entries,
                    )
                    channel_requires_refresh = False
                    try:
                        (
                            matches_by_video_id,
                            unresolved_video_ids,
                        ) = await _run_recovery_blocking(
                            _get_registered_video_scan_statuses,
                            channel_id,
                            video_ids,
                            video_scan_scope=scan_preferences["video_scan_scope"],
                        )
                        scanned_channels += 1
                    except Exception as exc:
                        channel_result["errors"] += len(video_ids)
                        channel_result["last_error"] = _recovery_channel_error(exc)
                        failed += len(video_ids)
                        unreadable.update(video_ids)
                        if _requires_channel_refresh(exc):
                            mark_channel_refresh_required(channel_id, exc, now=cycle_time)
                            channel_requires_refresh = True
                        logger.error(
                            "Audio auto-recovery could not check video visibility: "
                            "channel={} videos={} error={}",
                            channel_id,
                            ",".join(video_ids),
                            exc,
                        )
                        return

                    channel_result["scan_performed"] = True
                    expired_ids = _sync_channel_expirations(channel_id, cycle_time)
                    expired_video_ids = [video_id for video_id in video_ids if video_id in expired_ids]
                    matching_video_ids = _enabled_recovery_video_ids(channel_id, [
                        video_id
                        for video_id in video_ids
                        if matches_by_video_id.get(video_id) is True
                    ], now=cycle_time)
                    refreshed_state = get_audio_recovery_state()
                    matching_set = set(matching_video_ids)
                    active_after_scan = {
                        video_id: active_entries[video_id]
                        for video_id in _enabled_recovery_video_ids(
                            channel_id, active_entries, now=cycle_time,
                        )
                        if video_id in active_entries
                    }
                    matching_video_ids = prioritized_registry_video_ids(
                        refreshed_state,
                        channel_id,
                        {
                            video_id: eligible_entries[video_id]
                            for video_id in eligible_entries
                            if video_id in matching_set
                        },
                        reference_entries=active_after_scan,
                    )
                    outside_video_scope = [
                        video_id
                        for video_id in video_ids
                        if matches_by_video_id.get(video_id) is False and video_id not in expired_ids
                    ]
                    if clean_schedule_slot and outside_video_scope:
                        _mark_videos_processed_in_slot(
                            channel_id, outside_video_scope, clean_schedule_slot, cycle_time
                        )
                    deferred_video_scope += len(outside_video_scope)
                    deferred_visibility_unknown += len(unresolved_video_ids)
                    if outside_video_scope or unresolved_video_ids or expired_video_ids:
                        logger.info(
                            "Audio auto-recovery deferred videos: channel={} "
                            "outside_video_scope={} expired_20d={} visibility_unresolved={}",
                            channel_id,
                            len(outside_video_scope),
                            len(expired_video_ids),
                            len(unresolved_video_ids),
                        )
                    if not matching_video_ids:
                        channel_result["reason"] = (
                            "Chưa đọc được trạng thái công khai/lên lịch"
                            if unresolved_video_ids else
                            "Các video đăng ký đã quá 20 ngày công khai (đã tự động Deactive)"
                            if expired_video_ids and not outside_video_scope else
                            "Không có video phù hợp trong 20 ngày công khai (đã tự động Deactive video cũ)"
                            if expired_video_ids else
                            "Không có video đăng ký phù hợp loại video đã chọn"
                        )
                        return

                    if not is_audio_recovery_channel_enabled(channel_id):
                        scope_skipped_channel_ids.add(channel_id)
                        return

                    eligible_entries = {
                        video_id: eligible_entries[video_id]
                        for video_id in matching_video_ids
                    }
                    video_ids = matching_video_ids

                    # Caption recovery is intentionally narrower than audio recovery:
                    # only recently submitted tracks are monitored, and only an
                    # explicit YouTube ``failed`` status is updated. Missing tracks are
                    # never inserted here. This runs after the visibility filter so a
                    # draft or unscheduled private video cannot consume caption quota.
                    caption_result = await _monitor_failed_caption_tracks(
                        channel_id=channel_id,
                        entries=eligible_entries,
                        cycle_time=cycle_time,
                        continue_allowed=lambda channel_id=channel_id: (
                            not should_stop() and is_audio_recovery_channel_enabled(channel_id)
                        ),
                        video_continue_allowed=lambda video_id, channel_id=channel_id: (
                            is_audio_recovery_video_enabled(channel_id, video_id)
                        ),
                    )
                    captions_repaired += int(caption_result.get("repaired") or 0)
                    captions_failed += int(caption_result.get("failed") or 0)
                    caption_quota_by_channel[channel_id] = str(caption_result.get("quota_message") or "")
                    caption_quota_message = next(
                        (message for message in caption_quota_by_channel.values() if message), ""
                    )
                    _update_runtime_status(
                        captions_repaired=captions_repaired,
                        captions_failed=captions_failed,
                        caption_quota_message=caption_quota_message,
                    )

                    _update_runtime_status(
                        phase="scanning",
                        message=f"Đang quét audio kênh {channel_index}/{channel_total}",
                        video_id="",
                        language="",
                        _upload_progress=None,
                    )
                    video_ids = [
                        video_id
                        for video_id in video_ids
                        if (
                            (bool(audio_types) and bool(description_languages(eligible_entries[video_id])))
                            if clean_schedule_slot
                            else any(audio_work_due(eligible_entries[video_id], cycle_time, kind) for kind in audio_types)
                        )
                    ]
                    batch_size = update_audio_module._TRANSLATION_BATCH_SIZE
                    channel_actions: list[dict] = []
                    for start in range(0, len(video_ids), batch_size):
                        if should_stop():
                            break
                        if not is_audio_recovery_channel_enabled(channel_id):
                            scope_skipped_channel_ids.add(channel_id)
                            break
                        chunk = _enabled_recovery_video_ids(
                            channel_id, video_ids[start : start + batch_size], now=cycle_time,
                        )
                        if not chunk:
                            continue
                        try:
                            payload = await _run_recovery_blocking(
                                update_audio_module._get_video_translation_payload,
                                chunk,
                                channel_id,
                            )
                        except Exception as exc:
                            channel_result["errors"] += len(chunk)
                            channel_result["last_error"] = _recovery_channel_error(exc)
                            failed += len(chunk)
                            unreadable.update(chunk)
                            if _requires_channel_refresh(exc):
                                mark_channel_refresh_required(channel_id, exc, now=cycle_time)
                                channel_requires_refresh = True
                            logger.error(
                                "Audio auto-recovery could not scan channel={} videos={}: {}",
                                channel_id,
                                ",".join(chunk),
                                exc,
                            )
                            if channel_requires_refresh:
                                break
                            continue
                        chunk_entries = {video_id: eligible_entries[video_id] for video_id in chunk}
                        actions, unreadable_chunk, observations_by_type = build_registry_recovery_plan(
                            payload,
                            chunk_entries,
                            chunk,
                            audio_types,
                            cycle_time,
                            force_live_check=bool(clean_schedule_slot),
                        )
                        if clean_schedule_slot:
                            action_video_ids = {action["video_id"] for action in actions}
                            clean_video_ids = [
                                video_id
                                for video_id in chunk
                                if video_id not in unreadable_chunk and video_id not in action_video_ids
                            ]
                            if clean_video_ids:
                                _mark_videos_processed_in_slot(
                                    channel_id, clean_video_ids, clean_schedule_slot, cycle_time
                                )
                        channel_result["scanned_videos"] += len(chunk) - len(unreadable_chunk)
                        if unreadable_chunk:
                            channel_result["errors"] += len(unreadable_chunk)
                            channel_result["last_error"] = "YouTube chưa trả đủ dữ liệu audio"
                        for kind, observations in observations_by_type.items():
                            channel_result["processing_tracks"] += sum(
                                observed["state"] == "processing"
                                for languages in observations.values() for observed in languages.values()
                            )
                            stale_actions, _ = _record_description_observations(
                                channel_id=channel_id, requested_entries=chunk_entries,
                                observations=observations,
                                observed_at=float(now if now is not None else time.time()),
                                stale_after_seconds=stale_processing_seconds,
                                audio_content_type=kind,
                            )
                            processing_warnings.extend(stale_actions)
                            actions.extend(stale_actions)
                        sort_registry_actions(actions, chunk_entries, chunk)
                        confirmed_entries = (get_audio_recovery_state().get("entries") or {}).get(channel_id, {})
                        channel_result["healthy_skipped"] += sum(
                            registry_entry_complete(confirmed_entries.get(video_id) or {}, audio_types)
                            for video_id in chunk if video_id not in unreadable_chunk
                        )
                        _update_runtime_status(
                            processing_warning_count=sum(len(warnings) for warnings in warnings_by_channel.values())
                        )
                        channel_actions.extend(actions)
                        unreadable.update(unreadable_chunk)

                    if should_stop():
                        return
                    if channel_requires_refresh:
                        return

                    actions_by_video: dict[str, list[dict]] = {}
                    for action in channel_actions:
                        actions_by_video.setdefault(action["video_id"], []).append(action)

                    async def _process_single_video(video_id: str, actions: list[dict]) -> None:
                        nonlocal repaired, failed, deferred_busy, channel_requires_refresh
                        if should_stop() or channel_requires_refresh:
                            return
                        if not is_audio_recovery_channel_enabled(channel_id):
                            scope_skipped_channel_ids.add(channel_id)
                            return
                        if not is_audio_recovery_video_enabled(channel_id, video_id):
                            return

                        async with video_semaphore:
                            if should_stop() or channel_requires_refresh:
                                return
                            if not is_audio_recovery_channel_enabled(channel_id):
                                scope_skipped_channel_ids.add(channel_id)
                                return
                            if not is_audio_recovery_video_enabled(channel_id, video_id):
                                return

                            entry = eligible_entries.get(video_id) or {}
                            channel_mutation_guard = get_audio_mutation_guard(channel_id, video_id)
                            if channel_mutation_guard.locked():
                                channel_result["reason"] = f"Tạm hoãn: video {video_id} đang có tác vụ audio khác"
                                deferred_busy += len(actions)
                                logger.info(
                                    "Audio auto-recovery deferred for channel={} video={}: "
                                    "another audio mutation has priority.",
                                    channel_id,
                                    video_id,
                                )
                                return
                            temp_audio_path: Path | None = None
                            preparation_stage = "metadata"
                            preparation_started = time.monotonic()
                            video_owned_guard: VideoAudioMutationGuard | None = None
                            try:
                                _update_runtime_status(
                                    phase="preparing",
                                    message="Đang đọc thời lượng video từ YouTube",
                                    preparation_stage=preparation_stage,
                                    preparation_started_at=time.time(),
                                    _preparation_output_path=None,
                                    channel_id=channel_id,
                                    video_id=video_id,
                                    language="",
                                    repair_index=0,
                                    repair_total=len(actions),
                                    _upload_progress=None,
                                )
                                logger.info(
                                    "Audio auto-recovery preparation started: channel={} video={} stage=metadata",
                                    channel_id, video_id,
                                )
                                video_info = await _run_recovery_blocking(
                                    update_audio_module._get_video_info,
                                    video_id=video_id,
                                    channel_id=channel_id,
                                )
                                if video_info.duration_ms <= 0:
                                    raise RuntimeError("Chưa đọc được thời lượng video để chuẩn bị audio")
                                duration_seconds = video_info.duration_ms / 1000.0
                                audio_path = await _run_recovery_blocking(
                                    _resolve_registry_description_source, channel_id, video_id, entry,
                                    str(getattr(video_info, "title", "") or ""),
                                )
                                fresh_observations = {}
                                submitted_dubbed_languages = set()
                                failed_dubbed_languages = set()
                                with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as temp_file:
                                    temp_audio_path = Path(temp_file.name)
                                preparation_stage = "rendering"
                                _update_runtime_status(
                                    message="Đang tạo file MP3 cho video",
                                    preparation_stage=preparation_stage,
                                    _preparation_output_path=str(temp_audio_path),
                                )
                                logger.info(
                                    "Audio auto-recovery preparation stage: channel={} video={} stage=rendering "
                                    "metadata_seconds={:.1f}",
                                    channel_id, video_id, time.monotonic() - preparation_started,
                                )
                                await _run_recovery_blocking(
                                    multiply_audio,
                                    input_file=normalize_path(str(audio_path)),
                                    output_file=str(temp_audio_path),
                                    times=max(1, int(entry.get("repeat_times") or 1)),
                                    extra_minutes=max(0.0, float(entry.get("extra_minutes") or 0)),
                                    video_duration_seconds=duration_seconds,
                                )
                                logger.info(
                                    "Audio auto-recovery preparation finished: channel={} video={} elapsed_seconds={:.1f}",
                                    channel_id, video_id, time.monotonic() - preparation_started,
                                )

                                for action_index, action in enumerate(actions):
                                    if should_stop() or channel_requires_refresh:
                                        break
                                    if not is_audio_recovery_channel_enabled(channel_id):
                                        scope_skipped_channel_ids.add(channel_id)
                                        logger.info(
                                            "Audio auto-recovery stopped scheduling new tracks "
                                            "for deselected channel={}",
                                            channel_id,
                                        )
                                        break
                                    if not is_audio_recovery_video_enabled(channel_id, video_id):
                                        break
                                    language = action["language"]
                                    audio_content_type = action.get("audio_content_type", "descriptive")
                                    current_types = enabled_audio_types(get_audio_recovery_state())
                                    if audio_content_type not in current_types:
                                        continue
                                    track_label = "audio ngôn ngữ" if audio_content_type == "dubbed" else "âm thanh mô tả"
                                    if not channel_mutation_guard.acquire(blocking=False):
                                        channel_result["reason"] = f"Tạm hoãn: video {video_id} đang có tác vụ audio khác"
                                        deferred_busy += len(actions) - action_index
                                        logger.info(
                                            "Audio auto-recovery deferred for channel={}: "
                                            "another audio mutation has priority.",
                                            channel_id,
                                        )
                                        break
                                    video_owned_guard = channel_mutation_guard
                                    try:
                                        if (audio_content_type not in fresh_observations or action.get("track_ids")
                                                or (audio_content_type == "descriptive" and "dubbed" in current_types)):
                                            fresh_payload = await _run_recovery_blocking(
                                                update_audio_module._get_video_translation_payload,
                                                [video_id], channel_id,
                                            )
                                            fresh_entry = dict(entry)
                                            fresh_entry[track_state_prefix(audio_content_type) + "_completed_languages"] = []
                                            _, fresh_unreadable, current_observations = build_description_recovery_plan(
                                                fresh_payload, {video_id: fresh_entry}, [video_id], audio_content_type,
                                            )
                                            if fresh_unreadable:
                                                raise RuntimeError("YouTube không trả trạng thái audio mới nhất; chờ lượt tiếp theo")
                                            fresh_observations[audio_content_type] = current_observations
                                            _record_description_observations(
                                                channel_id=channel_id, requested_entries={video_id: entry},
                                                observations=current_observations,
                                                observed_at=float(now if now is not None else time.time()),
                                                stale_after_seconds=stale_processing_seconds,
                                                audio_content_type=audio_content_type,
                                            )
                                        observed = fresh_observations[audio_content_type].get(video_id, {}).get(language.casefold(), {})
                                        if audio_content_type == "descriptive" and "dubbed" in current_types:
                                            if language.casefold() in failed_dubbed_languages:
                                                continue
                                            _, _, normal_now = build_description_recovery_plan(
                                                fresh_payload, {video_id: {**entry, "dubbed_completed_languages": []}}, [video_id], "dubbed",
                                            )
                                            normal_observed = normal_now.get(video_id, {}).get(language.casefold(), {})
                                            normal_state = normal_observed.get("state")
                                            live_entry = (get_audio_recovery_state().get("entries") or {}).get(channel_id, {}).get(video_id, {})
                                            submitted = (language.casefold() in submitted_dubbed_languages
                                                         or (dubbed_upload_submitted(live_entry, language)
                                                             and normal_state in {"processing", "terminal"}))
                                            normal_accepted = normal_state == "healthy" or (
                                                normal_state == "processing" and not normal_observed.get("unconfirmed")
                                            )
                                            if not normal_accepted and not submitted:
                                                # The normal file must be uploaded, but its server-side
                                                # processing does not have to finish before its description.
                                                continue
                                        if observed.get("state") == "healthy":
                                            continue
                                        if observed.get("state") == "processing" and (
                                            action["reason"] != PROCESSING_WARNING_REASON
                                            or set(observed.get("track_ids") or []) != set(action.get("track_ids") or [])
                                        ):
                                            continue
                                        if should_stop() or not is_audio_recovery_video_enabled(channel_id, video_id) or channel_requires_refresh:
                                            break
                                        if audio_content_type not in enabled_audio_types(get_audio_recovery_state()):
                                            continue
                                        failed_description_ids = (
                                            observed.get("track_ids") or []
                                        ) if observed.get("state") == "terminal" else []
                                        upload_progress = {
                                            "sent": 0,
                                            "total": temp_audio_path.stat().st_size,
                                            "status": "deleting" if failed_description_ids else "starting",
                                        }
                                        _update_runtime_status(
                                            phase="uploading",
                                            message=(
                                                f"Đang bổ sung {track_label} "
                                                f"{action_index + 1}/{len(actions)}"
                                            ),
                                            channel_id=channel_id,
                                            video_id=video_id,
                                            language=language,
                                            repair_index=action_index + 1,
                                            repair_total=len(actions),
                                            repaired=repaired,
                                            failed=failed,
                                            _upload_progress=upload_progress,
                                        )
                                        logger.info(
                                            "Audio auto-recovery upload starting: channel={} video={} "
                                            "language={} type={} reason={} failed_track_ids={}",
                                            channel_id,
                                            video_id,
                                            language,
                                            audio_content_type,
                                            action["reason"],
                                            ",".join(failed_description_ids) or "none",
                                        )
                                        _record_description_attempt(
                                            channel_id, video_id, language, succeeded=None,
                                            message=f"Đang tải {track_label}",
                                            attempted_at=float(now if now is not None else time.time()),
                                            audio_content_type=audio_content_type,
                                            description_pair=audio_content_type == "dubbed" and "descriptive" in current_types,
                                        )
                                        if failed_description_ids:
                                            _update_runtime_status(message=f"Đang xóa và chờ YouTube xác nhận {track_label}: {language}")
                                            deletion_state = {}

                                            def delete_still_failed_track():
                                                latest_payload = update_audio_module._get_video_translation_payload([video_id], channel_id)
                                                _, unreadable_now, latest_observations = build_description_recovery_plan(
                                                    latest_payload,
                                                    {video_id: {**entry, track_state_prefix(audio_content_type) + "_completed_languages": []}},
                                                    [video_id], audio_content_type,
                                                )
                                                if unreadable_now:
                                                    raise RuntimeError("Không đọc được trạng thái mới nhất; giữ audio và chờ lượt sau")
                                                latest = latest_observations.get(video_id, {}).get(language.casefold(), {})
                                                deletion_state.update(observations=latest_observations,
                                                                      preserve=latest.get("state") in {"healthy", "processing"})
                                                if latest.get("state") != "terminal":
                                                    return 200
                                                return update_audio_module.delete_track_ids(
                                                    video_id, channel_id, latest.get("track_ids") or [],
                                                )

                                            await call_audio_update_with_retry(
                                                delete_still_failed_track,
                                                run_blocking=_run_recovery_blocking,
                                            )
                                            if deletion_state.get("preserve"):
                                                _record_description_observations(
                                                    channel_id=channel_id, requested_entries={video_id: entry},
                                                    observations=deletion_state["observations"],
                                                    observed_at=float(now if now is not None else time.time()),
                                                    stale_after_seconds=stale_processing_seconds,
                                                    audio_content_type=audio_content_type,
                                                )
                                                continue
                                            logger.info(
                                                "Audio auto-recovery deleted tracks: "
                                                "channel={} video={} language={} type={} track_ids={}",
                                                channel_id, video_id, language, audio_content_type,
                                                ",".join(failed_description_ids),
                                            )
                                        if should_stop() or not is_audio_recovery_channel_enabled(channel_id) or not is_audio_recovery_video_enabled(channel_id, video_id):
                                            break
                                        upload_progress["status"] = "starting"
                                        _update_runtime_status(message=f"Đang thêm {track_label}: {language}")
                                        upload_result = await call_audio_update_with_retry(
                                            lambda language=language: update_audio_module.add(
                                                id_video=video_id,
                                                channel_id=channel_id,
                                                file_name=str(temp_audio_path),
                                                language=language,
                                                data=None,
                                                progress=upload_progress,
                                                audio_content_type=audio_content_type,
                                            ),
                                            run_blocking=_run_recovery_blocking,
                                        )
                                        if upload_result == 200:
                                            repaired += 1
                                            channel_result["submitted"] += 1
                                            studio_state = upload_progress.get("studio_state")
                                            if studio_state in {"published", "processing"}:
                                                field = studio_state + "_submitted"
                                                channel_result[field] = channel_result.get(field, 0) + 1
                                        if audio_content_type == "dubbed":
                                            submitted_dubbed_languages.add(language.casefold())
                                        if action["reason"] == PROCESSING_WARNING_REASON:
                                            channel_result["processing_tracks"] = max(0, channel_result["processing_tracks"] - 1)
                                        _update_runtime_status(repaired=repaired)
                                        _record_description_attempt(
                                            channel_id,
                                            video_id,
                                            language,
                                            succeeded=True,
                                            message=(f"YouTube: {upload_progress['track_status']} "
                                                     f"(track={upload_progress.get('track_id', '')})"
                                                     if upload_progress.get("track_status") else action["reason"]),
                                            attempted_at=float(now if now is not None else time.time()),
                                            audio_content_type=audio_content_type,
                                            description_pair=audio_content_type == "dubbed" and "descriptive" in current_types,
                                        )
                                        logger.info(
                                            "Audio auto-recovery upload verified: channel={} video={} "
                                            "language={} type={} reason={} track_id={} status={}",
                                            channel_id,
                                            video_id,
                                            language,
                                            audio_content_type,
                                            action["reason"],
                                            upload_progress.get("track_id", "existing"),
                                            upload_progress.get("track_status", "existing"),
                                        )
                                    except Exception as exc:
                                        if audio_content_type == "dubbed":
                                            if upload_progress.get("registered") and (
                                                upload_progress.get("file_finalized") or upload_progress.get("server_rejected")
                                            ):
                                                # A completed ordinary upload can still be rejected
                                                # by processing. An explicit early server rejection
                                                # also leaves a registered dub; try its description
                                                # independently instead of blocking that repair.
                                                submitted_dubbed_languages.add(language.casefold())
                                            else:
                                                failed_dubbed_languages.add(language.casefold())
                                        channel_result["errors"] += 1
                                        channel_result["last_error"] = _recovery_channel_error(exc)
                                        failed += 1
                                        _update_runtime_status(
                                            failed=failed,
                                            last_error=f"{video_id} · {language} · {track_label}: {channel_result['last_error']}",
                                        )
                                        if _requires_channel_refresh(exc):
                                            mark_channel_refresh_required(
                                                channel_id, exc, now=cycle_time
                                            )
                                            channel_requires_refresh = True
                                        _record_description_attempt(
                                            channel_id,
                                            video_id,
                                            language,
                                            succeeded=False,
                                            message=str(exc),
                                            attempted_at=float(now if now is not None else time.time()),
                                            audio_content_type=audio_content_type,
                                        )
                                        logger.error(
                                            "Audio auto-recovery failed: channel={} video={} language={} type={} error={}",
                                            channel_id,
                                            video_id,
                                            language,
                                            audio_content_type,
                                            exc,
                                        )
                                        if channel_requires_refresh:
                                            break
                                    finally:
                                        channel_mutation_guard.release()
                                        video_owned_guard = None
                            except Exception as exc:
                                channel_result["errors"] += len(actions)
                                channel_result["last_error"] = _recovery_channel_error(exc)
                                if _requires_channel_refresh(exc):
                                    mark_channel_refresh_required(channel_id, exc, now=cycle_time)
                                    channel_requires_refresh = True
                                logger.error(
                                    "Audio auto-recovery preparation failed: channel={} video={} stage={} error={}",
                                    channel_id,
                                    video_id,
                                    preparation_stage,
                                    exc,
                                )
                                for action in actions:
                                    failed += 1
                                    _record_description_attempt(
                                        channel_id,
                                        video_id,
                                        action["language"],
                                        succeeded=False,
                                        message=str(exc),
                                        attempted_at=float(now if now is not None else time.time()),
                                        audio_content_type=action.get("audio_content_type", "descriptive"),
                                    )
                            finally:
                                if video_owned_guard is not None:
                                    video_owned_guard.release()
                                    video_owned_guard = None
                                if clean_schedule_slot:
                                    _mark_videos_processed_in_slot(
                                        channel_id, [video_id], clean_schedule_slot, cycle_time
                                    )
                                if temp_audio_path is not None:
                                    try:
                                        temp_audio_path.unlink(missing_ok=True)
                                    except OSError as exc:
                                        logger.warning("Could not remove recovery temp file {}: {}", temp_audio_path, exc)

                    if actions_by_video:
                        video_tasks = [
                            asyncio.create_task(_process_single_video(vid, acts))
                            for vid, acts in actions_by_video.items()
                        ]
                        video_results = await asyncio.gather(*video_tasks, return_exceptions=True)
                        for video_result in video_results:
                            if isinstance(video_result, BaseException):
                                channel_result["errors"] += 1
                                channel_result["last_error"] = _recovery_channel_error(video_result)
                                failed += 1
                                logger.error("Description recovery worker failed: channel={} error={}", channel_id, video_result)

                    if should_stop():
                        return
                except Exception as exc:
                    affected_videos = list(video_entries) if isinstance(video_entries, dict) else []
                    channel_result["errors"] += max(1, len(affected_videos))
                    channel_result["last_error"] = _recovery_channel_error(exc)
                    failed += max(1, len(affected_videos))
                    unreadable.update(affected_videos)
                    logger.exception("Audio auto-recovery channel failed: channel={} error={}", channel_id, exc)
                finally:
                    if owned_mutation_guard is not None:
                        owned_mutation_guard.release()
                    if should_stop():
                        channel_result["reason"] = "Đã dừng lượt quét"
                    _summarize_channel_result(channel_result)
                    channel_results[channel_id] = channel_result
                    _finish_channel_runtime_status(cycle_id, channel_id, channel_result)
                    _RECOVERY_WORKER_POOL.reset(pool_token)
                    _RUNTIME_CHANNEL_CONTEXT.reset(context_token)

        def save_cycle_result() -> dict:
            with _STATE_LOCK:
                latest = _load_state()
                preferences = _scan_preferences_from_state(latest)
                result = {
                    "repaired": repaired,
                    "failed": failed,
                    "processing_warnings": [
                        warning for warnings in warnings_by_channel.values() for warning in warnings
                    ],
                    "captions_repaired": captions_repaired,
                    "captions_failed": captions_failed,
                    "caption_quota_message": caption_quota_message,
                    "unreadable": sorted(set().union(*unreadable_by_channel.values())),
                    "scanned_channels": scanned_channels,
                    "channel_results": list(channel_results.values()),
                    "reauth_required": sorted(get_channel_refresh_alerts()),
                    "deferred_busy": deferred_busy,
                    "deferred_initial_grace": deferred_initial_grace,
                    "deferred_video_scope": deferred_video_scope,
                    "deferred_visibility_unknown": deferred_visibility_unknown,
                    "cancelled_by_clear": cancelled_by_clear,
                    "concurrency_mode": preferences["concurrency_mode"],
                    "scan_mode": preferences["scan_mode"],
                    "video_scan_scope": preferences["video_scan_scope"],
                    "scope_skipped_channel_ids": sorted(scope_skipped_channel_ids),
                    "schedule_slot": clean_schedule_slot,
                }
                latest["last_cycle_at"] = float(now if now is not None else time.time())
                latest["last_cycle_result"] = result
                state_manager.save_state(RECOVERY_STATE_NAME, latest)
                return result

        if stop_event is None:
            channel_group = asyncio.gather(*[
                asyncio.create_task(process_channel(index, channel_id, video_entries))
                for index, (channel_id, video_entries) in enumerate(entries_by_channel.items(), 1)
            ])
        else:
            channel_group = asyncio.create_task(_schedule_recovery_channels(
                process_channel, entries_by_channel, channel_results,
                stop_event=stop_event, should_stop=should_stop,
                on_complete=save_cycle_result,
                channel_concurrency=channel_concurrency,
                get_time=lambda: float(now if now is not None else time.time()),
                schedule_slot=clean_schedule_slot or None,
            ))
        try:
            await asyncio.shield(channel_group)
        except asyncio.CancelledError:
            # Blocking uploads keep running in their threads. Let the current
            # operation finish with its guard and temp file intact, and prevent
            # queued channels or subsequent tracks from starting.
            cycle_cancelled = True
            await channel_group
            save_cycle_result()
            raise

        result = save_cycle_result()
        logger.info(
            "Auto-recovery scan finished: audio_repaired={} audio_failed={} "
            "captions_repaired={} captions_failed={} unreadable={} processing_warnings={}.",
            repaired,
            failed,
            captions_repaired,
            captions_failed,
            len(result["unreadable"]),
            len(result["processing_warnings"]),
        )
        final_message = (
            f"Quét xong: đã gửi lại {repaired}, hoãn "
            f"{deferred_video_scope} video ngoài loại đã chọn, "
            f"{deferred_visibility_unknown} video chưa đọc được trạng thái, "
            f"lỗi {failed}; phụ đề failed đã sửa "
            f"{captions_repaired}, lỗi {captions_failed}"
        )
        return result
    except asyncio.CancelledError:
        final_message = "Đã dừng tự động quét audio"
        raise
    except Exception:
        final_message = "Vòng quét tự động gặp lỗi"
        raise
    finally:
        if worker_pool is not None:
            worker_pool.shutdown(wait=False, cancel_futures=True)
        with _RUNTIME_STATUS_LOCK:
            if _RUNTIME_STATUS.get("cycle_id") == cycle_id:
                _RUNTIME_STATUS.update(
                    active=False,
                    phase="idle",
                    _channel_jobs={},
                    message=final_message,
                    last_cycle_finished_at=time.time(),
                    video_id="",
                    language="",
                    repair_index=0,
                    repair_total=0,
                    repaired=repaired,
                    failed=failed,
                    processing_warning_count=sum(len(warnings) for warnings in warnings_by_channel.values()),
                    captions_repaired=captions_repaired,
                    captions_failed=captions_failed,
                    caption_quota_message=caption_quota_message,
                    deferred_video_scope=deferred_video_scope,
                    deferred_visibility_unknown=deferred_visibility_unknown,
                    _upload_progress=None,
                )


async def _monitor_loop(stop_event: asyncio.Event) -> None:
    """Run Auto Registry automatically only at 07:00 and 23:00 local time."""
    while not stop_event.is_set():
        now_ts = time.time()
        try:
            state = get_audio_recovery_state()
        except Exception:
            logger.exception("Could not load Auto Registry state in monitor loop")
            state = {"enabled": True, "last_scheduled_slot": ""}
        last_slot = str(state.get("last_scheduled_slot") or "").strip()
        due_slot = is_scheduled_slot_due(state, now=now_ts)
        next_at = next_scheduled_run_timestamp(now=now_ts, last_scheduled_slot=last_slot)
        _update_runtime_status(
            enabled=bool(state.get("enabled", True)),
            next_scheduled_run_at=next_at,
            last_scheduled_slot=last_slot,
        )
        if due_slot is not None:
            _record_scheduled_slot_started(due_slot, now_ts)
            try:
                await run_audio_recovery_cycle(
                    stop_event=stop_event,
                    schedule_slot=due_slot,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Unexpected audio auto-recovery monitor error for slot={}",
                    due_slot,
                )
            after_ts = time.time()
            _update_runtime_status(
                next_scheduled_run_at=next_scheduled_run_timestamp(
                    now=after_ts, last_scheduled_slot=due_slot
                ),
                last_scheduled_slot=due_slot,
            )
            if stop_event.is_set():
                break
            continue

        wait_seconds = min(
            MONITOR_SCHEDULE_POLL_SECONDS,
            max(MONITOR_IDLE_POLL_SECONDS, next_at - now_ts),
        )
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=wait_seconds)
        except asyncio.TimeoutError:
            continue


def start_audio_recovery_monitor() -> None:
    """Start one client-independent monitor for the current app process."""
    global _MONITOR_TASK, _MONITOR_STOP
    if _MONITOR_TASK is not None and not _MONITOR_TASK.done():
        return
    try:
        import_add_audio_flow_recovery_state()
    except Exception:
        # A damaged legacy page snapshot must not prevent the monitor from
        # protecting entries which are already in the recovery registry.
        logger.exception("Could not import legacy Add Audio Flow recovery state")
    state = get_audio_recovery_state()
    last_slot = str(state.get("last_scheduled_slot") or "").strip()
    next_at = next_scheduled_run_timestamp(last_scheduled_slot=last_slot)
    _MONITOR_STOP = asyncio.Event()
    _MONITOR_TASK = asyncio.create_task(
        _monitor_loop(_MONITOR_STOP), name="audio-auto-recovery"
    )
    _update_runtime_status(
        enabled=bool(state.get("enabled", True)),
        monitor_running=True,
        phase="idle",
        message="Auto Registry theo lịch 07:00 & 23:00 hàng ngày",
        next_scheduled_run_at=next_at,
        last_scheduled_slot=last_slot,
    )
    logger.info(
        "Audio auto-recovery monitor is running (scheduled daily at 07:00 and 23:00; single pass per video)."
    )


def stop_audio_recovery_monitor() -> None:
    global _MONITOR_TASK, _MONITOR_STOP
    if _MONITOR_STOP is not None:
        _MONITOR_STOP.set()
    if _MONITOR_TASK is not None and not _MONITOR_TASK.done():
        _MONITOR_TASK.cancel()
    _MONITOR_TASK = None
    _MONITOR_STOP = None
    _update_runtime_status(
        monitor_running=False,
        active=False,
        phase="stopped",
        message="Tự động khôi phục audio đã dừng",
        _upload_progress=None,
    )
