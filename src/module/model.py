# RECOVERED: reconstructed from CPython 3.12 bytecode
import base64
import hashlib
import hmac
import json
import math
import os
import pickle
import re
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Optional

import psutil
from getmac import get_mac_address
from loguru import logger
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from webdriver_manager.chrome import ChromeDriverManager


@dataclass
class ChannelInfo:
    """Typed container for a YouTube channel's credentials and metadata."""

    id: str
    name: str
    sapisidhash: str
    delegated_session_id: str
    role: str
    challenge: str
    botguardResponse: str
    img_src: str
    cookies: list = field(default_factory=list)
    cookies_expires_at: Optional[int] = None
    overlay_png: str = ""
    owner_email: str = ""
    studio_context: dict = field(default_factory=dict)
    session_token: str = ""
    session_token_updated_at: int = 0

    def cookie_string(self) -> str:
        """Return deduplicated YouTube-scoped cookies formatted as a single header string."""
        return "; ".join(f"{k}={v}" for k, v in self.cookie_dict().items())

    def cookie_dict(self) -> dict:
        """Return deduplicated YouTube-scoped cookies as a name→value dict."""
        selected: dict[str, tuple[int, str]] = {}
        for c in self.cookies or ():
            if not isinstance(c, dict):
                continue
            domain = str(c.get("domain") or "").strip().lstrip(".").casefold()
            if domain and domain != "youtube.com" and not domain.endswith(".youtube.com"):
                continue
            name = str(c.get("name") or "").strip()
            value = c.get("value")
            if not name or value is None:
                continue
            priority = 2 if domain == "studio.youtube.com" else 1
            prev = selected.get(name)
            if prev is None or priority >= prev[0]:
                selected[name] = (priority, str(value))
        return {k: v for k, (_prio, v) in selected.items()}


@dataclass
class Video:
    id: str
    channel_id: str
    title: str
    description: str
    thumbnail: str
    duration_ms: int
    privacy: str = ""
    video_status: str = ""
    copyright_check_status: str = ""
    # Studio returns ``draftStatus`` independently from privacy/status and has
    # used both enum and object shapes for this field.
    draft_status: object = ""
    # A scheduled upload can carry a public target while it is not publicly
    # visible yet. Preserve these fields so recovery can distinguish scheduled
    # uploads from public videos instead of relying on the privacy target alone.
    scheduled_publishing_details: object = ""
    visibility: object = ""
    time_created_seconds: object = ""
    time_published_seconds: object = ""
    audio_language: str = ""
    restriction_details: dict = field(default_factory=dict)
    thumbnail_details: dict = field(default_factory=dict)
    thumbnail_editor_state: dict = field(default_factory=dict)
    scheduled_creator_visibility: object = ""
    # Read-only Studio UI evidence can resolve stale/incomplete API schedules.
    studio_schedule: dict = field(default_factory=dict)
    video_stream_url: str = ""
    view_count: int = 0


def _parse_view_count_value(raw: object) -> Optional[int]:
    """Parse a non-negative integer view count from Studio numeric/text shapes."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return max(0, raw)
    if isinstance(raw, float):
        return max(0, int(raw)) if math.isfinite(raw) else None
    if isinstance(raw, dict):
        for key in ("value", "count", "simpleText"):
            if key in raw:
                parsed = _parse_view_count_value(raw.get(key))
                if parsed is not None:
                    return parsed
        runs = raw.get("runs")
        if isinstance(runs, list):
            joined = "".join(
                str(part.get("text") or "")
                for part in runs
                if isinstance(part, dict)
            )
            return _parse_view_count_value(joined)
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if re.fullmatch(r"\d+(?:[,\s\u00a0]+\d+)*", text):
            digits = re.sub(r"[,\s\u00a0]+", "", text)
            return max(0, int(digits))
        try:
            parsed = float(text)
        except ValueError:
            return None
        return max(0, int(parsed)) if math.isfinite(parsed) else None
    return None


def extract_video_view_count_optional(source: object) -> Optional[int]:
    """Extract view count from a Video instance or Studio payload dict when present."""
    if source is None:
        return None
    if isinstance(source, dict):
        for key in ("view_count", "viewCount", "externalViewCount"):
            if key in source:
                parsed = _parse_view_count_value(source.get(key))
                if parsed is not None:
                    return parsed
        for container_key in ("publicMetrics", "public_metrics", "privateMetrics", "metrics"):
            container = source.get(container_key)
            if isinstance(container, dict):
                for key in ("viewCount", "externalViewCount", "views", "videoViewCount"):
                    if key in container:
                        parsed = _parse_view_count_value(container.get(key))
                        if parsed is not None:
                            return parsed
        return None
    for attr in ("view_count", "viewCount"):
        raw = getattr(source, attr, None)
        if raw is not None:
            parsed = _parse_view_count_value(raw)
            if parsed is not None:
                return parsed
    for attr in ("public_metrics", "publicMetrics"):
        container = getattr(source, attr, None)
        if isinstance(container, dict):
            parsed = extract_video_view_count_optional({"publicMetrics": container})
            if parsed is not None:
                return parsed
    return None


def extract_video_view_count(source: object) -> int:
    """Return a video's non-negative integer view count (0 when unavailable)."""
    parsed = extract_video_view_count_optional(source)
    return parsed if parsed is not None else 0


class AuthSignal(Enum):
    ACTIVATED = "Key kích hoạt thành công!!!"
    KEY_EXPIRED = "Key đã hết thời gian kích hoạt!!!"
    APP_EXPIRED = "Tool đã hết thời gian sử dụng!!!"
    INVALID = "Key không chính xác!!!"
    ERROR = "Key không hợp lệ!!!"
    NO_INTERNET = "Không có kết nối internet!!! Vui lòng kiểm tra lại kết nối của bạn!"
    USED = "Key đã được sử dụng!!!"


class VideoType(Enum):
    PRIVATE = "VIDEO_PRIVACY_PRIVATE"
    PUBLIC = "VIDEO_PRIVACY_PUBLIC"
    UNLISTED = "VIDEO_PRIVACY_UNLISTED"


@dataclass
class AuthKey:
    key: str
    expiration_time: int
    app_expiration_time: int
    auth_signal: AuthSignal
