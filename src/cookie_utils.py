# RECOVERED: reconstructed from CPython 3.12 bytecode
"""
Cookie utilities: normalise Selenium cookies for storage and inject via CDP.
"""

import re

import requests
from loguru import logger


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
        priority = 2 if domain == "studio.youtube.com" else (1 if domain == "youtube.com" or domain.endswith(".youtube.com") else 1)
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
    if not any(c.get("name") == "SAPISID" and c.get("value") for c in merged):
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
