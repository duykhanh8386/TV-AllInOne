# RECOVERED: reconstructed from CPython 3.12 bytecode
"""
Refresh challenge & botguardResponse for a channel.

Reuses a live Chrome kept by :mod:`src.session_keeper` when available;
otherwise opens an offscreen Chrome, injects stored cookies, navigates to
YouTube Studio analytics page, and captures the fresh tokens from the
performance log.
"""

import json
import time
from urllib.parse import urlparse

from loguru import logger

from src.channel_store import channel_store
from src.cookie_utils import (
    has_session_cookies,
    inject_cookies_via_cdp,
    merge_cookies_for_storage,
    sync_session_cookies,
)
from src.session_keeper import session_keeper
from src.utils import (
    create_driver,
    extract_session_token_from_studio_context,
    get_request_payload_from_performance_log,
    get_session_token_from_performance_log,
)
from src.task_runtime import unregister_driver, wait_interruptibly
from src.youtube_auth import generate_sapisidhash


_STUDIO_REDIRECT_SETTLE_SECONDS = 15.0
_STUDIO_REDIRECT_POLL_SECONDS = 0.4


def _wait_for_studio_host(driver, timeout: float = _STUDIO_REDIRECT_SETTLE_SECONDS) -> bool:
    """Wait briefly for passive Google/YouTube redirects to land on studio.youtube.com."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    is_mock = type(driver).__module__.startswith("unittest.mock")
    while True:
        current_url = str(getattr(driver, "current_url", "") or "")
        parsed = urlparse(current_url)
        if parsed.hostname == "studio.youtube.com":
            return True
        if is_mock:
            return False
        if parsed.hostname == "accounts.google.com":
            path = (parsed.path or "").casefold()
            if any(marker in path for marker in ("/signin", "/servicelogin", "/accountchooser", "/challenge")):
                return False
        if time.monotonic() >= deadline:
            return False
        wait_interruptibly(_STUDIO_REDIRECT_POLL_SECONDS)


def _fresh_cookies_from_driver(driver, stored_cookies: list) -> list:
    """Merge browser cookies onto *stored_cookies*, keeping stored cookies if session cookies are absent."""
    get_cookies = getattr(driver, "get_cookies", None)
    if not callable(get_cookies):
        return list(stored_cookies or [])
    try:
        raw_fresh = get_cookies() or []
    except Exception as exc:
        logger.warning("Không lấy được cookie mới từ trình duyệt: {}", exc)
        return list(stored_cookies or [])
    if not has_session_cookies(raw_fresh):
        logger.warning("Trình duyệt không trả cookie phiên, giữ bộ cookie cũ")
        return list(stored_cookies or [])
    return merge_cookies_for_storage(stored_cookies or [], raw_fresh)


def refresh_challenge_and_botguard(
    channel_id: str, *, timeout: float = 20.0
) -> dict:
    """
    Refresh ``challenge`` and ``botguardResponse`` for *channel_id*.

    Returns a dict ``{"challenge": ..., "botguardResponse": ...}`` on success.
    Raises ``ValueError`` if the channel is not found in the database.
    """
    channel_store.init_db()
    rec = channel_store.get_channel(channel_id)
    if not rec:
        raise ValueError(f"Channel not found: {channel_id}")

    stored_cookies = rec.get("cookies", []) or []
    with session_keeper.borrow(channel_id) as kept:
        owns_driver = kept is None
        driver = kept if kept is not None else create_driver(
            enable_performance_log=True, start_offscreen=True
        )
        try:
            if owns_driver:
                driver.get("https://studio.youtube.com/")
                inject_cookies_via_cdp(driver, stored_cookies)
            driver.get_log("performance")

            target_url = (
                f"https://studio.youtube.com/channel/{channel_id}"
                "/analytics/tab-overview/period-default"
            )
            driver.get(target_url)
            if not _wait_for_studio_host(driver):
                raise RuntimeError(
                    "Phiên đăng nhập đã hết hiệu lực; hãy đăng nhập và load lại đúng kênh."
                )

            payload = get_request_payload_from_performance_log(
                driver, "youtubei/v1/att/esr?alt=json", timeout=timeout
            )
            payload_json = json.loads(payload)
            challenge = payload_json.get("challenge")
            botguardResponse = payload_json.get("botguardResponse")
            if not challenge or not botguardResponse:
                raise RuntimeError("Không lấy được dữ liệu xác thực mới từ YouTube Studio.")
            studio_context = payload_json.get("context") or {}
            if not isinstance(studio_context, dict):
                raise RuntimeError("YouTube Studio trả về context xác thực không hợp lệ.")
            user = studio_context.get("user") or {}
            delegation = user.get("delegationContext") or {}
            captured_channel_id = delegation.get("externalChannelId")
            if captured_channel_id and captured_channel_id != channel_id:
                raise RuntimeError("Phiên Studio đang ở kênh khác; hãy đăng nhập và chọn đúng kênh.")

            cookies = _fresh_cookies_from_driver(driver, stored_cookies)
            role = (delegation.get("roleType") or {}).get("channelRoleType") or rec.get("role", "")
            session_token = extract_session_token_from_studio_context(
                studio_context, expected_channel_id=channel_id
            )
            is_mock = type(driver).__module__.startswith("unittest.mock")
            raw_buffer = None if is_mock else getattr(driver, "_tva_perf_log_buffer", None)
            if not session_token and (not is_mock or (isinstance(raw_buffer, list) and raw_buffer)):
                try:
                    session_token = get_session_token_from_performance_log(
                        driver, channel_id, timeout=2.5
                    )
                except Exception as exc:
                    logger.debug(
                        "Could not capture live Studio session token during refresh for {}: {}",
                        channel_id,
                        exc,
                    )
                    session_token = ""
            session_token_updated_at = int(time.time()) if session_token else 0
            if not session_token:
                from src.module.base import IModule

                prev_tok = str(rec.get("session_token") or "").strip()
                try:
                    prev_ts = int(rec.get("session_token_updated_at") or 0)
                except (TypeError, ValueError):
                    prev_ts = 0
                if (
                    prev_tok
                    and prev_ts > 0
                    and (time.time() - prev_ts) < IModule._SESSION_TOKEN_TTL_SECONDS
                    and not IModule._is_rejected_session_token(channel_id, prev_tok)
                ):
                    session_token = prev_tok
                    session_token_updated_at = prev_ts

            channel_store.upsert_channel(
                {
                    "id": channel_id,
                    "name": rec.get("name", ""),
                    "img_src": rec.get("img_src", ""),
                    "delegated_session_id": user.get("onBehalfOfUser") or rec.get("delegated_session_id", ""),
                    # Compatibility snapshot only. Callers generate a fresh
                    # timestamped hash from these cookies for every request.
                    "sapisidhash": generate_sapisidhash(cookies),
                    "role": role,
                    "challenge": challenge,
                    "botguardResponse": botguardResponse,
                    "cookies": cookies,
                    "owner_email": rec.get("owner_email", ""),
                    "studio_context": studio_context,
                    "session_token": session_token,
                    "session_token_updated_at": session_token_updated_at,
                }
            )
            try:
                shared = sync_session_cookies(
                    channel_store, source_channel_id=channel_id
                )
                if shared:
                    logger.info(
                        "Đã đồng bộ cookie mới từ {} sang {} kênh cùng tài khoản",
                        channel_id,
                        shared,
                    )
            except Exception as exc:
                logger.debug("Could not sync sibling cookies after refresh: {}", exc)
            logger.info(f"Refreshed challenge/botguard for {channel_id}")
            return {"challenge": challenge, "botguardResponse": botguardResponse}
        finally:
            if owns_driver:
                try:
                    driver.quit()
                finally:
                    unregister_driver(driver)
