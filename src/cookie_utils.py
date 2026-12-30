# RECOVERED: reconstructed from CPython 3.12 bytecode
"""
Cookie utilities: normalise Selenium cookies for storage and inject via CDP.
"""

import re

import requests
from loguru import logger


SESSION_COOKIE_NAMES = (
    "SID",
    "SAPISID",
    "__Secure-3PSID",
    "__Secure-1PSID",
    "__Secure-3PAPISID",
)
ROTATING_COOKIE_NAMES = (
    "__Secure-1PSIDTS",
    "__Secure-3PSIDTS",
    "__Secure-1PSIDRTS",
    "__Secure-3PSIDRTS",
)

_SAMESITE_SELENIUM_TO_STORAGE = {
    "Lax": "lax",
    "Strict": "strict",
    "None": "unspecified",
}


def normalize_cookies_for_storage(selenium_cookies: list) -> list:
    """Convert Selenium-format cookies to a browser-export-like format."""
    result = []
    for c in selenium_cookies:
        domain = c.get("domain", "")
        cookie = {
            "domain": domain,
            "hostOnly": not str(domain).startswith("."),
            "httpOnly": c.get("httpOnly", False),
            "name": c.get("name", ""),
            "path": c.get("path", "/"),
            "sameSite": _SAMESITE_SELENIUM_TO_STORAGE.get(
                c.get("sameSite", "None"), "unspecified"
            ),
            "secure": c.get("secure", False),
            "session": "expiry" not in c and not c.get("expirationDate"),
            "storeId": "0",
            "value": c.get("value", ""),
        }
        if "expiry" in c:
            cookie["expirationDate"] = float(c["expiry"])
        elif c.get("expirationDate") is not None:
            cookie["expirationDate"] = float(c["expirationDate"])
        result.append(cookie)
    return result


def _is_youtube_cookie_domain(domain: str) -> bool:
    clean = str(domain or "").strip().lstrip(".").casefold()
    if not clean:
        return True
    return clean == "youtube.com" or clean.endswith(".youtube.com")


def _normalize_cookie_entry(cookie: dict) -> dict | None:
    if not isinstance(cookie, dict):
        return None
    name = str(cookie.get("name") or "").strip()
    if not name or cookie.get("value") is None:
        return None
    item = dict(cookie)
    if "expiry" not in item and "expires" in item:
        try:
            raw_expires = float(item.get("expires"))
        except (TypeError, ValueError):
            raw_expires = -1.0
        if raw_expires > 0:
            item["expiry"] = raw_expires
    if "hostOnly" in item and "storeId" in item:
        domain = str(item.get("domain") or "")
        normalized = {
            "domain": domain,
            "hostOnly": bool(item.get("hostOnly", not domain.startswith("."))),
            "httpOnly": bool(item.get("httpOnly", False)),
            "name": name,
            "path": str(item.get("path") or "/"),
            "sameSite": str(item.get("sameSite") or "unspecified"),
            "secure": bool(item.get("secure", False)),
            "session": bool(item.get("session", "expirationDate" not in item and "expiry" not in item)),
            "storeId": str(item.get("storeId") or "0"),
            "value": str(item.get("value") or ""),
        }
        if item.get("expirationDate") is not None:
            normalized["expirationDate"] = float(item["expirationDate"])
        elif item.get("expiry") is not None:
            normalized["expirationDate"] = float(item["expiry"])
        return normalized
    return normalize_cookies_for_storage([item])[0]


def _cookie_storage_key(cookie: dict) -> tuple[str, str, str]:
    return (
        str(cookie.get("name") or ""),
        str(cookie.get("domain") or "").strip().lstrip(".").casefold(),
        str(cookie.get("path") or "/"),
    )


def merge_cookies_for_storage(existing_cookies: list, fresh_cookies: list) -> list:
    """Merge rotated YouTube cookies onto existing stored cookies, stripping non-YouTube domains."""
    merged: list[dict] = []
    index_by_key: dict[tuple[str, str, str], int] = {}

    for raw in existing_cookies or []:
        norm = _normalize_cookie_entry(raw)
        if norm is None or not _is_youtube_cookie_domain(norm.get("domain", "")):
            continue
        key = _cookie_storage_key(norm)
        if key in index_by_key:
            merged[index_by_key[key]] = norm
        else:
            index_by_key[key] = len(merged)
            merged.append(norm)

    for raw in fresh_cookies or []:
        norm = _normalize_cookie_entry(raw)
        if norm is None or not _is_youtube_cookie_domain(norm.get("domain", "")):
            continue
        key = _cookie_storage_key(norm)
        if key in index_by_key:
            merged[index_by_key[key]] = norm
        else:
            index_by_key[key] = len(merged)
            merged.append(norm)

    return merged


def merge_cookies(stored: list, fresh: list) -> list:
    """Alias matching TV Automation's cookie merge helper."""
    return merge_cookies_for_storage(stored, fresh)


def has_session_cookies(cookies: list | None) -> bool:
    """Return True if cookies contain at least one YouTube-scoped Google session cookie."""
    names = set(SESSION_COOKIE_NAMES)
    for cookie in cookies or ():
        if not isinstance(cookie, dict):
            continue
        domain = str(cookie.get("domain") or "").strip().lstrip(".").casefold()
        if not _is_youtube_cookie_domain(domain):
            continue
        if str(cookie.get("name") or "") in names and str(cookie.get("value") or ""):
            return True
    return False


def is_device_bound(cookies: list | None) -> bool:
    """Return True when Google attached Device Bound Session Credentials (*PSIDRTS)."""
    for cookie in cookies or ():
        if not isinstance(cookie, dict):
            continue
        name = str(cookie.get("name") or "")
        if name.endswith("PSIDRTS") and str(cookie.get("value") or ""):
            return True
    return False


def cookie_value(cookies: list | None, name: str) -> str:
    """Return YouTube-scoped cookie value for *name* (preferring studio.youtube.com)."""
    target = str(name or "")
    if not target:
        return ""
    best_value = ""
    best_priority = -1
    for cookie in cookies or ():
        if not isinstance(cookie, dict):
            continue
        if str(cookie.get("name") or "") != target:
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
    return best_value


def sapisid_of(cookies: list | None) -> str:
    """Return YouTube-scoped SAPISID, falling back to __Secure-3PAPISID / __Secure-1PAPISID."""
    return (
        cookie_value(cookies, "SAPISID")
        or cookie_value(cookies, "__Secure-3PAPISID")
        or cookie_value(cookies, "__Secure-1PAPISID")
    )


def _rotated_at(cookies: list | None) -> float:
    """Rank cookie sets of the same session by latest expiry on rotating cookies."""
    newest = 0.0
    names = set(ROTATING_COOKIE_NAMES)
    for cookie in cookies or ():
        if not isinstance(cookie, dict):
            continue
        domain = str(cookie.get("domain") or "").strip().lstrip(".").casefold()
        if not _is_youtube_cookie_domain(domain):
            continue
        if str(cookie.get("name") or "") not in names:
            continue
        raw = cookie.get("expirationDate")
        if raw is None:
            raw = cookie.get("expiry")
        if raw is None:
            continue
        try:
            newest = max(newest, float(raw))
        except (TypeError, ValueError):
            continue
    return newest


def sync_session_cookies(store, *, source_channel_id: str = "") -> int:
    """Copy newest rotated cookies to sibling channels sharing the same Google SID."""
    if store is None:
        return 0
    list_channels = getattr(store, "list_channels", None)
    set_cookies = getattr(store, "set_cookies", None)
    if not callable(list_channels) or not callable(set_cookies):
        return 0
    rows = list_channels()
    if not isinstance(rows, list):
        return 0

    sessions: dict[str, list[dict]] = {}
    for rec in rows:
        if not isinstance(rec, dict) or not rec.get("id"):
            continue
        cookies = rec.get("cookies") or []
        sid = cookie_value(cookies, "SID") or cookie_value(cookies, "__Secure-3PSID")
        if not sid:
            continue
        sessions.setdefault(sid, []).append(rec)

    clean_source = str(source_channel_id or "").strip()
    updated = 0
    for records in sessions.values():
        if len(records) < 2:
            continue
        max_rot = max(_rotated_at(r.get("cookies") or []) for r in records)
        if max_rot > 0.0:
            newest = max(
                records,
                key=lambda r: (
                    _rotated_at(r.get("cookies") or []),
                    1 if str(r.get("id") or "") == clean_source else 0,
                ),
            )
        elif clean_source:
            matches = [
                r
                for r in records
                if str(r.get("id") or "") == clean_source
                and has_session_cookies(r.get("cookies") or [])
            ]
            if not matches:
                continue
            newest = matches[0]
        else:
            continue

        newest_id = str(newest.get("id") or "")
        newest_cookies = newest.get("cookies") or []
        for rec in records:
            rec_id = str(rec.get("id") or "")
            if not rec_id or rec_id == newest_id:
                continue
            base = merge_cookies_for_storage(rec.get("cookies") or [], [])
            merged = merge_cookies_for_storage(base, newest_cookies)
            if merged != base and has_session_cookies(merged):
                if set_cookies(rec_id, merged):
                    updated += 1
    return updated


def capture_driver_cookies_for_storage(driver, existing_cookies: list | None = None) -> list:
    """Capture YouTube-scoped cookies from Chrome via get_cookies() and merge with existing."""
    raw_fresh: list = []
    get_cookies = getattr(driver, "get_cookies", None)
    if callable(get_cookies):
        raw_fresh = get_cookies() or []
    return merge_cookies_for_storage(existing_cookies or [], raw_fresh)


def youtube_cookie_header_string(cookies: list | None) -> str:
    """Build a deduplicated Cookie header using only YouTube-scoped cookies."""
    selected: dict[str, tuple[int, str]] = {}
    for cookie in cookies or ():
        if not isinstance(cookie, dict):
            continue
        domain = str(cookie.get("domain") or "").strip().lstrip(".").casefold()
        if not _is_youtube_cookie_domain(domain):
            continue
        name = str(cookie.get("name") or "").strip()
        value = cookie.get("value")
        if not name or value is None:
            continue
        priority = 2 if domain == "studio.youtube.com" else 1
        prev = selected.get(name)
        if prev is None or priority >= prev[0]:
            selected[name] = (priority, str(value))
    return "; ".join(f"{name}={value}" for name, (_prio, value) in selected.items())


def merge_requests_response_cookies(existing_cookies: list, response) -> list | None:
    """Return merged cookie list if a requests response rotated any YouTube cookies."""
    jar = getattr(response, "cookies", None)
    if not isinstance(jar, requests.cookies.RequestsCookieJar) or len(jar) == 0:
        return None
    fresh: list[dict] = []
    for c in jar:
        domain = str(getattr(c, "domain", "") or "")
        if not _is_youtube_cookie_domain(domain):
            continue
        entry = {
            "name": str(getattr(c, "name", "") or ""),
            "value": str(getattr(c, "value", "") or ""),
            "domain": domain,
            "path": str(getattr(c, "path", "/") or "/"),
            "secure": bool(getattr(c, "secure", False)),
        }
        expires = getattr(c, "expires", None)
        if expires is not None:
            try:
                entry["expiry"] = float(expires)
            except (TypeError, ValueError):
                pass
        fresh.append(entry)
    if not fresh:
        return None
    base = merge_cookies_for_storage(existing_cookies or [], [])
    merged = merge_cookies_for_storage(base, fresh)
    if merged == base:
        return None
    if not sapisid_of(merged):
        return None
    return merged


_SAMESITE_STORAGE_TO_CDP = {
    "lax": "Lax",
    "strict": "Strict",
    "unspecified": "None",
    "no_restriction": "None",
}


def studio_english_cookies(cookies: list | None) -> list:
    """Return a shallow-copied cookie list with YouTube PREF cookie forced to hl=en."""
    if not cookies:
        return []
    result: list[dict] = []
    has_pref = False
    for raw in cookies:
        if not isinstance(raw, dict):
            result.append(raw)
            continue
        item = dict(raw)
        if str(item.get("name") or "").strip().upper() == "PREF":
            has_pref = True
            val = str(item.get("value") or "").strip()
            if re.search(r"(?:^|&)hl=[^&]*", val):
                val = re.sub(r"(?:^|(?<=&))hl=[^&]*", "hl=en", val)
            else:
                val = f"{val}&hl=en" if val else "hl=en"
            item["value"] = val
        result.append(item)
    if not has_pref:
        result.append(
            {
                "name": "PREF",
                "value": "hl=en",
                "domain": ".youtube.com",
                "path": "/",
                "secure": True,
            }
        )
    return result


def inject_cookies_via_cdp(driver, cookies: list) -> int:
    """Inject cookies using Chrome DevTools Protocol. Returns attempted count."""
    driver.execute_cdp_cmd("Network.enable", {})

    attempted = 0
    for cookie in cookies:
        name = cookie.get("name")
        value = cookie.get("value")
        if not name or value is None:
            continue
        attempted += 1

        domain = cookie.get("domain") or ".youtube.com"
        if not _is_youtube_cookie_domain(domain):
            continue
        req_url = "https://studio.youtube.com"

        cdp_params = {
            "name": name,
            "value": value,
            "domain": domain,
            "path": cookie.get("path", "/"),
            "url": req_url,
            "secure": bool(cookie.get("secure", False)),
            "httpOnly": bool(cookie.get("httpOnly", False)),
        }

        expires = cookie.get("expirationDate") or cookie.get("expiry")
        if expires is not None:
            cdp_params["expires"] = float(expires)

        raw_ss = cookie.get("sameSite", "unspecified")
        cdp_params["sameSite"] = _SAMESITE_STORAGE_TO_CDP.get(raw_ss.lower(), "None")

        try:
            driver.execute_cdp_cmd("Network.setCookie", cdp_params)
        except Exception:
            logger.debug(f"Failed to inject cookie: {name}")

    return attempted
