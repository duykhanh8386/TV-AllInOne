from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import src.muse_cookie_engine as mce
import src.utils as app_utils
from src.muse_cookie_engine import (
    DEFAULT_MUSE_PROMPT,
    MuseAccountExhaustedError,
    MuseAccountExpiredError,
    MuseCookieAccount,
    MuseCookieAccountStore,
    MuseCookieError,
    MuseCookieVideoGenerator,
    _build_muse_chrome_options,
    _clean_chrome_profile_locks,
    _create_muse_driver,
    _quit_muse_driver,
    build_muse_image_to_video_prompt,
    check_single_cookie_account,
    classify_muse_check_status,
    extract_email_from_text_or_cookies,
    is_muse_disconnected_text,
    is_muse_quota_exhausted,
    parse_muse_cookies,
    query_fresh_muse_videos,
    upload_muse_image,
)


class MuseCookieEngineTests(unittest.TestCase):
    def test_parse_muse_cookies_supports_json_netscape_and_header(self):
        json_raw = json.dumps([
            {"name": "session", "value": "abc123", "domain": "muse.ai", "path": "/", "secure": True},
            {"name": "other", "value": "xyz", "domain": ".other.com"},
        ])
        parsed_json = parse_muse_cookies(json_raw)
        self.assertEqual(len(parsed_json), 2)
        self.assertEqual(parsed_json[0]["domain"], ".muse.ai")
        self.assertEqual(parsed_json[1]["domain"], ".muse.ai")

        netscape_raw = (
            "# Netscape HTTP Cookie File\n"
            ".muse.ai\tTRUE\t/\tTRUE\t2147483647\t__session\ttok_999\n"
        )
        parsed_ns = parse_muse_cookies(netscape_raw)
        self.assertEqual(len(parsed_ns), 1)
        self.assertEqual(parsed_ns[0]["name"], "__session")
        self.assertEqual(parsed_ns[0]["value"], "tok_999")

        header_raw = "Cookie: sid=s_111; email=user%40example.com"
        parsed_hdr = parse_muse_cookies(header_raw)
        self.assertEqual(
            {c["name"]: c["value"] for c in parsed_hdr},
            {"sid": "s_111", "email": "user%40example.com"},
        )
        self.assertEqual(extract_email_from_text_or_cookies("", parsed_hdr), "user@example.com")

    def test_muse_cookie_store_persistence_and_vls_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = MuseCookieAccountStore(tmp_path / "muse_cookie_accounts.json")
            acc1 = store.import_from_raw(
                '[{"name":"session","value":"tok1"}]',
                default_name="M1",
                default_email="a@test.com",
            )
            self.assertEqual(len(store.all()), 1)
            self.assertEqual(store.get(acc1.account_id).email, "a@test.com")

            vls_file = tmp_path / "vls_muse.json"
            vls_file.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "accounts": [
                            {
                                "account_id": "vls1",
                                "name": "Muse VLS 1",
                                "email": "a@test.com",
                                "cookies": [{"name": "session", "value": "tok1", "domain": ".muse.ai"}],
                            },
                            {
                                "account_id": "vls2",
                                "name": "Muse VLS 2",
                                "email": "b@test.com",
                                "cookies": [{"name": "session", "value": "tok2", "domain": ".muse.ai"}],
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            imported = store.import_from_visual_loop_studio(vls_file)
            self.assertEqual(len(imported), 1)
            self.assertEqual(imported[0].email, "b@test.com")
            self.assertEqual(len(store.all()), 2)

    def test_muse_generator_rotates_accounts_on_quota_and_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = MuseCookieAccountStore(tmp_path / "muse.json")
            acc1 = store.import_from_raw('[{"name":"session","value":"t1"}]', default_name="Acc1", default_email="1@x.com")
            acc2 = store.import_from_raw('[{"name":"session","value":"t2"}]', default_name="Acc2", default_email="2@x.com")
            acc3 = store.import_from_raw('[{"name":"session","value":"t3"}]', default_name="Acc3", default_email="3@x.com")

            calls = []

            class FakeSession:
                def __init__(self, account: MuseCookieAccount):
                    self.account = account

                def generate(self, image_path: Path, output_path: Path, prompt: str, **kwargs):
                    calls.append((self.account.account_id, prompt))
                    if self.account.account_id == acc1.account_id:
                        raise MuseAccountExhaustedError("Hết lượt tạo video")
                    if self.account.account_id == acc2.account_id:
                        raise MuseAccountExpiredError("Đã ngắt kết nối Muse")
                    output_path.parent.mkdir(parents=True, exist_ok=True)
                    output_path.write_bytes(b"fake_mp4_bytes" * 1000)
                    return output_path

                def close(self):
                    pass

            img = tmp_path / "song.png"
            img.write_bytes(b"png")
            out = tmp_path / "out" / "song.mp4"

            gen = MuseCookieVideoGenerator(store, session_factory=FakeSession)
            try:
                res = gen.generate_video(img, out, "")
                self.assertEqual(res, out)
                self.assertTrue(out.is_file())
                self.assertEqual(
                    calls,
                    [
                        (acc1.account_id, DEFAULT_MUSE_PROMPT),
                        (acc2.account_id, DEFAULT_MUSE_PROMPT),
                        (acc3.account_id, DEFAULT_MUSE_PROMPT),
                    ],
                )
                self.assertEqual(store.get(acc1.account_id).status, "quota")
                self.assertEqual(store.get(acc2.account_id).status, "expired")
                self.assertEqual(store.get(acc3.account_id).status, "active")
                self.assertEqual(store.get(acc3.account_id).tasks_completed, 1)
            finally:
                gen.close()

    def test_muse_generator_raises_when_all_accounts_exhausted(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = MuseCookieAccountStore(tmp_path / "muse.json")
            store.import_from_raw('[{"name":"session","value":"t1"}]', default_name="Acc1", default_email="1@x.com")

            class ExhaustedSession:
                def __init__(self, account):
                    self.account = account

                def generate(self, *args, **kwargs):
                    raise MuseAccountExhaustedError("Usage limit reached")

                def close(self):
                    pass

            img = tmp_path / "song.png"
            img.write_bytes(b"png")
            gen = MuseCookieVideoGenerator(store, session_factory=ExhaustedSession)
            with self.assertRaises(MuseAccountExhaustedError):
                gen.generate_video(img, tmp_path / "song.mp4", "prompt")

    def test_query_fresh_muse_videos_filters_seen_and_presubmit(self):
        class FakeDriver:
            def execute_script(self, script, seq, seen):
                return [
                    {"id": "1", "src": "https://cdn.muse.ai/old.mp4"},
                    {"id": "2", "src": "https://cdn.muse.ai/new.mp4"},
                ]

        fresh = query_fresh_muse_videos(
            FakeDriver(),
            seq=1,
            seen_srcs={"https://cdn.muse.ai/old.mp4"},
            seen_ids={"99"},
        )
        self.assertEqual(fresh, [{"id": "2", "src": "https://cdn.muse.ai/new.mp4"}])
        self.assertTrue(is_muse_quota_exhausted("You've reached your limit. Upgrade to continue"))
        self.assertTrue(is_muse_disconnected_text("Đã ngắt kết nối Muse"))

    def test_build_muse_chrome_options_matches_visual_loop_studio(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            profile = tmp_path / "prof"
            dl = tmp_path / "dl"

            opts_headless = _build_muse_chrome_options(profile, dl, headless=True)
            args = opts_headless.arguments
            self.assertIn(f"--user-data-dir={profile.resolve()}", args)
            self.assertIn("--remote-debugging-port=0", args)
            self.assertIn("--no-sandbox", args)
            self.assertIn("--disable-dev-shm-usage", args)
            self.assertIn("--disable-session-crashed-bubble", args)
            self.assertIn("--force-renderer-accessibility", args)
            self.assertIn(
                "--disable-features=SignInProfileCreation,ChromeSignInBubble,ProfilePicker,IdentityConsistency",
                args,
            )
            self.assertIn("--disable-signin-promo", args)
            self.assertIn("--headless=new", args)
            self.assertEqual(opts_headless.page_load_strategy, "eager")
            prefs = opts_headless.experimental_options["prefs"]
            self.assertFalse(prefs["signin.allowed"])
            self.assertEqual(prefs["download.default_directory"], str(dl.resolve()))

            opts_visible = _build_muse_chrome_options(profile, headless=False)
            self.assertIn("--start-maximized", opts_visible.arguments)
            self.assertNotIn("--headless=new", opts_visible.arguments)

            opts_offscreen = _build_muse_chrome_options(profile, headless=False, offscreen_fallback=True)
            self.assertNotIn("--headless=new", opts_offscreen.arguments)
            self.assertIn("--window-position=-32000,-32000", opts_offscreen.arguments)

    def test_clean_chrome_profile_locks_removes_lock_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "p"
            (profile / "Default").mkdir(parents=True, exist_ok=True)
            lock_names = [
                profile / "SingletonLock",
                profile / "SingletonCookie",
                profile / "SingletonSocket",
                profile / "DevToolsActivePort",
                profile / "lockfile",
                profile / "Default" / "LOCK",
            ]
            for f in lock_names:
                f.write_text("locked", encoding="utf-8")
            keep_file = profile / "Default" / "Preferences"
            keep_file.write_text("{}", encoding="utf-8")

            _clean_chrome_profile_locks(profile)
            for f in lock_names:
                self.assertFalse(f.exists())
            self.assertTrue(keep_file.exists())

    def test_create_muse_driver_uses_selenium_manager_and_recovers_from_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "muse_profile"
            calls = []

            class FakeDriver:
                def __init__(self):
                    self.quit_called = False

                def set_page_load_timeout(self, _t):
                    pass

                def execute_cdp_cmd(self, _cmd, _params):
                    pass

                def quit(self):
                    self.quit_called = True

            def fake_chrome(*args, **kwargs):
                opts = kwargs["options"]
                calls.append(("service" in kwargs, list(opts.arguments)))
                if len(calls) < 3:
                    raise RuntimeError(
                        "session not created: Chrome failed to start: crashed. "
                        "(session not created: DevToolsActivePort file doesn't exist)"
                    )
                return FakeDriver()

            with (
                patch.object(mce.webdriver, "Chrome", side_effect=fake_chrome),
                patch.object(mce, "_bundled_chromedriver", side_effect=AssertionError("should not check bundled")),
                patch.object(mce, "register_driver", side_effect=lambda d: d),
                patch.object(mce, "unregister_driver") as mock_unreg,
            ):
                drv = _create_muse_driver(profile, headless=True)
                self.assertEqual(len(calls), 3)
                # Always uses Selenium Manager (no service kwarg) first
                self.assertFalse(any(has_svc for has_svc, _ in calls))
                # Attempt 1 & 2 used headless=new; Attempt 3 fell back to offscreen visible Chrome
                self.assertIn("--headless=new", calls[0][1])
                self.assertIn("--headless=new", calls[1][1])
                self.assertNotIn("--headless=new", calls[2][1])
                self.assertIn("--window-position=-32000,-32000", calls[2][1])

                temp_dir = getattr(drv, "_muse_temp_profile_dir", None)
                self.assertIsNotNone(temp_dir)
                self.assertTrue(Path(temp_dir).is_dir())
                _quit_muse_driver(drv)
                self.assertTrue(drv.quit_called)
                mock_unreg.assert_called_once_with(drv)
                self.assertFalse(Path(temp_dir).exists())

    def test_create_muse_driver_fallback_skips_mismatched_and_uses_matching_bundled(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "p"
            bundled = Path(tmp) / "chromedriver.exe"
            bundled.write_bytes(b"exe")
            wdm_exe = Path(tmp) / "wdm_chromedriver.exe"
            wdm_exe.write_bytes(b"exe")

            seen_services = []

            class FakeDriver:
                def set_page_load_timeout(self, _t):
                    pass

                def execute_cdp_cmd(self, _cmd, _params):
                    pass

            # 1) Mismatched bundled driver (159 vs Chrome 158) is skipped -> wdm
            seen_services.clear()

            def fake_chrome_mismatch(*args, **kwargs):
                svc = kwargs.get("service")
                seen_services.append(getattr(svc, "path", None) if svc else None)
                if svc is None:
                    raise RuntimeError("selenium manager offline")
                return FakeDriver()

            with (
                patch.object(mce.webdriver, "Chrome", side_effect=fake_chrome_mismatch),
                patch.object(mce, "_bundled_chromedriver", return_value=bundled),
                patch.object(mce, "_chrome_major_version", return_value=158),
                patch.object(mce, "_driver_major_version", return_value=159),
                patch.object(mce.ChromeDriverManager, "install", return_value=str(wdm_exe)),
                patch.object(mce, "register_driver", side_effect=lambda d: d),
            ):
                _create_muse_driver(profile, headless=True)
                self.assertEqual(seen_services, [None, str(wdm_exe)])

            # 2) Matching bundled driver (158 == 158) is used on Selenium Manager failure
            seen_services.clear()
            with (
                patch.object(mce.webdriver, "Chrome", side_effect=fake_chrome_mismatch),
                patch.object(mce, "_bundled_chromedriver", return_value=bundled),
                patch.object(mce, "_chrome_major_version", return_value=158),
                patch.object(mce, "_driver_major_version", return_value=158),
                patch.object(mce, "register_driver", side_effect=lambda d: d),
            ):
                _create_muse_driver(profile, headless=True)
                self.assertEqual(seen_services, [None, str(bundled)])

    def test_check_single_cookie_account_parity_and_email_extraction(self):
        class FakeElem:
            def __init__(self, visible=True):
                self._visible = visible

            def is_displayed(self):
                return self._visible

        class FakeCheckDriver:
            def __init__(self, *, page_source, body_text, has_selector=True, js_email=""):
                self.current_url = "https://muse.ai/"
                self.page_source = page_source
                self._body_text = body_text
                self._has_selector = has_selector
                self._js_email = js_email
                self.quit_called = False

            def get(self, _url):
                pass

            def delete_all_cookies(self):
                pass

            def add_cookie(self, _c):
                pass

            def refresh(self):
                pass

            def find_elements(self, _by, _sel):
                return [FakeElem(True)] if self._has_selector else []

            def execute_script(self, script, *_args):
                if "document.body.innerText" in script:
                    return self._body_text
                if "__MUSE_USER__" in script:
                    return self._js_email
                return ""

            def quit(self):
                self.quit_called = True

        acc = MuseCookieAccount(
            account_id="a1",
            name="Muse 1",
            email="",
            cookies=[{"name": "session", "value": "tok", "domain": ".muse.ai"}],
        )

        # Case 1: Active with selector + JS email extraction + quota banner does NOT fail check
        ok, email, msg = check_single_cookie_account(
            acc,
            driver_factory=lambda _p: FakeCheckDriver(
                page_source="<html><body>workspace</body></html>",
                body_text="You've reached your limit. Upgrade to continue",
                has_selector=True,
                js_email="MuseUser@Gmail.com",
            ),
        )
        self.assertTrue(ok)
        self.assertEqual(email, "museuser@gmail.com")
        self.assertEqual(msg, "Đang hoạt động")

        # Case 2: Active via workspace/dashboard fallback even without matching selector
        with patch.object(mce.time, "monotonic", side_effect=[0.0, 0.0, 9.0, 9.0]):
            ok2, email2, msg2 = check_single_cookie_account(
                acc,
                driver_factory=lambda _p: FakeCheckDriver(
                    page_source="<html><body>My Workspace</body></html>",
                    body_text="Workspace ready",
                    has_selector=False,
                    js_email="ws@example.com",
                ),
            )
            self.assertTrue(ok2)
            self.assertEqual(email2, "ws@example.com")
            self.assertEqual(msg2, "Đang hoạt động")

        # Case 3: Suspended rejected with Lỗi prefix
        ok3, _, msg3 = check_single_cookie_account(
            acc,
            driver_factory=lambda _p: FakeCheckDriver(
                page_source="<html><body>workspace</body></html>",
                body_text="Your account suspended",
                has_selector=True,
            ),
        )
        self.assertFalse(ok3)
        self.assertIn("Tài khoản bị khóa", msg3)

        # Case 4: Disconnected rejected with Lỗi prefix
        ok4, _, msg4 = check_single_cookie_account(
            acc,
            driver_factory=lambda _p: FakeCheckDriver(
                page_source="<html><body>workspace</body></html>",
                body_text="Đã ngắt kết nối Muse",
                has_selector=True,
            ),
        )
        self.assertFalse(ok4)
        self.assertIn("Đã ngắt kết nối Muse", msg4)

    def test_status_classification_and_transient_error_retry_eligibility(self):
        self.assertEqual(classify_muse_check_status(True, "Đang hoạt động"), "active")
        self.assertEqual(classify_muse_check_status(False, "Tài khoản đã hết lượt"), "quota")
        self.assertEqual(classify_muse_check_status(False, "Lỗi: Tài khoản bị khóa / chặn"), "error")
        self.assertEqual(classify_muse_check_status(False, "Lỗi kiểm tra: DevToolsActivePort"), "error")
        self.assertEqual(classify_muse_check_status(False, "Hết hạn hoặc chưa đăng nhập"), "expired")

        with tempfile.TemporaryDirectory() as tmp:
            store = MuseCookieAccountStore(Path(tmp) / "muse.json")
            a_transient = store.import_from_raw('[{"name":"s","value":"1"}]', default_name="T1", default_email="t1@x.com")
            store.update_status(a_transient.account_id, "error", "Lỗi kiểm tra: Chrome failed to start")

            a_suspended = store.import_from_raw('[{"name":"s","value":"2"}]', default_name="S1", default_email="s1@x.com")
            store.update_status(a_suspended.account_id, "error", "Lỗi: Tài khoản bị khóa / chặn")

            a_expired = store.import_from_raw('[{"name":"s","value":"3"}]', default_name="E1", default_email="e1@x.com")
            store.update_status(a_expired.account_id, "expired", "Hết hạn")

            a_active = store.import_from_raw('[{"name":"s","value":"4"}]', default_name="A1", default_email="a1@x.com")
            store.update_status(a_active.account_id, "active", "Đang hoạt động")

            gen = MuseCookieVideoGenerator(store)
            candidates = gen._candidate_accounts()
            self.assertEqual([a.name for a in candidates], ["A1", "T1"])

    def test_all_in_one_ui_replaced_muse_with_local_video_and_effects(self):
        ui_text = Path("web/components/all_in_one.py").read_text(encoding="utf-8")
        self.assertNotIn("muse_cookie_input", ui_text)
        self.assertNotIn("muse_headless", ui_text)
        self.assertNotIn("overlay_song_list", ui_text)
        self.assertNotIn("text_layout_mode", ui_text)
        self.assertIn("source_video_folder", ui_text)
        self.assertIn("effect_folders", ui_text)
        self.assertIn("overlay_text", ui_text)

    def test_create_driver_skips_mismatched_bundled_and_prefers_selenium_manager(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundled = Path(tmp) / "chromedriver.exe"
            bundled.write_bytes(b"exe")
            calls = []

            class FakeDriver:
                pass

            def fake_chrome(*args, **kwargs):
                svc = kwargs.get("service")
                calls.append(getattr(svc, "path", None) if svc else None)
                return FakeDriver()

            with (
                patch.object(app_utils.webdriver, "Chrome", side_effect=fake_chrome),
                patch.object(app_utils, "_bundled_chromedriver", return_value=bundled),
                patch.object(app_utils, "_chrome_major_version", return_value=158),
                patch.object(app_utils, "_driver_major_version", return_value=159),
                patch.object(app_utils, "register_driver", side_effect=lambda d: d),
            ):
                app_utils.create_driver()
                self.assertEqual(calls, [None])

    def test_build_muse_image_to_video_prompt_wraps_style_and_preserves_explicit_commands(self):
        self.assertEqual(build_muse_image_to_video_prompt(""), DEFAULT_MUSE_PROMPT)
        style_only = "Cinematic, photorealistic, slow smooth camera movement."
        wrapped = build_muse_image_to_video_prompt(style_only)
        self.assertTrue(wrapped.startswith("Tạo 1 video"))
        self.assertIn("ảnh đã đính kèm", wrapped)
        self.assertIn(style_only, wrapped)

        explicit = "Animate this image with gentle water ripples"
        self.assertEqual(build_muse_image_to_video_prompt(explicit), explicit)

    def test_upload_muse_image_stages_ascii_path_cleans_up_and_verifies_preview(self):
        with tempfile.TemporaryDirectory() as tmp:
            emoji_img = Path(tmp) / "ANDRÉS FRANCO 🔥 2027.png"
            emoji_img.write_bytes(b"\x89PNG\r\n\x1a\nfakepngdata")

            sent_paths = []
            temp_dirs_seen = []

            class FakeField:
                def send_keys(self, path_str):
                    sent_paths.append(path_str)
                    temp_dirs_seen.append(Path(path_str).parent)
                    self.assert_exists = Path(path_str).is_file()

            fake_field = FakeField()
            snapshots = [
                {"fingerprints": ["baseline"], "uploading": False},
                {"fingerprints": ["baseline", "img:blob:preview1|"], "uploading": False},
            ]

            with (
                patch.object(mce, "_find_composer_file_inputs", return_value=[fake_field]),
                patch.object(mce, "_composer_attachment_snapshot", side_effect=snapshots),
                patch.object(mce.time, "sleep"),
            ):
                ok = upload_muse_image(object(), emoji_img)

            self.assertTrue(ok)
            self.assertEqual(len(sent_paths), 1)
            staged = Path(sent_paths[0])
            self.assertEqual(staged.name, "muse_ref_input.png")
            self.assertNotIn("🔥", sent_paths[0])
            self.assertTrue(fake_field.assert_exists)
            self.assertFalse(temp_dirs_seen[0].exists())

    def test_upload_muse_image_escalates_tier2_tier3_and_raises_without_preview(self):
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "thumb.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\nfakepngdata")

            class FakeField:
                def __init__(self):
                    self.calls = []

                def send_keys(self, value):
                    self.calls.append(value)

            # Tier 1 fails to produce preview -> Tier 2 succeeds after uploading finishes
            f1 = FakeField()
            f2 = FakeField()
            wait_results = [False, True]
            with (
                patch.object(mce, "_find_composer_file_inputs", return_value=[f1]),
                patch.object(mce, "_click_composer_attach_and_capture_input", return_value=[f2]),
                patch.object(mce, "_composer_attachment_snapshot", return_value={"fingerprints": [], "uploading": False}),
                patch.object(mce, "_wait_for_muse_attachment", side_effect=wait_results) as mock_wait,
            ):
                self.assertTrue(upload_muse_image(object(), img))
            self.assertEqual(len(f1.calls), 1)
            self.assertEqual(len(f2.calls), 1)
            self.assertEqual(mock_wait.call_count, 2)

            # Tier 1 & 2 find no input -> Tier 3 paste succeeds
            with (
                patch.object(mce, "_find_composer_file_inputs", return_value=[]),
                patch.object(mce, "_click_composer_attach_and_capture_input", return_value=[]),
                patch.object(mce, "_composer_attachment_snapshot", return_value={"fingerprints": [], "uploading": False}),
                patch.object(mce, "_inject_image_via_datatransfer", side_effect=lambda drv, p, mode: mode == "paste") as mock_inject,
                patch.object(mce, "_wait_for_muse_attachment", return_value=True),
            ):
                self.assertTrue(upload_muse_image(object(), img))
            mock_inject.assert_called_once()

            # When all tiers fail to show preview -> raises MuseCookieError (never silently sends text-only)
            with (
                patch.object(mce, "_find_composer_file_inputs", return_value=[FakeField()]),
                patch.object(mce, "_click_composer_attach_and_capture_input", return_value=[]),
                patch.object(mce, "_composer_attachment_snapshot", return_value={"fingerprints": [], "uploading": False}),
                patch.object(mce, "_inject_image_via_datatransfer", return_value=True),
                patch.object(mce, "_wait_for_muse_attachment", return_value=False),
                self.assertRaisesRegex(MuseCookieError, "không thấy preview ảnh"),
            ):
                upload_muse_image(object(), img)


if __name__ == "__main__":
    unittest.main()
