"""Cookie-based Muse AI video generator ported cleanly without Qt dependencies."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import unquote, urlparse

from loguru import logger
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.keys import Keys
from webdriver_manager.chrome import ChromeDriverManager

from src.paths import get_data_dir
from src.task_runtime import TaskStopped, check_stopped, register_driver
from src.utils import (
    _bundled_chromedriver,
    _chrome_major_version,
    _driver_major_version,
    get_video_duration,
)

MUSE_DEFAULT_URL = "https://muse.ai/"

DEFAULT_MUSE_PROMPT = (
    "Cinematic, photorealistic, slow smooth camera movement, peaceful emotional atmosphere, "
    "soft cinematic lighting, beautiful natural colors, elegant composition, subtle motion, "
    "shallow depth of field, highly detailed, 4K HDR, no people, no animals, no text, no logo, "
    "no sudden movement, no camera shake."
)

MUSE_APP_SELECTORS = (
    "[data-testid*='account' i]",
    "[data-testid*='avatar' i]",
    "[aria-label*='account' i]",
    "[aria-label*='profile' i]",
    "img[alt*='avatar' i]",
    "[data-testid*='composer' i]",
    "[aria-label*='chat' i]",
    "textarea",
    "[contenteditable='true'][role='textbox']",
)

CLICKABLE_SELECTOR = "button, [role='button'], a[role='button'], a"
ATTACH_TEXTS = ("attach", "upload", "add image", "thêm ảnh", "tải ảnh lên")

QUOTA_MARKERS = (
    "usage limit reached",
    "you've reached your limit",
    "you have reached your limit",
    "upgrade to continue",
    "hết lượt tạo video",
    "tài khoản đã hết lượt",
    "quota đã dùng",
    "hạn mức free tuần",
    "sắp chạm giới hạn",
    "hạn mức sẽ reset",
    "chờ reset",
    "out of credits",
    "insufficient credits",
)

DISCONNECTED_MARKERS = (
    "ngắt kết nối muse",
    "đã ngắt kết nối muse",
    "disconnected from muse",
    "gửi phiếu yêu cầu hỗ trợ",
    "chúng tôi đã ngắt kết nối",
    "đã ngắt kết nối",
    "connection lost",
    "reconnect to muse",
)

SUSPENDED_MARKERS = (
    "account suspended",
    "account blocked",
    "tài khoản bị khóa",
    "bị tạm khóa",
    "you have been blocked",
    "tài khoản đã bị đình chỉ",
)

EMAIL_REGEX = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


class MuseCookieError(RuntimeError):
    """Base error for Cookie-based Muse AI automation."""


class MuseAccountExhaustedError(MuseCookieError):
    """Raised when one or all Muse accounts run out of quota/credits."""


class MuseAccountExpiredError(MuseCookieError):
    """Raised when a Muse cookie session is disconnected, expired, or blocked."""


class MuseGenerationTimeoutError(MuseCookieError):
    """Raised when Muse does not produce a downloadable video within timeout."""


def _utc_now_formatted() -> str:
    return datetime.now().strftime("%d/%m %H:%M")


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def is_muse_quota_exhausted(text: str) -> bool:
    """Return True if Muse page/chat text indicates quota or credits exhausted."""
    if not text:
        return False
    lowered = text.lower()
    if any(marker in lowered for marker in QUOTA_MARKERS):
        return True
    patterns = (
        r"quota\s+đã\s+dùng",
        r"(sắp|đã)\s+chạm\s+giới\s+hạn",
        r"hết\s+lượt\s+tạo\s+video",
        r"hạn\s+mức\s+(free\s+)?tuần",
        r"hạn\s+mức\s+(sẽ\s+)?reset",
        r"chờ\s+reset",
        r"you('ve|\s+have)\s+reached\s+your\s+limit",
        r"upgrade\s+to\s+continue",
    )
    return any(re.search(pat, lowered) for pat in patterns)


def is_muse_disconnected_text(text: str) -> bool:
    """Return True if Muse reports a disconnected or expired session."""
    if not text:
        return False
    lowered = text.lower()
    return any(marker in lowered for marker in DISCONNECTED_MARKERS)


def is_muse_suspended_text(text: str) -> bool:
    """Return True if Muse reports a suspended or blocked account."""
    if not text:
        return False
    lowered = text.lower()
    return any(marker in lowered for marker in SUSPENDED_MARKERS)


@dataclass
class MuseCookieAccount:
    """One Cookie-authenticated Muse AI account entry."""

    account_id: str
    name: str
    email: str = ""
    cookies: list[dict[str, Any]] = field(default_factory=list)
    cookie_raw: str = ""
    status: str = "unchecked"  # active, expired, quota, error, unchecked, running
    status_message: str = "Chưa kiểm tra"
    last_checked: str = ""
    enabled: bool = True
    tasks_completed: int = 0
    created_at: str = ""

    @property
    def status_display(self) -> str:
        time_part = f" • {self.last_checked}" if self.last_checked else ""
        if self.status == "active":
            return f"Đang hoạt động{time_part}"
        if self.status == "expired":
            return f"Hết hạn / Cần cookie mới{time_part}"
        if self.status == "quota":
            return self.status_message or f"Hết lượt tạo video{time_part}"
        if self.status == "running":
            return "Đang chạy tạo video"
        if self.status == "error":
            return (self.status_message or "Lỗi") + time_part
        return f"Chưa kiểm tra{time_part}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MuseCookieAccount":
        return cls(
            account_id=str(data.get("account_id") or ""),
            name=str(data.get("name") or "Muse"),
            email=str(data.get("email") or ""),
            cookies=list(data.get("cookies") or []),
            cookie_raw=str(data.get("cookie_raw") or ""),
            status=str(data.get("status") or "unchecked"),
            status_message=str(data.get("status_message") or "Chưa kiểm tra"),
            last_checked=str(data.get("last_checked") or ""),
            enabled=bool(data.get("enabled", True)),
            tasks_completed=int(data.get("tasks_completed") or 0),
            created_at=str(data.get("created_at") or ""),
        )


def _try_decode_jwt_payload(token: str) -> dict[str, Any] | None:
    parts = token.strip().split(".")
    if len(parts) != 3:
        return None
    try:
        payload_b64 = parts[1]
        rem = len(payload_b64) % 4
        if rem > 0:
            payload_b64 += "=" * (4 - rem)
        decoded = base64.urlsafe_b64decode(payload_b64.encode("utf-8")).decode(
            "utf-8", errors="ignore"
        )
        data = json.loads(decoded)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _is_valid_email(email: str) -> bool:
    if not email or "@" not in email:
        return False
    em = email.strip().lower()
    invalid_exts = (
        ".webp", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".bmp",
        ".css", ".js", ".html", ".woff", ".woff2", ".ttf", ".mp4", ".mp3",
    )
    if any(em.endswith(ext) for ext in invalid_exts):
        return False
    if "@2x." in em or "@3x." in em or em.startswith(("icon-", "image-")):
        return False
    parts = em.split("@")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return False
    domain_parts = parts[1].split(".")
    return len(domain_parts) >= 2 and len(domain_parts[-1]) >= 2


def extract_email_from_text_or_cookies(
    raw_text: str,
    cookies: list[dict[str, Any]],
    filename: str = "",
) -> str:
    """Best-effort extraction of email from filename, cookies, JWT payload, or raw text."""
    for candidate_source in (filename, raw_text):
        if not candidate_source:
            continue
        decoded = unquote(candidate_source)
        for match in EMAIL_REGEX.findall(decoded):
            if _is_valid_email(match):
                return match.strip()

    for cookie in cookies:
        val = unquote(str(cookie.get("value") or ""))
        for match in EMAIL_REGEX.findall(val):
            if _is_valid_email(match):
                return match.strip()
        jwt_data = _try_decode_jwt_payload(val)
        if jwt_data:
            for key in ("email", "user_email", "sub", "preferred_username"):
                candidate = str(jwt_data.get(key) or "").strip()
                if _is_valid_email(candidate):
                    return candidate
    return ""


def parse_muse_cookies(raw: str) -> list[dict[str, Any]]:
    """Parse Muse AI cookies from JSON, Netscape cookies.txt, or raw HTTP Cookie header."""
    text = str(raw or "").strip()
    if not text:
        return []

    parsed_raw: list[dict[str, Any]] = []

    try:
        data = json.loads(text)
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and "name" in item and "value" in item:
                    parsed_raw.append(item)
        elif isinstance(data, dict):
            if isinstance(data.get("cookies"), list):
                for item in data["cookies"]:
                    if isinstance(item, dict) and "name" in item and "value" in item:
                        parsed_raw.append(item)
            elif "name" in data and "value" in data:
                parsed_raw.append(data)
            else:
                for key, val in data.items():
                    if isinstance(val, (str, int, float, bool)):
                        parsed_raw.append({"name": str(key), "value": str(val)})
    except Exception:
        pass

    if not parsed_raw:
        lines = [
            line.strip()
            for line in text.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        for line in lines:
            parts = line.split("\t")
            if len(parts) >= 7:
                parsed_raw.append(
                    {
                        "domain": parts[0],
                        "path": parts[2],
                        "secure": parts[3].upper() == "TRUE",
                        "expirationDate": parts[4],
                        "name": parts[5],
                        "value": parts[6],
                    }
                )
                continue
            header_line = line[7:].strip() if line.lower().startswith("cookie:") else line
            if "=" in header_line:
                for pair in header_line.split(";"):
                    if "=" in pair:
                        k, v = pair.split("=", 1)
                        if k.strip():
                            parsed_raw.append({"name": k.strip(), "value": v.strip()})

    normalized: list[dict[str, Any]] = []
    now_ts = datetime.now().timestamp()
    for item in parsed_raw:
        name = str(item.get("name") or "").strip()
        value = str(item.get("value") or "").strip()
        if not name:
            continue
        raw_domain = str(item.get("domain") or "").strip().lower()
        if not raw_domain or "muse.ai" not in raw_domain:
            domain = ".muse.ai"
        else:
            domain = raw_domain if raw_domain.startswith(".") else f".{raw_domain}"
        cookie_dict: dict[str, Any] = {
            "name": name,
            "value": value,
            "domain": domain,
            "path": str(item.get("path") or "/"),
            "secure": bool(item.get("secure", True)),
        }
        if "httpOnly" in item:
            cookie_dict["httpOnly"] = bool(item["httpOnly"])
        exp_raw = item.get("expiry") if item.get("expiry") is not None else item.get("expirationDate")
        if exp_raw is not None:
            try:
                exp_int = int(float(exp_raw))
                if exp_int > now_ts:
                    cookie_dict["expiry"] = exp_int
            except Exception:
                pass
        normalized.append(cookie_dict)

    return normalized


def _cookie_signature(account: MuseCookieAccount) -> str:
    if account.email:
        return f"email:{account.email.strip().lower()}"
    canonical = json.dumps(
        sorted((str(c.get("name") or ""), str(c.get("value") or "")) for c in account.cookies),
        ensure_ascii=False,
    )
    return "hash:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class MuseCookieAccountStore:
    """Thread-safe atomic JSON store for Muse Cookie accounts."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else (get_data_dir() / "muse_cookie_accounts.json")
        self._lock = threading.RLock()

    def _read_raw(self) -> dict[str, Any]:
        try:
            if self.path.is_file():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except (OSError, ValueError, TypeError):
            pass
        return {"version": 1, "accounts": []}

    def _write_raw(self, payload: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def all(self) -> list[MuseCookieAccount]:
        with self._lock:
            raw_list = self._read_raw().get("accounts") or []
            return [
                MuseCookieAccount.from_dict(item)
                for item in raw_list
                if isinstance(item, dict)
            ]

    def get(self, account_id: str) -> MuseCookieAccount | None:
        with self._lock:
            for acc in self.all():
                if acc.account_id == account_id:
                    return acc
            return None

    def save(self, account: MuseCookieAccount) -> None:
        with self._lock:
            accounts = [a for a in self.all() if a.account_id != account.account_id]
            accounts.append(account)
            self._write_raw({"version": 1, "accounts": [a.to_dict() for a in accounts]})

    def save_all(self, accounts: list[MuseCookieAccount]) -> None:
        with self._lock:
            self._write_raw({"version": 1, "accounts": [a.to_dict() for a in accounts]})

    def delete(self, account_id: str) -> bool:
        with self._lock:
            accounts = self.all()
            filtered = [a for a in accounts if a.account_id != account_id]
            if len(filtered) == len(accounts):
                return False
            self._write_raw({"version": 1, "accounts": [a.to_dict() for a in filtered]})
            return True

    def clear_all(self) -> None:
        with self._lock:
            self._write_raw({"version": 1, "accounts": []})

    def next_name(self) -> str:
        with self._lock:
            existing = {a.name for a in self.all()}
            idx = 1
            while f"Muse {idx}" in existing:
                idx += 1
            return f"Muse {idx}"

    def update_status(
        self,
        account_id: str,
        status: str,
        message: str,
        *,
        email: str | None = None,
        last_checked: str = "",
        increment_tasks: int = 0,
    ) -> bool:
        with self._lock:
            account = self.get(account_id)
            if not account:
                return False
            account.status = status
            account.status_message = message
            account.last_checked = last_checked or _utc_now_formatted()
            if email is not None and email.strip():
                account.email = email.strip()
            if increment_tasks:
                account.tasks_completed = int(account.tasks_completed or 0) + increment_tasks
            self.save(account)
            return True

    def set_enabled(self, account_id: str, enabled: bool) -> bool:
        with self._lock:
            account = self.get(account_id)
            if not account:
                return False
            account.enabled = bool(enabled)
            self.save(account)
            return True

    def import_from_raw(
        self,
        raw_text: str,
        default_name: str = "",
        default_email: str = "",
    ) -> MuseCookieAccount:
        cookies = parse_muse_cookies(raw_text)
        if not cookies:
            raise ValueError("Không tìm thấy cookie Muse hợp lệ (hỗ trợ JSON, Netscape hoặc Header).")
        detected_email = default_email.strip() or extract_email_from_text_or_cookies(raw_text, cookies)
        with self._lock:
            name = default_name.strip() or self.next_name()
            seed = f"{name}-{detected_email}-{_iso_now()}-{len(self.all())}"
            account_id = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
            account = MuseCookieAccount(
                account_id=account_id,
                name=name,
                email=detected_email,
                cookies=cookies,
                cookie_raw=raw_text,
                status="unchecked",
                status_message="Chưa kiểm tra",
                enabled=True,
                tasks_completed=0,
                created_at=_iso_now(),
            )
            self.save(account)
            return account

    def import_from_files(self, file_paths: list[Path | str]) -> list[MuseCookieAccount]:
        added: list[MuseCookieAccount] = []
        for raw_path in file_paths:
            path = Path(raw_path).resolve()
            if not path.is_file():
                continue
            try:
                content = path.read_text(encoding="utf-8", errors="ignore")
                cookies = parse_muse_cookies(content)
                if not cookies:
                    continue
                detected_email = extract_email_from_text_or_cookies(content, cookies, filename=path.name)
                if not detected_email:
                    detected_email = path.stem.strip()
                acc = self.import_from_raw(content, default_email=detected_email)
                added.append(acc)
            except Exception:
                continue
        return added

    def import_from_folder(self, folder_path: Path | str) -> list[MuseCookieAccount]:
        folder = Path(folder_path).resolve()
        if not folder.is_dir():
            raise ValueError(f"Thư mục cookie không tồn tại: {folder}")
        files = sorted(
            [f for f in folder.iterdir() if f.is_file() and f.suffix.lower() in {".json", ".txt"}],
            key=lambda x: x.name.lower(),
        )
        return self.import_from_files(files)

    def import_from_visual_loop_studio(
        self,
        source_path: Path | str | None = None,
    ) -> list[MuseCookieAccount]:
        """Import non-duplicate Muse Cookie accounts saved by VisualLoopStudio if present."""
        if source_path is None:
            local_app_data = Path(
                os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")
            )
            source_path = local_app_data / "VisualLoopStudio" / "data" / "muse_cookie_accounts.json"
        src = Path(source_path)
        if not src.is_file():
            return []
        try:
            payload = json.loads(src.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return []
        raw_accounts = payload.get("accounts") if isinstance(payload, dict) else []
        if not isinstance(raw_accounts, list):
            return []

        with self._lock:
            existing_sigs = {_cookie_signature(acc) for acc in self.all()}
            imported: list[MuseCookieAccount] = []
            for raw in raw_accounts:
                if not isinstance(raw, dict):
                    continue
                acc = MuseCookieAccount.from_dict(raw)
                if not acc.cookies and acc.cookie_raw:
                    acc.cookies = parse_muse_cookies(acc.cookie_raw)
                if not acc.cookies:
                    continue
                sig = _cookie_signature(acc)
                if sig in existing_sigs:
                    continue
                existing_sigs.add(sig)
                if not acc.account_id:
                    acc.account_id = hashlib.sha256(sig.encode("utf-8")).hexdigest()[:16]
                if not acc.name:
                    acc.name = self.next_name()
                self.save(acc)
                imported.append(acc)
            return imported


def _create_muse_driver(
    profile_dir: Path,
    download_dir: Path | None = None,
    *,
    headless: bool = True,
):
    profile_dir = Path(profile_dir).resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    options = webdriver.ChromeOptions()
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)
    options.add_argument("--log-level=3")
    options.add_argument("--disable-notifications")
    options.add_argument("--no-first-run")
    options.add_argument("--no-default-browser-check")
    options.add_argument(f"--user-data-dir={profile_dir}")
    if headless:
        options.add_argument("--headless=new")
        options.add_argument("--window-size=1600,1000")
        options.add_argument("--disable-gpu")
    if download_dir is not None:
        dl = Path(download_dir).resolve()
        dl.mkdir(parents=True, exist_ok=True)
        options.add_experimental_option(
            "prefs",
            {
                "download.default_directory": str(dl),
                "download.prompt_for_download": False,
                "download.directory_upgrade": True,
                "safebrowsing.enabled": True,
            },
        )

    bundled_driver = _bundled_chromedriver()
    chrome_major = _chrome_major_version()
    driver_major = _driver_major_version(bundled_driver) if bundled_driver else None
    if bundled_driver and (chrome_major is None or driver_major == chrome_major):
        try:
            return register_driver(
                webdriver.Chrome(service=Service(str(bundled_driver)), options=options)
            )
        except TaskStopped:
            raise
        except Exception as exc:
            logger.warning("Bundled ChromeDriver failed for Muse; falling back: {}", exc)

    return register_driver(
        webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=options)
    )


def inject_cookies_to_driver(
    driver: Any,
    cookies: list[dict[str, Any]],
    target_url: str = MUSE_DEFAULT_URL,
) -> None:
    """Inject normalized cookies into Chrome and reload target_url."""
    if not cookies:
        return
    try:
        driver.get(target_url)
    except Exception:
        pass
    try:
        driver.delete_all_cookies()
    except Exception:
        pass

    allowed_keys = {"name", "value", "path", "domain", "secure", "httpOnly", "expiry"}
    for cookie in cookies:
        clean = {k: v for k, v in cookie.items() if k in allowed_keys}
        try:
            driver.add_cookie(clean)
        except Exception:
            clean_no_domain = {k: v for k, v in clean.items() if k != "domain"}
            try:
                driver.add_cookie(clean_no_domain)
            except Exception:
                pass
    try:
        driver.refresh()
    except Exception:
        try:
            driver.get(target_url)
        except Exception:
            pass


def _find(driver: Any, by: str, selector: str) -> list[Any]:
    try:
        return list(driver.find_elements(by, selector))
    except Exception:
        return []


def _text(element: Any) -> str:
    try:
        return str(element.text or "")
    except Exception:
        return ""


def _attr(element: Any, name: str) -> str:
    try:
        return str(element.get_attribute(name) or "")
    except Exception:
        return ""


def _visible(element: Any) -> bool:
    try:
        return bool(element.is_displayed())
    except Exception:
        return False


def _clickable(element: Any) -> bool:
    try:
        return bool(element.is_displayed() and element.is_enabled())
    except Exception:
        return False


def _hostname(url: str) -> str:
    return (urlparse(str(url or "")).hostname or "").casefold().rstrip(".")


def _click_by_text(driver: Any, texts: tuple[str, ...]) -> bool:
    accepted = {value.casefold() for value in texts}
    for element in _find(driver, "css selector", CLICKABLE_SELECTOR):
        if not _clickable(element):
            continue
        labels = (_text(element), _attr(element, "aria-label"), _attr(element, "title"))
        normalized = {" ".join(label.split()).casefold() for label in labels if label}
        if any(label == v or label.startswith(v + " ") for label in normalized for v in accepted):
            try:
                element.click()
                return True
            except Exception:
                try:
                    driver.execute_script("arguments[0].click();", element)
                    return True
                except Exception:
                    continue
    return False


def dismiss_muse_popups(driver: Any) -> None:
    """Close non-chat announcement dialogs without clicking Stop/Cancel/Delete."""
    try:
        driver.execute_script(
            """
            const dialogs = document.querySelectorAll('[role=dialog]:not([data-state=closed]),[role=alertdialog]');
            for (const d of dialogs) {
                if (d.closest('[data-message-role], [data-testid*="composer" i], [data-testid*="chat" i]')) continue;
                const b = [...d.querySelectorAll('button')].find(x => {
                    const aria = (x.getAttribute('aria-label') || '').trim().toLowerCase();
                    const txt = (x.innerText || '').trim().toLowerCase();
                    if (/stop|dừng|cancel|hủy|xóa|delete|trash/i.test(aria + ' ' + txt)) return false;
                    return /^(đóng|close|bỏ qua|skip|để sau|not now|got it|đã hiểu)$/i.test(txt)
                        || /^(đóng|close|skip)$/i.test(aria)
                        || x.getAttribute('data-slot') === 'dialog-close';
                });
                if (b) { try { b.click(); } catch (e) {} }
            }
            """
        )
    except Exception:
        pass


def get_muse_recent_text(driver: Any) -> str:
    """Return recent chat messages + open dialog text on Muse page."""
    try:
        js_text = driver.execute_script(
            """
            const parts = [];
            const msgs = [...document.querySelectorAll('[data-message-item="true"],[data-message-role],[class*="message" i],[class*="bubble" i]')];
            msgs.slice(-5).forEach(m => parts.push(m.innerText || ''));
            const modals = [...document.querySelectorAll('[role="dialog"],[role="alert"],.modal,[class*="dialog" i],[class*="modal" i],[class*="alert" i]')];
            modals.forEach(m => parts.push(m.innerText || ''));
            if (parts.length === 0 && document.body) {
                parts.push(document.body.innerText || '');
            }
            return parts.filter(Boolean).join('\\n');
            """
        )
        if js_text:
            return str(js_text)
    except Exception:
        pass
    try:
        return " ".join(_text(el) for el in _find(driver, "tag name", "body"))
    except Exception:
        return ""


def upload_muse_image(driver: Any, image_path: Path) -> bool:
    """Attach the source thumbnail image to Muse AI chat composer."""
    resolved = Path(image_path).resolve()
    if not resolved.is_file() or resolved.stat().st_size <= 0:
        raise MuseCookieError(f"Không tìm thấy ảnh đầu vào cho Muse AI: {resolved}")

    inputs = _find(driver, "css selector", "input[type='file']")
    if not inputs:
        _click_by_text(driver, ATTACH_TEXTS)
        time.sleep(1.0)
        inputs = _find(driver, "css selector", "input[type='file']")

    for field in reversed(inputs):
        try:
            accept = _attr(field, "accept").casefold()
            if accept and "image" not in accept and not any(
                ext in accept for ext in (".png", ".jpg", ".jpeg", ".webp")
            ):
                continue
            field.send_keys(str(resolved))
            time.sleep(2.0)
            return True
        except Exception:
            continue
    raise MuseCookieError("Không tìm thấy ô tải ảnh lên trong giao diện Muse AI.")


def fill_muse_chat_prompt(driver: Any, text: str) -> bool:
    """Fill prompt safely into Muse chat input and trigger React state updates."""
    dismiss_muse_popups(driver)
    selectors = (
        "textarea[aria-label='Nhắn tin']",
        "textarea[placeholder*='nhắn tin' i]",
        "textarea[aria-label='Message']",
        "textarea[placeholder='Message']",
        "[data-testid='prompt-input']",
        "[data-testid*='composer' i] textarea",
        "textarea[aria-label*='prompt' i]",
        "textarea[placeholder*='prompt' i]",
        "[contenteditable='true'][role='textbox'][aria-label*='prompt' i]",
        "textarea",
        "[contenteditable='true'][role='textbox']",
        "[contenteditable='true']",
    )
    for selector in selectors:
        fields = _find(driver, "css selector", selector)
        for field in reversed(fields):
            if not _visible(field):
                continue
            try:
                is_sidebar = driver.execute_script(
                    'return !!arguments[0].closest("aside,nav,[data-testid*=\'sidebar\' i],[data-testid*=\'timeline\' i],[data-testid*=\'history\' i]");',
                    field,
                )
                if is_sidebar:
                    continue
            except Exception:
                pass
            try:
                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", field)
            except Exception:
                pass
            try:
                field.click()
                time.sleep(0.15)
                ok = driver.execute_script(
                    """
                    const el = arguments[0];
                    const val = arguments[1];
                    el.focus();
                    let inserted = false;
                    try {
                        if (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') {
                            el.select();
                        } else {
                            document.execCommand('selectAll', false, null);
                        }
                        inserted = document.execCommand('insertText', false, val);
                    } catch (e) {}
                    const cur = (el.value || el.innerText || '').trim();
                    if (!inserted || cur.length < 5) {
                        if (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') {
                            const proto = el.tagName === 'TEXTAREA'
                                ? window.HTMLTextAreaElement.prototype
                                : window.HTMLInputElement.prototype;
                            const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
                            if (setter) setter.call(el, val); else el.value = val;
                            el.dispatchEvent(new Event('input', { bubbles: true, composed: true }));
                            el.dispatchEvent(new Event('change', { bubbles: true, composed: true }));
                        } else {
                            el.innerText = val;
                            el.dispatchEvent(new Event('input', { bubbles: true, composed: true }));
                        }
                    }
                    return ((el.value || el.innerText || '').trim().length >= 5);
                    """,
                    field,
                    text,
                )
                if ok:
                    return True
                tag = str(field.tag_name or "").lower()
                if tag in {"textarea", "input"}:
                    field.clear()
                else:
                    field.send_keys(Keys.CONTROL, "a")
                lines = text.split("\n")
                for idx, line in enumerate(lines):
                    if line:
                        field.send_keys(line)
                    if idx < len(lines) - 1:
                        field.send_keys(Keys.SHIFT, Keys.ENTER)
                return True
            except Exception:
                continue
    return False


def submit_muse_chat_prompt(driver: Any) -> bool:
    """Click the Send/Generate button on Muse without hitting Stop/Cancel/Delete."""
    try:
        clicked = bool(
            driver.execute_script(
                """
                const isSidebar = el => !!el.closest("aside,nav,[data-testid*='sidebar' i],[data-testid*='timeline' i],[data-testid*='history' i]");
                const isChat = el => !!el.closest("[data-message-item='true'],[data-message-role],[data-message-group-id]");
                const isStop = el => /stop|dừng|cancel|hủy|abort|delete|xóa/i.test(
                    ((el.getAttribute('aria-label') || '') + ' ' + (el.innerText || '') + ' ' + (el.getAttribute('title') || '')).toLowerCase()
                );
                const selectors = [
                    'button[aria-label="Send" i]',
                    'button[aria-label*="send" i]',
                    'button[aria-label*="tạo" i]',
                    'button[aria-label*="gửi" i]',
                    'button[aria-label*="generate" i]',
                    'button[data-testid*="send" i]',
                    'button[data-testid*="generate" i]',
                    'button[type="submit"]'
                ];
                for (const sel of selectors) {
                    const btns = [...document.querySelectorAll(sel)].filter(b => {
                        if (isSidebar(b) || isChat(b) || isStop(b)) return false;
                        const r = b.getBoundingClientRect();
                        return r.width > 0 && r.height > 0 && !b.disabled && b.getAttribute('aria-disabled') !== 'true';
                    });
                    if (btns.length) {
                        const target = btns[btns.length - 1];
                        try { target.focus(); target.click(); return true; } catch (e) {}
                    }
                }
                return false;
                """
            )
        )
        if clicked:
            return True
    except Exception:
        pass
    return _click_by_text(driver, ("send", "generate", "create video", "create", "gửi", "tạo video"))


def mark_dom_pre_submit(driver: Any, seq: int) -> set[str]:
    """Tag all existing DOM video/message elements before prompt submission."""
    seen: set[str] = set()
    try:
        raw_srcs = driver.execute_script(
            """
            window.__muse_seen_srcs = window.__muse_seen_srcs || new Set();
            window.__muse_prompt_seq = arguments[0];
            const seqStr = String(arguments[0]);
            const existingVids = document.querySelectorAll(
                '[data-hatch-video-src], [data-hatch-video-wrapper], [data-message-item="true"] video, [data-message-role] video, video'
            );
            existingVids.forEach(v => {
                v.setAttribute('data-pre-submit-seq', seqStr);
                v.setAttribute('data-pre-submit', 'true');
                const vidEl = (v.tagName === 'VIDEO') ? v : v.querySelector('video');
                const srcTag = vidEl ? vidEl.querySelector('source') : null;
                const s = (
                    v.getAttribute('data-hatch-video-src') ||
                    (vidEl ? (vidEl.currentSrc || vidEl.src || vidEl.getAttribute('src') || '') : '') ||
                    (srcTag ? (srcTag.getAttribute('src') || srcTag.src || '') : '')
                ).trim();
                if (s) window.__muse_seen_srcs.add(s);
            });
            document.querySelectorAll('[data-message-item="true"],[data-message-role],[data-message-group-id],[class*="message" i]').forEach(m => {
                m.setAttribute('data-pre-submit-msg-seq', seqStr);
                m.setAttribute('data-pre-submit-msg', 'true');
            });
            return Array.from(window.__muse_seen_srcs);
            """,
            seq,
        )
        if isinstance(raw_srcs, list):
            seen.update(str(s).strip() for s in raw_srcs if s)
    except Exception:
        pass
    return seen


def anchor_submitted_prompt(driver: Any, seq: int) -> None:
    """Attach data-current-prompt-anchor to the newly submitted user message."""
    try:
        driver.execute_script(
            """
            const seqStr = String(arguments[0]);
            const users = [...document.querySelectorAll(
                '[data-message-role="user"],[data-role="user"],[data-author="user"],[data-testid*="user-message" i]'
            )].filter(m => m.getAttribute('data-pre-submit-msg-seq') !== seqStr);
            let target = users.length ? users[users.length - 1] : null;
            if (!target) {
                const anyNew = [...document.querySelectorAll(
                    '[data-message-item="true"],[data-message-role],[class*="message" i]'
                )].filter(m => m.getAttribute('data-pre-submit-msg-seq') !== seqStr);
                if (anyNew.length) target = anyNew[0];
            }
            if (target) target.setAttribute('data-current-prompt-anchor', seqStr);
            """,
            seq,
        )
    except Exception:
        pass


def query_fresh_muse_videos(
    driver: Any,
    seq: int,
    seen_srcs: set[str],
    seen_ids: set[str] | None = None,
) -> list[dict[str, str]]:
    """Return only videos rendered AFTER prompt anchor and not in pre-submit/seen sets."""
    excluded_ids = set(seen_ids or ())
    try:
        res = driver.execute_script(
            """
            window.__mavSeq = window.__mavSeq || 0;
            const seqStr = String(arguments[0]);
            const seenSrcsList = new Set(arguments[1] || []);
            const results = [];
            const seenLocal = new Set();
            const anchor = document.querySelector(`[data-current-prompt-anchor="${seqStr}"]`) ||
                           document.querySelector('[data-current-prompt-anchor]');
            const following = (a, b) => !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
            const candidates = document.querySelectorAll(
                '[data-hatch-video-src], [data-hatch-video-wrapper], [data-message-item="true"] video, [data-message-role] video, video'
            );
            candidates.forEach(w => {
                if (w.closest('[data-hatch-status-sidebar-avatar], [data-hatch-avatar-layer], [data-hatch-media-owner="avatar-layer"], aside, nav, header')) {
                    return;
                }
                if (w.getAttribute('data-pre-submit-seq') === seqStr ||
                    w.getAttribute('data-pre-submit') === 'true' ||
                    w.closest('[data-pre-submit="true"]') ||
                    w.closest('[data-pre-submit-msg="true"]')) {
                    return;
                }
                if (anchor && !following(anchor, w)) return;
                const vidEl = (w.tagName === 'VIDEO') ? w : w.querySelector('video');
                const srcTag = vidEl ? vidEl.querySelector('source') : null;
                const sourceSrc = srcTag ? (srcTag.getAttribute('src') || srcTag.src || '') : '';
                let src = (
                    w.getAttribute('data-hatch-video-src') ||
                    (vidEl ? (vidEl.currentSrc || vidEl.src || vidEl.getAttribute('src') || sourceSrc) : '') ||
                    ''
                ).trim();
                if (!src) {
                    const aLink = w.querySelector('a[href*=".mp4"], a[download]') ||
                                  w.parentElement?.querySelector('a[href*=".mp4"], a[download]');
                    if (aLink) src = (aLink.getAttribute('href') || aLink.href || '').trim();
                }
                if (!src) return;
                if (seenSrcsList.has(src) || (window.__muse_seen_srcs && window.__muse_seen_srcs.has(src))) return;
                if (/^data:image[/]/i.test(src) || /^https?:.*\\.(png|jpe?g|webp|gif)(?:[?#]|$)/i.test(src)) return;
                const r = w.getBoundingClientRect ? w.getBoundingClientRect() : null;
                if (r && r.width > 0 && r.height > 0 && (r.width < 120 || r.height < 120)) return;
                let mavId = w.dataset.mavId || (vidEl ? vidEl.dataset.mavId : '');
                if (!mavId) {
                    mavId = String(++window.__mavSeq);
                    w.dataset.mavId = mavId;
                    if (vidEl) vidEl.dataset.mavId = mavId;
                }
                if (seenLocal.has(src) || seenLocal.has(mavId)) return;
                seenLocal.add(src);
                seenLocal.add(mavId);
                results.push({ id: mavId, src: src });
            });
            return results;
            """,
            seq,
            list(seen_srcs),
        )
        if not isinstance(res, list):
            return []
        return [
            v
            for v in res
            if isinstance(v, dict)
            and v.get("src")
            and str(v.get("src")) not in seen_srcs
            and str(v.get("id") or "") not in excluded_ids
        ]
    except Exception:
        return []


def download_muse_video_file(
    driver: Any,
    video_info: dict[str, str],
    target_dest: Path,
    download_dir: Path | None = None,
) -> bool:
    """Download the generated Muse video using JS Blob fetch, HTTP, or browser download."""
    target_dest = Path(target_dest)
    target_dest.parent.mkdir(parents=True, exist_ok=True)
    video_src = str(video_info.get("src") or "").strip()
    video_id = str(video_info.get("id") or "").strip()
    if not video_src:
        return False

    # Tier 1: JS in-page fetch(..., credentials: include) -> base64
    try:
        driver.set_script_timeout(60)
        b64_data = driver.execute_async_script(
            """
            var src = arguments[0];
            var vidId = arguments[1];
            var done = arguments[arguments.length - 1];
            var timer = setTimeout(function() { done(null); }, 55000);
            var w = vidId ? document.querySelector('[data-mav-id="' + vidId + '"]') : null;
            var vidTag = w ? (w.tagName === 'VIDEO' ? w : w.querySelector('video')) : null;
            var srcTag = vidTag ? vidTag.querySelector('source') : null;
            var fetchUrl = (w && w.getAttribute('data-hatch-video-src')) ||
                           (vidTag && (vidTag.currentSrc || vidTag.src)) ||
                           (srcTag && srcTag.getAttribute('src')) || src;
            fetch(fetchUrl, { credentials: 'include' })
                .then(function(res) { if (!res.ok) throw new Error(res.status); return res.blob(); })
                .then(function(blob) {
                    var reader = new FileReader();
                    reader.onload = function() { clearTimeout(timer); done(String(reader.result).split(',')[1]); };
                    reader.onerror = function() { clearTimeout(timer); done(null); };
                    reader.readAsDataURL(blob);
                })
                .catch(function() { clearTimeout(timer); done(null); });
            """,
            video_src,
            video_id,
        )
        if b64_data:
            raw_bytes = base64.b64decode(b64_data)
            if len(raw_bytes) > 10240:
                target_dest.write_bytes(raw_bytes)
                return True
    except Exception:
        pass

    # Tier 2: Direct HTTPS download with driver cookies
    if video_src.startswith("https://"):
        try:
            cookie_parts = [
                f"{c['name']}={c['value']}"
                for c in (driver.get_cookies() or [])
                if "name" in c and "value" in c
            ]
            headers = {"User-Agent": "Mozilla/5.0"}
            if cookie_parts:
                headers["Cookie"] = "; ".join(cookie_parts)
            req = urllib.request.Request(video_src, headers=headers)
            with urllib.request.urlopen(req, timeout=60) as resp:
                content = resp.read()
                if len(content) > 10240:
                    target_dest.write_bytes(content)
                    return True
        except Exception:
            pass

    # Tier 3 & 4: DOM <a download> or UI download button + poll download_dir
    for trigger_mode in ("anchor", "button"):
        try:
            if trigger_mode == "anchor":
                driver.execute_script(
                    """
                    var a = document.createElement('a');
                    a.href = arguments[0];
                    a.download = arguments[1];
                    document.body.appendChild(a);
                    a.click();
                    a.remove();
                    """,
                    video_src,
                    target_dest.name,
                )
            else:
                dismiss_muse_popups(driver)
                buttons = _find(
                    driver,
                    "css selector",
                    "button[aria-label*='download' i], button[data-testid*='download' i], a[download]",
                )
                for btn in reversed(buttons):
                    try:
                        driver.execute_script("arguments[0].click();", btn)
                    except Exception:
                        pass
            if download_dir and download_dir.exists():
                deadline = time.monotonic() + 25.0
                while time.monotonic() < deadline:
                    check_stopped()
                    candidates = [
                        f
                        for f in download_dir.iterdir()
                        if f.is_file()
                        and not f.name.endswith((".crdownload", ".tmp"))
                        and f.stat().st_size > 10240
                    ]
                    if candidates:
                        newest = max(candidates, key=lambda x: x.stat().st_mtime)
                        shutil.move(str(newest), str(target_dest))
                        return True
                    time.sleep(1.0)
        except TaskStopped:
            raise
        except Exception:
            pass

    return False


def check_single_cookie_account(
    account: MuseCookieAccount,
    *,
    headless: bool = True,
    driver_factory: Any = None,
) -> tuple[bool, str, str]:
    """Validate whether a Muse Cookie account is logged in and healthy."""
    if not account.cookies:
        return False, account.email, "Không có cookie để kiểm tra"

    profile_dir = get_data_dir() / "muse_profiles" / f"check_{account.account_id}"
    driver = None
    try:
        driver = (
            driver_factory(profile_dir)
            if driver_factory
            else _create_muse_driver(profile_dir, headless=headless)
        )
        inject_cookies_to_driver(driver, account.cookies, target_url=MUSE_DEFAULT_URL)
        started = time.monotonic()
        detected_email = account.email
        is_active = False

        while time.monotonic() - started < 8.0:
            check_stopped()
            if _hostname(getattr(driver, "current_url", "")) == "muse.ai":
                page_lower = str(getattr(driver, "page_source", "") or "").lower()
                has_login = any(
                    b in page_lower
                    for b in ("log in with google", "sign in with google", ">log in<", ">sign in<")
                )
                if not has_login and any(
                    _visible(el)
                    for sel in MUSE_APP_SELECTORS
                    for el in _find(driver, "css selector", sel)
                ):
                    is_active = True
                    break
            time.sleep(0.5)

        if not is_active:
            return False, detected_email, "Hết hạn hoặc chưa đăng nhập"

        recent = get_muse_recent_text(driver)
        if is_muse_suspended_text(recent):
            return False, detected_email, "Tài khoản bị khóa / chặn"
        if is_muse_disconnected_text(recent):
            return False, detected_email, "Đã ngắt kết nối Muse"
        if is_muse_quota_exhausted(recent):
            return False, detected_email, "Tài khoản đã hết lượt tạo video"
        return True, detected_email, "Đang hoạt động"
    except TaskStopped:
        raise
    except Exception as exc:
        return False, account.email, f"Lỗi kiểm tra: {exc}"
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass


class _SingleMuseCookieSession:
    """Active Chrome session bound to one MuseCookieAccount."""

    def __init__(
        self,
        account: MuseCookieAccount,
        *,
        headless: bool = True,
        driver_factory: Any = None,
    ) -> None:
        self.account = account
        self.headless = headless
        self.driver_factory = driver_factory
        self.driver: Any = None
        self.download_dir: Path | None = None
        self.seen_ids: set[str] = set()
        self.seen_srcs: set[str] = set()
        self.prompt_seq = 0

    def _ensure_driver(self) -> Any:
        if self.driver is not None:
            try:
                _ = self.driver.current_window_handle
                return self.driver
            except Exception:
                self.close()
        profile_dir = get_data_dir() / "muse_profiles" / f"acc_{self.account.account_id}"
        download_dir = Path(tempfile.mkdtemp(prefix="muse_dl_"))
        self.download_dir = download_dir
        driver = (
            self.driver_factory(profile_dir, download_dir)
            if self.driver_factory
            else _create_muse_driver(profile_dir, download_dir, headless=self.headless)
        )
        try:
            inject_cookies_to_driver(driver, self.account.cookies, target_url=MUSE_DEFAULT_URL)
            time.sleep(2.0)
            dismiss_muse_popups(driver)
            init_text = get_muse_recent_text(driver)
            if is_muse_suspended_text(init_text):
                raise MuseAccountExpiredError("Tài khoản Muse đã bị khóa hoặc chặn.")
            if is_muse_disconnected_text(init_text):
                driver.refresh()
                time.sleep(2.5)
                dismiss_muse_popups(driver)
                init_text = get_muse_recent_text(driver)
                if is_muse_disconnected_text(init_text):
                    raise MuseAccountExpiredError("Muse báo đã ngắt kết nối; cookie hết hạn.")
            if is_muse_quota_exhausted(init_text):
                raise MuseAccountExhaustedError("Tài khoản Muse đã hết lượt tạo video.")
            self.driver = driver
            return driver
        except Exception:
            try:
                driver.quit()
            except Exception:
                pass
            raise

    def generate(
        self,
        image_path: Path,
        output_path: Path,
        prompt: str,
        *,
        on_progress: Callable[[str], None] | None = None,
        timeout_seconds: float = 360.0,
    ) -> Path:
        check_stopped()
        driver = self._ensure_driver()
        dismiss_muse_popups(driver)

        self.prompt_seq += 1
        seq = self.prompt_seq
        self.seen_srcs.update(mark_dom_pre_submit(driver, seq))

        if on_progress:
            on_progress(f"[{self.account.name}] Đang tải ảnh '{image_path.name}' lên Muse AI…")
        upload_muse_image(driver, image_path)

        if on_progress:
            on_progress(f"[{self.account.name}] Đang gửi prompt tạo video Muse AI…")
        if not fill_muse_chat_prompt(driver, prompt):
            raise MuseAccountExpiredError("Không thể điền prompt vào Muse AI; thử đổi tài khoản.")
        time.sleep(1.0)
        submit_muse_chat_prompt(driver)
        time.sleep(1.5)
        anchor_submitted_prompt(driver, seq)

        post_text = get_muse_recent_text(driver)
        if is_muse_suspended_text(post_text):
            raise MuseAccountExpiredError("Tài khoản Muse bị khóa/chặn.")
        if is_muse_disconnected_text(post_text):
            raise MuseAccountExpiredError("Muse ngắt kết nối phiên cookie.")
        if is_muse_quota_exhausted(post_text):
            raise MuseAccountExhaustedError("Tài khoản Muse đã hết quota/lượt tạo video.")

        start_wait = time.monotonic()
        target_vid: dict[str, str] | None = None
        while time.monotonic() - start_wait < timeout_seconds:
            check_stopped()
            elapsed = int(time.monotonic() - start_wait)
            if on_progress:
                on_progress(f"[{self.account.name}] Muse AI đang tạo video ({elapsed}s)…")
            dismiss_muse_popups(driver)
            poll_text = get_muse_recent_text(driver)
            if is_muse_suspended_text(poll_text):
                raise MuseAccountExpiredError("Tài khoản Muse bị khóa/chặn.")
            if is_muse_disconnected_text(poll_text):
                raise MuseAccountExpiredError("Muse báo đã ngắt kết nối phiên cookie.")
            if is_muse_quota_exhausted(poll_text):
                raise MuseAccountExhaustedError("Tài khoản Muse đã hết lượt tạo video.")

            fresh = query_fresh_muse_videos(driver, seq, self.seen_srcs, self.seen_ids)
            if fresh:
                target_vid = fresh[-1]
                break
            time.sleep(2.0)

        if not target_vid:
            raise MuseGenerationTimeoutError(
                f"Hết thời gian chờ Muse AI tạo video (quá {int(timeout_seconds)}s)."
            )

        if on_progress:
            on_progress(f"[{self.account.name}] Đang tải video Muse AI về máy…")
        temp_dl = Path(output_path).with_suffix(".muse.tmp.mp4")
        if not download_muse_video_file(driver, target_vid, temp_dl, self.download_dir):
            temp_dl.unlink(missing_ok=True)
            raise MuseCookieError("Không tải được file video từ Muse AI về máy.")

        if not temp_dl.is_file() or temp_dl.stat().st_size <= 10240:
            temp_dl.unlink(missing_ok=True)
            raise MuseCookieError("File video tải từ Muse AI không hợp lệ (quá nhỏ).")

        try:
            dur = get_video_duration(str(temp_dl))
        except Exception as exc:
            temp_dl.unlink(missing_ok=True)
            raise MuseCookieError(f"Video Muse AI bị lỗi định dạng: {exc}") from exc
        if dur <= 0:
            temp_dl.unlink(missing_ok=True)
            raise MuseCookieError("Video Muse AI có thời lượng bằng 0.")

        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        os.replace(temp_dl, output_path)
        if target_vid.get("id"):
            self.seen_ids.add(str(target_vid["id"]))
        if target_vid.get("src"):
            self.seen_srcs.add(str(target_vid["src"]))
        return Path(output_path)

    def close(self) -> None:
        if self.driver is not None:
            try:
                self.driver.quit()
            except Exception:
                pass
            self.driver = None
        if self.download_dir is not None and self.download_dir.exists():
            shutil.rmtree(self.download_dir, ignore_errors=True)
            self.download_dir = None


class MuseCookieVideoGenerator:
    """Rotating multi-account Cookie Muse AI video generator."""

    def __init__(
        self,
        store: MuseCookieAccountStore | None = None,
        *,
        headless: bool = True,
        driver_factory: Any = None,
        session_factory: Callable[[MuseCookieAccount], Any] | None = None,
    ) -> None:
        self.store = store or MuseCookieAccountStore()
        self.headless = headless
        self.driver_factory = driver_factory
        self.session_factory = session_factory
        self._active_session: Any = None
        self._active_account_id: str = ""

    def _candidate_accounts(self) -> list[MuseCookieAccount]:
        accounts = [a for a in self.store.all() if a.enabled and a.cookies]
        usable = [
            a
            for a in accounts
            if a.status not in {"expired", "quota", "error"}
        ]
        # Prefer verified active accounts first, then unchecked
        usable.sort(key=lambda a: (0 if a.status == "active" else 1, a.name.casefold()))
        return usable

    def _open_session(self, account: MuseCookieAccount) -> Any:
        if self._active_session is not None and self._active_account_id == account.account_id:
            return self._active_session
        self.close()
        if self.session_factory is not None:
            session = self.session_factory(account)
        else:
            session = _SingleMuseCookieSession(
                account,
                headless=self.headless,
                driver_factory=self.driver_factory,
            )
        self._active_session = session
        self._active_account_id = account.account_id
        return session

    def generate_video(
        self,
        image_path: Path | str,
        output_path: Path | str,
        prompt: str = "",
        *,
        on_progress: Callable[[str], None] | None = None,
        timeout_seconds: float = 360.0,
    ) -> Path:
        check_stopped()
        img = Path(image_path)
        out = Path(output_path)
        effective_prompt = str(prompt or "").strip() or DEFAULT_MUSE_PROMPT
        candidates = self._candidate_accounts()
        if not candidates:
            raise MuseAccountExhaustedError(
                "Không có tài khoản Cookie Muse AI khả dụng (đã hết hạn/hết lượt hoặc chưa thêm). "
                "Hãy thêm Cookie Muse AI hoặc kiểm tra lại tài khoản."
            )

        last_rotation_error: Exception | None = None
        for account in candidates:
            check_stopped()
            try:
                session = self._open_session(account)
                result = session.generate(
                    img,
                    out,
                    effective_prompt,
                    on_progress=on_progress,
                    timeout_seconds=timeout_seconds,
                )
                self.store.update_status(
                    account.account_id,
                    "active",
                    "Đang hoạt động",
                    increment_tasks=1,
                )
                return result
            except TaskStopped:
                raise
            except MuseAccountExhaustedError as exc:
                last_rotation_error = exc
                self.store.update_status(account.account_id, "quota", str(exc))
                logger.warning("Muse account {} exhausted: {}; rotating", account.name, exc)
                if on_progress:
                    on_progress(f"Tài khoản {account.name} hết quota; đang chuyển tài khoản Muse khác…")
                self.close()
                continue
            except MuseAccountExpiredError as exc:
                last_rotation_error = exc
                self.store.update_status(account.account_id, "expired", str(exc))
                logger.warning("Muse account {} expired: {}; rotating", account.name, exc)
                if on_progress:
                    on_progress(f"Tài khoản {account.name} hết hạn/lỗi phiên; đang chuyển tài khoản khác…")
                self.close()
                continue

        raise MuseAccountExhaustedError(
            f"Tất cả tài khoản Cookie Muse AI đều đã hết quota hoặc hết hạn ({last_rotation_error})."
        )

    def close(self) -> None:
        if self._active_session is not None:
            try:
                self._active_session.close()
            except Exception:
                pass
            self._active_session = None
            self._active_account_id = ""
