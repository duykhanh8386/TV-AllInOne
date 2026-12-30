from __future__ import annotations

import tempfile
import unittest
from http.cookiejar import DefaultCookiePolicy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from src.module.upload_video_module import UploadVideoModule


def _fake_channel(channel_id: str = "UC123", cookie: str = "SID=old") -> SimpleNamespace:
    return SimpleNamespace(
        id=channel_id,
        role="CREATOR_CHANNEL_ROLE_TYPE_OWNER",
        delegated_session_id="delegated-1",
        challenge="challenge-1",
        botguardResponse="bg-1",
        cookies=[{"name": "SAPISID", "value": "sap1", "domain": ".youtube.com"}],
        cookie_string=lambda: cookie,
    )


class VideoUploadResilienceTests(unittest.TestCase):
    def test_uses_larger_chunks_and_extended_timeout(self):
        module = UploadVideoModule()
        response = Mock(status_code=200, headers={"X-Goog-Upload-Status": "final"})

        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "video.mp4"
            video.write_bytes(b"x" * (module._CHUNK_TARGET + 1))

            with patch(
                "src.module.upload_video_module.post_with_stop",
                side_effect=[response, response],
            ) as post:
                module._upload_bytes(
                    "https://upload.example/session",
                    "cookie",
                    "video.mp4",
                    str(video),
                    granularity=1,
                )

        self.assertEqual(module._CHUNK_TARGET, 16 * 1024 * 1024)
        self.assertEqual(post.call_count, 2)
        self.assertTrue(
            all(call.kwargs["timeout"] == (30, 300) for call in post.call_args_list)
        )

    def test_timeout_queries_offset_and_uses_exponential_backoff(self):
        module = UploadVideoModule()
        response = Mock(status_code=200, headers={"X-Goog-Upload-Status": "final"})

        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "video.mp4"
            video.write_bytes(b"content")

            with (
                patch(
                    "src.module.upload_video_module.post_with_stop",
                    side_effect=[TimeoutError("write timed out"), response],
                ) as post,
                patch.object(module, "_query_offset", return_value=0) as query,
                patch("src.module.upload_video_module.wait_interruptibly") as wait,
            ):
                module._upload_bytes(
                    "https://upload.example/session",
                    "cookie",
                    "video.mp4",
                    str(video),
                    granularity=1,
                )

        self.assertEqual(post.call_count, 2)
        self.assertTrue(
            all(call.kwargs["timeout"] == (30, 300) for call in post.call_args_list)
        )
        query.assert_called_once()
        wait.assert_called_once_with(2)

    def test_make_session_disables_cookie_storage(self):
        session = UploadVideoModule._make_session()
        try:
            policy = session.cookies.get_policy()
            self.assertIsInstance(policy, DefaultCookiePolicy)
            self.assertEqual(policy.allowed_domains(), ())
        finally:
            session.close()

    def test_upload_reuses_single_session_and_closes_it_on_success(self):
        module = UploadVideoModule()
        channel = _fake_channel(cookie="SID=abc")
        fake_session = Mock(spec=requests.Session)
        start_resp = Mock(
            status_code=200,
            headers={
                "X-Goog-Upload-Status": "active",
                "X-Goog-Upload-URL": "https://upload.example/session",
                "X-Goog-Upload-Header-Scotty-Resource-Id": "scotty-1",
                "X-Goog-Upload-Chunk-Granularity": "1",
            },
        )
        chunk_resp = Mock(status_code=200, headers={"X-Goog-Upload-Status": "final"})

        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "video.mp4"
            video.write_bytes(b"x" * (module._CHUNK_TARGET + 10))
            with (
                patch("src.module.upload_video_module.get_channels_info", return_value=channel),
                patch.object(module, "_make_session", return_value=fake_session),
                patch(
                    "src.module.upload_video_module.post_with_stop",
                    side_effect=[start_resp, chunk_resp, chunk_resp],
                ) as post,
            ):
                result = module.upload("UC123", str(video))

        self.assertEqual(result["scotty_resource_id"], "scotty-1")
        self.assertEqual(post.call_count, 3)
        self.assertTrue(all(call.kwargs["session"] is fake_session for call in post.call_args_list))
        fake_session.close.assert_called_once()

    def test_upload_closes_session_even_when_start_fails(self):
        module = UploadVideoModule()
        channel = _fake_channel()
        fake_session = Mock(spec=requests.Session)

        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "video.mp4"
            video.write_bytes(b"abc")
            with (
                patch("src.module.upload_video_module.get_channels_info", return_value=channel),
                patch.object(module, "_make_session", return_value=fake_session),
                patch.object(module, "_start", side_effect=RuntimeError("boom")),
            ):
                with self.assertRaisesRegex(RuntimeError, "boom"):
                    module.upload("UC123", str(video))

        fake_session.close.assert_called_once()

    def test_start_retries_transient_http_503_and_connection_error(self):
        module = UploadVideoModule()
        err_503 = Mock(status_code=503, headers={})
        ok_resp = Mock(
            status_code=200,
            headers={
                "X-Goog-Upload-Status": "active",
                "X-Goog-Upload-URL": "https://upload.example/session",
                "X-Goog-Upload-Header-Scotty-Resource-Id": "scotty-2",
                "X-Goog-Upload-Chunk-Granularity": "262144",
            },
        )
        with (
            patch(
                "src.module.upload_video_module.post_with_stop",
                side_effect=[requests.ConnectionError("reset"), err_503, ok_resp],
            ) as post,
            patch("src.module.upload_video_module.wait_interruptibly") as wait,
        ):
            upload_url, scotty_id, granularity = module._start(
                "SID=abc", "video.mp4", 100, "fid-1"
            )

        self.assertEqual(upload_url, "https://upload.example/session")
        self.assertEqual(scotty_id, "scotty-2")
        self.assertEqual(granularity, 262144)
        self.assertEqual(post.call_count, 3)
        self.assertEqual(wait.call_count, 2)

    def test_start_reloads_cookies_once_on_http_403(self):
        module = UploadVideoModule()
        resp_403 = Mock(status_code=403, headers={})
        ok_resp = Mock(
            status_code=200,
            headers={
                "X-Goog-Upload-Status": "active",
                "X-Goog-Upload-URL": "https://upload.example/session",
                "X-Goog-Upload-Header-Scotty-Resource-Id": "scotty-3",
                "X-Goog-Upload-Chunk-Granularity": "262144",
            },
        )
        fresh = _fake_channel(cookie="SID=fresh")
        with (
            patch("src.module.upload_video_module.get_channels_info", return_value=fresh),
            patch(
                "src.module.upload_video_module.post_with_stop",
                side_effect=[resp_403, ok_resp],
            ) as post,
        ):
            _, scotty_id, _ = module._start(
                "SID=stale", "video.mp4", 100, "fid-2", channel_id="UC123"
            )

        self.assertEqual(scotty_id, "scotty-3")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[0].kwargs["headers"]["Cookie"], "SID=stale")
        self.assertEqual(post.call_args_list[1].kwargs["headers"]["Cookie"], "SID=fresh")

    def test_chunk_upload_fails_fast_on_http_401_or_403(self):
        module = UploadVideoModule()
        resp_403 = Mock(status_code=403, headers={}, text="forbidden")

        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "video.mp4"
            video.write_bytes(b"content")
            with (
                patch("src.module.upload_video_module.post_with_stop", return_value=resp_403) as post,
                patch.object(module, "_query_offset") as query,
            ):
                with self.assertRaisesRegex(PermissionError, "HTTP 403"):
                    module._upload_bytes(
                        "https://upload.example/session",
                        "cookie",
                        "video.mp4",
                        str(video),
                        granularity=1,
                    )

        post.assert_called_once()
        query.assert_not_called()

    def test_create_video_invalidates_token_and_retries_once_on_http_403(self):
        module = UploadVideoModule()
        channel = _fake_channel(cookie="SID=old")
        fresh_channel = _fake_channel(cookie="SID=new")
        resp_403 = Mock(status_code=403, text='{"error":{"message":"generic forbidden"}}')
        resp_200 = Mock(status_code=200, json=lambda: {"videoId": "vid-123"})

        with (
            patch("src.module.upload_video_module.get_channels_info", side_effect=[channel, fresh_channel]),
            patch.object(module, "_post_studio_with_token_retry", side_effect=[resp_403, resp_200]) as send,
            patch.object(module, "invalidate_session_token_cache") as invalidate,
        ):
            vid = module.create_video("UC123", "scotty-1", "fid-1", "Test Title")

        self.assertEqual(vid, "vid-123")
        self.assertEqual(send.call_count, 2)
        invalidate.assert_called_once_with("UC123", clear_browser_cooldown=False)
        self.assertIs(send.call_args_list[1].args[0], fresh_channel)

    def test_create_video_retries_transient_http_503(self):
        module = UploadVideoModule()
        channel = _fake_channel()
        resp_503 = Mock(status_code=503, text="backend unavailable")
        resp_200 = Mock(status_code=200, json=lambda: {"videoId": "vid-503"})

        with (
            patch("src.module.upload_video_module.get_channels_info", return_value=channel),
            patch.object(module, "_post_studio_with_token_retry", side_effect=[resp_503, resp_200]) as send,
            patch("src.module.upload_video_module.wait_interruptibly") as wait,
        ):
            vid = module.create_video("UC123", "scotty-1", "fid-1", "Test Title")

        self.assertEqual(vid, "vid-503")
        self.assertEqual(send.call_count, 2)
        wait.assert_called_once_with(2)

    def test_flows_cap_upload_concurrency_at_two(self):
        from web.components import add_audio_flow, delete_back_flow

        self.assertEqual(delete_back_flow.MAX_UPLOAD_JOBS, 2)
        self.assertEqual(add_audio_flow.MAX_UPLOAD_JOBS, 2)

    def test_start_renews_via_session_keeper_when_stored_cookies_unchanged(self):
        module = UploadVideoModule()
        resp_403 = Mock(status_code=403, headers={})
        ok_resp = Mock(
            status_code=200,
            headers={
                "X-Goog-Upload-Status": "active",
                "X-Goog-Upload-URL": "https://upload.example/session",
                "X-Goog-Upload-Header-Scotty-Resource-Id": "scotty-rk",
                "X-Goog-Upload-Chunk-Granularity": "262144",
            },
        )
        stale = _fake_channel(cookie="SID=stale")
        renewed = _fake_channel(cookie="SID=renewed")
        with (
            patch("src.module.upload_video_module.get_channels_info", side_effect=[stale, renewed]),
            patch("src.session_keeper.session_keeper.renew_now", return_value=True) as renew_now,
            patch(
                "src.module.upload_video_module.post_with_stop",
                side_effect=[resp_403, ok_resp],
            ) as post,
        ):
            _, scotty_id, _ = module._start(
                "SID=stale", "video.mp4", 100, "fid-rk", channel_id="UC123"
            )

        self.assertEqual(scotty_id, "scotty-rk")
        renew_now.assert_called_once_with("UC123")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[0].kwargs["headers"]["Cookie"], "SID=stale")
        self.assertEqual(post.call_args_list[1].kwargs["headers"]["Cookie"], "SID=renewed")

    def test_validate_session_probes_cached_token_and_refreshes_if_rejected(self):
        module = UploadVideoModule()
        channel = _fake_channel()
        with (
            patch("src.module.upload_video_module.get_channels_info", return_value=channel),
            patch.object(module, "_has_cached_session_token", return_value=True),
            patch.object(module, "_get_session_token", side_effect=["stale-tok", "fresh-tok"]) as get_tok,
            patch.object(module, "_probe_session_token", return_value=False) as probe,
            patch.object(module, "invalidate_session_token_cache") as invalidate,
        ):
            self.assertTrue(module.validate_session("UC123"))

        probe.assert_called_once_with(channel, "stale-tok")
        invalidate.assert_called_once_with(
            "UC123", rejected_token="stale-tok", clear_browser_cooldown=False
        )
        self.assertEqual(get_tok.call_count, 2)


if __name__ == "__main__":
    unittest.main()
