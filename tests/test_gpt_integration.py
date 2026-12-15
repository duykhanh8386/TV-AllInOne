import importlib.util
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from starlette.requests import Request

from src import gpt_service, phoma_image_generator as phoma
from src.publishing_browser import ChatGPTSessionNeedsAction
from src.route_manager import RouterManager
from src.task_runtime import TaskStopped, bind_run_context, create_run_context


ROOT = Path(__file__).resolve().parent.parent


class WorkerTests(unittest.TestCase):
    @unittest.skipUnless(
        shutil.which("node") and (ROOT / "gpt_backend" / "node_modules" / "puppeteer-core").is_dir(),
        "Node.js and GPT dependencies are required",
    )
    def test_account_operations_and_invalid_job(self):
        with tempfile.TemporaryDirectory() as temp:
            env = {**os.environ, "TVA_GPT_DATA_ROOT": temp}
            requests = [
                {"action": "add", "session": "fake-token-for-test", "name": "Test"},
                {"action": "accounts"},
                {"action": "start", "prompt": "", "size": "auto", "model": "gpt-image-2", "images": []},
                {"action": "start_scan", "prompt": "", "model": "gpt-image-2", "images": []},
            ]
            result = subprocess.run(
                ["node", str(ROOT / "gpt_backend" / "worker.js")],
                input="".join(json.dumps(item) + "\n" for item in requests),
                text=True, encoding="utf-8", capture_output=True, env=env, check=True, timeout=30,
            )
            responses = [json.loads(line) for line in result.stdout.splitlines()]
            self.assertEqual(len(responses), 4)
            self.assertEqual(responses[1]["result"][0]["name"], "Test")
            self.assertNotIn("fake-token-for-test", result.stdout)
            self.assertIn("error", responses[2])
            self.assertIn("error", responses[3])

    def test_route_access_is_loopback_only(self):
        def request(host):
            return Request({"type": "http", "method": "GET", "path": "/", "headers": [], "client": (host, 1234)})
        self.assertTrue(RouterManager.is_local_request(request("127.0.0.1")))
        self.assertTrue(RouterManager.is_local_request(request("::1")))
        self.assertFalse(RouterManager.is_local_request(request("192.168.1.10")))
        self.assertFalse(RouterManager.is_local_request(request("invalid")))

    def test_frozen_worker_uses_bundled_node_and_backend(self):
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(sys, "frozen", True, create=True), \
             patch.object(sys, "_MEIPASS", temp, create=True):
            namespace = runpy.run_path(str(ROOT / "src" / "gpt_service.py"))
        self.assertEqual(namespace["_worker_path"], Path(temp) / "gpt_backend" / "worker.js")
        self.assertEqual(namespace["_node"], str(Path(temp) / "tools" / "node" / "node.exe"))

    @unittest.skipUnless(
        importlib.util.find_spec("PyInstaller") and shutil.which("node")
        and (ROOT / "gpt_backend" / "node_modules" / "puppeteer-core").is_dir(),
        "PyInstaller, Node.js and GPT dependencies are required",
    )
    def test_build_spec_includes_backend_and_node(self):
        import PyInstaller.utils.hooks as hooks

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ("ffmpeg.exe", "ffprobe.exe", "chromedriver.exe"):
                (root / name).touch()
            captured = {}

            def analysis(*args, **kwargs):
                captured.update(kwargs)
                return type("AnalysisResult", (), {"pure": [], "scripts": [], "binaries": [], "datas": []})()

            env = {"TVALLINONE_FFMPEG_DIR": temp, "TVALLINONE_CHROMEDRIVER": str(root / "chromedriver.exe")}
            with patch.dict(os.environ, env), \
                 patch.object(hooks, "collect_data_files", return_value=[]), \
                 patch.object(hooks, "collect_dynamic_libs", return_value=[]), \
                 patch.object(hooks, "collect_submodules", return_value=[]), \
                 patch.object(hooks, "copy_metadata", return_value=[]):
                runpy.run_path(str(ROOT / "TV AllInOne.spec"), init_globals={
                    "SPECPATH": str(ROOT), "Analysis": analysis,
                    "PYZ": lambda *args: None, "EXE": lambda *args, **kwargs: None,
                    "COLLECT": lambda *args, **kwargs: None,
                })
            data_destinations = {destination for _, destination in captured["datas"]}
            self.assertTrue({"gpt_backend", "gpt_backend/src", "gpt_backend/node_modules"} <= data_destinations)
            self.assertIn("tools/node", {destination for _, destination in captured["binaries"]})


class PhomaPublishingTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.reference = self.root / "reference.jpg"
        self.reference.write_bytes(b"reference")
        self.job_id = str(uuid.uuid4())
        self.receipt = {"provider": "phoma", "job_id": self.job_id, "video_id": "video1", "title": "Song", "status": "sent"}
        self.generator = phoma.PhomaImageGenerator()

    def generate(self, **kwargs):
        return self.generator.generate(str(self.reference), "prompt", {"title": "Song"},
                                       str(self.root / "thumb.generated"), video_id="video1", **kwargs)

    def test_session_json_is_not_a_cookie_and_errors_do_not_leak_secrets(self):
        self.assertEqual(phoma.parse_access_token('{"accessToken":"secret-token"}'), "secret-token")
        self.assertEqual(phoma.parse_access_token("Bearer secret-token"), "secret-token")
        for text in ('{"user":"secret"}', "Cookie: session=secret", "session=secret", "{secret"):
            with self.assertRaises(ValueError) as caught:
                phoma.parse_access_token(text)
            self.assertNotIn("secret", str(caught.exception))

    def test_new_job_sends_reference_model_and_saves_receipt(self):
        output = self.root / "result.png"
        output.write_bytes(b"image")
        receipts = []
        with patch.object(self.generator, "ensure_ready"), \
             patch.object(gpt_service, "call", side_effect=[{"id": self.job_id}, {"status": "success"}]) as call, \
             patch.object(phoma, "generated_image", return_value=output):
            result = self.generate(model="gpt-6-high", cleanup=True, on_request=receipts.append)
        self.assertEqual(Path(result).read_bytes(), b"image")
        self.assertEqual(call.call_args_list[0].args, ("start",))
        self.assertEqual(call.call_args_list[0].kwargs["size"], "16:9")
        self.assertEqual(call.call_args_list[0].kwargs["model"], "gpt-6-high")
        self.assertTrue(call.call_args_list[0].kwargs["cleanup"])
        self.assertEqual(receipts[0]["job_id"], self.job_id)
        self.assertEqual(receipts[-1]["status"], "success")

    def test_completed_receipt_is_reused_after_worker_restart_without_new_prompt(self):
        directory = self.root / "gpt_runtime" / "app" / "gpt" / "images"
        directory.mkdir(parents=True)
        (directory / (self.job_id + ".webp")).write_bytes(b"image")
        with patch.object(phoma, "get_data_dir", return_value=self.root), \
             patch.object(gpt_service, "call", side_effect=gpt_service.GPTServiceError("missing", "job_missing")) as call:
            result = self.generate(request=self.receipt)
        self.assertTrue(result.endswith(".webp"))
        call.assert_called_once_with("job", id=self.job_id)

    def test_missing_job_does_not_silently_submit_another_prompt(self):
        with patch.object(phoma, "generated_image", return_value=None), \
             patch.object(gpt_service, "call", side_effect=gpt_service.GPTServiceError("missing", "job_missing")) as call:
            with self.assertRaisesRegex(ValueError, "Tạo lại ảnh"):
                self.generate(request=self.receipt)
        call.assert_called_once_with("job", id=self.job_id)

    def test_running_job_does_not_read_an_image_still_being_written(self):
        source = self.root / "result.png"
        source.write_bytes(b"image")
        with patch.object(phoma, "generated_image", return_value=source) as lookup, \
             patch.object(phoma, "wait_interruptibly") as wait, \
             patch.object(gpt_service, "call", side_effect=[
                 {"status": "running", "stage": "downloading"}, {"status": "success"},
             ]):
            self.generate(request=self.receipt)
        wait.assert_called_once_with(2)
        lookup.assert_called_once_with(self.job_id)

    def test_stop_cancels_only_the_receipted_job(self):
        run = create_run_context("phoma-stop-test")
        self.addCleanup(run.cleanup)
        receipts = []

        def wait(_seconds):
            run.request_stop()
            run.checkpoint()

        with bind_run_context(run), patch.object(phoma, "generated_image", return_value=None), \
             patch.object(phoma, "wait_interruptibly", side_effect=wait), \
             patch.object(gpt_service, "call", side_effect=[
                 {"status": "running", "stage": "polling"}, {"status": "cancelled"},
             ]) as call:
            with self.assertRaises(TaskStopped):
                self.generate(request=self.receipt, on_request=receipts.append)
        self.assertEqual(call.call_args_list[-1].args, ("cancel",))
        self.assertEqual(call.call_args_list[-1].kwargs, {"id": self.job_id})
        self.assertEqual(receipts[-1]["status"], "cancelled")

    def test_auth_error_pauses_and_old_or_wrong_receipts_are_rejected(self):
        with patch.object(phoma, "generated_image", return_value=None), \
             patch.object(gpt_service, "call", return_value={"status": "error", "errorCode": "account_auth"}):
            with self.assertRaises(ChatGPTSessionNeedsAction):
                self.generate(request=self.receipt)
        for receipt in (
            {"video_id": "video2", "title": "Song"},
            {"video_id": "video1", "title": "Song", "marker": "old"},
            {"provider": "phoma", "video_id": "video1", "title": "Song", "status": "sent"},
        ):
            with patch.object(gpt_service, "call") as call, self.assertRaises(ValueError):
                self.generate(request=receipt)
            call.assert_not_called()

    def test_rate_limit_pauses_instead_of_submitting_more_videos(self):
        with patch.object(phoma, "generated_image", return_value=None), \
             patch.object(gpt_service, "call", return_value={"status": "error", "errorCode": "rate_limited"}):
            with self.assertRaises(ChatGPTSessionNeedsAction) as caught:
                self.generate(request=self.receipt)
        self.assertEqual(caught.exception.reason, "quota")

    def test_parse_scanned_thumbnail_text_cleans_tracks_dedups_and_preserves_ai_playlist(self):
        fenced = """Here is the JSON result:
```json
{
  "has_thumb_text": true,
  "thumb_title": "  Cứ Đi Rồi Sẽ Đến  ",
  "thumb_subtitle": "PLAYLIST",
  "thumb_songs": [
    "01. Cứ đi rồi sẽ đến",
    "02. Ngày còn đôi mươi",
    "Bên ấy em có ai rồi .09",
    "01. Cứ đi rồi sẽ đến"
  ],
  "generated_songs": ["Should Be Cleared When Thumb Has >= 2 Songs"]
}
```"""
        parsed = phoma.parse_scanned_thumbnail_text(fenced)
        self.assertTrue(parsed["has_thumb_text"])
        self.assertEqual(parsed["thumb_title"], "Cứ Đi Rồi Sẽ Đến")
        self.assertEqual(parsed["thumb_subtitle"], "PLAYLIST")
        self.assertEqual(
            parsed["thumb_songs"],
            ["Cứ đi rồi sẽ đến", "Ngày còn đôi mươi", "Bên ấy em có ai rồi"],
        )
        self.assertEqual(parsed["generated_songs"], [])

        no_thumb_playlist = json.dumps({
            "has_thumb_text": False,
            "thumb_title": "",
            "thumb_subtitle": "",
            "thumb_songs": [],
            "generated_songs": ["1. Ni Plata Ni Nada", "02) Mujer Traidora", "Cajón de Madera", "Ni Plata Ni Nada"],
        })
        parsed2 = phoma.parse_scanned_thumbnail_text(no_thumb_playlist)
        self.assertFalse(parsed2["has_thumb_text"])
        self.assertEqual(parsed2["thumb_songs"], [])
        self.assertEqual(parsed2["generated_songs"], ["Ni Plata Ni Nada", "Mujer Traidora", "Cajón de Madera"])

    def test_scan_thumbnail_text_polls_handles_stop_and_auth_pause(self):
        raw_json = json.dumps({
            "has_thumb_text": True,
            "thumb_title": "Romantic",
            "thumb_subtitle": "Romantic",
            "thumb_songs": [],
            "generated_songs": ["Mast Nazron Se", "Meri Aashiqui"],
        })
        with patch.object(self.generator, "ensure_ready"), \
             patch.object(phoma, "wait_interruptibly") as wait, \
             patch.object(gpt_service, "call", side_effect=[
                 {"id": self.job_id},
                 {"status": "running", "stage": "streaming"},
                 {"status": "success", "textResult": raw_json},
             ]) as call:
            scanned = self.generator.scan_thumbnail_text(
                self.reference,
                song_title="Romantic Hits",
                model="gpt-6",
            )
        self.assertEqual(call.call_args_list[0].args, ("start_scan",))
        self.assertTrue(call.call_args_list[0].kwargs["cleanup"])
        wait.assert_called_once_with(1)
        self.assertEqual(scanned["thumb_title"], "Romantic")
        self.assertEqual(scanned["thumb_subtitle"], "")
        self.assertEqual(scanned["generated_songs"], ["Mast Nazron Se", "Meri Aashiqui"])

        run = create_run_context("phoma-scan-stop")
        self.addCleanup(run.cleanup)
        with bind_run_context(run), \
             patch.object(self.generator, "ensure_ready"), \
             patch.object(phoma, "wait_interruptibly", side_effect=lambda _s: (run.request_stop(), run.checkpoint())), \
             patch.object(gpt_service, "call", side_effect=[
                 {"id": self.job_id},
                 {"status": "running", "stage": "streaming"},
                 {"status": "cancelled"},
             ]) as call:
            with self.assertRaises(TaskStopped):
                self.generator.scan_thumbnail_text(self.reference, song_title="Test")
        self.assertEqual(call.call_args_list[-1].args, ("cancel",))

        with patch.object(self.generator, "ensure_ready"), \
             patch.object(gpt_service, "call", side_effect=[
                 {"id": self.job_id},
                 {"status": "error", "errorCode": "account_auth"},
             ]):
            with self.assertRaises(ChatGPTSessionNeedsAction):
                self.generator.scan_thumbnail_text(self.reference, song_title="Test")

    def test_seo_metadata_prompt_generation_sanitization_and_singer_cutout(self):
        prompt = phoma.build_seo_generation_prompt(
            "Cu Di Roi Se Den [abc12345678].mp3",
            phoma.DEFAULT_SEO_PROMPT,
            reference_title="Ref Title",
            playlist_songs=["Cứ đi rồi sẽ đến", "Tìm em"],
        )
        self.assertIn('"Cu Di Roi Se Den"', prompt)
        self.assertIn("01. Cứ đi rồi sẽ đến", prompt)

        seo_json = json.dumps({
            "title": "New CTR Title <2027> " + ("X" * 120),
            "description": "Hook <fast>\n\n\n\n01. Track 1\n#chill",
        })
        parsed_seo = phoma.parse_generated_seo_metadata(seo_json)
        self.assertNotIn("<", parsed_seo["title"])
        self.assertNotIn(">", parsed_seo["title"])
        self.assertLessEqual(len(parsed_seo["title"].encode("utf-16-le")), 196)
        self.assertNotIn("<", parsed_seo["description"])
        self.assertNotIn("\n\n\n", parsed_seo["description"])

        with patch.object(self.generator, "ensure_ready"), \
             patch.object(gpt_service, "call", side_effect=[
                 {"id": self.job_id},
                 {"status": "success", "textResult": '{"title": "Best SEO Title", "description": "SEO Desc"}'},
             ]) as call:
            res_seo = self.generator.generate_seo_metadata("My Track.mp3")
        self.assertEqual(call.call_args_list[0].args, ("start_scan",))
        self.assertEqual(call.call_args_list[0].kwargs["images"], [])
        self.assertEqual(res_seo, {"title": "Best SEO Title", "description": "SEO Desc"})

        cutout_src = self.root / "cutout_src.png"
        cutout_src.write_bytes(b"\x89PNG\r\n\x1a\nFAKE_CUTOUT")
        with patch.object(self.generator, "ensure_ready"), \
             patch.object(gpt_service, "call", side_effect=[
                 {"id": self.job_id},
                 {"status": "success"},
             ]) as call, \
             patch.object(phoma, "generated_image", return_value=cutout_src):
            out_cut = self.generator.extract_singer_cutout(
                self.reference,
                str(self.root / "dest.singer"),
                model="gpt-6",
                cleanup=True,
            )
        self.assertEqual(call.call_args_list[0].args, ("start",))
        self.assertEqual(call.call_args_list[0].kwargs["size"], "auto")
        self.assertEqual(Path(out_cut).read_bytes(), b"\x89PNG\r\n\x1a\nFAKE_CUTOUT")

    def test_master_prompt_sentinel_resilient_json_and_automatic_parse_retry(self):
        scan_prompt = phoma.build_thumbnail_scan_prompt("Song ABC", "Desc")
        seo_prompt = phoma.build_seo_generation_prompt("Song ABC.mp3")
        for p in (scan_prompt, seo_prompt):
            self.assertIn(phoma.JSON_START_TAG, p)
            self.assertIn(phoma.JSON_END_TAG, p)
            self.assertIn("[SYSTEM MASTER DIRECTIVE", p)

        # 1) Noisy distractor braces outside sentinel tags + unescaped newline + trailing comma inside tags
        noisy_seo = (
            'Here is some {distractor: "ignore me"} prose before the tag.\n'
            f"{phoma.JSON_START_TAG}\n"
            '{"title": "Tuyệt Phẩm Nhạc Trẻ 2027",\n'
            ' "description": "Line 1\nLine 2 #nhactre",}\n'
            f"{phoma.JSON_END_TAG}\n"
            'Hope {this: "helps"}!'
        )
        parsed_seo = phoma.parse_generated_seo_metadata(noisy_seo)
        self.assertEqual(parsed_seo["title"], "Tuyệt Phẩm Nhạc Trẻ 2027")
        self.assertEqual(parsed_seo["description"], "Line 1\nLine 2 #nhactre")

        # 2) Labeled non-JSON fallback (Title/Mô tả labels without braces)
        labeled = (
            "**Tiêu đề SEO**: Tình Ca Bolero Bất Hủ 2027\n"
            "**Mô tả**:\nTuyển tập nhạc trữ tình sâu lắng nhất.\n#bolero #nhactrutinh"
        )
        parsed_labeled = phoma.parse_generated_seo_metadata(labeled)
        self.assertEqual(parsed_labeled["title"], "Tình Ca Bolero Bất Hủ 2027")
        self.assertIn("Tuyển tập nhạc trữ tình sâu lắng nhất.", parsed_labeled["description"])

        # 3) Automatic parse-retry once when attempt 1 returns unparseable text
        retry_valid = f"{phoma.JSON_START_TAG}\n{{\"title\": \"Retry OK\", \"description\": \"Valid Desc\"}}\n{phoma.JSON_END_TAG}"
        job2 = str(uuid.uuid4())
        with patch.object(self.generator, "ensure_ready"), \
             patch.object(gpt_service, "call", side_effect=[
                 {"id": self.job_id},
                 {"status": "success", "textResult": "Xin lỗi, để tôi suy nghĩ một chút nhé..."},
                 {"id": job2},
                 {"status": "success", "textResult": retry_valid},
             ]) as call:
            retried = self.generator.generate_seo_metadata("Retry Song.mp3")
        self.assertEqual(retried, {"title": "Retry OK", "description": "Valid Desc"})
        self.assertIn("CRITICAL RETRY REMINDER", call.call_args_list[2].kwargs["prompt"])


if __name__ == "__main__":
    unittest.main()
