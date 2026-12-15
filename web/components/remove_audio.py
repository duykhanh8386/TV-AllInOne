# RECOVERED: clean-room implementation based on NiceGUI components & update_audio_module API
import asyncio
import threading
from pathlib import Path
from typing import Awaitable, Callable, Iterable, TypeVar
from nicegui import context, ui
from loguru import logger

from src.audio_recovery import get_audio_mutation_guard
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
from src.state_manager import state_manager
from src.video_scan_dates import (
    DEFAULT_SCAN_DATE_TYPE, normalize_scan_date_type, normalize_scan_start_date,
    scan_date_label, scan_today, validate_scan_start_date,
)
from src.utils import get_channels_info
from web.components.common import create_channel_selection, create_scan_date_input, create_scan_date_type_select
from web.theme import app_card, empty_state, page_header, page_shell, section_header

STATE_KEY = "audio_remove"
_T = TypeVar("_T")
_REMOVE_AUDIO_RUN_GUARD = threading.Lock()
DEFAULT_REMOVE_AUDIO_CONCURRENCY = 5
MIN_REMOVE_AUDIO_CONCURRENCY = 3
MAX_REMOVE_AUDIO_CONCURRENCY = 5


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
        logger.warning("Remove Audio UI action '{}' was skipped: {}", action, exc)
        return False


async def _gather_isolated(
    awaitables: Iterable[Awaitable[_T]],
) -> list[_T | BaseException]:
    return await asyncio.gather(*awaitables, return_exceptions=True)


def parse_ids_from_text(text: str) -> list[str]:
    """Parse raw text into a list of unique video IDs."""
    if not text:
        return []
    ids = []
    seen = set()
    for line in text.splitlines():
        for item in line.replace(",", " ").split():
            clean_id = item.strip()
            if clean_id and clean_id not in seen:
                seen.add(clean_id)
                ids.append(clean_id)
    return ids


def _restore_remove_statuses(statuses: dict | None, *, reset_processing: bool) -> dict:
    """Make a state from a stopped process retryable on the next launch."""
    restored = dict(statuses or {})
    if reset_processing:
        for video_id, status in restored.items():
            if status == "processing":
                restored[video_id] = "pending"
    return restored


def _clamp_remove_concurrency(value: object) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = DEFAULT_REMOVE_AUDIO_CONCURRENCY
    return max(MIN_REMOVE_AUDIO_CONCURRENCY, min(MAX_REMOVE_AUDIO_CONCURRENCY, parsed))


def create_remove_audio_page():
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

    channels = get_channels_info() or []
    selected_remove_channel = {"id": None}
    ids_state = {"ids": []}
    video_processing_status = {}
    # Save the exact failed track IDs before deleting, so a resumed job can
    # recheck those failures without falling back to deleting every track.
    delete_requested = {}
    performance_settings = {"max_concurrency": DEFAULT_REMOVE_AUDIO_CONCURRENCY}
    scan_settings = {
        "scan_scope": "all", "recent_limit": DEFAULT_RECENT_VIDEO_LIMIT,
        "scan_start_date": "", "scan_date_type": DEFAULT_SCAN_DATE_TYPE,
    }
    scan_state = {
        "source_active": False,
        "channel_id": None,
        "total": 0,
        "matched": 0,
        "skipped": 0,
        "last_scan_scope": None,
        "last_scan_limit": None,
        "last_scan_start_date": "",
        "last_scan_end_date": None,
        "last_scan_date_type": "uploaded",
    }
    scan_runtime = {"running": False}
    suppress_autosave = {"value": False}
    ui_refs = {
        "ids_textarea": None,
        "refresh_remove_channel_display": None,
        "scan_button": None,
        "scan_status_container": None,
        "concurrency_input": None,
        "scan_scope_toggle": None,
        "recent_limit_input": None,
        "scan_start_date_input": None,
        "scan_date_type_select": None,
    }

    def configuration_change_blocked() -> bool:
        if _REMOVE_AUDIO_RUN_GUARD.locked():
            best_effort_ui(
                "notify locked remove-audio configuration",
                lambda: ui.notify(
                    "Xóa audio đang chạy; chưa thể thay đổi dữ liệu.", type="warning"
                ),
            )
            return True
        if scan_runtime["running"]:
            best_effort_ui(
                "notify locked remove-audio scan configuration",
                lambda: ui.notify(
                    "Quét trạng thái audio đang chạy; vui lòng chờ hoàn tất.",
                    type="warning",
                ),
            )
            return True
        return False

    def save_remove_state() -> bool:
        if suppress_autosave["value"]:
            return False
        state = {
            "selected_channel": selected_remove_channel["id"],
            "ids": ids_state["ids"],
            "video_processing_status": video_processing_status,
            "delete_requested": delete_requested,
            "performance_settings": performance_settings,
            "scan_settings": scan_settings,
            "scan_state": scan_state,
        }
        try:
            return state_manager.save_state(STATE_KEY, state)
        except Exception as e:
            logger.error(f"Failed to save remove audio state: {e}")
            return False

    def load_remove_state():
        try:
            state = state_manager.load_state(STATE_KEY)
            if not state:
                return
            selected_remove_channel["id"] = state.get("selected_channel")
            ids_state["ids"] = state.get("ids", [])
            restored_statuses = _restore_remove_statuses(
                state.get("video_processing_status"),
                reset_processing=not _REMOVE_AUDIO_RUN_GUARD.locked(),
            )
            video_processing_status.clear()
            video_processing_status.update(restored_statuses)
            delete_requested.clear()
            delete_requested.update(state.get("delete_requested") or {})
            performance_settings["max_concurrency"] = _clamp_remove_concurrency(
                (state.get("performance_settings") or {}).get("max_concurrency")
            )
            scan_state.update(state.get("scan_state") or {})
            saved_scan = state.get("scan_settings") or {}
            scan_settings["scan_scope"] = (
                saved_scan.get("scan_scope") if saved_scan.get("scan_scope") in VIDEO_SCAN_SCOPES else "all"
            )
            scan_settings["recent_limit"] = _normalize_recent_video_limit(saved_scan.get("recent_limit"))
            try:
                scan_settings["scan_start_date"] = normalize_scan_start_date(saved_scan.get("scan_start_date"))
            except ValueError:
                scan_settings["scan_start_date"] = ""
            scan_settings["scan_date_type"] = normalize_scan_date_type(saved_scan.get("scan_date_type"))
            if restored_statuses != (state.get("video_processing_status") or {}):
                save_remove_state()

            def update_ui():
                def render_loaded_state():
                    if ui_refs["ids_textarea"] and ids_state["ids"]:
                        ui_refs["ids_textarea"].value = "\n".join(ids_state["ids"])
                    if ui_refs["refresh_remove_channel_display"]:
                        ui_refs["refresh_remove_channel_display"]()
                    if ui_refs["concurrency_input"]:
                        ui_refs["concurrency_input"].value = performance_settings[
                            "max_concurrency"
                        ]
                    if ui_refs["scan_scope_toggle"]:
                        ui_refs["scan_scope_toggle"].value = scan_settings["scan_scope"]
                    if ui_refs["recent_limit_input"]:
                        ui_refs["recent_limit_input"].value = scan_settings["recent_limit"]
                    if ui_refs["scan_start_date_input"]:
                        ui_refs["scan_start_date_input"].value = scan_settings["scan_start_date"]
                    if ui_refs["scan_date_type_select"]:
                        ui_refs["scan_date_type_select"].value = scan_settings["scan_date_type"]
                    refresh_scan_controls()
                    refresh_scan_status()
                    refresh_right_panel()
                    logger.info("Remove audio state loaded and UI updated")

                best_effort_ui("render loaded remove-audio state", render_loaded_state)

            ui.timer(0.5, update_ui, once=True)
        except Exception as e:
            logger.error(f"Failed to load remove audio state: {e}")

    def on_channel_select(channel_id: str):
        if configuration_change_blocked():
            return
        if scan_state.get("source_active") and scan_state.get("channel_id") != channel_id:
            ids_state["ids"] = []
            video_processing_status.clear()
            delete_requested.clear()
            if ui_refs["ids_textarea"]:
                ui_refs["ids_textarea"].value = ""
            scan_state.update(
                source_active=False,
                channel_id=None,
                total=0,
                matched=0,
                skipped=0,
                last_scan_scope=None,
                last_scan_limit=None,
                last_scan_start_date="",
                last_scan_end_date=None,
            )
            refresh_right_panel()
        selected_remove_channel["id"] = channel_id
        refresh_scan_status()
        save_remove_state()

    def refresh_scan_status() -> None:
        container = ui_refs.get("scan_status_container")
        if not container:
            return
        container.clear()
        with container:
            if scan_runtime["running"]:
                ui.label("Đang quét video và trạng thái audio trên kênh...").classes(
                    "text-label-m text-info"
                )
            elif scan_state.get("channel_id"):
                scope = scan_state.get("last_scan_scope") or "all"
                scope_label = VIDEO_SCAN_SCOPE_LABELS.get(scope, "video")
                if scope in LIMITED_VIDEO_SCAN_SCOPES and scan_state.get("last_scan_limit"):
                    scope_label = f"{scan_state['last_scan_limit']} {scope_label}"
                ui.label(
                    f"Đã bắt {scan_state.get('matched', 0)}/{scan_state.get('total', 0)} "
                    f"video trong phạm vi {scope_label} có audio Đang xử lý / Không xử lý được / "
                    "Không đủ điều kiện / Đã xoá."
                ).classes("text-label-m font-medium text-ok")
                date_label = scan_date_label(
                    scan_state.get("last_scan_start_date"), end_date=scan_state.get("last_scan_end_date"),
                    date_type=scan_state.get("last_scan_date_type", "uploaded"),
                )
                if date_label:
                    ui.label(f"Đã lọc {date_label}.").classes("text-label-m text-subtitle")
                if scan_state.get("skipped", 0):
                    ui.label(
                        f"YouTube không cho đọc {scan_state['skipped']} video."
                    ).classes("text-label-m text-orange")
            else:
                ui.label(
                    "Quét video có audio Đang xử lý, Không xử lý được, Không đủ điều kiện hoặc Đã xoá. "
                    "Giữ audio đã xuất bản và bỏ qua video chưa có audio."
                ).classes("text-label-m text-subtitle")

    def refresh_right_panel():
        right_panel_container.clear()
        with right_panel_container:
            if not ids_state["ids"]:
                empty_state(
                    "Chưa có Video ID",
                    "Nhập danh sách ID ở cột bên trái để bắt đầu.",
                    icon="o_layers_clear",
                )
                return

            with ui.row().classes(
                "w-full min-h-[42px] items-center font-semibold text-label-m text-muted bg-sunken border-b border-line px-3"
            ):
                ui.label("Video ID").classes("w-8/12 p-2")
                ui.label("Status").classes("w-3/12 p-2 text-center")
                ui.label("").classes("w-1/12")

            for vid in ids_state["ids"]:
                status = video_processing_status.get(vid, "pending")
                if status == "successful":
                    status_icon, status_color = "check_circle", "text-ok"
                elif status == "unsuccessful":
                    status_icon, status_color = "error", "text-bad"
                elif status == "processing":
                    status_icon, status_color = "autorenew", "text-info"
                elif status == "skipped":
                    status_icon, status_color = "skip_next", "text-subtitle"
                else:
                    status_icon, status_color = "schedule", "text-warn"

                with ui.row().classes(
                    "w-full min-h-[52px] items-center bg-white border-b border-line flex-nowrap px-1"
                ):
                    with ui.column().classes("w-8/12 p-2"):
                        ui.label(vid).classes(
                            "truncate px-2 py-1 font-medium text-ink text-label-m"
                        )
                    with ui.column().classes("w-3/12 text-center p-2"):
                        with ui.row().classes("items-center justify-center gap-1"):
                            ui.icon(status_icon).classes(f"text-body-s {status_color}")
                            ui.label("Bỏ qua: không có track lỗi cần xóa" if status == "skipped" else status.title()).classes(
                                f"text-label-m font-medium {status_color}"
                            )

                    def make_delete(video_id=vid):
                        def _delete():
                            if configuration_change_blocked():
                                return
                            if video_id in ids_state["ids"]:
                                ids_state["ids"].remove(video_id)
                            video_processing_status.pop(video_id, None)
                            delete_requested.pop(video_id, None)
                            refresh_right_panel()
                            if ids_state["ids"]:
                                ids_textarea.value = "\n".join(ids_state["ids"])
                            else:
                                ids_textarea.value = ""
                            save_remove_state()

                        return _delete

                    with ui.column().classes("w-1/12 flex justify-center"):
                        ui.button(icon="delete", on_click=make_delete(vid)).props(
                            "flat round dense"
                        )

    def on_ids_input():
        if configuration_change_blocked():
            if ui_refs["ids_textarea"]:
                ui_refs["ids_textarea"].value = "\n".join(ids_state["ids"])
            return
        scan_state["source_active"] = False
        if not ids_textarea.value:
            ids_state["ids"] = []
            video_processing_status.clear()
            delete_requested.clear()
        else:
            new_ids = parse_ids_from_text(ids_textarea.value)
            ids_state["ids"] = new_ids
            to_delete = [
                k for k in video_processing_status if k not in new_ids
            ]
            for k in to_delete:
                del video_processing_status[k]
                delete_requested.pop(k, None)
        refresh_right_panel()
        refresh_scan_status()
        save_remove_state()

    def refresh_scan_controls() -> None:
        busy = scan_runtime["running"] or _REMOVE_AUDIO_RUN_GUARD.locked()
        button = ui_refs.get("scan_button")
        if button:
            if scan_runtime["running"]:
                button.props("disable loading")
            elif busy:
                button.props("disable", remove="loading")
            else:
                button.props(remove="disable loading")
        toggle = ui_refs.get("scan_scope_toggle")
        if toggle:
            if busy:
                toggle.props("disable")
            else:
                toggle.props(remove="disable")
        number = ui_refs.get("recent_limit_input")
        if number:
            enabled = not busy and scan_settings["scan_scope"] in LIMITED_VIDEO_SCAN_SCOPES
            if enabled:
                number.props(remove="disable")
            else:
                number.props("disable")
        date_input = ui_refs.get("scan_start_date_input")
        if date_input:
            date_input.set_enabled(not busy)
        date_type_select = ui_refs.get("scan_date_type_select")
        if date_type_select:
            date_type_select.set_enabled(not busy)

    def on_scan_date_type_change(event) -> None:
        field = ui_refs["scan_date_type_select"]
        if configuration_change_blocked():
            field.value = scan_settings["scan_date_type"]
            return
        scan_settings["scan_date_type"] = normalize_scan_date_type(event.value)
        save_remove_state()

    def on_scan_start_date_change(event) -> None:
        field = ui_refs.get("scan_start_date_input")
        if configuration_change_blocked():
            field.value = scan_settings["scan_start_date"]
            return
        try:
            value = validate_scan_start_date(event.value)
        except ValueError as exc:
            ui.notify(str(exc), type="warning")
            field.value = scan_settings["scan_start_date"]
            return
        scan_settings["scan_start_date"] = value
        save_remove_state()

    def on_scan_scope_change(event) -> None:
        if configuration_change_blocked():
            ui_refs["scan_scope_toggle"].value = scan_settings["scan_scope"]
            return
        scope = str(event.value or "all")
        scan_settings["scan_scope"] = scope if scope in VIDEO_SCAN_SCOPES else "all"
        refresh_scan_controls()
        save_remove_state()

    def on_recent_limit_change(_event=None) -> None:
        number = ui_refs.get("recent_limit_input")
        if configuration_change_blocked():
            if number:
                number.value = scan_settings["recent_limit"]
            return
        limit = _normalize_recent_video_limit(number.value if number else None)
        scan_settings["recent_limit"] = limit
        if number:
            number.value = limit
        save_remove_state()

    def set_scan_busy(busy: bool) -> None:
        scan_runtime["running"] = busy
        refresh_scan_controls()
        refresh_scan_status()

    async def handle_channel_scan():
        if configuration_change_blocked():
            return
        if scan_runtime["running"]:
            ui.notify("Quét kênh đang chạy.", type="warning")
            return
        channel_id = selected_remove_channel["id"]
        if not channel_id:
            ui.notify("Vui lòng chọn kênh trước khi quét", type="warning")
            return

        set_scan_busy(True)
        try:
            scan_scope = scan_settings["scan_scope"]
            start_date = validate_scan_start_date(scan_settings["scan_start_date"])
            date_type = normalize_scan_date_type(scan_settings["scan_date_type"])
            recent_limit = scan_settings["recent_limit"]
            scan_label = VIDEO_SCAN_SCOPE_LABELS[scan_scope]
            if scan_scope in LIMITED_VIDEO_SCAN_SCOPES:
                scan_label = f"{recent_limit} {scan_label}"
            if start_date:
                scan_label += f", {scan_date_label(start_date, date_type=date_type)}"
            ui.notify(f"Đang đọc {scan_label} và trạng thái audio...", type="info")
            videos = await asyncio.to_thread(
                _fetch_channel_videos, channel_id, scope=scan_scope, recent_limit=recent_limit,
                start_date=start_date, date_type=date_type,
            )
            unreadable_ids: list[str] = []
            failed_targets = await asyncio.to_thread(
                update_audio_module.get_terminal_audio_repair_targets,
                [video.id for video in videos],
                channel_id,
                unreadable_ids,
                include_processing=True,
            )
            ordered_ids = [video.id for video in videos if video.id in failed_targets]

            ids_state["ids"] = ordered_ids
            video_processing_status.clear()
            delete_requested.clear()
            if ui_refs["ids_textarea"]:
                ui_refs["ids_textarea"].value = "\n".join(ordered_ids)
            scan_state.update(
                source_active=True,
                channel_id=channel_id,
                total=len(videos),
                matched=len(ordered_ids),
                skipped=len(unreadable_ids),
                last_scan_scope=scan_scope,
                last_scan_limit=recent_limit if scan_scope in LIMITED_VIDEO_SCAN_SCOPES else None,
                last_scan_start_date=start_date,
                last_scan_date_type=date_type,
                last_scan_end_date=scan_today().isoformat() if start_date else None,
            )
            refresh_right_panel()
            save_remove_state()
            if ordered_ids:
                ui.notify(
                    f"Đã tìm thấy {len(ordered_ids)}/{len(videos)} video cần xóa audio trong {scan_label}.",
                    type="positive",
                )
            else:
                ui.notify(
                    f"Đã quét {len(videos)} video trong {scan_label}, không thấy trạng thái audio cần xử lý.",
                    type="warning",
                )
        except Exception as exc:
            logger.exception("Failed to scan channel for removable audio rows")
            if getattr(exc, "status_code", None) == 401 or "http 401" in str(exc).casefold():
                message = (
                    "Phiên đăng nhập YouTube đã hết hạn. "
                    "Hãy đăng nhập và quét lại kênh."
                )
            else:
                message = f"Không thể quét trạng thái audio: {exc}"
            ui.notify(message, type="negative")
        finally:
            set_scan_busy(False)

    async def handle_remove_audio():
        channel_id = selected_remove_channel["id"]
        if not channel_id:
            ui.notify("Vui lòng chọn kênh", type="warning")
            return
        await execute_remove_audio()

    async def execute_remove_audio():
        if scan_runtime["running"]:
            ui.notify("Hãy chờ quét trạng thái audio hoàn tất.", type="warning")
            return
        if not ids_state["ids"]:
            ui.notify("Vui lòng nhập ít nhất một Video ID", type="warning")
            return
        if not selected_remove_channel["id"]:
            ui.notify("Vui lòng chọn kênh", type="warning")
            return

        if not _REMOVE_AUDIO_RUN_GUARD.acquire(blocking=False):
            ui.notify("Xóa audio đang chạy ở một trang khác.", type="warning")
            return

        with ui.dialog() as progress_dialog:
            with ui.card().classes("app-card w-96"):
                ui.label("Đang xóa âm thanh...").classes("text-base font-semibold")
                status_label = ui.label("").classes("text-body-s text-subtitle")
                progress_bar = ui.linear_progress(value=0)

        progress_dialog.props("persistent")
        best_effort_ui("open remove-audio progress dialog", progress_dialog.open)

        channel_id = selected_remove_channel["id"]
        video_ids_to_process = [
            video_id
            for video_id in ids_state["ids"]
            if video_processing_status.get(video_id) != "successful"
        ]
        if not video_ids_to_process:
            best_effort_ui(
                "close empty remove-audio progress dialog", progress_dialog.close
            )
            _REMOVE_AUDIO_RUN_GUARD.release()
            best_effort_ui(
                "notify no pending remove-audio videos",
                lambda: ui.notify("Các video đã xóa audio xong.", type="info"),
            )
            return
        total_tasks = max(1, len(video_ids_to_process))
        completed_tasks = 0
        skipped_tasks = 0
        overall_errors = []
        max_concurrency = _clamp_remove_concurrency(
            performance_settings.get("max_concurrency")
        )
        semaphore = asyncio.Semaphore(max_concurrency)

        async def run_delete(vid: str):
            guard = get_audio_mutation_guard(channel_id, vid)
            while not guard.acquire(blocking=False):
                await asyncio.sleep(0.25)
            try:
                await execute_delete(vid)
            finally:
                guard.release()

        async def execute_delete(vid: str):
            nonlocal completed_tasks, skipped_tasks
            async with semaphore:
                try:
                    unreadable_ids: list[str] = []
                    current_targets = await asyncio.to_thread(
                        update_audio_module.get_terminal_audio_repair_targets,
                        [vid],
                        channel_id,
                        unreadable_ids,
                        include_processing=True,
                    )
                    if unreadable_ids:
                        raise RuntimeError(
                            "YouTube không trả trạng thái audio mới nhất; chưa xóa audio của video này."
                        )
                    failed_track_ids = list(dict.fromkeys(
                        str(track_id).strip()
                        for action in current_targets.get(vid, [])
                        for track_id in action.get("track_ids") or []
                        if track_id and str(track_id).strip()
                    ))
                    if not failed_track_ids:
                        # Older checkpoints stored True. They must also pass
                        # this fresh failure check; never resume a full delete.
                        previous_intent = delete_requested.get(vid)
                        already_deleted = isinstance(previous_intent, list) and bool(previous_intent)
                        video_processing_status[vid] = "successful" if already_deleted else "skipped"
                        delete_requested.pop(vid, None)
                        skipped_tasks += int(not already_deleted)
                        if save_remove_state() is False:
                            if previous_intent:
                                delete_requested[vid] = previous_intent
                            raise RuntimeError("Không thể lưu trạng thái video không còn track lỗi cần xóa")
                        return

                    video_processing_status[vid] = "processing"
                    delete_requested[vid] = failed_track_ids
                    if save_remove_state() is False:
                        raise RuntimeError("Không thể lưu checkpoint trước khi xóa audio")
                    best_effort_ui(
                        "render pending remove-audio video",
                        lambda: (
                            refresh_right_panel(),
                            status_label.set_text(f"{vid} - Đang xóa {len(failed_track_ids)} track audio lỗi..."),
                        ),
                    )
                    await asyncio.to_thread(
                        update_audio_module.delete_track_ids,
                        vid,
                        channel_id,
                        failed_track_ids,
                    )
                    video_processing_status[vid] = "successful"
                    delete_requested.pop(vid, None)
                    if save_remove_state() is False:
                        # Leave the intent in the next successful checkpoint;
                        # a restart will verify the remote result first.
                        delete_requested[vid] = failed_track_ids
                        video_processing_status[vid] = "pending"
                        raise RuntimeError(
                            "Không thể lưu checkpoint sau khi xóa audio"
                        )
                except Exception as exc:
                    video_processing_status[vid] = "unsuccessful"
                    # Keep the intent so an uncertain request is verified on
                    # the next resume rather than blindly repeated.
                    overall_errors.append(f"{vid}: {exc}")
                    save_remove_state()
                finally:
                    completed_tasks += 1
                    save_remove_state()
                    best_effort_ui(
                        "render completed remove-audio video",
                        lambda: (
                            setattr(
                                progress_bar,
                                "value",
                                completed_tasks / total_tasks,
                            ),
                            refresh_right_panel(),
                        ),
                    )

        tasks = [
            asyncio.create_task(run_delete(vid))
            for vid in video_ids_to_process
        ]
        try:
            results = await _gather_isolated(tasks)
            for vid, result in zip(video_ids_to_process, results):
                if isinstance(result, BaseException):
                    logger.error(
                        "Unexpected remove-audio worker failure for {}: {}", vid, result
                    )
                    video_processing_status[vid] = "unsuccessful"
                    overall_errors.append(f"{vid}: {result}")
                    save_remove_state()
        finally:
            save_remove_state()
            best_effort_ui("close remove-audio progress dialog", progress_dialog.close)
            best_effort_ui("render final remove-audio state", refresh_right_panel)
            _REMOVE_AUDIO_RUN_GUARD.release()

        if overall_errors:
            best_effort_ui(
                "notify remove-audio errors",
                lambda: ui.notify(
                    "Quá trình hoàn tất với một số lỗi. Kiểm tra trạng thái từng video bên dưới.",
                    type="warning",
                ),
            )
        elif skipped_tasks:
            best_effort_ui(
                "notify skipped remove-audio videos",
                lambda: ui.notify(
                    f"Đã xử lý {len(video_ids_to_process) - skipped_tasks} video; "
                    f"bỏ qua {skipped_tasks} video không có track audio lỗi cần xóa.",
                    type="info",
                ),
            )
        else:
            best_effort_ui(
                "notify remove-audio completion",
                lambda: ui.notify(
                    "Quá trình hoàn tất thành công! Kiểm tra trạng thái từng video bên dưới.",
                    type="positive",
                ),
            )

    def clear_all_inputs():
        if configuration_change_blocked():
            return
        try:
            suppress_autosave["value"] = True
            if ui_refs["ids_textarea"]:
                ui_refs["ids_textarea"].value = ""
            ids_state["ids"] = []
            video_processing_status.clear()
            delete_requested.clear()
            performance_settings["max_concurrency"] = DEFAULT_REMOVE_AUDIO_CONCURRENCY
            scan_settings.update(
                scan_scope="all", recent_limit=DEFAULT_RECENT_VIDEO_LIMIT,
                scan_start_date="", scan_date_type=DEFAULT_SCAN_DATE_TYPE,
            )
            scan_state.update(
                source_active=False,
                channel_id=None,
                total=0,
                matched=0,
                skipped=0,
                last_scan_scope=None,
                last_scan_limit=None,
                last_scan_start_date="",
                last_scan_end_date=None,
            )
            selected_remove_channel["id"] = None
            refresh_right_panel()
            refresh_scan_status()
            if ui_refs["refresh_remove_channel_display"]:
                ui_refs["refresh_remove_channel_display"]()
            if ui_refs["concurrency_input"]:
                ui_refs["concurrency_input"].value = DEFAULT_REMOVE_AUDIO_CONCURRENCY
            if ui_refs["scan_scope_toggle"]:
                ui_refs["scan_scope_toggle"].value = "all"
            if ui_refs["recent_limit_input"]:
                ui_refs["recent_limit_input"].value = DEFAULT_RECENT_VIDEO_LIMIT
            if ui_refs["scan_start_date_input"]:
                ui_refs["scan_start_date_input"].value = ""
            if ui_refs["scan_date_type_select"]:
                ui_refs["scan_date_type_select"].value = DEFAULT_SCAN_DATE_TYPE
            refresh_scan_controls()
        finally:
            suppress_autosave["value"] = False
        save_remove_state()
        ui.notify("Đã xóa tất cả input và trạng thái", type="info")

    # Page layout
    with page_shell():
        with page_header(
            "Xóa audio",
            "Chỉ xóa track audio lỗi hoặc đang xử lý theo từng ngôn ngữ; giữ audio tốt.",
            eyebrow="Tác vụ",
        ):
            ui.button(
                "Xóa dữ liệu",
                icon="delete_sweep",
                on_click=clear_all_inputs,
            ).classes("app-button-secondary")
            ui.button(
                "Bắt đầu xóa",
                icon="play_arrow",
                on_click=handle_remove_audio,
            ).classes("app-button-primary")

        (
            remove_channel_state,
            refresh_remove_channel_display,
        ) = create_channel_selection(
            channels, on_channel_select,
            can_change_selection=lambda: not configuration_change_blocked(),
            selection_state=selected_remove_channel,
        )
        ui_refs["refresh_remove_channel_display"] = refresh_remove_channel_display

        with app_card():
            with section_header(
                "Quét trạng thái audio trên kênh",
                "Lọc video có ngôn ngữ audio lỗi như chức năng Xóa & thêm audio.",
            ):
                pass
            with ui.row().classes("w-full items-end gap-3 flex-wrap"):
                with ui.column().classes("gap-1"):
                    ui.label("Phạm vi quét trên kênh").classes("text-label-m font-semibold text-subtitle")
                    ui_refs["scan_scope_toggle"] = ui.toggle(
                        VIDEO_SCAN_SCOPE_OPTIONS,
                        value=scan_settings["scan_scope"],
                        on_change=on_scan_scope_change,
                    ).props("no-caps")
                recent_limit_input = ui.number(
                    "Số video muốn quét", value=scan_settings["recent_limit"],
                    min=1, max=MAX_RECENT_VIDEO_LIMIT, step=1,
                    on_change=on_recent_limit_change,
                ).props("outlined").classes("w-44")
                recent_limit_input.tooltip(
                    "Áp dụng cho Bản nháp, Đăng gần nhất và View cao nhất (chỉ tính video đang công khai). "
                    "Số video có audio lỗi có thể ít hơn số video đã quét."
                )
                ui_refs["recent_limit_input"] = recent_limit_input
                ui_refs["scan_start_date_input"] = create_scan_date_input(
                    value=scan_settings["scan_start_date"], on_change=on_scan_start_date_change,
                )
                ui_refs["scan_date_type_select"] = create_scan_date_type_select(
                    value=scan_settings["scan_date_type"], on_change=on_scan_date_type_change,
                )
            with ui.row().classes("w-full items-end gap-3 flex-wrap"):
                scan_button = ui.button(
                    "Quét video cần xử lý",
                    icon="manage_search",
                    on_click=handle_channel_scan,
                ).props("outline")
                ui_refs["scan_button"] = scan_button
                concurrency_input = ui.number(
                    "Luồng xóa song song",
                    value=performance_settings["max_concurrency"],
                    min=MIN_REMOVE_AUDIO_CONCURRENCY,
                    max=MAX_REMOVE_AUDIO_CONCURRENCY,
                    step=1,
                ).props("outlined").classes("w-44")
                ui_refs["concurrency_input"] = concurrency_input

                def update_remove_concurrency(e):
                    if configuration_change_blocked():
                        concurrency_input.value = performance_settings["max_concurrency"]
                        return
                    value = _clamp_remove_concurrency(e.args)
                    performance_settings["max_concurrency"] = value
                    concurrency_input.value = value
                    save_remove_state()

                concurrency_input.on("change", update_remove_concurrency)
                ui.label(
                    "Khi bấm Bắt đầu xóa, ứng dụng xử lý đồng thời 3–5 video."
                ).classes("text-label-m text-subtitle pb-3")
            scan_status_container = ui.column().classes("w-full gap-0")
            ui_refs["scan_status_container"] = scan_status_container
            refresh_scan_controls()
            refresh_scan_status()

        with app_card():
            with section_header(
                "Video cần xử lý",
                "Mỗi dòng là một Video ID. Trạng thái được cập nhật ở bảng bên phải.",
            ):
                pass
            with ui.row().classes("w-full items-start gap-5 flex-wrap"):
                with ui.column().classes("w-72 shrink-0 gap-2"):
                    ui.label("Danh sách Video ID").classes(
                        "text-body-s font-semibold text-subtitle"
                    )
                    ids_textarea = ui.textarea(
                        on_change=lambda e: on_ids_input()
                    ).props(
                        'outlined autocomplete=off rows=10 placeholder="Mỗi Video ID một dòng"'
                    ).classes("w-full")
                    ui_refs["ids_textarea"] = ids_textarea

                with ui.column().classes("flex-1 min-w-[420px]"):
                    right_panel_container = ui.column().classes(
                        "w-full border border-line rounded-card overflow-hidden gap-0"
                    )

    load_remove_state()

    state_sync_timer = {
        "value": None,
        "observed_active_run": _REMOVE_AUDIO_RUN_GUARD.locked(),
    }

    def deactivate_state_sync_timer() -> None:
        timer = state_sync_timer["value"]
        if timer is not None:
            try:
                timer.deactivate()
            except RuntimeError:
                pass

    def sync_persisted_running_state() -> None:
        """Keep a reloaded page attached to a still-running delete job."""
        if not client_is_alive():
            deactivate_state_sync_timer()
            return

        run_is_active = _REMOVE_AUDIO_RUN_GUARD.locked()
        if run_is_active:
            state_sync_timer["observed_active_run"] = True
        if not run_is_active and not state_sync_timer["observed_active_run"]:
            deactivate_state_sync_timer()
            return

        try:
            state = state_manager.load_state(STATE_KEY) or {}
            refreshed_statuses = _restore_remove_statuses(
                state.get("video_processing_status"), reset_processing=False
            )
            refreshed_intents = state.get("delete_requested") or {}
            if (
                refreshed_statuses != video_processing_status
                or refreshed_intents != delete_requested
            ):
                video_processing_status.clear()
                video_processing_status.update(refreshed_statuses)
                delete_requested.clear()
                delete_requested.update(refreshed_intents)
                refresh_right_panel()
        except Exception as exc:
            logger.warning("Failed to sync remove-audio checkpoint: {}", exc)

        if not run_is_active:
            deactivate_state_sync_timer()

    state_sync_timer["value"] = ui.timer(0.5, sync_persisted_running_state)
