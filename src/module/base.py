# RECOVERED: depyo output corrected from CPython 3.12 disassembly
import base64
import json
from copy import deepcopy
import threading
import time
from abc import ABC
import requests
from loguru import logger
from src.module.model import ChannelInfo, Video, VideoType, extract_video_view_count
from src.utils import get_channels_info
from src.task_runtime import TaskStopped, post_with_stop, wait_interruptibly
from src.youtube_auth import (
    MissingSapisidCookieError,
    generate_sapisidhash,
    sapisid_cookie_fingerprint,
    studio_authorization_header,
)
from src.cookie_utils import (
    merge_requests_response_cookies,
    sync_session_cookies,
    youtube_cookie_header_string,
)
from src.video_publishing import copyright_check_status, restriction_details


_ROLE_TYPE_ENUM = {
    "CREATOR_CHANNEL_ROLE_TYPE_OWNER": 8,
}


def serialized_delegation_context(channel_id: str, role: str = "") -> str:
    """Encode Base64 protobuf {2: channel_id, 5: {1: role_enum}} expected by Studio."""
    clean_id = str(channel_id or "").strip()
    if not clean_id:
        return ""
    cid = clean_id.encode("utf-8")
    if len(cid) > 127:
        return ""
    data = b"\x12" + bytes([len(cid)]) + cid
    role_enum = _ROLE_TYPE_ENUM.get(str(role or "").strip())
    if role_enum is not None:
        data += b"\x2a\x02\x08" + bytes([role_enum])
    return base64.b64encode(data).decode("ascii")


class YouTubeRequestError(RuntimeError):
    """A sanitized YouTube HTTP/response error which preserves its status code."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        response_excerpt: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response_excerpt = response_excerpt


def _safe_response_excerpt(response: requests.Response) -> str:
    try:
        payload = response.json()
        message = payload.get("error", {}).get("message", "") if isinstance(payload, dict) else ""
    except (ValueError, AttributeError):
        message = ""
    # Never copy an arbitrary response body into exceptions: those exceptions are
    # logged by the polling layer and the body is not guaranteed to be secret-free.
    return str(message or "").strip()[:500]


def _response_json_or_error(response: requests.Response, action: str) -> dict:
    excerpt = _safe_response_excerpt(response)
    if response.status_code != 200:
        suffix = f": {excerpt}" if excerpt else ""
        raise YouTubeRequestError(
            f"YouTube {action} failed (HTTP {response.status_code}){suffix}",
            status_code=response.status_code,
            response_excerpt=excerpt,
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise YouTubeRequestError(
            f"YouTube {action} returned invalid JSON",
            status_code=response.status_code,
            response_excerpt=excerpt,
        ) from exc
    if not isinstance(payload, dict):
        raise YouTubeRequestError(
            f"YouTube {action} returned an unexpected response",
            status_code=response.status_code,
            response_excerpt=excerpt,
        )
    return payload


def studio_video_from_payload(video):
    thumbnails = (video.get("thumbnailDetails") or {}).get("thumbnails") or [{}]
    audio_language = video.get("audioLanguage") or ""
    if isinstance(audio_language, dict):
        audio_language = audio_language.get("languageCode") or ""
    return Video(
        id=video.get("videoId", ""), channel_id=video.get("channelId", ""),
        title=video.get("title", ""), description=video.get("description", ""),
        duration_ms=video.get("videoDurationMs", 0), thumbnail=thumbnails[0].get("url", ""),
        thumbnail_details=video.get("thumbnailDetails") or {},
        thumbnail_editor_state=video.get("thumbnailEditorState") or {},
        video_status=video.get("status", ""), audio_language=str(audio_language).strip(),
        privacy=video.get("privacy", ""), draft_status=video.get("draftStatus", ""),
        scheduled_publishing_details=video.get("scheduledPublishingDetails", ""),
        scheduled_creator_visibility=video.get("scheduledCreatorVisibility", ""),
        visibility=video.get("visibility", ""), time_created_seconds=video.get("timeCreatedSeconds", ""),
        time_published_seconds=video.get("timePublishedSeconds", ""),
        restriction_details=restriction_details(video), copyright_check_status=copyright_check_status(video),
        video_stream_url=str(video.get("videoStreamUrl") or ""),
        view_count=extract_video_view_count(video),
    )


class IModule(ABC):
    EATS = "AXAuXyagZ24uKnNz0kYZbLTt32KGDRxhKqK2ns7At7Rkxw4UXW19g-oH1ng4py8No7EiqwNid9eQAFhJ7_8XJFiitSaWQdlXlG7nmJStO8tVWrrAAQ=="; CLIENT_SCREEN_NONCE = "8Z1g2AhnbTXfVuBp"; CHALLENGE = "a=6&a2=3&b=UAAoAmaAwwDIrKcvn9_rgzH-Jr4&c=1746756602&d=62&e3=UCAICychz3FdwEAyD6Rv-IRQ&c1a=1&hh=PSyUV3k8pO-Z9_6qmFQtKyKipjuIekgJtEtZvvmqpn0"; BOT_GUARD_RESPONSE = "$euU55b1RAAbvRbg0z0XewMv_S0uMtXGnADQBEArZ1HMQG4pgLXVbdPcdDixwJ1GZIjKtUDtG9tZmNJbg9W0ElVuifwYo-lT9CfcGMbryngAAACzOAAAA8fQBB-IASY3N5JAhIeAY5HKAdoI0yEECI_IJZ-vRui2z4nzlEoLB50R2iz607ou69KS463F-Ncivzmqmrurv2jJXSyl-d0TbLu7WaW-WEbsFBG4ZglwEBE_ccLro1tMinuYe2g0-E842CWJroVmf6sc716sKgXbH8XKn5WXsRjXqeuVHSZ8g-ds5FQLBMCLVRU7zVhpijepG729n8mztRnv3IuDL4sWycDhphf0IyIxPhQ_vVeuwX9En5nue0pZjeNetiMIFmI1acJDq474vIS9dU6XDknDze6gN0QbjXWrsYMYyO1zj5sMiLShfljFfCp7dp2f0LHOmAPGJdklHWgMXIYOmZW2wDi5FmcZBK12hx4YUrtMxXtXv1l6BJftZCzR0apgb5kDcR56jtHzxQCGp4kaNPV5SLO4oUV7vlkUCL2yc_a9seNhRnDeIM3ToQYRv7M1nQpPDfeiFaP4-X3WtlvdNFit_0UQV8BYImVdnnTdulniHz2roAg3PoMhtLT0QFUE5UfE6gupz1A35kHrb9UAqMtAgC0JSEI9Hn2m64wviQH5YyOoYlxNIGYz7vFGDqXX_yquJ57zosGcmgGwPulJjh_cUOBXjnwGRFAgTdvHkaIcwQNmWdJUWT4yxhy7-9AsLAravJUjygijZfajXrVEd9Dhv2GvyKSDGO_8WCunYImbXNy6bjfdO31HD9B0Bb9Yaqsyq3TFlUy1giqhdDJKRVZ2fQpjIKApaXITB-uLJQfleS6VVCKeMfwrtty056wlNQVuWuaQ8-XqDgOJclKHt8wOEMSEBEpwVc5ocBjEZ-wBLiorr7G1q66Ulp-HF4_Iwh7xUULUhH1M5FupXG93XQY9AR1M-MWeqQ07AIJ7FKGthd0wLuTavQ-1xQrymxWULSIuyaC7hpQxf1cIVh7EE2YrOhKVBowEe1LnFCUgCGXPBOd9TrQnkGLyKcYAOwzWdII7Zl5RPfHmPLUyk-niJ1Ygey4Dhmxzv9g8udrOvGr9mZDtIjKr-1z1cl-W2lDXWuRjfiRYNgOhPQOCXq21ULvlEOtR-9C2EVIABVXd14rGtJzsuXUwnr6CD29Odm64nbRPCa3leXuz1pOR1QOi0984sblJ0B_lRIGiXVd4RoUewatihEyzSGg2MFV1k2CdYrxK_yfv0hCHWc-JmixNmWFjXp7PrQvD3NMWZlb5Wb9J1mgl6nnxT7gPGo07xvYpiRBRwA6HU7QFcnP7yYsekWGXte5Sk3QJsu2m1lWpp-R9jiqpfw6Qf8zjwDVgbjXaq7pkrCyJIZeiBgDEWow2IbKa0GlRPuvmxLj3QToOjqCCqCXAtRiYGJzeyH0dd6HdIaJckCHYE1KiWp1SifXILE9TwQs2izR55MteVSZ_D9k3n0GBNnJXhUv5LREKWCFo5i0IgFMIFUEYA9uAaA_KPIxbfNYwy5VL6GvHFctg8RdHvZb6-ZYpieMTnkT2srMF20Yh148zsAIoZ3Z6J6upgwljNeHqOUXYVtIORaPUt7Sq54x67YZ7eVKU1-eA-qpqqAJ9jfTXjalxYRe2RbScWuluGr7lfL4vT5CL_ySttj-4doOtBJgVW4YRkhKjicZpBZg_uZizhgzB3Q7Q"
    pass

    _SESSION_TOKEN_TTL_SECONDS = 6 * 60 * 60.0
    _BROWSER_REFRESH_COOLDOWN_SECONDS = 15 * 60.0
    _ACCOUNT_REAUTH_MIN_INTERVAL_SECONDS = 2.0
    _SESSION_TOKEN_FUTURE_SKEW_SECONDS = 60.0
    _MAX_REJECTED_TOKENS_PER_CHANNEL = 16
    _SESSION_TOKEN_CACHE: dict[tuple[str, ...], tuple[str, float]] = {}
    _SESSION_TOKEN_CACHE_LOCK = threading.RLock()
    _SESSION_TOKEN_FETCH_LOCKS: dict[tuple[str, ...], threading.Lock] = {}
    _ACCOUNT_REAUTH_LOCKS: dict[str, threading.Lock] = {}
    _ACCOUNT_REAUTH_LAST: dict[str, tuple[str, float]] = {}
    _LAST_BROWSER_REFRESH_AT: dict[str, float] = {}
    _REJECTED_SESSION_TOKENS: dict[str, list[str]] = {}

    @classmethod
    def _session_token_cache_key(cls, channel_info) -> tuple[str, ...]:
        return (
            str(getattr(channel_info, "id", "") or ""),
            sapisid_cookie_fingerprint(
                getattr(channel_info, "cookies", None)
            ),
            str(getattr(channel_info, "challenge", "") or ""),
            str(getattr(channel_info, "botguardResponse", "") or ""),
            str(getattr(channel_info, "delegated_session_id", "") or ""),
            str(getattr(channel_info, "role", "") or ""),
            json.dumps(getattr(channel_info, "studio_context", {}) or {}, sort_keys=True),
        )

    @classmethod
    def _is_rejected_session_token(cls, channel_id: str, token: str) -> bool:
        clean_channel_id = str(channel_id or "").strip()
        clean_token = str(token or "").strip()
        if not clean_channel_id or not clean_token:
            return False
        with cls._SESSION_TOKEN_CACHE_LOCK:
            return clean_token in cls._REJECTED_SESSION_TOKENS.get(clean_channel_id, ())

    @classmethod
    def _cached_session_token(cls, key: tuple[str, ...]) -> str | None:
        with cls._SESSION_TOKEN_CACHE_LOCK:
            cached = cls._SESSION_TOKEN_CACHE.get(key)
            if cached is None:
                return None
            token, created_at = cached
            if time.monotonic() - created_at >= cls._SESSION_TOKEN_TTL_SECONDS:
                cls._SESSION_TOKEN_CACHE.pop(key, None)
                return None
            channel_id = key[0] if key else ""
            if channel_id and token in cls._REJECTED_SESSION_TOKENS.get(channel_id, ()):
                cls._SESSION_TOKEN_CACHE.pop(key, None)
                return None
            return token

    @classmethod
    def _persisted_session_token(cls, channel_info) -> tuple[str, float] | None:
        channel_id = str(getattr(channel_info, "id", "") or "").strip()
        token = str(getattr(channel_info, "session_token", "") or "").strip()
        if not token:
            return None
        if cls._is_rejected_session_token(channel_id, token):
            return None
        try:
            updated_at = int(getattr(channel_info, "session_token_updated_at", 0) or 0)
        except (TypeError, ValueError):
            return None
        if updated_at <= 0:
            return None
        age = time.time() - updated_at
        if age < -cls._SESSION_TOKEN_FUTURE_SKEW_SECONDS:
            return None
        if age >= cls._SESSION_TOKEN_TTL_SECONDS:
            return None
        return token, time.monotonic() - max(0.0, age)

    @classmethod
    def _has_cached_session_token(cls, channel_info) -> bool:
        key = cls._session_token_cache_key(channel_info)
        if cls._cached_session_token(key):
            return True
        return cls._persisted_session_token(channel_info) is not None

    @classmethod
    def _persist_session_token(
        cls,
        channel_id: str,
        session_token: str,
        *,
        updated_at: int | None = None,
    ) -> None:
        clean_channel_id = str(channel_id or "").strip()
        if not clean_channel_id:
            return
        try:
            from src.channel_store import channel_store

            if channel_store.is_initialized():
                channel_store.set_session_token(
                    clean_channel_id, session_token, updated_at=updated_at
                )
        except Exception as exc:
            logger.debug(
                "Could not persist Studio session token for {}: {}",
                clean_channel_id,
                exc,
            )

    @classmethod
    def _store_session_token(
        cls,
        channel_info,
        session_token: str,
        *,
        original_cache_key: tuple[str, ...] | None = None,
        created_at: float | None = None,
        updated_at: int | None = None,
    ) -> str:
        channel_id = str(getattr(channel_info, "id", "") or "").strip()
        clean_token = str(session_token or "").strip()
        if not clean_token:
            return ""
        monotonic_ts = time.monotonic() if created_at is None else created_at
        refreshed_cache_key = cls._session_token_cache_key(channel_info)
        with cls._SESSION_TOKEN_CACHE_LOCK:
            if original_cache_key is not None:
                cls._SESSION_TOKEN_CACHE[original_cache_key] = (
                    clean_token,
                    monotonic_ts,
                )
            cls._SESSION_TOKEN_CACHE[refreshed_cache_key] = (
                clean_token,
                monotonic_ts,
            )
            rejected = cls._REJECTED_SESSION_TOKENS.get(channel_id)
            if rejected and clean_token in rejected:
                rejected.remove(clean_token)
                if not rejected:
                    cls._REJECTED_SESSION_TOKENS.pop(channel_id, None)
        if updated_at is None and hasattr(channel_info, "session_token_updated_at"):
            persisted_ts = int(time.time())
        else:
            persisted_ts = updated_at
        try:
            if hasattr(channel_info, "session_token"):
                channel_info.session_token = clean_token
            if hasattr(channel_info, "session_token_updated_at") and persisted_ts is not None:
                channel_info.session_token_updated_at = int(persisted_ts)
        except (AttributeError, TypeError):
            pass
        cls._persist_session_token(channel_id, clean_token, updated_at=persisted_ts)
        return clean_token

    @classmethod
    def _session_token_fetch_lock(
        cls, key: tuple[str, ...]
    ) -> threading.Lock:
        with cls._SESSION_TOKEN_CACHE_LOCK:
            return cls._SESSION_TOKEN_FETCH_LOCKS.setdefault(key, threading.Lock())

    @classmethod
    def _account_reauth_lock(cls, account_fingerprint: str) -> threading.Lock:
        with cls._SESSION_TOKEN_CACHE_LOCK:
            return cls._ACCOUNT_REAUTH_LOCKS.setdefault(
                account_fingerprint, threading.Lock()
            )

    @classmethod
    def _can_run_browser_refresh(cls, channel_id: str) -> bool:
        clean_channel_id = str(channel_id or "").strip()
        with cls._SESSION_TOKEN_CACHE_LOCK:
            last_at = cls._LAST_BROWSER_REFRESH_AT.get(clean_channel_id)
            if last_at is None:
                return True
            return (time.monotonic() - last_at) >= cls._BROWSER_REFRESH_COOLDOWN_SECONDS

    @classmethod
    def _record_browser_refresh(cls, channel_id: str) -> None:
        clean_channel_id = str(channel_id or "").strip()
        if not clean_channel_id:
            return
        with cls._SESSION_TOKEN_CACHE_LOCK:
            cls._LAST_BROWSER_REFRESH_AT[clean_channel_id] = time.monotonic()

    @classmethod
    def invalidate_session_token_cache(
        cls,
        channel_id: str,
        *,
        rejected_token: str = "",
        clear_browser_cooldown: bool = True,
        clear_persisted: bool = True,
    ) -> None:
        """Remove cached session tokens for one channel before a real check."""
        clean_channel_id = str(channel_id or "").strip()
        clean_rejected = str(rejected_token or "").strip()
        with cls._SESSION_TOKEN_CACHE_LOCK:
            for key in list(cls._SESSION_TOKEN_CACHE):
                if key and key[0] == clean_channel_id:
                    cls._SESSION_TOKEN_CACHE.pop(key, None)
            if clean_rejected:
                rejected = cls._REJECTED_SESSION_TOKENS.setdefault(
                    clean_channel_id, []
                )
                if clean_rejected not in rejected:
                    rejected.append(clean_rejected)
                if len(rejected) > cls._MAX_REJECTED_TOKENS_PER_CHANNEL:
                    del rejected[: len(rejected) - cls._MAX_REJECTED_TOKENS_PER_CHANNEL]
            elif clear_browser_cooldown:
                cls._REJECTED_SESSION_TOKENS.pop(clean_channel_id, None)
            if clear_browser_cooldown:
                cls._LAST_BROWSER_REFRESH_AT.pop(clean_channel_id, None)
        if clear_persisted and clean_channel_id:
            try:
                from src.channel_store import channel_store

                if channel_store.is_initialized():
                    channel_store.clear_session_token(clean_channel_id)
            except Exception as exc:
                logger.debug(
                    "Could not clear persisted Studio session token for {}: {}",
                    clean_channel_id,
                    exc,
                )

    @staticmethod
    def _response_indicates_expired_session_token(response) -> bool:
        status_code = getattr(response, "status_code", None)
        if status_code == 401:
            return True
        if status_code not in {400, 403}:
            return False
        try:
            payload = response.json()
        except (ValueError, AttributeError):
            return False
        if not isinstance(payload, dict):
            return False
        error = payload.get("error")
        if not isinstance(error, dict):
            return False
        message = str(error.get("message") or "").casefold()
        if "channel not permitted" in message:
            return False
        status = str(error.get("status") or "").strip().upper()
        if status == "UNAUTHENTICATED":
            return True
        return any(
            marker in message
            for marker in (
                "session token",
                "sessioninfo",
                "unauthenticated",
                "invalid authentication",
                "reauth",
            )
        )

    @classmethod
    def _absorb_response_cookies(cls, channel_info, response) -> None:
        """Merge rotated Set-Cookie values from a Studio HTTP response into storage."""
        if channel_info is None or response is None:
            return
        try:
            merged = merge_requests_response_cookies(
                getattr(channel_info, "cookies", None) or [],
                response,
            )
            if not merged:
                return
            try:
                channel_info.cookies = merged
            except (AttributeError, TypeError):
                pass
            channel_id = str(getattr(channel_info, "id", "") or "").strip()
            if not channel_id:
                return
            from src.channel_store import channel_store

            if channel_store.is_initialized():
                channel_store.update_channel_cookies(
                    channel_id,
                    merged,
                    sapisidhash=generate_sapisidhash(merged),
                )
                try:
                    sync_session_cookies(channel_store, source_channel_id=channel_id)
                except Exception:
                    pass
        except Exception as exc:
            logger.debug(
                "Could not absorb rotated Studio cookies for {}: {}",
                getattr(channel_info, "id", ""),
                exc,
            )

    def _probe_session_token(self, channel_info, session_token: str) -> bool:
        """Verify a session token with a cheap read instead of triggering reauth."""
        clean_token = str(session_token or "").strip()
        if not clean_token:
            return False
        try:
            context = self._current_studio_context(channel_info, clean_token)
            headers = {
                "origin": "https://studio.youtube.com",
                "user-agent": (
                    context.get("client", {}).get("userAgent")
                    or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36"
                ),
                "cookie": channel_info.cookie_string(),
                "content-type": "application/json",
                "authorization": studio_authorization_header(channel_info.cookies),
            }
            payload = {
                "filter": {
                    "and": {
                        "operands": [
                            {"channelIdIs": {"value": channel_info.id}}
                        ]
                    }
                },
                "order": "VIDEO_ORDER_DISPLAY_TIME_DESC",
                "pageSize": 1,
                "mask": {"videoId": True},
                "context": context,
            }
            response = post_with_stop(
                url="https://studio.youtube.com/youtubei/v1/creator/list_creator_videos?alt=json",
                headers=headers,
                json=payload,
            )
            self._absorb_response_cookies(channel_info, response)
        except TaskStopped:
            raise
        except Exception as exc:
            logger.debug(
                "Session token probe failed for channel={}: {}",
                getattr(channel_info, "id", ""),
                exc,
            )
            return False
        if getattr(response, "status_code", None) != 200:
            return False
        try:
            body = response.json()
        except (ValueError, AttributeError):
            return False
        return isinstance(body, dict) and not body.get("error")

    def _post_studio_with_token_retry(
        self,
        channel_info,
        build_request,
        *,
        session=None,
        params=None,
        post_fn=None,
    ):
        """Send a Studio POST and refresh once if a cached token was rejected."""
        sender = post_fn or post_with_stop
        used_cached = self._has_cached_session_token(channel_info)
        token = self._get_session_token(channel_info)
        url, headers, payload = build_request(channel_info, token)
        kwargs = {"headers": headers, "json": payload}
        if session is not None:
            kwargs["session"] = session
        if params is not None:
            kwargs["params"] = params
        response = sender(url, **kwargs)
        self._absorb_response_cookies(channel_info, response)
        if not (used_cached and self._response_indicates_expired_session_token(response)):
            return response

        channel_id = str(getattr(channel_info, "id", "") or "").strip()
        logger.info(
            "Cached Studio session token rejected (HTTP {}); refreshing once for channel={}",
            getattr(response, "status_code", None),
            channel_id,
        )
        self.invalidate_session_token_cache(
            channel_id,
            rejected_token=token,
            clear_browser_cooldown=False,
        )
        active_channel = channel_info
        fresh_token = self._get_session_token(active_channel)
        if not fresh_token or fresh_token == token:
            return response
        try:
            from src.channel_store import channel_store

            if channel_store.is_initialized():
                reloaded = get_channels_info(channel_id)
                if reloaded is not None:
                    active_channel = reloaded
        except Exception:
            pass
        url, headers, payload = build_request(active_channel, fresh_token)
        retry_kwargs = {"headers": headers, "json": payload}
        if session is not None:
            retry_kwargs["session"] = session
        if params is not None:
            retry_kwargs["params"] = params
        retry_response = sender(url, **retry_kwargs)
        self._absorb_response_cookies(active_channel, retry_response)
        return retry_response

    def _list_videos(self, channel_id: str, video_type: VideoType, limit: int=50) -> list[Video]:
        channel_info = get_channels_info(channel_id)

        def build_request(active_channel, session_token: str):
            cookie_string = (
                active_channel.cookie_string()
                if callable(getattr(active_channel, "cookie_string", None))
                else youtube_cookie_header_string(active_channel.cookies)
            )
            payload = {"filter": {"and": {"operands": [{"channelIdIs": {"value": active_channel.id}},
    {"and": {"operands": [{"or": {"operands": [{"and": {"operands": [{"privacyIs": {"value": video_type.value}},
    {"not": {"operand": {"isDraft": {}}}},
    {"not": {"operand": {"isScheduledToBePublic": {}}}}]}}]}},
    {"and": {"operands": [{"videoOriginIs": {"value": "VIDEO_ORIGIN_UPLOAD"}},
    {"not": {"operand": {"contentTypeIs": {"value": "CREATOR_CONTENT_TYPE_SHORTS"}}}}]}},
    {"not": {"operand": {"tvfilmTypeIs": {"value": "VIDEO_TVFILM_TYPE_MOVIE"}}}},
    {"not": {"operand": {"tvfilmTypeIs": {"value": "VIDEO_TVFILM_TYPE_EPISODE"}}}},
    {"not": {"operand": {"tvfilmTypeIs": {"value": "VIDEO_TVFILM_TYPE_EVENT"}}}}]}}]}}, "order": "VIDEO_ORDER_DISPLAY_TIME_DESC", "pageSize": limit, "mask": {"channelId": True,

    "videoId": True, "lengthSeconds": True, "livestream": {"all": True},

    "publicLivestream": {"all": True}, "origin": True, "premiere": {"all": True},

    "publicPremiere": {"all": True}, "status": True, "thumbnailDetails": {"all": True}, "title": True, "draftStatus": True, "downloadUrl": True, "watchUrl": True, "shareUrl": True, "permissions": {"all": True}, "features": {"all": True}, "collaboration": {"all": True}, "timeCreatedSeconds": True, "timePublishedSeconds": True, "privacy": True, "contentOwnershipModelSettings": {"all": True}, "contentType": True, "publicShorts": {"all": True},

    "podcastRssMetadata": {"all": True}, "videoLinkageShortsAttribution": {"all": True}, "alteredContentSettings": {"all": True}, "tvfilmMetadata": {"all": True}, "videoCreatorExperiment": {"all": True}, "responseStatus": {"all": True}, "statusDetails": {"all": True}, "description": True, "titleFormattedString": {"all": True}, "descriptionDetails": {"all": True}, "descriptionFormattedString": {"all": True}, "titleDetails": {"all": True}, "videoDurationMs": True, "publicMetrics": {"all": True}, "audienceRestriction": {"all": True}, "releaseInfo": {"all": True}, "privateMetrics": {"dislikeCount": True}, "allRestrictions": {"all": True}, "inlineEditProcessingStatus": True, "videoPrechecks": {"all": True}, "shorts": {"all": True}, "selfCertification": {"all": True}, "videoStreamUrl": True,

    "thumbnailEditorState": {"all": True}, "videoResolutions": {"all": True}, "scheduledPublishingDetails": {"all": True},

    "visibility": {"all": True},
    "privateShare": {"all": True}, "sponsorsOnly": {"all": True}, "unlistedExpired": True, "videoTrailers": {"all": True}, "remix": {"isSource": True}, "isPaygated": True}, "context": {"client": {"clientName": 62, "clientVersion": "1.20250910.04.01", "hl": "vi", "gl": "VN", "experimentsToken": "", "utcOffsetMinutes": 420, "userInterfaceTheme": "USER_INTERFACE_THEME_DARK", "screenWidthPoints": 2560, "screenHeightPoints": 578, "screenPixelDensity": 2, "screenDensityFloat": 1.5}, "request": {"returnLogEntry": True, "internalExperimentFlags": [], "eats": "AQH2GtwBdPiAGJ2T8rGKWNAiZQVd_vf3vyyp2_FoLHT9dGCNih8CNaBwmazsAHXcXYwinRh-c35GmB1fvnAapWD1jXwQpZnFLpu81NzfUTeuNdFMKSTZfCxbEJYI", "sessionInfo": {"token": session_token}, "consistencyTokenJars": []}, "user": {"onBehalfOfUser": active_channel.delegated_session_id, "delegationContext": {"externalChannelId": active_channel.id, "roleType": {"channelRoleType": active_channel.role}}, "serializedDelegationContext": serialized_delegation_context(active_channel.id, active_channel.role)}, "clickTracking": {"visualElement": {"veType": 31_402}}, "clientScreenNonce": "qplwEzmZ-f8Ac7kX"}}
            headers = {"origin": "https://studio.youtube.com", "user-agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36", "cookie": cookie_string, "content-type": "application/json", "authorization": studio_authorization_header(active_channel.cookies)}
            url = "https://studio.youtube.com/youtubei/v1/creator/list_creator_videos?alt=json"
            return url, headers, payload

        response = self._post_studio_with_token_retry(
            channel_info, build_request, post_fn=post_with_stop
        )

        res = response.json(); videos = []
        for item in res.get("videos", []):
            video = Video(id=item["videoId"], title=item["title"], description=item["description"], channel_id=item["channelId"], duration_ms=item["videoDurationMs"], thumbnail=item["thumbnailDetails"]["thumbnails"][0]["url"], view_count=extract_video_view_count(item))
            videos.append(video)
        return videos

        cookie = None
    def _build_get_creator_videos_request(self, video_ids: list[str], channel_id: str, *, critical_read: bool=False, fail_on_error: bool=True, channel_info=None, session_token: str | None=None):
        if channel_info is None:
            channel_info = get_channels_info(channel_id)
        cookie_string = (
            channel_info.cookie_string()
            if callable(getattr(channel_info, "cookie_string", None))
            else youtube_cookie_header_string(channel_info.cookies)
        )
        if session_token is None:
            session_token = self._get_session_token(channel_info)
        url = "https://studio.youtube.com/youtubei/v1/creator/get_creator_videos?alt=json"
        headers = {"origin": "https://studio.youtube.com", "user-agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36", "cookie": cookie_string, "content-type": "application/json", "authorization": studio_authorization_header(channel_info.cookies)}

        payload = {"context": {"client": {"clientName": 62, "clientVersion": "1.20250905.02.00", "hl": "vi", "gl": "VN", "experimentsToken": "", "utcOffsetMinutes": 420, "userInterfaceTheme": "USER_INTERFACE_THEME_DARK", "screenWidthPoints": 2560, "screenHeightPoints": 544, "screenPixelDensity": 2, "screenDensityFloat": 1.5}, "request": {"returnLogEntry": True, "internalExperimentFlags": [], "eats": "AWSNWa2q-ubSn35ywNe6Myhvveym5w_4-S_D3p_lk689PZciFEJrTquCWvtc1PgiFObkpeU638J5M3CTcvCmegVUfkseMdAJaVgmOWE_S5SHQpzuXaZu1I7szwPPUQ==", "sessionInfo": {"token": session_token}, "consistencyTokenJars": []}, "user": {"onBehalfOfUser": channel_info.delegated_session_id, "delegationContext": {"externalChannelId": channel_info.id, "roleType": {"channelRoleType": channel_info.role}}, "serializedDelegationContext": serialized_delegation_context(channel_info.id, channel_info.role)}, "clickTracking": {"visualElement": {"veType": 74_615}}, "clientScreenNonce": "rQg33g-jDrOyosOi"}, "failOnError": bool(fail_on_error), "videoIds": list(video_ids), "mask": {"channelId": True, "downloadUrl": True, "origin": True, "premiere": {"all": True},

    "privacy": True, "videoId": True, "title": True, "titleDetails": {"all": True},

    "description": True, "descriptionDetails": {"all": True}, "releaseInfo": {"all": True},

    "podcastRssMetadata": {"all": True}, "status": True, "permissions": {"all": True}, "draftStatus": True, "features": {"all": True}, "livestream": {"all": True}, "videoDurationMs": True, "statusDetails": {"all": True}, "inlineEditProcessingStatus": True, "monetization": {"all": True}, "allRestrictions": {"all": True}, "videoPrechecks": {"all": True}, "audienceRestriction": {"all": True}, "mfkSettings": {"all": True}, "selfCertification": {"all": True},

    "videoStreamUrl": True, "visibility": {"all": True}, "shorts": {"all": True}, "responseStatus": {"all": True}, "contentType": True, "videoAdvertiserSpecificAgeGates": {"all": True}, "claimDetails": {"all": True}, "commentsDisabledInternally": True, "music": {"all": True}, "ownedClaimDetails": {"all": True}, "timePublishedSeconds": True, "uncaptionedReason": True, "remix": {"all": True}, "contentOwnershipModelSettings": {"all": True}, "googleAdsVideoLinks": {"all": True}, "dubSettings": {"all": True}, "alteredContentSettings": {"all": True}, "collaboration": {"all": True}, "thumbnailEditorState": {"all": True}, "thumbnailDetails": {"all": True}, "videoCreatorExperiment": {"all": True}, "lengthSeconds": True, "publicLivestream": {"all": True}, "publicPremiere": {"all": True},

    "tvfilmMetadata": {"all": True}, "shareUrl": True,

    "scheduledPublishingDetails": {"all": True},

    "privateShare": {"all": True},

    "sponsorsOnly": {"all": True}, "unlistedExpired": True, "videoTrailers": {"all": True}, "isPaygated": True, "suggestions": {"all": True}, "tvType": {"all": True}, "genres": {"all": True},

    "episode": {"all": True}, "copyrightSummary": {"all": True}, "productSelection": {"all": True}, "productAutotaggingSettings": {"all": True}, "videoLinkageShortsAttribution": {"all": True}, "allowEmbed": True, "allowRatings": True, "ageRestriction": True, "audioLanguage": {"all": True}, "category": True, "commentFilter": True, "commentSettings": {"all": True}, "crowdsourcingEnabled": True, "dateRecorded": {"all": True}, "defaultCommentSortOrder": True, "descriptionFormattedString": {"all": True}, "gameTitle": {"all": True}, "license": True, "liveChat": {"all": True}, "location": {"all": True}, "metadataLanguage": {"all": True}, "paidProductPlacement": True, "paidPoliticalContent": {"all": True}, "publishing": {"all": True}, "tags": {"all": True},

    "titleFormattedString": {"all": True}, "viewCountIsHidden": True, "autoChapterSettings": {"all": True}, "autoPlacesMentionedSettings": {"all": True}, "videoArtworkEditorState": {"all": True}, "learningConceptSettings": {"all": True}, "videoEditorProject": {"all": True}, "originalFilename": True, "timeCreatedSeconds": True,

    "videoResolutions": {"all": True}, "watchUrl": True, "publicShorts": {"all": True}, "publicMetrics": {"all": True}, "academicLearning": {"all": True}, "manualPlacesMentionedPlaces": {"all": True}, "autoProductsSettings": {"all": True},
    "videoAutoSummarySettings": {"all": True}, "issues": {"all": True}}, "criticalRead": bool(critical_read)}
        if critical_read:
            payload["context"] = self._current_studio_context(channel_info, session_token, base_context=payload["context"])
            payload["mask"]["scheduledCreatorVisibility"] = {"all": True}
            headers["user-agent"] = payload["context"]["client"].get("userAgent") or headers["user-agent"]
        return url, headers, payload

    def _send_get_creator_videos(
        self,
        video_ids: list[str],
        channel_id: str,
        *,
        critical_read: bool = False,
        fail_on_error: bool = True,
    ):
        channel_info = get_channels_info(channel_id)

        def build_request(active_channel, session_token: str):
            return self._build_get_creator_videos_request(
                video_ids,
                channel_id,
                critical_read=critical_read,
                fail_on_error=fail_on_error,
                channel_info=active_channel,
                session_token=session_token,
            )

        return self._post_studio_with_token_retry(
            channel_info, build_request, post_fn=post_with_stop
        )

    def _get_video_info(self, video_id: str, channel_id: str, *, critical_read=False) -> Video:
        response = self._send_get_creator_videos(
            [video_id], channel_id, critical_read=critical_read, fail_on_error=True
        )
        res = _response_json_or_error(response, "video status check")
        videos = res.get("videos")
        if not isinstance(videos, list) or not videos or not isinstance(videos[0], dict):
            raise YouTubeRequestError(
                "YouTube video status response does not contain the requested video",
                status_code=response.status_code,
                response_excerpt=_safe_response_excerpt(response),
            )
        return studio_video_from_payload(videos[0])

    def _get_videos_info(self, video_ids: list[str], channel_id: str, *, critical_read: bool=False) -> dict[str, Video]:
        unique_ids = []
        seen = set()
        for raw_id in video_ids:
            vid = str(raw_id or "").strip()
            if vid and vid not in seen:
                seen.add(vid)
                unique_ids.append(vid)
        if not unique_ids:
            return {}
        videos: dict[str, Video] = {}
        for index in range(0, len(unique_ids), 50):
            chunk = unique_ids[index:index + 50]
            response = self._send_get_creator_videos(
                chunk, channel_id, critical_read=critical_read, fail_on_error=len(chunk) == 1
            )
            res = _response_json_or_error(response, "video status check")
            for item in res.get("videos") or []:
                if isinstance(item, dict):
                    parsed = studio_video_from_payload(item)
                    if parsed.id:
                        videos[parsed.id] = parsed
        return videos

        cookie = None
    @classmethod
    def _reload_stored_channel_auth(cls, channel_info) -> None:
        """Refresh *channel_info* cookies/auth fields from SQLite if a sibling rotated them."""
        if channel_info is None:
            return
        channel_id = str(getattr(channel_info, "id", "") or "").strip()
        if not channel_id:
            return
        try:
            from src.channel_store import channel_store

            if not channel_store.is_initialized():
                return
            rec = channel_store.get_channel(channel_id)
            if not isinstance(rec, dict):
                return
            stored_cookies = rec.get("cookies") or []
            if stored_cookies:
                try:
                    channel_info.cookies = stored_cookies
                except (AttributeError, TypeError):
                    pass
            stored_token = str(rec.get("session_token") or "").strip()
            try:
                stored_ts = int(rec.get("session_token_updated_at") or 0)
            except (TypeError, ValueError):
                stored_ts = 0
            if (
                stored_token
                and stored_ts > 0
                and (time.time() - stored_ts) < cls._SESSION_TOKEN_TTL_SECONDS
                and not cls._is_rejected_session_token(channel_id, stored_token)
            ):
                try:
                    cur_ts = int(getattr(channel_info, "session_token_updated_at", 0) or 0)
                except (TypeError, ValueError):
                    cur_ts = 0
                if not str(getattr(channel_info, "session_token", "") or "").strip() or stored_ts >= cur_ts:
                    try:
                        channel_info.session_token = stored_token
                        channel_info.session_token_updated_at = stored_ts
                    except (AttributeError, TypeError):
                        pass
            for field in ("challenge", "botguardResponse", "delegated_session_id", "role"):
                val = rec.get(field)
                if val and not getattr(channel_info, field, None):
                    try:
                        setattr(channel_info, field, val)
                    except (AttributeError, TypeError):
                        pass
        except Exception as exc:
            logger.debug(
                "Could not reload stored channel auth for {}: {}",
                channel_id,
                exc,
            )

    def _current_studio_context(self, channel, token, *, base_context=None):
        context = deepcopy(base_context) if base_context is not None else self._build_context(
            channel.id, channel.role, channel.delegated_session_id, extra_request_fields={"sessionInfo":{"token":token}})
        captured = getattr(channel, "studio_context", {}) or {}
        captured_id = (captured.get("user", {}).get("delegationContext") or {}).get("externalChannelId")
        if captured_id and captured_id != channel.id:
            raise ValueError("Phiên Studio thuộc kênh khác; chưa gửi yêu cầu.")
        for name in ("client", "user", "clientScreenNonce"):
            if captured.get(name):
                context[name] = ({**context[name], **deepcopy(captured[name])}
                                 if isinstance(context.get(name), dict) and isinstance(captured[name], dict)
                                 else deepcopy(captured[name]))
        if isinstance(captured.get("request"), dict):
            context["request"] = deepcopy(captured["request"])
        user_block = context.setdefault("user", {})
        if not user_block.get("serializedDelegationContext"):
            user_block["serializedDelegationContext"] = serialized_delegation_context(
                channel.id, channel.role
            )
        context.setdefault("request", {}).pop("reauthRequestInfo", None)
        context["request"]["sessionInfo"] = {"token":token}
        return context

    def _build_context(self, channel_id: str, role: str, delegated_session_id: str, *, client_version: str="1.20260311.03.00", hl: str="en", theme: str="USER_INTERFACE_THEME_DARK", screen_width: int=1920, screen_height: int=945, include_on_behalf_of_user: bool=True, extra_request_fields: dict | None=None, serialized_role: str | None=None) -> dict:
        """Build the standard YouTube Studio API context payload."""
        user_block = {
            "delegationContext": {"externalChannelId": channel_id, "roleType": {"channelRoleType": role}},
            "serializedDelegationContext": serialized_delegation_context(
                channel_id, role if serialized_role is None else serialized_role
            ),
        }
        if include_on_behalf_of_user:
            user_block["onBehalfOfUser"] = delegated_session_id
        request_block = {"returnLogEntry": True, "internalExperimentFlags": [], "eats": self.EATS, "consistencyTokenJars": []}
        if extra_request_fields:
            request_block.update(extra_request_fields)
        return {"client": {"clientName": 62, "clientVersion": client_version, "hl": hl, "gl": "VN", "experimentsToken": "", "utcOffsetMinutes": 420, "userInterfaceTheme": theme, "screenWidthPoints": screen_width, "screenHeightPoints": screen_height, "screenPixelDensity": 1, "screenDensityFloat": 1}, "request": request_block, "user": user_block, "clickTracking": {"visualElement": {"veType": 74_618}}, "clientScreenNonce": self.CLIENT_SCREEN_NONCE}
    def _get_session_token(self, channel_info) -> str:
        """
        Obtain a YouTube Studio session token for the given channel.

        Args:
            channel_info: A ChannelInfo dataclass instance (from src.utils).

        Returns:
            The session token string.

        Raises:
            Exception: If YouTube has changed its auth algorithm.
        """
        original_cache_key = self._session_token_cache_key(channel_info)
        cached_token = self._cached_session_token(original_cache_key)
        if cached_token:
            return cached_token

        persisted = self._persisted_session_token(channel_info)
        if persisted is not None:
            token, created_at = persisted
            with self._SESSION_TOKEN_CACHE_LOCK:
                self._SESSION_TOKEN_CACHE[original_cache_key] = (token, created_at)
            return token

        fetch_lock = self._session_token_fetch_lock(original_cache_key)
        with fetch_lock:
            # Several upload workers often request a token at the same time.
            # Re-check after acquiring the per-channel lock to avoid a request
            # stampede against att/esr.
            self._reload_stored_channel_auth(channel_info)
            cached_token = self._cached_session_token(original_cache_key)
            if cached_token:
                return cached_token
            persisted = self._persisted_session_token(channel_info)
            if persisted is not None:
                token, created_at = persisted
                with self._SESSION_TOKEN_CACHE_LOCK:
                    self._SESSION_TOKEN_CACHE[original_cache_key] = (token, created_at)
                return token
            return self._fetch_session_token_uncached(
                channel_info, original_cache_key=original_cache_key
            )

    def _fetch_session_token_uncached(
        self,
        channel_info,
        *,
        original_cache_key: tuple[str, ...],
    ) -> str:
        channel_id = channel_info.id
        try:
            account_fp = sapisid_cookie_fingerprint(
                getattr(channel_info, "cookies", None)
            )
        except MissingSapisidCookieError:
            account_fp = ""

        if account_fp:
            account_lock = self._account_reauth_lock(account_fp)
            with account_lock:
                with self._SESSION_TOKEN_CACHE_LOCK:
                    last_entry = self._ACCOUNT_REAUTH_LAST.get(account_fp)
                if last_entry is not None:
                    last_channel_id, last_at = last_entry
                    if last_channel_id != channel_id:
                        remaining = self._ACCOUNT_REAUTH_MIN_INTERVAL_SECONDS - (
                            time.monotonic() - last_at
                        )
                        if remaining > 0:
                            wait_interruptibly(remaining)
                # Pick up any cookie rotation synced by the previous sibling channel.
                self._reload_stored_channel_auth(channel_info)
                try:
                    return self._mint_session_token(
                        channel_info, original_cache_key=original_cache_key
                    )
                finally:
                    with self._SESSION_TOKEN_CACHE_LOCK:
                        self._ACCOUNT_REAUTH_LAST[account_fp] = (
                            channel_id,
                            time.monotonic(),
                        )
        return self._mint_session_token(
            channel_info, original_cache_key=original_cache_key
        )

    def _mint_session_token(
        self,
        channel_info,
        *,
        original_cache_key: tuple[str, ...],
    ) -> str:
        channel_id = channel_info.id
        role = channel_info.role
        delegated_session_id = channel_info.delegated_session_id
        challenge = channel_info.challenge
        bot_guard_response = channel_info.botguardResponse
        user_agent = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        def session_context() -> dict:
            context = self._build_context(channel_id, role, delegated_session_id)
            captured = getattr(channel_info, "studio_context", {}) or {}
            if isinstance(captured, dict):
                # Use the browser's actual client/delegation context rather than
                # inventing a client version or discarding serialized delegation.
                user = captured.get("user")
                if isinstance(user, dict):
                    captured_id = (user.get("delegationContext") or {}).get("externalChannelId")
                    if captured_id and captured_id != channel_id:
                        raise YouTubeRequestError("Studio context belongs to a different channel; reload the selected channel")
                for field in ("client", "user", "clientScreenNonce"):
                    if captured.get(field):
                        context[field] = deepcopy(captured[field])
                if isinstance(captured.get("request"), dict):
                    context["request"] = deepcopy(captured["request"])
                    context["request"].pop("sessionInfo", None)
                    context["request"].pop("reauthRequestInfo", None)
            user_block = context.setdefault("user", {})
            if not user_block.get("serializedDelegationContext"):
                user_block["serializedDelegationContext"] = serialized_delegation_context(
                    channel_id, role
                )
            return context

        def authenticated_headers() -> dict:
            # SAPISIDHASH embeds a timestamp. Build it immediately before each
            # request instead of reusing the value persisted during scanning.
            return {
                "origin": "https://studio.youtube.com",
                "user-agent": (getattr(channel_info, "studio_context", {}) or {}).get("client", {}).get("userAgent") or user_agent,
                "cookie": channel_info.cookie_string(),
                "content-type": "application/json",
                "authorization": studio_authorization_header(
                    channel_info.cookies
                ),
            }

        def fetch_attestation_context() -> dict:
            response = post_with_stop(
                url="https://studio.youtube.com/youtubei/v1/att/esr?alt=json",
                headers=authenticated_headers(),
                json={
                    "context": session_context(),
                    "challenge": challenge,
                    "botguardResponse": bot_guard_response,
                    "xguardClientStatus": 0,
                },
            )
            self._absorb_response_cookies(channel_info, response)
            return _response_json_or_error(response, "attestation request")

        def fetch_reauth_context(ivctx: str) -> dict:
            response = post_with_stop(
                url="https://studio.youtube.com/youtubei/v1/security/get_web_reauth_url?alt=json",
                headers=authenticated_headers(),
                json={
                    "context": session_context(),
                    "continueUrl": "https://studio.youtube.com/reauth",
                    "flow": "REAUTH_FLOW_YT_STUDIO_COLD_LOAD",
                    "ivctx": ivctx,
                    "challenge": challenge,
                    "botguardResponse": bot_guard_response,
                },
            )
            self._absorb_response_cookies(channel_info, response)
            return _response_json_or_error(response, "reauth request")

        for attempt in range(2):
            stage = "attestation"
            try:
                res = fetch_attestation_context()
                if not res.get("ctx"):
                    raise YouTubeRequestError("YouTube attestation response is missing ctx")
                stage = "reauth"
                res = fetch_reauth_context(res["ctx"])
                if not res.get("encodedReauthProofToken") or not res.get("sessionRiskCtx"):
                    raise YouTubeRequestError("YouTube reauth response is missing encodedReauthProofToken or sessionRiskCtx")
                break
            except YouTubeRequestError as exc:
                # Refresh one time for malformed/expired attestation state.
                # Allow HTTP 403 on att/esr (expired BotGuard proof) and allow
                # reusing a live SessionKeeper Chrome on HTTP 401/403 while
                # keeping reauth permission errors without a kept browser unretried.
                has_kept_browser = False
                try:
                    from src.session_keeper import session_keeper

                    has_kept_browser = bool(session_keeper.has_session(channel_id))
                except Exception:
                    has_kept_browser = False
                can_refresh = (
                    exc.status_code in {None, 400}
                    or (stage == "attestation" and exc.status_code == 403)
                    or (has_kept_browser and exc.status_code in {401, 403})
                )
                if attempt or not can_refresh:
                    raise
                if not has_kept_browser and not self._can_run_browser_refresh(channel_id):
                    logger.warning(
                        "Skipping headless Chrome refresh for channel={} (cooldown {}s active)",
                        channel_id,
                        int(self._BROWSER_REFRESH_COOLDOWN_SECONDS),
                    )
                    raise
                logger.warning("Refreshing Studio authentication after a rejected token request: channel={} stage={} HTTP={}", channel_id, stage, exc.status_code)
                if not has_kept_browser:
                    self._record_browser_refresh(channel_id)
                from src.channel_refresh import refresh_challenge_and_botguard
                try:
                    refresh_challenge_and_botguard(channel_id)
                except TaskStopped:
                    raise
                except RuntimeError as refresh_exc:
                    raise YouTubeRequestError(
                        str(refresh_exc),
                        status_code=exc.status_code,
                    ) from refresh_exc
                refreshed = get_channels_info(channel_id)
                if refreshed is None:
                    raise YouTubeRequestError("Channel was removed while refreshing Studio authentication") from exc
                channel_info = refreshed
                refreshed_token = str(getattr(channel_info, "session_token", "") or "").strip()
                if (
                    refreshed_token
                    and not self._is_rejected_session_token(channel_id, refreshed_token)
                    and self._probe_session_token(channel_info, refreshed_token)
                ):
                    return self._store_session_token(
                        channel_info,
                        refreshed_token,
                        original_cache_key=original_cache_key,
                    )
                role = channel_info.role
                challenge = channel_info.challenge
                bot_guard_response = channel_info.botguardResponse
                delegated_session_id = channel_info.delegated_session_id
        encoded_reauth_proof_token = res["encodedReauthProofToken"]
        session_risk_ctx = res["sessionRiskCtx"]

        context = session_context()
        # Keep the session-token endpoint's original user-block shape. The
        # reauth proof carries the delegation for this request.
        context["user"].pop("onBehalfOfUser", None)
        context["request"]["reauthRequestInfo"] = {
            "encodedReauthProofToken": encoded_reauth_proof_token
        }
        response = post_with_stop(
            url="https://studio.youtube.com/youtubei/v1/ars/grst?alt=json",
            headers=authenticated_headers(),
            json={
                "context": context,
                "ctx": session_risk_ctx,
            },
        )
        self._absorb_response_cookies(channel_info, response)
        res = _response_json_or_error(response, "session token request")
        session_token = res.get("sessionToken")
        if not session_token:
            raise YouTubeRequestError(
                "YouTube session token response is missing sessionToken",
                status_code=response.status_code,
                response_excerpt=_safe_response_excerpt(response),
            )
        return self._store_session_token(
            channel_info,
            session_token,
            original_cache_key=original_cache_key,
        )


def validate_channel_session_token(channel_id: str) -> bool:
    """Validate a channel session token, preferring a fresh browser token probe."""
    clean_channel_id = str(channel_id or "").strip()
    channel_info = get_channels_info(clean_channel_id)
    if channel_info is None:
        raise ValueError(f"Channel '{clean_channel_id}' not found in database")
    module = IModule()
    persisted = module._persisted_session_token(channel_info)
    if persisted is not None:
        candidate_token, created_at = persisted
        IModule.invalidate_session_token_cache(clean_channel_id, clear_persisted=False)
        if module._probe_session_token(channel_info, candidate_token):
            module._store_session_token(
                channel_info,
                candidate_token,
                created_at=created_at,
                updated_at=int(getattr(channel_info, "session_token_updated_at", 0) or time.time()),
            )
            return True
        IModule.invalidate_session_token_cache(
            clean_channel_id, rejected_token=candidate_token
        )
    else:
        IModule.invalidate_session_token_cache(clean_channel_id)
    token = module._get_session_token(channel_info)
    if not token:
        raise YouTubeRequestError(
            "YouTube session token validation returned an empty token"
        )
    return True
