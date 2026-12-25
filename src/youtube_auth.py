"""Helpers for short-lived YouTube Studio cookie authentication headers."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Iterable, Mapping


STUDIO_ORIGIN = "https://studio.youtube.com"


class MissingSapisidCookieError(RuntimeError):
    """Raised when stored channel cookies cannot authenticate Studio calls."""


def _is_youtube_cookie_domain(domain: str) -> bool:
    clean = str(domain or "").strip().lstrip(".").casefold()
    if not clean:
        return True
    return clean == "youtube.com" or clean.endswith(".youtube.com")


def _sapisid_cookie_value(cookies: Iterable[Mapping] | None) -> str:
    best_value = ""
    best_priority = -1
    for cookie in cookies or ():
        if not isinstance(cookie, Mapping):
            continue
        if str(cookie.get("name") or "") != "SAPISID":
            continue
        domain = str(cookie.get("domain") or "").strip().lstrip(".").casefold()
        if not _is_youtube_cookie_domain(domain):
            continue
        value = str(cookie.get("value") or "")
        if not value:
            continue
        priority = 2 if domain == "studio.youtube.com" else 1
        if priority >= best_priority:
            best_priority = priority
            best_value = value
    if best_value:
        return best_value
    raise MissingSapisidCookieError(
        "Phiên đăng nhập không có cookie SAPISID; hãy đăng nhập và load lại kênh."
    )


def generate_sapisidhash(
    cookies: Iterable[Mapping] | None,
    *,
    origin: str = STUDIO_ORIGIN,
    timestamp: int | None = None,
) -> str:
    """Create a fresh timestamped SAPISIDHASH from the current cookie set."""
    sapisid = _sapisid_cookie_value(cookies)
    issued_at = int(time.time()) if timestamp is None else int(timestamp)
    digest = hashlib.sha1(
        f"{issued_at} {sapisid} {origin}".encode("utf-8")
    ).hexdigest()
    return f"{issued_at}_{digest}"


def sapisid_cookie_fingerprint(cookies: Iterable[Mapping] | None) -> str:
    """Return a non-secret stable cache discriminator for current cookies."""
    try:
        sapisid = _sapisid_cookie_value(cookies)
    except MissingSapisidCookieError:
        return ""
    return hashlib.sha256(sapisid.encode("utf-8")).hexdigest()


def studio_authorization_header(cookies: Iterable[Mapping] | None) -> str:
    """Return a fresh complete Authorization header value for one request."""
    return f"SAPISIDHASH {generate_sapisidhash(cookies)}"
