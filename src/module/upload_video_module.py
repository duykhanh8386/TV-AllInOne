# RECOVERED: reconstructed from CPython 3.12 bytecode
import json, os, time, uuid
from dataclasses import dataclass
from enum import Enum
from http.cookiejar import DefaultCookiePolicy
from urllib.parse import quote
import requests
from loguru import logger
from src.module.base import IModule, YouTubeRequestError
from src.utils import get_channels_info
from src.task_runtime import (
    TaskStopped,
    check_stopped,
    post_with_stop,
    wait_interruptibly,
)
from src.youtube_auth import studio_authorization_header

_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"


class VideoProcessingState(str, Enum):
    PROCESSED = "processed"
    PROCESSING = "processing"
    TRANSIENT_ERROR = "transient_error"
    AUTH_ERROR = "auth_error"
    PERMANENT_ERROR = "permanent_error"
    UNKNOWN_ERROR = "unknown_error"


@dataclass(frozen=True)
class VideoProcessingResult:
    state: VideoProcessingState
    message: str = ""
    http_status: int | None = None
    youtube_status: str = ""
    error_type: str = ""


class VideoProcessingCheckError(RuntimeError):
    def __init__(self, result: VideoProcessingResult):
        super().__init__(result.message or result.state.value)
        self.result = result


_PROCESSING_STATUS_MARKERS = ("PROCESSING", "PENDING", "UPLOADED", "TRANSCODING")
_PERMANENT_STATUS_MARKERS = ("FAILED", "REJECTED", "DELETED", "REMOVED")


def make_frontend_upload_id(index: int = 0) -> str:
    """Client-generated id for an upload session (không lấy từ server)."""
    return f"innertube_studio:{str(uuid.uuid4()).upper()}:{index}"


def _sanitize_title(title: str) -> str:
    """YouTube title: bỏ '<' '>' và xuống dòng, cắt tối đa 100 ký tự."""
    cleaned = (title or "").replace("<", "").replace(">", "").replace("\n", " ").replace("\r", " ").strip()
    return cleaned[:100] or "Untitled"


class UploadVideoModule(IModule):
    """Upload một file video lên YouTube qua resumable protocol (chặng 1 + 2).

    Chặng 3 (tạo video + set title/description) sẽ được bổ sung sau.
    """
    # Larger chunks cut TLS/HTTP overhead while still giving the Stop button
    # frequent cancellation checkpoints during resumable uploads.
    _CHUNK_TARGET = 16 * 1024 * 1024
    _MAX_CHUNK_RETRIES = 5
    _MAX_START_RETRIES = 3
    _MAX_CREATE_VIDEO_RETRIES = 3
    _UPLOAD_TIMEOUT = (30, 300)
    _TRANSIENT_HTTP_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})

    @staticmethod
    def _make_session() -> requests.Session:
        """Create a per-upload Session reusing TLS while disabling cookie storage."""
        session = requests.Session()
        # Every request explicitly supplies the channel's Cookie header; never
        # let upload.youtube.com Set-Cookie mutate or pollute that header.
        session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
        return session

    def validate_session(self, channel_id: str) -> bool:
        """Check Studio authentication before starting a batch of uploads."""
        check_stopped()
        channel_info = get_channels_info(channel_id)
        if channel_info is None:
            raise ValueError(f"Không tìm thấy kênh: {channel_id}")
        used_cached = self._has_cached_session_token(channel_info)
        token = self._get_session_token(channel_info)
        if used_cached and token and not self._probe_session_token(channel_info, token):
            self.invalidate_session_token_cache(
                channel_id,
                rejected_token=token,
                clear_browser_cooldown=False,
            )
            channel_info = get_channels_info(channel_id) or channel_info
            self._get_session_token(channel_info)
        check_stopped()
        return True

    pass
    pass
    def upload(self, channel_id: str, file_path: str, index: int = 0, progress: dict | None = None) -> dict:
        """Chạy chặng 1 (start) + chặng 2 (upload theo chunk, resumable).

        `progress` (nếu truyền) là dict được cập nhật {"sent": bytes, "total": bytes}
        sau mỗi chunk để UI hiển thị %.

        Trả về dict gồm frontend_upload_id, scotty_resource_id (dùng cho chặng 3).
        """
        check_stopped()
        channel_info = get_channels_info(channel_id)
        if not channel_info:
            raise Exception(f"Không tìm thấy kênh: {channel_id}")
        if not os.path.isfile(file_path):
            raise Exception(f"File không tồn tại: {file_path}")
        cookie_string = channel_info.cookie_string()
        file_size = os.path.getsize(file_path)
        fname_header = quote(os.path.basename(file_path), safe="")
        frontend_upload_id = make_frontend_upload_id(index)
        session = self._make_session()
        try:
            upload_url, scotty_resource_id, granularity = self._start(
                cookie_string=cookie_string, fname_header=fname_header, file_size=file_size,
                frontend_upload_id=frontend_upload_id, session=session, channel_id=channel_id,
            )
            refreshed = get_channels_info(channel_id)
            if refreshed is not None:
                cookie_string = refreshed.cookie_string()
            self._upload_bytes(
                upload_url=upload_url, cookie_string=cookie_string, fname_header=fname_header,
                file_path=file_path, granularity=granularity, progress=progress, session=session,
            )
        finally:
            session.close()
        logger.info(f"Uploaded '{os.path.basename(file_path)}' (frontendUploadId={frontend_upload_id})")
        return {
            "frontend_upload_id": frontend_upload_id, "scotty_resource_id": scotty_resource_id,
            "upload_url": upload_url, "file_name": os.path.basename(file_path), "file_size": file_size,
        }

    def _start(
        self,
        cookie_string: str,
        fname_header: str,
        file_size: int,
        frontend_upload_id: str,
        *,
        session: requests.Session | None = None,
        channel_id: str | None = None,
    ) -> tuple[(str, str, int)]:
        url = "https://upload.youtube.com/upload/studio?authuser=0"
        headers = {
            "Host": "upload.youtube.com", "Cookie": cookie_string,
            "X-Goog-Upload-Protocol": "resumable", "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-File-Name": fname_header, "X-Goog-Upload-Header-Content-Length": str(file_size),
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8", "User-Agent": _USER_AGENT,
            "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9", "Origin": "https://studio.youtube.com",
            "Referer": "https://studio.youtube.com/",
        }
        body = json.dumps({"frontendUploadId": frontend_upload_id})
        attempt = 0
        auth_reloaded = False
        while True:
            check_stopped()
            req_headers = dict(headers)
            req_headers["Cookie"] = cookie_string
            try:
                response = post_with_stop(url, headers=req_headers, data=body, session=session)
            except TaskStopped:
                raise
            except requests.RequestException as exc:
                attempt += 1
                if attempt > self._MAX_START_RETRIES:
                    raise Exception(f"Upload start thất bại sau nhiều lần thử: {exc}") from exc
                logger.warning(f"Upload start lỗi mạng (lần {attempt}/{self._MAX_START_RETRIES}): {exc}")
                wait_interruptibly(min(2 ** attempt, 10))
                continue

            if response.status_code == 200:
                break
            if response.status_code in (401, 403) and channel_id and not auth_reloaded:
                auth_reloaded = True
                fresh_channel = get_channels_info(channel_id)
                fresh_cookie = fresh_channel.cookie_string() if fresh_channel else ""
                renewed = False
                if not fresh_cookie or fresh_cookie == cookie_string:
                    try:
                        from src.session_keeper import session_keeper

                        renewed = bool(session_keeper.renew_now(channel_id))
                    except Exception:
                        renewed = False
                    if renewed:
                        fresh_channel = get_channels_info(channel_id)
                        fresh_cookie = fresh_channel.cookie_string() if fresh_channel else ""
                if fresh_cookie and (fresh_cookie != cookie_string or renewed):
                    logger.warning(
                        f"Upload start bị HTTP {response.status_code}; tải lại cookie mới và thử lại"
                    )
                    cookie_string = fresh_cookie
                    continue
            if response.status_code in self._TRANSIENT_HTTP_STATUSES and attempt < self._MAX_START_RETRIES:
                attempt += 1
                logger.warning(
                    f"Upload start gặp HTTP {response.status_code} (lần {attempt}/{self._MAX_START_RETRIES}), thử lại..."
                )
                wait_interruptibly(min(2 ** attempt, 10))
                continue
            raise Exception(f"Upload start thất bại: HTTP {response.status_code}")
        status = response.headers.get("X-Goog-Upload-Status")
        if status != "active":
            raise Exception(f"Trạng thái start không hợp lệ: {status}")
        upload_url = response.headers.get("X-Goog-Upload-URL")
        scotty_resource_id = response.headers.get("X-Goog-Upload-Header-Scotty-Resource-Id")
        if not upload_url or not scotty_resource_id:
            raise Exception("Thiếu upload URL hoặc scotty resource id trong response")
        try:
            granularity = int(response.headers.get("X-Goog-Upload-Chunk-Granularity", 262_144))
        except (TypeError, ValueError):
            granularity = 262_144
        return upload_url, scotty_resource_id, granularity

    def _base_upload_headers(self, cookie_string: str, fname_header: str) -> dict:
        return {
            "Host": "upload.youtube.com", "Cookie": cookie_string, "X-Goog-Upload-File-Name": fname_header,
            "Content-Type": "application/x-www-form-urlencoded;charset=utf-8", "User-Agent": _USER_AGENT,
            "Accept": "*/*", "Origin": "https://studio.youtube.com", "Referer": "https://studio.youtube.com/",
        }

    def _query_offset(
        self,
        upload_url: str,
        base_headers: dict,
        *,
        session: requests.Session | None = None,
    ) -> int | None:
        """Hỏi server đã nhận được bao nhiêu byte (để resume)."""
        try:
            headers = dict(base_headers)
            headers["X-Goog-Upload-Command"] = "query"
            resp = post_with_stop(upload_url, headers=headers, data=b"", session=session)
            recv = resp.headers.get("X-Goog-Upload-Size-Received")
            return int(recv) if recv is not None else None
        except TaskStopped:
            raise
        except Exception as e:
            logger.warning(f"Query upload offset lỗi: {e}")
            return None

    pass
    pass
    def _upload_bytes(
        self,
        upload_url: str,
        cookie_string: str,
        fname_header: str,
        file_path: str,
        granularity: int = 262_144,
        progress: dict | None = None,
        *,
        session: requests.Session | None = None,
    ) -> None:
        file_size = os.path.getsize(file_path)
        if progress is not None:
            progress["total"] = file_size
            progress["sent"] = 0
        granularity = max(1, granularity)
        chunk_size = max(granularity, self._CHUNK_TARGET // granularity * granularity)
        base_headers = self._base_upload_headers(cookie_string, fname_header)
        offset = 0
        retries = 0
        with open(file_path, "rb") as f:
            while offset < file_size:
                check_stopped()
                f.seek(offset)
                chunk = f.read(chunk_size)
                is_last = offset + len(chunk) >= file_size
                headers = dict(base_headers)
                headers["X-Goog-Upload-Command"] = "upload, finalize" if is_last else "upload"
                headers["X-Goog-Upload-Offset"] = str(offset)
                try:
                    resp = post_with_stop(
                        upload_url,
                        headers=headers,
                        data=chunk,
                        timeout=self._UPLOAD_TIMEOUT,
                        session=session,
                    )
                    if resp.status_code == 200:
                        offset += len(chunk)
                        retries = 0
                        if progress is not None:
                            progress["sent"] = offset
                        if is_last:
                            status = resp.headers.get("X-Goog-Upload-Status")
                            if status and status not in ("final", "active"):
                                logger.warning(f"Trạng thái finalize bất thường: {status}")
                        continue
                    if resp.status_code in (401, 403):
                        raise PermissionError(
                            f"Upload chunk bị từ chối xác thực: HTTP {resp.status_code}"
                        )
                    raw_text = getattr(resp, "text", "")
                    excerpt = raw_text.strip()[:120] if isinstance(raw_text, str) else ""
                    detail = f"HTTP {resp.status_code}: {excerpt}" if excerpt else f"HTTP {resp.status_code}"
                    raise Exception(detail)
                except (TaskStopped, PermissionError):
                    raise
                except Exception as e:
                    retries += 1
                    logger.warning(f"Upload chunk lỗi tại offset {offset} (lần {retries}/{self._MAX_CHUNK_RETRIES}): {e}")
                    if retries > self._MAX_CHUNK_RETRIES:
                        raise Exception(f"Upload thất bại tại offset {offset} sau nhiều lần thử: {e}") from e
                    srv = self._query_offset(upload_url, base_headers, session=session)
                    if srv is not None and 0 <= srv <= file_size:
                        offset = srv
                        if progress is not None:
                            progress["sent"] = offset
                    wait_interruptibly(min(2**retries, 30))

    pass
    pass
    pass
    pass
    def create_video(self, channel_id: str, scotty_resource_id: str, frontend_upload_id: str, title: str, description: str = "", tags: list[str] | None = None, privacy: str = "PRIVATE", is_draft: bool = True) -> str:
        """Chặng 3: tạo video từ scottyResourceId, set title/description/tags.

        Trả về videoId. Metadata được set ngay khi tạo (không cần call update).
        """
        check_stopped()
        channel_info = get_channels_info(channel_id)
        if not channel_info:
            raise Exception(f"Không tìm thấy kênh: {channel_id}")
        def build_request(active_channel, session_token: str):
            cookie_string = active_channel.cookie_string()
            context = self._build_context(
                active_channel.id, active_channel.role, active_channel.delegated_session_id,
                client_version="1.20260708.06.00", hl="vi",
                extra_request_fields={
                    "attestationResponseData": {"challenge": active_channel.challenge, "webResponse": active_channel.botguardResponse},
                    "sessionInfo": {"token": session_token},
                },
            )
            payload = {
                "channelId": active_channel.id,
                "resourceId": {"scottyResourceId": {"id": scotty_resource_id}},
                "frontendUploadId": frontend_upload_id,
                "initialMetadata": {
                    "title": {"newTitle": _sanitize_title(title)}, "privacy": {"newPrivacy": privacy},
                    "draftState": {"isDraft": is_draft}, "description": {"newDescription": description or ""},
                    "tags": {"newTags": tags or []},
                },
                "contentLevelProtection": {"enableRequiresContentLevelProtection": False},
                "context": context, "presumedShort": False,
            }
            headers = {
                "Host": "studio.youtube.com", "Cookie": cookie_string,
                "Authorization": studio_authorization_header(active_channel.cookies), "Content-Type": "application/json",
                "Origin": "https://studio.youtube.com", "X-Origin": "https://studio.youtube.com",
                "Referer": "https://studio.youtube.com/", "User-Agent": _USER_AGENT, "X-Goog-AuthUser": "0",
                "X-Youtube-Client-Name": "62", "X-Youtube-Client-Version": "1.20260708.06.00",
            }
            url = "https://studio.youtube.com/youtubei/v1/upload/createvideo?alt=json"
            return url, headers, payload

        active_channel = channel_info
        attempt = 0
        auth_retried = False
        while True:
            check_stopped()
            try:
                response = self._post_studio_with_token_retry(
                    active_channel, build_request, post_fn=post_with_stop
                )
            except TaskStopped:
                raise
            except requests.RequestException as exc:
                attempt += 1
                if attempt > self._MAX_CREATE_VIDEO_RETRIES:
                    raise Exception(f"createvideo lỗi mạng sau nhiều lần thử: {exc}") from exc
                logger.warning(
                    f"createvideo lỗi mạng (lần {attempt}/{self._MAX_CREATE_VIDEO_RETRIES}): {exc}"
                )
                wait_interruptibly(min(2 ** attempt, 10))
                continue

            if response.status_code in (401, 403) and not auth_retried:
                auth_retried = True
                logger.warning(
                    "createvideo: HTTP {}, lấy session token mới và thử lại",
                    response.status_code,
                )
                self.invalidate_session_token_cache(
                    channel_id, clear_browser_cooldown=False
                )
                active_channel = get_channels_info(channel_id) or active_channel
                continue
            if (
                response.status_code in self._TRANSIENT_HTTP_STATUSES
                and attempt < self._MAX_CREATE_VIDEO_RETRIES
            ):
                attempt += 1
                logger.warning(
                    f"createvideo gặp HTTP {response.status_code} (lần {attempt}/{self._MAX_CREATE_VIDEO_RETRIES}), thử lại..."
                )
                wait_interruptibly(min(2 ** attempt, 10))
                continue
            break
        if response.status_code != 200:
            raise Exception(f"createvideo thất bại: HTTP {response.status_code}: {response.text[:300]}")
        data = response.json()
        video_id = data.get("videoId")
        if not video_id:
            raise Exception(f"createvideo không trả videoId: {str(data)[:300]}")
        logger.info(f"Created video {video_id} (title='{_sanitize_title(title)}')")
        return video_id

    def get_processing_status(
        self, channel_id: str, video_id: str
    ) -> VideoProcessingResult:
        """Return a classified result without flattening request failures to False."""
        check_stopped()
        if not channel_id:
            return VideoProcessingResult(
                VideoProcessingState.PERMANENT_ERROR,
                message=f"Không tìm thấy dữ liệu kênh: {channel_id}",
                error_type="ChannelNotFound",
            )
        if not video_id:
            return VideoProcessingResult(
                VideoProcessingState.PERMANENT_ERROR,
                message="Video ID không hợp lệ",
                error_type="InvalidVideoId",
            )
        try:
            if not get_channels_info(channel_id):
                return VideoProcessingResult(
                    VideoProcessingState.PERMANENT_ERROR,
                    message=f"Không tìm thấy dữ liệu kênh: {channel_id}",
                    error_type="ChannelNotFound",
                )
            info = self._get_video_info(video_id=video_id, channel_id=channel_id)
        except TaskStopped:
            raise
        except (requests.Timeout, requests.ConnectionError) as exc:
            return VideoProcessingResult(
                VideoProcessingState.TRANSIENT_ERROR,
                message=f"Lỗi mạng khi kiểm tra trạng thái YouTube: {exc}",
                error_type=type(exc).__name__,
            )
        except YouTubeRequestError as exc:
            status_code = exc.status_code
            if status_code in (401, 403):
                state = VideoProcessingState.AUTH_ERROR
                message = (
                    "Phiên đăng nhập YouTube không còn hợp lệ "
                    f"(HTTP {status_code}). Hãy đăng nhập và quét lại kênh."
                )
            elif status_code in (408, 425, 429) or (
                status_code is not None and status_code >= 500
            ):
                state = VideoProcessingState.TRANSIENT_ERROR
                message = str(exc)
            elif status_code is not None and 400 <= status_code < 500:
                state = VideoProcessingState.PERMANENT_ERROR
                message = str(exc)
            else:
                state = VideoProcessingState.UNKNOWN_ERROR
                message = str(exc)
            return VideoProcessingResult(
                state,
                message=message,
                http_status=status_code,
                error_type=type(exc).__name__,
            )
        except requests.RequestException as exc:
            return VideoProcessingResult(
                VideoProcessingState.TRANSIENT_ERROR,
                message=f"Lỗi request khi kiểm tra trạng thái YouTube: {exc}",
                error_type=type(exc).__name__,
            )
        except Exception as exc:
            return VideoProcessingResult(
                VideoProcessingState.UNKNOWN_ERROR,
                message=f"Không thể phân loại lỗi kiểm tra trạng thái YouTube: {exc}",
                error_type=type(exc).__name__,
            )

        if info is None:
            return VideoProcessingResult(
                VideoProcessingState.UNKNOWN_ERROR,
                message="YouTube không trả dữ liệu video",
                error_type="MissingVideoInfo",
            )
        youtube_status = str(info.video_status or "").strip().upper()
        if youtube_status == "VIDEO_STATUS_PROCESSED":
            return VideoProcessingResult(
                VideoProcessingState.PROCESSED,
                youtube_status=youtube_status,
            )
        if any(marker in youtube_status for marker in _PROCESSING_STATUS_MARKERS):
            return VideoProcessingResult(
                VideoProcessingState.PROCESSING,
                youtube_status=youtube_status,
            )
        if any(marker in youtube_status for marker in _PERMANENT_STATUS_MARKERS):
            return VideoProcessingResult(
                VideoProcessingState.PERMANENT_ERROR,
                message=f"YouTube báo trạng thái video không thể tiếp tục: {youtube_status}",
                youtube_status=youtube_status,
                error_type="YouTubeVideoStatus",
            )
        return VideoProcessingResult(
            VideoProcessingState.UNKNOWN_ERROR,
            message=f"YouTube trả trạng thái video không xác định: {youtube_status or '<empty>'}",
            youtube_status=youtube_status,
            error_type="UnknownYouTubeVideoStatus",
        )

    def is_processed(self, channel_id: str, video_id: str) -> bool:
        """Backward-compatible bool API which raises instead of hiding check errors."""
        result = self.get_processing_status(channel_id, video_id)
        if result.state == VideoProcessingState.PROCESSED:
            return True
        if result.state == VideoProcessingState.PROCESSING:
            return False
        raise VideoProcessingCheckError(result)


upload_video_module = UploadVideoModule()
