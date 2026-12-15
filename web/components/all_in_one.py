"""NiceGUI page for unified MP3 -> SEO -> ChatGPT Thumb -> Local Video + Effects -> Flow -> Auto SEO."""

from __future__ import annotations

import asyncio
from pathlib import Path

from nicegui import context, ui

from src import gpt_service
from src.all_in_one_pipeline import (
    STEP_LABELS,
    get_all_in_one_controller,
)
from src.phoma_image_generator import IMAGE_MODELS, PhomaImageGenerator, parse_access_token
from src.playlist_visual_composer import (
    EFFECT_MEDIA_EXTENSIONS,
    TEXT_ANIMATION_MODES,
    TEXT_LAYOUT_MODES,
    list_folder_media,
    normalize_effect_folders,
)
from src.utils import VIDEO_EXTENSIONS, get_channels_info, normalize_path
from web.components.common import create_channel_selection, select_directory
from web.components.drawer import nav_state
from web.theme import app_card, page_header, page_shell, section_header, workflow_steps


def _step_badge_text(value: str) -> str:
    return STEP_LABELS.get(value, str(value or "Chờ"))


def _flow_summary_step(item: dict, flow_mode: str) -> str:
    steps = item.get("steps") or {}
    if flow_mode == "delete_back_flow":
        parts = [
            f"Ghép:{_step_badge_text(steps.get('merge', 'pending'))}",
            f"Up:{_step_badge_text(steps.get('upload', 'pending'))}",
            f"Xóa:{_step_badge_text(steps.get('delete_back', 'pending'))}",
        ]
        return " | ".join(parts)
    parts = [
        f"Ghép:{_step_badge_text(steps.get('merge', 'pending'))}",
        f"Up:{_step_badge_text(steps.get('upload', 'pending'))}",
        f"Audio:{_step_badge_text(steps.get('add_audio', 'pending'))}",
        f"Mô tả:{_step_badge_text(steps.get('add_description', 'pending'))}",
    ]
    return " | ".join(parts)


def _folder_count_info(folder: str, extensions) -> tuple[str, str]:
    clean = normalize_path(str(folder or ""))
    if not clean:
        return "Bỏ qua (trống)", "text-muted"
    p = Path(clean)
    if not p.is_dir():
        return "Thư mục không tồn tại", "text-bad"
    count = len(list_folder_media(clean, extensions))
    if count == 0:
        return "0 file hợp lệ", "text-warn"
    return f"{count} file sẵn sàng", "text-ok"


def create_all_in_one_page() -> None:
    controller = get_all_in_one_controller()
    client = context.client
    channels = get_channels_info() or []

    snap = controller.snapshot()
    settings = snap["settings"]
    syncing = {"active": False, "revision": -1, "gpt_busy": False}
    gpt_image_session = {"adapter": None, "status": "Chưa kiểm tra phiên ChatGPT."}

    fields: dict[str, object] = {}
    controls: dict[str, object] = {}
    effect_rows_state: dict[str, object] = {"signature": None}
    effect_folders_container = None
    logs_container = None
    table = None

    def invoke(callback) -> bool:
        try:
            callback()
            return True
        except ValueError as exc:
            ui.notify(str(exc), type="negative")
            return False
        finally:
            refresh()

    def change(key: str, value) -> bool:
        if syncing["active"]:
            return False
        return invoke(lambda: controller.change_settings(**{key: value}))

    def pick_folder(key: str, title: str, *, rescan: bool = False) -> None:
        chosen = select_directory(initial_dir=str(getattr(fields[key], "value", "") or None), title=title)
        if not chosen:
            return
        if change(key, chosen) and rescan:
            scan_mp3()

    def scan_mp3() -> None:
        invoke(lambda: controller.scan_mp3_folder(str(fields["mp3_folder"].value or "")))

    # --- ChatGPT session & account actions ---
    def set_gpt_status(text: str, tone: str = "brand") -> None:
        gpt_image_session["status"] = text
        lbl = controls.get("gpt_status_label")
        if lbl is not None and not getattr(lbl, "is_deleted", False):
            lbl.set_text(text)
            lbl.classes(remove="text-brand text-ok text-bad text-muted")
            lbl.classes(add=f"text-{tone}")

    def set_gpt_busy(busy: bool) -> None:
        syncing["gpt_busy"] = busy
        for key in (
            "gpt_check_btn",
            "gpt_add_btn",
            "gpt_replace_btn",
            "gpt_refresh_btn",
            "gpt_remove_btn",
            "gpt_account",
            "gpt_session",
        ):
            ctrl = controls.get(key)
            if ctrl is not None and not getattr(ctrl, "is_deleted", False):
                ctrl.set_enabled(not busy)

    async def refresh_gpt_accounts() -> None:
        try:
            accounts = await asyncio.to_thread(gpt_service.call, "accounts")
            syncing["active"] = True
            controls["gpt_account"].set_options(
                {item["id"]: f"{item['name']} ({item['status']})" for item in accounts}
            )
            controls["gpt_account"].set_value(
                next((item["id"] for item in accounts if item.get("active")), None)
            )
        except Exception as exc:
            ui.notify(f"Không đọc được danh sách tài khoản GPT: {exc}", type="negative")
        finally:
            syncing["active"] = False

    async def check_gpt_account() -> None:
        if syncing["gpt_busy"]:
            return
        set_gpt_busy(True)
        set_gpt_status("Đang kiểm tra tài khoản GPT bằng backend phoma…", "muted")
        try:
            if gpt_image_session["adapter"] is None:
                gpt_image_session["adapter"] = PhomaImageGenerator("")
            await asyncio.to_thread(
                lambda: gpt_image_session["adapter"].ensure_ready(
                    wait_for_user=False,
                    on_status=lambda msg: gpt_image_session.__setitem__("status", msg),
                )
            )
            await refresh_gpt_accounts()
            set_gpt_status("Phiên ChatGPT đã đăng nhập và sẵn sàng.", "ok")
            ui.notify("Phiên ChatGPT đã đăng nhập và sẵn sàng.", type="positive")
        except Exception as exc:
            await refresh_gpt_accounts()
            set_gpt_status(str(exc), "bad")
            ui.notify(str(exc), type="warning")
        finally:
            set_gpt_busy(False)

    async def add_gpt_account() -> None:
        if syncing["gpt_busy"]:
            return
        raw_token = str(controls["gpt_session"].value or "").strip()
        if not raw_token:
            ui.notify("Hãy nhập Session JSON hoặc access token ChatGPT.", type="warning")
            return
        try:
            parse_access_token(raw_token)
        except ValueError as exc:
            set_gpt_status(str(exc), "bad")
            ui.notify(str(exc), type="negative")
            return
        set_gpt_busy(True)
        set_gpt_status("Đang thêm và kiểm tra tài khoản GPT…", "muted")
        try:
            if gpt_image_session["adapter"] is None:
                gpt_image_session["adapter"] = PhomaImageGenerator(raw_token)
            else:
                gpt_image_session["adapter"].update_session(raw_token)
            await asyncio.to_thread(
                lambda: gpt_image_session["adapter"].ensure_ready(
                    wait_for_user=False,
                    on_status=lambda msg: gpt_image_session.__setitem__("status", msg),
                )
            )
            controls["gpt_session"].set_value("")
            await refresh_gpt_accounts()
            set_gpt_status("Đã thêm và xác nhận tài khoản GPT sẵn sàng.", "ok")
            ui.notify("Đã thêm tài khoản GPT sẵn sàng.", type="positive")
        except Exception as exc:
            await refresh_gpt_accounts()
            set_gpt_status(str(exc), "bad")
            ui.notify(str(exc), type="warning")
        finally:
            set_gpt_busy(False)

    async def replace_gpt_session() -> None:
        if syncing["gpt_busy"]:
            return
        account_id = controls["gpt_account"].value
        raw_token = str(controls["gpt_session"].value or "").strip()
        if not account_id or not raw_token:
            ui.notify("Chọn tài khoản GPT và nhập session mới.", type="warning")
            return
        try:
            parse_access_token(raw_token)
        except ValueError as exc:
            set_gpt_status(str(exc), "bad")
            ui.notify(str(exc), type="negative")
            return
        set_gpt_busy(True)
        set_gpt_status("Đang thay session và kiểm tra tài khoản GPT…", "muted")
        try:
            def _replace_and_check():
                gpt_service.call("replace", id=account_id, session=raw_token)
                gpt_service.call("check", id=account_id)

            await asyncio.to_thread(_replace_and_check)
            controls["gpt_session"].set_value("")
            if gpt_image_session["adapter"] is not None:
                gpt_image_session["adapter"].close()
                gpt_image_session["adapter"] = None
            await refresh_gpt_accounts()
            set_gpt_status("Đã thay session và xác nhận tài khoản GPT sẵn sàng.", "ok")
            ui.notify("Đã cập nhật và kiểm tra session GPT.", type="positive")
        except Exception as exc:
            await refresh_gpt_accounts()
            set_gpt_status(str(exc), "bad")
            ui.notify(str(exc), type="warning")
        finally:
            set_gpt_busy(False)

    def remove_gpt_account() -> None:
        account_id = controls["gpt_account"].value
        if not account_id:
            ui.notify("Chọn tài khoản GPT cần xóa.", type="warning")
            return
        with ui.dialog() as dlg, ui.card().classes("gap-3"):
            ui.label("Xóa tài khoản GPT và session đã lưu trên máy?")

            async def _confirm_remove() -> None:
                dlg.close()
                if syncing["gpt_busy"]:
                    return
                set_gpt_busy(True)
                try:
                    await asyncio.to_thread(gpt_service.call, "remove", id=account_id)
                    if gpt_image_session["adapter"] is not None:
                        gpt_image_session["adapter"].close()
                        gpt_image_session["adapter"] = None
                    await refresh_gpt_accounts()
                    set_gpt_status("Đã xóa tài khoản GPT.", "muted")
                    ui.notify("Đã xóa tài khoản GPT.", type="info")
                except Exception as exc:
                    ui.notify(str(exc), type="negative")
                finally:
                    set_gpt_busy(False)

            with ui.row().classes("justify-end gap-2 w-full"):
                ui.button("Hủy", on_click=dlg.close).props("flat")
                ui.button("Xóa tài khoản", color="negative", on_click=_confirm_remove)
        dlg.open()

    async def select_gpt_account(event) -> None:
        if syncing["active"] or syncing["gpt_busy"] or not event.value:
            return
        try:
            await asyncio.to_thread(gpt_service.call, "select", id=event.value)
            if gpt_image_session["adapter"] is not None:
                gpt_image_session["adapter"].close()
                gpt_image_session["adapter"] = None
            set_gpt_status("Đã đổi tài khoản GPT; bấm Kiểm tra tài khoản nếu cần.", "brand")
        except Exception as exc:
            ui.notify(str(exc), type="negative")

    # --- Multi-folder random effect overlay handlers (TV Composer style) ---
    def _update_effect_slot(index: int, new_value: str) -> None:
        if syncing["active"]:
            return
        current_folders = list(controller.snapshot()["settings"].get("effect_folders") or [])
        while len(current_folders) <= index:
            current_folders.append("")
        current_folders[index] = str(new_value or "")
        change("effect_folders", current_folders)

    def _pick_effect_folder(index: int) -> None:
        current_folders = list(controller.snapshot()["settings"].get("effect_folders") or [])
        initial = current_folders[index] if index < len(current_folders) else ""
        chosen = select_directory(initial_dir=initial or None, title=f"Chọn Folder hiệu ứng {index + 1}")
        if chosen:
            _update_effect_slot(index, chosen)

    def _add_effect_slot() -> None:
        current_folders = list(controller.snapshot()["settings"].get("effect_folders") or [])
        current_folders.append("")
        change("effect_folders", current_folders)

    def _remove_effect_slot(index: int) -> None:
        current_folders = list(controller.snapshot()["settings"].get("effect_folders") or [])
        if index >= len(current_folders):
            return
        if len(current_folders) > 1:
            current_folders.pop(index)
        else:
            current_folders[0] = ""
        change("effect_folders", current_folders)

    def render_effect_folders(cur_folders: list[str], *, busy: bool) -> None:
        if effect_folders_container is None or getattr(effect_folders_container, "is_deleted", False):
            return
        sig = (tuple(cur_folders), bool(busy))
        if effect_rows_state["signature"] == sig:
            return
        effect_rows_state["signature"] = sig
        effect_folders_container.clear()
        with effect_folders_container:
            for idx, folder_path in enumerate(cur_folders):
                count_text, count_tone = _folder_count_info(folder_path, EFFECT_MEDIA_EXTENSIONS)
                with ui.row().classes("w-full items-center gap-2 no-wrap"):
                    inp = ui.input(
                        f"Folder hiệu ứng {idx + 1}",
                        value=folder_path,
                        on_change=lambda e, i=idx: _update_effect_slot(i, e.value),
                    ).props("outlined dense clearable").classes("flex-1")
                    inp.set_enabled(not busy)
                    browse_btn = ui.button(
                        icon="folder_open",
                        on_click=lambda _=None, i=idx: _pick_effect_folder(i),
                    ).props("flat round dense").tooltip(f"Chọn thư mục hiệu ứng {idx + 1}")
                    browse_btn.set_enabled(not busy)
                    ui.label(count_text).classes(f"text-2xs {count_tone} w-32 text-right shrink-0")
                    rm_btn = ui.button(
                        icon="delete_outline",
                        on_click=lambda _=None, i=idx: _remove_effect_slot(i),
                    ).props("flat round dense color=negative").tooltip("Xóa dòng hiệu ứng này")
                    rm_btn.set_enabled(not busy)

    def select_rows(event) -> None:
        if syncing["active"]:
            return
        stems = {row["stem"] for row in (event.selection or [])}
        invoke(lambda: controller.set_selected(stems))

    def start_action(action: str) -> None:
        invoke(lambda: controller.start(action))

    async def stop_action() -> None:
        await asyncio.to_thread(controller.stop)

    def reset_all() -> None:
        with ui.dialog() as dlg, ui.card().classes("gap-3"):
            ui.label("Đặt lại trạng thái pipeline cho toàn bộ danh sách bài hát?")
            with ui.row().classes("justify-end gap-2 w-full"):
                ui.button("Hủy", on_click=dlg.close).props("flat")
                ui.button(
                    "Đặt lại",
                    color="negative",
                    on_click=lambda: (dlg.close(), invoke(lambda: controller.reset_progress(clear_items=False))),
                )
        dlg.open()

    def refresh() -> None:
        if getattr(client, "_deleted", False):
            return
        current = controller.snapshot()
        if syncing["revision"] == current["revision"]:
            return
        syncing["revision"] = current["revision"]
        syncing["active"] = True
        try:
            cur_settings = current["settings"]
            busy = bool(current["busy"])
            if busy:
                nav_state.lock("/all-in-one", "Pipeline All-in-One đang chạy; bấm Dừng trước khi chuyển trang.")
            else:
                nav_state.unlock("/all-in-one")

            for key in (
                "mp3_folder",
                "source_video_folder",
                "image_folder",
                "video_folder",
                "output_folder",
                "flow_mode",
                "auto_seo_enabled",
                "audio_languages",
                "image_prompt",
                "image_model",
                "image_cleanup",
                "text_overlay_enabled",
                "overlay_title",
                "overlay_subtitle",
                "overlay_song_list",
                "auto_number_songs",
                "text_layout_mode",
                "text_animation_mode",
                "start_date",
                "hour",
            ):
                if key in fields and getattr(fields[key], "value", None) != cur_settings.get(key):
                    fields[key].set_value(cur_settings.get(key))

            if "source_video_count" in controls:
                src_text, src_tone = _folder_count_info(
                    cur_settings.get("source_video_folder", ""),
                    VIDEO_EXTENSIONS,
                )
                lbl = controls["source_video_count"]
                lbl.set_text(src_text)
                lbl.classes(remove="text-muted text-bad text-warn text-ok")
                lbl.classes(add=src_tone)

            cur_folders = normalize_effect_folders(cur_settings.get("effect_folders"), min_slots=4)
            render_effect_folders(cur_folders, busy=busy)
            if "add_effect_btn" in controls:
                controls["add_effect_btn"].set_enabled(not busy)

            text_enabled = bool(cur_settings.get("text_overlay_enabled", True))
            if "text_fields_box" in controls:
                controls["text_fields_box"].set_visibility(text_enabled)

            is_add_audio = cur_settings.get("flow_mode") == "add_audio_flow"
            controls["auto_seo_row"].set_visibility(is_add_audio)
            controls["lang_row"].set_visibility(is_add_audio)
            controls["schedule_row"].set_visibility(
                is_add_audio and bool(cur_settings.get("auto_seo_enabled", True))
            )
            controls["delete_back_note"].set_visibility(not is_add_audio)
            controls["status_label"].set_text(current["message"])

            for btn_key in ("scan_btn", "run_full", "run_seo", "run_thumb", "run_compose", "run_flow", "run_auto_seo", "reset_btn"):
                if btn_key in controls:
                    controls[btn_key].set_enabled(not busy)
            controls["stop_btn"].set_enabled(busy)
            controls["stop_btn"].set_visibility(busy)

            rows = []
            for idx, it in enumerate(current["items"], 1):
                steps = it.get("steps") or {}
                ref = it.get("reference") or {}
                compose_text = _step_badge_text(steps.get("compose_video", "pending"))
                if steps.get("compose_video") == "successful" and it.get("source_video_path"):
                    eff_count = len(it.get("selected_effects") or [])
                    compose_text = f"Xong ({eff_count} hiệu ứng)" if eff_count else "Xong"
                rows.append(
                    {
                        "index": idx,
                        "stem": it["stem"],
                        "seo_title": ref.get("title") or "—",
                        "seo_step": _step_badge_text(steps.get("find_seo", "pending")),
                        "thumb_step": _step_badge_text(steps.get("redraw_thumb", "pending")),
                        "compose_step": compose_text,
                        "flow_step": _flow_summary_step(it, cur_settings.get("flow_mode", "add_audio_flow")),
                        "auto_seo_step": _step_badge_text(steps.get("auto_seo", "pending")),
                        "video_id": it.get("video_id") or "—",
                        "publish_label": it.get("publish_label") or "—",
                        "detail": it.get("detail") or "",
                    }
                )
            table.rows = rows
            table.selected = [row for row, it in zip(rows, current["items"]) if it.get("selected")]
            table.update()

            if logs_container is not None and not getattr(logs_container, "is_deleted", False):
                logs_container.clear()
                with logs_container:
                    for entry in current["logs"][-80:]:
                        tone = {
                            "error": "text-bad",
                            "warning": "text-warn",
                            "ok": "text-ok",
                        }.get(entry.get("level"), "text-subtitle")
                        ui.label(f"[{entry.get('time')}] {entry.get('text')}").classes(
                            f"text-2xs font-mono {tone}"
                        )
        finally:
            syncing["active"] = False

    with page_shell():
        with page_header(
            "Auto Pipeline (All-in-One)",
            "Load kênh · MP3 → Tìm SEO YouTube → ChatGPT vẽ Thumb → Video nền có sẵn + Hiệu ứng Random + Chữ chuyển động → Thêm Audio / Xóa Back (Shift+D) → Auto SEO",
            eyebrow="TV ALL-IN-ONE",
        ):
            pass

        workflow_steps(
            [
                {"title": "1. Load kênh & MP3", "state": "current"},
                {"title": "2. Tìm SEO & Thumb GPT", "state": "pending"},
                {"title": "3. Video nền + Hiệu ứng & Chữ", "state": "pending"},
                {"title": "4. Flow (Shift+D) + Auto SEO", "state": "pending"},
            ]
        )

        # 1. Chọn kênh (load từ /studio giống Tuất Videos)
        create_channel_selection(
            channels,
            lambda cid: change("channel_id", cid or ""),
            multi_select=False,
            initial_selected_ids=settings.get("channel_id") or None,
            can_change_selection=lambda: not controller.snapshot()["busy"],
        )

        # 2. Thư mục làm việc & Kho Video nền có sẵn
        with app_card():
            with section_header(
                "Thư mục làm việc & Kho Video có sẵn",
                "Chọn Folder MP3 và Folder Video nền có sẵn (lấy random theo từng bài); các thư mục tạm tự tạo bên trong nếu để trống.",
            ):
                controls["scan_btn"] = ui.button(
                    "Quét Folder MP3", icon="refresh", on_click=scan_mp3
                ).classes("app-button-primary")

            with ui.grid(columns=2).classes("w-full gap-3"):
                with ui.row().classes("w-full items-center gap-2"):
                    fields["mp3_folder"] = ui.input(
                        "Folder MP3 (nhạc đầu vào)",
                        value=settings["mp3_folder"],
                        on_change=lambda e: change("mp3_folder", e.value),
                    ).props("outlined dense").classes("flex-1")
                    ui.button(
                        icon="folder_open",
                        on_click=lambda: pick_folder("mp3_folder", "Chọn Folder MP3", rescan=True),
                    ).props("flat round")

                with ui.row().classes("w-full items-center gap-2"):
                    fields["source_video_folder"] = ui.input(
                        "Folder Video có sẵn (kho video nền random)",
                        value=settings.get("source_video_folder", ""),
                        on_change=lambda e: change("source_video_folder", e.value),
                    ).props("outlined dense").classes("flex-1")
                    ui.button(
                        icon="folder_open",
                        on_click=lambda: pick_folder("source_video_folder", "Chọn Folder Video nền có sẵn"),
                    ).props("flat round")
                    controls["source_video_count"] = ui.label("").classes("text-2xs text-muted shrink-0")

                with ui.row().classes("w-full items-center gap-2"):
                    fields["image_folder"] = ui.input(
                        "Folder Ảnh Thumb mới (tùy chọn — mặc định trong Folder MP3)",
                        value=settings["image_folder"],
                        on_change=lambda e: change("image_folder", e.value),
                    ).props("outlined dense").classes("flex-1")
                    ui.button(
                        icon="folder_open",
                        on_click=lambda: pick_folder("image_folder", "Chọn Folder lưu ảnh ChatGPT"),
                    ).props("flat round")

                with ui.row().classes("w-full items-center gap-2"):
                    fields["video_folder"] = ui.input(
                        "Folder lưu Video đã ghép hiệu ứng (tùy chọn)",
                        value=settings["video_folder"],
                        on_change=lambda e: change("video_folder", e.value),
                    ).props("outlined dense").classes("flex-1")
                    ui.button(
                        icon="folder_open",
                        on_click=lambda: pick_folder("video_folder", "Chọn Folder lưu video đã ghép hiệu ứng"),
                    ).props("flat round")

                with ui.row().classes("w-full items-center gap-2"):
                    fields["output_folder"] = ui.input(
                        "Folder Output cuối (tùy chọn)",
                        value=settings["output_folder"],
                        on_change=lambda e: change("output_folder", e.value),
                    ).props("outlined dense").classes("flex-1")
                    ui.button(
                        icon="folder_open",
                        on_click=lambda: pick_folder("output_folder", "Chọn Folder Output"),
                    ).props("flat round")

        # 3. Cấu hình Flow & Auto SEO
        with app_card():
            with section_header("Quy trình Flow & Tự động SEO", "Cross Dissolve (Shift+D, không fade đen đầu cuối) & ghép nhạc trùng tiêu đề luôn bật sẵn."):
                pass

            with ui.column().classes("w-full gap-3"):
                fields["flow_mode"] = ui.radio(
                    {
                        "add_audio_flow": "Thêm Audio Flow (3s/7s → Upload → Add audio + Âm thanh mô tả → Auto SEO)",
                        "delete_back_flow": "Xóa Back Flow (Nhạc gốc → Upload → Chờ check bản quyền → Xóa video và dừng)",
                    },
                    value=settings["flow_mode"],
                    on_change=lambda e: change("flow_mode", e.value),
                ).props("inline")

                with ui.column().classes("w-full gap-1") as auto_seo_row:
                    controls["auto_seo_row"] = auto_seo_row
                    fields["auto_seo_enabled"] = ui.switch(
                        "Tự động SEO sau khi Thêm Audio Flow xong (không vẽ lại ảnh thumb)",
                        value=settings["auto_seo_enabled"],
                        on_change=lambda e: change("auto_seo_enabled", bool(e.value)),
                    )
                    ui.label(
                        "Chỉ chạy SEO + gắn ảnh thumb đã vẽ sẵn cho video có ít nhất 1 trong 2 bước (Add audio hoặc Âm thanh mô tả) thành công; lỗi cả 2 sẽ bỏ qua."
                    ).classes("text-label-m text-muted")

                with ui.label(
                    "Quy trình Xóa Back Flow sẽ upload, đợi check bản quyền, xóa video như Tuất Videos rồi dừng (không chạy Auto SEO)."
                ).classes("text-label-m text-info") as delete_back_note:
                    controls["delete_back_note"] = delete_back_note

                with ui.row().classes("w-full items-center gap-4 flex-wrap") as lang_row:
                    controls["lang_row"] = lang_row
                    fields["audio_languages"] = ui.input(
                        "Mã ngôn ngữ Add Audio (cách nhau bởi dấu cách)",
                        value=settings["audio_languages"],
                        on_change=lambda e: change("audio_languages", e.value),
                    ).props("outlined dense").classes("w-72")

                with ui.row().classes("w-full items-center gap-4 flex-wrap") as schedule_row:
                    controls["schedule_row"] = schedule_row
                    fields["start_date"] = ui.input(
                        "Ngày bắt đầu lên lịch (UTC+7)",
                        value=settings["start_date"],
                        on_change=lambda e: change("start_date", e.value),
                    ).props("outlined dense type=date").classes("w-52")
                    fields["hour"] = ui.input(
                        "Giờ đăng (HH:MM)",
                        value=settings["hour"],
                        on_change=lambda e: change("hour", e.value),
                    ).props("outlined dense").classes("w-36")

        # 4. ChatGPT vẽ Thumb & Setup Chữ + Hiệu ứng song song trên 2 thẻ
        with ui.grid(columns=2).classes("w-full gap-4"):
            with app_card():
                with section_header("ChatGPT vẽ thumbnail", "Tạo ảnh bằng backend phoma ngay trong quy trình All-in-One."):
                    controls["gpt_check_btn"] = ui.button(
                        "Kiểm tra tài khoản",
                        icon="verified_user",
                        on_click=check_gpt_account,
                    ).props("outline dense")

                with ui.row().classes("w-full items-center gap-2 mb-2"):
                    controls["gpt_account"] = ui.select(
                        {},
                        label="Tài khoản GPT",
                        on_change=select_gpt_account,
                    ).props("outlined dense").classes("flex-1")
                    controls["gpt_refresh_btn"] = ui.button(
                        "Làm mới",
                        on_click=refresh_gpt_accounts,
                    ).props("flat dense")
                    controls["gpt_remove_btn"] = ui.button(
                        "Xóa",
                        icon="delete_outline",
                        on_click=remove_gpt_account,
                    ).props("flat dense color=negative")

                with ui.row().classes("w-full items-center gap-2 mb-2 flex-wrap"):
                    controls["gpt_session"] = ui.input(
                        "Session JSON hoặc access token ChatGPT (không phải cookie)",
                        password=True,
                        password_toggle_button=True,
                    ).props("outlined dense autocomplete=off").classes("flex-1 min-w-0")
                    controls["gpt_session"].on("keydown.enter", add_gpt_account)
                    controls["gpt_add_btn"] = ui.button(
                        "Thêm tài khoản",
                        icon="key",
                        on_click=add_gpt_account,
                    ).props("outline")
                    controls["gpt_replace_btn"] = ui.button(
                        "Thay session",
                        on_click=replace_gpt_session,
                    ).props("outline")

                ui.label("Dùng tài khoản GPT đã chọn trên máy.").classes("text-label-m text-muted")
                controls["gpt_status_label"] = ui.label(gpt_image_session["status"]).classes("text-body-s text-brand break-words mb-1")
                ui.label(
                    "Tài khoản và access token được lưu không mã hóa trong dữ liệu riêng của tool. Không dùng cookie Selenium cũ. Backend phoma vẫn có thể bị giới hạn hoặc yêu cầu xác minh; khi đó tool báo lỗi/dừng để bạn kiểm tra."
                ).classes("text-label-m text-muted mb-2")

                image_model_value = (
                    settings.get("image_model")
                    if settings.get("image_model") in IMAGE_MODELS
                    else IMAGE_MODELS[0]
                )
                with ui.row().classes("w-full items-center gap-3 mb-2 flex-wrap"):
                    fields["image_model"] = ui.select(
                        list(IMAGE_MODELS),
                        label="Model vẽ ảnh ChatGPT",
                        value=image_model_value,
                        on_change=lambda e: change("image_model", e.value),
                    ).props("outlined dense").classes("w-48")
                    fields["image_cleanup"] = ui.checkbox(
                        "Ẩn hội thoại sau khi tạo ảnh",
                        value=settings["image_cleanup"],
                        on_change=lambda e: change("image_cleanup", bool(e.value)),
                    )
                fields["image_prompt"] = ui.textarea(
                    "Prompt chung vẽ lại thumbnail",
                    value=settings["image_prompt"],
                    on_change=lambda e: change("image_prompt", e.value),
                ).props("outlined rows=3").classes("w-full")

            with app_card():
                with section_header(
                    "Setup Chữ & Hiệu ứng chuyển động",
                    "Tự động random vị trí cân đối, cỡ chữ vừa khung và nhiều hiệu ứng chuyển động đẹp mắt.",
                ):
                    fields["text_overlay_enabled"] = ui.switch(
                        "Chèn chữ lên video",
                        value=bool(settings.get("text_overlay_enabled", True)),
                        on_change=lambda e: change("text_overlay_enabled", bool(e.value)),
                    )

                with ui.column().classes("w-full gap-2") as text_fields_box:
                    controls["text_fields_box"] = text_fields_box
                    with ui.row().classes("w-full gap-2"):
                        fields["overlay_title"] = ui.input(
                            "Tên tiêu đề trên video",
                            value=settings.get("overlay_title", ""),
                            on_change=lambda e: change("overlay_title", e.value),
                        ).props("outlined dense clearable placeholder='Ví dụ: Cứ Đi Rồi Sẽ Đến / Romantic Hits'").classes("flex-1")
                        fields["overlay_subtitle"] = ui.input(
                            "Dòng phụ phía trên (tùy chọn)",
                            value=settings.get("overlay_subtitle", ""),
                            on_change=lambda e: change("overlay_subtitle", e.value),
                        ).props("outlined dense clearable placeholder='PLAYLIST'").classes("w-48")

                    fields["overlay_song_list"] = ui.textarea(
                        "Danh sách bài hát (mỗi dòng 1 bài — tự chia 1 hoặc 2 cột cân đối)",
                        value=settings.get("overlay_song_list", ""),
                        on_change=lambda e: change("overlay_song_list", e.value),
                    ).props("outlined rows=6").classes("w-full")

                    layout_val = (
                        settings.get("text_layout_mode")
                        if settings.get("text_layout_mode") in TEXT_LAYOUT_MODES
                        else "random"
                    )
                    anim_val = (
                        settings.get("text_animation_mode")
                        if settings.get("text_animation_mode") in TEXT_ANIMATION_MODES
                        else "random"
                    )
                    with ui.grid(columns=2).classes("w-full gap-2"):
                        fields["text_layout_mode"] = ui.select(
                            TEXT_LAYOUT_MODES,
                            label="Vị trí đặt & cỡ chữ",
                            value=layout_val,
                            on_change=lambda e: change("text_layout_mode", e.value),
                        ).props("outlined dense")
                        fields["text_animation_mode"] = ui.select(
                            TEXT_ANIMATION_MODES,
                            label="Hiệu ứng chữ chuyển động",
                            value=anim_val,
                            on_change=lambda e: change("text_animation_mode", e.value),
                        ).props("outlined dense")

                    fields["auto_number_songs"] = ui.checkbox(
                        "Tự đánh số 01, 02... nếu bài hát chưa có số thứ tự",
                        value=bool(settings.get("auto_number_songs", True)),
                        on_change=lambda e: change("auto_number_songs", bool(e.value)),
                    )

        # 5. Folder chèn hiệu ứng Random nhiều lớp (kiểu TV Composer)
        with app_card():
            with section_header(
                "Folder chèn hiệu ứng Random (nhiều lớp kiểu TV Composer)",
                "Mỗi folder nhập vào sẽ tự động lấy random 1 file hiệu ứng để chồng lên video (vd: 4 folder → 4 hiệu ứng). Hỗ trợ .mov Alpha, .webm, .png, .gif, .mp4.",
            ):
                controls["add_effect_btn"] = ui.button(
                    "Thêm folder hiệu ứng",
                    icon="create_new_folder",
                    on_click=_add_effect_slot,
                ).props("outline dense")

            effect_folders_container = ui.column().classes("w-full gap-2")

        # 6. Điều khiển & Bảng tiến độ
        with app_card():
            with section_header("Điều khiển & Tiến độ từng bài nhạc", ""):
                controls["status_label"] = ui.label(snap["message"]).classes("text-label-m text-info")

            with ui.row().classes("w-full items-center gap-2 mb-3 flex-wrap"):
                controls["run_full"] = ui.button(
                    "Chạy toàn bộ Pipeline",
                    icon="play_arrow",
                    on_click=lambda: start_action("full"),
                ).classes("app-button-primary")
                controls["stop_btn"] = ui.button(
                    "Dừng khẩn cấp",
                    icon="stop",
                    color="negative",
                    on_click=stop_action,
                )
                controls["reset_btn"] = ui.button(
                    "Đặt lại tiến độ",
                    icon="restart_alt",
                    on_click=reset_all,
                ).props("outline")

                ui.separator().props("vertical").classes("h-6 mx-1")
                controls["run_seo"] = ui.button("1. Tìm SEO", on_click=lambda: start_action("find_seo")).props("outline dense")
                controls["run_thumb"] = ui.button("2. Vẽ Thumb", on_click=lambda: start_action("redraw_thumb")).props("outline dense")
                controls["run_compose"] = ui.button("3. Video & Hiệu ứng", on_click=lambda: start_action("compose_video")).props("outline dense")
                controls["run_flow"] = ui.button("4. Chạy Flow", on_click=lambda: start_action("flow_upload")).props("outline dense")
                controls["run_auto_seo"] = ui.button("5. Auto SEO", on_click=lambda: start_action("auto_seo")).props("outline dense")

            columns = [
                {"name": "index", "label": "#", "field": "index", "align": "left"},
                {"name": "stem", "label": "Bài nhạc (MP3)", "field": "stem", "align": "left"},
                {"name": "seo_title", "label": "Tiêu đề SEO tìm được", "field": "seo_title", "align": "left"},
                {"name": "seo_step", "label": "Tìm SEO", "field": "seo_step", "align": "center"},
                {"name": "thumb_step", "label": "Thumb GPT", "field": "thumb_step", "align": "center"},
                {"name": "compose_step", "label": "Video & Hiệu ứng", "field": "compose_step", "align": "center"},
                {"name": "flow_step", "label": "Quy trình Flow", "field": "flow_step", "align": "left"},
                {"name": "auto_seo_step", "label": "Auto SEO", "field": "auto_seo_step", "align": "center"},
                {"name": "video_id", "label": "Video ID", "field": "video_id", "align": "left"},
                {"name": "publish_label", "label": "Lịch đăng", "field": "publish_label", "align": "left"},
                {"name": "detail", "label": "Chi tiết", "field": "detail", "align": "left"},
            ]
            table = ui.table(
                columns=columns,
                rows=[],
                row_key="stem",
                selection="multiple",
                on_select=select_rows,
            ).classes("w-full").props("flat bordered dense")

            with ui.expansion("Nhật ký chạy chi tiết", icon="terminal").classes("w-full mt-3"):
                logs_container = ui.column().classes("w-full gap-1 max-h-56 overflow-y-auto p-2")

    refresh()
    ui.timer(0.1, refresh_gpt_accounts, once=True)
    timer = ui.timer(1.0, refresh)
    if client is not None:
        client.on_disconnect(timer.deactivate)
