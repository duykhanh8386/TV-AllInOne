import hashlib
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.channel_validation import validate_reloaded_channel_session
from src.module.base import IModule, YouTubeRequestError, validate_channel_session_token
from src.task_runtime import TaskStopped
from src.youtube_auth import (
    MissingSapisidCookieError,
    generate_sapisidhash,
    studio_authorization_header,
)


SAPISID_COOKIES = [{"name": "SAPISID", "value": "cookie-secret"}]


class YouTubeAuthorizationTests(unittest.TestCase):
    def test_hash_is_generated_from_cookie_and_current_timestamp(self):
        expected = hashlib.sha1(
            b"123 cookie-secret https://studio.youtube.com"
        ).hexdigest()

        self.assertEqual(
            generate_sapisidhash(SAPISID_COOKIES, timestamp=123),
            f"123_{expected}",
        )

    def test_authorization_header_is_fresh_instead_of_using_stored_hash(self):
        with patch("src.youtube_auth.time.time", side_effect=[100, 101]):
            first = studio_authorization_header(SAPISID_COOKIES)
            second = studio_authorization_header(SAPISID_COOKIES)

        self.assertTrue(first.startswith("SAPISIDHASH 100_"))
        self.assertTrue(second.startswith("SAPISIDHASH 101_"))
        self.assertNotEqual(first, second)

    def test_missing_sapisid_cookie_requires_a_real_reload(self):
        with self.assertRaises(MissingSapisidCookieError):
            studio_authorization_header([{"name": "SID", "value": "value"}])


class ChannelSessionValidationTests(unittest.TestCase):
    def _channel(self):
        return SimpleNamespace(
            id="channel-a",
            name="Channel A",
            role="CREATOR_CHANNEL_ROLE_TYPE_OWNER",
            delegated_session_id="delegated",
            challenge="challenge",
            botguardResponse="botguard",
            sapisidhash="old-stored-hash",
            cookies=SAPISID_COOKIES,
            cookie_string=lambda: "SAPISID=cookie-secret",
        )

    def test_real_validation_discards_a_cached_session_token(self):
        channel = self._channel()
        cache_key = IModule._session_token_cache_key(channel)
        with IModule._SESSION_TOKEN_CACHE_LOCK:
            IModule._SESSION_TOKEN_CACHE[cache_key] = (
                "cached-token",
                time.monotonic(),
            )
        try:
            with (
                patch("src.module.base.get_channels_info", return_value=channel),
                patch.object(
                    IModule,
                    "_fetch_session_token_uncached",
                    return_value="new-token",
                ) as fetch,
            ):
                self.assertTrue(validate_channel_session_token("channel-a"))
            fetch.assert_called_once()
        finally:
            with IModule._SESSION_TOKEN_CACHE_LOCK:
                IModule._SESSION_TOKEN_CACHE.pop(cache_key, None)

    def test_failed_validation_keeps_a_red_channel_specific_alert(self):
        with (
            patch(
                "src.channel_validation.validate_channel_session_token",
                side_effect=RuntimeError("token=secret rejected"),
            ),
            patch(
                "src.channel_validation.mark_channel_refresh_required",
                return_value=True,
            ) as mark,
        ):
            result = validate_reloaded_channel_session(
                "channel-a", "Channel A"
            )

        self.assertFalse(result.successful)
        mark.assert_called_once()
        self.assertEqual(mark.call_args.args[:2][0], "channel-a")
        self.assertEqual(mark.call_args.kwargs["channel_name"], "Channel A")
        self.assertTrue(mark.call_args.kwargs["validation_failed"])

    def test_successful_validation_does_not_create_an_alert(self):
        with (
            patch(
                "src.channel_validation.validate_channel_session_token",
                return_value=True,
            ),
            patch(
                "src.channel_validation.mark_channel_refresh_required"
            ) as mark,
        ):
            result = validate_reloaded_channel_session(
                "channel-a", "Channel A"
            )

        self.assertTrue(result.successful)
        mark.assert_not_called()


class StudioSessionRefreshTests(unittest.TestCase):
    def setUp(self):
        self.channel_id = "session-refresh-test"
        self.addCleanup(IModule.invalidate_session_token_cache, self.channel_id)
        self.module = IModule()
        self.old = self.channel("old")
        self.fresh = self.channel("fresh")

    def channel(self, version):
        return SimpleNamespace(
            id=self.channel_id, role="CREATOR_CHANNEL_ROLE_TYPE_MANAGER",
            delegated_session_id=f"delegate-{version}", challenge=f"challenge-{version}",
            botguardResponse=f"guard-{version}",
            cookies=[{"name": "SAPISID", "value": f"cookie-{version}"}],
            cookie_string=lambda: f"SAPISID=cookie-{version}",
            studio_context={
                "client": {"clientName": 62, "clientVersion": f"browser-{version}", "userAgent": "browser-agent"},
                "user": {"onBehalfOfUser": f"delegate-{version}", "serializedDelegationContext": "browser-delegation",
                         "delegationContext": {"externalChannelId": self.channel_id, "roleType": {"channelRoleType": "CREATOR_CHANNEL_ROLE_TYPE_MANAGER"}}},
                "request": {"eats": "browser-eats", "sessionInfo": {"token": "stale"}, "reauthRequestInfo": {"encodedReauthProofToken": "stale"}},
            },
        )

    def response(self, status, body):
        return SimpleNamespace(status_code=status, json=lambda: body)

    def test_reauth_http400_refreshes_all_session_data_and_retries_once(self):
        responses = [
            self.response(200, {"ctx": "old-attestation"}),
            self.response(400, {"error": {"message": "invalid argument"}}),
            self.response(200, {"ctx": "fresh-attestation"}),
            self.response(200, {"encodedReauthProofToken": "fresh-proof", "sessionRiskCtx": "fresh-risk"}),
            self.response(200, {"sessionToken": "new-session-token"}),
        ]
        with (
            patch("src.module.base.post_with_stop", side_effect=responses) as post,
            patch("src.channel_refresh.refresh_challenge_and_botguard") as refresh,
            patch("src.module.base.get_channels_info", return_value=self.fresh),
        ):
            self.assertEqual(self.module._get_session_token(self.old), "new-session-token")
        refresh.assert_called_once_with(self.channel_id)
        self.assertEqual(post.call_count, 5)
        fresh_attestation = post.call_args_list[2].kwargs
        self.assertEqual(fresh_attestation["json"]["challenge"], "challenge-fresh")
        self.assertEqual(fresh_attestation["headers"]["cookie"], "SAPISID=cookie-fresh")
        self.assertEqual(fresh_attestation["headers"]["user-agent"], "browser-agent")
        self.assertEqual(fresh_attestation["json"]["context"]["client"]["clientVersion"], "browser-fresh")
        self.assertEqual(post.call_args_list[3].kwargs["json"]["ivctx"], "fresh-attestation")
        final_context = post.call_args_list[4].kwargs["json"]["context"]
        expected_user = dict(self.fresh.studio_context["user"])
        expected_user.pop("onBehalfOfUser")
        self.assertEqual(final_context["user"], expected_user)
        self.assertEqual(final_context["request"]["reauthRequestInfo"], {"encodedReauthProofToken": "fresh-proof"})
        self.assertNotIn("sessionInfo", final_context["request"])
        self.assertEqual(self.fresh.studio_context["request"]["sessionInfo"], {"token": "stale"})

    def test_persistent_http400_does_not_keep_reopening_the_browser(self):
        responses = [
            self.response(200, {"ctx": "first"}), self.response(400, {}),
            self.response(200, {"ctx": "second"}), self.response(400, {}),
        ]
        with (
            patch("src.module.base.post_with_stop", side_effect=responses) as post,
            patch("src.channel_refresh.refresh_challenge_and_botguard") as refresh,
            patch("src.module.base.get_channels_info", return_value=self.fresh),
        ):
            with self.assertRaises(YouTubeRequestError) as raised:
                self.module._get_session_token(self.old)
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(post.call_count, 4)
        refresh.assert_called_once()

    def test_permission_rate_limit_and_server_errors_are_not_retried_as_bad_context(self):
        for status in (401, 403, 429, 500):
            with self.subTest(status=status), patch(
                "src.module.base.post_with_stop",
                side_effect=[self.response(200, {"ctx": "attestation"}), self.response(status, {})],
            ) as post, patch("src.channel_refresh.refresh_challenge_and_botguard") as refresh:
                with self.assertRaises(YouTubeRequestError) as raised:
                    self.module._get_session_token(self.old)
                self.assertEqual(raised.exception.status_code, status)
                self.assertEqual(post.call_count, 2)
                refresh.assert_not_called()

    def test_missing_reauth_fields_are_refreshed_before_session_token_request(self):
        with (
            patch("src.module.base.post_with_stop", side_effect=[
                self.response(200, {"ctx": "first"}), self.response(200, {}),
                self.response(200, {"ctx": "second"}), self.response(200, {}),
            ]) as post,
            patch("src.channel_refresh.refresh_challenge_and_botguard") as refresh,
            patch("src.module.base.get_channels_info", return_value=self.fresh),
        ):
            with self.assertRaisesRegex(YouTubeRequestError, "encodedReauthProofToken or sessionRiskCtx"):
                self.module._get_session_token(self.old)
        refresh.assert_called_once()
        self.assertEqual(post.call_count, 4)

    def test_stop_during_reauth_does_not_refresh_or_continue(self):
        with patch("src.module.base.post_with_stop", side_effect=TaskStopped()), patch(
            "src.channel_refresh.refresh_challenge_and_botguard"
        ) as refresh:
            with self.assertRaises(TaskStopped):
                self.module._get_session_token(self.old)
        refresh.assert_not_called()

    def test_changed_delegation_cannot_reuse_another_sessions_cached_token(self):
        self.fresh.challenge = self.old.challenge
        self.fresh.botguardResponse = self.old.botguardResponse
        self.fresh.cookies = self.old.cookies

        def post(url, **kwargs):
            if "/att/esr" in url:
                return self.response(200, {"ctx": "attestation"})
            if "get_web_reauth_url" in url:
                return self.response(200, {"encodedReauthProofToken": "proof", "sessionRiskCtx": "risk"})
            return self.response(200, {"sessionToken": kwargs["json"]["context"]["client"]["clientVersion"]})

        with patch("src.module.base.post_with_stop", side_effect=post) as request:
            self.assertEqual(self.module._get_session_token(self.old), "browser-old")
            self.assertEqual(self.module._get_session_token(self.fresh), "browser-fresh")
            self.assertEqual(self.module._get_session_token(self.fresh), "browser-fresh")
        self.assertEqual(request.call_count, 6)


class BrowserChannelRefreshTests(unittest.TestCase):
    def test_refresh_saves_cookies_and_delegation_from_current_browser(self):
        import json
        from src.channel_refresh import refresh_challenge_and_botguard

        driver = Mock()
        driver.current_url = "https://studio.youtube.com/channel/channel/analytics"
        driver.get_cookies.return_value = [{"name": "SAPISID", "value": "new-cookie"}]
        context = {
            "client": {"clientVersion": "fresh"},
            "user": {"onBehalfOfUser": "fresh-delegate", "delegationContext": {
                "externalChannelId": "channel", "roleType": {"channelRoleType": "MANAGER"}
            }},
        }
        with (
            patch("src.channel_refresh.create_driver", return_value=driver),
            patch("src.channel_refresh.inject_cookies_via_cdp"),
            patch("src.channel_refresh.unregister_driver") as unregister,
            patch("src.channel_refresh.channel_store") as store,
            patch("src.channel_refresh.get_request_payload_from_performance_log", return_value=json.dumps({
                "challenge": "fresh", "botguardResponse": "fresh-guard", "context": context,
            })),
        ):
            store.get_channel.return_value = {"id": "channel", "cookies": SAPISID_COOKIES, "role": "OWNER"}
            refresh_challenge_and_botguard("channel")
        saved = store.upsert_channel.call_args.args[0]
        self.assertEqual(saved["cookies"][0]["value"], "new-cookie")
        self.assertEqual(saved["delegated_session_id"], "fresh-delegate")
        self.assertEqual(saved["role"], "MANAGER")
        self.assertEqual(saved["studio_context"], context)
        driver.get_log.assert_called_once_with("performance")
        driver.quit.assert_called_once()
        unregister.assert_called_once_with(driver)

    def test_wrong_channel_attestation_is_rejected_without_overwriting_storage(self):
        import json
        from src.channel_refresh import refresh_challenge_and_botguard

        driver = Mock(current_url="https://studio.youtube.com/channel/channel")
        with (
            patch("src.channel_refresh.create_driver", return_value=driver),
            patch("src.channel_refresh.inject_cookies_via_cdp"),
            patch("src.channel_refresh.unregister_driver"),
            patch("src.channel_refresh.channel_store") as store,
            patch("src.channel_refresh.get_request_payload_from_performance_log", return_value=json.dumps({
                "challenge": "fresh", "botguardResponse": "fresh", "context": {
                    "user": {"delegationContext": {"externalChannelId": "different-channel"}}
                },
            })),
        ):
            store.get_channel.return_value = {"cookies": SAPISID_COOKIES}
            with self.assertRaisesRegex(RuntimeError, "kênh khác"):
                refresh_challenge_and_botguard("channel")
        store.upsert_channel.assert_not_called()
        driver.quit.assert_called_once()


class SessionTokenPersistenceAndReuseTests(unittest.TestCase):
    def setUp(self):
        self.channel_id = "persistence-reuse-test"
        self.addCleanup(IModule.invalidate_session_token_cache, self.channel_id)
        self.module = IModule()

    def _channel(self, *, session_token="", session_token_updated_at=0):
        return SimpleNamespace(
            id=self.channel_id,
            name="Persist Test",
            role="CREATOR_CHANNEL_ROLE_TYPE_OWNER",
            delegated_session_id="delegate-1",
            challenge="challenge-1",
            botguardResponse="guard-1",
            cookies=[{"name": "SAPISID", "value": "cookie-persist"}],
            cookie_string=lambda: "SAPISID=cookie-persist",
            studio_context={
                "client": {"clientName": 62, "clientVersion": "browser-1", "userAgent": "browser-agent"},
                "user": {
                    "onBehalfOfUser": "delegate-1",
                    "delegationContext": {
                        "externalChannelId": self.channel_id,
                        "roleType": {"channelRoleType": "CREATOR_CHANNEL_ROLE_TYPE_OWNER"},
                    },
                },
                "request": {"eats": "browser-eats"},
            },
            session_token=session_token,
            session_token_updated_at=session_token_updated_at,
        )

    def _response(self, status, body):
        return SimpleNamespace(status_code=status, json=lambda: body, text=str(body))

    def test_long_ttl_reuses_token_past_old_two_minute_limit(self):
        channel = self._channel()
        now_mono = [1000.0]
        now_wall = [1700000000.0]

        def post(url, **_kwargs):
            if "/att/esr" in url:
                return self._response(200, {"ctx": "attestation"})
            if "get_web_reauth_url" in url:
                return self._response(200, {"encodedReauthProofToken": "proof", "sessionRiskCtx": "risk"})
            return self._response(200, {"sessionToken": f"tok-{int(now_mono[0])}"})

        with (
            patch("src.module.base.time.monotonic", side_effect=lambda: now_mono[0]),
            patch("src.module.base.time.time", side_effect=lambda: now_wall[0]),
            patch("src.module.base.post_with_stop", side_effect=post) as req,
        ):
            first = self.module._get_session_token(channel)
            now_mono[0] += 3 * 60 * 60  # 3 hours (well past legacy 120s TTL)
            now_wall[0] += 3 * 60 * 60
            second = self.module._get_session_token(channel)
            self.assertEqual(first, second)
            self.assertEqual(req.call_count, 3)

            now_mono[0] += 3 * 60 * 60 + 1  # Just past 6 hour TTL
            now_wall[0] += 3 * 60 * 60 + 1
            third = self.module._get_session_token(channel)
            self.assertNotEqual(third, first)
            self.assertEqual(req.call_count, 6)

    def test_sqlite_persists_session_token_and_migrates_legacy_db(self):
        import sqlite3
        import tempfile
        from pathlib import Path
        from src.channel_store import ChannelStore
        from src.utils import get_channels_info

        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "channels.db"
            conn = sqlite3.connect(db_path)
            conn.execute(
                """CREATE TABLE channels (
                    id TEXT PRIMARY KEY, name TEXT, img_src TEXT,
                    sapisidhash TEXT, delegated_session_id TEXT, role TEXT,
                    challenge TEXT, botguardResponse TEXT,
                    cookies_json TEXT NOT NULL DEFAULT '[]',
                    cookies_expires_at INTEGER,
                    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
                )"""
            )
            conn.execute(
                "INSERT INTO channels (id, name, cookies_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (self.channel_id, "Legacy", '[{"name":"SAPISID","value":"cookie-persist"}]', 1, 100),
            )
            conn.commit()
            conn.close()

            store = ChannelStore(db_path)
            try:
                store.init_db()
                self.assertEqual(store.get_channel(self.channel_id)["session_token"], "")
                self.assertEqual(store.get_channel(self.channel_id)["session_token_updated_at"], 0)

                now_ts = int(time.time())
                store.set_session_token(self.channel_id, "persisted-token", updated_at=now_ts)
                row_updated = store.conn.execute(
                    "SELECT updated_at FROM channels WHERE id=?", (self.channel_id,)
                ).fetchone()["updated_at"]
                self.assertEqual(row_updated, 100)

                with patch("src.channel_store.channel_store", store):
                    loaded = get_channels_info(self.channel_id)
                    self.assertEqual(loaded.session_token, "persisted-token")
                    self.assertEqual(loaded.session_token_updated_at, now_ts)

                    # Clear RAM cache only to simulate app restart
                    IModule.invalidate_session_token_cache(self.channel_id, clear_persisted=False)
                    with patch("src.module.base.post_with_stop") as req:
                        reused = self.module._get_session_token(loaded)
                    self.assertEqual(reused, "persisted-token")
                    req.assert_not_called()

                # Expired persisted token is ignored
                store.set_session_token(
                    self.channel_id,
                    "expired-token",
                    updated_at=now_ts - int(IModule._SESSION_TOKEN_TTL_SECONDS) - 60,
                )
                with patch("src.channel_store.channel_store", store):
                    expired_channel = get_channels_info(self.channel_id)
                self.assertIsNone(IModule._persisted_session_token(expired_channel))

                # upsert_channel without session_token clears the old token
                store.upsert_channel({"id": self.channel_id, "name": "Reloaded"})
                self.assertEqual(store.get_channel(self.channel_id)["session_token"], "")
                self.assertEqual(store.get_channel(self.channel_id)["session_token_updated_at"], 0)
            finally:
                store.conn.close()

    def test_validate_channel_session_token_probes_browser_token_without_reauth(self):
        channel = self._channel(
            session_token="browser-live-token",
            session_token_updated_at=int(time.time()),
        )
        with (
            patch("src.module.base.get_channels_info", return_value=channel),
            patch(
                "src.module.base.post_with_stop",
                return_value=self._response(200, {"videos": []}),
            ) as post,
        ):
            self.assertTrue(validate_channel_session_token(self.channel_id))
        post.assert_called_once()
        self.assertIn("list_creator_videos", post.call_args.kwargs["url"])
        self.assertEqual(post.call_args.kwargs["json"]["pageSize"], 1)
        self.assertEqual(
            post.call_args.kwargs["json"]["context"]["request"]["sessionInfo"]["token"],
            "browser-live-token",
        )

    def test_validate_channel_session_token_falls_back_when_probe_returns_401(self):
        channel = self._channel(
            session_token="stale-browser-token",
            session_token_updated_at=int(time.time()),
        )

        def post(url, **_kwargs):
            if "list_creator_videos" in url:
                return self._response(401, {"error": {"message": "unauthenticated"}})
            if "/att/esr" in url:
                return self._response(200, {"ctx": "attestation"})
            if "get_web_reauth_url" in url:
                return self._response(200, {"encodedReauthProofToken": "proof", "sessionRiskCtx": "risk"})
            return self._response(200, {"sessionToken": "fresh-minted-token"})

        with (
            patch("src.module.base.get_channels_info", return_value=channel),
            patch("src.module.base.post_with_stop", side_effect=post) as req,
        ):
            self.assertTrue(validate_channel_session_token(self.channel_id))
        self.assertEqual(req.call_count, 4)

    def test_browser_refresh_cooldown_prevents_repeated_chrome_spawns(self):
        channel = self._channel()
        now_mono = [5000.0]
        responses = [
            self._response(200, {"ctx": "first"}),
            self._response(400, {}),
            self._response(200, {"ctx": "second"}),
            self._response(400, {}),
            self._response(200, {"ctx": "third"}),
            self._response(400, {}),
        ]
        with (
            patch("src.module.base.time.monotonic", side_effect=lambda: now_mono[0]),
            patch("src.module.base.post_with_stop", side_effect=responses),
            patch("src.channel_refresh.refresh_challenge_and_botguard") as refresh,
            patch("src.module.base.get_channels_info", return_value=channel),
        ):
            with self.assertRaises(YouTubeRequestError):
                self.module._get_session_token(channel)
            refresh.assert_called_once_with(self.channel_id)

            # Second failure within cooldown does NOT spawn Chrome again
            now_mono[0] += 60.0
            with self.assertRaises(YouTubeRequestError):
                self.module._get_session_token(channel)
            refresh.assert_called_once_with(self.channel_id)

    def test_browser_refresh_reuses_captured_token_when_probe_succeeds(self):
        old_channel = self._channel()
        refreshed_channel = self._channel(
            session_token="captured-after-refresh",
            session_token_updated_at=int(time.time()),
        )

        def post(url, **kwargs):
            if "/att/esr" in url:
                return self._response(200, {"ctx": "old-att"})
            if "get_web_reauth_url" in url:
                return self._response(400, {"error": {"message": "bad"}})
            if "list_creator_videos" in url:
                self.assertEqual(
                    kwargs["json"]["context"]["request"]["sessionInfo"]["token"],
                    "captured-after-refresh",
                )
                return self._response(200, {"videos": []})
            raise AssertionError(f"Unexpected call: {url}")

        with (
            patch("src.module.base.post_with_stop", side_effect=post) as req,
            patch("src.channel_refresh.refresh_challenge_and_botguard") as refresh,
            patch("src.module.base.get_channels_info", return_value=refreshed_channel),
        ):
            token = self.module._get_session_token(old_channel)

        self.assertEqual(token, "captured-after-refresh")
        refresh.assert_called_once_with(self.channel_id)
        self.assertEqual(req.call_count, 3)

    def test_reactive_401_refreshes_once_across_studio_callers(self):
        from src.module.audio_module import UpdateAudioModule
        from src.module.list_videos_module import ListVideosModule

        channel = self._channel(
            session_token="old-cached-token",
            session_token_updated_at=int(time.time()),
        )
        list_module = ListVideosModule()
        audio_module = UpdateAudioModule()

        # 1) list_all_videos
        sent_tokens = []

        def list_post(url, **kwargs):
            tok = kwargs["json"]["context"]["request"]["sessionInfo"]["token"]
            sent_tokens.append(tok)
            if len(sent_tokens) == 1:
                return self._response(401, {"error": {"message": "unauthenticated"}})
            return self._response(200, {"videos": []})

        def fake_get_token(ch):
            if IModule._has_cached_session_token(ch):
                return "old-cached-token"
            return "fresh-token-1"

        with (
            patch("src.module.list_videos_module.get_channels_info", return_value=channel),
            patch("src.module.list_videos_module.post_with_stop", side_effect=list_post),
            patch.object(list_module, "_get_session_token", side_effect=fake_get_token),
        ):
            videos, _ = list_module.list_all_videos(self.channel_id)
        self.assertEqual(videos, [])
        self.assertEqual(sent_tokens, ["old-cached-token", "fresh-token-1"])

        # 2) _get_videos_info
        IModule.invalidate_session_token_cache(self.channel_id)
        channel = self._channel(
            session_token="old-cached-token",
            session_token_updated_at=int(time.time()),
        )
        info_tokens = []

        def info_post(url, **kwargs):
            tok = kwargs["json"]["context"]["request"]["sessionInfo"]["token"]
            info_tokens.append(tok)
            if len(info_tokens) == 1:
                return self._response(401, {"error": {"message": "unauthenticated"}})
            return self._response(200, {"videos": [{"videoId": "vid1", "channelId": self.channel_id, "title": "T"}]})

        with (
            patch("src.module.base.get_channels_info", return_value=channel),
            patch("src.module.base.post_with_stop", side_effect=info_post),
            patch.object(self.module, "_get_session_token", side_effect=fake_get_token),
        ):
            result = self.module._get_videos_info(["vid1"], self.channel_id)
        self.assertIn("vid1", result)
        self.assertEqual(info_tokens, ["old-cached-token", "fresh-token-1"])

        # 3) _get_video_translation_payload
        IModule.invalidate_session_token_cache(self.channel_id)
        channel = self._channel(
            session_token="old-cached-token",
            session_token_updated_at=int(time.time()),
        )
        tr_tokens = []

        def tr_post(url, **kwargs):
            tok = kwargs["json"]["context"]["request"]["sessionInfo"]["token"]
            tr_tokens.append(tok)
            if len(tr_tokens) == 1:
                return self._response(401, {"error": {"message": "unauthenticated"}})
            return self._response(200, {"videoTranslations": [], "audioTracks": []})

        with (
            patch("src.module.audio_module.get_channels_info", return_value=channel),
            patch("src.module.audio_module.post_with_stop", side_effect=tr_post),
            patch.object(audio_module, "_get_session_token", side_effect=fake_get_token),
        ):
            payload = audio_module._get_video_translation_payload(["vid1"], self.channel_id)
        self.assertEqual(payload, {"videoTranslations": [], "audioTracks": []})
        self.assertEqual(tr_tokens, ["old-cached-token", "fresh-token-1"])

        # 4) HTTP 403 "Channel not permitted to edit video" must NOT refresh
        IModule.invalidate_session_token_cache(self.channel_id)
        channel = self._channel(
            session_token="old-cached-token",
            session_token_updated_at=int(time.time()),
        )
        with (
            patch("src.module.audio_module.get_channels_info", return_value=channel),
            patch(
                "src.module.audio_module.post_with_stop",
                return_value=self._response(403, {"error": {"message": "Channel not permitted to edit video"}}),
            ) as forbidden_post,
            patch.object(audio_module, "_get_session_token", return_value="old-cached-token") as get_tok,
        ):
            with self.assertRaises(Exception):
                audio_module._get_video_translation_payload(["vid1"], self.channel_id)
        self.assertEqual(forbidden_post.call_count, 1)
        get_tok.assert_called_once()

    def test_audio_add_retries_once_on_401_with_cached_token(self):
        import tempfile
        from pathlib import Path
        from src.module.audio_module import AudioUpdateError, UpdateAudioModule

        channel = self._channel(
            session_token="old-cached-token",
            session_token_updated_at=int(time.time()),
        )
        module = UpdateAudioModule()
        used_tokens = []

        def fake_get_token(ch):
            return "old-cached-token" if IModule._has_cached_session_token(ch) else "fresh-add-token"

        def fake_update(**kwargs):
            used_tokens.append(kwargs["session_token"])
            if len(used_tokens) == 1:
                raise AudioUpdateError("HTTP 401", status_code=401)
            return 200

        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tf:
            tf.write(b"fake")
            audio_path = tf.name
        try:
            with (
                patch("src.module.audio_module.get_channels_info", return_value=channel),
                patch.object(module, "_get_session_token", side_effect=fake_get_token),
                patch.object(module, "_audio_upload_snapshot", return_value={}),
                patch.object(module, "_upload_http", return_value=("https://upload.youtube.com/u", "res-1")),
                patch.object(module, "_update", side_effect=fake_update),
                patch.object(module, "_next_upload_http", return_value="final"),
                patch.object(module, "_verify_audio_upload"),
            ):
                status = module.add("vid1", self.channel_id, audio_path, "en", data=None)
        finally:
            Path(audio_path).unlink(missing_ok=True)
        self.assertEqual(status, 200)
        self.assertEqual(used_tokens, ["old-cached-token", "fresh-add-token"])

    def test_channel_scanner_captures_session_token_and_ignores_wrong_channel(self):
        import json
        from src.channel_scanner import ChannelFetcher
        from src.utils import extract_session_token_from_studio_context

        self.assertEqual(
            extract_session_token_from_studio_context(
                {
                    "user": {"delegationContext": {"externalChannelId": "UC_OTHER"}},
                    "request": {"sessionInfo": {"token": "wrong-token"}},
                },
                expected_channel_id="UC123",
            ),
            "",
        )

        class Driver:
            current_url = "https://studio.youtube.com/channel/UC123"

            def find_element(self, *_args):
                return SimpleNamespace(
                    get_attribute=lambda attr: {
                        "src": "https://example.com/avatar.png",
                        "alt": "Music",
                    }.get(attr)
                )

            def get_cookies(self):
                return [{"name": "SAPISID", "value": "test"}]

            def get(self, url):
                self.current_url = url

            def get_log(self, _name):
                return [
                    {
                        "message": json.dumps(
                            {
                                "message": {
                                    "method": "Network.requestWillBeSent",
                                    "params": {
                                        "request": {
                                            "method": "POST",
                                            "url": "https://studio.youtube.com/youtubei/v1/creator/list_creator_videos?alt=json",
                                            "postData": json.dumps(
                                                {
                                                    "context": {
                                                        "user": {"delegationContext": {"externalChannelId": "UC_OTHER"}},
                                                        "request": {"sessionInfo": {"token": "wrong-token"}},
                                                    }
                                                }
                                            ),
                                        }
                                    },
                                }
                            }
                        )
                    },
                    {
                        "message": json.dumps(
                            {
                                "message": {
                                    "method": "Network.requestWillBeSent",
                                    "params": {
                                        "request": {
                                            "method": "POST",
                                            "url": "https://studio.youtube.com/youtubei/v1/creator/list_creator_videos?alt=json",
                                            "postData": json.dumps(
                                                {
                                                    "context": {
                                                        "user": {"delegationContext": {"externalChannelId": "UC123"}},
                                                        "request": {"sessionInfo": {"token": "live-uc123-token"}},
                                                    }
                                                }
                                            ),
                                        }
                                    },
                                }
                            }
                        )
                    },
                ]

        class ImmediateWait:
            def __init__(self, *_args, **_kwargs):
                pass

            def until(self, _condition):
                return True

        response = SimpleNamespace(
            url="https://studio.youtube.com/channel/UC123",
            text='"datasyncId":"123||456","channelRoleType":"CREATOR_CHANNEL_ROLE_TYPE_OWNER"',
            raise_for_status=lambda: None,
        )
        fetcher = ChannelFetcher()
        fetcher.driver = Driver()
        fetcher._owner_email = "user@example.com"
        with (
            patch("src.channel_scanner.WebDriverWait", ImmediateWait),
            patch("src.channel_scanner.generate_sapisidhash", return_value="hash"),
            patch(
                "src.channel_scanner.get_request_payload_from_performance_log",
                return_value='{"challenge":"a","botguardResponse":"b"}',
            ),
            patch("src.channel_scanner.requests.get", return_value=response),
            patch("src.channel_scanner.channel_store.upsert_channel") as upsert,
        ):
            fetcher._get_channel_info()

        saved = upsert.call_args.args[0]
        self.assertEqual(saved["session_token"], "live-uc123-token")
        self.assertGreater(saved["session_token_updated_at"], 0)


class CookiePersistenceHardeningTests(unittest.TestCase):
    def test_merge_cookies_updates_rotated_values_and_strips_google_domain_collisions(self):
        from src.cookie_utils import merge_cookies_for_storage, youtube_cookie_header_string
        from src.module.model import ChannelInfo

        existing = [
            {"name": "SAPISID", "value": "google-sap", "domain": ".google.com", "path": "/"},
            {"name": "SID", "value": "google-sid", "domain": ".google.com", "path": "/"},
            {"name": "LSID", "value": "google-lsid", "domain": "accounts.google.com", "path": "/"},
            {"name": "SAPISID", "value": "yt-sap", "domain": ".youtube.com", "path": "/"},
            {"name": "SID", "value": "yt-sid", "domain": ".youtube.com", "path": "/"},
            {"name": "__Secure-1PSIDTS", "value": "old-ts", "domain": ".youtube.com", "path": "/"},
        ]
        fresh = [
            {"name": "__Secure-1PSIDTS", "value": "new-ts", "domain": ".youtube.com", "path": "/", "expires": 1999999999},
            {"name": "SIDCC", "value": "new-sidcc", "domain": ".google.com", "path": "/"},
            {"name": "SIDCC", "value": "yt-sidcc", "domain": ".youtube.com", "path": "/"},
            {"name": "OTHER", "value": "ignored", "domain": ".example.com", "path": "/"},
        ]
        merged = merge_cookies_for_storage(existing, fresh)
        self.assertTrue(all(
            str(c.get("domain") or "").lstrip(".").endswith("youtube.com")
            for c in merged
        ))
        by_name = {c["name"]: c for c in merged}
        self.assertEqual(by_name["SAPISID"]["value"], "yt-sap")
        self.assertEqual(by_name["SID"]["value"], "yt-sid")
        self.assertEqual(by_name["__Secure-1PSIDTS"]["value"], "new-ts")
        self.assertEqual(by_name["__Secure-1PSIDTS"]["expirationDate"], 1999999999.0)
        self.assertEqual(by_name["SIDCC"]["value"], "yt-sidcc")
        self.assertNotIn("LSID", by_name)
        self.assertNotIn("OTHER", by_name)

        # Verify SAPISIDHASH never picks .google.com SAPISID
        mixed = [
            {"name": "SAPISID", "value": "google-sap", "domain": ".google.com"},
            {"name": "SAPISID", "value": "yt-sap", "domain": ".youtube.com"},
        ]
        self.assertEqual(
            generate_sapisidhash(mixed, timestamp=123),
            generate_sapisidhash([{"name": "SAPISID", "value": "yt-sap", "domain": ".youtube.com"}], timestamp=123),
        )
        with self.assertRaises(MissingSapisidCookieError):
            generate_sapisidhash([{"name": "SAPISID", "value": "google-sap", "domain": ".google.com"}])

        header = youtube_cookie_header_string(existing + fresh)
        self.assertIn("SID=yt-sid", header)
        self.assertIn("SAPISID=yt-sap", header)
        self.assertNotIn("google-sid", header)
        self.assertNotIn("google-sap", header)
        self.assertNotIn("LSID=", header)

        ch = ChannelInfo(
            id="UC_TEST", name="T", sapisidhash="", delegated_session_id="",
            role="", challenge="", botguardResponse="", img_src="",
            cookies=existing + fresh,
        )
        ch_header = ch.cookie_string()
        self.assertIn("SID=yt-sid", ch_header)
        self.assertNotIn("google-sid", ch_header)
        self.assertNotIn("google-sap", ch_header)

    def test_update_channel_cookies_preserves_session_token_and_metadata(self):
        import tempfile
        from pathlib import Path
        from src.channel_store import ChannelStore

        with tempfile.TemporaryDirectory() as directory:
            store = ChannelStore(Path(directory) / "channels.db")
            try:
                store.init_db()
                store.upsert_channel({
                    "id": "UC_COOKIE_TEST",
                    "name": "Cookie Test",
                    "cookies": [{"name": "SAPISID", "value": "old-sap", "domain": ".youtube.com"}],
                    "session_token": "keep-token",
                    "session_token_updated_at": 1700000000,
                    "challenge": "keep-challenge",
                    "botguardResponse": "keep-bg",
                    "owner_email": "owner@example.com",
                })
                before_updated_at = store.conn.execute(
                    "SELECT updated_at FROM channels WHERE id='UC_COOKIE_TEST'"
                ).fetchone()["updated_at"]
                ok = store.update_channel_cookies(
                    "UC_COOKIE_TEST",
                    [{"name": "SAPISID", "value": "new-sap", "domain": ".youtube.com", "expirationDate": 1999999999}],
                    sapisidhash="new-hash",
                )
                self.assertTrue(ok)
                rec = store.get_channel("UC_COOKIE_TEST")
                self.assertEqual(rec["cookies"][0]["value"], "new-sap")
                self.assertEqual(rec["sapisidhash"], "new-hash")
                self.assertEqual(rec["session_token"], "keep-token")
                self.assertEqual(rec["session_token_updated_at"], 1700000000)
                self.assertEqual(rec["challenge"], "keep-challenge")
                self.assertEqual(rec["owner_email"], "owner@example.com")
                after_updated_at = store.conn.execute(
                    "SELECT updated_at FROM channels WHERE id='UC_COOKIE_TEST'"
                ).fetchone()["updated_at"]
                self.assertEqual(before_updated_at, after_updated_at)
            finally:
                store.conn.close()

    def test_absorb_response_cookies_merges_and_persists_rotated_set_cookie(self):
        import requests
        import tempfile
        from pathlib import Path
        from src.channel_store import ChannelStore

        with tempfile.TemporaryDirectory() as directory:
            store = ChannelStore(Path(directory) / "channels.db")
            try:
                store.init_db()
                store.upsert_channel({
                    "id": "UC_RESP_TEST",
                    "name": "Resp Test",
                    "cookies": [
                        {"name": "SAPISID", "value": "sap-val", "domain": ".youtube.com", "path": "/"},
                        {"name": "__Secure-1PSIDTS", "value": "old-ts", "domain": ".youtube.com", "path": "/"},
                    ],
                    "session_token": "tok-keep",
                    "session_token_updated_at": int(time.time()),
                })
                channel = SimpleNamespace(
                    id="UC_RESP_TEST",
                    cookies=[
                        {"name": "SAPISID", "value": "sap-val", "domain": ".youtube.com", "path": "/"},
                        {"name": "__Secure-1PSIDTS", "value": "old-ts", "domain": ".youtube.com", "path": "/"},
                    ],
                )
                jar = requests.cookies.RequestsCookieJar()
                jar.set("__Secure-1PSIDTS", "rotated-ts", domain=".youtube.com", path="/")
                resp = SimpleNamespace(cookies=jar)

                with patch("src.channel_store.channel_store", store):
                    IModule._absorb_response_cookies(channel, resp)

                self.assertEqual(
                    {c["name"]: c["value"] for c in channel.cookies}["__Secure-1PSIDTS"],
                    "rotated-ts",
                )
                stored = store.get_channel("UC_RESP_TEST")
                self.assertEqual(
                    {c["name"]: c["value"] for c in stored["cookies"]}["__Secure-1PSIDTS"],
                    "rotated-ts",
                )
                self.assertEqual(stored["session_token"], "tok-keep")
            finally:
                store.conn.close()

    def test_persist_studio_browser_auth_saves_cookies_and_rejects_logged_out_page(self):
        import tempfile
        from pathlib import Path
        from src.channel_store import ChannelStore
        from src.publishing_browser import persist_studio_browser_auth

        channel_id = "UC_BROWSER_PERSIST"
        self.addCleanup(IModule.invalidate_session_token_cache, channel_id)
        with tempfile.TemporaryDirectory() as directory:
            store = ChannelStore(Path(directory) / "channels.db")
            try:
                store.init_db()
                store.upsert_channel({
                    "id": channel_id,
                    "name": "Browser Persist",
                    "cookies": [
                        {"name": "SAPISID", "value": "sap-1", "domain": ".youtube.com", "path": "/"},
                        {"name": "LOGIN_INFO", "value": "keep-login-info", "domain": ".youtube.com", "path": "/"},
                        {"name": "LSID", "value": "stale-google-lsid", "domain": "accounts.google.com", "path": "/"},
                    ],
                })
                logged_out_driver = Mock(current_url="https://accounts.google.com/signin")
                with patch("src.channel_store.channel_store", store):
                    self.assertFalse(persist_studio_browser_auth(logged_out_driver, channel_id))

                studio_driver = Mock(current_url="https://studio.youtube.com/video/abc12345678/edit")
                studio_driver.get_cookies.return_value = [
                    {"name": "SAPISID", "value": "sap-1", "domain": ".youtube.com", "path": "/"},
                    {"name": "SAPISID", "value": "google-sap", "domain": ".google.com", "path": "/"},
                    {"name": "__Secure-1PSIDTS", "value": "yt-rotated", "domain": ".youtube.com", "path": "/", "expiry": 1999999999},
                ]
                studio_driver.get_log.return_value = []
                with patch("src.channel_store.channel_store", store), \
                        patch("src.publishing_browser.get_channels_info", return_value=SimpleNamespace(
                            id=channel_id, cookies=[], challenge="", botguardResponse="",
                            delegated_session_id="", role="", studio_context={},
                            session_token="", session_token_updated_at=0,
                        )):
                    ok = persist_studio_browser_auth(
                        studio_driver, channel_id,
                        existing_cookies=store.get_channel(channel_id)["cookies"],
                        live_session_token="live-studio-token",
                    )
                self.assertTrue(ok)
                studio_driver.execute_cdp_cmd.assert_not_called()
                stored = store.get_channel(channel_id)
                by_name = {c["name"]: c["value"] for c in stored["cookies"]}
                self.assertEqual(by_name["SAPISID"], "sap-1")
                self.assertEqual(by_name["__Secure-1PSIDTS"], "yt-rotated")
                self.assertEqual(by_name["LOGIN_INFO"], "keep-login-info")
                self.assertNotIn("LSID", by_name)
                self.assertEqual(stored["session_token"], "live-studio-token")
            finally:
                store.conn.close()

    def test_channel_scanner_strips_google_cookies_before_studio_channel_http_check(self):
        from src.channel_scanner import ChannelFetcher

        class Driver:
            current_url = "https://studio.youtube.com/channel/UC123"

            def find_element(self, *_args):
                return SimpleNamespace(
                    get_attribute=lambda attr: {
                        "src": "https://example.com/avatar.png",
                        "alt": "First Channel",
                    }.get(attr)
                )

            def get_cookies(self):
                return [
                    {"name": "SID", "value": "google-sid", "domain": ".google.com", "path": "/"},
                    {"name": "SAPISID", "value": "google-sap", "domain": ".google.com", "path": "/"},
                    {"name": "SID", "value": "yt-sid", "domain": ".youtube.com", "path": "/"},
                    {"name": "SAPISID", "value": "yt-sap", "domain": ".youtube.com", "path": "/"},
                ]

            def get(self, url):
                self.current_url = url

            def get_log(self, _name):
                return []

        class ImmediateWait:
            def __init__(self, *_args, **_kwargs):
                pass

            def until(self, _condition):
                return True

        captured_headers = {}

        def fake_get(_url, headers=None, **_kwargs):
            captured_headers.update(headers or {})
            return SimpleNamespace(
                url="https://studio.youtube.com/channel/UC123",
                text='"datasyncId":"123||456","channelRoleType":"CREATOR_CHANNEL_ROLE_TYPE_OWNER"',
                raise_for_status=lambda: None,
            )

        fetcher = ChannelFetcher()
        fetcher.driver = Driver()
        fetcher._owner_email = "user@example.com"
        with (
            patch("src.channel_scanner.WebDriverWait", ImmediateWait),
            patch(
                "src.channel_scanner.get_request_payload_from_performance_log",
                return_value='{"challenge":"a","botguardResponse":"b","context":{"client":{"userAgent":"UA-Test"}}}',
            ),
            patch("src.channel_scanner.requests.get", side_effect=fake_get),
            patch("src.channel_scanner.channel_store.upsert_channel") as upsert,
        ):
            fetcher._get_channel_info()

        cookie_header = captured_headers.get("Cookie", "")
        self.assertIn("SID=yt-sid", cookie_header)
        self.assertIn("SAPISID=yt-sap", cookie_header)
        self.assertNotIn("google-sid", cookie_header)
        self.assertNotIn("google-sap", cookie_header)
        self.assertEqual(captured_headers.get("User-Agent"), "UA-Test")
        saved = upsert.call_args.args[0]
        self.assertTrue(all(
            str(c.get("domain") or "").lstrip(".").endswith("youtube.com")
            for c in saved["cookies"]
        ))

    def test_attestation_http403_triggers_single_browser_refresh_and_recovers(self):
        channel_id = "att-403-refresh-test"
        self.addCleanup(IModule.invalidate_session_token_cache, channel_id)
        module = IModule()
        old = SimpleNamespace(
            id=channel_id, role="OWNER", delegated_session_id="del-1",
            challenge="old-ch", botguardResponse="old-bg",
            cookies=[{"name": "SAPISID", "value": "sap-1", "domain": ".youtube.com"}],
            cookie_string=lambda: "SAPISID=sap-1",
            studio_context={},
            session_token="", session_token_updated_at=0,
        )
        fresh = SimpleNamespace(
            id=channel_id, role="OWNER", delegated_session_id="del-1",
            challenge="fresh-ch", botguardResponse="fresh-bg",
            cookies=[{"name": "SAPISID", "value": "sap-1", "domain": ".youtube.com"}],
            cookie_string=lambda: "SAPISID=sap-1",
            studio_context={},
            session_token="", session_token_updated_at=0,
        )
        responses = [
            SimpleNamespace(status_code=403, json=lambda: {"error": {"message": "forbidden"}}),
            SimpleNamespace(status_code=200, json=lambda: {"ctx": "fresh-ctx"}),
            SimpleNamespace(status_code=200, json=lambda: {"encodedReauthProofToken": "p", "sessionRiskCtx": "r"}),
            SimpleNamespace(status_code=200, json=lambda: {"sessionToken": "recovered-tok"}),
        ]
        with (
            patch("src.module.base.post_with_stop", side_effect=responses) as post,
            patch("src.channel_refresh.refresh_challenge_and_botguard") as refresh,
            patch("src.module.base.get_channels_info", return_value=fresh),
        ):
            token = module._get_session_token(old)
        self.assertEqual(token, "recovered-tok")
        refresh.assert_called_once_with(channel_id)
        self.assertEqual(post.call_count, 4)

    def test_performance_log_buffer_preserves_session_token_emitted_with_attestation(self):
        import json
        from src.utils import get_request_payload_from_performance_log, get_session_token_from_performance_log

        class FakeDriver:
            def __init__(self):
                self._batches = [
                    [
                        {
                            "message": json.dumps({
                                "message": {
                                    "method": "Network.requestWillBeSent",
                                    "params": {
                                        "request": {
                                            "method": "POST",
                                            "url": "https://studio.youtube.com/youtubei/v1/att/esr?alt=json",
                                            "postData": '{"challenge":"c","botguardResponse":"b"}',
                                        }
                                    },
                                }
                            })
                        },
                        {
                            "message": json.dumps({
                                "message": {
                                    "method": "Network.requestWillBeSent",
                                    "params": {
                                        "request": {
                                            "method": "POST",
                                            "url": "https://studio.youtube.com/youtubei/v1/creator/list_creator_videos?alt=json",
                                            "postData": json.dumps({
                                                "context": {
                                                    "user": {"delegationContext": {"externalChannelId": "UC123"}},
                                                    "request": {"sessionInfo": {"token": "buffered-live-tok"}},
                                                }
                                            }),
                                        }
                                    },
                                }
                            })
                        },
                    ],
                    [],
                ]

            def get_log(self, _name):
                return self._batches.pop(0) if self._batches else []

        driver = FakeDriver()
        payload = get_request_payload_from_performance_log(driver, "youtubei/v1/att/esr?alt=json", timeout=1.0)
        self.assertEqual(payload, '{"challenge":"c","botguardResponse":"b"}')
        token = get_session_token_from_performance_log(driver, "UC123", timeout=0.5)
        self.assertEqual(token, "buffered-live-tok")


class SessionRetentionAndSyncTests(unittest.TestCase):
    def test_create_driver_disables_device_bound_session_features(self):
        from src.utils import DEVICE_BOUND_SESSION_FEATURES, create_driver

        captured = {}

        def fake_chrome(*args, options=None, **kwargs):
            captured["args"] = list(options.arguments) if options is not None else []
            return Mock()

        with (
            patch("src.utils._bundled_chromedriver", return_value=None),
            patch("src.utils.webdriver.Chrome", side_effect=fake_chrome),
            patch("src.utils.register_driver", side_effect=lambda d: d),
        ):
            create_driver()

        flag = f"--disable-features={DEVICE_BOUND_SESSION_FEATURES}"
        self.assertIn(flag, captured["args"])
        self.assertIn("DeviceBoundSessions", DEVICE_BOUND_SESSION_FEATURES)
        self.assertIn("EnableBoundSessionCredentials", DEVICE_BOUND_SESSION_FEATURES)
        self.assertIn("DeviceBoundSessionsFederatedRegistration", DEVICE_BOUND_SESSION_FEATURES)

    def test_cookie_helpers_and_sync_session_cookies_across_sibling_channels(self):
        import tempfile
        from pathlib import Path
        from src.channel_store import ChannelStore
        from src.cookie_utils import (
            has_session_cookies,
            is_device_bound,
            sapisid_of,
            sync_session_cookies,
        )

        # __Secure-3PAPISID fallback works for both sapisid_of and generate_sapisidhash
        fallback_cookies = [
            {"name": "__Secure-3PAPISID", "value": "alt-sap", "domain": ".youtube.com", "path": "/"}
        ]
        self.assertEqual(sapisid_of(fallback_cookies), "alt-sap")
        self.assertTrue(generate_sapisidhash(fallback_cookies, timestamp=100).startswith("100_"))
        self.assertTrue(has_session_cookies(fallback_cookies))
        self.assertFalse(has_session_cookies([{"name": "PREF", "value": "hl=en", "domain": ".youtube.com"}]))
        self.assertFalse(has_session_cookies([{"name": "SID", "value": "g-sid", "domain": ".google.com"}]))

        # DBSC detection
        self.assertTrue(is_device_bound([{"name": "__Secure-1PSIDRTS", "value": "rts"}]))
        self.assertTrue(is_device_bound([{"name": "__Secure-3PSIDRTS", "value": "rts"}]))
        self.assertFalse(is_device_bound([{"name": "__Secure-1PSIDTS", "value": "ts"}]))

        with tempfile.TemporaryDirectory() as directory:
            store = ChannelStore(Path(directory) / "channels.db")
            try:
                store.init_db()
                store.upsert_channel({
                    "id": "UC_SIB_1",
                    "name": "Sibling 1",
                    "delegated_session_id": "del-1",
                    "challenge": "ch-1",
                    "botguardResponse": "bg-1",
                    "session_token": "tok-1",
                    "session_token_updated_at": 1700000001,
                    "cookies": [
                        {"name": "SID", "value": "shared-sid", "domain": ".youtube.com", "path": "/"},
                        {"name": "SAPISID", "value": "shared-sap", "domain": ".youtube.com", "path": "/"},
                        {"name": "__Secure-1PSIDTS", "value": "old-ts", "domain": ".youtube.com", "path": "/", "expirationDate": 1800000000.0},
                    ],
                })
                store.upsert_channel({
                    "id": "UC_SIB_2",
                    "name": "Sibling 2",
                    "delegated_session_id": "del-2",
                    "challenge": "ch-2",
                    "botguardResponse": "bg-2",
                    "session_token": "tok-2",
                    "session_token_updated_at": 1700000002,
                    "cookies": [
                        {"name": "SID", "value": "shared-sid", "domain": ".youtube.com", "path": "/"},
                        {"name": "SAPISID", "value": "shared-sap", "domain": ".youtube.com", "path": "/"},
                        {"name": "__Secure-1PSIDTS", "value": "rotated-ts", "domain": ".youtube.com", "path": "/", "expirationDate": 1900000000.0},
                    ],
                })
                store.upsert_channel({
                    "id": "UC_OTHER",
                    "name": "Other Account",
                    "cookies": [
                        {"name": "SID", "value": "other-sid", "domain": ".youtube.com", "path": "/"},
                        {"name": "SAPISID", "value": "other-sap", "domain": ".youtube.com", "path": "/"},
                        {"name": "__Secure-1PSIDTS", "value": "other-ts", "domain": ".youtube.com", "path": "/", "expirationDate": 1700000000.0},
                    ],
                })
                before_updated_at = store.conn.execute(
                    "SELECT updated_at FROM channels WHERE id='UC_SIB_1'"
                ).fetchone()["updated_at"]

                updated = sync_session_cookies(store, source_channel_id="UC_SIB_2")
                self.assertEqual(updated, 1)

                sib1 = store.get_channel("UC_SIB_1")
                sib1_cookies = {c["name"]: c["value"] for c in sib1["cookies"]}
                self.assertEqual(sib1_cookies["__Secure-1PSIDTS"], "rotated-ts")
                self.assertEqual(sib1["session_token"], "tok-1")
                self.assertEqual(sib1["challenge"], "ch-1")
                self.assertEqual(sib1["delegated_session_id"], "del-1")
                after_updated_at = store.conn.execute(
                    "SELECT updated_at FROM channels WHERE id='UC_SIB_1'"
                ).fetchone()["updated_at"]
                self.assertEqual(before_updated_at, after_updated_at)

                other = store.get_channel("UC_OTHER")
                other_cookies = {c["name"]: c["value"] for c in other["cookies"]}
                self.assertEqual(other_cookies["__Secure-1PSIDTS"], "other-ts")
            finally:
                store.conn.close()

    def test_session_keeper_adopt_borrow_renew_and_refresh_reuses_kept_driver(self):
        import json
        import tempfile
        from pathlib import Path
        from src.channel_refresh import refresh_challenge_and_botguard
        from src.channel_store import ChannelStore
        from src.session_keeper import SessionKeeper

        cookies_v1 = [
            {"name": "SID", "value": "sid-k", "domain": ".youtube.com", "path": "/"},
            {"name": "SAPISID", "value": "sap-k", "domain": ".youtube.com", "path": "/"},
            {"name": "__Secure-1PSIDTS", "value": "ts-v1", "domain": ".youtube.com", "path": "/", "expirationDate": 1800000000.0},
            {"name": "__Secure-1PSIDRTS", "value": "rts-1", "domain": ".youtube.com", "path": "/"},
        ]
        cookies_v2 = [
            {"name": "SID", "value": "sid-k", "domain": ".youtube.com", "path": "/"},
            {"name": "SAPISID", "value": "sap-k", "domain": ".youtube.com", "path": "/"},
            {"name": "__Secure-1PSIDTS", "value": "ts-v2", "domain": ".youtube.com", "path": "/", "expirationDate": 1900000000.0},
            {"name": "__Secure-1PSIDRTS", "value": "rts-2", "domain": ".youtube.com", "path": "/"},
        ]

        with tempfile.TemporaryDirectory() as directory:
            store = ChannelStore(Path(directory) / "channels.db")
            keeper = SessionKeeper(store)
            try:
                store.init_db()
                store.upsert_channel({"id": "UC_K1", "name": "K1", "cookies": cookies_v1, "role": "CREATOR_CHANNEL_ROLE_TYPE_OWNER"})
                store.upsert_channel({"id": "UC_K2", "name": "K2", "cookies": cookies_v1, "role": "CREATOR_CHANNEL_ROLE_TYPE_OWNER"})

                driver = Mock()
                driver.current_url = "https://studio.youtube.com/channel/UC_K1/analytics/tab-overview/period-default"
                driver.get_cookies.return_value = cookies_v2

                with patch("src.session_keeper.unregister_driver") as unreg:
                    adopted = keeper.adopt("User@Example.com", driver, ["UC_K1", "UC_K2"], cookies_v1)
                self.assertTrue(adopted)
                unreg.assert_called_once_with(driver)
                driver.set_window_position.assert_called_once_with(-32000, -32000)

                # _visit renews and propagates cookies to both sibling channels
                with patch("src.session_keeper.time.sleep"):
                    session = keeper._sessions["user@example.com"]
                    keeper._visit(session)
                self.assertEqual(
                    {c["name"]: c["value"] for c in store.get_channel("UC_K2")["cookies"]}["__Secure-1PSIDTS"],
                    "ts-v2",
                )

                # refresh_challenge_and_botguard borrows kept Chrome and does NOT quit it
                driver.reset_mock()
                driver.current_url = "https://studio.youtube.com/channel/UC_K1/analytics/tab-overview/period-default"
                driver.get_cookies.return_value = cookies_v2
                payload = json.dumps({
                    "challenge": "kept-ch",
                    "botguardResponse": "kept-bg",
                    "context": {
                        "client": {"clientVersion": "fresh"},
                        "user": {
                            "onBehalfOfUser": "del-k",
                            "delegationContext": {
                                "externalChannelId": "UC_K1",
                                "roleType": {"channelRoleType": "CREATOR_CHANNEL_ROLE_TYPE_OWNER"},
                            },
                        },
                    },
                })
                with (
                    patch("src.channel_refresh.session_keeper", keeper),
                    patch("src.channel_refresh.channel_store", store),
                    patch("src.channel_refresh.create_driver") as create_drv,
                    patch("src.channel_refresh.inject_cookies_via_cdp") as inject_cdp,
                    patch("src.channel_refresh.get_request_payload_from_performance_log", return_value=payload),
                ):
                    result = refresh_challenge_and_botguard("UC_K1")

                self.assertEqual(result["challenge"], "kept-ch")
                create_drv.assert_not_called()
                inject_cdp.assert_not_called()
                driver.quit.assert_not_called()
            finally:
                keeper.close()
                store.conn.close()

    def test_serialized_delegation_context_and_browser_capture_preservation(self):
        import base64
        from src.module.base import IModule, serialized_delegation_context

        encoded = serialized_delegation_context("UC_OWNER_1", "CREATOR_CHANNEL_ROLE_TYPE_OWNER")
        raw = base64.b64decode(encoded)
        self.assertEqual(raw, b"\x12\x0aUC_OWNER_1\x2a\x02\x08\x08")

        module = IModule()
        ctx = module._build_context("UC_OWNER_1", "CREATOR_CHANNEL_ROLE_TYPE_OWNER", "del-1")
        self.assertEqual(ctx["user"]["serializedDelegationContext"], encoded)

        # Captured non-empty serializedDelegationContext is preserved verbatim
        ch_with_captured = SimpleNamespace(
            id="UC_OWNER_1",
            role="CREATOR_CHANNEL_ROLE_TYPE_OWNER",
            delegated_session_id="del-1",
            studio_context={
                "user": {
                    "onBehalfOfUser": "del-1",
                    "serializedDelegationContext": "browser-serialized-value",
                    "delegationContext": {
                        "externalChannelId": "UC_OWNER_1",
                        "roleType": {"channelRoleType": "CREATOR_CHANNEL_ROLE_TYPE_OWNER"},
                    },
                }
            },
        )
        cur = module._current_studio_context(ch_with_captured, "tok-1")
        self.assertEqual(cur["user"]["serializedDelegationContext"], "browser-serialized-value")

        # Empty captured serializedDelegationContext falls back to protobuf encoding
        ch_with_empty = SimpleNamespace(
            id="UC_OWNER_1",
            role="CREATOR_CHANNEL_ROLE_TYPE_OWNER",
            delegated_session_id="del-1",
            studio_context={
                "user": {
                    "onBehalfOfUser": "del-1",
                    "serializedDelegationContext": "",
                    "delegationContext": {
                        "externalChannelId": "UC_OWNER_1",
                        "roleType": {"channelRoleType": "CREATOR_CHANNEL_ROLE_TYPE_OWNER"},
                    },
                }
            },
        )
        cur_empty = module._current_studio_context(ch_with_empty, "tok-1")
        self.assertEqual(cur_empty["user"]["serializedDelegationContext"], encoded)

    def test_sibling_channel_reloads_rotated_cookies_after_account_lock(self):
        import tempfile
        from pathlib import Path
        from src.channel_store import ChannelStore

        channel_id = "UC_RELOAD_LOCK"
        self.addCleanup(IModule.invalidate_session_token_cache, channel_id)
        module = IModule()
        with tempfile.TemporaryDirectory() as directory:
            store = ChannelStore(Path(directory) / "channels.db")
            try:
                store.init_db()
                store.upsert_channel({
                    "id": channel_id,
                    "name": "Lock Reload",
                    "cookies": [
                        {"name": "SAPISID", "value": "sap-val", "domain": ".youtube.com", "path": "/"},
                        {"name": "__Secure-1PSIDTS", "value": "rotated-after-lock", "domain": ".youtube.com", "path": "/"},
                    ],
                })
                stale_channel = SimpleNamespace(
                    id=channel_id,
                    role="CREATOR_CHANNEL_ROLE_TYPE_OWNER",
                    delegated_session_id="del-1",
                    challenge="ch-1",
                    botguardResponse="bg-1",
                    cookies=[
                        {"name": "SAPISID", "value": "sap-val", "domain": ".youtube.com", "path": "/"},
                        {"name": "__Secure-1PSIDTS", "value": "stale-before-lock", "domain": ".youtube.com", "path": "/"},
                    ],
                    cookie_string=lambda: "; ".join(
                        f"{c['name']}={c['value']}" for c in stale_channel.cookies
                    ),
                    studio_context={},
                    session_token="",
                    session_token_updated_at=0,
                )
                seen_cookies = []

                def fake_post(url, headers=None, **_kwargs):
                    seen_cookies.append(headers.get("cookie", ""))
                    if "/att/esr" in url:
                        return SimpleNamespace(status_code=200, json=lambda: {"ctx": "att"})
                    if "get_web_reauth_url" in url:
                        return SimpleNamespace(status_code=200, json=lambda: {"encodedReauthProofToken": "p", "sessionRiskCtx": "r"})
                    return SimpleNamespace(status_code=200, json=lambda: {"sessionToken": "tok-lock"})

                with (
                    patch("src.channel_store.channel_store", store),
                    patch("src.module.base.post_with_stop", side_effect=fake_post),
                ):
                    token = module._get_session_token(stale_channel)

                self.assertEqual(token, "tok-lock")
                self.assertTrue(all("rotated-after-lock" in c for c in seen_cookies))
            finally:
                store.conn.close()

    def test_session_keeper_defaults_has_session_renew_now_and_empty_email_fallback(self):
        import tempfile
        from pathlib import Path
        from src.channel_store import ChannelStore
        from src.session_keeper import SessionKeeper

        self.assertEqual(SessionKeeper.VISIT_INTERVAL, 480.0)
        self.assertEqual(SessionKeeper.VISIT_SETTLE, 15.0)
        self.assertEqual(SessionKeeper.POLL, 5.0)

        cookies_v1 = [
            {"name": "SID", "value": "sid-fallback-1234567890", "domain": ".youtube.com", "path": "/"},
            {"name": "SAPISID", "value": "sap-f", "domain": ".youtube.com", "path": "/"},
            {"name": "__Secure-1PSIDTS", "value": "ts-1", "domain": ".youtube.com", "path": "/", "expirationDate": 1800000000.0},
        ]
        cookies_v2 = [
            {"name": "SID", "value": "sid-fallback-1234567890", "domain": ".youtube.com", "path": "/"},
            {"name": "SAPISID", "value": "sap-f", "domain": ".youtube.com", "path": "/"},
            {"name": "__Secure-1PSIDTS", "value": "ts-2", "domain": ".youtube.com", "path": "/", "expirationDate": 1900000000.0},
        ]

        with tempfile.TemporaryDirectory() as directory:
            store = ChannelStore(Path(directory) / "channels.db")
            keeper = SessionKeeper(store)
            try:
                store.init_db()
                store.upsert_channel({"id": "UC_RN", "name": "RN", "cookies": cookies_v1})
                driver = Mock()
                driver.current_url = "https://studio.youtube.com/"
                driver.get_cookies.return_value = cookies_v2

                with patch("src.session_keeper.unregister_driver"):
                    adopted = keeper.adopt("", driver, ["UC_RN"], cookies_v1)
                self.assertTrue(adopted)
                self.assertTrue(keeper.has_session("UC_RN"))
                self.assertIn("sid:sid-fallback-123", keeper.emails()[0])

                with patch("src.session_keeper.time.sleep"):
                    self.assertTrue(keeper.renew_now("UC_RN"))
                self.assertEqual(
                    {c["name"]: c["value"] for c in store.get_channel("UC_RN")["cookies"]}["__Secure-1PSIDTS"],
                    "ts-2",
                )
            finally:
                keeper.close()
                store.conn.close()

    def test_keep_if_device_bound_detects_cdp_google_domain_psidrts(self):
        from src.channel_scanner import ChannelFetcher

        fetcher = ChannelFetcher()
        driver = Mock()
        driver.get_cookies.return_value = [
            {"name": "SID", "value": "yt-sid", "domain": ".youtube.com", "path": "/"},
            {"name": "SAPISID", "value": "yt-sap", "domain": ".youtube.com", "path": "/"},
        ]
        driver.execute_cdp_cmd.return_value = {
            "cookies": [
                {"name": "__Secure-1PSIDRTS", "value": "bound-token", "domain": ".google.com", "path": "/"}
            ]
        }
        fetcher.driver = driver
        with (
            patch("src.channel_scanner.unregister_driver"),
            patch("src.channel_scanner.session_keeper.adopt", return_value=True) as adopt,
        ):
            kept = fetcher._keep_if_device_bound("owner@example.com", ["UC_CDP"])

        self.assertTrue(kept)
        adopt.assert_called_once()
        saved_cookies = adopt.call_args.args[3]
        self.assertTrue(all(
            str(c.get("domain") or "").lstrip(".").endswith("youtube.com")
            for c in saved_cookies
        ))
        self.assertIsNone(fetcher.driver)

    def test_mint_session_token_refreshes_on_401_with_kept_browser_ignoring_cooldown(self):
        channel_id = "kept-browser-401-test"
        self.addCleanup(IModule.invalidate_session_token_cache, channel_id)
        module = IModule()
        IModule._record_browser_refresh(channel_id)
        old = SimpleNamespace(
            id=channel_id, role="OWNER", delegated_session_id="del-1",
            challenge="old-ch", botguardResponse="old-bg",
            cookies=[{"name": "SAPISID", "value": "sap-1", "domain": ".youtube.com"}],
            cookie_string=lambda: "SAPISID=sap-1",
            studio_context={},
            session_token="", session_token_updated_at=0,
        )
        fresh = SimpleNamespace(
            id=channel_id, role="OWNER", delegated_session_id="del-1",
            challenge="fresh-ch", botguardResponse="fresh-bg",
            cookies=[{"name": "SAPISID", "value": "sap-2", "domain": ".youtube.com"}],
            cookie_string=lambda: "SAPISID=sap-2",
            studio_context={},
            session_token="", session_token_updated_at=0,
        )
        responses = [
            SimpleNamespace(status_code=200, json=lambda: {"ctx": "old-ctx"}),
            SimpleNamespace(status_code=401, json=lambda: {"error": {"message": "unauthenticated"}}),
            SimpleNamespace(status_code=200, json=lambda: {"ctx": "fresh-ctx"}),
            SimpleNamespace(status_code=200, json=lambda: {"encodedReauthProofToken": "p", "sessionRiskCtx": "r"}),
            SimpleNamespace(status_code=200, json=lambda: {"sessionToken": "tok-after-kept-refresh"}),
        ]
        with (
            patch("src.session_keeper.session_keeper.has_session", return_value=True),
            patch("src.module.base.post_with_stop", side_effect=responses),
            patch("src.channel_refresh.refresh_challenge_and_botguard") as refresh,
            patch("src.module.base.get_channels_info", return_value=fresh),
        ):
            token = module._get_session_token(old)

        self.assertEqual(token, "tok-after-kept-refresh")
        refresh.assert_called_once_with(channel_id)


if __name__ == "__main__":
    unittest.main()
