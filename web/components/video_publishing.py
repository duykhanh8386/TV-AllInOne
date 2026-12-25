"""UI for copying reference metadata, generating thumbnails and daily scheduling."""
import csv
import io
import asyncio
from collections import Counter

from nicegui import context, ui

from src.utils import get_channels_info
from src.video_publishing import (
    COPYRIGHT_LABELS, VIDEO_SCOPE_LABELS, publishing_row_disabled_reason,
    publishing_row_matches, publishing_row_selectable,
)
from src.video_publishing_tasks import STATUS_LABELS, effective_publish_metadata, get_video_publishing_controller
from src.phoma_image_generator import DEFAULT_SEO_PROMPT, IMAGE_MODELS
from web.components.common import create_channel_selection, select_directory
from web.theme import app_card, page_header, page_shell, section_header


def create_video_publishing_page():
    controller = get_video_publishing_controller()
    client = context.client
    connected_channels = get_channels_info() or []
    channel_names = {
        ch.id: str(getattr(ch, "name", "") or "").strip()
        for ch in connected_channels
        if getattr(ch, "id", "")
    }
    settings = controller.snapshot()["settings"]
    fields, buttons = {}, {}
    syncing = {"active": False, "revision": -1}
    visible = {"ids": []}
    account_sync = {"active": False}

    def invoke(callback):
        try:
            callback()
            return True
        except ValueError as exc:
            ui.notify(str(exc), type="negative")
            return False
        finally:
            refresh()

    def change(key, value):
        if not syncing["active"]:
            return invoke(lambda: controller.change_settings(**{key: value}))

    def choose_channels(identifiers):
        return change("channel_ids", list(identifiers or []))

    async def set_session():
        if invoke(lambda: controller.set_session(session_field.value or "")):
            session_field.set_value("")
            await prepare_session()

    async def session_action(action):
        try:
            await asyncio.to_thread(action)
        except ValueError as exc:
            ui.notify(str(exc), type="warning")
        finally:
            refresh()

    async def prepare_session():
        await session_action(controller.prepare_chatgpt_session)
        await refresh_accounts()

    async def close_session():
        await session_action(controller.close_chatgpt_session)

    async def refresh_accounts():
        try:
            accounts = await asyncio.to_thread(controller.gpt_account_action, "accounts")
            account_sync["active"] = True
            account_select.set_options({item["id"]: f'{item["name"]} ({item["status"]})' for item in accounts})
            account_select.set_value(next((item["id"] for item in accounts if item.get("active")), None))
        except ValueError as exc:
            ui.notify(str(exc), type="negative")
        finally:
            account_sync["active"] = False
            refresh()

    def select_account(event):
        if account_sync["active"] or not event.value:
            return
        return session_action(lambda: controller.gpt_account_action("select", id=event.value))

    async def replace_session():
        if not account_select.value or not session_field.value:
            ui.notify("Chọn tài khoản và nhập session mới.", type="warning")
            return
        try:
            await asyncio.to_thread(controller.gpt_account_action, "replace",
                                    id=account_select.value, session=session_field.value)
            session_field.set_value("")
            await refresh_accounts()
        except ValueError as exc:
            ui.notify(str(exc), type="negative")

    def remove_account():
        account_id = account_select.value
        if not account_id:
            ui.notify("Chọn tài khoản GPT.", type="warning")
            return
        with ui.dialog() as dialog, ui.card():
            ui.label("Xóa tài khoản GPT và session đã lưu trên máy?")

            async def confirm():
                dialog.close()
                await session_action(lambda: controller.gpt_account_action("remove", id=account_id))
                await refresh_accounts()

            with ui.row():
                ui.button("Hủy", on_click=dialog.close).props("flat")
                ui.button("Xóa tài khoản", color="negative", on_click=confirm)
        dialog.open()

    def reset_images():
        with ui.dialog() as dialog, ui.card():
            ui.label("Tạo lại ảnh cho các video đã chọn chưa tải thumbnail lên YouTube? Mã yêu cầu cũ sẽ bị bỏ; yêu cầu mới có thể dùng thêm lượt tạo ảnh.")

            def confirm():
                if invoke(controller.reset_images):
                    dialog.close()

            with ui.row():
                ui.button("Hủy", on_click=dialog.close).props("flat")
                ui.button("Tạo lại", on_click=confirm)
        dialog.open()

    def reset_seo():
        with ui.dialog() as dialog, ui.card():
            ui.label("Tạo lại Title & Mô tả SEO mới bằng ChatGPT cho các video đã chọn chưa cập nhật metadata lên YouTube?")

            def confirm():
                if invoke(controller.reset_seo):
                    dialog.close()

            with ui.row():
                ui.button("Hủy", on_click=dialog.close).props("flat")
                ui.button("Tạo lại SEO", on_click=confirm)
        dialog.open()

    def choose_folder():
        folder = select_directory(initial_dir=fields["output_folder"].value or None, title="Chọn thư mục lưu thumbnail")
        if folder:
            change("output_folder", folder)

    def select_rows(event):
        if not syncing["active"]:
            invoke(lambda: controller.select((row["video_id"] for row in event.selection), within_ids=visible["ids"]))

    def select_all():
        invoke(controller.select_filtered)

    def export():
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(["Channel ID", "Video ID", "Loại video", "Bản quyền", "Bài nhạc", "Video tham chiếu", "Cách chọn tham chiếu", "Độ lệch giây", "Nguồn SEO", "Title mới", "Description mới", "Thumbnail", "Lịch UTC+7", "Trạng thái", "Chi tiết"])
        for row in controller.snapshot()["rows"]:
            reference = row.get("reference") or {}
            publish_meta = effective_publish_metadata(row)
            values = [row["channel_id"], row["video_id"], row.get("visibility_label", "Cần quét lại loại video"), row["copyright_label"], row["song"], reference.get("url", ""),
                      reference.get("selection_label", ""), reference.get("duration_delta_seconds", ""),
                      publish_meta.get("seo_source", ""), publish_meta.get("title", ""), publish_meta.get("description", ""), row.get("thumbnail_path", ""),
                      row.get("publish_label", ""), STATUS_LABELS[row["status"]], row.get("detail", "")]
            writer.writerow(["'" + value if isinstance(value, str) and value.startswith(("=", "+", "-", "@")) else value for value in values])
        ui.download(stream.getvalue().encode("utf-8-sig"), "seo_thumbnail_lich_dang.csv", media_type="text/csv")

    def details(event):
        row = next((item for item in controller.snapshot()["rows"] if item["video_id"] == event.args), None)
        if not row:
            return
        with ui.dialog() as dialog, ui.card().classes("w-[900px] max-w-full"):
            ui.label(row["old_title"]).classes("text-title-xs break-words")
            ui.label(f"{row['channel_id']} · {row['video_id']}").classes("text-label-m text-muted")
            ui.label(f"Loại video: {row.get('visibility_label', 'Cần quét lại')} · {row['copyright_label']}").classes("text-body-s")
            reference = row.get("reference") or {}
            generated_seo = row.get("generated_seo") or {}
            if generated_seo.get("title"):
                ui.input("Title SEO mới (ChatGPT)", value=generated_seo["title"]).props("outlined readonly").classes("w-full")
                ui.textarea("Description SEO mới (ChatGPT)", value=generated_seo.get("description", "")).props("outlined readonly autogrow").classes("w-full")
            if reference:
                ui.link("Mở video tham chiếu", reference["url"], new_tab=True)
                ui.label(reference.get("selection_label", "Đã chọn từ phiên trước")).classes("text-body-s text-brand")
                if row.get("duration_seconds"):
                    ui.label(f"Thời lượng video hiện tại: {row['duration_seconds']:g} giây").classes("text-label-m text-muted")
                if generated_seo.get("title"):
                    ui.input("Title tham chiếu gốc", value=reference["title"]).props("outlined readonly").classes("w-full")
                else:
                    ui.input("Title tham chiếu (giữ nguyên nếu tạo SEO lỗi)", value=reference["title"]).props("outlined readonly").classes("w-full")
                    ui.textarea("Description tham chiếu (giữ nguyên nếu tạo SEO lỗi)", value=reference["description"]).props("outlined readonly autogrow").classes("w-full")
                ui.image(reference["thumbnail"]).classes("w-96 max-w-full")
            query = ui.input("Bài nhạc dùng tìm kiếm", value=row["song"]).props("outlined").classes("w-full")
            if not controller.snapshot()["busy"] and row["status"] not in {"skipped", "successful", "scheduled"} and not row.get("metadata_copied"):
                def update_query():
                    if invoke(lambda: controller.set_song(row["video_id"], query.value)):
                        dialog.close()

                ui.button("Lưu bài nhạc và tìm lại tham chiếu khi chạy", icon="search", on_click=update_query).props("outline")
            else:
                query.props("readonly")
            ui.label("Thumbnail lưu tại: " + row.get("thumbnail_path", "Chưa tạo")).classes("text-sm break-all")
            if row.get("conversation_url"):
                ui.link("Mở hội thoại tạo thumbnail", row["conversation_url"], new_tab=True)
            ui.label(row.get("detail", "")).classes("text-sm break-words")
            ui.button("Đóng", on_click=dialog.close).props("flat")
        dialog.open()

    def refresh():
        if getattr(client, "_deleted", False):
            return
        data = controller.snapshot()
        syncing["active"] = True
        try:
            job_busy = data["busy"]
            busy = job_busy or data["session_busy"]
            config = data["settings"]
            scanned_channels = list(dict.fromkeys(row["channel_id"] for row in data["rows"] if row.get("channel_id")))
            total_chosen = sum(bool(row.get("selected")) and publishing_row_selectable(row) for row in data["rows"])
            all_label = (
                f"Tất cả kênh đã quét ({len(data['rows'])} · đã chọn {total_chosen})"
                if total_chosen
                else f"Tất cả kênh đã quét ({len(data['rows'])})"
            )
            channel_options = {"all": all_label}
            for ch_id in scanned_channels:
                ch_total = sum(1 for row in data["rows"] if row.get("channel_id") == ch_id)
                ch_chosen = sum(
                    1
                    for row in data["rows"]
                    if row.get("channel_id") == ch_id and row.get("selected") and publishing_row_selectable(row)
                )
                ch_name = channel_names.get(ch_id, "")
                prefix = f"{ch_name} · {ch_id}" if ch_name else ch_id
                channel_options[ch_id] = (
                    f"{prefix} ({ch_total} · đã chọn {ch_chosen})" if ch_chosen else f"{prefix} ({ch_total})"
                )
            effective_channel_filter = config.get("channel_filter", "all")
            if effective_channel_filter not in channel_options:
                effective_channel_filter = "all"
            channel_rows = [
                row
                for row in data["rows"]
                if effective_channel_filter == "all" or row.get("channel_id") == effective_channel_filter
            ]
            copyright_counts = Counter(
                row["copyright"] for row in channel_rows if publishing_row_matches(row, scope=config["scope"])
            )
            type_counts = Counter(row.get("visibility_type", "unknown") for row in channel_rows)
            scope_counts = {
                **type_counts,
                "all": len(channel_rows),
                "unpublished": sum(type_counts[key] for key in ("draft", "private", "unlisted")),
            }
            if fields["channel_filter"].options != channel_options:
                fields["channel_filter"].set_options(channel_options, value=effective_channel_filter)
            for key, options in (
                ("categories", {kind: f"{label} ({copyright_counts[kind]})" for kind, label in COPYRIGHT_LABELS.items()}),
                ("scope", {kind: f"{label} ({scope_counts.get(kind, 0)})" for kind, label in VIDEO_SCOPE_LABELS.items()}),
            ):
                if fields[key].options != options:
                    fields[key].set_options(options)
            for key, field in fields.items():
                target = effective_channel_filter if key == "channel_filter" else config[key]
                if field.value != target:
                    field.set_value(target)
                field.set_enabled(not busy)
            fields["limit"].set_enabled(not busy and not config["scan_all"])
            audio_mode_hint.set_text(
                "Đang bật lọc âm thanh gốc: kiểm tra ~25 giây đầu luồng âm thanh gốc của video và bỏ qua các video có âm thanh ngắt quãng 3s nghe / 7s mất tiếng (0 dB)."
                if config.get("audio_scan_mode") == "complete_audio"
                else "Chế độ quét bình thường: chỉ đọc danh sách video từ Studio (nhanh nhất, không kiểm tra sóng âm)."
            )
            from_links = config["channel_source"] == "links"
            fields["channel_links"].set_visibility(from_links)
            channel_picker.set_visibility(not from_links)
            source_status.set_text("Nguồn quét: các link kênh đã dán." if from_links else f"Nguồn quét: {len(config['channel_ids'])} thẻ kênh đã chọn.")
            session_field.set_enabled(not busy)
            account_select.set_enabled(not busy)
            for key, button in buttons.items():
                button.set_enabled(not busy)
            buttons["stop"].set_enabled(job_busy)
            chosen = sum(bool(row.get("selected")) and publishing_row_selectable(row) for row in data["rows"])
            filtered = [
                row
                for row in data["rows"]
                if publishing_row_matches(
                    row,
                    scope=config["scope"],
                    categories=config["categories"],
                    channel_filter=effective_channel_filter,
                )
            ]
            selectable_count = sum(publishing_row_selectable(row) for row in filtered)
            shown_selected = sum(bool(row.get("selected")) for row in filtered)
            buttons["scan"].set_enabled(not busy and bool(config["channel_links"].strip() if from_links else config["channel_ids"]))
            buttons["select"].set_enabled(not busy and selectable_count > 0)
            buttons["deselect"].set_enabled(not busy and shown_selected > 0)
            buttons["clear_selection"].set_enabled(not busy and chosen > 0)
            for key in ("plan", "run"):
                buttons[key].set_enabled(not busy and chosen > 0)
            message.set_text(data["message"])
            scheduled_count=sum(row.get("visibility_type")=="scheduled" or row["status"]=="successful" for row in data["rows"])
            summary.set_text(f"{len(data['rows'])} đã quét · {len(filtered)} trong bộ lọc · {selectable_count} có thể tích chọn · {chosen} đã chọn toàn bộ ({chosen - shown_selected} ngoài bộ lọc) · {scheduled_count} video có lịch · {sum(row['status'] == 'successful' for row in data['rows'])} hoàn tất tác vụ")
            rescan_hint.set_visibility(data["needs_rescan"])
            session_hint.set_text("Session đang chờ nạp." if data["has_session"] else "Dùng tài khoản GPT đã chọn trên máy.")
            session_status.set_text(data["chatgpt_status"])
            selection = None if busy else "multiple"
            if table.selection != selection:
                table.selection = selection
            visible["ids"] = [row["video_id"] for row in filtered]
            if data["revision"] != syncing["revision"]:
                rows = [{**row, "status_label": STATUS_LABELS[row["status"]],
                         "visibility_label": row.get("visibility_label", "Cần quét lại loại video"),
                         "can_select": not busy and publishing_row_selectable(row),
                         "disabled_reason": "Tác vụ đang chạy." if busy else publishing_row_disabled_reason(row),
                         "reference_title": effective_publish_metadata(row).get("title", ""),
                         "reference_method": (row.get("reference") or {}).get("selection_label", ""),
                         "reference_url": (row.get("reference") or {}).get("url", ""),
                         "publish_label": row.get("publish_label", "")} for row in filtered]
                table.rows = rows
                table.selected = [row for row in rows if row.get("selected")]
                table.update()
                syncing["revision"] = data["revision"]
        finally:
            syncing["active"] = False

    with page_shell(), ui.column().classes("w-full min-w-0 gap-6"):
        with page_header("SEO, thumbnail & lên lịch", "Tìm video tham chiếu, dùng ChatGPT viết Title & Mô tả SEO mới (giữ tham chiếu nếu lỗi), vẽ lại thumbnail và đăng mỗi ngày một video trên từng kênh.", eyebrow="TÁC VỤ VIDEO"):
            buttons["export"] = ui.button("Xuất CSV", icon="download", on_click=export).props("outline")
        with app_card():
            with section_header("Nguồn kênh để quét", "Chọn rõ một nguồn trước khi quét."):
                pass
            fields["channel_source"] = ui.toggle({"selected": "Kênh đã chọn", "links": "Link kênh"}, value=settings["channel_source"],
                                                  on_change=lambda e: change("channel_source", e.value))
            source_status = ui.label().classes("text-body-s text-brand")
        with ui.column().classes("w-full") as channel_picker:
            create_channel_selection(connected_channels, choose_channels, multi_select=True,
                                     initial_selected_ids=settings["channel_ids"],
                                     can_change_selection=lambda: not (controller.snapshot()["busy"] or controller.snapshot()["session_busy"]) and controller.snapshot()["settings"]["channel_source"] == "selected")
        with app_card():
            with section_header("Quét video trong Studio", "Chỉ xử lý video chưa công khai; giữ các lịch đã đặt trên kênh."):
                buttons["scan"] = ui.button("Quét video", icon="manage_search", on_click=lambda: invoke(lambda: controller.start("scan")))
            fields["channel_links"] = ui.textarea("Link kênh YouTube", value=settings["channel_links"],
                                                  placeholder="Mỗi dòng một link /channel/UC… hoặc /@tenkenh. Dùng khi Nguồn kênh được đặt là Link kênh.",
                                                  on_change=lambda e: change("channel_links", e.value or "")).props("outlined autogrow").classes("w-full")
            fields["manual_ids"] = ui.textarea("Link video / Video ID (tùy chọn)", value=settings["manual_ids"],
                                               placeholder="Mỗi dòng một link hoặc ID của video đã có trong Studio. Để trống để quét cả kênh.",
                                               on_change=lambda e: change("manual_ids", e.value or "")).props("outlined autogrow").classes("w-full")
            with ui.row().classes("w-full gap-3 items-center flex-wrap"):
                fields["order"] = ui.select({"oldest": "Cũ trước", "newest": "Mới trước"}, label="Thứ tự đăng", value=settings["order"],
                                            on_change=lambda e: change("order", e.value)).props("outlined").classes("w-44")
                fields["scan_all"] = ui.switch("Quét hết video", value=settings["scan_all"], on_change=lambda e: change("scan_all", e.value))
                fields["limit"] = ui.number("Số video mỗi kênh", value=settings["limit"], min=1, max=10000, step=1,
                                            on_change=lambda e: change("limit", e.value)).props("outlined").classes("w-44")
            with ui.row().classes("w-full gap-3 items-center flex-wrap"):
                ui.label("Chế độ quét âm thanh gốc:").classes("text-body-s text-muted")
                fields["audio_scan_mode"] = ui.toggle(
                    {"normal": "Quét bình thường", "complete_audio": "Chỉ quét âm thanh gốc hoàn chỉnh (lọc 3s/7s)"},
                    value=settings["audio_scan_mode"],
                    on_change=lambda e: change("audio_scan_mode", e.value),
                )
            audio_mode_hint = ui.label().classes("text-label-m text-muted")
            ui.label("Sau khi quét, lọc theo loại video và trạng thái bản quyền trong Danh sách xử lý để chọn video lên lịch.").classes("text-label-m text-muted")
        with app_card():
            with section_header("ChatGPT viết SEO & vẽ thumbnail", "Tạo Title/Mô tả SEO mới và vẽ lại thumbnail bằng backend phoma ngay trong quy trình."):
                buttons["session"] = ui.button("Kiểm tra tài khoản", icon="verified_user", on_click=prepare_session).props("outline")
                buttons["close_session"] = ui.button("Bỏ phiên xử lý", icon="close", on_click=close_session).props("flat")
            with ui.row().classes("w-full gap-3 items-end"):
                account_select = ui.select({}, label="Tài khoản GPT", on_change=select_account).props("outlined").classes("flex-1")
                buttons["accounts"] = ui.button("Làm mới tài khoản", on_click=refresh_accounts).props("flat")
                buttons["remove_account"] = ui.button("Xóa tài khoản GPT", on_click=remove_account).props("flat color=negative")
            with ui.row().classes("w-full gap-3 items-end"):
                session_field = ui.input("Session JSON hoặc access token ChatGPT (không phải cookie)", password=True, password_toggle_button=True).props("outlined autocomplete=off").classes("flex-1 min-w-0")
                buttons["import_session"] = ui.button("Thêm tài khoản", icon="key", on_click=set_session).props("outline")
                buttons["replace_session"] = ui.button("Thay session tài khoản", on_click=replace_session).props("outline")
                buttons["clear_session"] = ui.button("Bỏ session nhập tay", icon="clear", on_click=lambda: invoke(lambda: controller.set_session(""))).props("flat")
            session_hint = ui.label().classes("text-label-m text-muted")
            session_status = ui.label().classes("text-body-s text-brand break-words")
            ui.label("Tài khoản và access token được lưu không mã hóa trong dữ liệu riêng của tool. Không dùng cookie Selenium cũ. Backend phoma vẫn có thể bị giới hạn hoặc yêu cầu xác minh; khi đó tool báo lỗi/dừng để bạn kiểm tra. Nếu tạo SEO mới thất bại, tool giữ nguyên Title/Mô tả tham chiếu.").classes("text-label-m text-muted")
            with ui.row().classes("w-full gap-3 items-center"):
                fields["image_model"] = ui.select(list(IMAGE_MODELS), label="Model tạo thumbnail", value=settings["image_model"],
                                                  on_change=lambda e: change("image_model", e.value)).props("outlined")
                fields["image_cleanup"] = ui.checkbox("Ẩn hội thoại sau khi tạo ảnh", value=settings["image_cleanup"],
                                                      on_change=lambda e: change("image_cleanup", e.value))
                buttons["reset_images"] = ui.button("Tạo lại ảnh chưa tải", on_click=reset_images).props("outline")
                buttons["reset_seo"] = ui.button("Tạo lại SEO", on_click=reset_seo).props("outline")
            fields["seo_prompt"] = ui.textarea("Prompt ChatGPT tạo Title & Mô tả SEO mới ({mp3_name} = tên bài nhạc)", value=settings["seo_prompt"],
                                               placeholder=DEFAULT_SEO_PROMPT,
                                               on_change=lambda e: change("seo_prompt", e.value or "")).props("outlined autogrow").classes("w-full")
            fields["image_prompt"] = ui.textarea("Prompt chung vẽ lại thumbnail", value=settings["image_prompt"],
                                                 on_change=lambda e: change("image_prompt", e.value or "")).props("outlined autogrow").classes("w-full")
            with ui.row().classes("w-full gap-3 items-end"):
                fields["output_folder"] = ui.input("Thư mục lưu thumbnail (để trống dùng thư mục dữ liệu tool)", value=settings["output_folder"],
                                                    on_change=lambda e: change("output_folder", e.value or "")).props("outlined").classes("flex-1 min-w-0")
                buttons["folder"] = ui.button("Chọn thư mục", icon="folder_open", on_click=choose_folder).props("outline")
        with app_card():
            with section_header("Lịch đăng hằng ngày", "Mỗi kênh dùng cùng giờ cố định; tự bỏ qua ngày đã có video được lên lịch."):
                pass
            with ui.row().classes("w-full gap-3 items-end flex-wrap"):
                fields["start_date"] = ui.input("Ngày bắt đầu", value=settings["start_date"], on_change=lambda e: change("start_date", e.value or "")).props("outlined type=date").classes("w-56")
                fields["hour"] = ui.input("Giờ đăng (Việt Nam, UTC+7)", value=settings["hour"], on_change=lambda e: change("hour", e.value or "")).props("outlined type=time").classes("w-64")
                buttons["plan"] = ui.button("Xem lịch dự kiến", icon="event", on_click=lambda: invoke(controller.plan)).props("outline")
        with app_card():
            with section_header("Danh sách xử lý", "Ưu tiên ID ở cuối tên MP4/title → video tìm kiếm lệch thời lượng dưới 2 giây → kết quả tìm kiếm đầu tiên. Từ khóa lấy từ bài nhạc đầu tiên trong description, hoặc title nếu không có tracklist."):
                buttons["select"] = ui.button("Chọn tất cả trong bộ lọc", icon="checklist", on_click=select_all).props("outline")
                buttons["deselect"] = ui.button("Bỏ chọn trong bộ lọc", icon="remove_done", on_click=lambda: invoke(lambda: controller.select_filtered(selected=False))).props("outline")
                buttons["clear_selection"] = ui.button("Bỏ chọn tất cả", icon="clear_all", on_click=lambda: invoke(lambda: controller.select([]))).props("flat")
                buttons["run"] = ui.button("Tự động SEO, tạo thumbnail & lên lịch", icon="play_arrow", on_click=lambda: invoke(lambda: controller.start("run")))
                buttons["stop"] = ui.button("Dừng", icon="stop", on_click=lambda: invoke(controller.stop)).props("outline color=negative")
            with ui.row().classes("w-full gap-3 items-end flex-wrap"):
                fields["channel_filter"] = ui.select(
                    {"all": "Tất cả kênh đã quét (0)"},
                    label="Lọc theo kênh đã quét",
                    value="all",  # always init with valid option; real value restored during refresh
                    on_change=lambda e: change("channel_filter", e.value or "all"),
                ).props("outlined").classes("w-80 max-w-full")
                fields["scope"] = ui.select(VIDEO_SCOPE_LABELS, label="Lọc loại video đã quét", value=settings["scope"],
                                            on_change=lambda e: change("scope", e.value)).props("outlined").classes("w-96 max-w-full")
                fields["categories"] = ui.select(COPYRIGHT_LABELS, multiple=True, clearable=True, label="Lọc trạng thái bản quyền (trống = tất cả)",
                                                 value=settings["categories"], on_change=lambda e: change("categories", list(e.value or []))).props("outlined use-chips").classes("flex-1 min-w-64")
            ui.label("Bảng áp dụng đồng thời bộ lọc kênh, loại video và bản quyền. Xóa bộ lọc bản quyền để thấy đủ video thuộc loại đã chọn. Đổi bộ lọc (kể cả chuyển sang kênh khác) vẫn giữ nguyên các video đã chọn; video bị khóa checkbox có lý do tại từng dòng.").classes("text-label-m text-muted")
            rescan_hint = ui.label("Danh sách cũ chưa được kiểm tra bằng cách nhận diện bản nháp mới. Bấm Quét video lại một lần để cập nhật đúng loại video.").classes("text-body-s text-warn")
            message = ui.label().classes("text-body-s text-ok break-words")
            summary = ui.label().classes("text-label-m text-muted")
            columns = [{"name": key, "label": label, "field": key, "align": "left"} for key, label in (
                ("channel_id", "Kênh"), ("video_id", "Video ID"), ("old_title", "Title hiện tại"), ("visibility_label", "Loại video"), ("copyright_label", "Bản quyền"),
                ("song", "Bài nhạc tìm kiếm"), ("reference_title", "Title SEO mới / Tham chiếu"), ("publish_label", "Ngày giờ UTC+7"),
                ("reference_method", "Cách chọn tham chiếu"),
                ("status_label", "Trạng thái"), ("detail", "Chi tiết"), ("action", "Xem tham chiếu"))]
            table = ui.table(columns=columns, rows=[], row_key="video_id", selection="multiple", on_select=select_rows, pagination=20).classes("w-full min-w-0").props('wrap-cells no-data-label="Chưa có video. Chọn kênh và bấm Quét video."')
            table.props('no-data-label="Không có video trong bộ lọc này. Đổi loại video / trạng thái bản quyền hoặc quét lại."')
            table.add_slot("body-selection", '<q-checkbox v-model="props.selected" :disable="!props.row.can_select" dense><q-tooltip v-if="props.row.disabled_reason">{{props.row.disabled_reason}}</q-tooltip></q-checkbox>')
            table.add_slot("header-selection", '<q-btn flat dense icon="done_all" @click="$parent.$emit(\'select_visible\')" aria-label="Chọn tất cả trong bộ lọc"><q-tooltip>Chọn video có thể lên lịch trong bộ lọc này</q-tooltip></q-btn>')
            table.on("select_visible", select_all)
            for key in ("old_title", "song", "reference_title", "detail"):
                table.add_slot(f"body-cell-{key}", f'<q-td :props="props" style="min-width:180px;max-width:300px;white-space:normal;overflow-wrap:anywhere">{{{{props.row.{key}}}}}</q-td>')
            table.add_slot("body-cell-action", '<q-td :props="props"><q-btn flat dense icon="visibility" @click="$parent.$emit(\'view_reference\', props.row.video_id)" aria-label="Xem dữ liệu tham chiếu" /></q-td>')
            table.on("view_reference", details)
        refresh()
        ui.timer(0.1, refresh_accounts, once=True)
        ui.timer(1.0, refresh)
