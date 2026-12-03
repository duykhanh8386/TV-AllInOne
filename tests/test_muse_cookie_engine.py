from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from src.muse_cookie_engine import (
    DEFAULT_MUSE_PROMPT,
    MuseAccountExhaustedError,
    MuseAccountExpiredError,
    MuseCookieAccount,
    MuseCookieAccountStore,
    MuseCookieVideoGenerator,
    extract_email_from_text_or_cookies,
    is_muse_disconnected_text,
    is_muse_quota_exhausted,
    query_fresh_muse_videos,
    parse_muse_cookies,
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


if __name__ == "__main__":
    unittest.main()
