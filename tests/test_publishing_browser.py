"""Exercise browser save acknowledgements with synthetic DOM/network events."""
import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from selenium import webdriver
from selenium.common.exceptions import ElementClickInterceptedException, ElementNotInteractableException, TimeoutException, WebDriverException
from selenium.webdriver.chrome.service import Service

from src.publishing_browser import ChatGPTImageBrowser, PublishingBrowserError, StudioThumbnailBrowser, YouTubeReferenceBrowser, loaded_search_results, search_result_duration, wait_for
from src.task_runtime import TaskStopped

VIDEO = "Abc123_-XYZ"
CHANNEL = "UC" + "a" * 22


def immediate_wait(callback, **_kwargs):
    result = callback()
    if not result:
        raise PublishingBrowserError("not confirmed")
    return result


def event(method, **params):
    return {"message": json.dumps({"message": {"method": method, "params": params}})}


def source(identifier, seconds=60):
    return {"video_id": identifier, "url": "https://www.youtube.com/watch?v=" + identifier,
            "title": "Title " + identifier, "description": "Exact description\nSecond line", "duration_seconds": seconds,
            "thumbnail": f"https://i.ytimg.com/vi/{identifier}/hqdefault.jpg"}


def result(identifier, duration=None):
    renderer = {"videoId": identifier}
    if duration is not None:
        renderer["lengthSeconds"] = duration
    return {"videoRenderer": renderer}


class ReferencePriorityTests(unittest.TestCase):
    def setUp(self):
        self.browser = YouTubeReferenceBrowser()
        self.driver = Mock()
        self.driver.execute_script.return_value = {"contents": [result(VIDEO, 90), result("Def123_-XYZ", 60)]}
        self.patches = [patch.object(self.browser, "_browser", return_value=self.driver),
                        patch("src.publishing_browser.wait_for", side_effect=immediate_wait)]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def test_filename_id_bypasses_search_and_duration_filter(self):
        with patch.object(self.browser, "_read_reference", return_value=source("ZoHtnOPSE80", 900)) as read:
            found = self.browser.find("Different song", source_title="เพลงไทย [ZoHtnOPSE80].mp4", duration_seconds=60)
        self.assertEqual(found["selection"], "id")
        self.assertEqual(found["video_id"], "ZoHtnOPSE80")
        read.assert_called_once_with("ZoHtnOPSE80", "Different song")
        self.driver.get.assert_not_called()

    def test_explicit_id_outranks_general_search_exclusions(self):
        with patch.object(self.browser, "_read_reference", return_value=source("ZoHtnOPSE80")):
            found = self.browser.find("Song [ZoHtnOPSE80]", duration_seconds=60, exclude_ids=["ZoHtnOPSE80"])
        self.assertEqual(found["selection"], "id")
        self.driver.get.assert_not_called()

    def test_original_title_id_outranks_id_in_search_query(self):
        with patch.object(self.browser, "_read_reference", return_value=source("ZoHtnOPSE80")) as read:
            self.browser.find("Song [Def123_-XYZ]", source_title="Original [ZoHtnOPSE80]", duration_seconds=60)
        read.assert_called_once_with("ZoHtnOPSE80", "Song")

    def test_unavailable_filename_id_falls_back_to_duration_match(self):
        def read(identifier, _query):
            if identifier == "ZoHtnOPSE80":
                raise PublishingBrowserError("unavailable")
            return source(identifier)

        with patch.object(self.browser, "_read_reference", side_effect=read):
            found = self.browser.find("Song [ZoHtnOPSE80].mp4", duration_seconds=60)
        self.assertEqual(found["video_id"], "Def123_-XYZ")
        self.assertEqual(found["selection"], "duration")
        self.driver.get.assert_called_once_with("https://www.youtube.com/results?search_query=Song")

    def test_later_duration_match_outranks_first_result(self):
        with patch.object(self.browser, "_read_reference", return_value=source("Def123_-XYZ", 60)) as read:
            found = self.browser.find("Song", duration_seconds=60)
        self.assertEqual(found["video_id"], "Def123_-XYZ")
        self.assertEqual(found["selection"], "duration")
        self.assertEqual(found["duration_delta_seconds"], 0)
        read.assert_called_once_with("Def123_-XYZ", "Song")

    def test_smallest_delta_wins_with_search_order_breaking_ties(self):
        self.driver.execute_script.return_value = {"contents": [result(VIDEO, 61.5), result("Def123_-XYZ", 60), result("Ghi123_-XYZ", 60)]}
        with patch.object(self.browser, "_read_reference", side_effect=lambda identifier, query: source(identifier, 60)):
            found = self.browser.find("Song", duration_seconds=60)
        self.assertEqual(found["video_id"], "Def123_-XYZ")

    def test_strict_two_second_boundary_with_fractional_target(self):
        for duration, method in ((58, "first"), (58.001, "duration"), (61.999, "duration"), (62, "first")):
            with self.subTest(duration=duration):
                self.driver.execute_script.return_value = {"contents": [result(VIDEO, 90), result("Def123_-XYZ", duration)]}
                with patch.object(self.browser, "_read_reference", side_effect=lambda identifier, query: source(identifier, duration if identifier == "Def123_-XYZ" else 90)):
                    found = self.browser.find("Song", duration_seconds=60)
                self.assertEqual(found["selection"], method)

    def test_missing_target_duration_falls_back_to_first(self):
        for duration in (None, 0, -1, float("nan"), float("inf")):
            with self.subTest(duration=duration), patch.object(self.browser, "_read_reference", return_value=source(VIDEO, 90)) as read:
                found = self.browser.find("Song", duration_seconds=duration)
                self.assertEqual(found["selection"], "first")
                read.assert_called_once_with(VIDEO, "Song")

    def test_search_duration_is_verified_against_selected_video(self):
        self.driver.execute_script.return_value = {"contents": [result(VIDEO, 60), result("Def123_-XYZ", 61)]}
        with patch.object(self.browser, "_read_reference", side_effect=lambda identifier, query: source(identifier, 500 if identifier == VIDEO else 61)):
            found = self.browser.find("Song", duration_seconds=60)
        self.assertEqual(found["video_id"], "Def123_-XYZ")
        self.assertEqual(found["duration_delta_seconds"], 1)

    def test_missing_badge_uses_video_details_before_falling_back(self):
        self.driver.execute_script.return_value = {"contents": [result(VIDEO, 90), result("Def123_-XYZ")]}
        with patch.object(self.browser, "_read_reference", return_value=source("Def123_-XYZ", 60)):
            found = self.browser.find("Song", duration_seconds=60)
        self.assertEqual(found["video_id"], "Def123_-XYZ")
        self.assertEqual(found["selection"], "duration")

    def test_unreadable_match_falls_back_to_first_search_result(self):
        def read(identifier, query):
            if identifier == "Def123_-XYZ":
                raise PublishingBrowserError("unavailable")
            return source(identifier, 90)

        with patch.object(self.browser, "_read_reference", side_effect=read):
            found = self.browser.find("Song", duration_seconds=60)
        self.assertEqual(found["video_id"], VIDEO)
        self.assertEqual(found["selection"], "first")

    def test_excluded_search_result_is_not_used_for_duration_or_fallback(self):
        with patch.object(self.browser, "_read_reference", return_value=source(VIDEO, 90)) as read:
            found = self.browser.find("Song", duration_seconds=60, exclude_ids=["Def123_-XYZ"])
        self.assertEqual(found["video_id"], VIDEO)
        self.assertEqual(found["selection"], "first")
        read.assert_called_once_with(VIDEO, "Song")

    def test_no_readable_first_result_raises_instead_of_choosing_random_video(self):
        with patch.object(self.browser, "_read_reference", side_effect=PublishingBrowserError("unavailable")), self.assertRaises(PublishingBrowserError):
            self.browser.find("Song", duration_seconds=60)

    def test_stop_is_not_swallowed_by_fallback(self):
        with patch.object(self.browser, "_read_reference", side_effect=TaskStopped), self.assertRaises(TaskStopped):
            self.browser.find("Song [ZoHtnOPSE80]", duration_seconds=60)
        self.driver.get.assert_not_called()

    def test_read_reference_preserves_exact_metadata_and_duration(self):
        data = {"videoId": VIDEO, "title": "เพลงไทย 🎵", "shortDescription": "Line 1\n\nLine 3", "lengthSeconds": "123",
                "thumbnail": {"thumbnails": [{"url": "small", "width": 320}, {"url": "large", "width": 1280}]}}
        self.driver.execute_script.return_value = {"videoDetails": data}
        found = self.browser._read_reference(VIDEO, "Song")
        self.assertEqual(found["title"], data["title"])
        self.assertEqual(found["description"], data["shortDescription"])
        self.assertEqual(found["thumbnail"], "large")
        self.assertEqual(found["duration_seconds"], 123)
        self.driver.get.assert_called_once_with("https://www.youtube.com/watch?v=" + VIDEO)

    def test_partial_initial_data_is_polled_until_video_results_are_ready(self):
        self.driver.execute_script.side_effect = [{"responseContext": {}}, {"candidates": [], "empty": False},
                                                  {"contents": [result(VIDEO, 90), result("Def123_-XYZ", 60)]}]
        with patch("src.publishing_browser.wait_for", side_effect=wait_for), \
                patch("src.publishing_browser.wait_interruptibly") as pause, \
                patch.object(self.browser, "_read_reference", return_value=source("Def123_-XYZ", 60)):
            found = self.browser.find("0805939256", duration_seconds=60)
        self.assertEqual(found["selection"], "duration")
        self.assertEqual(found["video_id"], "Def123_-XYZ")
        pause.assert_called_once_with(0.5)

    def test_rendered_search_rows_work_when_initial_data_has_no_video_renderers(self):
        self.driver.execute_script.side_effect = [{"responseContext": {}},
                                                  {"candidates": [{"videoId": VIDEO, "lengthText": {"simpleText": "1:00"}}]}]
        with patch.object(self.browser, "_read_reference", return_value=source(VIDEO, 60)):
            found = self.browser.find("0805939256", duration_seconds=60)
        self.assertEqual(found["selection"], "duration")
        self.assertEqual(found["video_id"], VIDEO)

    def test_loading_search_does_not_count_as_empty_results(self):
        self.driver.execute_script.side_effect = [{"responseContext": {}}, {"candidates": [], "empty": False}]
        self.assertIsNone(loaded_search_results(self.driver))

    def test_explicit_empty_search_and_consent_are_reported_separately(self):
        self.driver.execute_script.side_effect = [{}, {"candidates": [], "empty": True}]
        with self.assertRaisesRegex(PublishingBrowserError, "Kết quả YouTube không có"):
            self.browser.find("0805939256")
        self.driver.execute_script.side_effect = [{}, {"candidates": [], "blocked": True}]
        with self.assertRaisesRegex(PublishingBrowserError, "đồng ý cookie hoặc xác minh"):
            self.browser.find("0805939256")

    def test_wrong_video_details_and_unavailable_player_are_rejected(self):
        for player in ({"videoDetails": {"videoId": "Def123_-XYZ"}}, {"playabilityStatus": {"status": "ERROR"}}):
            self.driver.execute_script.return_value = player
            with self.subTest(player=player), self.assertRaises(PublishingBrowserError):
                self.browser._read_reference(VIDEO, "Song")

    def test_duration_badges_support_hours_minutes_and_runs(self):
        for renderer, expected in (({"lengthText": {"simpleText": "1:02:03"}}, 3723),
                                   ({"lengthText": {"runs": [{"text": "12:34"}]}}, 754),
                                   ({"lengthSeconds": "61.234"}, 61.234), ({"lengthText": {"simpleText": "LIVE"}}, None),
                                   ({"lengthText": {"simpleText": "01:99"}}, None), ({}, None)):
            self.assertEqual(search_result_duration(renderer), expected)

    def test_lockup_view_model_video_results_extract_id_and_duration_while_skipping_playlists(self):
        self.driver.execute_script.return_value = {
            "contents": [
                {
                    "lockupViewModel": {
                        "contentId": "PL1234567890",
                        "contentType": "LOCKUP_CONTENT_TYPE_PLAYLIST",
                        "contentImage": {
                            "collectionThumbnailViewModel": {
                                "primaryThumbnail": {"thumbnailViewModel": {}}
                            }
                        },
                    }
                },
                {
                    "lockupViewModel": {
                        "contentId": VIDEO,
                        "contentType": "LOCKUP_CONTENT_TYPE_VIDEO",
                        "contentImage": {
                            "thumbnailViewModel": {
                                "overlays": [
                                    {
                                        "thumbnailBottomOverlayViewModel": {
                                            "badges": [
                                                {"thumbnailBadgeViewModel": {"text": "1:01:56"}}
                                            ]
                                        }
                                    }
                                ]
                            }
                        },
                    }
                },
                {
                    "lockupViewModel": {
                        "contentId": "",
                        "contentType": "LOCKUP_CONTENT_TYPE_VIDEO",
                        "rendererContext": {
                            "commandContext": {
                                "onTap": {
                                    "innertubeCommand": {
                                        "watchEndpoint": {"videoId": "Def123_-XYZ"}
                                    }
                                }
                            }
                        },
                        "contentImage": {
                            "thumbnailViewModel": {
                                "overlays": [
                                    {
                                        "thumbnailOverlayBadgeViewModel": {
                                            "thumbnailBadges": [
                                                {"thumbnailBadgeViewModel": {"text": "1:00"}}
                                            ]
                                        }
                                    }
                                ]
                            }
                        },
                    }
                },
            ]
        }
        with patch.object(self.browser, "_read_reference", return_value=source("Def123_-XYZ", 60)) as read:
            found = self.browser.find("Song", duration_seconds=60)
        self.assertEqual(found["video_id"], "Def123_-XYZ")
        self.assertEqual(found["selection"], "duration")
        read.assert_called_once_with("Def123_-XYZ", "Song")

    def test_search_navigation_timeout_still_reads_loaded_results_and_encodes_slash(self):
        self.driver.get.side_effect = TimeoutException("timed out loading subresources")
        self.driver.execute_script.return_value = {"contents": [result(VIDEO, 60)]}
        with patch.object(self.browser, "_read_reference", return_value=source(VIDEO, 60)):
            found = self.browser.find("AC/DC", duration_seconds=60)
        self.assertEqual(found["video_id"], VIDEO)
        self.driver.get.assert_called_once_with("https://www.youtube.com/results?search_query=AC%2FDC")

    def test_blocked_preferred_id_in_first_search_result_skips_to_next_readable(self):
        self.driver.execute_script.return_value = {
            "contents": [result("ZoHtnOPSE80", 90), result("Def123_-XYZ", 95)]
        }

        def read(identifier, _query):
            if identifier == "ZoHtnOPSE80":
                raise PublishingBrowserError("Video ZoHtnOPSE80 không khả dụng (LOGIN_REQUIRED: Video riêng tư).")
            return source(identifier, 95)

        with patch.object(self.browser, "_read_reference", side_effect=read) as read_mock:
            found = self.browser.find("Song [ZoHtnOPSE80].mp3", duration_seconds=60)
        self.assertEqual(found["video_id"], "Def123_-XYZ")
        self.assertEqual(found["selection"], "first")
        self.assertIn("#2", found["selection_label"])
        self.assertEqual([c.args[0] for c in read_mock.call_args_list], ["ZoHtnOPSE80", "Def123_-XYZ"])

    def test_unreadable_first_search_result_falls_back_to_next_readable(self):
        self.driver.execute_script.return_value = {
            "contents": [result(VIDEO, 90), result("Def123_-XYZ", 120)]
        }

        def read(identifier, _query):
            if identifier == VIDEO:
                raise PublishingBrowserError("Video unavailable")
            return source(identifier, 120)

        with patch.object(self.browser, "_read_reference", side_effect=read):
            found = self.browser.find("Song", duration_seconds=60)
        self.assertEqual(found["video_id"], "Def123_-XYZ")
        self.assertEqual(found["selection"], "first")

    def test_fallback_caps_at_five_candidates_and_reports_last_error(self):
        self.driver.execute_script.return_value = {
            "contents": [result(f"Vid{i:08d}", 90) for i in range(7)]
        }
        with patch.object(self.browser, "_read_reference", side_effect=PublishingBrowserError("Video blocked")) as read_mock, \
                self.assertRaisesRegex(PublishingBrowserError, "Video blocked"):
            self.browser.find("Song", duration_seconds=60)
        self.assertEqual(read_mock.call_count, 5)

    def test_read_reference_falls_back_to_http_on_bot_check_and_webdriver_error_only(self):
        self.driver.execute_script.side_effect = [
            {"playabilityStatus": {"status": "LOGIN_REQUIRED", "reason": "Sign in to confirm you're not a bot"}},
            "https://www.youtube.com/watch?v=" + VIDEO,
        ]
        with patch.object(self.browser, "_read_reference_http", return_value=source(VIDEO, 123)) as http_mock:
            found = self.browser._read_reference(VIDEO, "Song")
        self.assertEqual(found["video_id"], VIDEO)
        self.assertTrue(self.browser._prefer_http_watch)
        http_mock.assert_called_once_with(VIDEO, "Song")

        browser2 = YouTubeReferenceBrowser()
        dead_driver = Mock()
        dead_driver.get.side_effect = WebDriverException("disconnected")
        with patch.object(browser2, "_browser", return_value=dead_driver), \
                patch.object(browser2, "close") as close_mock, \
                patch.object(browser2, "_read_reference_http", return_value=source(VIDEO, 123)) as http_mock2:
            found2 = browser2._read_reference(VIDEO, "Song")
        self.assertEqual(found2["video_id"], VIDEO)
        self.assertTrue(browser2._prefer_http_watch)
        close_mock.assert_called_once()
        http_mock2.assert_called_once_with(VIDEO, "Song")

        browser3 = YouTubeReferenceBrowser()
        driver3 = Mock()
        driver3.execute_script.side_effect = [
            {"playabilityStatus": {"status": "LOGIN_REQUIRED", "reason": "Video riêng tư"}},
            "https://www.youtube.com/watch?v=" + VIDEO,
        ]
        with patch.object(browser3, "_browser", return_value=driver3), \
                patch("src.publishing_browser.wait_for", side_effect=immediate_wait), \
                patch.object(browser3, "_read_reference_http") as http_mock3, \
                self.assertRaisesRegex(PublishingBrowserError, "Video riêng tư"):
            browser3._read_reference(VIDEO, "Song")
        http_mock3.assert_not_called()

    def test_read_reference_http_extracts_json_with_semicolon_brace_in_description(self):
        payload = {
            "videoDetails": {
                "videoId": VIDEO,
                "title": "Song Title",
                "shortDescription": "Line }; tricky\nEnd",
                "lengthSeconds": "90",
                "thumbnail": {"thumbnails": [{"url": "https://i.ytimg.com/vi/abc/hqdefault.jpg", "width": 480}]},
            }
        }
        html = f"<html><script>var ytInitialPlayerResponse = {json.dumps(payload)};</script></html>"
        fake_response = SimpleNamespace(status_code=200, text=html)
        with patch("requests.get", return_value=fake_response) as get_mock:
            found = self.browser._read_reference_http(VIDEO, "Song")
        self.assertEqual(found["description"], "Line }; tricky\nEnd")
        self.assertEqual(found["duration_seconds"], 90)
        get_mock.assert_called_once()

    def test_dead_driver_during_search_recreates_driver_once(self):
        dead_driver = Mock()
        dead_driver.get.side_effect = WebDriverException("chrome not reachable")
        fresh_driver = Mock()
        fresh_driver.execute_script.return_value = {"contents": [result(VIDEO, 60)]}
        browser = YouTubeReferenceBrowser()
        with patch.object(browser, "_browser", side_effect=[dead_driver, fresh_driver]), \
                patch.object(browser, "close") as close_mock, \
                patch("src.publishing_browser.wait_for", side_effect=immediate_wait), \
                patch.object(browser, "_read_reference", return_value=source(VIDEO, 60)):
            found = browser.find("Song", duration_seconds=60)
        self.assertEqual(found["video_id"], VIDEO)
        close_mock.assert_called_once()
        fresh_driver.get.assert_called_once()


@unittest.skipUnless(os.environ.get("TV_PUBLISHING_BROWSER_TESTS") == "1", "opt-in localhost Chrome test")
class SearchDomIntegrationTests(unittest.TestCase):
    def test_dom_lockup_results_background_promo_and_consent_detection(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        lockup_html = f"""<!doctype html><html><body>
        <ytd-search>
          <yt-lockup-view-model>
            <yt-collection-thumbnail-view-model></yt-collection-thumbnail-view-model>
            <a href="https://example.com/watch?v=PL123456789&list=PLabc">Playlist</a>
          </yt-lockup-view-model>
          <yt-lockup-view-model>
            <a href="/watch?v={VIDEO}">
              <yt-thumbnail-badge-view-model><span class="badge-shape-wiz__text">1:01:56</span></yt-thumbnail-badge-view-model>
            </a>
          </yt-lockup-view-model>
          <ytd-video-renderer>
            <a id="video-title" href="/watch?v=Def123_-XYZ">Song 2</a>
            <ytd-thumbnail-overlay-time-status-renderer>1:00</ytd-thumbnail-overlay-time-status-renderer>
          </ytd-video-renderer>
        </ytd-search></body></html>"""
        empty_html = """<!doctype html><html><body>
        <ytd-search><ytd-background-promo-renderer>No results found</ytd-background-promo-renderer></ytd-search>
        </body></html>"""
        consent_html = """<!doctype html><html><body>
        <ytd-search></ytd-search>
        <ytd-consent-bump-v2-lightbox style="display:block;width:200px;height:200px;">Consent</ytd-consent-bump-v2-lightbox>
        </body></html>"""
        pages = {"/lockup": lockup_html, "/empty": empty_html, "/consent": consent_html}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = pages.get(self.path, "").encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        options = webdriver.ChromeOptions()
        options.add_argument("--headless=new")
        driver = webdriver.Chrome(service=Service(os.environ["CHROMEDRIVER"]), options=options)
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            driver.get(base + "/lockup")
            res = loaded_search_results(driver)
            self.assertEqual(
                res,
                {
                    "candidates": [
                        {"videoId": VIDEO, "lengthText": {"simpleText": "1:01:56"}},
                        {"videoId": "Def123_-XYZ", "lengthText": {"simpleText": "1:00"}},
                    ]
                },
            )

            driver.get(base + "/empty")
            self.assertEqual(loaded_search_results(driver), {"candidates": []})

            driver.get(base + "/consent")
            with self.assertRaisesRegex(PublishingBrowserError, "đồng ý cookie hoặc xác minh"):
                loaded_search_results(driver)
        finally:
            driver.quit()
            server.shutdown()
            server.server_close()
            worker.join(5)


class StudioControlTests(unittest.TestCase):
    def test_done_and_save_activate_native_button_inside_custom_wrapper(self):
        for selector in (".done-button", "#save"):
            with self.subTest(selector=selector):
                scope, wrapper, native = Mock(), Mock(), Mock()
                wrapper.tag_name = "ytcp-button"
                wrapper.find_elements.return_value = [native]
                wrapper.get_attribute.return_value = "false"
                native.is_displayed.return_value = True
                native.is_enabled.return_value = True
                native.get_attribute.side_effect = lambda key:"false" if key=="aria-disabled" else None
                scope.find_elements.return_value = [wrapper]
                self.assertIs(StudioThumbnailBrowser._button_control(scope, selector), native)

    def test_disabled_native_save_does_not_fall_back_to_enabled_wrapper(self):
        driver, wrapper, native = Mock(), Mock(), Mock()
        wrapper.tag_name = "ytcp-button"
        wrapper.find_elements.return_value = [native]
        wrapper.is_enabled.return_value = True
        native.is_displayed.return_value = True
        native.is_enabled.return_value = False
        driver.find_elements.return_value = [wrapper]
        self.assertIsNone(StudioThumbnailBrowser._save_button(driver))

    def test_mounted_playlist_wrapper_with_hidden_controls_is_closed(self):
        dialog, wrapper, native, option = Mock(), Mock(), Mock(), Mock()
        dialog.is_displayed.return_value = True
        wrapper.tag_name = "ytcp-button"
        wrapper.is_displayed.return_value = True
        wrapper.find_elements.return_value = [native]
        native.is_displayed.return_value = False
        option.is_displayed.return_value = False
        dialog.find_elements.side_effect = lambda by, selector:[wrapper] if selector==".done-button" else [option]
        self.assertFalse(StudioThumbnailBrowser._playlist_is_open(dialog))
        native.is_displayed.return_value = True
        self.assertTrue(StudioThumbnailBrowser._playlist_is_open(dialog))

    def test_blocked_click_reports_reason_without_exposing_webdriver_exception_text(self):
        driver, button = Mock(), Mock()
        button.is_displayed.return_value = True
        button.is_enabled.return_value = True
        button.get_attribute.return_value = None
        button.click.side_effect = ElementClickInterceptedException("secret-cookie")
        with patch("src.publishing_browser.wait_interruptibly"), \
                patch("src.publishing_browser.time.monotonic", side_effect=[0, 0, 31]), \
                self.assertRaises(PublishingBrowserError) as raised:
            StudioThumbnailBrowser._click_control(driver, lambda:button, message="Chưa tick được playlist.")
        self.assertIn("vùng bấm bị phần tử khác che", str(raised.exception))
        self.assertNotIn("secret-cookie", str(raised.exception))

    def test_playlist_selection_clicks_component_and_reads_inner_state(self):
        browser, driver, option, role = StudioThumbnailBrowser(), Mock(), Mock(), Mock()
        state = {"checked": "false"}
        option.is_displayed.return_value = True
        option.is_enabled.return_value = True
        option.get_attribute.return_value = None
        option.find_elements.return_value = [role]
        role.get_attribute.side_effect = lambda key:state["checked"] if key=="aria-checked" else "false"
        option.click.side_effect = lambda:state.update(checked="true")
        with patch.object(browser, "_playlist_option", return_value=option):
            browser._select_playlist(driver, "PL-first")
        option.click.assert_called_once()
        role.click.assert_not_called()
        self.assertEqual(state["checked"], "true")

    def test_playlist_role_disabled_state_is_checked_even_when_host_is_enabled(self):
        browser, option, role = StudioThumbnailBrowser(), Mock(), Mock()
        option.find_elements.return_value = [role]
        role.get_attribute.side_effect = lambda key:"true" if key=="aria-disabled" else "false"
        with patch.object(browser, "_playlist_option", return_value=option), self.assertRaisesRegex(PublishingBrowserError,"đang bị khóa"):
            browser._select_playlist(Mock(), "PL-first")
        option.click.assert_not_called()

    def test_already_selected_playlist_component_is_not_clicked_again(self):
        browser, option, role = StudioThumbnailBrowser(), Mock(), Mock()
        option.is_displayed.return_value = True
        option.find_elements.return_value = [role]
        role.get_attribute.side_effect = lambda key:"true" if key=="aria-checked" else "false"
        with patch.object(browser, "_playlist_option", return_value=option):
            browser._select_playlist(Mock(), "PL-first")
        option.click.assert_not_called()
        role.click.assert_not_called()

    def test_obscured_control_is_relocated_before_retrying_native_click(self):
        driver, old, current = Mock(), Mock(), Mock()
        for node in (old, current):
            node.is_displayed.return_value = True
            node.is_enabled.return_value = True
            node.get_attribute.return_value = None
        old.click.side_effect = ElementClickInterceptedException("dialog closing")
        current.click.side_effect = [ElementNotInteractableException("rendering"), None]
        locate = Mock(side_effect=[old, current, current])
        with patch("src.publishing_browser.wait_interruptibly"):
            StudioThumbnailBrowser._click_control(driver, locate, message="not ready")
        self.assertEqual(locate.call_count, 3)
        old.click.assert_called_once()
        self.assertEqual(current.click.call_count, 2)

    def test_checked_playlist_is_not_toggled_off_when_relocated(self):
        driver, checked = Mock(), Mock()
        checked.is_displayed.return_value = True
        checked.get_attribute.return_value = "true"
        StudioThumbnailBrowser._click_control(driver, lambda:checked, selected=lambda node:node.get_attribute("aria-checked")=="true", message="not ready")
        checked.click.assert_not_called()

    def test_uncertain_driver_failure_is_not_retried_as_another_save(self):
        driver, button = Mock(), Mock()
        button.is_displayed.return_value = True
        button.is_enabled.return_value = True
        button.get_attribute.return_value = None
        button.click.side_effect = WebDriverException("connection lost after command")
        with self.assertRaises(WebDriverException):
            StudioThumbnailBrowser._click_control(driver, lambda:button, message="not ready")
        button.click.assert_called_once()


class ThumbnailSaveTests(unittest.TestCase):
    def setup_browser(self, *, status=200, body=None, identifier=VIDEO, has_thumbnail=True):
        driver, button, upload = Mock(), Mock(), Mock()
        state = {"saved": False}
        driver.current_url = f"https://studio.youtube.com/video/{VIDEO}/edit?hl=en"
        button.is_displayed.return_value = True
        button.tag_name = "button"
        button.is_enabled.side_effect = lambda: not state["saved"]
        button.get_attribute.return_value = None
        request = {"encryptedVideoId": identifier}
        if has_thumbnail:
            request["thumbnail"] = {"thumbnailSource": "custom"}
        events = [event("Network.requestWillBeSent", requestId="save-1", request={
                       "url": "https://studio.youtube.com/youtubei/v1/video_manager/metadata_update?alt=json", "postData": json.dumps(request)}),
                  event("Network.responseReceived", requestId="save-1", response={"status": status}),
                  event("Network.loadingFinished", requestId="save-1")]
        driver.get_log.side_effect = [[], [], events]

        def response(*_args):
            state["saved"] = True
            return {"body": json.dumps({} if body is None else body)}

        driver.execute_cdp_cmd.side_effect = response
        driver.verify_saved = lambda: state["saved"]

        def find(_by, selector):
            if selector == "ytcp-video-metadata-editor":
                return [Mock()]
            if selector == "#save":
                return [button]
            if "input[type=file]" in selector:
                return [upload]
            return []

        driver.find_elements.side_effect = find
        return driver, upload

    def upload(self, driver):
        channel = SimpleNamespace(id=CHANNEL, cookies=[])
        with tempfile.TemporaryDirectory() as folder, patch("src.publishing_browser._new_driver", return_value=driver), \
                patch("src.publishing_browser.get_channels_info", return_value=channel), \
                patch("src.publishing_browser.inject_cookies_via_cdp"), \
                patch("src.publishing_browser.wait_for", side_effect=immediate_wait):
            path = Path(folder) / "thumbnail.jpg"
            path.write_bytes(b"fake-image")
            StudioThumbnailBrowser(verify_saved=driver.verify_saved).upload(CHANNEL, VIDEO, path)

    def test_thumbnail_success_requires_own_metadata_request_and_response(self):
        driver, upload = self.setup_browser()
        self.upload(driver)
        upload.send_keys.assert_called_once()
        driver.execute_cdp_cmd.assert_called_once_with("Network.getResponseBody", {"requestId": "save-1"})
        driver.quit.assert_called_once()

    def test_rejected_response_or_api_error_does_not_count_as_saved(self):
        for status, body in ((403, None), (200, {"error": {"code": 403}}), (200, {"success": False})):
            with self.subTest(status=status, body=body):
                driver, _ = self.setup_browser(status=status, body=body)
                with self.assertRaises(PublishingBrowserError):
                    self.upload(driver)
                driver.quit.assert_called_once()

    def test_unrelated_video_and_non_thumbnail_save_are_not_accepted(self):
        for kwargs in ({"identifier": "Def123_-XYZ"}, {"has_thumbnail": False}):
            with self.subTest(kwargs=kwargs):
                driver, _ = self.setup_browser(**kwargs)
                with self.assertRaises(PublishingBrowserError):
                    self.upload(driver)
                driver.execute_cdp_cmd.assert_not_called()

    def test_readback_confirms_save_when_network_event_is_missing(self):
        driver, _ = self.setup_browser()
        driver.get_log.side_effect = [[], [], []]
        driver.verify_saved = Mock(side_effect=[False, True])
        self.upload(driver)
        driver.execute_cdp_cmd.assert_not_called()

    def test_success_acknowledgement_without_saved_image_does_not_confirm(self):
        driver, _ = self.setup_browser()
        driver.verify_saved = lambda: False
        with self.assertRaises(PublishingBrowserError):
            self.upload(driver)

    def test_already_saved_image_is_not_uploaded_twice(self):
        driver, upload = self.setup_browser()
        driver.verify_saved = lambda: True
        self.upload(driver)
        upload.send_keys.assert_not_called()
        driver.get.assert_not_called()

    def test_auto_saved_thumbnail_does_not_require_an_enabled_save_button(self):
        driver, _ = self.setup_browser()
        driver.verify_saved = Mock(side_effect=[False, True])
        driver.get_log.side_effect = [[], []]
        old_find = driver.find_elements.side_effect
        def find(by, selector):
            if selector == "#save":
                return []
            return old_find(by, selector)
        driver.find_elements.side_effect = find
        self.upload(driver)


class ChatGPTResumeTests(unittest.TestCase):
    def test_modern_gallery_downloads_with_hidden_composer_and_no_assistant_article(self):
        driver, image, hidden_stop = Mock(), Mock(), Mock()
        driver.window_handles = ["chatgpt-window"]
        driver.title = "Thumbnail conversation"
        driver.current_url = "https://chatgpt.com/c/abc-123"
        image.is_displayed.return_value = True
        image.get_attribute.return_value = "blob:https://chatgpt.com/generated-image"
        hidden_stop.is_displayed.return_value = False
        def find(_by, selector):
            if "generated-image-preview" in selector:
                return [image]
            if "stop-button" in selector:
                return [hidden_stop]
            return []
        driver.find_elements.side_effect = find
        driver.execute_script.return_value = True
        driver.execute_async_script.return_value = {"data": "data:image/png;base64," + base64.b64encode(b"generated-bytes").decode()}
        browser = ChatGPTImageBrowser()
        browser.driver = driver
        self.addCleanup(browser.close)
        progress = Mock()
        with tempfile.TemporaryDirectory() as folder, patch("src.publishing_browser.wait_for", side_effect=immediate_wait):
            output = Path(folder) / "generated.png"
            browser.generate("unused.jpg", "draw", {}, output, conversation_url=driver.current_url, on_progress=progress)
            self.assertEqual(output.read_bytes(), b"generated-bytes")
        driver.get.assert_not_called()
        self.assertTrue(any("đang tải ảnh" in call.args[0] for call in progress.call_args_list))
        self.assertFalse(any("execCommand" in call.args[0] for call in driver.execute_script.call_args_list))

    def test_existing_conversation_downloads_image_without_new_prompt(self):
        driver, message, image, editor = Mock(), Mock(), Mock(), Mock()
        editor.is_displayed.return_value = True
        image.get_attribute.return_value = "blob:https://chatgpt.com/generated-image"
        message.find_elements.return_value = [image]
        message.text = "Image created"

        def find(_by, selector):
            if selector == "#prompt-textarea":
                return [editor]
            if selector == "article[data-turn='assistant']":
                return [message]
            return []

        driver.find_elements.side_effect = find
        driver.execute_script.return_value = True
        driver.execute_async_script.return_value = {"data": "data:image/png;base64," + base64.b64encode(b"generated-bytes").decode()}
        browser = ChatGPTImageBrowser("session=secret")
        browser.driver = driver
        browser._cookies_pending = False
        with tempfile.TemporaryDirectory() as folder, patch("src.publishing_browser.wait_for", side_effect=immediate_wait), \
                patch.object(browser, "ensure_ready", return_value=driver):
            result = Path(folder) / "generated.png"
            browser.generate("reference.jpg", "draw thumbnail", {"title": "Song", "description": "Desc"}, result,
                             conversation_url="https://chatgpt.com/c/abc-123")
            self.assertEqual(result.read_bytes(), b"generated-bytes")
        driver.get.assert_called_once_with("https://chatgpt.com/c/abc-123")
        # The only script is the natural-size image check, never prompt insertion.
        self.assertEqual(driver.execute_script.call_count, 2)


if __name__ == "__main__":
    unittest.main()
