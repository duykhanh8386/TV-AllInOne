from __future__ import annotations

import unittest

from src import paths, runtime_instance, updater
from src.video_publishing import reference_search_query, reference_video_id


class TvAllInOneIsolationTests(unittest.TestCase):
    def test_runtime_isolation(self):
        self.assertEqual(paths.APP_NAMESPACE_ID, "A1101E01-9D4C-4B6E-8F2A-3C7E5D1A9B04")
        self.assertEqual(paths.APP_DATA_NAMESPACE, "TVAllInOne-A1101E01")
        self.assertEqual(runtime_instance.APP_PORT_START, 18121)
        self.assertEqual(runtime_instance.APP_PORT_END, 18140)
        self.assertIn("TVAllInOne-Isolated-", runtime_instance._MUTEX_NAME)
        self.assertTrue(runtime_instance.RUNTIME_HEALTH_PATH.startswith("/__tvallinone_"))
        self.assertEqual(updater.REPO_NAME, "TV-AllInOne")
        self.assertEqual(updater.UPDATE_BRANCH, "main")
        self.assertEqual(updater.DEFAULT_INSTALLER_NAME, "TVAllInOne_Setup.exe")

    def test_audio_extension_youtube_id_detection(self):
        self.assertEqual(reference_video_id("Song Title [dQw4w9WgXcQ].mp3"), "dQw4w9WgXcQ")
        self.assertEqual(reference_video_id("Song Title [dQw4w9WgXcQ].wav"), "dQw4w9WgXcQ")
        self.assertEqual(reference_video_id("Song Title [dQw4w9WgXcQ].mp4"), "dQw4w9WgXcQ")
        self.assertEqual(reference_search_query("Best Chill Mix [dQw4w9WgXcQ].mp3"), "Best Chill Mix")
        self.assertEqual(reference_search_query("Plain Song Name.mp3"), "Plain Song Name")

    def test_app_route_registration(self):
        import app as _app  # noqa: F401
        import web.views  # noqa: F401
        from src.route_manager import router

        expected_routes = {
            "/all-in-one",
            "/studio",
            "/auth",
            "/audio/add",
            "/audio/flow",
            "/reup/delete-back-flow",
        }
        removed_routes = {
            "/audio/remove",
            "/audio/add-only",
            "/videos/titles",
            "/videos/publishing",
            "/reup/delete-video",
        }
        self.assertEqual(set(router.routes), expected_routes)
        for excluded in removed_routes:
            self.assertNotIn(excluded, router.routes)

    def test_all_in_one_page_renders_without_error(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from nicegui import Client, ui
        from nicegui.page import page

        from src.all_in_one_pipeline import AllInOnePipelineController
        from src.phoma_image_generator import IMAGE_MODELS
        import web.components.all_in_one as all_in_one_comp

        class MemoryStorage:
            def __init__(self):
                self.data = {}

            def save_state(self, key, value):
                self.data[key] = value
                return True

            def load_state(self, key):
                return self.data.get(key)

        with tempfile.TemporaryDirectory() as tmp:
            del tmp
            controller = AllInOnePipelineController(storage=MemoryStorage())
            client = Client(page("/all-in-one"), request=None)
            self.addCleanup(client.delete)
            with (
                patch.object(all_in_one_comp, "get_channels_info", return_value=[]),
                patch.object(all_in_one_comp, "get_all_in_one_controller", return_value=controller),
                patch.object(all_in_one_comp.ui, "timer"),
                client,
            ):
                all_in_one_comp.create_all_in_one_page()
            model_select = next(
                el for el in client.elements.values()
                if isinstance(el, ui.select) and el._props.get("label") == "Model vẽ ảnh ChatGPT"
            )
            self.assertEqual(model_select.options, list(IMAGE_MODELS))
            input_labels = {
                el._props.get("label") for el in client.elements.values()
                if hasattr(el, "_props") and el._props.get("label")
            }
            self.assertIn("Folder Video có sẵn (kho video nền random)", input_labels)
            self.assertIn("Folder hiệu ứng 1", input_labels)
            self.assertIn("Prompt Auto SEO tạo Title & Mô tả mới ({mp3_name} = tên nhạc MP3)", input_labels)
            self.assertNotIn("Dán Cookie Muse AI (JSON / Netscape / Header)", input_labels)
            self.assertNotIn("Tên tiêu đề trên video", input_labels)
            self.assertNotIn("Danh sách bài hát (mỗi dòng 1 bài — tự chia 1 hoặc 2 cột cân đối)", input_labels)
            self.assertNotIn("Folder lưu Video đã ghép hiệu ứng (tùy chọn)", input_labels)
            switch_texts = {
                el.text for el in client.elements.values()
                if isinstance(el, ui.switch)
            }
            self.assertNotIn("Ghép nhạc trùng với tiêu đề video", switch_texts)
            self.assertNotIn(
                "Cross Dissolve giữa các vòng loop (Shift+D, xóa overlay đen đầu/cuối)",
                switch_texts,
            )

    def test_drawer_only_shows_core_and_requested_tuat_flows(self):
        from unittest.mock import patch

        from nicegui import Client, ui
        from nicegui.page import page

        import web.components.drawer as drawer_comp

        client = Client(page("/studio"), request=None)
        self.addCleanup(client.delete)
        with (
            patch.object(drawer_comp, "get_channel_refresh_alerts", return_value={}),
            patch.object(drawer_comp, "get_audio_recovery_runtime_status", return_value={"active": False, "enabled": True, "monitor_running": False}),
            patch.object(drawer_comp, "create_update_control"),
            patch.object(drawer_comp.ui, "timer"),
            client,
        ):
            drawer_comp.create_drawer()
        labels = {
            el.text for el in client.elements.values()
            if isinstance(el, ui.label) and el.text
        }
        for required in (
            "Tài khoản & kênh",
            "Auto Pipeline (All-in-One)",
            "Xóa & thêm audio",
            "Thêm audio flow",
            "Xóa Back flow",
        ):
            self.assertIn(required, labels)
        for hidden in (
            "Xóa audio",
            "Thêm audio",
            "Ghép & đổi tiêu đề",
            "SEO, thumbnail & lên lịch",
            "Xóa - Back",
        ):
            self.assertNotIn(hidden, labels)


if __name__ == "__main__":
    unittest.main()
