"""NiceGUI page for unified MP3 -> SEO -> ChatGPT Thumb -> Muse AI -> Flow -> Auto SEO."""

from __future__ import annotations

import asyncio
from pathlib import Path

from nicegui import context, ui

from src import gpt_service
from src.all_in_one_pipeline import (
    STEP_LABELS,
    get_all_in_one_controller,
)
from src.muse_cookie_engine import (
    MuseCookieAccountStore,
    check_single_cookie_account,
    classify_muse_check_status,
)
from src.phoma_image_generator import IMAGE_MODELS, PhomaImageGenerator, parse_access_token
from src.utils import get_channels_info
from web.components.common import create_channel_selection, select_directory, select_file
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


def create_all_in_one_page() -> None:
    controller = get_all_in_one_controller()
    muse_store = controller.muse_store or MuseCookieAccountStore()
    client = context.client
    channels = get_channels_info() or []

    snap = controller.snapshot()
    settings = snap["settings"]
    syncing = {"active": False, "revision": -1, "muse_busy": False, "gpt_busy": False}
    gpt_image_session = {"adapter": None, "status": "Chưa kiểm tra phiên ChatGPT."}

    fields: dict[str, object] = {}
    controls: dict[str, object] = {}
    muse_list_container = None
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

    # --- Muse Cookie account actions ---
    def render_muse_accounts() -> None:
        if muse_list_container is None or getattr(muse_list_container, "is_deleted", False):
            return
        accounts = muse_store.all()
        muse_list_container.clear()
        with muse_list_container:
            if not accounts:
                ui.label(
                    "Chưa có tài khoản Cookie Muse AI nào. Dán cookie, chọn file hoặc nhập từ Visual Loop Studio."
                ).classes("text-body-s text-muted italic")
                return
            for acc in accounts:
                with ui.row().classes(
                    "w-full items-center justify-between gap-2 px-3 py-2 rounded-lg border border-line bg-surface-muted"
                ):
                    with ui.row().classes("items-center gap-2 min-w-0 flex-1"):
                        ui.switch(
                            value=acc.enabled,
                            on_change=lambda e, aid=acc.account_id: (
                                muse_store.set_enabled(aid, bool(e.value)),
                                render_muse_accounts(),
                            ),
                        ).props("dense")
                        with ui.column().classes("gap-0 min-w-0"):
                            ui.label(
                                f"{acc.name}" + (f" · {acc.email}" if acc.email else "")
                            ).classes("text-label-m font-semibold text-ink truncate")
                            ui.label(
                                f"{acc.status_display} · Đã tạo {acc.tasks_completed} video"
                            ).classes("text-2xs text-muted truncate")
                    with ui.row().classes("items-center gap-1 shrink-0"):
                        ui.button(
                            "Kiểm tra",
                            icon="fact_check",
                            on_click=lambda _=None, aid=acc.account_id: test_one_muse(aid),
                        ).props("dense flat size=sm").classes("text-brand")
                        ui.button(
                            icon="delete_outline",
                            on_click=lambda _=None, aid=acc.account_id: (
                                muse_store.delete(aid),
                                render_muse_accounts(),
                            ),
                        ).props("dense flat round size=sm color=negative")

    def add_muse_cookie_raw() -> None:
        raw = str(controls["muse_cookie_input"].value or "").strip()
        name = str(controls["muse_name_input"].value or "").strip()
        if not raw:
            ui.notify("Hãy dán chuỗi Cookie Muse AI (JSON / Netscape / Header).", type="warning")
            return
        try:
            acc = muse_store.import_from_raw(raw, default_name=name)
            controls["muse_cookie_input"].set_value("")
            controls["muse_name_input"].set_value("")
            render_muse_accounts()
            ui.notify(f"Đã thêm tài khoản {acc.name}", type="positive")
        except Exception as exc:
            ui.notify(str(exc), type="negative")

    def import_muse_from_file() -> None:
        chosen = select_file(
            title="Chọn file Cookie Muse AI (.json / .txt)",
            filetypes=[("Cookie files", "*.json *.txt"), ("All files", "*.*")],
        )
        if not chosen:
            return
        added = muse_store.import_from_files([chosen])
        render_muse_accounts()
        if added:
            ui.notify(f"Đã nhập {len(added)} tài khoản Cookie Muse AI.", type="positive")
        else:
            ui.notify("Không đọc được cookie hợp lệ từ file đã chọn.", type="warning")

    def import_muse_from_folder() -> None:
        chosen = select_directory(title="Chọn thư mục chứa nhiều file Cookie Muse AI")
        if not chosen:
            return
        try:
            added = muse_store.import_from_folder(chosen)
            render_muse_accounts()
            ui.notify(f"Đã nhập {len(added)} tài khoản Cookie Muse AI từ thư mục.", type="positive")
        except Exception as exc:
            ui.notify(str(exc), type="negative")

    def import_muse_from_vls() -> None:
        added = muse_store.import_from_visual_loop_studio()
        render_muse_accounts()
        if added:
            ui.notify(
                f"Đã nhập {len(added)} tài khoản Cookie Muse từ Visual Loop Studio.",
                type="positive",
            )
        else:
            ui.notify(
                "Không có tài khoản mới nào để nhập từ Visual Loop Studio.",
                type="info",
            )

    async def test_one_muse(account_id: str) -> None:
        if syncing["muse_busy"]:
            ui.notify("Đang kiểm tra tài khoản Muse khác…", type="info")
            return
        acc = muse_store.get(account_id)
        if not acc:
            return
        syncing["muse_busy"] = True
        try:
            ui.notify(f"Đang kiểm tra {acc.name}…", type="info")
            headless_mode = bool(controller.snapshot()["settings"].get("muse_headless", True))
            ok, detected_email, msg = await asyncio.to_thread(
                check_single_cookie_account,
                acc,
                headless=headless_mode,
            )
            new_status = classify_muse_check_status(ok, msg)
            muse_store.update_status(
                account_id,
                new_status,
                msg,
                email=detected_email or None,
            )
            render_muse_accounts()
            ui.notify(f"{acc.name}: {msg}", type="positive" if ok else "warning")
        finally:
            syncing["muse_busy"] = False

    async def test_all_muse() -> None:
        if syncing["muse_busy"]:
            return
        accounts = [a for a in muse_store.all() if a.enabled]
        if not accounts:
            ui.notify("Không có tài khoản Muse nào đang bật để kiểm tra.", type="warning")
            return
        syncing["muse_busy"] = True
        try:
            headless_mode = bool(controller.snapshot()["settings"].get("muse_headless", True))
            for acc in accounts:
                ok, detected_email, msg = await asyncio.to_thread(
                    check_single_cookie_account,
                    acc,
                    headless=headless_mode,
                )
                new_status = classify_muse_check_status(ok, msg)
                muse_store.update_status(
                    acc.account_id,
                    new_status,
                    msg,
                    email=detected_email or None,
                )
                render_muse_accounts()
            ui.notify("Đã kiểm tra xong tất cả tài khoản Muse AI đang bật.", type="positive")
        finally:
            syncing["muse_busy"] = False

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
                "image_folder",
                "video_folder",
                "output_folder",
                "flow_mode",
                "auto_seo_enabled",
                "audio_languages",
                "image_prompt",
                "image_model",
                "image_cleanup",
                "muse_prompt",
                "muse_headless",
                "start_date",
                "hour",
            ):
                if key in fields and getattr(fields[key], "value", None) != cur_settings.get(key):
                    fields[key].set_value(cur_settings.get(key))

            is_add_audio = cur_settings.get("flow_mode") == "add_audio_flow"
            controls["auto_seo_row"].set_visibility(is_add_audio)
            controls["lang_row"].set_visibility(is_add_audio)
            controls["schedule_row"].set_visibility(
                is_add_audio and bool(cur_settings.get("auto_seo_enabled", True))
            )
            controls["delete_back_note"].set_visibility(not is_add_audio)
            controls["status_label"].set_text(current["message"])

            for btn_key in ("scan_btn", "run_full", "run_seo", "run_thumb", "run_muse", "run_flow", "run_auto_seo", "reset_btn"):
                if btn_key in controls:
                    controls[btn_key].set_enabled(not busy)
            controls["stop_btn"].set_enabled(busy)
            controls["stop_btn"].set_visibility(busy)

            rows = []
            for idx, it in enumerate(current["items"], 1):
                steps = it.get("steps") or {}
                ref = it.get("reference") or {}
                rows.append(
                    {
                        "index": idx,
                        "stem": it["stem"],
                        "seo_title": ref.get("title") or "—",
                        "seo_step": _step_badge_text(steps.get("find_seo", "pending")),
                        "thumb_step": _step_badge_text(steps.get("redraw_thumb", "pending")),
                        "muse_step": _step_badge_text(steps.get("muse_video", "pending")),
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
            "Load kênh · MP3 → Tìm SEO YouTube → ChatGPT vẽ Thumb → Muse AI Video → Thêm Audio / Xóa Back (Shift+D, trùng tên) → Auto SEO",
            eyebrow="TV ALL-IN-ONE",
        ):
            pass

        workflow_steps(
            [
                {"title": "1. Load kênh & MP3", "state": "current"},
                {"title": "2. Tìm SEO & Thumb GPT", "state": "pending"},
                {"title": "3. Muse AI Video", "state": "pending"},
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

        # 2. Thư mục đầu vào & xuất
        with app_card():
            with section_header("Thư mục làm việc", "Chỉ cần chọn Folder MP3; các thư mục ảnh/video/output tự tạo bên trong nếu để trống."):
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
                    fields["image_folder"] = ui.input(
                        "Folder Ảnh mới (tùy chọn — mặc định trong Folder MP3)",
                        value=settings["image_folder"],
                        on_change=lambda e: change("image_folder", e.value),
                    ).props("outlined dense").classes("flex-1")
                    ui.button(
                        icon="folder_open",
                        on_click=lambda: pick_folder("image_folder", "Chọn Folder lưu ảnh ChatGPT"),
                    ).props("flat round")

                with ui.row().classes("w-full items-center gap-2"):
                    fields["video_folder"] = ui.input(
                        "Folder Video Muse AI (tùy chọn)",
                        value=settings["video_folder"],
                        on_change=lambda e: change("video_folder", e.value),
                    ).props("outlined dense").classes("flex-1")
                    ui.button(
                        icon="folder_open",
                        on_click=lambda: pick_folder("video_folder", "Chọn Folder lưu video Muse AI"),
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

        # 4. ChatGPT & Muse AI song song trên 2 thẻ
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
                with section_header("Muse AI (Chỉ dùng Cookie — tự đổi acc khi hết quota)", "Dùng ảnh mới theo đúng tên MP3 để vẽ video nền."):
                    ui.button("Nhập từ Visual Loop Studio", icon="download", on_click=import_muse_from_vls).props("dense flat").classes("text-brand")

                with ui.row().classes("w-full gap-2 mb-2"):
                    controls["muse_name_input"] = ui.input("Tên gợi nhớ (tùy chọn)").props("outlined dense").classes("w-44")
                    controls["muse_cookie_input"] = ui.textarea(
                        "Dán Cookie Muse AI (JSON / Netscape / Header)"
                    ).props("outlined dense rows=2").classes("flex-1")
                    ui.button("Thêm", icon="add", on_click=add_muse_cookie_raw).classes("app-button-primary")

                with ui.row().classes("w-full gap-2 mb-3 flex-wrap"):
                    ui.button("Nhập từ file", icon="upload_file", on_click=import_muse_from_file).props("outline dense")
                    ui.button("Nhập cả thư mục", icon="folder_zip", on_click=import_muse_from_folder).props("outline dense")
                    ui.button("Kiểm tra tất cả", icon="fact_check", on_click=test_all_muse).props("outline dense")

                muse_list_container = ui.column().classes("w-full gap-2 max-h-48 overflow-y-auto mb-3")
                render_muse_accounts()

                fields["muse_prompt"] = ui.textarea(
                    "Prompt Muse AI vẽ video",
                    value=settings["muse_prompt"],
                    on_change=lambda e: change("muse_prompt", e.value),
                ).props("outlined rows=3").classes("w-full mb-2")
                fields["muse_headless"] = ui.switch(
                    "Chạy ẩn Chrome khi tạo video Muse AI (Headless)",
                    value=settings["muse_headless"],
                    on_change=lambda e: change("muse_headless", bool(e.value)),
                )

        # 5. Điều khiển & Bảng tiến độ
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
                controls["run_muse"] = ui.button("3. Muse Video", on_click=lambda: start_action("muse_video")).props("outline dense")
                controls["run_flow"] = ui.button("4. Chạy Flow", on_click=lambda: start_action("flow_upload")).props("outline dense")
                controls["run_auto_seo"] = ui.button("5. Auto SEO", on_click=lambda: start_action("auto_seo")).props("outline dense")

            columns = [
                {"name": "index", "label": "#", "field": "index", "align": "left"},
                {"name": "stem", "label": "Bài nhạc (MP3)", "field": "stem", "align": "left"},
                {"name": "seo_title", "label": "Tiêu đề SEO tìm được", "field": "seo_title", "align": "left"},
                {"name": "seo_step", "label": "Tìm SEO", "field": "seo_step", "align": "center"},
                {"name": "thumb_step", "label": "Thumb GPT", "field": "thumb_step", "align": "center"},
                {"name": "muse_step", "label": "Muse Video", "field": "muse_step", "align": "center"},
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
