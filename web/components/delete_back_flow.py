# RECOVERED: clean-room implementation based on NiceGUI components & delete_back_flow pipeline API
import asyncio
import csv
import threading
from datetime import datetime
from pathlib import Path

from loguru import logger
from nicegui import context, ui

from src.channel_store import channel_store
from src.module.delete_video_module import delete_video_module
from src.module.list_videos_module import list_videos_module
from src.module.upload_video_module import upload_video_module
from src.music_assignment import build_balanced_music_plan
from src.state_manager import state_manager
from src.task_runtime import (
    TaskStopped,
    bind_run_context,
    create_run_context,
    current_run_context,
)
from src.utils import (
    AUDIO_EXTENSIONS,
    VIDEO_EXTENSIONS,
    FFprobeError,
    get_channels_info,
    get_video_duration,
    list_media_files,
    mux_audio_into_video,
    normalize_path,
)
from web.components.common import create_channel_selection, select_directory, select_file
from web.components.drawer import nav_state
from web.theme import app_card, page_header, section_header, workflow_steps

STATE_KEY = "delete_back_flow"
ORIGINAL_AUDIO_RENDER_MODE = "original_music_named_v2"
_DELETE_LOG_FILENAME = "deleted_back_videos.csv"
MAX_ACTIVE_VIDEOS = 5
MAX_FFMPEG_JOBS = 5
MAX_UPLOAD_JOBS = 2
MAX_WAIT_JOBS = 5
MAX_DELETE_JOBS = 5
COPYRIGHT_WAIT_TIMEOUT_SECONDS = 1800
COPYRIGHT_POLL_INTERVAL_SECONDS = 5
COPYRIGHT_CHECK_STARTED = "UPLOAD_CHECKS_DATA_COPYRIGHT_STATUS_STARTED"
COPYRIGHT_CHECK_NOT_STARTED = "UPLOAD_CHECKS_DATA_COPYRIGHT_STATUS_NOT_STARTED"
COPYRIGHT_CHECK_COMPLETED = "UPLOAD_CHECKS_DATA_COPYRIGHT_STATUS_COMPLETED"
COPYRIGHT_DELETE_READY_STATUSES = {
    COPYRIGHT_CHECK_STARTED,
    COPYRIGHT_CHECK_COMPLETED,
}

_FLOW_RUN_GUARD = threading.Lock()
_ACTIVE_FLOW_RUN = {"parent": None, "children": {}, "task": None}
_FLOW_STOP_REQUESTED = {"value": False}
_DELETE_LOG_LOCK = threading.Lock()
_STATE_CHECKPOINT_LOCK = threading.RLock()
_OUTPUT_NAME_LOCK = threading.Lock()
_RESERVED_OUTPUT_PATHS: set[str] = set()
REMOTE_UPLOAD_CHECKPOINT_FIELDS = (
    "video_id",
    "frontend_upload_id",
    "scotty_resource_id",
)
PERSIST_FIELDS = (
    "music",
    "music_path",
    "audio_path",
    "output_path",
    "render_audio_mode",
    "video_id",
    "frontend_upload_id",
    "scotty_resource_id",
    "delete_requested",
)

STEP_STYLE = {
    "pending": ("hourglass_empty", "text-faint", "Chờ"),
    "processing": ("autorenew", "text-info", "Đang xử lý..."),
    "successful": ("check_circle", "text-ok", "Thành công"),
    "stopped": ("stop_circle", "text-warn", "Đã dừng"),
    "error": ("error", "text-bad", "Lỗi"),
    "skipped": ("skip_next", "text-faint", "Bỏ qua"),
}

LOG_STYLE = {
    "info": "text-subtitle",
    "success": "text-ok font-medium",
    "error": "text-bad font-medium",
    "warning": "text-warn",
}


def _human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024:
            if unit == "B":
                return f"{num:.0f} {unit}"
            return f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} TB"


def _fmt_duration(seconds: float | None) -> str:
    if seconds is None or seconds <= 0:
        return "--:--"
    total = int(seconds)
    m, s = divmod(total, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _new_steps() -> dict:
    return {
        "merge": "pending",
        "upload": "pending",
        "wait": "pending",
        "delete_back": "pending",
    }


def _copyright_check_allows_delete(status: object) -> bool:
    """Delete as soon as YouTube has actually started its copyright check."""
    return str(status or "").strip() in COPYRIGHT_DELETE_READY_STATUSES


def _restore_steps(saved_steps: dict | None, *, reset_processing: bool) -> dict:
    """Build a complete step map and recover an interrupted local run.

    A process which disappears unexpectedly cannot complete the current step.
    On the next app launch that step must therefore be available for retry, while
    completed steps remain immutable and are not repeated.
    """
    steps = {**_new_steps(), **(saved_steps or {})}
    if reset_processing:
        for key, value in steps.items():
            if value == "processing":
                steps[key] = "pending"
    return steps


def _restore_delete_back_steps(saved: dict, *, reset_processing: bool) -> dict:
    """Re-render legacy gated outputs only before any upload side effect."""
    steps = _restore_steps(saved.get("steps"), reset_processing=reset_processing)
    if (
        reset_processing
        and steps["merge"] == "successful"
        and saved.get("render_audio_mode") != ORIGINAL_AUDIO_RENDER_MODE
        and not any(
            saved.get(field)
            for field in (
                "video_id", "frontend_upload_id", "scotty_resource_id",
                "delete_requested",
            )
        )
        and not any(
            steps[key] == "successful" for key in ("upload", "wait", "delete_back")
        )
    ):
        steps["merge"] = "pending"
    return steps


def _reserve_music_output_path(
    output_folder: str,
    music: Path,
    index: int,
) -> Path:
    """Reserve a collision-free MP4 name derived from the input song."""
    folder = Path(output_folder)
    stem = music.stem.strip() or f"output_{index}"
    with _OUTPUT_NAME_LOCK:
        suffix = 1
        while True:
            filename = f"{stem}.mp4" if suffix == 1 else f"{stem} ({suffix}).mp4"
            candidate = folder / filename
            reservation_key = str(candidate.resolve(strict=False)).casefold()
            if not candidate.exists() and reservation_key not in _RESERVED_OUTPUT_PATHS:
                _RESERVED_OUTPUT_PATHS.add(reservation_key)
                return candidate
            suffix += 1


def _release_music_output_path(path: Path) -> None:
    with _OUTPUT_NAME_LOCK:
        _RESERVED_OUTPUT_PATHS.discard(
            str(path.resolve(strict=False)).casefold()
        )


async def _render_delete_back_output(
    item: dict, output_folder: str, music: Path, index: int, overlay_png: str | None,
    *, loop_transition: bool = False, channel_name: str | None = None,
) -> None:
    """Mux the original, uninterrupted music; never create a 3s/7s track."""
    music_path = str(music)
    video_out_path = _reserve_music_output_path(output_folder, music, index)
    video_out = str(video_out_path)
    item.update(
        music=music.name,
        music_path=music_path,
        audio_path=music_path,
        output_path=video_out,
    )
    run_context = current_run_context()
    if run_context is not None:
        # The source MP3 is user data, not a temporary output to clean up.
        run_context.register_cleanup_path(video_out)

    try:
        duration = await asyncio.to_thread(get_video_duration, music_path)
        await asyncio.to_thread(
            mux_audio_into_video,
            video_file=item["path"],
            audio_file=music_path,
            video_out=video_out,
            duration=duration,
            overlay_png=overlay_png or None,
            loop_transition=loop_transition,
            **({"channel_name": channel_name} if channel_name else {}),
        )
        item["render_audio_mode"] = ORIGINAL_AUDIO_RENDER_MODE
        if run_context is not None:
            run_context.keep_path(video_out)
    finally:
        _release_music_output_path(video_out_path)


def _replace_status_snapshot(target: dict, source: dict) -> None:
    """Keep the saved-state source in sync with the latest checkpoint."""
    target.clear()
    target.update(source)


def _run_finalizers(steps: list[tuple[str, object]]) -> list[Exception]:
    """Run every cleanup step so a UI failure cannot leave the flow locked."""
    errors = []
    for name, callback in steps:
        try:
            callback()
        except Exception as exc:
            errors.append(exc)
            logger.exception("Delete-Back finalizer '{}' failed: {}", name, exc)
    return errors


def _status_source_path(status: dict) -> str:
    """Return a comparable source path without requiring the file to exist."""
    value = normalize_path(str(status.get("source_path") or ""))
    if not value:
        return ""
    return str(Path(value).resolve(strict=False)).casefold()


def _saved_status_for_source(statuses: dict, name: str, source_path: str) -> dict:
    """Return a checkpoint only when it belongs to this exact input file."""
    saved = (statuses or {}).get(name, {})
    if not isinstance(saved, dict):
        return {}
    saved_path = _status_source_path(saved)
    current_path = _status_source_path({"source_path": source_path})
    if saved_path and current_path and saved_path != current_path:
        return {}
    return saved


def _merge_remote_upload_checkpoints(
    current_statuses: dict,
    persisted_statuses: dict,
) -> dict:
    """Keep durable YouTube IDs when an older page saves a stale snapshot.

    NiceGUI can briefly keep the old page alive while a refreshed page is
    created.  Both pages used to replace the complete ``statuses`` object, so a
    stale item whose IDs were still empty could erase IDs checkpointed by the
    background upload.  Remote upload IDs are immutable for one source file;
    preserve their latest non-empty values while normal status fields continue
    to be saved normally.
    """
    merged = {
        name: dict(entry)
        for name, entry in (persisted_statuses or {}).items()
        if isinstance(entry, dict)
    }
    for name, current in (current_statuses or {}).items():
        entry = dict(current) if isinstance(current, dict) else {}
        persisted = merged.get(name, {})
        current_path = _status_source_path(entry)
        persisted_path = _status_source_path(persisted)
        same_source = (
            not current_path
            or not persisted_path
            or current_path == persisted_path
        )
        if same_source:
            for field in REMOTE_UPLOAD_CHECKPOINT_FIELDS:
                if not entry.get(field) and persisted.get(field):
                    entry[field] = persisted[field]
        merged[name] = entry
    return merged


def _replace_video_items_unless_processing(
    videos_state: dict, items: list, *, is_processing: bool
) -> bool:
    """Do not replace item objects that active workers are updating."""
    if is_processing:
        return False
    videos_state["items"] = items
    return True


def _upload_resume_point(item: dict) -> str:
    """Return the first upload side effect that is not durably checkpointed."""
    if item.get("video_id"):
        return "done"
    if item.get("frontend_upload_id") and item.get("scotty_resource_id"):
        return "create_video"
    return "upload"


def _repair_missing_upload_input(item: dict) -> bool:
    """Make a corrupted local checkpoint safe to retry.

    A completed remote upload no longer needs the merged local file.  Otherwise,
    a missing output means the merge must run again before upload.  This also
    repairs checkpoints written by the old state-sync race where ``output_path``
    was replaced with an empty value while FFmpeg was still running.
    """
    steps = item.setdefault("steps", _new_steps())
    if steps.get("upload") == "successful":
        return False
    if _upload_resume_point(item) != "upload":
        return False

    output_path = normalize_path(str(item.get("output_path") or ""))
    if output_path and Path(output_path).is_file():
        return False

    changed = False
    for step_key in ("merge", "upload", "wait", "delete_back"):
        if steps.get(step_key) != "pending":
            steps[step_key] = "pending"
            changed = True
    if item.get("output_path"):
        item["output_path"] = ""
        changed = True
    return changed


def _require_checkpoint(persist, label: str) -> None:
    """Never start the next remote operation if its recovery point was not saved."""
    if persist() is False:
        raise RuntimeError(f"Không thể lưu checkpoint khôi phục: {label}")


def _log_deleted(
    output_folder: str,
    video_id: str,
    channel_id: str,
    channel_name: str,
    title: str = "",
):
    try:
        with _DELETE_LOG_LOCK:
            log_file = Path(normalize_path(output_folder)) / _DELETE_LOG_FILENAME
            log_file.parent.mkdir(parents=True, exist_ok=True)
            exists = log_file.exists()
            with log_file.open("a", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                if not exists:
                    writer.writerow(
                        ["video_id", "channel_id", "channel_name", "title", "deleted_at"]
                    )
                writer.writerow(
                    [
                        video_id,
                        channel_id,
                        channel_name,
                        title,
                        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    ]
                )
    except Exception as exc:
        logger.error(f"Không ghi được {_DELETE_LOG_FILENAME}: {exc}")


def create_delete_back_flow_page():
    try:
        page_client = context.client
    except RuntimeError:
        page_client = None

    ui_lifecycle = {"available": page_client is not None}
    paths_state = {"video_folder": "", "music_folder": "", "output_folder": ""}
    options_state = {"loop_transition": True, "match_music_by_name": True, "channel_logo_enabled": True}
    selected_channel = {"id": None}
    videos_state = {"items": []}
    saved_status_map = {}
    suppress_autosave = {"value": False}
    stop_requested = _FLOW_STOP_REQUESTED
    processing = {"value": False}
    active_run = _ACTIVE_FLOW_RUN

    ui_refs = {
        "refresh_channel_display": None,
        "refresh_overlay": None,
        "match_switch": None,
        "transition_switch": None,
        "logo_switch": None,
        "process_btn": None,
        "stop_btn": None,
        "clear_btn": None,
    }
    folder_selectors = {}
    progress_refs = {
        "panel": None,
        "current": None,
        "step": None,
        "remaining": None,
        "log": None,
    }

    def client_is_alive() -> bool:
        """Return whether this page's NiceGUI client can still receive UI updates."""
        return (
            ui_lifecycle["available"]
            and page_client is not None
            and not getattr(page_client, "_deleted", False)
        )

    def element_is_alive(element) -> bool:
        return (
            client_is_alive()
            and element is not None
            and not getattr(element, "is_deleted", False)
        )

    def safe_element_call(element, method: str, *args) -> bool:
        """Update an element unless its page was closed or reloaded meanwhile."""
        if not element_is_alive(element):
            return False
        try:
            getattr(element, method)(*args)
            return True
        except RuntimeError as exc:
            if "has been deleted" in str(exc):
                return False
            raise

    def safe_notify(message: str, **kwargs) -> bool:
        if not client_is_alive():
            return False
        try:
            with page_client:
                ui.notify(message, **kwargs)
            return True
        except RuntimeError as exc:
            if "has been deleted" in str(exc):
                return False
            raise

    def configuration_change_blocked() -> bool:
        """Keep the inputs stable while a detached page still owns a run."""
        if not _FLOW_RUN_GUARD.locked():
            return False
        safe_notify(
            "Delete-Back Flow đang chạy; chưa thể thay đổi cấu hình.",
            type="warning",
        )
        return True

    def mark_client_unavailable() -> None:
        """Let backend workers finish and checkpoint when the browser disconnects."""
        ui_lifecycle["available"] = False
        logger.info(
            "Delete-Back page disconnected; backend flow will continue and save checkpoints"
        )

    if page_client is not None:
        page_client.on_disconnect(mark_client_unavailable)

    def save_state(*, clear_statuses: bool = False) -> bool:
        if suppress_autosave["value"]:
            return False
        statuses = {}
        for it in videos_state["items"]:
            entry = {
                "steps": dict(it["steps"]),
                "source_path": normalize_path(str(it.get("path") or "")),
            }
            for field in PERSIST_FIELDS:
                entry[field] = it.get(field, "")
            statuses[it["name"]] = entry
        try:
            # The lock makes load+merge+save atomic across all browser page
            # instances in this process.  Without it, a refreshed/stale page
            # can win the final write and replace newly checkpointed IDs with
            # empty strings.
            with _STATE_CHECKPOINT_LOCK:
                if not clear_statuses:
                    latest_state = state_manager.load_state(STATE_KEY) or {}
                    statuses = _merge_remote_upload_checkpoints(
                        statuses,
                        latest_state.get("statuses") or {},
                    )

                    # Keep the live item objects consistent with any durable
                    # checkpoint recovered from a newer page instance.
                    for it in videos_state["items"]:
                        saved = statuses.get(it["name"], {})
                        for field in REMOTE_UPLOAD_CHECKPOINT_FIELDS:
                            if saved.get(field) and not it.get(field):
                                it[field] = saved[field]

                saved_ok = state_manager.save_state(
                    STATE_KEY,
                    {
                        "video_folder": paths_state["video_folder"],
                        "music_folder": paths_state["music_folder"],
                        "output_folder": paths_state["output_folder"],
                        "match_music_by_name": options_state["match_music_by_name"],
                        "loop_transition": options_state["loop_transition"],
                        "channel_logo_enabled": options_state["channel_logo_enabled"],
                        "selected_channel": selected_channel["id"],
                        "statuses": statuses,
                    },
                )
                if saved_ok:
                    _replace_status_snapshot(saved_status_map, statuses)
                return saved_ok
        except Exception as e:
            logger.error(f"Failed to save delete_back_flow state: {e}")
            return False

    def load_state():
        try:
            state = state_manager.load_state(STATE_KEY)
            if not state:
                return
            paths_state["video_folder"] = state.get("video_folder", "")
            paths_state["music_folder"] = state.get("music_folder", "")
            paths_state["output_folder"] = state.get("output_folder", "")
            options_state["match_music_by_name"] = bool(state.get("match_music_by_name", True))
            options_state["loop_transition"] = bool(state.get("loop_transition", True))
            options_state["channel_logo_enabled"] = bool(state.get("channel_logo_enabled", True))
            selected_channel["id"] = state.get("selected_channel")
            _replace_status_snapshot(saved_status_map, state.get("statuses", {}))

            def update_ui():
                if not client_is_alive():
                    return
                previous_suppression = suppress_autosave["value"]
                suppress_autosave["value"] = True
                try:
                    for render in folder_selectors.values():
                        render()
                    if ui_refs["match_switch"]:
                        ui_refs["match_switch"].value = options_state["match_music_by_name"]
                    if ui_refs["transition_switch"]:
                        ui_refs["transition_switch"].value = options_state["loop_transition"]
                    if ui_refs.get("logo_switch"):
                        ui_refs["logo_switch"].value = options_state["channel_logo_enabled"]
                    if selected_channel["id"] and ui_refs["refresh_channel_display"]:
                        ui_refs["refresh_channel_display"]()
                    if ui_refs.get("refresh_overlay"):
                        ui_refs["refresh_overlay"]()
                    load_videos()
                finally:
                    suppress_autosave["value"] = previous_suppression

            ui.timer(0.5, update_ui, once=True)
        except Exception as e:
            logger.error(f"Failed to load delete_back_flow state: {e}")

    def load_videos():
        try:
            folder = normalize_path(paths_state["video_folder"])
            items = []
            recovered_interrupted_step = False
            reset_processing = not _FLOW_RUN_GUARD.locked()
            if folder and Path(folder).is_dir():
                for p in list_media_files(folder, VIDEO_EXTENSIONS):
                    saved = _saved_status_for_source(
                        saved_status_map,
                        p.name,
                        str(p),
                    )
                    try:
                        size = p.stat().st_size
                    except OSError:
                        size = 0

                    item = {
                        "name": p.name,
                        "path": str(p),
                        "size": size,
                        "duration": None,
                        "duration_error": "",
                        "steps": _restore_delete_back_steps(
                            saved,
                            reset_processing=reset_processing,
                        ),
                    }
                    for field in PERSIST_FIELDS:
                        item[field] = saved.get(field, "")

                    if reset_processing and _repair_missing_upload_input(item):
                        recovered_interrupted_step = True

                    if reset_processing and item["steps"] != _restore_steps(
                        saved.get("steps"), reset_processing=False
                    ):
                        recovered_interrupted_step = True

                    items.append(item)
            if not _replace_video_items_unless_processing(
                videos_state,
                items,
                is_processing=processing["value"],
            ):
                return
            if recovered_interrupted_step:
                # Persist the recovery immediately. A second power loss before
                # the user clicks Process still leaves the work retryable.
                save_state()
            refresh_video_list()
            if items:
                ui.timer(0.05, load_durations, once=True)
        except Exception as e:
            logger.error(f"Error loading videos: {e}")

    async def load_durations():
        for item in videos_state["items"]:
            if item["duration"] is None:
                try:
                    item["duration"] = await asyncio.to_thread(
                        get_video_duration, item["path"]
                    )
                    item["duration_error"] = ""
                except FFprobeError as exc:
                    item["duration_error"] = str(exc)
                except Exception as exc:
                    item["duration_error"] = f"Unexpected metadata error: {exc}"
                    logger.exception(
                        "Unexpected duration error for {}: {}", item["path"], exc
                    )
                refresh_video_list()

    state_sync_timer = {
        "value": None,
        "observed_active_run": _FLOW_RUN_GUARD.locked(),
    }

    def deactivate_state_sync_timer() -> None:
        timer = state_sync_timer["value"]
        if timer is not None:
            try:
                timer.deactivate()
            except RuntimeError:
                pass

    def sync_persisted_running_state() -> None:
        """Reattach a refreshed page to the latest durable backend checkpoint."""
        if not client_is_alive():
            deactivate_state_sync_timer()
            return
        if processing["value"]:
            # This page owns the live item objects.  Reading an older database
            # snapshot here can erase output_path while FFmpeg is still running.
            state_sync_timer["observed_active_run"] = True
            return
        detached_run_active = _FLOW_RUN_GUARD.locked()
        if detached_run_active:
            state_sync_timer["observed_active_run"] = True

        state = state_manager.load_state(STATE_KEY)
        if not state:
            if not detached_run_active and not state_sync_timer["observed_active_run"]:
                deactivate_state_sync_timer()
            return

        statuses = state.get("statuses") or {}
        _replace_status_snapshot(saved_status_map, statuses)
        changed = False
        for item in videos_state["items"]:
            saved = _saved_status_for_source(
                statuses,
                item["name"],
                item["path"],
            )
            if not saved:
                continue
            restored_steps = _restore_steps(
                saved.get("steps"), reset_processing=False
            )
            if item["steps"] != restored_steps:
                item["steps"] = restored_steps
                changed = True
            for field in PERSIST_FIELDS:
                restored_value = saved.get(field, "")
                if item.get(field) != restored_value:
                    item[field] = restored_value
                    changed = True
        if changed:
            refresh_video_list()

        safe_element_call(
            ui_refs.get("process_btn"), "set_enabled", not detached_run_active
        )
        safe_element_call(
            ui_refs.get("clear_btn"), "set_enabled", not detached_run_active
        )
        if detached_run_active:
            safe_element_call(progress_refs.get("panel"), "set_visibility", True)
            safe_element_call(
                progress_refs.get("current"),
                "set_text",
                "Tiến trình đang tiếp tục ở nền sau khi trang được tải lại.",
            )
            safe_element_call(
                progress_refs.get("step"),
                "set_text",
                "Trang này đang hiển thị tiến trình đã lưu.",
            )
        elif state_sync_timer["observed_active_run"]:
            deactivate_state_sync_timer()

    def step_badge(status: str, error_text: str = ""):
        icon, color, label = STEP_STYLE.get(status, STEP_STYLE["pending"])
        row = ui.row().classes(f"app-step-chip app-step-chip--{status} items-center justify-center gap-1 flex-nowrap")
        if error_text and status in ("error", "unsuccessful"):
            row.tooltip(error_text)
        with row:
            ui.icon(icon).classes(f"text-sm shrink-0 {color}")
            ui.label(label).classes(f"text-xs font-medium whitespace-nowrap {color}")

    def refresh_video_list():
        if not element_is_alive(video_list_container):
            return
        video_list_container.clear()
        items = videos_state["items"]
        with video_list_container:
            with ui.row().classes("items-center gap-2 mb-1"):
                ui.icon("video_library").classes("text-muted")
                ui.label(f"Tìm thấy {len(items)} video").classes(
                    "text-body-s font-semibold text-subtitle"
                )

            if not items:
                ui.label("Chưa chọn folder video hoặc folder không có video nào.").classes(
                    "text-muted italic text-label-m py-4"
                )
                return

            with ui.row().classes(
                "w-full min-h-[42px] items-center font-semibold text-label-m text-muted bg-sunken border-b border-line px-3"
            ):
                ui.label("#").classes("w-1/12")
                ui.label("Video").classes("w-3/12")
                ui.label("ID").classes("w-2/12")
                ui.label("Nhạc").classes("w-2/12")
                ui.label("Ghép nhạc").classes("w-1/12 text-center")
                ui.label("Upload").classes("w-1/12 text-center")
                ui.label("Chờ xử lý").classes("w-1/12 text-center")
                ui.label("Xóa - Back").classes("w-1/12 text-center")

            for idx, item in enumerate(items, 1):
                steps = item["steps"]
                with ui.row().classes(
                    "w-full min-h-[54px] items-center bg-white px-3 py-1 border-b border-line flex-nowrap hover:bg-sunken"
                ):
                    ui.label(str(idx)).classes("w-1/12 text-label-m text-muted")
                    with ui.column().classes("w-3/12 min-w-0 gap-0"):
                        ui.label(item["name"]).classes(
                            "truncate text-body-s font-medium text-ink"
                        ).tooltip(item["name"])
                        size_str = _human_size(item["size"])
                        if item.get("duration_error"):
                            dur_str = "không đọc được duration"
                        elif item["duration"] is None:
                            dur_str = "đang đọc..."
                        else:
                            dur_str = _fmt_duration(item["duration"])
                        meta_label = ui.label(f"{size_str} · {dur_str}").classes("text-label-m text-faint")
                        if item.get("duration_error"):
                            meta_label.tooltip(item["duration_error"])

                    vid = item.get("video_id")
                    with ui.column().classes("w-2/12 min-w-0"):
                        if vid:
                            ui.label(vid).classes(
                                "truncate text-label-m font-medium text-brand"
                            ).tooltip(vid)
                        else:
                            ui.label("—").classes("text-label-m text-faint")

                    music_name = item.get("music") or "—"
                    ui.label(music_name).classes(
                        "w-2/12 truncate text-label-m text-subtitle"
                    ).tooltip(music_name)

                    step_errors = item.get("step_errors") or {}
                    with ui.element("div").classes("w-1/12 flex justify-center"):
                        step_badge(steps["merge"], step_errors.get("merge", ""))
                    with ui.element("div").classes("w-1/12 flex justify-center"):
                        step_badge(steps["upload"], step_errors.get("upload", ""))
                    with ui.element("div").classes("w-1/12 flex justify-center"):
                        step_badge(steps["wait"], step_errors.get("wait", ""))
                    with ui.element("div").classes("w-1/12 flex justify-center"):
                        step_badge(steps["delete_back"], step_errors.get("delete_back", ""))

    def push_log(message: str, level: str = "info"):
        log_col = progress_refs["log"]
        if not element_is_alive(log_col):
            return
        style_cls = LOG_STYLE.get(level, LOG_STYLE["info"])
        ts = datetime.now().strftime("%H:%M:%S")
        try:
            with log_col:
                ui.label(f"[{ts}] {message}").classes(f"text-xs font-mono {style_cls}")
        except RuntimeError as exc:
            if "has been deleted" not in str(exc):
                raise

    def set_processing_ui(is_processing: bool):
        processing["value"] = is_processing
        if is_processing:
            nav_state.lock("/reup/delete-back-flow", "Đang chạy Delete-Back Flow, hãy bấm Dừng trước khi chuyển trang.")
            safe_element_call(ui_refs["process_btn"], "set_visibility", False)
            safe_element_call(ui_refs["stop_btn"], "set_visibility", True)
            safe_element_call(ui_refs["stop_btn"], "set_enabled", True)
            safe_element_call(ui_refs["clear_btn"], "set_enabled", False)
            safe_element_call(progress_refs["panel"], "set_visibility", True)
        else:
            nav_state.unlock("/reup/delete-back-flow")
            safe_element_call(ui_refs["process_btn"], "set_visibility", True)
            safe_element_call(ui_refs["stop_btn"], "set_visibility", False)
            safe_element_call(ui_refs["clear_btn"], "set_enabled", True)

    async def step_merge(item, output_folder, musics, index, run_config):
        """Ghép nhạc gốc liên tục, không áp dụng mute 3 giây / 7 giây."""
        if item.get("duration") is None:
            item["duration"] = await asyncio.to_thread(
                get_video_duration, item["path"]
            )
            item["duration_error"] = ""

        music = run_config["music_plan"][index]

        logo_enabled = bool(run_config.get("channel_logo_enabled", True))
        await _render_delete_back_output(
            item, output_folder, music, index + 1,
            run_config["overlay_png"] if logo_enabled else "",
            loop_transition=run_config["loop_transition"],
            **({"channel_name": run_config["watermark_channel_name"]} if logo_enabled and run_config.get("watermark_channel_name") else {}),
        )

    async def step_upload(item, output_folder, musics, index, run_config):
        channel_id = run_config["channel_id"]
        resume_point = _upload_resume_point(item)
        if resume_point == "done":
            return
        assert channel_id, "Chưa chọn kênh"

        if resume_point == "upload":
            upload_prog = {"sent": 0, "total": 0}
            item["upload_progress"] = upload_prog
            result = await asyncio.to_thread(
                upload_video_module.upload,
                channel_id=channel_id,
                file_path=item["output_path"],
                index=index + 1,
                progress=upload_prog,
            )
            item["frontend_upload_id"] = result["frontend_upload_id"]
            item["scotty_resource_id"] = result["scotty_resource_id"]
            _require_checkpoint(save_state, "upload resource IDs")

        video_id = await asyncio.to_thread(
            upload_video_module.create_video,
            channel_id=channel_id,
            title=Path(item.get("output_path") or item.get("music") or item["name"]).stem,
            frontend_upload_id=item["frontend_upload_id"],
            scotty_resource_id=item["scotty_resource_id"],
        )
        item["video_id"] = video_id
        _require_checkpoint(save_state, "video ID")

    async def step_wait_processed(item, output_folder, musics, index, run_config):
        channel_id = run_config["channel_id"]
        assert channel_id, "Chưa chọn kênh"
        video_id = item.get("video_id")
        assert video_id, "Chưa có Video ID"

        started_at = asyncio.get_running_loop().time()
        attempt = 0
        previous_status = object()
        while True:
            attempt += 1
            run_context = current_run_context()
            if run_context is not None:
                run_context.checkpoint()
            if stop_requested["value"]:
                raise TaskStopped()
            item["wait_attempt"] = attempt
            statuses = await asyncio.to_thread(
                list_videos_module.get_copyright_statuses, channel_id, {video_id}
            )
            st = (statuses or {}).get(video_id)
            if _copyright_check_allows_delete(st):
                push_log(
                    f"{item['name']} - YouTube đã bắt đầu kiểm tra; chuyển sang xóa ngay",
                    "success",
                )
                return

            elapsed = int(asyncio.get_running_loop().time() - started_at)
            status_text = st or "chưa tìm thấy video trên YouTube Studio"
            safe_element_call(
                progress_refs.get("step"),
                "set_text",
                f"{item['name']}: lần kiểm tra {attempt} — {status_text} ({elapsed}s)",
            )
            if st != previous_status or attempt == 1 or attempt % 6 == 0:
                push_log(
                    f"{item['name']} - YouTube check #{attempt}: {status_text}",
                    "warning" if st is None else "info",
                )
                previous_status = st

            remaining = COPYRIGHT_WAIT_TIMEOUT_SECONDS - (
                asyncio.get_running_loop().time() - started_at
            )
            if remaining <= 0:
                break
            sleep_seconds = min(COPYRIGHT_POLL_INTERVAL_SECONDS, remaining)
            for _ in range(max(1, int(sleep_seconds * 10))):
                if run_context is not None:
                    run_context.checkpoint()
                await asyncio.sleep(0.1)
        raise TimeoutError(
            "YouTube chưa bắt đầu kiểm tra bản quyền sau "
            f"{COPYRIGHT_WAIT_TIMEOUT_SECONDS} giây; trạng thái cuối: "
            f"{previous_status or 'không tìm thấy video'}"
        )

    async def step_delete_back(item, output_folder, musics, index, run_config):
        channel_id = run_config["channel_id"]
        assert channel_id, "Chưa chọn kênh"
        video_id = item.get("video_id")
        assert video_id, "Chưa có Video ID"

        if item.get("delete_requested"):
            # The app may have lost power after YouTube accepted the deletion,
            # but before the HTTP response could be checkpointed. Verify first
            # instead of blindly issuing a second destructive request.
            statuses = await asyncio.to_thread(
                list_videos_module.get_copyright_statuses, channel_id, {video_id}
            )
            if video_id not in (statuses or {}):
                _log_deleted(
                    output_folder=output_folder,
                    video_id=video_id,
                    channel_id=channel_id,
                    channel_name=run_config["channel_name"],
                    title=item["name"],
                )
                return
            item["delete_requested"] = False
            _require_checkpoint(save_state, "delete verification")

        item["delete_requested"] = True
        _require_checkpoint(save_state, "delete request")
        code = await asyncio.to_thread(
            delete_video_module.delete, video_id, channel_id
        )
        if code in (200, 204):
            _log_deleted(
                output_folder=output_folder,
                video_id=video_id,
                channel_id=channel_id,
                channel_name=run_config["channel_name"],
                title=item["name"],
            )
        else:
            raise RuntimeError(f"Xóa thất bại với status code HTTP {code}")

    STEP_SEQUENCE = [
        ("merge", "Ghép nhạc", step_merge),
        ("upload", "Upload", step_upload),
        ("wait", "Chờ bắt đầu kiểm tra bản quyền", step_wait_processed),
        ("delete_back", "Xóa - Back", step_delete_back),
    ]

    def update_parallel_progress(total: int, stats: dict) -> None:
        active = sum(
            1
            for item in videos_state["items"]
            if any(value == "processing" for value in item["steps"].values())
        )
        finished = stats["finished"]
        safe_element_call(
            progress_refs.get("current"),
            "set_text",
            f"Đang chạy {active}/{MAX_ACTIVE_VIDEOS} video song song",
        )
        safe_element_call(
            progress_refs.get("step"),
            "set_text",
            f"Hoàn tất {finished}/{total} — Lỗi {stats['failed']}",
        )
        safe_element_call(
            progress_refs.get("remaining"),
            "set_text",
            f"Còn lại: {max(0, total - finished)} video",
        )

    async def run_video_item(
        orig_index: int,
        item: dict,
        output_folder: str,
        musics: list,
        run_config: dict,
        step_limits: dict,
        errors: list,
        stats: dict,
        total: int,
    ) -> None:
        context_key = f"{orig_index}:{item['path']}"
        context = create_run_context(f"delete_back_video_{orig_index}")
        active_run["children"][context_key] = context
        failed = False
        file_index = orig_index + 1
        try:
            with bind_run_context(context):
                if _repair_missing_upload_input(item):
                    save_state()
                for step_key in _new_steps():
                    if item["steps"].get(step_key) == "processing":
                        item["steps"][step_key] = "pending"

                push_log(f"Video {file_index}: {item['name']}", "info")
                refresh_video_list()
                update_parallel_progress(total, stats)

                for step_key, step_name, step_fn in STEP_SEQUENCE:
                    if stop_requested["value"] or context.stopped:
                        raise TaskStopped()
                    if item["steps"].get(step_key) == "successful":
                        continue

                    item["steps"][step_key] = "processing"
                    if item.get("step_errors"):
                        item["step_errors"].pop(step_key, None)
                    save_state()
                    push_log(f"{item['name']} - {step_name}: đang xử lý", "info")
                    refresh_video_list()
                    save_state()
                    update_parallel_progress(total, stats)
                    try:
                        async with step_limits[step_key]:
                            context.checkpoint()
                            await step_fn(
                                item,
                                output_folder,
                                musics,
                                orig_index,
                                run_config,
                            )
                        item["steps"][step_key] = "successful"
                        if item.get("step_errors"):
                            item["step_errors"].pop(step_key, None)
                        save_state()
                        push_log(
                            f"{item['name']} - {step_name}: thành công",
                            "success",
                        )
                    except TaskStopped:
                        item["steps"][step_key] = "stopped"
                        save_state()
                        raise
                    except Exception as exc:
                        if context.stopped or stop_requested["value"]:
                            item["steps"][step_key] = "stopped"
                            save_state()
                            raise TaskStopped() from exc
                        item["steps"][step_key] = "error"
                        item.setdefault("step_errors", {})[step_key] = str(exc)
                        failed = True
                        errors.append(f"{item['name']} [{step_name}]: {exc}")
                        save_state()
                        logger.error(
                            "Delete-Back step '{}' failed for {}: {}",
                            step_key,
                            item["name"],
                            exc,
                        )
                        push_log(
                            f"{item['name']} - {step_name}: lỗi {exc}",
                            "error",
                        )
                        break
                    finally:
                        refresh_video_list()
                        save_state()
                        update_parallel_progress(total, stats)
        except TaskStopped:
            for step_key, value in item["steps"].items():
                if value == "processing":
                    item["steps"][step_key] = "stopped"
            push_log(f"{item['name']}: đã dừng", "warning")
        finally:
            context.cleanup()
            active_run["children"].pop(context_key, None)
            stats["finished"] += 1
            if failed:
                stats["failed"] += 1
            refresh_video_list()
            save_state()
            update_parallel_progress(total, stats)

    async def run_parallel_queue(
        pending_items: list,
        output_folder: str,
        musics: list,
        run_config: dict,
        errors: list,
    ) -> dict:
        queue: asyncio.Queue = asyncio.Queue()
        for entry in pending_items:
            queue.put_nowait(entry)

        stats = {"finished": 0, "failed": 0}
        step_limits = {
            "merge": asyncio.Semaphore(MAX_FFMPEG_JOBS),
            "upload": asyncio.Semaphore(MAX_UPLOAD_JOBS),
            "wait": asyncio.Semaphore(MAX_WAIT_JOBS),
            "delete_back": asyncio.Semaphore(MAX_DELETE_JOBS),
        }

        async def worker() -> None:
            while not stop_requested["value"]:
                try:
                    orig_index, item = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                try:
                    await run_video_item(
                        orig_index,
                        item,
                        output_folder,
                        musics,
                        run_config,
                        step_limits,
                        errors,
                        stats,
                        len(pending_items),
                    )
                finally:
                    queue.task_done()

        workers = [
            asyncio.create_task(worker())
            for _ in range(min(MAX_ACTIVE_VIDEOS, len(pending_items)))
        ]
        worker_results = await asyncio.gather(*workers, return_exceptions=True)
        for result in worker_results:
            if isinstance(result, BaseException):
                stats["failed"] += 1
                errors.append(f"Lỗi worker: {result}")
                logger.error("Delete-Back worker failed: {}", result)
        return stats

    async def handle_process():
        if processing["value"]:
            safe_notify("Delete-Back Flow đang chạy", type="warning")
            return
        if _FLOW_RUN_GUARD.locked():
            safe_notify("Delete-Back Flow đang chạy ở một trang khác.", type="warning")
            return
        if not selected_channel["id"]:
            safe_notify("Vui lòng chọn kênh trước khi xử lý", type="warning")
            return
        if not paths_state["video_folder"]:
            safe_notify("Vui lòng chọn folder video", type="warning")
            return
        if not paths_state["music_folder"]:
            safe_notify("Vui lòng chọn folder nhạc", type="warning")
            return
        if not paths_state["output_folder"]:
            safe_notify("Vui lòng chọn folder output", type="warning")
            return

        music_dir = normalize_path(paths_state["music_folder"])
        musics = list_media_files(music_dir, AUDIO_EXTENSIONS)
        if not musics:
            safe_notify(f"Folder nhạc không có file {AUDIO_EXTENSIONS}", type="warning")
            return

        output_folder = normalize_path(paths_state["output_folder"])
        try:
            Path(output_folder).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            safe_notify(f"Không tạo được folder output: {exc}", type="negative")
            return

        pending_items = [
            (index, item)
            for index, item in enumerate(videos_state["items"])
            if any(st != "successful" for st in item["steps"].values())
        ]
        if not pending_items:
            safe_notify("Tất cả video đã hoàn thành thành công!", type="info")
            return

        channel_snapshot = get_channels_info(selected_channel["id"])
        if not channel_snapshot:
            safe_notify("Không tìm thấy dữ liệu kênh đã chọn", type="negative")
            return
        try:
            music_plan = build_balanced_music_plan(
                musics,
                videos_state["items"],
                randomize=True,
                match_by_name=bool(options_state["match_music_by_name"]),
            )
        except ValueError as exc:
            safe_notify(str(exc), type="warning")
            return

        logo_enabled = bool(options_state["channel_logo_enabled"])
        run_config = {
            "channel_id": selected_channel["id"],
            "channel_name": channel_snapshot.name or selected_channel["id"],
            "watermark_channel_name": (channel_snapshot.name or "").strip() if logo_enabled else "",
            "match_music_by_name": bool(options_state["match_music_by_name"]),
            "loop_transition": bool(options_state["loop_transition"]),
            "channel_logo_enabled": logo_enabled,
            "music_plan": music_plan,
            "overlay_png": (channel_snapshot.overlay_png or "") if logo_enabled else "",
        }

        if not _FLOW_RUN_GUARD.acquire(blocking=False):
            safe_notify(
                "Delete-Back Flow đang chạy ở một cửa sổ khác.",
                type="warning",
            )
            return

        active_run["task"] = asyncio.current_task()

        stop_requested["value"] = False
        stopped = False
        total_items = len(pending_items)
        errors = []
        run_context = None
        try:
            run_context = create_run_context("delete_back_flow")
            active_run["parent"] = run_context
            active_run["children"].clear()
            set_processing_ui(True)
            push_log("Đang kiểm tra phiên YouTube trước khi xử lý video...", "info")
            with bind_run_context(run_context):
                await asyncio.to_thread(upload_video_module.validate_session, run_config["channel_id"])
            push_log(
                f"Bắt đầu Delete-Back Flow — tối đa {MAX_ACTIVE_VIDEOS} video song song",
                "info",
            )
            stats = await run_parallel_queue(
                pending_items,
                output_folder,
                musics,
                run_config,
                errors,
            )
            stopped = stop_requested["value"] or run_context.stopped
            update_parallel_progress(total_items, stats)
        except TaskStopped:
            stopped = True
        except Exception as exc:
            errors.append(f"Lỗi batch: {exc}")
            save_state()
            logger.exception("Delete-Back batch failed: {}", exc)
            push_log(f"Batch thất bại: {exc}", "error")
        finally:
            # Persist and release backend ownership even if the old page was
            # closed and one of its UI elements can no longer be updated.
            finalizers = [("persist final state", save_state)]
            if run_context is not None:
                finalizers.append(("cleanup parent run context", run_context.cleanup))
            finalizers.extend(
                [
                    (
                        "clear active run references",
                        lambda: (
                            active_run.__setitem__("parent", None),
                            active_run["children"].clear(),
                            active_run.__setitem__("task", None),
                        ),
                    ),
                    ("release flow guard", _FLOW_RUN_GUARD.release),
                    ("reset processing UI", lambda: set_processing_ui(False)),
                ]
            )
            _run_finalizers(finalizers)

        done_count = sum(
            1
            for item in videos_state["items"]
            if all(value == "successful" for value in item["steps"].values())
        )
        if stopped:
            safe_element_call(progress_refs.get("step"), "set_text", "Đã dừng")
            push_log("Đã dừng theo yêu cầu. Có thể bấm Xử lý để chạy lại.", "warning")
            safe_notify(
                f"Đã dừng. {done_count}/{len(videos_state['items'])} video hoàn thành.",
                type="info",
            )
        elif errors:
            push_log("Quá trình kết thúc với một số video lỗi.", "error")
            safe_notify(
                f"Hoàn tất với lỗi. {done_count}/{len(videos_state['items'])} video thành công.",
                type="warning",
            )
        else:
            push_log("Delete-Back Flow đã hoàn tất.", "success")
            safe_notify("Quá trình xử lý kết thúc.", type="positive")

    async def handle_stop():
        stop_requested["value"] = True
        safe_element_call(ui_refs.get("stop_btn"), "set_enabled", False)
        safe_element_call(
            progress_refs.get("step"),
            "set_text",
            "Đang dừng tác vụ hiện tại...",
        )
        push_log("Đã nhấn Dừng. Đang kết thúc tài nguyên của tác vụ hiện tại...", "warning")
        contexts = []
        parent = active_run.get("parent")
        if parent is not None:
            contexts.append(parent)
        contexts.extend(list(active_run["children"].values()))
        if contexts:
            await asyncio.gather(
                *(asyncio.to_thread(context.request_stop) for context in contexts),
                return_exceptions=True,
            )

        task = active_run.get("task")
        if task is not None and task is not asyncio.current_task() and not task.done():
            await asyncio.gather(asyncio.shield(task), return_exceptions=True)
        if (
            _FLOW_RUN_GUARD.locked()
            and active_run.get("parent") is None
            and not active_run["children"]
            and not active_run.get("task")
        ):
            try:
                _FLOW_RUN_GUARD.release()
            except RuntimeError:
                pass
        safe_notify(
            "Đã dừng tác vụ và nhả khóa. Dữ liệu trên UI được giữ nguyên.",
            type="positive",
        )

    def clear_all_inputs():
        if configuration_change_blocked():
            return
        try:
            suppress_autosave["value"] = True
            paths_state["video_folder"] = ""
            paths_state["music_folder"] = ""
            paths_state["output_folder"] = ""
            options_state["match_music_by_name"] = True
            options_state["loop_transition"] = True
            options_state["channel_logo_enabled"] = True
            selected_channel["id"] = None
            videos_state["items"] = []
            saved_status_map.clear()
            for render in folder_selectors.values():
                render()
            if ui_refs["match_switch"]:
                ui_refs["match_switch"].value = True
            if ui_refs["transition_switch"]:
                ui_refs["transition_switch"].value = True
            if ui_refs.get("logo_switch"):
                ui_refs["logo_switch"].value = True
            if ui_refs["refresh_channel_display"]:
                ui_refs["refresh_channel_display"]()
            if ui_refs.get("refresh_overlay"):
                ui_refs["refresh_overlay"]()
            refresh_video_list()
        finally:
            suppress_autosave["value"] = False
        save_state(clear_statuses=True)
        safe_notify("Đã xóa tất cả input và trạng thái", type="info")

    def build_folder_selector(key: str, label: str, placeholder: str, icon: str):
        card = ui.card().classes(
            "app-flow-folder flex-1 min-w-[280px] p-3 cursor-pointer transition-colors"
        )

        def pick_folder():
            if configuration_change_blocked():
                return
            chosen = select_directory(
                initial_dir=paths_state[key], title=f"Chọn {label}"
            )
            if chosen:
                paths_state[key] = chosen
                render()
                save_state()
                if key == "video_folder":
                    load_videos()

        def clear_folder(e=None):
            if configuration_change_blocked():
                return
            paths_state[key] = ""
            render()
            save_state()
            if key == "video_folder":
                load_videos()

        card.on("click", pick_folder)

        def render():
            path = paths_state[key]
            card.clear()
            with card:
                with ui.row().classes("items-center gap-3 w-full flex-nowrap"):
                    ui.icon(icon).classes("text-2xl shrink-0 text-brand")
                    with ui.column().classes("gap-0 min-w-0 flex-1"):
                        ui.label(label).classes(
                            "text-label-m font-semibold text-subtitle"
                        )
                        if path:
                            ui.label(path).classes(
                                "text-body-s text-ink truncate"
                            ).tooltip(path)
                        else:
                            ui.label(placeholder).classes(
                                "text-body-s text-faint italic truncate"
                            )

                    if path:
                        ui.button(icon="close", on_click=clear_folder).props(
                            "flat round dense size=sm color=grey"
                        ).classes("shrink-0")

        folder_selectors[key] = render
        render()

    channels = get_channels_info() or []

    page = ui.column().classes("app-page")
    with page:
        with page_header(
            "Xóa Back flow",
            "Ghép nhạc gốc liên tục (không ngắt 3s/7s), upload, chờ xử lý và Xóa - Back.",
            eyebrow="Quy trình",
        ):
            pass
        workflow_steps(
            [
                {"title": "Ghép nhạc", "description": "Giữ nguyên nhạc gốc", "state": "current"},
                {"title": "Upload", "description": "Đăng video lên kênh", "state": "pending"},
                {"title": "Chờ xử lý", "description": "Đợi YouTube bắt đầu kiểm tra", "state": "pending"},
                {"title": "Xóa - Back", "description": "Hoàn tất quy trình", "state": "pending"},
            ]
        )
        main_container = ui.column().classes("w-full gap-4")
    with main_container:
        with app_card(compact=True):
            with section_header(
                "Thiết lập quy trình",
                "Chọn kênh, nguồn video, nguồn nhạc và nơi lưu file đầu ra.",
            ):
                pass

        def on_channel_select(channel_id: str):
            if (
                selected_channel["id"] != channel_id
                and configuration_change_blocked()
            ):
                return
            selected_channel["id"] = channel_id
            save_state()
            if ui_refs.get("refresh_overlay"):
                ui_refs["refresh_overlay"]()

        _, refresh_channel_display = create_channel_selection(
            channels,
            on_channel_select,
            initial_selected_ids=selected_channel["id"],
            can_change_selection=lambda: not configuration_change_blocked(),
            selection_state=selected_channel,
        )
        ui_refs["refresh_channel_display"] = refresh_channel_display

        def pick_overlay():
            if configuration_change_blocked():
                return
            cid = selected_channel["id"]
            if not cid:
                safe_notify("Hãy chọn kênh trước", type="warning")
                return
            path = select_file(title="Chọn ảnh tên kênh (PNG)")
            if path:
                channel_store.set_overlay_png(cid, path)
                refresh_overlay_display()
                safe_notify("Đã gán ảnh tên kênh cho kênh này", type="positive")

        def clear_overlay():
            if configuration_change_blocked():
                return
            cid = selected_channel["id"]
            if cid:
                channel_store.set_overlay_png(cid, "")
                refresh_overlay_display()

        def on_logo_change(e):
            if configuration_change_blocked():
                safe_element_call(
                    ui_refs.get("logo_switch"),
                    "set_value",
                    options_state["channel_logo_enabled"],
                )
                return
            options_state["channel_logo_enabled"] = bool(e.value)
            save_state()
            refresh_overlay_display()

        ui_refs["logo_switch"] = ui.switch(
            "Chèn logo / tên kênh lên video",
            value=options_state["channel_logo_enabled"],
            on_change=on_logo_change,
        ).tooltip(
            "Bật: chèn ảnh PNG của kênh (hoặc chữ tên kênh lượn sóng đổi góc mỗi 10 phút nếu chưa gán PNG). "
            "Tắt: xuất video không chèn logo hay tên kênh."
        )

        overlay_row = ui.row().classes("items-center gap-2 mt-1 w-full flex-nowrap")

        def refresh_overlay_display():
            overlay_row.clear()
            with overlay_row:
                cid = selected_channel["id"]
                if not cid:
                    ui.label(
                        "Chọn kênh để gán ảnh tên kênh (overlay phủ toàn khung)"
                    ).classes("text-label-m text-faint italic")
                    return
                if not options_state["channel_logo_enabled"]:
                    ui.icon("visibility_off").classes("text-muted shrink-0")
                    ui.label("Ảnh tên kênh:").classes("text-label-m text-subtitle shrink-0")
                    ui.label("Đã tắt chèn logo / tên kênh").classes(
                        "text-label-m font-medium text-muted truncate max-w-[240px]"
                    ).tooltip(
                        "Đang tắt chèn logo PNG và chữ tên kênh lượn sóng khi xuất video."
                    )
                    return

                ch = get_channels_info(cid)
                png = channel_store.get_overlay_png(cid)
                ch_name = ((ch.name if ch else "") or "").strip()
                exists = Path(normalize_path(png)).is_file() if png else False

                if exists:
                    text = Path(png).name
                    color = "text-ok"
                    icon_name = "check_circle"
                elif png:
                    text = f"Không tồn tại: {Path(png).name}"
                    color = "text-bad"
                    icon_name = "error"
                else:
                    icon_name, color = "auto_awesome", "text-info"
                    text = (
                        f"Chữ lượn sóng: {ch_name} (10 phút/góc)"
                        if ch_name
                        else "Tự động: chữ tên kênh lượn sóng (10 phút/góc)"
                    )

                ui.icon(icon_name).classes(f"{color} shrink-0")
                ui.label("Ảnh tên kênh:").classes("text-label-m text-subtitle shrink-0")
                ui.label(text).classes(
                    f"text-label-m font-medium {color} truncate max-w-[240px]"
                ).tooltip(
                    png or "Chưa gán ảnh PNG — tự động chèn tên kênh màu trắng lượn sóng, đổi góc mỗi 10 phút."
                )
                ui.button(
                    "Chọn PNG", icon="upload_file", on_click=pick_overlay
                ).props("dense outline size=sm")
                if png:
                    ui.button(icon="close", on_click=clear_overlay).props(
                        "flat round dense size=sm color=grey"
                    )

        ui_refs["refresh_overlay"] = refresh_overlay_display
        refresh_overlay_display()

        def on_match_change(e):
            if configuration_change_blocked():
                if hasattr(e, "sender"):
                    e.sender.value = options_state["match_music_by_name"]
                return
            options_state["match_music_by_name"] = bool(e.value)
            save_state()

        with ui.row().classes("w-full gap-3 flex-wrap items-stretch mt-3"):
            build_folder_selector(
                "video_folder", "Folder video", "Chọn folder chứa video", "movie"
            )
            build_folder_selector(
                "music_folder", "Folder nhạc", "Chọn folder chứa nhạc", "music_note"
            )
            build_folder_selector(
                "output_folder",
                "Folder output",
                "Chọn nơi lưu video đã ghép nhạc",
                "folder_output",
            )

        with ui.row().classes("mt-2 items-center"):
            match_switch = ui.switch(
                "Ghép nhạc trùng tên video",
                value=options_state["match_music_by_name"],
                on_change=on_match_change,
            )
            match_switch.tooltip(
                "Bật: ghép video.mp4 với video.mp3 (không tính đuôi, "
                "không phân biệt hoa/thường). Thiếu hoặc trùng nhạc sẽ báo lỗi "
                "trước khi chạy. Tắt: chọn nhạc ngẫu nhiên, cân bằng số lần sử dụng."
            )
            ui_refs["match_switch"] = match_switch

        def on_transition_change(e):
            if configuration_change_blocked():
                safe_element_call(
                    ui_refs.get("transition_switch"), "set_value",
                    options_state["loop_transition"],
                )
                return
            options_state["loop_transition"] = bool(e.value)
            save_state()

        ui_refs["transition_switch"] = ui.switch(
            "Cross Dissolve giữa các lần lặp video",
            value=options_state["loop_transition"],
            on_change=on_transition_change,
        ).tooltip(
            "Mặc định tắt: lặp như cũ. Bật: chuyển cảnh chồng mờ khoảng 1 giây "
            "tại điểm nối (rút ngắn cho clip ngắn). Không fade đen ở đầu/cuối."
        )

        with ui.row().classes("w-full gap-2 mt-3"):
            ui_refs["process_btn"] = (
                ui.button("Xử lý", icon="play_arrow", on_click=handle_process)
                .classes("app-button-primary flex-1")
            )
            ui_refs["stop_btn"] = (
                ui.button(
                    "Dừng tác vụ đang chạy", icon="stop", on_click=handle_stop
                )
                .classes("app-button-secondary flex-1")
            )
            ui_refs["stop_btn"].set_visibility(False)
            ui_refs["clear_btn"] = (
                ui.button(
                    "Xóa tất cả",
                    icon="delete_sweep",
                    on_click=clear_all_inputs,
                )
                .classes("app-button-secondary flex-1")
            )

        progress_panel = ui.card().classes(
            "app-progress-panel w-full mt-2 gap-1 p-3"
        )
        with progress_panel:
            with ui.row().classes("items-center gap-2 w-full flex-nowrap"):
                ui.spinner(size="sm", color="primary")
                progress_refs["current"] = ui.label("Đang chuẩn bị...").classes(
                    "text-body-s font-medium text-ink flex-1 truncate"
                )
                progress_refs["remaining"] = ui.label("").classes(
                    "text-label-m text-info shrink-0"
                )
            progress_refs["step"] = ui.label("").classes("text-label-m text-subtitle")
            progress_refs["log_area"] = ui.scroll_area().classes(
                "w-full h-28 bg-white rounded-card border border-line mt-1"
            )
            with progress_refs["log_area"]:
                progress_refs["log"] = ui.column().classes("w-full gap-0.5 p-1")

        progress_panel.set_visibility(False)
        progress_refs["panel"] = progress_panel

        with app_card():
            with section_header(
                "Hàng đợi video",
                "Theo dõi trạng thái của từng video trong toàn bộ quy trình.",
            ):
                pass
            video_list_container = ui.column().classes("w-full gap-1")
        refresh_video_list()

    load_state()
    state_sync_timer["value"] = ui.timer(1.0, sync_persisted_running_state)
    sync_persisted_running_state()
