# RECOVERED: partial depyo recovery; unresolved regions marked below
import asyncio, tempfile, threading, time
from pathlib import Path
from typing import Awaitable, Callable, Iterable, TypeVar
from loguru import logger
from nicegui import context, ui
from src.audio_description_recovery import AUDIO_CONTENT_TYPES, enabled_audio_types
from src.audio_recovery import (
    _is_currently_public_video,
    _is_currently_scheduled_video,
    get_audio_mutation_guard,
    invalidate_description_completion,
    register_audio_recovery,
    register_caption_monitor,
)
from src.channel_groups import (
    ALL_GMAILS,
    channel_gmail,
    filter_channels_by_gmail,
    gmail_filter_options,
)
from src.audio_batch_matcher import (
    AudioBatchMatchResult,
    build_audio_rename_plan,
    execute_audio_rename_plan,
    match_audio_files,
    match_audio_files_by_title,
    match_audio_files_sequentially,
)
from src.audio_language import (
    audio_error_message,
    call_audio_update_with_retry,
    invalid_language_codes,
    parse_language_codes,
)
from src.audio_video_scan import (
    DEFAULT_RECENT_VIDEO_LIMIT,
    LIMITED_VIDEO_SCAN_SCOPES,
    MAX_RECENT_VIDEO_LIMIT,
    VIDEO_SCAN_SCOPES,
    VIDEO_SCAN_SCOPE_LABELS,
    VIDEO_SCAN_SCOPE_OPTIONS,
    _fetch_all_channel_videos,
    _fetch_channel_videos,
    _normalize_recent_video_limit,
)
from src.module.audio_module import update_audio_module
from src.module.list_videos_module import list_videos_module
from src.module.model import Video
from src.state_manager import state_manager
from src.video_scan_dates import (
    DEFAULT_SCAN_DATE_TYPE, normalize_scan_date_type, normalize_scan_start_date,
    scan_date_label, scan_today, validate_scan_start_date,
)
from src.subtitle_generation import (
    DEFAULT_SUBTITLE_MODEL,
    persist_video_source_srt,
    render_source_srt,
)
from src.task_runtime import (
    TaskRunContext,
    TaskStopped,
    activate_run_context,
    check_stopped,
    create_run_context,
    current_run_context,
    reset_run_context,
)
from src.utils import get_channels_info, multiply_audio, normalize_path, validate_path_text
from src.youtube_caption_api import (
    CaptionAuthenticationError,
    CaptionQuotaExceededError,
    authorize_caption_channel,
    find_caption_oauth_client,
    get_caption_quota_status,
    has_caption_oauth,
    prepare_source_caption,
    publish_translated_caption,
)
from web.components.common import create_scan_date_input, create_scan_date_type_select, select_directory
from web.theme import app_card, page_header, section_header


_T = TypeVar("_T")
# This lock represents only the manual page job. Automatic recovery uses the
# shared mutation guard, but its read-only scan must not make restored manual
# checkpoints look like a live job in another browser tab.
_ADD_AUDIO_RUN_GUARD = threading.Lock()
_ADD_AUDIO_BACKGROUND_TASKS: set[asyncio.Task] = set()
_ACTIVE_AUDIO_RUNS: dict[str, "_AudioRunControl"] = {}
_ACTIVE_AUDIO_RUNS_LOCK = threading.RLock()
DEFAULT_AUDIO_UPLOAD_CONCURRENCY = 3
MIN_AUDIO_UPLOAD_CONCURRENCY = 3
MAX_AUDIO_UPLOAD_CONCURRENCY = 5
_AUDIO_UPLOAD_CONCURRENCY_MODE = "delete_then_add_parallel_v2"
AUDIO_SCAN_FILTERS = {
    "needs_audio": "Audio lỗi hoặc trống",
    "missing_description": "Thiếu hoặc lỗi âm thanh mô tả",
}


class _AudioRunControl:
    """Own the resources and locks of exactly one manual audio run."""

    def __init__(self) -> None:
        self.context: TaskRunContext = create_run_context("audio_delete_and_add")
        self.task: asyncio.Task | None = None
        self._locks: list[object] = []
        self._lock = threading.RLock()

    def own_lock(self, lock: object) -> None:
        with self._lock:
            if lock not in self._locks:
                self._locks.append(lock)

    def release_lock(self, lock: object) -> None:
        with self._lock:
            if lock not in self._locks:
                return
            self._locks.remove(lock)
        try:
            lock.release()
        except RuntimeError:
            logger.warning("Audio run lock was already released")

    def release_all_locks(self) -> None:
        with self._lock:
            locks = list(reversed(self._locks))
            self._locks.clear()
        for lock in locks:
            try:
                lock.release()
            except RuntimeError:
                logger.warning("Audio run lock was already released")

    def request_stop(self) -> None:
        self.context.request_stop()


def _current_audio_run_control() -> _AudioRunControl | None:
    run_context = current_run_context()
    if run_context is None:
        return None
    with _ACTIVE_AUDIO_RUNS_LOCK:
        return _ACTIVE_AUDIO_RUNS.get(run_context.run_id)


def _own_audio_run_lock(lock: object) -> None:
    control = _current_audio_run_control()
    if control is not None:
        control.own_lock(lock)


def _release_audio_run_lock(lock: object) -> None:
    control = _current_audio_run_control()
    if control is not None:
        control.release_lock(lock)
        return
    try:
        lock.release()
    except RuntimeError:
        logger.warning("Audio run lock was already released")


async def _run_controlled_audio_job(job: Awaitable[None]) -> None:
    """Run an audio-page job with independently stoppable owned resources."""
    control = _AudioRunControl()
    control.task = asyncio.current_task()
    with _ACTIVE_AUDIO_RUNS_LOCK:
        _ACTIVE_AUDIO_RUNS[control.context.run_id] = control
    token = activate_run_context(control.context)
    try:
        check_stopped()
        await job
    except TaskStopped:
        logger.info("Audio page run {} was stopped", control.context.run_id)
    finally:
        # This outer cleanup also covers validation/UI exceptions which occur
        # outside the workflow's own try/finally block.
        control.context.cleanup()
        control.release_all_locks()
        reset_run_context(token)
        with _ACTIVE_AUDIO_RUNS_LOCK:
            _ACTIVE_AUDIO_RUNS.pop(control.context.run_id, None)


def _request_active_audio_runs_stop() -> list[_AudioRunControl]:
    """Signal only audio-page runs; automatic recovery is never included."""
    with _ACTIVE_AUDIO_RUNS_LOCK:
        controls = list(_ACTIVE_AUDIO_RUNS.values())
    for control in controls:
        control.request_stop()
    return controls


async def _stop_active_audio_runs() -> int:
    """Stop audio-page workers and wait until every owned lock is released."""
    controls = _request_active_audio_runs_stop()
    current_task = asyncio.current_task()
    tasks = [
        control.task
        for control in controls
        if control.task is not None and control.task is not current_task
    ]
    if tasks:
        await asyncio.gather(
            *(asyncio.shield(task) for task in tasks),
            return_exceptions=True,
        )

    # Recover a stale manual-only guard left by an older interrupted build.
    # Never touch per-channel mutation guards because Auto Registry can own one.
    with _ACTIVE_AUDIO_RUNS_LOCK:
        has_active_runs = bool(_ACTIVE_AUDIO_RUNS)
    if (
        not has_active_runs
        and not _ADD_AUDIO_BACKGROUND_TASKS
        and _ADD_AUDIO_RUN_GUARD.locked()
    ):
        try:
            _ADD_AUDIO_RUN_GUARD.release()
            logger.warning("Released an orphaned manual add-audio guard")
        except RuntimeError:
            pass
    return len(controls)


def _clear_audio_ui_workflow_data(
    video_ids_state: dict,
    *page_state_mappings: dict,
) -> None:
    """Clear only the current page and its persisted workflow checkpoint.

    The automatic recovery registry is deliberately not accepted by this
    helper. Resetting the form must never unregister videos from background
    recovery for this or any other channel.
    """
    video_ids_state["ids"] = []
    for mapping in page_state_mappings:
        mapping.clear()


def _best_effort_ui(
    action: str,
    callback: Callable[[], object],
    *,
    is_available: Callable[[], bool] = lambda: True,
) -> bool:
    if not is_available():
        return False
    try:
        callback()
        return True
    except Exception as exc:
        logger.warning("Audio UI action '{}' was skipped: {}", action, exc)
        return False


async def _run_sequentially_isolated(
    items: Iterable[_T],
    process_item: Callable[[_T], Awaitable[None]],
    on_error: Callable[[_T, Exception], None],
    *,
    stop_on_error: Callable[[Exception], bool] | None = None,
) -> list[tuple[_T, Exception]]:
    failures: list[tuple[_T, Exception]] = []
    for item in items:
        check_stopped()
        try:
            await process_item(item)
        except TaskStopped:
            raise
        except Exception as exc:
            failures.append((item, exc))
            on_error(item, exc)
            if stop_on_error is not None and stop_on_error(exc):
                raise
    return failures


async def _run_concurrently_isolated(
    items: Iterable[_T],
    process_item: Callable[[_T], Awaitable[None]],
    on_error: Callable[[_T, Exception], None],
    *,
    max_concurrency: int,
    stop_on_error: Callable[[Exception], bool] | None = None,
    can_start: Callable[[_T], bool] | None = None,
) -> list[tuple[_T, Exception]]:
    """Process independent videos concurrently while isolating item failures."""
    pending = list(items)
    if not pending:
        return []

    queue: asyncio.Queue = asyncio.Queue()
    for item in pending:
        queue.put_nowait(item)
    failures: list[tuple[_T, Exception]] = []
    fatal_errors: list[Exception] = []

    async def worker() -> None:
        while not fatal_errors:
            try:
                check_stopped()
            except TaskStopped as exc:
                fatal_errors.append(exc)
                return
            if queue.empty():
                return
            item_found = False
            for _ in range(queue.qsize()):
                item = queue.get_nowait()
                if can_start is None or can_start(item):
                    item_found = True
                    break
                queue.task_done()
                queue.put_nowait(item)
            if not item_found:
                await asyncio.sleep(0.25)
                continue
            try:
                await process_item(item)
            except TaskStopped as exc:
                fatal_errors.append(exc)
            except Exception as exc:
                failures.append((item, exc))
                on_error(item, exc)
                if stop_on_error is not None and stop_on_error(exc):
                    fatal_errors.append(exc)
            finally:
                queue.task_done()

    worker_count = min(_clamp_upload_concurrency(max_concurrency), len(pending))
    await asyncio.gather(*(worker() for _ in range(worker_count)))
    if fatal_errors:
        raise fatal_errors[0]
    return failures


def _consume_background_audio_task(task: asyncio.Task) -> None:
    """Keep detached jobs alive and consume their final exception."""
    _ADD_AUDIO_BACKGROUND_TASKS.discard(task)
    if task.cancelled():
        logger.warning("Detached delete/add audio job was cancelled")
        return
    try:
        task.result()
    except Exception as exc:
        logger.exception("Detached delete/add audio job failed: {}", exc)


async def _run_client_independent(job: Awaitable[None]) -> None:
    """Let backend processing survive a browser/NiceGUI client cancellation."""
    task = asyncio.create_task(_run_controlled_audio_job(job))
    _ADD_AUDIO_BACKGROUND_TASKS.add(task)
    task.add_done_callback(_consume_background_audio_task)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        # A page reconnect or JavaScript timeout may cancel the client event.
        # Keep the guarded backend task alive so it can persist its checkpoints.
        logger.warning(
            "Audio page client task was cancelled; backend job continues detached"
        )


async def _run_in_target_slot(container: object, job: Awaitable[None]) -> None:
    """Keep NiceGUI's target slot available inside a detached backend task."""
    with container:
        await job


def _clamp_upload_concurrency(value: object) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = DEFAULT_AUDIO_UPLOAD_CONCURRENCY
    return max(MIN_AUDIO_UPLOAD_CONCURRENCY, min(MAX_AUDIO_UPLOAD_CONCURRENCY, parsed))


def _restore_audio_performance_settings(saved: dict | None) -> tuple[dict, bool]:
    """Migrate the former forced-serial setting without overriding later choices."""
    settings = dict(saved or {})
    migrated = settings.get("mode") != _AUDIO_UPLOAD_CONCURRENCY_MODE
    if migrated:
        settings["max_concurrency"] = DEFAULT_AUDIO_UPLOAD_CONCURRENCY
        settings["mode"] = _AUDIO_UPLOAD_CONCURRENCY_MODE
    normalized = _clamp_upload_concurrency(settings.get("max_concurrency"))
    changed = migrated or normalized != settings.get("max_concurrency")
    settings["max_concurrency"] = normalized
    return settings, changed


def _upload_progress_summary(
    progress_items: Iterable[dict], *, now: float | None = None
) -> str:
    snapshots = [dict(item) for item in progress_items]
    if not snapshots:
        return ""
    timestamp = time.monotonic() if now is None else now
    sent = sum(max(0, int(item.get("sent") or 0)) for item in snapshots)
    total = sum(max(0, int(item.get("total") or 0)) for item in snapshots)
    speed = 0.0
    for item in snapshots:
        started_at = float(item.get("started_at") or timestamp)
        elapsed = max(0.001, timestamp - started_at)
        speed += max(0, int(item.get("sent") or 0)) / elapsed
    sent_mb = sent / (1024 * 1024)
    total_mb = total / (1024 * 1024)
    speed_mb = speed / (1024 * 1024)
    percent = sent / total * 100 if total else 0.0
    retrying = sum(item.get("status") == "retrying" for item in snapshots)
    retry_text = f" · đang thử lại {retrying}" if retrying else ""
    eta_text = ""
    if speed > 0 and total > sent:
        remaining_seconds = max(1, int((total - sent) / speed))
        if remaining_seconds >= 60:
            eta_text = f" · còn khoảng {(remaining_seconds + 59) // 60} phút"
        else:
            eta_text = f" · còn khoảng {remaining_seconds} giây"
    return (
        f"{len(snapshots)} luồng tải · {sent_mb:.1f}/{total_mb:.1f} MB "
        f"({percent:.0f}%) · {speed_mb:.1f} MB/s{eta_text}{retry_text}"
    )


def _is_youtube_auth_error(exc: BaseException) -> bool:
    if getattr(exc, "status_code", None) == 401:
        return True
    message = str(exc).casefold()
    return "http 401" in message or "authentication credential" in message


def _is_public_video(video: object) -> bool:
    return _is_currently_public_video(video)


def _draft_status_is_draft(value: object) -> bool:
    """Recognize Studio draftStatus variants without treating PRIVATE as draft."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    if isinstance(value, dict):
        for key in ("isDraft", "is_draft"):
            if key in value:
                return _draft_status_is_draft(value[key])
        return any(
            _draft_status_is_draft(value[key])
            for key in ("draftStatus", "draftState", "status", "state", "value")
            if key in value
        )
    if not isinstance(value, str):
        return False
    normalized = "".join(ch for ch in value.upper() if ch.isalnum())
    if not normalized or normalized in {"0", "FALSE", "NONE", "PUBLISHED"}:
        return False
    if any(
        marker in normalized
        for marker in ("NOTDRAFT", "NONDRAFT", "STATUSNONE", "STATEPUBLISHED")
    ):
        return False
    return normalized in {"1", "TRUE", "DRAFT"} or normalized.endswith(
        ("STATUSDRAFT", "STATEDRAFT")
    )


def _is_draft_video(video: object) -> bool:
    return _draft_status_is_draft(
        getattr(video, "draft_status", "")
    ) or _draft_status_is_draft(getattr(video, "video_status", ""))


def _select_videos_by_ids(videos: Iterable[Video], video_ids: Iterable[str]):
    """Select channel videos in the exact order of the active ID source."""
    by_id = {video.id: video for video in videos if video.id}
    selected = []
    missing = []
    for video_id in dict.fromkeys(video_id for video_id in video_ids if video_id):
        video = by_id.get(video_id)
        if video is None:
            missing.append(video_id)
        else:
            selected.append(video)
    return selected, missing


def _select_terminal_repair_actions(
    targets: dict | None,
    video_ids: Iterable[str],
    selected_languages: Iterable[str],
) -> dict[str, list[dict]]:
    """Resolve scanned failures or missing audio to configured languages."""
    configured = {
        str(language or "").strip().casefold(): str(language or "").strip()
        for language in selected_languages
        if str(language or "").strip()
    }
    selected: dict[str, list[dict]] = {}
    raw_targets = targets if isinstance(targets, dict) else {}
    for video_id in dict.fromkeys(str(value or "").strip() for value in video_ids):
        if not video_id:
            continue
        scanned_actions = raw_targets.get(video_id) or []
        if any(
            isinstance(action, dict)
            and action.get("reason") == "missing"
            and not action.get("language")
            for action in scanned_actions
        ):
            selected[video_id] = [
                {"language": language, "track_ids": [], "reason": "missing"}
                for language in configured.values()
            ]
            if not selected[video_id]:
                selected.pop(video_id)
            continue
        actions: list[dict] = []
        seen_languages: set[str] = set()
        for action in scanned_actions:
            if not isinstance(action, dict):
                continue
            scanned_language = str(action.get("language") or "").strip()
            language_key = scanned_language.casefold()
            configured_language = configured.get(language_key)
            if not configured_language or language_key in seen_languages:
                continue
            seen_languages.add(language_key)
            actions.append(
                {
                    **action,
                    "language": configured_language,
                    "track_ids": list(
                        dict.fromkeys(
                            str(track_id or "").strip()
                            for track_id in action.get("track_ids") or []
                            if str(track_id or "").strip()
                        )
                    ),
                    "reason": action.get("reason") or "terminal",
                }
            )
        if actions:
            selected[video_id] = actions
    return selected


def _video_snapshot(video: Video) -> dict:
    return {
        "id": video.id,
        "channel_id": video.channel_id,
        "title": video.title,
        "duration_ms": video.duration_ms,
        "privacy": video.privacy,
        "video_status": video.video_status,
        "copyright_check_status": video.copyright_check_status,
        "draft_status": video.draft_status,
        "time_created_seconds": video.time_created_seconds,
        "time_published_seconds": video.time_published_seconds,
        "scheduled_publishing_details": video.scheduled_publishing_details,
        "visibility": video.visibility,
        "view_count": int(getattr(video, "view_count", 0) or 0),
    }


def _video_from_snapshot(snapshot: dict) -> Video:
    return Video(
        id=str(snapshot.get("id") or ""),
        channel_id=str(snapshot.get("channel_id") or ""),
        title=str(snapshot.get("title") or ""),
        description=str(snapshot.get("description") or ""),
        thumbnail=str(snapshot.get("thumbnail") or ""),
        duration_ms=int(snapshot.get("duration_ms") or 0),
        privacy=str(snapshot.get("privacy") or ""),
        video_status=str(snapshot.get("video_status") or ""),
        copyright_check_status=str(snapshot.get("copyright_check_status") or ""),
        draft_status=snapshot.get("draft_status", ""),
        time_created_seconds=snapshot.get("time_created_seconds", ""),
        time_published_seconds=snapshot.get("time_published_seconds", ""),
        scheduled_publishing_details=snapshot.get("scheduled_publishing_details", ""),
        visibility=snapshot.get("visibility", ""),
        view_count=int(snapshot.get("view_count") or 0),
    )


def _remember_audio_path_history(
    history: dict, channel_id: str | None, mappings: dict
) -> int:
    """Persist reusable video-to-audio mappings beyond the active scan list."""
    if not channel_id:
        return 0
    bucket = history.get(channel_id)
    if not isinstance(bucket, dict):
        bucket = {}
        history[channel_id] = bucket
    remembered = 0
    for video_id, path in mappings.items():
        clean_id = str(video_id or "").strip()
        clean_path = str(path or "").strip()
        if clean_id and clean_path:
            bucket[clean_id] = clean_path
            remembered += 1
    return remembered


def _restore_audio_path_history(
    history: dict, channel_id: str | None, video_ids: Iterable[str]
) -> dict[str, str]:
    """Return saved paths for videos which reappear in an error scan."""
    bucket = history.get(channel_id) if channel_id else None
    if not isinstance(bucket, dict):
        return {}
    restored = {}
    for video_id in video_ids:
        clean_id = str(video_id or "").strip()
        clean_path = str(bucket.get(clean_id) or "").strip()
        if clean_id and clean_path:
            restored[clean_id] = clean_path
    return restored


def _cleanup_temp_audio_file(path: Path | None) -> None:
    if path is None:
        return
    try:
        if path.exists():
            path.unlink()
    except Exception as exc:
        logger.warning("Failed to clean up temporary file {}: {}", path, exc)


def _restore_language_statuses(
    statuses: dict | None, *, reset_processing: bool
) -> dict:
    """Keep completed languages and retry only work interrupted by a process exit."""
    restored = {
        video_id: dict(language_statuses)
        for video_id, language_statuses in (statuses or {}).items()
        if isinstance(language_statuses, dict)
    }
    if reset_processing:
        for language_statuses in restored.values():
            for language, status in language_statuses.items():
                if status == "processing":
                    language_statuses[language] = "pending"
    return restored


def _restore_cleanup_statuses(
    statuses: dict | None, *, reset_processing: bool
) -> dict:
    """Restore per-video delete checkpoints and retry interrupted cleanup."""
    restored = dict(statuses or {})
    if reset_processing:
        for video_id, status in restored.items():
            if status == "processing":
                restored[video_id] = "pending"
    return restored


def _audio_workflow_signature(
    *,
    channel_id: str,
    audio_path: str,
    languages: Iterable[str],
    repeat_times: int,
    extra_minutes: float,
    selective_repair: bool = False,
    repair_track_ids: Iterable[str] = (),
    description_only: bool = False,
) -> dict:
    """Describe inputs which require a fresh delete-before-add run."""
    signature = {
        "channel_id": channel_id,
        "audio_path": audio_path.strip(),
        "languages": list(languages),
        "repeat_times": int(repeat_times),
        "extra_minutes": float(extra_minutes),
        "selective_repair": bool(selective_repair),
        "repair_track_ids": list(repair_track_ids),
    }
    if description_only:
        signature["description_only"] = True
    return signature


def create_channel_selection(channels, on_channel_select):
    """Create a channel selection interface similar to studio page"""
    selected_channel = {"id": None}
    selected_gmail = {"value": ALL_GMAILS}

    def handle_gmail_change(event):
        new_gmail = event.value
        old_gmail = selected_gmail["value"]
        if new_gmail == old_gmail:
            return
        visible_ids = {
            channel.id for channel in filter_channels_by_gmail(channels, new_gmail)
        }
        if selected_channel["id"] and selected_channel["id"] not in visible_ids:
            if on_channel_select(None) is False:
                gmail_select.value = old_gmail
                return
            selected_channel["id"] = None
        selected_gmail["value"] = new_gmail
        refresh_channel_display()

    def handle_channel_click(channel_id):
        new_channel_id = None if selected_channel["id"] == channel_id else channel_id
        # Callers can decline a change while their background job owns the
        # persisted configuration.  In that case keep this visual selector in
        # sync with the real state as well.
        if on_channel_select(new_channel_id) is False:
            return
        selected_channel["id"] = new_channel_id
        refresh_channel_display()

    def refresh_channel_display():
        channels_container.clear()
        with channels_container:
            if not channels:
                ui.label("Không có kênh nào. Hãy thêm kênh trước.").classes("text-muted italic")
                return
            for channel_data in filter_channels_by_gmail(channels, selected_gmail["value"]):
                name = channel_data.name
                avatar = channel_data.img_src
                cid = channel_data.id
                is_selected = selected_channel["id"] == cid
                card_classes = "app-channel-card"
                if is_selected:
                    card_classes += " app-channel-card--selected"

                def create_channel_click_handler(channel_id):
                    def channel_click_handler():
                        handle_channel_click(channel_id)

                    return channel_click_handler

                with ui.card().classes(card_classes).on("click", create_channel_click_handler(cid)):
                    with ui.row().classes("items-center gap-2 w-full"):
                        if avatar:
                            ui.image(avatar).classes("w-6 h-6 rounded-full")
                        else:
                            ui.icon("o_account_circle").classes("text-xl text-disabled")
                        with ui.column().classes("gap-0 flex-1 min-w-0"):
                            ui.label(name).classes("text-label-m font-medium text-ink truncate w-full")
                            ui.label(channel_gmail(channel_data) or "Chưa xác định Gmail").classes(
                                "text-2xs text-muted truncate w-full"
                            )
                        if is_selected:
                            ui.icon("check_circle").classes("text-brand text-sm")

    with app_card(classes="audio-add-section"):
        ui.label("Chọn kênh").classes("app-section-title")
        ui.label("Kênh sở hữu các video cần cập nhật audio.").classes("app-section-copy")
        gmail_select = ui.select(
            gmail_filter_options(channels),
            value=ALL_GMAILS,
            label="Lọc kênh theo Gmail đã quét",
            on_change=handle_gmail_change,
        ).props("outlined dense options-dense").classes("w-full max-w-sm mb-3")
        if any(not channel_gmail(channel) for channel in channels):
            ui.label(
                "Kênh cũ chưa có Gmail: vào Tài khoản & kênh → Quét Gmail để cập nhật."
            ).classes("text-label-m text-muted mb-2")
        channels_container = ui.row().classes("gap-2 flex-wrap")
        refresh_channel_display()
    return selected_channel, refresh_channel_display
def create_add_audio_page(*, delete_existing: bool = True):
    state_key = "audio_add" if delete_existing else "audio_add_only"
    task_title = "Xóa & thêm audio" if delete_existing else "Thêm audio"
    start_label = "Bắt đầu xóa & thêm audio" if delete_existing else "Bắt đầu thêm audio"
    try:
        page_client = context.client
    except RuntimeError:
        page_client = None
    ui_available = {"value": True}

    def client_is_alive() -> bool:
        return (
            ui_available["value"]
            and page_client is not None
            and not getattr(page_client, "_deleted", False)
        )

    def best_effort_ui(action: str, callback: Callable[[], object]) -> bool:
        return _best_effort_ui(action, callback, is_available=client_is_alive)

    def mark_client_unavailable() -> None:
        ui_available["value"] = False

    if page_client is not None:
        page_client.on_disconnect(mark_client_unavailable)

    selected_channel = {"id": None}
    selected_languages = {"languages": []}
    channels = get_channels_info()
    video_ids_state = {"ids": []}
    id_to_path = {}
    video_titles = {}
    auto_match_info = {}
    video_processing_status = {}
    video_processing_errors = {}
    video_description_status = {}
    video_description_errors = {}
    video_caption_status = {}
    video_caption_errors = {}
    video_caption_sources = {}
    video_caption_signatures = {}
    video_cleanup_status = {}
    delete_requested = {}
    video_workflow_signatures = {}
    audio_path_history = {}
    repeat_settings = {"times": 2, "extra_minutes": 0}
    audio_type_settings = {"audio_content_types": list(AUDIO_CONTENT_TYPES)}
    performance_settings = {
        "max_concurrency": DEFAULT_AUDIO_UPLOAD_CONCURRENCY,
        "mode": _AUDIO_UPLOAD_CONCURRENCY_MODE,
    }
    subtitle_settings = {
        "enabled": False,
        "oauth_client_json": "",
        "model": DEFAULT_SUBTITLE_MODEL,
    }
    caption_oauth_runtime = {
        "running": False,
        "attempted_channels": set(),
    }
    caption_oauth_actions = {"connect": None}
    batch_scan_state = {
        "music_folder": "",
        "recursive": True,
        "duration_tolerance": 2.0,
        "result_channel": None,
        "summary": {},
        "issues": [],
        "extra_files": [],
    }
    video_source_state = {
        "mode": "manual",
        "manual_ids": [],
        "failed_channel": None,
        "failed_videos": [],
        "failed_targets": {},
        "scan_total": 0,
        "scan_skipped": 0,
        "scan_scope": "all",
        "audio_filter": "needs_audio",
        "scan_start_date": "",
        "scan_date_type": DEFAULT_SCAN_DATE_TYPE,
        "recent_limit": DEFAULT_RECENT_VIDEO_LIMIT,
        "last_scan_scope": None,
        "last_scan_limit": None,
        "last_scan_start_date": "",
        "last_scan_end_date": None,
        "last_scan_date_type": "uploaded",
    }
    right_panel_container = None
    scan_preview_container = None
    video_source_status_container = None
    scan_runtime = {"running": False, "task": None}
    right_panel_refresh = {"last": 0.0}
    suppress_autosave = {"value": False}
    ui_refs = {
        "ids_textarea": None,
        "language_input": None,
        "times_input": None,
        "minutes_input": None,
        "refresh_channel_display": None,
        "refresh_language_chips": None,
        "concurrency_input": None,
        "music_folder_input": None,
        "recursive_switch": None,
        "scan_button": None,
        "title_button": None,
        "sequential_button": None,
        "rename_button": None,
        "duration_tolerance_input": None,
        "video_source_toggle": None,
        "failed_video_scan_button": None,
        "scan_scope_toggle": None,
        "audio_filter_toggle": None,
        "recent_limit_input": None,
        "scan_start_date_input": None,
        "scan_date_type_select": None,
        "subtitle_switch": None,
        "dubbed_switch": None,
        "description_switch": None,
        "caption_oauth_status": None,
    }

    def configuration_change_blocked() -> bool:
        """Do not let a form edit overwrite a checkpoint owned by a live run."""
        if _ADD_AUDIO_RUN_GUARD.locked():
            best_effort_ui(
                "notify locked add-audio configuration",
                lambda: ui.notify(
                    "Tác vụ audio đang chạy; chưa thể thay đổi dữ liệu.",
                    type="warning",
                ),
            )
            return True
        if scan_runtime["running"]:
            best_effort_ui(
                "notify locked audio scan configuration",
                lambda: ui.notify(
                    "Tác vụ quét đang chạy; vui lòng chờ hoàn tất.", type="warning"
                ),
            )
            return True
        return False

    def save_right_panel_state() -> bool:
        """Save the current state of right_panel_container to file"""
        try:
            if suppress_autosave["value"]:
                return False
            _remember_audio_path_history(
                audio_path_history,
                batch_scan_state.get("result_channel") or selected_channel["id"],
                id_to_path,
            )
            state = {
                "video_ids": video_ids_state["ids"],
                "id_to_path": id_to_path,
                "video_titles": video_titles,
                "auto_match_info": auto_match_info,
                "video_processing_status": video_processing_status,
                "video_processing_errors": video_processing_errors,
                "video_description_status": video_description_status,
                "video_description_errors": video_description_errors,
                "video_caption_status": video_caption_status,
                "video_caption_errors": video_caption_errors,
                "video_caption_sources": video_caption_sources,
                "video_caption_signatures": video_caption_signatures,
                "video_cleanup_status": video_cleanup_status,
                "delete_requested": delete_requested,
                "video_workflow_signatures": video_workflow_signatures,
                "audio_path_history": audio_path_history,
                "selected_languages": selected_languages["languages"],
                "repeat_settings": repeat_settings,
                "audio_content_types": list(enabled_audio_types(audio_type_settings)),
                "selected_channel": selected_channel["id"],
                "performance_settings": performance_settings,
                "subtitle_settings": subtitle_settings,
                "batch_scan_state": batch_scan_state,
                "video_source_state": video_source_state,
            }
            return state_manager.save_state(state_key, state)
        except Exception as e:
            logger.error(f"Failed to save right panel state: {e}")
            return False
    def load_right_panel_state():
        """Load the saved state from file"""
        try:
            state = state_manager.load_state(state_key)
            if not state:
                return
            needs_checkpoint_save = False
            if "video_ids" in state:
                video_ids_state["ids"] = state["video_ids"]
            if "id_to_path" in state:
                id_to_path.update(state["id_to_path"])
            if "video_titles" in state:
                video_titles.update(state["video_titles"])
            if "auto_match_info" in state:
                auto_match_info.update(state["auto_match_info"])
            if "video_processing_status" in state:
                restored_statuses = _restore_language_statuses(
                    state["video_processing_status"],
                    reset_processing=not _ADD_AUDIO_RUN_GUARD.locked(),
                )
                video_processing_status.clear()
                video_description_status.clear()
                video_description_errors.clear()
                video_processing_status.update(restored_statuses)
                if restored_statuses != state["video_processing_status"]:
                    needs_checkpoint_save = True
            if "video_processing_errors" in state:
                video_processing_errors.update(state["video_processing_errors"])
            restored_descriptions = _restore_language_statuses(
                state.get("video_description_status"),
                reset_processing=not _ADD_AUDIO_RUN_GUARD.locked(),
            )
            video_description_status.update(restored_descriptions)
            video_description_errors.update(state.get("video_description_errors") or {})
            if restored_descriptions != (state.get("video_description_status") or {}):
                needs_checkpoint_save = True
            restored_caption_statuses = _restore_language_statuses(
                state.get("video_caption_status"),
                reset_processing=not _ADD_AUDIO_RUN_GUARD.locked(),
            )
            video_caption_status.clear()
            video_caption_status.update(restored_caption_statuses)
            if restored_caption_statuses != (state.get("video_caption_status") or {}):
                needs_checkpoint_save = True
            video_caption_errors.clear()
            video_caption_errors.update(state.get("video_caption_errors") or {})
            video_caption_sources.clear()
            video_caption_sources.update(state.get("video_caption_sources") or {})
            video_caption_signatures.clear()
            video_caption_signatures.update(
                state.get("video_caption_signatures") or {}
            )
            restored_cleanup = _restore_cleanup_statuses(
                state.get("video_cleanup_status"),
                reset_processing=not _ADD_AUDIO_RUN_GUARD.locked(),
            )
            video_cleanup_status.clear()
            video_cleanup_status.update(restored_cleanup)
            delete_requested.clear()
            delete_requested.update(state.get("delete_requested") or {})
            video_workflow_signatures.clear()
            video_workflow_signatures.update(
                state.get("video_workflow_signatures") or {}
            )
            saved_history = state.get("audio_path_history") or {}
            if isinstance(saved_history, dict):
                audio_path_history.update(saved_history)
            if restored_cleanup != (state.get("video_cleanup_status") or {}):
                needs_checkpoint_save = True
            if "selected_languages" in state:
                selected_languages["languages"] = state["selected_languages"]
            if "repeat_settings" in state:
                repeat_settings.update(state["repeat_settings"])
            if delete_existing:
                audio_type_settings["audio_content_types"] = list(enabled_audio_types(state))
            if "selected_channel" in state:
                selected_channel["id"] = state["selected_channel"]
            restored_performance, performance_changed = (
                _restore_audio_performance_settings(
                    state.get("performance_settings")
                )
            )
            performance_settings.clear()
            performance_settings.update(restored_performance)
            if performance_changed:
                needs_checkpoint_save = True
            saved_subtitles = state.get("subtitle_settings") or {}
            if isinstance(saved_subtitles, dict):
                subtitle_settings["enabled"] = bool(
                    saved_subtitles.get("enabled", False)
                )
                subtitle_settings["oauth_client_json"] = str(
                    saved_subtitles.get("oauth_client_json") or ""
                )
                subtitle_settings["model"] = str(
                    saved_subtitles.get("model") or DEFAULT_SUBTITLE_MODEL
                )
            if "batch_scan_state" in state:
                batch_scan_state.update(state["batch_scan_state"])
            if "video_source_state" in state:
                saved_source = state["video_source_state"] or {}
                video_source_state.update(saved_source)
            else:
                video_source_state["manual_ids"] = list(video_ids_state["ids"])
            if video_source_state.get("mode") not in {"manual", "failed"}:
                video_source_state["mode"] = "manual"
            if not isinstance(video_source_state.get("failed_targets"), dict):
                video_source_state["failed_targets"] = {}
                needs_checkpoint_save = True
            if video_source_state.get("scan_scope") not in VIDEO_SCAN_SCOPES:
                video_source_state["scan_scope"] = "all"
                needs_checkpoint_save = True
            if video_source_state.get("audio_filter") not in AUDIO_SCAN_FILTERS:
                video_source_state["audio_filter"] = "needs_audio"
            try:
                video_source_state["scan_start_date"] = normalize_scan_start_date(
                    video_source_state.get("scan_start_date")
                )
            except ValueError:
                video_source_state["scan_start_date"] = ""
                needs_checkpoint_save = True
            video_source_state["scan_date_type"] = normalize_scan_date_type(video_source_state.get("scan_date_type"))
            restored_recent_limit = _normalize_recent_video_limit(
                video_source_state.get("recent_limit")
            )
            if restored_recent_limit != video_source_state.get("recent_limit"):
                video_source_state["recent_limit"] = restored_recent_limit
                needs_checkpoint_save = True
            if needs_checkpoint_save:
                save_right_panel_state()
            def update_ui():
                try:
                    if ui_refs["ids_textarea"]:
                        ui_refs["ids_textarea"].value = "\n".join(video_ids_state["ids"])
                    if ui_refs["language_input"]:
                        ui_refs["language_input"].value = " ".join(selected_languages["languages"])
                    if ui_refs["times_input"]:
                        ui_refs["times_input"].value = repeat_settings["times"]
                    if ui_refs["minutes_input"]:
                        ui_refs["minutes_input"].value = repeat_settings["extra_minutes"]
                    if ui_refs["concurrency_input"]:
                        ui_refs["concurrency_input"].value = performance_settings["max_concurrency"]
                    if ui_refs["music_folder_input"]:
                        ui_refs["music_folder_input"].value = batch_scan_state["music_folder"]
                    if ui_refs["recursive_switch"]:
                        ui_refs["recursive_switch"].value = batch_scan_state["recursive"]
                    if ui_refs["duration_tolerance_input"]:
                        ui_refs["duration_tolerance_input"].value = batch_scan_state[
                            "duration_tolerance"
                        ]
                    if ui_refs["scan_scope_toggle"]:
                        ui_refs["scan_scope_toggle"].value = video_source_state[
                            "scan_scope"
                        ]
                    if ui_refs["audio_filter_toggle"]:
                        ui_refs["audio_filter_toggle"].value = video_source_state["audio_filter"]
                    if ui_refs["recent_limit_input"]:
                        ui_refs["recent_limit_input"].value = video_source_state[
                            "recent_limit"
                        ]
                    if ui_refs["scan_start_date_input"]:
                        ui_refs["scan_start_date_input"].value = video_source_state["scan_start_date"]
                    if ui_refs["scan_date_type_select"]:
                        ui_refs["scan_date_type_select"].value = video_source_state["scan_date_type"]
                    if ui_refs["subtitle_switch"]:
                        ui_refs["subtitle_switch"].value = subtitle_settings["enabled"]
                    for kind, key in (("dubbed", "dubbed_switch"), ("descriptive", "description_switch")):
                        if ui_refs[key]:
                            ui_refs[key].value = kind in enabled_audio_types(audio_type_settings)
                    refresh_caption_oauth_status()
                    request_caption_oauth_if_needed()
                    refresh_video_source_controls()
                    refresh_right_panel()
                    refresh_scan_preview()
                    refresh_rename_button()
                    if ui_refs["refresh_language_chips"]:
                        ui_refs["refresh_language_chips"]()
                    if selected_channel["id"] and ui_refs["refresh_channel_display"]:
                        ui_refs["refresh_channel_display"]()
                except Exception as e:
                    logger.error(f"Failed to update UI: {e}")
            ui.timer(0.5, update_ui, once=True)
        except Exception as e:
            logger.error(f"Failed to load state: {e}")
    def on_channel_select(channel_id):
        if configuration_change_blocked():
            return False
        selected_channel["id"] = channel_id

        if (
            video_source_state.get("mode") == "failed"
            and video_source_state.get("failed_channel") != channel_id
        ):
            video_source_state["failed_channel"] = None
            video_source_state["failed_videos"] = []
            video_source_state["failed_targets"] = {}
            video_source_state["scan_total"] = 0
            video_source_state["scan_skipped"] = 0
            video_source_state["last_scan_scope"] = None
            video_source_state["last_scan_start_date"] = ""
            video_source_state["last_scan_end_date"] = None
            video_source_state["last_scan_limit"] = None
            replace_active_video_list([])

        refresh_video_source_controls()
        refresh_caption_oauth_status()
        save_right_panel_state()
        request_caption_oauth_if_needed()
        return True
    def create_language_input_and_chips():
        """Create manual language input and display entered languages as chips"""
        def parse_languages(text: str) -> list[str]:
            return parse_language_codes(text)
        def refresh_language_chips():
            language_chips_container.clear()
            with language_chips_container:
                for language in list(selected_languages["languages"]):
                    chip_classes = "px-2 py-1 rounded-full text-label-m font-medium cursor-pointer transition-all duration-200 border bg-brand-soft text-brand border-brand-tint hover:bg-brand-tint"
                    def create_remove_handler(lang: str):
                        def _remove():
                            if configuration_change_blocked():
                                return
                            if lang in selected_languages["languages"]:
                                selected_languages["languages"].remove(lang)
                                language_input.value = " ".join(selected_languages["languages"])
                                refresh_language_chips()
                                save_right_panel_state()
                        return _remove
                    ui.label(language).classes(chip_classes).on("click", create_remove_handler(language))
            refresh_video_source_controls()
            refresh_right_panel()
        def on_language_input_change(e=None):
            if configuration_change_blocked():
                language_input.value = " ".join(selected_languages["languages"])
                return
            selected_languages["languages"] = parse_languages(language_input.value)

            refresh_language_chips(); save_right_panel_state()
        def reset_languages():
            if configuration_change_blocked():
                return
            selected_languages["languages"] = []

            language_input.value = ""; refresh_language_chips(); save_right_panel_state()

        with app_card(classes="audio-add-section"):
            with ui.row().classes("items-center justify-between mb-2"):
                ui.label("Nhập ngôn ngữ").classes("app-section-title")
                ui.button("Đặt lại", on_click=reset_languages).props("dense flat").classes("text-label-m text-muted")
            language_input = ui.input(label="Mã ngôn ngữ, cách nhau bởi khoảng trắng").props('outlined clearable placeholder="en vi ja ..."').classes("w-full")
            ui_refs["language_input"] = language_input
            language_input.on("input", on_language_input_change)
            language_input.on("change", on_language_input_change)
            language_chips_container = ui.row().classes("gap-1 flex-wrap mt-2")
            refresh_language_chips()

        ui_refs["refresh_language_chips"] = refresh_language_chips
        return refresh_language_chips

    def request_caption_oauth_if_needed() -> None:
        channel_id = str(selected_channel.get("id") or "").strip()
        connector = caption_oauth_actions.get("connect")
        if (
            not subtitle_settings.get("enabled")
            or not channel_id
            or has_caption_oauth(channel_id)
            or caption_oauth_runtime["running"]
            or channel_id in caption_oauth_runtime["attempted_channels"]
            or not callable(connector)
        ):
            return
        caption_oauth_runtime["attempted_channels"].add(channel_id)
        asyncio.create_task(connector(automatic=True))

    def refresh_caption_oauth_status() -> None:
        container = ui_refs.get("caption_oauth_status")
        if not container:
            return
        container.clear()
        channel_id = selected_channel.get("id")
        with container:
            if not channel_id:
                ui.label("Chọn kênh để kiểm tra quyền đăng phụ đề.").classes(
                    "text-label-m text-muted"
                )
            elif has_caption_oauth(channel_id):
                ui.label("Kênh đã được cấp quyền đăng phụ đề.").classes(
                    "text-label-m font-medium text-ok"
                )
            elif find_caption_oauth_client(subtitle_settings.get("oauth_client_json")):
                ui.label(
                    "Tool đã có cấu hình OAuth; khi cần sẽ tự mở trang Google cấp quyền."
                ).classes("text-label-m font-medium text-orange")
            else:
                ui.label(
                    "Bản tool đang thiếu cấu hình OAuth của nhà phát hành."
                ).classes(
                    "text-label-m font-medium text-bad"
                )
            quota = get_caption_quota_status()
            if quota.get("blocked"):
                ui.label(str(quota.get("message") or "Đã hết quota phụ đề.")).classes(
                    "text-label-m font-medium text-bad"
                )

    def create_subtitle_settings() -> None:
        def update_enabled(event) -> None:
            if configuration_change_blocked():
                event.sender.value = subtitle_settings["enabled"]
                return
            subtitle_settings["enabled"] = bool(event.value)
            save_right_panel_state()

            if subtitle_settings["enabled"]:
                request_caption_oauth_if_needed()

        async def connect_caption_oauth(*, automatic: bool = False) -> bool:
            if configuration_change_blocked():
                return False
            channel_id = str(selected_channel.get("id") or "").strip()
            if not channel_id:
                if not automatic:
                    ui.notify("Hãy chọn kênh trước khi cấp quyền phụ đề.", type="warning")
                return False
            if has_caption_oauth(channel_id):
                refresh_caption_oauth_status()
                return True
            if caption_oauth_runtime["running"]:
                if not automatic:
                    ui.notify("Tool đang chờ Google cấp quyền phụ đề.", type="info")
                deadline = time.monotonic() + 305
                while caption_oauth_runtime["running"] and time.monotonic() < deadline:
                    await asyncio.sleep(0.2)
                return has_caption_oauth(channel_id)
            client_file = find_caption_oauth_client(
                subtitle_settings.get("oauth_client_json")
            )
            if client_file is None:
                ui.notify(
                    "Bản tool thiếu cấu hình OAuth phụ đề. Hãy liên hệ người phát hành tool.",
                    type="negative",
                )
                refresh_caption_oauth_status()
                return False
            client_path = str(client_file)
            subtitle_settings["oauth_client_json"] = client_path
            save_right_panel_state()
            ui.notify(
                "Tool đang mở Google. Lần đầu hãy kiểm tra đúng tài khoản rồi bấm Cho phép.",
                type="info",
                timeout=5000,
            )
            caption_oauth_runtime["running"] = True
            try:
                await asyncio.to_thread(
                    authorize_caption_channel,
                    channel_id,
                    client_path,
                )
            except Exception as exc:
                logger.exception("Could not authorize YouTube captions")
                ui.notify(f"Kết nối phụ đề thất bại: {exc}", type="negative")
                return False
            else:
                ui.notify("Đã kết nối quyền đăng phụ đề cho kênh.", type="positive")
                return True
            finally:
                caption_oauth_runtime["running"] = False
                refresh_caption_oauth_status()

        caption_oauth_actions["connect"] = connect_caption_oauth

        async def manual_connect_caption_oauth() -> None:
            await connect_caption_oauth()

        with app_card(classes="audio-add-section"):
            with ui.row().classes("w-full items-center justify-between gap-3"):
                with ui.column().classes("gap-0 flex-1"):
                    ui.label("Tạo phụ đề tự động").classes("app-section-title")
                    ui.label(
                        "Nhận dạng lời từ file nhạc, tạo SRT khớp thời gian và đăng đủ các ngôn ngữ ở trên."
                    ).classes("app-section-copy")
                subtitle_switch = ui.switch(
                    "Bật phụ đề",
                    value=subtitle_settings["enabled"],
                    on_change=update_enabled,
                )
                ui_refs["subtitle_switch"] = subtitle_switch
            with ui.row().classes("w-full items-center justify-end gap-2"):
                ui.button(
                    "Cấp quyền ngay",
                    icon="link",
                    on_click=manual_connect_caption_oauth,
                ).classes("app-button-primary")
            status_container = ui.column().classes("w-full gap-1")
            ui_refs["caption_oauth_status"] = status_container
            refresh_caption_oauth_status()
            ui.label(
                "OAuth được tool tự tìm và tự mở; người dùng chỉ xác nhận Cho phép lần đầu. "
                "Lần đầu model nhận dạng sẽ được tải về. Khi quota YouTube hết, "
                "audio vẫn chạy; lần sau bấm chạy lại sẽ tiếp tục các phụ đề còn thiếu."
            ).classes("text-2xs text-muted")

    def create_audio_type_settings():
        def change_audio_type(kind, event):
            selected = list(enabled_audio_types(audio_type_settings))
            if bool(event.value) == (kind in selected):
                return
            if configuration_change_blocked():
                event.sender.value = kind in selected
                return
            if event.value:
                selected.append(kind)
            else:
                selected.remove(kind)
            audio_type_settings["audio_content_types"] = [
                value for value in AUDIO_CONTENT_TYPES if value in selected
            ]
            save_right_panel_state()
            refresh_right_panel()

        with app_card(classes="audio-add-section"):
            ui.label("Loại âm thanh cần xử lý").classes("app-section-title mb-2")
            with ui.row().classes("gap-4 items-center flex-wrap"):
                for kind, key, label in (
                    ("dubbed", "dubbed_switch", "Audio ngôn ngữ"),
                    ("descriptive", "description_switch", "Âm thanh mô tả"),
                ):
                    ui_refs[key] = ui.switch(
                        label, value=kind in enabled_audio_types(audio_type_settings),
                        on_change=lambda event, kind=kind: change_audio_type(kind, event),
                    )
            ui.label(
                "Bật một công tắc để chỉ xóa bản lỗi và thêm bản thiếu của loại đó; "
                "bật cả hai để xử lý audio ngôn ngữ rồi mô tả theo từng ngôn ngữ. "
                "Bản đã xuất bản hoặc đang xử lý được giữ nguyên. "
                "Lựa chọn được lưu riêng cho tác vụ này; Auto Registry dùng lựa chọn tại mục Auto Registry."
            ).classes("app-section-copy")

    def create_repeat_settings():
        """Create repeat settings interface"""
        with app_card(classes="audio-add-section"):
            ui.label("Cài đặt lặp lại âm thanh").classes("app-section-title mb-2")
            with ui.row().classes("gap-4 items-end"):
                times_input = ui.number(label="Số lần lặp lại (n)", value=repeat_settings["times"], min=1, max=10, step=1).props("outlined").classes("w-32")
                ui_refs["times_input"] = times_input
                def update_times(e):
                    if configuration_change_blocked():
                        times_input.value = repeat_settings["times"]
                        return
                    value = int(e.args) if e.args and int(e.args) >= 1 else 1
                    repeat_settings["times"] = value

                    times_input.value = value; save_right_panel_state()
                times_input.on("change", update_times)
                minutes_input = ui.number(label="Phút bổ sung (m)", value=repeat_settings["extra_minutes"], min=0, max=60, step=1).props("outlined").classes("w-32")
                ui_refs["minutes_input"] = minutes_input
                def update_minutes(e):
                    if configuration_change_blocked():
                        minutes_input.value = repeat_settings["extra_minutes"]
                        return
                    value = float(e.args) if e.args and float(e.args) >= 0 else 0
                    repeat_settings["extra_minutes"] = value

                    minutes_input.value = value; save_right_panel_state()
                minutes_input.on("change", update_minutes)
                concurrency_input = ui.number(
                    label="Video song song",
                    value=performance_settings["max_concurrency"],
                    min=MIN_AUDIO_UPLOAD_CONCURRENCY,
                    max=MAX_AUDIO_UPLOAD_CONCURRENCY,
                    step=1,
                ).props("outlined").classes("w-36")
                ui_refs["concurrency_input"] = concurrency_input

                def update_concurrency(e):
                    if configuration_change_blocked():
                        concurrency_input.value = performance_settings["max_concurrency"]
                        return
                    value = _clamp_upload_concurrency(e.args)
                    performance_settings["max_concurrency"] = value
                    concurrency_input.value = value
                    save_right_panel_state()

                concurrency_input.on("change", update_concurrency)
                ui.label(
                    "Giữ audio ngôn ngữ đã xuất bản hoặc đang xử lý; chỉ xóa bản lỗi và thêm bản còn thiếu. "
                    "Ngôn ngữ đã có audio tốt vẫn được bổ sung mô tả còn thiếu hoặc thay mô tả lỗi."
                    if delete_existing
                    else "Chạy đồng thời 3–5 video; thêm lần lượt audio theo ngôn ngữ cho từng video."
                ).classes("app-section-copy flex-1")

    def parse_ids_from_text(text: str) -> list[str]:
        """Parse newline-separated IDs, strip, deduplicate preserving order."""
        raw_lines = text.splitlines() if text else []
        seen = set()
        result = []
        for line in raw_lines:
            vid = line.strip()
            if not vid:
                continue
            if vid in seen:
                continue
            seen.add(vid)
            result.append(vid)
        return result

    def replace_active_video_list(
        video_ids: Iterable[str], *, videos: Iterable[Video] = (), restore_history: bool = False
    ) -> None:
        """Replace the active source and discard matches from the previous source."""
        new_ids = list(dict.fromkeys(video_id for video_id in video_ids if video_id))
        snapshots_by_id = {video.id: video for video in videos if video.id}
        _remember_audio_path_history(
            audio_path_history,
            batch_scan_state.get("result_channel") or selected_channel["id"],
            id_to_path,
        )
        video_ids_state["ids"] = new_ids
        id_to_path.clear()
        video_titles.clear()
        video_titles.update(
            {
                video_id: snapshots_by_id[video_id].title
                for video_id in new_ids
                if video_id in snapshots_by_id
            }
        )
        auto_match_info.clear()
        if restore_history:
            restored_paths = _restore_audio_path_history(
                audio_path_history, selected_channel["id"], new_ids
            )
            id_to_path.update(restored_paths)
            auto_match_info.update(
                {
                    video_id: {
                        "status": "history",
                        "detail": "Đã khôi phục file nhạc từ lần xử lý trước",
                    }
                    for video_id in restored_paths
                }
            )
        video_processing_status.clear()
        video_description_status.clear()
        video_description_errors.clear()
        video_processing_errors.clear()
        video_caption_status.clear()
        video_caption_errors.clear()
        video_caption_sources.clear()
        video_caption_signatures.clear()
        video_cleanup_status.clear()
        delete_requested.clear()
        video_workflow_signatures.clear()
        batch_scan_state["result_channel"] = selected_channel["id"]
        batch_scan_state["summary"] = {}
        batch_scan_state["issues"] = []
        batch_scan_state["extra_files"] = []
        if ui_refs["ids_textarea"]:
            ui_refs["ids_textarea"].value = "\n".join(new_ids)
        refresh_right_panel()
        refresh_scan_preview()
        refresh_rename_button()

    def refresh_video_source_controls() -> None:
        mode = video_source_state.get("mode", "manual")
        toggle = ui_refs.get("video_source_toggle")
        if toggle and toggle.value != mode:
            toggle.value = mode

        scan_button = ui_refs.get("failed_video_scan_button")
        if scan_button:
            if mode == "failed" and not scan_runtime["running"]:
                scan_button.props(remove="disable")
            else:
                scan_button.props("disable")

        scope_toggle = ui_refs.get("scan_scope_toggle")
        if scope_toggle:
            if mode == "failed" and not scan_runtime["running"]:
                scope_toggle.props(remove="disable")
            else:
                scope_toggle.props("disable")

        date_input = ui_refs.get("scan_start_date_input")
        audio_filter_toggle = ui_refs.get("audio_filter_toggle")
        if audio_filter_toggle:
            audio_filter_toggle.set_enabled(mode == "failed" and not scan_runtime["running"])
        if date_input:
            date_input.set_enabled(mode == "failed" and not scan_runtime["running"])
        date_type_select = ui_refs.get("scan_date_type_select")
        if date_type_select:
            date_type_select.set_enabled(mode == "failed" and not scan_runtime["running"])

        recent_limit_input = ui_refs.get("recent_limit_input")
        if recent_limit_input:
            recent_enabled = (
                mode == "failed"
                and video_source_state.get("scan_scope") in LIMITED_VIDEO_SCAN_SCOPES
                and not scan_runtime["running"]
            )
            if recent_enabled:
                recent_limit_input.props(remove="disable")
            else:
                recent_limit_input.props("disable")

        match_ready = bool(video_ids_state["ids"]) and bool(selected_channel["id"]) and (
            mode == "manual"
            or video_source_state.get("failed_channel") == selected_channel["id"]
        )
        for key in ("scan_button", "title_button", "sequential_button"):
            match_button = ui_refs.get(key)
            if not match_button:
                continue
            if match_ready and not scan_runtime["running"]:
                match_button.props(remove="disable")
            else:
                match_button.props("disable")

        textarea = ui_refs.get("ids_textarea")
        if textarea:
            if mode == "failed":
                textarea.props("readonly")
            else:
                textarea.props(remove="readonly")

        if not video_source_status_container:
            return
        video_source_status_container.clear()
        with video_source_status_container:
            if mode == "manual":
                ui.label(
                    f"Đang dùng {len(video_ids_state['ids'])} Video ID nhập thủ công."
                ).classes("text-label-m text-subtitle")
                return
            failed_channel = video_source_state.get("failed_channel")
            if not failed_channel:
                ui.label(
                    "Chưa quét. Hãy chọn kênh rồi bấm Quét ID audio cần xử lý."
                ).classes("text-label-m text-orange")
                return
            if failed_channel != selected_channel["id"]:
                ui.label(
                    "Kết quả quét thuộc kênh khác. Hãy quét lại kênh đang chọn."
                ).classes("text-label-m text-orange")
                return
            last_scope = video_source_state.get("last_scan_scope") or "all"
            scope_label = VIDEO_SCAN_SCOPE_LABELS.get(last_scope, "video")
            if last_scope in LIMITED_VIDEO_SCAN_SCOPES and video_source_state.get("last_scan_limit"):
                scope_label = (
                    f"{video_source_state.get('last_scan_limit') or 0} "
                    f"{VIDEO_SCAN_SCOPE_LABELS[last_scope]}"
                )
            failed_language_count = sum(
                len(actions)
                for actions in _select_terminal_repair_actions(
                    video_source_state.get("failed_targets"),
                    [video["id"] for video in video_source_state.get("failed_videos") or []],
                    selected_languages["languages"],
                ).values()
            )
            ui.label(
                f"Đã tìm thấy {len(video_source_state.get('failed_videos') or [])} video cần xử lý; "
                f"{failed_language_count} audio cần sửa hoặc thêm; "
                f"đọc được {max(0, video_source_state.get('scan_total', 0) - video_source_state.get('scan_skipped', 0))}/"
                f"{video_source_state.get('scan_total', 0)} video trong phạm vi {scope_label}."
            ).classes("text-label-m font-medium text-ok")
            ui.label(AUDIO_SCAN_FILTERS[video_source_state["audio_filter"]]).classes("text-label-m text-subtitle")
            date_label = scan_date_label(
                video_source_state.get("last_scan_start_date"),
                end_date=video_source_state.get("last_scan_end_date"),
                date_type=video_source_state.get("last_scan_date_type", "uploaded"),
            )
            if date_label:
                ui.label(f"Đã lọc {date_label}.").classes("text-label-m text-subtitle")
            if video_source_state.get("scan_skipped", 0):
                ui.label(
                    f"YouTube không cho đọc trạng thái của "
                    f"{video_source_state['scan_skipped']} video."
                ).classes("text-label-m text-orange")

    def refresh_scan_preview():
        if not scan_preview_container:
            return
        scan_preview_container.clear()
        summary = batch_scan_state.get("summary") or {}
        issues = batch_scan_state.get("issues") or []
        extra_files = batch_scan_state.get("extra_files") or []
        if not summary:
            return
        with scan_preview_container:
            with ui.row().classes("items-center gap-2 flex-wrap"):
                ui.icon("task_alt").classes("text-ok")
                ui.label(
                    f"Đã quét {summary.get('videos', 0)} video và "
                    f"{summary.get('audio_files', 0)} file · "
                    f"ghép được {summary.get('matched', 0)}"
                ).classes("text-body-s font-semibold text-subtitle")
                ui.label(
                    f"Thiếu {summary.get('unmatched', 0)} · "
                    f"trùng {summary.get('ambiguous', 0)} · "
                    f"file dư {summary.get('extra_files', 0)}"
                ).classes("text-label-m text-muted")
                mode_label = {
                    "duration": "Chế độ: khớp thời lượng",
                    "title": "Chế độ: khớp tiêu đề",
                    "sequential": "Chế độ: ghép lần lượt",
                }.get(summary.get("mode"))
                if mode_label:
                    ui.label(mode_label).classes(
                        "text-label-m font-medium text-info"
                    )
            if issues:
                total_issues = summary.get("unmatched", 0) + summary.get("ambiguous", 0)
                with ui.expansion(
                    f"Xem {total_issues} video chưa thể ghép tự động",
                    icon="warning_amber",
                ).classes("w-full text-body-s"):
                    for issue in issues:
                        title = issue.get("title") or "Không có tiêu đề"
                        ui.label(
                            f"{issue.get('video_id', '')} · {title}: {issue.get('detail', '')}"
                        ).classes("text-label-m text-subtitle break-words")
                    if total_issues > len(issues):
                        ui.label(
                            f"Còn {total_issues - len(issues)} video khác; hãy đổi tên file theo Video ID rồi quét lại."
                        ).classes("text-label-m text-orange")
            if extra_files:
                total_extra = summary.get("extra_files", len(extra_files))
                with ui.expansion(
                    f"Xem {total_extra} file chưa được dùng",
                    icon="audio_file",
                ).classes("w-full text-body-s"):
                    for path in extra_files:
                        ui.label(path).classes("text-label-m text-subtitle break-all")
                    if total_extra > len(extra_files):
                        ui.label(f"Còn {total_extra - len(extra_files)} file khác.").classes(
                            "text-label-m text-orange"
                        )

    def refresh_rename_button():
        button = ui_refs.get("rename_button")
        if not button:
            return
        has_renameable_matches = any(
            (auto_match_info.get(video_id) or {}).get("status")
            in {"duration", "title", "sequential"}
            and id_to_path.get(video_id)
            for video_id in video_ids_state["ids"]
        )
        if has_renameable_matches:
            button.props(remove="disable")
        else:
            button.props("disable")

    def apply_batch_match(result: AudioBatchMatchResult, *, mode: str) -> int:
        matched = list(result.matched)
        issues = [
            {
                "video_id": item.video_id,
                "title": item.title,
                "status": item.status,
                "detail": item.detail,
                "candidates": list(item.candidates),
            }
            for item in result.matches
            if not item.path
        ]
        batch_scan_state["summary"] = {
            "videos": len(result.matches),
            "audio_files": result.audio_file_count,
            "matched": len(matched),
            "unmatched": len(result.unmatched),
            "ambiguous": len(result.ambiguous),
            "extra_files": len(result.extra_files),
            "mode": mode,
        }
        # Keep the checkpoint compact for very large channels while retaining
        # totals in the summary above.
        batch_scan_state["issues"] = issues[:200]
        batch_scan_state["extra_files"] = list(result.extra_files[:200])

        old_paths = dict(id_to_path)
        new_ids = [item.video_id for item in result.matches]
        new_paths = {item.video_id: item.path or "" for item in result.matches}
        new_titles = {item.video_id: item.title for item in result.matches}
        new_match_info = {
            item.video_id: {"status": item.status, "detail": item.detail}
            for item in result.matches
            if item.path
        }

        for video_id in set(video_ids_state["ids"]) | set(new_ids):
            if video_id not in new_paths or old_paths.get(video_id) != new_paths.get(video_id):
                video_processing_status.pop(video_id, None)
                video_description_status.pop(video_id, None)
                video_description_errors.pop(video_id, None)
                video_processing_errors.pop(video_id, None)
                video_cleanup_status.pop(video_id, None)
                delete_requested.pop(video_id, None)
                video_workflow_signatures.pop(video_id, None)

        video_ids_state["ids"] = new_ids
        batch_scan_state["result_channel"] = selected_channel["id"]
        id_to_path.clear()
        id_to_path.update(new_paths)
        video_titles.clear()
        video_titles.update(new_titles)
        auto_match_info.clear()
        auto_match_info.update(new_match_info)
        if ui_refs["ids_textarea"]:
            ui_refs["ids_textarea"].value = "\n".join(new_ids)
        refresh_right_panel()
        refresh_scan_preview()
        refresh_rename_button()
        save_right_panel_state()
        return len(matched)

    def set_scan_controls_busy(busy: bool, *, loading_key: str | None = None) -> None:
        for key in (
            "failed_video_scan_button",
            "scan_button",
            "title_button",
            "sequential_button",
        ):
            button = ui_refs.get(key)
            if not button:
                continue
            if busy:
                button.props("disable")
            else:
                button.props(remove="disable")
            if key == loading_key:
                if busy:
                    button.props("loading")
                else:
                    button.props(remove="loading")
        refresh_video_source_controls()

    def source_videos_for_matching(channel_id: str) -> list[Video]:
        active_ids = list(video_ids_state["ids"])
        if not active_ids:
            raise ValueError("Danh sách Video ID đang trống.")

        if video_source_state.get("mode") == "failed":
            if video_source_state.get("failed_channel") != channel_id:
                raise ValueError("Hãy quét lại danh sách video cần xử lý audio cho kênh đang chọn.")
            cached = [
                _video_from_snapshot(item)
                for item in video_source_state.get("failed_videos") or []
                if isinstance(item, dict)
            ]
            selected, missing = _select_videos_by_ids(cached, active_ids)
        else:
            channel_videos = _fetch_all_channel_videos(channel_id)
            selected, missing = _select_videos_by_ids(channel_videos, active_ids)

        if missing:
            preview = ", ".join(missing[:5])
            suffix = f" và {len(missing) - 5} ID khác" if len(missing) > 5 else ""
            raise ValueError(
                f"Không tìm thấy thông tin video cho ID: {preview}{suffix}. Hãy quét lại kênh."
            )
        return selected

    async def _execute_failed_video_scan():
        if configuration_change_blocked():
            return
        if scan_runtime["running"]:
            ui.notify("Một tác vụ quét đang chạy.", type="warning")
            return
        if video_source_state.get("mode") != "failed":
            ui.notify("Hãy chọn chế độ Quét ID audio cần xử lý trước.", type="warning")
            return
        if not selected_channel["id"]:
            ui.notify("Hãy chọn kênh trước khi quét", type="warning")
            return

        description_scan = video_source_state.get("audio_filter") == "missing_description"
        scan_languages = parse_language_codes(" ".join(selected_languages["languages"]))
        if description_scan and (not scan_languages or invalid_language_codes(scan_languages)):
            ui.notify("Hãy nhập mã ngôn ngữ hợp lệ trước khi quét âm thanh mô tả.", type="warning")
            return

        scan_runtime["running"] = True
        scan_runtime["task"] = asyncio.current_task()
        set_scan_controls_busy(True, loading_key="failed_video_scan_button")
        try:
            channel_id = selected_channel["id"]
            scan_scope = video_source_state.get("scan_scope", "all")
            start_date = validate_scan_start_date(video_source_state.get("scan_start_date"))
            date_type = normalize_scan_date_type(video_source_state.get("scan_date_type"))
            if scan_scope not in VIDEO_SCAN_SCOPES:
                scan_scope = "all"
            recent_limit = _normalize_recent_video_limit(
                video_source_state.get("recent_limit")
            )
            scan_label = VIDEO_SCAN_SCOPE_LABELS[scan_scope]
            if scan_scope in LIMITED_VIDEO_SCAN_SCOPES:
                scan_label = f"{recent_limit} {VIDEO_SCAN_SCOPE_LABELS[scan_scope]}"
            if start_date:
                scan_label += f", {scan_date_label(start_date, date_type=date_type)}"
            ui.notify(
                f"Đang đọc {scan_label} và trạng thái audio...", type="info"
            )
            videos = await asyncio.to_thread(
                _fetch_channel_videos,
                channel_id,
                scope=scan_scope,
                recent_limit=recent_limit,
                start_date=start_date,
                date_type=date_type,
            )
            check_stopped()
            unreadable_ids: list[str] = []
            if description_scan:
                failed_targets = await asyncio.to_thread(
                    update_audio_module.get_missing_audio_description_targets,
                    [video.id for video in videos], channel_id, scan_languages, unreadable_ids,
                )
            else:
                failed_targets = await asyncio.to_thread(
                    update_audio_module.get_terminal_audio_repair_targets,
                    [video.id for video in videos], channel_id, unreadable_ids,
                    include_missing_audio=True, include_processing=delete_existing,
                )
            check_stopped()
            failed_ids = set(failed_targets)
            failed_videos = [video for video in videos if video.id in failed_ids]

            video_source_state["failed_channel"] = channel_id
            video_source_state["failed_videos"] = [
                _video_snapshot(video) for video in failed_videos
            ]
            video_source_state["failed_targets"] = failed_targets
            video_source_state["scan_total"] = len(videos)
            video_source_state["scan_skipped"] = len(unreadable_ids)
            video_source_state["last_scan_scope"] = scan_scope
            video_source_state["last_scan_languages"] = scan_languages
            video_source_state["last_scan_start_date"] = start_date
            video_source_state["last_scan_date_type"] = date_type
            video_source_state["last_scan_end_date"] = scan_today().isoformat() if start_date else None
            video_source_state["last_scan_limit"] = (
                recent_limit if scan_scope in LIMITED_VIDEO_SCAN_SCOPES else None
            )
            replace_active_video_list(
                [video.id for video in failed_videos],
                videos=failed_videos,
                restore_history=True,
            )
            restored_audio_count = sum(
                1 for video in failed_videos if id_to_path.get(video.id)
            )
            failed_language_count = sum(
                len(actions) for actions in _select_terminal_repair_actions(
                    failed_targets, failed_ids, selected_languages["languages"]
                ).values()
            )
            refresh_video_source_controls()
            save_right_panel_state()
            if failed_videos:
                ui.notify(
                    f"Đã lấy {len(failed_videos)} video / {failed_language_count} audio cần sửa hoặc thêm; đọc được "
                    f"{len(videos) - len(unreadable_ids)}/{len(videos)} video từ {scan_label}. "
                    + (
                        f"Đã tự khôi phục file nhạc cho {restored_audio_count} video; "
                        f"có thể bấm {start_label}."
                        if restored_audio_count
                        else "Bây giờ hãy chọn cách ghép."
                    ),
                    type="positive",
                )
            elif unreadable_ids:
                ui.notify(
                    f"Không thấy audio lỗi hoặc video có ngôn ngữ chưa có audio trong "
                    f"{len(videos) - len(unreadable_ids)} video đọc được; "
                    f"{len(unreadable_ids)} video không được YouTube trả trạng thái audio.",
                    type="warning",
                )
            else:
                ui.notify(
                    f"Đã quét {len(videos)} video trong {scan_label}, không thấy video "
                    + ("thiếu âm thanh mô tả ở các ngôn ngữ đã nhập." if description_scan else
                       "có audio lỗi hoặc ngôn ngữ với cột Âm thanh trống (–)."),
                    type="warning",
                )
        except TaskStopped:
            raise
        except Exception as exc:
            logger.exception("Failed to scan videos with audio processing errors")
            if _is_youtube_auth_error(exc):
                message = "Phiên đăng nhập YouTube đã hết hạn. Hãy đăng nhập và quét lại kênh."
            else:
                message = f"Không thể quét ID audio cần xử lý: {exc}"
            ui.notify(message, type="negative")
        finally:
            scan_runtime["running"] = False
            scan_runtime["task"] = None
            set_scan_controls_busy(False, loading_key="failed_video_scan_button")

    async def handle_failed_video_scan():
        await _run_controlled_audio_job(_execute_failed_video_scan())

    async def run_folder_scan(*, mode: str):
        if configuration_change_blocked():
            return
        if scan_runtime["running"]:
            ui.notify("Đang quét video và thư mục nhạc.", type="warning")
            return
        if not selected_channel["id"]:
            ui.notify("Hãy chọn kênh trước khi quét", type="warning")
            return
        folder_text = normalize_path(batch_scan_state.get("music_folder") or "")
        folder = Path(folder_text)
        if not folder_text or not folder.is_dir():
            ui.notify("Hãy chọn một thư mục nhạc hợp lệ", type="warning")
            return

        scan_runtime["running"] = True
        scan_runtime["task"] = asyncio.current_task()
        active_button_key = {
            "duration": "scan_button",
            "title": "title_button",
            "sequential": "sequential_button",
        }[mode]
        set_scan_controls_busy(True, loading_key=active_button_key)
        try:
            ui.notify("Đang đọc thông tin các Video ID đã chọn...", type="info")
            videos = await asyncio.to_thread(
                source_videos_for_matching, selected_channel["id"]
            )
            check_stopped()
            matcher = {
                "duration": match_audio_files,
                "title": match_audio_files_by_title,
                "sequential": match_audio_files_sequentially,
            }[mode]
            matcher_kwargs = {
                "recursive": bool(batch_scan_state.get("recursive", True))
            }
            if mode == "duration":
                matcher_kwargs["tolerance_seconds"] = float(
                    batch_scan_state.get("duration_tolerance", 2.0)
                )
            result = await asyncio.to_thread(
                matcher,
                videos,
                folder,
                **matcher_kwargs,
            )
            check_stopped()
            matched_count = apply_batch_match(result, mode=mode)
            if matched_count:
                action = {
                    "duration": "ghép theo thời lượng",
                    "title": "ghép theo tiêu đề",
                    "sequential": "ghép lần lượt",
                }[mode]
                ui.notify(
                    f"Đã {action} {matched_count}/{len(videos)} video. Hãy kiểm tra bảng rồi cập nhật audio.",
                    type="positive",
                )
            else:
                message = {
                    "duration": "Không tìm thấy file có thời lượng phù hợp.",
                    "title": "Không tìm thấy file chứa tiêu đề YouTube trong tên file.",
                    "sequential": "Thư mục không có file âm thanh để ghép lần lượt.",
                }[mode]
                ui.notify(message, type="warning")
        except TaskStopped:
            raise
        except Exception as exc:
            logger.exception("Automatic audio scan failed")
            if _is_youtube_auth_error(exc):
                message = "Phiên đăng nhập YouTube đã hết hạn. Hãy đăng nhập và quét lại kênh."
            else:
                message = f"Không thể quét tự động: {exc}"
            ui.notify(message, type="negative")
        finally:
            scan_runtime["running"] = False
            scan_runtime["task"] = None
            set_scan_controls_busy(False, loading_key=active_button_key)

    async def handle_auto_scan():
        await _run_controlled_audio_job(run_folder_scan(mode="duration"))

    async def handle_title_scan():
        await _run_controlled_audio_job(run_folder_scan(mode="title"))

    async def handle_sequential_scan():
        await _run_controlled_audio_job(run_folder_scan(mode="sequential"))

    def open_rename_dialog():
        if configuration_change_blocked():
            return
        if scan_runtime["running"]:
            ui.notify("Hãy chờ quét video và thư mục nhạc hoàn tất.", type="warning")
            return
        candidate_assignments = [
            (video_id, id_to_path[video_id])
            for video_id in video_ids_state["ids"]
            if id_to_path.get(video_id)
            and (auto_match_info.get(video_id) or {}).get("status")
            in {"duration", "title", "sequential"}
        ]
        path_counts = {}
        for _, path in candidate_assignments:
            path_key = str(Path(path).resolve()).casefold()
            path_counts[path_key] = path_counts.get(path_key, 0) + 1
        assignments = [
            (video_id, path)
            for video_id, path in candidate_assignments
            if path_counts[str(Path(path).resolve()).casefold()] == 1
        ]
        shared_count = len(candidate_assignments) - len(assignments)
        if not assignments:
            if shared_count:
                ui.notify(
                    "Các file đang được dùng chung cho nhiều Video ID nên được giữ nguyên tên.",
                    type="info",
                )
            else:
                ui.notify("Chưa có kết quả ghép tự động để đổi tên.", type="warning")
            return
        try:
            plan = build_audio_rename_plan(assignments)
        except Exception as exc:
            ui.notify(f"Không thể tạo kế hoạch đổi tên: {exc}", type="negative")
            return
        if not plan:
            ui.notify("Các file đã mang đúng Video ID.", type="info")
            return

        with ui.dialog() as rename_dialog, ui.card().classes("app-card w-[680px] max-w-[95vw]"):
            ui.label("Đổi tên file nhạc theo Video ID?").classes("text-title-xs text-ink")
            ui.label(
                f"{len(plan)} file sẽ được đổi tên thật trên ổ đĩa. Định dạng file được giữ nguyên."
            ).classes("text-body-s text-subtitle")
            if shared_count:
                ui.label(
                    f"Bỏ qua {shared_count} lượt ghép dùng file chung để không làm hỏng mapping."
                ).classes("text-label-m text-orange")
            with ui.scroll_area().classes("w-full h-64 border border-line rounded-card p-2"):
                for item in plan[:100]:
                    ui.label(f"{item.source.name}  →  {item.target.name}").classes(
                        "text-label-m text-subtitle break-all"
                    )
                if len(plan) > 100:
                    ui.label(f"Còn {len(plan) - 100} file khác.").classes(
                        "text-label-m text-orange"
                    )

            def confirm_rename():
                try:
                    changed_paths = execute_audio_rename_plan(plan)
                except Exception as exc:
                    logger.exception("Could not rename sequential audio files")
                    ui.notify(f"Đổi tên thất bại: {exc}", type="negative")
                    return
                for video_id, new_path in changed_paths.items():
                    id_to_path[video_id] = new_path
                    auto_match_info[video_id] = {
                        "status": "video_id",
                        "detail": "Đã đổi tên theo Video ID",
                    }
                batch_scan_state["summary"]["mode"] = "renamed"
                refresh_right_panel()
                refresh_rename_button()
                save_right_panel_state()
                rename_dialog.close()
                ui.notify(f"Đã đổi tên {len(changed_paths)} file.", type="positive")

            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("Hủy", on_click=rename_dialog.close).props("flat")
                ui.button(
                    "Đổi tên file",
                    icon="drive_file_rename_outline",
                    on_click=confirm_rename,
                ).classes("app-button-primary")
        rename_dialog.open()

    def refresh_right_panel(*, force: bool = True):
        if not right_panel_container:
            return
        now = time.monotonic()
        if not force and now - right_panel_refresh["last"] < 1.0:
            return
        right_panel_refresh["last"] = now
        right_panel_container.clear()
        audio_types = enabled_audio_types(audio_type_settings)
        dubbed_enabled = "dubbed" in audio_types
        description_enabled = "descriptive" in audio_types
        cleanup_dubs = delete_existing and dubbed_enabled

        with right_panel_container:
            with ui.row().classes("audio-add-table-header w-full min-h-[42px] items-center font-semibold text-label-m text-muted bg-sunken border-b border-line px-2"):
                ui.label("Video ID").classes("w-2/12 p-2")
                ui.label("Audio Path").classes("w-5/12")
                ui.label("Ngôn ngữ").classes("w-2/12")
                ui.label("Trạng thái").classes("w-2/12")
                ui.label("").classes("w-1/12")
            for vid in video_ids_state["ids"]:
                current_path_value = id_to_path.get(vid, "")
                video_status = (video_processing_status if dubbed_enabled else video_description_status).get(vid, {})
                caption_status = video_caption_status.get(vid, {})
                caption_errors = video_caption_errors.get(vid, {})
                if video_source_state.get("mode") == "failed":
                    selected_repairs = _select_terminal_repair_actions(
                        video_source_state.get("failed_targets"),
                        [vid],
                        selected_languages["languages"],
                    )
                    active_languages = [
                        action["language"]
                        for action in selected_repairs.get(vid, [])
                    ]
                else:
                    active_languages = list(selected_languages["languages"])
                active_language_set = set(active_languages)
                active_caption_languages = list(selected_languages["languages"])
                active_caption_language_set = set(active_caption_languages)
                cleanup_status = video_cleanup_status.get(vid, "pending")
                video_errors = {
                    language: message
                    for language, message in video_processing_errors.get(vid, {}).items()
                    if (dubbed_enabled and language in active_language_set)
                    or language == "xử lý" or (cleanup_dubs and language == "xóa audio")
                }
                active_statuses = [video_status.get(language) for language in active_languages]
                descriptions = video_description_status.get(vid, {})
                description_complete = sum(
                    descriptions.get(lang) in ("successful", "already_added") for lang in active_languages
                )
                total_languages = len(active_languages)
                successful_count = active_statuses.count("successful")
                already_added_count = active_statuses.count("already_added")
                unsuccessful_count = active_statuses.count("unsuccessful")
                effective_success = successful_count + already_added_count
                if total_languages == 0 or not audio_types:
                    overall_status = "pending"
                    status_color = "text-warn"
                    status_icon = "schedule"
                elif (
                    (not cleanup_dubs or cleanup_status == "successful")
                    and effective_success == total_languages
                    and (not description_enabled or description_complete == total_languages)
                ):
                    overall_status = "successful"
                    status_color = "text-ok"
                    status_icon = "check_circle"
                elif (cleanup_dubs and cleanup_status == "unsuccessful") or unsuccessful_count > 0 or (description_enabled and any(
                    descriptions.get(lang) == "unsuccessful" for lang in active_languages
                )):
                    overall_status = "unsuccessful"
                    status_color = "text-bad"
                    status_icon = "error"
                else:
                    overall_status = "pending"
                    status_color = "text-warn"
                    status_icon = "schedule"
                status_text = {
                    "pending": "Chờ xử lý",
                    "successful": "Thành công",
                    "unsuccessful": "Thất bại",
                }[overall_status]

                with ui.row().classes("audio-add-table-row w-full min-h-[56px] items-center bg-white border-b border-line flex-nowrap"):
                    with ui.column().classes("w-2/12 p-2"):
                        ui.label(vid).classes("truncate px-2 py-1 font-medium text-ink")
                        if video_titles.get(vid):
                            ui.label(video_titles[vid]).classes(
                                "truncate px-2 text-2xs text-muted"
                            ).tooltip(video_titles[vid])
                        match = auto_match_info.get(vid) or {}
                        if match:
                            match_label = {
                                "mapping": "mapping.csv",
                                "video_id": "Khớp ID",
                                "duration": "Khớp thời lượng",
                                "title": "Khớp tiêu đề",
                                "sequential": "Ghép lần lượt",
                                "manual": "Thủ công",
                            }.get(match.get("status"), match.get("detail", ""))
                            ui.label(match_label).classes(
                                "px-2 text-2xs font-medium text-ok"
                            )
                        if cleanup_dubs:
                            if video_source_state.get("mode") == "failed":
                                cleanup_labels = {
                                    "pending": ("Chờ xóa đúng audio lỗi", "text-muted"),
                                    "processing": ("Đang xóa audio lỗi", "text-info"),
                                    "successful": ("Đã xóa audio lỗi", "text-ok"),
                                    "unsuccessful": ("Xóa audio lỗi thất bại", "text-bad"),
                                }
                            else:
                                cleanup_labels = {
                                    "pending": ("Chờ xóa audio cũ", "text-muted"),
                                    "processing": ("Đang xóa audio cũ", "text-info"),
                                    "successful": ("Đã xóa audio cũ", "text-ok"),
                                    "unsuccessful": ("Xóa audio thất bại", "text-bad"),
                                }
                            cleanup_text, cleanup_color = cleanup_labels.get(
                                cleanup_status, cleanup_labels["pending"]
                            )
                            ui.label(cleanup_text).classes(
                                f"px-2 text-2xs font-medium {cleanup_color}"
                            )

                    def make_path_on_change(video_id: str, input_ref):
                        def _on_change(e=None):
                            if configuration_change_blocked():
                                input_ref.value = id_to_path.get(video_id, "")
                                return
                            new_path = (input_ref.value or "").strip()
                            if id_to_path.get(video_id, "") != new_path:
                                video_processing_status.pop(video_id, None)
                                video_description_status.pop(video_id, None)
                                video_description_errors.pop(video_id, None)
                                video_processing_errors.pop(video_id, None)
                                video_caption_status.pop(video_id, None)
                                video_caption_errors.pop(video_id, None)
                                video_caption_sources.pop(video_id, None)
                                video_caption_signatures.pop(video_id, None)
                                video_cleanup_status.pop(video_id, None)
                                delete_requested.pop(video_id, None)
                                video_workflow_signatures.pop(video_id, None)
                            id_to_path[video_id] = new_path
                            auto_match_info[video_id] = {
                                "status": "manual",
                                "detail": "Đã sửa đường dẫn thủ công",
                            }
                            refresh_right_panel()
                            refresh_rename_button()
                            save_right_panel_state()

                        return _on_change

                    with ui.column().classes("w-5/12 min-w-0"):
                        path_input = ui.input("Audio Path").props("outlined clearable").classes("w-full")
                        path_input.value = current_path_value
                        path_input.on("change", make_path_on_change(vid, path_input))

                    with ui.column().classes("w-2/12 text-center ml-20"):
                        ui.label(f"{effective_success}/{total_languages}").classes("text-body-s font-medium text-subtitle")
                        if video_source_state.get("mode") == "failed":
                            ui.label(
                                ", ".join(active_languages)
                                if active_languages
                                else "Không có mã lỗi được chọn"
                            ).classes("text-2xs text-info break-all")
                        if already_added_count > 0:
                            ui.label(f"{already_added_count} đã có").classes("text-label-m text-orange")

                    with ui.column().classes("w-2/12 text-center p-2"):
                        status_tone = {
                            "pending": "warning",
                            "successful": "success",
                            "unsuccessful": "danger",
                        }[overall_status]
                        with ui.row().classes(f"app-status app-status--{status_tone} items-center justify-center gap-1 mx-auto"):
                            ui.icon(status_icon).classes(f"text-body-s {status_color}")
                            ui.label(status_text).classes(f"text-label-m font-medium {status_color}")

                    def make_delete(video_id: str):
                        def _delete():
                            if configuration_change_blocked():
                                return
                            if video_id in video_ids_state["ids"]:
                                video_ids_state["ids"].remove(video_id)
                            id_to_path.pop(video_id, None)
                            video_titles.pop(video_id, None)
                            auto_match_info.pop(video_id, None)
                            video_processing_status.pop(video_id, None)
                            video_description_status.pop(video_id, None)
                            video_description_errors.pop(video_id, None)
                            video_processing_errors.pop(video_id, None)
                            video_caption_status.pop(video_id, None)
                            video_caption_errors.pop(video_id, None)
                            video_caption_sources.pop(video_id, None)
                            video_caption_signatures.pop(video_id, None)
                            video_cleanup_status.pop(video_id, None)
                            delete_requested.pop(video_id, None)
                            video_workflow_signatures.pop(video_id, None)
                            if video_source_state.get("mode") == "manual":
                                video_source_state["manual_ids"] = list(
                                    video_ids_state["ids"]
                                )
                            else:
                                active_ids = set(video_ids_state["ids"])
                                video_source_state["failed_videos"] = [
                                    item
                                    for item in video_source_state.get("failed_videos") or []
                                    if isinstance(item, dict)
                                    and item.get("id") in active_ids
                                ]
                                failed_targets = video_source_state.get("failed_targets") or {}
                                video_source_state["failed_targets"] = {
                                    key: value
                                    for key, value in failed_targets.items()
                                    if key in active_ids
                                }
                            refresh_right_panel()
                            refresh_rename_button()
                            refresh_video_source_controls()
                            if video_ids_state["ids"]:
                                ids_textarea.value = "\n".join(video_ids_state["ids"])
                            else:
                                ids_textarea.value = ""
                            save_right_panel_state()

                        return _delete

                    with ui.column().classes("w-1/12 flex justify-center"):
                        ui.button(icon="delete", on_click=make_delete(vid)).props("flat round dense")

                with ui.row().classes("w-full items-center gap-2 bg-brand-soft border-b border-brand-tint px-4 py-2"):
                    ui.icon("record_voice_over").classes("text-brand")
                    ui.label(
                        f"Âm thanh mô tả: {description_complete}/{total_languages} ngôn ngữ"
                        if description_enabled else "Âm thanh mô tả: Đã tắt trong tác vụ này"
                    ).classes("text-label-m font-medium text-ink")
                    description_errors = {
                        lang: error for lang, error in video_description_errors.get(vid, {}).items()
                        if description_enabled and lang in active_language_set
                    }
                    if description_errors:
                        with ui.expansion(
                            f"{len(description_errors)} ngôn ngữ mô tả lỗi — xem chi tiết",
                            icon="error_outline",
                        ).classes("w-full text-label-m text-bad"):
                            for lang, error in description_errors.items():
                                ui.label(f"{lang}: {audio_error_message(error)}").classes("text-label-m whitespace-normal break-words")

                if subtitle_settings["enabled"] or caption_status:
                    caption_complete = sum(
                        1
                        for language in active_caption_languages
                        if caption_status.get(language)
                        in ("successful", "already_added")
                    )
                    with ui.row().classes(
                        "w-full items-center gap-2 bg-info-soft border-b border-line px-4 py-2"
                    ):
                        ui.icon("subtitles").classes("text-info")
                        ui.label(
                            f"Phụ đề: {caption_complete}/{len(active_caption_languages)} ngôn ngữ"
                        ).classes("text-label-m font-medium text-ink")
                        if any(
                            caption_status.get(language) == "processing"
                            for language in active_caption_languages
                        ):
                            ui.label("Đang xử lý").classes("text-label-m text-info")
                        elif (
                            caption_complete == len(active_caption_languages)
                            and active_caption_languages
                        ):
                            ui.label("Hoàn tất").classes("text-label-m text-ok")
                        elif caption_status:
                            ui.label("Còn chờ chạy tiếp").classes(
                                "text-label-m text-orange"
                            )

                active_caption_errors = {
                    language: message
                    for language, message in caption_errors.items()
                    if language in active_caption_language_set
                }
                if active_caption_errors:
                    with ui.card().classes(
                        "w-full bg-orange-soft border border-orange-line px-4 py-2 mt-1"
                    ):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("subtitles_off").classes("text-orange")
                            ui.label(f"Phụ đề video {vid} còn chờ xử lý").classes(
                                "font-semibold text-orange"
                            )
                        for error_lang, error_message in active_caption_errors.items():
                            ui.label(
                                f"Ngôn ngữ {error_lang}: {error_message}"
                            ).classes(
                                "text-body-s text-orange whitespace-normal break-words"
                            )

                if video_errors:
                    with ui.card().classes("w-full bg-bad-soft border border-bad-line px-4 py-2 mt-1"):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("error").classes("text-bad")
                            ui.label(f"Không thể cập nhật audio cho video {vid}").classes("font-semibold text-bad")
                        with ui.expansion(
                            f"{len(video_errors)} ngôn ngữ audio lỗi — xem chi tiết",
                            icon="error_outline",
                        ).classes("w-full text-label-m text-bad"):
                            for error_lang, error_message in video_errors.items():
                                ui.label(f"Ngôn ngữ {error_lang}: {audio_error_message(error_message)}").classes("text-body-s whitespace-normal break-words")
    async def _execute_add_audio():
        if _ADD_AUDIO_RUN_GUARD.locked():
            ui.notify("Tác vụ audio đang chạy ở một trang khác.", type="warning")
            return None
        audio_types = enabled_audio_types(audio_type_settings)
        if not audio_types:
            ui.notify("Hãy bật Audio ngôn ngữ hoặc Âm thanh mô tả trước khi chạy.", type="warning")
            return None
        dubbed_enabled = "dubbed" in audio_types
        description_enabled = "descriptive" in audio_types
        cleanup_dubs = delete_existing and dubbed_enabled
        if not selected_channel["id"]:
            ui.notify("Hãy chọn kênh", type="warning")
            return None
        data_channel = batch_scan_state.get("result_channel")
        if data_channel and data_channel != selected_channel["id"]:
            ui.notify(
                "Danh sách video thuộc kênh đã chọn trước đó. Hãy quét lại hoặc nhập lại Video ID cho kênh hiện tại.",
                type="warning",
            )
            return None
        if len(selected_languages["languages"]) == 0:
            ui.notify("Hãy chọn ít nhất một ngôn ngữ", type="warning")
            return None
        if len(video_ids_state["ids"]) == 0:
            ui.notify("Vui lòng nhập ít nhất một Video ID", type="warning")
            return None
        languages_to_process = list(selected_languages["languages"])
        invalid_languages = invalid_language_codes(languages_to_process)
        if invalid_languages:
            ui.notify(
                f"Mã ngôn ngữ không hợp lệ: {', '.join(invalid_languages)}",
                type="negative",
            )
            return None
        subtitles_enabled = bool(subtitle_settings.get("enabled"))
        if subtitles_enabled and not has_caption_oauth(selected_channel["id"]):
            connector = caption_oauth_actions.get("connect")
            if not callable(connector) or not await connector():
                ui.notify(
                    "Chưa cấp được quyền phụ đề nên tác vụ chưa bắt đầu.",
                    type="warning",
                )
                return None
        selective_repair = video_source_state.get("mode") == "failed"
        description_scan = selective_repair and video_source_state.get("audio_filter") == "missing_description"
        description_only = description_scan and not delete_existing
        if selective_repair:
            if video_source_state.get("failed_channel") != selected_channel["id"]:
                ui.notify(
                    "Kết quả quét lỗi không thuộc kênh đang chọn. Hãy quét lại.",
                    type="warning",
                )
                return None
            repair_actions_by_video = _select_terminal_repair_actions(
                video_source_state.get("failed_targets"),
                video_ids_state["ids"],
                languages_to_process,
            )
            if description_scan and video_source_state.get("last_scan_languages") != languages_to_process:
                ui.notify("Danh sách ngôn ngữ đã thay đổi. Hãy quét lại video thiếu âm thanh mô tả.", type="warning")
                return None
            if not repair_actions_by_video:
                ui.notify(
                    "Không có audio lỗi hoặc audio còn thiếu phù hợp với ngôn ngữ đã chọn. "
                    "Audio đã xuất bản sẽ được giữ nguyên.",
                    type="warning",
                )
                return None
        else:
            repair_actions_by_video = {
                video_id: [
                    {"language": language, "track_ids": [], "reason": "manual"}
                    for language in languages_to_process
                ]
                for video_id in video_ids_state["ids"]
            }
        job_video_ids = list(repair_actions_by_video)
        row_errors = []
        for vid in job_video_ids:
            path_text = (id_to_path.get(vid) or "").strip()
            ok, msg = validate_path_text(path_text)
            if not ok:
                row_errors.append(f"{vid}: {msg}")
        if row_errors:
            ui.notify("Một số hàng không hợp lệ. Hãy kiểm tra lại.", type="negative")
            for err in row_errors:
                logger.error(err)
            return None
        if not _ADD_AUDIO_RUN_GUARD.acquire(blocking=False):
            ui.notify("Tác vụ audio đang chạy ở một trang khác.", type="warning")
            return None
        _own_audio_run_lock(_ADD_AUDIO_RUN_GUARD)
        channel_id = selected_channel["id"]
        repeat_times = repeat_settings["times"]
        extra_minutes = repeat_settings["extra_minutes"]
        if cleanup_dubs:
            # Recheck current YouTube state on every run. Previous successful
            # uploads may have failed later; healthy tracks must be preserved.
            for vid in job_video_ids:
                video_cleanup_status.pop(vid, None)
                video_processing_status.pop(vid, None)
                delete_requested.pop(vid, None)
        if dubbed_enabled:
            video_processing_errors.clear()
        else:
            for errors in video_processing_errors.values():
                errors.pop("xử lý", None)
        if save_right_panel_state() is False:
            _release_audio_run_lock(_ADD_AUDIO_RUN_GUARD)
            ui.notify("Không thể lưu phiên xử lý. Vui lòng thử lại.", type="negative")
            return None
        with ui.dialog() as progress_dialog:
            with ui.card().classes("app-card w-96"):
                ui.label(
                    "Đang xóa và thêm âm thanh..." if delete_existing else "Đang thêm âm thanh..."
                ).classes("text-base font-semibold")
                current_video_label = ui.label("").classes("text-body-s font-medium text-info")
                status_label = ui.label("").classes("text-body-s text-subtitle")
                remaining_label = ui.label("").classes("text-label-m text-muted")
                concurrent_label = ui.label("").classes("text-label-m text-muted mt-1")
                progress_bar = ui.linear_progress(value=0)
        progress_dialog.props("persistent")
        best_effort_ui("open progress dialog", progress_dialog.open)
        total_videos = len(job_video_ids)
        tasks_by_video = {
            video_id: len(audio_types) * len(actions) + int(cleanup_dubs)
            for video_id, actions in repair_actions_by_video.items()
        }
        total_tasks = sum(tasks_by_video.values())
        completed_tasks = 0
        completed_by_video = {
            video_id: 0 for video_id in job_video_ids
        }
        overall_errors = []
        quota_notice = {"shown": False}
        max_concurrency = _clamp_upload_concurrency(
            performance_settings.get("max_concurrency")
        )
        active_uploads: dict[str, dict] = {}
        latest_audio_states: dict[str, dict] = {}
        deleted_dubbed_ids: dict[str, set[str]] = {}
        submitted_normal_audio: set[tuple[str, str]] = set()

        def delete_failed_dubs(vid: str, languages: list[str]) -> int:
            if not dubbed_enabled or not languages:
                return 200
            # This runs again on retries so a track which became published
            # after the scan is never deleted using an obsolete track list.
            states = update_audio_module.get_audio_track_states(vid, channel_id, languages)
            check_stopped()
            latest_audio_states.setdefault(vid, {}).update(states)
            deleted = deleted_dubbed_ids.setdefault(vid, set())
            failed_ids = list(dict.fromkeys(
                track_id for language in languages for state in [states.get(language, {})]
                if state.get("dubbed") == "terminal"
                for track_id in state.get("dubbed_track_ids") or [] if track_id not in deleted
            ))
            if not failed_ids:
                return 200
            result = update_audio_module.delete_track_ids(vid, channel_id, failed_ids)
            if result == 200:
                deleted.update(failed_ids)
            return result

        def refresh_upload_progress() -> None:
            summary = _upload_progress_summary(active_uploads.values())
            if summary:
                best_effort_ui(
                    "render byte upload progress",
                    lambda: concurrent_label.set_text(summary),
                )

        upload_progress_timer = ui.timer(0.5, refresh_upload_progress)

        async def run_upload(vid: str, lang: str, temp_audio_path: Path, *, descriptive: bool = False):
            check_stopped()
            statuses = video_description_status if descriptive else video_processing_status
            errors = video_description_errors if descriptive else video_processing_errors
            progress_key = f"{vid}:{lang}:{descriptive}"
            upload_progress = {
                "sent": 0,
                "total": 0,
                "started_at": time.monotonic(),
                "updated_at": time.monotonic(),
                "status": "preparing",
            }
            active_uploads[progress_key] = upload_progress
            try:
                statuses.setdefault(vid, {})[lang] = "processing"
                errors.setdefault(vid, {}).pop(lang, None)
                if save_right_panel_state() is False:
                    raise RuntimeError("Không thể lưu checkpoint trước khi thêm audio")
                best_effort_ui(
                    "render pending language",
                    lambda: refresh_right_panel(force=False),
                )

                def update_one_language():
                    if not descriptive:
                        current = update_audio_module.get_audio_track_states(vid, channel_id, [lang])
                        check_stopped()
                        state = current.get(lang, {})
                        if state.get("dubbed") in ("healthy", "inflight"):
                            return 409
                        if delete_existing and state.get("dubbed") == "terminal":
                            result = delete_failed_dubs(vid, [lang])
                            if result != 200:
                                return result
                            if latest_audio_states.get(vid, {}).get(lang, {}).get("dubbed") in ("healthy", "inflight"):
                                return 409
                    return update_audio_module.add(
                        id_video=vid,
                        channel_id=channel_id,
                        file_name=str(temp_audio_path),
                        language=lang,
                        data=None,
                        progress=upload_progress,
                        **({"audio_content_type": "descriptive"} if descriptive else {}),
                    )

                def log_retry(attempt, delay, exc):
                    logger.warning(
                        "Retry {}/3 for {}-{} in {}s: {}",
                        attempt,
                        vid,
                        lang,
                        delay,
                        exc,
                    )

                status_code = await call_audio_update_with_retry(
                    update_one_language,
                    on_retry=log_retry,
                )
                check_stopped()
                if status_code == 200:
                    statuses[vid][lang] = "successful"
                else:
                    statuses[vid][lang] = "already_added"
                if save_right_panel_state() is False:
                    raise RuntimeError("Không thể lưu checkpoint sau khi thêm audio")
            except TaskStopped:
                raise
            except Exception as exc:
                if not descriptive and upload_progress.get("registered") and (
                    upload_progress.get("file_finalized") or upload_progress.get("server_rejected")
                ):
                    submitted_normal_audio.add((vid, lang))
                statuses.setdefault(vid, {})[lang] = "unsuccessful"
                message = audio_error_message(exc)
                overall_errors.append(f"{vid}-{lang}{' (mô tả)' if descriptive else ''}: {message}")
                errors.setdefault(vid, {})[lang] = message
                save_right_panel_state()
                if _is_youtube_auth_error(exc):
                    raise
            finally:
                active_uploads.pop(progress_key, None)

        async def run_descriptions(vid: str, languages: list[str], temp_audio_path: Path):
            nonlocal completed_tasks
            if not description_enabled:
                return
            statuses = video_description_status.setdefault(vid, {})
            for lang in languages:
                check_stopped()
                try:
                    # Each language may take minutes to upload. Read its current
                    # state immediately before deleting, including old successful
                    # checkpoints whose upload subsequently failed in YouTube.
                    states = await asyncio.to_thread(
                        update_audio_module.get_audio_track_states, vid, channel_id, [lang],
                    )
                    check_stopped()
                    state = states.get(lang, {})
                    if state.get("descriptive") in ("healthy", "inflight"):
                        statuses[lang] = "already_added"
                        video_description_errors.setdefault(vid, {}).pop(lang, None)
                    elif state.get("descriptive") == "terminal" or (
                        (state.get("descriptive") == "missing" or statuses.get(lang) not in ("successful", "already_added"))
                        and (video_processing_status.get(vid, {}).get(lang) in ("successful", "already_added")
                             or (vid, lang) in submitted_normal_audio or not dubbed_enabled)
                    ):
                        failed_ids = (state.get("descriptive_track_ids") or []) if state.get("descriptive") == "terminal" else []
                        if state.get("descriptive") == "terminal" and not failed_ids:
                            raise RuntimeError("Không đọc được ID âm thanh mô tả lỗi để thay thế an toàn")
                        if failed_ids:
                            statuses[lang] = "processing"
                            video_description_errors.setdefault(vid, {}).pop(lang, None)
                            if save_right_panel_state() is False:
                                raise RuntimeError("Không thể lưu checkpoint trước khi xóa âm thanh mô tả lỗi")
                            if not await asyncio.to_thread(invalidate_description_completion, channel_id, vid, [lang]):
                                raise RuntimeError("Không thể lưu trạng thái thử lại âm thanh mô tả trong Auto Registry")
                            best_effort_ui("render descriptive delete", lambda lang=lang: status_label.set_text(
                                f"Đang xóa âm thanh mô tả lỗi: {lang}"
                            ))
                            await call_audio_update_with_retry(
                                lambda failed_ids=failed_ids: update_audio_module.delete_track_ids(vid, channel_id, failed_ids),
                            )
                            check_stopped()
                        best_effort_ui("render descriptive upload", lambda lang=lang: status_label.set_text(
                            f"Đang thêm âm thanh mô tả: {lang}"
                        ))
                        await run_upload(vid, lang, temp_audio_path, descriptive=True)
                except TaskStopped:
                    raise
                except Exception as exc:
                    statuses[lang] = "unsuccessful"
                    message = audio_error_message(exc)
                    video_description_errors.setdefault(vid, {})[lang] = message
                    overall_errors.append(f"{vid}-{lang} (mô tả): {message}")
                    if save_right_panel_state() is False:
                        raise RuntimeError("Không thể lưu lỗi thay thế âm thanh mô tả") from exc
                    if _is_youtube_auth_error(exc):
                        raise
                completed_tasks += 1
                completed_by_video[vid] += 1
                if save_right_panel_state() is False:
                    raise RuntimeError("Không thể lưu checkpoint âm thanh mô tả")
                best_effort_ui("render descriptive progress", lambda: (
                    setattr(progress_bar, "value", completed_tasks / total_tasks),
                    refresh_right_panel(force=False),
                ))

        async def run_caption_workflow(
            *,
            vid: str,
            audio_path: Path,
            languages: list[str],
        ) -> dict:
            """Generate one source SRT and publish/retry the requested languages."""
            check_stopped()
            if not subtitles_enabled:
                return {"enabled": False}

            caption_signature = {
                "channel_id": channel_id,
                "audio_path": str(audio_path),
                "languages": list(languages),
                "model": subtitle_settings["model"],
            }
            if video_caption_signatures.get(vid) != caption_signature:
                video_caption_status.pop(vid, None)
                video_caption_errors.pop(vid, None)
                video_caption_sources.pop(vid, None)
                video_caption_signatures[vid] = caption_signature

            statuses = video_caption_status.setdefault(vid, {})
            errors = video_caption_errors.setdefault(vid, {})
            missing = [
                language
                for language in languages
                if statuses.get(language) not in ("successful", "already_added")
            ]
            source = video_caption_sources.get(vid) or {}
            source_path = Path(str(source.get("source_srt_path") or ""))
            source_language = str(source.get("source_language") or "").strip()
            source_track_id = str(source.get("source_track_id") or "").strip()

            if not source_path.is_file() or not source_language:
                try:
                    best_effort_ui(
                        "render subtitle transcription state",
                        lambda: status_label.set_text(
                            f"Đang nhận dạng lời và tạo phụ đề cho video {vid}..."
                        ),
                    )
                    video_info = await asyncio.to_thread(
                        update_audio_module._get_video_info,
                        video_id=vid,
                        channel_id=channel_id,
                    )
                    check_stopped()
                    duration_seconds = (
                        video_info.duration_ms / 1000.0
                        if video_info.duration_ms > 0
                        else None
                    )
                    if not duration_seconds:
                        raise RuntimeError("YouTube không trả thời lượng video.")
                    source_language, srt_text = await asyncio.to_thread(
                        render_source_srt,
                        audio_path,
                        target_duration=duration_seconds,
                        model_name=subtitle_settings["model"],
                    )
                    check_stopped()
                    source_path = await asyncio.to_thread(
                        persist_video_source_srt,
                        vid,
                        source_language,
                        srt_text,
                    )
                    check_stopped()
                    source = {
                        "source_srt_path": str(source_path),
                        "source_language": source_language,
                        "source_track_id": "",
                    }
                    video_caption_sources[vid] = source
                    save_right_panel_state()
                except TaskStopped:
                    raise
                except Exception as exc:
                    message = str(exc)
                    for language in languages:
                        statuses[language] = "unsuccessful"
                        errors[language] = message
                    overall_errors.append(f"{vid}-phụ đề: {message}")
                    save_right_panel_state()
                    return {
                        "enabled": False,
                        "source_srt_path": "",
                        "source_language": "",
                        "languages": languages,
                        "completed_languages": [],
                    }

            completed_languages = [
                language
                for language in languages
                if statuses.get(language) in ("successful", "already_added")
            ]
            quota = get_caption_quota_status()
            if quota.get("blocked"):
                message = str(quota.get("message") or "Đã hết quota phụ đề.")
                if not quota_notice["shown"]:
                    quota_notice.update(shown=True, message=message)
                    best_effort_ui(
                        "notify caption quota",
                        lambda: ui.notify(
                            message,
                            type="warning",
                            timeout=0,
                            close_button="Đóng",
                        ),
                    )
                for language in missing:
                    statuses[language] = "pending"
                    errors[language] = message
                save_right_panel_state()
                return {
                    "enabled": True,
                    "source_srt_path": str(source_path),
                    "source_language": source_language,
                    "source_track_id": source_track_id,
                    "languages": languages,
                    "completed_languages": completed_languages,
                }

            try:
                best_effort_ui(
                    "render source caption upload state",
                    lambda: status_label.set_text(
                        f"Đang chuẩn bị phụ đề nguồn cho video {vid}..."
                    ),
                )
                source_track_id, tracks, _ = await asyncio.to_thread(
                    prepare_source_caption,
                    channel_id=channel_id,
                    video_id=vid,
                    source_language=source_language,
                    source_srt_path=source_path,
                    replace_existing=False,
                )
                check_stopped()
                source["source_track_id"] = source_track_id
                video_caption_sources[vid] = source
                for language_index, language in enumerate(languages, 1):
                    check_stopped()
                    statuses[language] = "processing"
                    errors.pop(language, None)
                    save_right_panel_state()
                    best_effort_ui(
                        "render caption language state",
                        lambda language=language, language_index=language_index: status_label.set_text(
                            f"Đang kiểm tra/đăng phụ đề {language_index}/{len(languages)}: {language}"
                        ),
                    )
                    try:
                        status = await asyncio.to_thread(
                            publish_translated_caption,
                            channel_id=channel_id,
                            video_id=vid,
                            source_track_id=source_track_id,
                            source_language=source_language,
                            source_srt_path=source_path,
                            target_language=language,
                            existing_tracks=tracks,
                            replace_existing=False,
                        )
                        check_stopped()
                        statuses[language] = status
                        completed_languages.append(language)
                    except CaptionQuotaExceededError as exc:
                        message = str(exc)
                        statuses[language] = "pending"
                        errors[language] = message
                        for remaining in languages[language_index:]:
                            statuses[remaining] = "pending"
                            errors[remaining] = message
                        if not quota_notice["shown"]:
                            quota_notice.update(shown=True, message=message)
                            best_effort_ui(
                                "notify caption quota",
                                lambda: ui.notify(
                                    message,
                                    type="warning",
                                    timeout=0,
                                    close_button="Đóng",
                                ),
                            )
                        break
                    except TaskStopped:
                        raise
                    except Exception as exc:
                        statuses[language] = "unsuccessful"
                        errors[language] = str(exc)
                        overall_errors.append(f"{vid}-phụ đề-{language}: {exc}")
                        if isinstance(exc, CaptionAuthenticationError):
                            break
                    finally:
                        save_right_panel_state()
                        best_effort_ui(
                            "render caption checkpoint",
                            lambda: refresh_right_panel(force=False),
                        )
            except CaptionQuotaExceededError as exc:
                message = str(exc)
                for language in missing:
                    statuses[language] = "pending"
                    errors[language] = message
                if not quota_notice["shown"]:
                    quota_notice.update(shown=True, message=message)
                    best_effort_ui(
                        "notify caption quota",
                        lambda: ui.notify(
                            message,
                            type="warning",
                            timeout=0,
                            close_button="Đóng",
                        ),
                    )
            except TaskStopped:
                raise
            except Exception as exc:
                message = str(exc)
                for language in missing:
                    if statuses.get(language) not in ("successful", "already_added"):
                        statuses[language] = "unsuccessful"
                        errors[language] = message
                overall_errors.append(f"{vid}-phụ đề: {message}")
            save_right_panel_state()
            return {
                "enabled": True,
                "source_srt_path": str(source_path),
                "source_language": source_language,
                "source_track_id": source_track_id,
                "languages": languages,
                "completed_languages": list(dict.fromkeys(completed_languages)),
            }

        def sync_caption_monitor(vid: str, result: dict) -> None:
            """Track submitted captions only until YouTube finishes them."""
            enabled = bool(result.get("enabled"))
            source_srt_path = str(result.get("source_srt_path") or "")
            source_language = str(result.get("source_language") or "")
            monitor_languages = (
                list(
                    dict.fromkeys(
                        [source_language] + list(result.get("languages") or [])
                    )
                )
                if enabled and source_srt_path and source_language
                else []
            )
            register_caption_monitor(
                channel_id=channel_id,
                video_id=vid,
                source_srt_path=source_srt_path,
                source_language=source_language,
                languages=monitor_languages,
            )

        waiting_videos: set[str] = set()

        def video_can_start(item: tuple[int, str]) -> bool:
            _, vid = item
            if get_audio_mutation_guard(channel_id, vid).locked():
                if vid not in waiting_videos:
                    waiting_videos.add(vid)
                    best_effort_ui("show reserved video", lambda: status_label.set_text(
                        f"{vid} — chờ tác vụ khác trên cùng video; video khác vẫn chạy"
                    ))
                return False
            return True

        async def process_video(item: tuple[int, str]) -> None:
            _, vid = item
            guard = get_audio_mutation_guard(channel_id, vid)
            while not guard.acquire(blocking=False):
                check_stopped()
                await asyncio.sleep(0.25)
            _own_audio_run_lock(guard)
            try:
                check_stopped()
                await process_owned_video(item)
            finally:
                _release_audio_run_lock(guard)

        async def process_owned_video(item: tuple[int, str]) -> None:
            nonlocal completed_tasks
            check_stopped()
            video_index, vid = item
            temp_audio_path: Path | None = None
            try:
                planned_actions = repair_actions_by_video[vid]
                file_path = Path((id_to_path.get(vid) or "").strip())
                languages_for_video = [
                    action["language"] for action in planned_actions
                ]
                repair_actions = planned_actions
                if (
                    selective_repair
                    and (description_scan or video_cleanup_status.get(vid) != "successful")
                ):
                    unreadable_now: list[str] = []
                    if description_scan:
                        current_targets = await asyncio.to_thread(
                            update_audio_module.get_missing_audio_description_targets,
                            [vid], channel_id, languages_for_video, unreadable_now,
                        )
                    else:
                        current_targets = await asyncio.to_thread(
                            update_audio_module.get_terminal_audio_repair_targets,
                            [vid], channel_id, unreadable_now,
                            include_missing_audio=True, include_processing=delete_existing,
                        )
                    check_stopped()
                    if unreadable_now:
                        raise RuntimeError(
                            "YouTube không trả trạng thái audio mới nhất; đã dừng để tránh add nhầm."
                        )
                    repair_actions = _select_terminal_repair_actions(
                        current_targets,
                        [vid],
                        languages_for_video,
                    ).get(vid, [])
                current_failed_languages = {
                    action["language"].casefold() for action in repair_actions
                }
                no_longer_failed = [
                    language
                    for language in languages_for_video
                    if language.casefold() not in current_failed_languages
                ]
                current_audio_states = await asyncio.to_thread(
                    update_audio_module.get_audio_track_states, vid, channel_id, languages_for_video,
                )
                check_stopped()
                latest_audio_states[vid] = current_audio_states
                failed_track_ids = list(
                    dict.fromkeys(
                        track_id
                        for lang, state in current_audio_states.items()
                        if dubbed_enabled and state.get("dubbed") == "terminal"
                        and (not selective_repair or lang.casefold() in current_failed_languages)
                        for track_id in state.get("dubbed_track_ids") or []
                    )
                )
                workflow_signature = _audio_workflow_signature(
                    channel_id=channel_id,
                    audio_path=id_to_path.get(vid) or "",
                    languages=languages_for_video,
                    repeat_times=repeat_times,
                    extra_minutes=extra_minutes,
                    selective_repair=selective_repair,
                    repair_track_ids=failed_track_ids,
                    description_only=description_only,
                )
                if video_workflow_signatures.get(vid) != workflow_signature:
                    video_processing_status.pop(vid, None)
                    video_description_status.pop(vid, None)
                    video_description_errors.pop(vid, None)
                    video_processing_errors.pop(vid, None)
                    video_cleanup_status.pop(vid, None)
                    delete_requested.pop(vid, None)
                    video_workflow_signatures[vid] = workflow_signature

                existing_status = video_processing_status.setdefault(vid, {})
                if cleanup_dubs and video_cleanup_status.get(vid) == "successful":
                    completed_tasks += 1
                    completed_by_video[vid] += 1
                elif cleanup_dubs:
                    # In error-scan mode this invalidates only the exact failed
                    # languages, never every configured language.
                    existing_status.clear()
                    video_processing_errors.pop(vid, None)
                    video_cleanup_status[vid] = "processing"
                    delete_requested[vid] = True
                    if save_right_panel_state() is False:
                        raise RuntimeError(
                            "Không thể lưu checkpoint trước khi xóa audio cũ"
                        )
                    best_effort_ui(
                        "render audio cleanup state",
                        lambda: (
                            current_video_label.set_text(
                                f"Video {video_index}/{total_videos}: {vid}"
                            ),
                            status_label.set_text(
                                "Bước 1/2: Giữ audio tốt, chỉ xóa audio lỗi..."
                            ),
                            refresh_right_panel(force=False),
                        ),
                    )

                    def delete_old_audio():
                        return delete_failed_dubs(
                            vid, [action["language"] for action in repair_actions],
                        )

                    def log_delete_retry(attempt, delay, exc):
                        logger.warning(
                            "Retry delete {}/3 for {} in {}s: {}",
                            attempt,
                            vid,
                            delay,
                            exc,
                        )

                    try:
                        await call_audio_update_with_retry(
                            delete_old_audio,
                            on_retry=log_delete_retry,
                        )
                        check_stopped()
                        video_cleanup_status[vid] = "successful"
                        delete_requested.pop(vid, None)
                        if save_right_panel_state() is False:
                            video_cleanup_status[vid] = "pending"
                            delete_requested[vid] = True
                            raise RuntimeError(
                                "Không thể lưu checkpoint sau khi xóa audio cũ"
                            )
                    except TaskStopped:
                        raise
                    except Exception as exc:
                        video_cleanup_status[vid] = "unsuccessful"
                        delete_requested[vid] = True
                        video_processing_errors.setdefault(vid, {})[
                            "xóa audio"
                        ] = str(exc)
                        save_right_panel_state()
                        raise

                    completed_tasks += 1
                    completed_by_video[vid] += 1
                    best_effort_ui(
                        "render completed audio cleanup",
                        lambda: (
                            setattr(
                                progress_bar,
                                "value",
                                completed_tasks / total_tasks,
                            ),
                            status_label.set_text(
                                "Bước 1/2 hoàn tất — chuẩn bị audio mới..."
                            ),
                            refresh_right_panel(force=False),
                        ),
                    )

                for language in no_longer_failed:
                    # It became READY/PUBLISHED or is still PROCESSING between
                    # the scan and this click. Either way it must not be added.
                    if dubbed_enabled:
                        existing_status[language] = "already_added"
                    if description_scan:
                        video_description_status.setdefault(vid, {})[language] = "already_added"
                for lang, state in latest_audio_states.get(vid, {}).items():
                    if dubbed_enabled and state.get("dubbed") in ("healthy", "inflight"):
                        existing_status[lang] = "already_added"
                    if description_enabled and state.get("descriptive") in ("healthy", "inflight"):
                        video_description_status.setdefault(vid, {})[lang] = "already_added"
                        video_description_errors.setdefault(vid, {}).pop(lang, None)
                if dubbed_enabled and description_only:
                    for action in repair_actions:
                        if action.get("audio_present"):
                            existing_status[action["language"]] = "already_added"
                missing_languages = [
                    lang
                    for lang in languages_for_video
                    if dubbed_enabled and existing_status.get(lang) not in ("successful", "already_added")
                ]
                skipped_count = len(languages_for_video) - len(missing_languages) if dubbed_enabled else 0
                if skipped_count:
                    completed_tasks += skipped_count
                    completed_by_video[vid] += skipped_count
                    best_effort_ui(
                        "update skipped-language progress",
                        lambda: setattr(progress_bar, "value", completed_tasks / total_tasks),
                    )
                if description_enabled and not missing_languages and all(
                    video_description_status.get(vid, {}).get(lang) in ("successful", "already_added")
                    for lang in languages_for_video
                ):
                    current_descriptions = await asyncio.to_thread(
                        update_audio_module.get_audio_track_states, vid, channel_id, languages_for_video,
                    )
                    check_stopped()
                    for lang in languages_for_video:
                        if current_descriptions.get(lang, {}).get("descriptive") in ("terminal", "missing"):
                            video_description_status[vid].pop(lang, None)
                if not missing_languages and (not description_enabled or all(
                    video_description_status.get(vid, {}).get(lang) in ("successful", "already_added")
                    for lang in languages_for_video
                )):
                    if description_enabled:
                        completed_tasks += len(languages_for_video)
                        completed_by_video[vid] += len(languages_for_video)
                    register_audio_recovery(
                        channel_id=channel_id,
                        video_id=vid,
                        audio_path=id_to_path.get(vid) or "",
                        languages=languages_for_video,
                        repeat_times=repeat_times,
                        extra_minutes=extra_minutes,
                        merge_languages=selective_repair or not delete_existing,
                    )
                    caption_result = await run_caption_workflow(
                        vid=vid,
                        audio_path=file_path,
                        languages=languages_to_process,
                    )
                    sync_caption_monitor(vid, caption_result)
                    best_effort_ui(
                        "render already-complete video",
                        lambda: (
                            current_video_label.set_text(
                                f"Video {video_index}/{total_videos}: {vid}"
                            ),
                            status_label.set_text(
                                "Đã đủ các loại audio được chọn — không cần tải lại"
                            ),
                            refresh_right_panel(force=False),
                        ),
                    )
                    return

                best_effort_ui(
                    "render current audio video",
                    lambda: (
                        current_video_label.set_text(
                            f"Video {video_index}/{total_videos}: {vid}"
                        ),
                        remaining_label.set_text(
                            f"Còn lại: {total_videos - video_index} video"
                        ),
                        status_label.set_text(
                            "Bước 2/2: Đang lấy thông tin video..."
                            if cleanup_dubs else "Đang lấy thông tin video..."
                        ),
                    ),
                )
                video_info = await asyncio.to_thread(
                    update_audio_module._get_video_info,
                    video_id=vid,
                    channel_id=channel_id,
                )
                check_stopped()
                video_duration_seconds = (
                    video_info.duration_ms / 1000.0
                    if video_info.duration_ms > 0
                    else None
                )
                best_effort_ui(
                    "render audio processing state",
                    lambda: status_label.set_text("Đang xử lý âm thanh..."),
                )
                # Normalize every supported input container/codec to one upload
                # format. This also makes M4A, FLAC, OGG, WMA, etc. reliable
                # when stream copy into their original container is impossible.
                with tempfile.NamedTemporaryFile(
                    suffix=".mp3", delete=False
                ) as temp_file:
                    temp_audio_path = Path(temp_file.name)
                await asyncio.to_thread(
                    multiply_audio,
                    input_file=normalize_path(str(file_path)),
                    output_file=str(temp_audio_path),
                    times=repeat_times,
                    extra_minutes=extra_minutes,
                    video_duration_seconds=video_duration_seconds,
                )
                check_stopped()
                best_effort_ui(
                    "render concurrent upload state",
                    lambda: concurrent_label.set_text(
                        f"Tối đa {max_concurrency} video song song; ngôn ngữ chạy lần lượt"
                    ),
                )
                for language_index, lang in enumerate(languages_for_video, 1):
                    check_stopped()
                    if lang in missing_languages:
                        best_effort_ui(
                            "render language upload state",
                            lambda language_index=language_index, lang=lang: status_label.set_text(
                                f"Đang thêm audio ngôn ngữ {language_index}/{len(languages_for_video)}: {lang}"
                            ),
                        )
                        await run_upload(
                            vid=vid,
                            lang=lang,
                            temp_audio_path=temp_audio_path,
                        )
                        completed_tasks += 1
                        completed_by_video[vid] += 1
                        if save_right_panel_state() is False:
                            raise RuntimeError("Không thể lưu checkpoint audio ngôn ngữ")
                    # Complete this language's description before moving on,
                    # including published/processing normal tracks kept above.
                    await run_descriptions(vid, [lang], temp_audio_path)
                    best_effort_ui(
                        "render completed language",
                        lambda language_index=language_index, lang=lang: (
                            setattr(
                                progress_bar,
                                "value",
                                completed_tasks / total_tasks,
                            ),
                            refresh_right_panel(force=False),
                            status_label.set_text(
                                f"Đã xử lý {language_index}/{len(languages_for_video)} ngôn ngữ: {lang}"
                            ),
                        ),
                    )
                if not dubbed_enabled or all(
                    video_processing_status.get(vid, {}).get(language)
                    in ("successful", "already_added")
                    for language in languages_for_video
                ):
                    register_audio_recovery(
                        channel_id=channel_id,
                        video_id=vid,
                        audio_path=id_to_path.get(vid) or "",
                        languages=languages_for_video,
                        repeat_times=repeat_times,
                        extra_minutes=extra_minutes,
                        merge_languages=selective_repair or not delete_existing,
                    )
                    caption_result = await run_caption_workflow(
                        vid=vid,
                        audio_path=file_path,
                        languages=languages_to_process,
                    )
                    sync_caption_monitor(vid, caption_result)
                best_effort_ui(
                    "clear sequential upload state",
                    lambda: concurrent_label.set_text(""),
                )
            finally:
                _cleanup_temp_audio_file(temp_audio_path)

        def handle_video_error(item: tuple[int, str], vid_exc: Exception) -> None:
            nonlocal completed_tasks
            _, vid = item
            logger.error("Error processing video {}: {}", vid, vid_exc)
            overall_errors.append(f"{vid}: {vid_exc}")
            video_processing_errors.setdefault(vid, {})["xử lý"] = str(vid_exc)
            remaining_for_video = max(
                0, tasks_by_video[vid] - completed_by_video.get(vid, 0)
            )
            completed_tasks = min(
                total_tasks,
                completed_tasks + remaining_for_video,
            )
            completed_by_video[vid] = tasks_by_video[vid]
            save_right_panel_state()
            best_effort_ui(
                "render failed audio video",
                lambda: (
                    setattr(progress_bar, "value", completed_tasks / total_tasks),
                    refresh_right_panel(),
                ),
            )

        try:
            await _run_concurrently_isolated(
                enumerate(job_video_ids, 1),
                process_video,
                handle_video_error,
                max_concurrency=max_concurrency,
                stop_on_error=_is_youtube_auth_error,
                can_start=video_can_start,
            )
        except TaskStopped:
            logger.info("Manual delete/add audio workflow received a stop request")
            return None
        except Exception as main_exc:
            logger.error("Main processing error: {}", main_exc)
            overall_errors.append(f"Main process: {main_exc}")
        finally:
            try:
                upload_progress_timer.deactivate()
            except RuntimeError:
                pass
            save_right_panel_state()
            best_effort_ui("close progress dialog", progress_dialog.close)
            best_effort_ui("render final audio state", refresh_right_panel)
            _release_audio_run_lock(_ADD_AUDIO_RUN_GUARD)
        total_videos = len(job_video_ids)
        successful_videos = 0
        for vid in job_video_ids:
            video_status = video_processing_status.get(vid, {})
            languages_for_video = [
                action["language"] for action in repair_actions_by_video[vid]
            ]
            total_languages = len(languages_for_video)
            successful_count = sum(
                1
                for language in languages_for_video
                if (not dubbed_enabled or video_status.get(language) in ("successful", "already_added"))
                and (not description_enabled or video_description_status.get(vid, {}).get(language) in ("successful", "already_added"))
            )
            if total_languages > 0 and successful_count == total_languages:
                successful_videos += 1
        success_percentage = successful_videos / total_videos * 100 if total_videos > 0 else 0
        if quota_notice.get("shown"):
            best_effort_ui(
                "notify deferred caption quota",
                lambda: ui.notify(
                    "Audio đã xử lý xong. Phụ đề còn thiếu đã được lưu checkpoint; "
                    "sau khi quota được đặt lại, bấm chạy lại để tiếp tục.",
                    type="warning",
                    timeout=10000,
                ),
            )
        elif overall_errors:
            best_effort_ui(
                "notify audio errors",
                lambda: ui.notify(
                    f"Tác vụ còn {len(overall_errors)} lỗi cần xử lý. "
                    "Xem trạng thái và mở chi tiết lỗi của từng video bên dưới.",
                    type="negative",
                ),
            )
        else:
            best_effort_ui(
                "notify audio completion",
                lambda: ui.notify(
                    f"Quá trình hoàn tất! {successful_videos}/{total_videos} video thành công. Kiểm tra trạng thái từng video bên dưới.",
                    type="positive" if success_percentage >= 50 else "warning",
                ),
            )

    async def handle_add_audio():
        await _run_client_independent(
            _run_in_target_slot(page, _execute_add_audio())
        )

    page = ui.column().classes("app-page audio-add-page")
    with page:
        with page_header(
            task_title,
            "Quét video cần xử lý, thêm audio theo ngôn ngữ và âm thanh mô tả từ file nhạc tương ứng."
            if delete_existing
            else "Thêm audio theo ngôn ngữ và âm thanh mô tả cho các video đã chọn.",
            eyebrow="Tác vụ",
        ):
            pass
    with page:
        channel_state, refresh_channel_display = create_channel_selection(channels, on_channel_select)
        selected_channel = channel_state
        ui_refs["refresh_channel_display"] = refresh_channel_display
    with page:
        refresh_language_chips = create_language_input_and_chips()
    if delete_existing:
        with page:
            create_audio_type_settings()
    with page:
        create_subtitle_settings()
    with page:
        create_repeat_settings()
    with page:
        main_card = ui.card().classes("app-card audio-add-main-card")
    with main_card:
        with section_header(
            "Video và file audio",
            "Quét tự động theo kênh và thư mục nhạc, hoặc nhập Video ID thủ công. "
            "Hỗ trợ MP3, M4A, WAV, AAC, FLAC, OGG, OPUS, WMA và các định dạng phổ biến khác.",
        ):
            pass

        def on_music_folder_change(e=None):
            if configuration_change_blocked():
                if ui_refs["music_folder_input"]:
                    ui_refs["music_folder_input"].value = batch_scan_state["music_folder"]
                return
            value = (
                ui_refs["music_folder_input"].value
                if ui_refs["music_folder_input"]
                else ""
            )
            batch_scan_state["music_folder"] = normalize_path(value or "")
            save_right_panel_state()

        def pick_music_folder():
            if configuration_change_blocked():
                return
            selected = select_directory(
                initial_dir=batch_scan_state["music_folder"] or None,
                title="Chọn thư mục nhạc để ghép theo Video ID",
            )
            if selected:
                batch_scan_state["music_folder"] = normalize_path(selected)
                if ui_refs["music_folder_input"]:
                    ui_refs["music_folder_input"].value = batch_scan_state["music_folder"]
                save_right_panel_state()

        def on_recursive_change(e):
            if configuration_change_blocked():
                if hasattr(e, "sender"):
                    e.sender.value = batch_scan_state["recursive"]
                return
            batch_scan_state["recursive"] = bool(e.value)
            save_right_panel_state()

        def on_duration_tolerance_change(e=None):
            if configuration_change_blocked():
                if ui_refs["duration_tolerance_input"]:
                    ui_refs["duration_tolerance_input"].value = batch_scan_state[
                        "duration_tolerance"
                    ]
                return
            input_ref = ui_refs["duration_tolerance_input"]
            try:
                value = float(input_ref.value if input_ref else 2.0)
            except (TypeError, ValueError):
                value = 2.0
            value = min(10.0, max(0.0, value))
            batch_scan_state["duration_tolerance"] = value
            if input_ref:
                input_ref.value = value
            save_right_panel_state()

        def on_video_source_change(e):
            requested_mode = str(e.value or "manual")
            current_mode = video_source_state.get("mode", "manual")
            if requested_mode not in {"manual", "failed"}:
                requested_mode = "manual"
            if configuration_change_blocked():
                if ui_refs["video_source_toggle"]:
                    ui_refs["video_source_toggle"].value = current_mode
                return
            if scan_runtime["running"]:
                ui.notify("Hãy chờ tác vụ quét hoàn tất.", type="warning")
                if ui_refs["video_source_toggle"]:
                    ui_refs["video_source_toggle"].value = current_mode
                return
            if requested_mode == current_mode:
                return

            if current_mode == "manual":
                video_source_state["manual_ids"] = list(video_ids_state["ids"])
            video_source_state["mode"] = requested_mode
            if requested_mode == "manual":
                replace_active_video_list(video_source_state.get("manual_ids") or [])
            elif video_source_state.get("failed_channel") == selected_channel["id"]:
                cached_videos = [
                    _video_from_snapshot(item)
                    for item in video_source_state.get("failed_videos") or []
                    if isinstance(item, dict)
                ]
                replace_active_video_list(
                    [video.id for video in cached_videos],
                    videos=cached_videos,
                    restore_history=True,
                )
            else:
                replace_active_video_list([])
            refresh_video_source_controls()
            save_right_panel_state()

        def on_scan_scope_change(e):
            current_scope = video_source_state.get("scan_scope", "all")
            requested_scope = str(e.value or "all")
            if requested_scope not in VIDEO_SCAN_SCOPES:
                requested_scope = "all"
            if configuration_change_blocked():
                if ui_refs["scan_scope_toggle"]:
                    ui_refs["scan_scope_toggle"].value = current_scope
                return
            video_source_state["scan_scope"] = requested_scope
            refresh_video_source_controls()
            save_right_panel_state()

        def on_recent_limit_change(e=None):
            input_ref = ui_refs.get("recent_limit_input")
            if configuration_change_blocked():
                if input_ref:
                    input_ref.value = video_source_state["recent_limit"]
                return
            value = _normalize_recent_video_limit(
                input_ref.value if input_ref else DEFAULT_RECENT_VIDEO_LIMIT
            )
            video_source_state["recent_limit"] = value
            if input_ref:
                input_ref.value = value
            save_right_panel_state()

        def on_scan_start_date_change(event):
            field = ui_refs.get("scan_start_date_input")
            if configuration_change_blocked():
                field.value = video_source_state["scan_start_date"]
                return
            try:
                value = validate_scan_start_date(event.value)
            except ValueError as exc:
                ui.notify(str(exc), type="warning")
                field.value = video_source_state["scan_start_date"]
                return
            video_source_state["scan_start_date"] = value
            save_right_panel_state()

        def on_scan_date_type_change(event):
            field = ui_refs["scan_date_type_select"]
            if configuration_change_blocked():
                field.value = video_source_state["scan_date_type"]
                return
            video_source_state["scan_date_type"] = normalize_scan_date_type(event.value)
            save_right_panel_state()

        def on_audio_filter_change(event):
            value = str(event.value or "needs_audio")
            current = video_source_state["audio_filter"]
            if value == current:
                return
            if configuration_change_blocked() or scan_runtime["running"]:
                ui_refs["audio_filter_toggle"].value = current
                return
            video_source_state["audio_filter"] = value if value in AUDIO_SCAN_FILTERS else "needs_audio"
            video_source_state["failed_channel"] = None
            video_source_state["failed_videos"] = []
            video_source_state["failed_targets"] = {}
            if video_source_state["mode"] == "failed":
                replace_active_video_list([])
            refresh_video_source_controls()
            save_right_panel_state()

        with ui.card().classes("w-full bg-canvas border border-brand-tint p-3 mb-4"):
            with ui.row().classes("w-full items-center justify-between gap-3 flex-wrap"):
                with ui.column().classes("gap-1"):
                    ui.label("Nguồn Video ID").classes("text-body-s font-semibold text-subtitle")
                    source_toggle = ui.toggle(
                        {
                            "manual": "Nhập ID thủ công",
                            "failed": "Quét ID audio cần xử lý",
                        },
                        value=video_source_state["mode"],
                        on_change=on_video_source_change,
                    ).props("no-caps")
                    ui_refs["video_source_toggle"] = source_toggle
                failed_video_scan_button = ui.button(
                    "Quét ID audio cần xử lý",
                    icon="report_problem",
                    on_click=handle_failed_video_scan,
                ).props("outline disable")
                ui_refs["failed_video_scan_button"] = failed_video_scan_button
                failed_video_scan_button.tooltip(
                    ("Lấy video có audio lỗi hoặc đang xử lý, và video có ngôn ngữ "
                     if delete_existing else "Lấy video có audio lỗi và video có ngôn ngữ ") +
                    "với cột Âm thanh trống (–)."
                )
            with ui.row().classes("w-full items-end gap-3 flex-wrap"):
                with ui.column().classes("gap-1"):
                    ui.label("Tình trạng âm thanh cần quét").classes("text-label-m font-semibold text-subtitle")
                    ui_refs["audio_filter_toggle"] = ui.toggle(
                        AUDIO_SCAN_FILTERS, value=video_source_state["audio_filter"],
                        on_change=on_audio_filter_change,
                    ).props("no-caps disable")
                with ui.column().classes("gap-1"):
                    ui.label("Phạm vi quét trên kênh").classes(
                        "text-label-m font-semibold text-subtitle"
                    )
                    scan_scope_toggle = ui.toggle(
                        VIDEO_SCAN_SCOPE_OPTIONS,
                        value=video_source_state["scan_scope"],
                        on_change=on_scan_scope_change,
                    ).props("no-caps disable")
                    ui_refs["scan_scope_toggle"] = scan_scope_toggle
                recent_limit_input = ui.number(
                    "Số video muốn quét",
                    value=video_source_state["recent_limit"],
                    min=1,
                    max=MAX_RECENT_VIDEO_LIMIT,
                    step=1,
                    on_change=on_recent_limit_change,
                ).props("outlined disable").classes("w-44")
                recent_limit_input.tooltip(
                    "Áp dụng cho Bản nháp, Đăng gần nhất và View cao nhất (chỉ tính video đang công khai). "
                    "Số video cần xử lý audio có thể ít hơn số video đã quét."
                )
                ui_refs["recent_limit_input"] = recent_limit_input
                ui_refs["scan_start_date_input"] = create_scan_date_input(
                    value=video_source_state["scan_start_date"],
                    on_change=on_scan_start_date_change,
                )
                ui_refs["scan_date_type_select"] = create_scan_date_type_select(
                    value=video_source_state["scan_date_type"], on_change=on_scan_date_type_change,
                )
            ui.label(
                "Quét thiếu âm thanh mô tả theo các mã ngôn ngữ đã nhập. "
                "Bổ sung mô tả bằng file nhạc tương ứng; giữ bản audio và mô tả đang dùng được."
            ).classes("text-label-m text-subtitle")
            video_source_status_container = ui.column().classes("w-full gap-0")
            refresh_video_source_controls()
            ui.separator().classes("my-1")
            with ui.row().classes("w-full items-end gap-2 flex-wrap"):
                music_folder_input = ui.input(
                    "Thư mục nhạc",
                    value=batch_scan_state["music_folder"],
                ).props('outlined clearable placeholder="Chọn thư mục chứa file âm thanh"').classes("flex-1 min-w-[320px]")
                music_folder_input.on("change", on_music_folder_change)
                ui_refs["music_folder_input"] = music_folder_input
                ui.button(
                    "Chọn thư mục",
                    icon="folder_open",
                    on_click=pick_music_folder,
                ).props("outline")
            with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                with ui.row().classes("items-center gap-3"):
                    recursive_switch = ui.switch(
                        "Quét cả thư mục con",
                        value=batch_scan_state["recursive"],
                        on_change=on_recursive_change,
                    ).props("dense")
                    ui_refs["recursive_switch"] = recursive_switch
                    duration_tolerance_input = ui.number(
                        "Lệch tối đa (giây)",
                        value=batch_scan_state["duration_tolerance"],
                        min=0,
                        max=10,
                        step=0.5,
                        on_change=on_duration_tolerance_change,
                    ).props("outlined dense").classes("w-36")
                    ui_refs["duration_tolerance_input"] = duration_tolerance_input
                with ui.row().classes("items-center gap-2 flex-wrap"):
                    scan_button = ui.button(
                        "Ghép theo thời lượng",
                        icon="timer",
                        on_click=handle_auto_scan,
                    ).props("outline")
                    ui_refs["scan_button"] = scan_button
                    title_button = ui.button(
                        "Ghép theo tiêu đề",
                        icon="title",
                        on_click=handle_title_scan,
                    ).props("outline")
                    ui_refs["title_button"] = title_button
                    sequential_button = ui.button(
                        "Ghép lần lượt",
                        icon="format_list_numbered",
                        on_click=handle_sequential_scan,
                    ).classes("app-button-primary")
                    ui_refs["sequential_button"] = sequential_button
                    rename_button = ui.button(
                        "Đổi tên theo Video ID",
                        icon="drive_file_rename_outline",
                        on_click=open_rename_dialog,
                    ).props("outline disable")
                    ui_refs["rename_button"] = rename_button
            ui.label(
                "Ghép theo thời lượng dùng thời lượng video YouTube và mức sai lệch bên trên. "
                "Một file nhạc có thể tự ghép cho nhiều Video ID nếu từng video đều nằm trong mức sai lệch. "
                "Ghép theo tiêu đề chỉ cần toàn bộ tiêu đề YouTube xuất hiện trong tên file, "
                "không cần giống 100%. Vẫn có thể dùng Ghép lần lượt hoặc mapping.csv."
            ).classes("text-label-m text-subtitle")
            scan_preview_container = ui.column().classes("w-full gap-1")
            refresh_scan_preview()
            refresh_rename_button()
            refresh_video_source_controls()

        with ui.row().classes("w-full items-start gap-5 flex-wrap"):
            with ui.column().classes("w-72 shrink-0"):
                def handle_ids_textarea_change(e=None):
                    on_ids_input()
                ids_textarea = ui.textarea(
                    label="Danh sách Video ID",
                    on_change=handle_ids_textarea_change,
                ).props('outlined autogrow color=primary placeholder="Nhập mỗi dòng một ID"').classes("w-full")
                ui_refs["ids_textarea"] = ids_textarea
            with ui.column().classes("flex-1 min-w-[560px]"):
                right_panel_container = ui.column().classes("audio-add-table w-full gap-1")
                def on_ids_input():
                    if configuration_change_blocked():
                        ids_textarea.value = "\n".join(video_ids_state["ids"])
                        return
                    if video_source_state.get("mode") != "manual":
                        ids_textarea.value = "\n".join(video_ids_state["ids"])
                        return
                    video_ids_state["ids"] = parse_ids_from_text(ids_textarea.value or "")
                    video_source_state["manual_ids"] = list(video_ids_state["ids"])
                    batch_scan_state["result_channel"] = selected_channel["id"]
                    to_delete_path = [k for k in id_to_path.keys() if k not in video_ids_state["ids"]]
                    for k in to_delete_path:
                        del id_to_path[k]
                        video_titles.pop(k, None)
                        auto_match_info.pop(k, None)
                        video_processing_status.pop(k, None)
                        video_description_status.pop(k, None)
                        video_description_errors.pop(k, None)
                        video_processing_errors.pop(k, None)
                        video_cleanup_status.pop(k, None)
                        delete_requested.pop(k, None)
                        video_workflow_signatures.pop(k, None)
                    refresh_right_panel()
                    refresh_rename_button()
                    refresh_video_source_controls()
                    save_right_panel_state()
                refresh_right_panel()
        load_right_panel_state()

        state_sync_timer = {
            "value": None,
            "observed_active_run": _ADD_AUDIO_RUN_GUARD.locked(),
        }

        def deactivate_state_sync_timer() -> None:
            timer = state_sync_timer["value"]
            if timer is not None:
                try:
                    timer.deactivate()
                except RuntimeError:
                    pass

        def sync_persisted_running_state() -> None:
            """Let a freshly reloaded page follow its detached worker's state."""
            if not client_is_alive():
                deactivate_state_sync_timer()
                return

            run_is_active = _ADD_AUDIO_RUN_GUARD.locked()
            if run_is_active:
                state_sync_timer["observed_active_run"] = True
            if not run_is_active and not state_sync_timer["observed_active_run"]:
                deactivate_state_sync_timer()
                return

            try:
                state = state_manager.load_state(state_key) or {}
                refreshed_statuses = _restore_language_statuses(
                    state.get("video_processing_status"), reset_processing=False
                )
                refreshed_errors = state.get("video_processing_errors") or {}
                refreshed_descriptions = _restore_language_statuses(
                    state.get("video_description_status"), reset_processing=False,
                )
                refreshed_description_errors = state.get("video_description_errors") or {}
                refreshed_cleanup = _restore_cleanup_statuses(
                    state.get("video_cleanup_status"), reset_processing=False
                )
                refreshed_delete_requests = state.get("delete_requested") or {}
                refreshed_signatures = state.get("video_workflow_signatures") or {}
                if (
                    refreshed_statuses != video_processing_status
                    or refreshed_errors != video_processing_errors
                    or refreshed_descriptions != video_description_status
                    or refreshed_description_errors != video_description_errors
                    or refreshed_cleanup != video_cleanup_status
                    or refreshed_delete_requests != delete_requested
                    or refreshed_signatures != video_workflow_signatures
                ):
                    video_processing_status.clear()
                    video_description_status.clear()
                    video_description_errors.clear()
                    video_processing_status.update(refreshed_statuses)
                    video_description_status.update(refreshed_descriptions)
                    video_description_errors.update(refreshed_description_errors)
                    video_processing_errors.clear()
                    video_processing_errors.update(refreshed_errors)
                    video_cleanup_status.clear()
                    video_cleanup_status.update(refreshed_cleanup)
                    delete_requested.clear()
                    delete_requested.update(refreshed_delete_requests)
                    video_workflow_signatures.clear()
                    video_workflow_signatures.update(refreshed_signatures)
                    refresh_right_panel(force=False)
            except Exception as exc:
                logger.warning("Failed to sync add-audio checkpoint: {}", exc)

            if not run_is_active:
                deactivate_state_sync_timer()

        state_sync_timer["value"] = ui.timer(0.5, sync_persisted_running_state)

        def clear_all_inputs():
            """Clear this page and its checkpoint without touching Auto Registry."""
            if configuration_change_blocked():
                return
            try:
                suppress_autosave["value"] = True
                audio_type_settings["audio_content_types"] = list(AUDIO_CONTENT_TYPES)
                for key in ("dubbed_switch", "description_switch"):
                    if ui_refs[key]:
                        ui_refs[key].value = True
                if ui_refs["ids_textarea"]:
                    ui_refs["ids_textarea"].value = ""
                if ui_refs["language_input"]:
                    ui_refs["language_input"].value = ""
                if ui_refs["times_input"]:
                    ui_refs["times_input"].value = 2
                if ui_refs["minutes_input"]:
                    ui_refs["minutes_input"].value = 0
                if ui_refs["concurrency_input"]:
                    ui_refs["concurrency_input"].value = DEFAULT_AUDIO_UPLOAD_CONCURRENCY
                if ui_refs["music_folder_input"]:
                    ui_refs["music_folder_input"].value = ""
                if ui_refs["recursive_switch"]:
                    ui_refs["recursive_switch"].value = True
                if ui_refs["duration_tolerance_input"]:
                    ui_refs["duration_tolerance_input"].value = 2.0
                if ui_refs["scan_scope_toggle"]:
                    ui_refs["scan_scope_toggle"].value = "all"
                if ui_refs["audio_filter_toggle"]:
                    ui_refs["audio_filter_toggle"].value = "needs_audio"
                if ui_refs["scan_start_date_input"]:
                    ui_refs["scan_start_date_input"].value = ""
                if ui_refs["scan_date_type_select"]:
                    ui_refs["scan_date_type_select"].value = DEFAULT_SCAN_DATE_TYPE
                if ui_refs["recent_limit_input"]:
                    ui_refs["recent_limit_input"].value = DEFAULT_RECENT_VIDEO_LIMIT
                _clear_audio_ui_workflow_data(
                    video_ids_state,
                    id_to_path,
                    video_titles,
                    auto_match_info,
                    video_processing_status,
                    video_processing_errors,
                    video_description_status,
                    video_description_errors,
                    video_caption_status,
                    video_caption_errors,
                    video_caption_sources,
                    video_caption_signatures,
                    video_cleanup_status,
                    delete_requested,
                    video_workflow_signatures,
                    audio_path_history,
                )
                selected_channel["id"] = None
                selected_languages["languages"] = []
                repeat_settings["times"] = 2
                repeat_settings["extra_minutes"] = 0
                performance_settings["max_concurrency"] = DEFAULT_AUDIO_UPLOAD_CONCURRENCY
                performance_settings["mode"] = _AUDIO_UPLOAD_CONCURRENCY_MODE
                batch_scan_state["music_folder"] = ""
                batch_scan_state["recursive"] = True
                batch_scan_state["duration_tolerance"] = 2.0
                batch_scan_state["result_channel"] = None
                batch_scan_state["summary"] = {}
                batch_scan_state["issues"] = []
                batch_scan_state["extra_files"] = []
                video_source_state["mode"] = "manual"
                video_source_state["manual_ids"] = []
                video_source_state["failed_channel"] = None
                video_source_state["failed_videos"] = []
                video_source_state["failed_targets"] = {}
                video_source_state["scan_total"] = 0
                video_source_state["scan_skipped"] = 0
                video_source_state["scan_scope"] = "all"
                video_source_state["audio_filter"] = "needs_audio"
                video_source_state["scan_start_date"] = ""
                video_source_state["scan_date_type"] = DEFAULT_SCAN_DATE_TYPE
                video_source_state["recent_limit"] = DEFAULT_RECENT_VIDEO_LIMIT
                video_source_state["last_scan_scope"] = None
                video_source_state["last_scan_start_date"] = ""
                video_source_state["last_scan_end_date"] = None
                video_source_state["last_scan_limit"] = None
                refresh_right_panel()
                refresh_scan_preview()
                refresh_rename_button()
                refresh_video_source_controls()
                if ui_refs["refresh_language_chips"]:
                    ui_refs["refresh_language_chips"]()
                if ui_refs["refresh_channel_display"]:
                    ui_refs["refresh_channel_display"]()
            finally:
                suppress_autosave["value"] = False
            save_right_panel_state()
            ui.notify(
                "Đã xóa dữ liệu trên UI; Auto Registry vẫn được giữ nguyên.",
                type="info",
            )

        async def stop_running_task():
            """Stop owned workers while preserving every UI/checkpoint value."""
            scan_task = scan_runtime.get("task")
            scan_was_running = bool(
                scan_task is not None
                and scan_task is not asyncio.current_task()
                and not scan_task.done()
            )

            with _ACTIVE_AUDIO_RUNS_LOCK:
                has_audio_worker = bool(_ACTIVE_AUDIO_RUNS)
            if has_audio_worker or scan_was_running or _ADD_AUDIO_RUN_GUARD.locked():
                ui.notify(
                    "Đang dừng tác vụ an toàn và chờ worker nhả khóa...",
                    type="info",
                    timeout=5000,
                )

            stopped_workers = await _stop_active_audio_runs()
            if stopped_workers or scan_was_running:
                message = (
                    "Đã dừng tác vụ và nhả khóa. UI được giữ nguyên để kiểm tra hoặc chạy tiếp; "
                    "Auto Registry vẫn hoạt động."
                )
            else:
                message = "Không có tác vụ nào đang chạy. UI và Auto Registry được giữ nguyên."
            ui.notify(message, type="positive" if stopped_workers or scan_was_running else "info")

        with ui.row().classes("w-full gap-2 mt-3"):
            ui.button(
                start_label,
                icon="play_arrow",
                on_click=handle_add_audio,
            ).classes("app-button-primary flex-1")
            ui.button(
                "Dừng tác vụ đang chạy",
                icon="stop_circle",
                on_click=stop_running_task,
            ).classes("audio-add-destructive flex-1")
            ui.button(
                "Xóa dữ liệu",
                icon="delete_sweep",
                on_click=clear_all_inputs,
            ).classes("app-button-secondary flex-1")
