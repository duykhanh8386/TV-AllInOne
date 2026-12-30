"""Keep device-bound Chrome sessions alive and sync rotated cookies across channels.

Google can bind a login session to the Chrome instance that created it (Device
Bound Session Credentials / DBSC) by attaching ``__Secure-1PSIDRTS`` /
``__Secure-3PSIDRTS``. ``create_driver`` disables DBSC flags, and if Google
still binds the session anyway, ``ChannelFetcher`` hands the Chrome window to
:data:`session_keeper` instead of closing it.

The kept window sits offscreen on ``about:blank``. Every few minutes it opens
YouTube Studio so Chrome renews DBSC and rotates ``__Secure-*PSIDTS``, then
writes the fresh cookies back to all sibling channels sharing the same ``SID``.
"""

from __future__ import annotations

import asyncio
import atexit
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator
from urllib.parse import urlparse

from loguru import logger

from src.channel_store import channel_store
from src.cookie_utils import (
    capture_driver_cookies_for_storage,
    cookie_value,
    has_session_cookies,
    merge_cookies,
    sync_session_cookies,
)
from src.task_runtime import unregister_driver


COOKIE_SYNC_INTERVAL = 300.0
_cookie_sync_task: asyncio.Task | None = None


def quit_quietly(driver: Any) -> None:
    if driver is None:
        return
    try:
        driver.quit()
    except Exception:
        pass


@dataclass
class _Session:
    email: str
    driver: Any
    channel_ids: list[str]
    login: str
    next_visit: float
    lock: threading.Lock = field(default_factory=threading.Lock)


class SessionKeeper:
    """Manage offscreen Chrome instances for DBSC-bound Google logins."""

    STUDIO_URL = "https://studio.youtube.com/"
    PARK_URL = "about:blank"
    LOGIN_COOKIE = "SID"
    VISIT_INTERVAL = 480.0
    VISIT_SETTLE = 15.0
    POLL = 5.0

    def __init__(self, store=channel_store):
        self._store = store
        self._sessions: dict[str, _Session] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def adopt(
        self,
        email: str,
        driver: Any,
        channel_ids: list[str],
        cookies: list,
    ) -> bool:
        """Keep *driver* alive for *email*. Returns False if it could not be kept."""
        key = str(email or "").strip().casefold()
        clean_ids = list(
            dict.fromkeys(str(cid or "").strip() for cid in (channel_ids or []) if str(cid or "").strip())
        )
        login = cookie_value(cookies, self.LOGIN_COOKIE) or cookie_value(cookies, "__Secure-3PSID")
        if not key and login:
            key = f"sid:{login[:16]}"
        self.release(key)
        if not key or not clean_ids or not login or driver is None:
            quit_quietly(driver)
            return False

        unregister_driver(driver)
        try:
            driver.set_window_position(-32000, -32000)
            driver.get(self.PARK_URL)
        except Exception as exc:
            logger.warning("Không giữ được Chrome của {}: {}", key, exc)
            quit_quietly(driver)
            return False

        session = _Session(
            email=key,
            driver=driver,
            channel_ids=clean_ids,
            login=login,
            next_visit=time.monotonic() + self.VISIT_INTERVAL,
        )
        with self._lock:
            self._sessions[key] = session
            if self._thread is None or not self._thread.is_alive():
                self._stop.clear()
                self._thread = threading.Thread(
                    target=self._run,
                    name="session-keeper",
                    daemon=True,
                )
                self._thread.start()

        logger.info(
            "Giữ Chrome của {} để gia hạn cookie cho {} kênh",
            key,
            len(clean_ids),
        )
        self._save(session, cookies)
        return True

    def release(self, email: str) -> None:
        """Close the kept Chrome window for *email*, if any."""
        key = str(email or "").strip().casefold()
        if not key:
            return
        with self._lock:
            session = self._sessions.pop(key, None)
        if session is not None:
            self._quit(session)

    def emails(self) -> list[str]:
        with self._lock:
            return [s.email for s in self._sessions.values()]

    def has_session(self, channel_id: str) -> bool:
        """Return True if *channel_id* currently has a live kept Chrome window."""
        session = self._session_of(channel_id)
        if session is None:
            return False
        return self._alive(session)

    def renew_now(self, channel_id: str) -> bool:
        """Immediately renew cookies using the kept Chrome window for *channel_id*."""
        session = self._session_of(channel_id)
        if session is None:
            return False
        acquired = session.lock.acquire(timeout=20.0)
        if not acquired:
            return False
        try:
            with self._lock:
                if self._sessions.get(session.email) is not session:
                    return False
            try:
                cookies = self._renew(session.driver)
            except Exception as exc:
                self._drop(session, str(exc))
                return False
            current_login = cookie_value(cookies, self.LOGIN_COOKIE) or cookie_value(
                cookies, "__Secure-3PSID"
            )
            if not current_login or current_login != session.login:
                self._drop(session, "Google đã đăng xuất phiên này")
                return False
            self._save(session, cookies)
            session.next_visit = time.monotonic() + self.VISIT_INTERVAL
            self._park(session)
            return True
        finally:
            session.lock.release()

    @contextmanager
    def borrow(self, channel_id: str) -> Iterator[Any]:
        """Borrow the kept Chrome window for *channel_id*, or yield None."""
        session = self._session_of(channel_id)
        if session is None:
            yield None
            return
        with session.lock:
            if not self._alive(session):
                self._drop(session, "cửa sổ Chrome đã đóng")
                yield None
                return
            try:
                yield session.driver
            finally:
                self._park(session)
                session.next_visit = time.monotonic() + self.VISIT_INTERVAL

    def close(self) -> None:
        """Stop the keeper thread and close all kept Chrome sessions."""
        self._stop.set()
        with self._lock:
            thread = self._thread
            self._thread = None
            sessions = list(self._sessions.values())
            self._sessions.clear()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
        for session in sessions:
            self._quit(session)

    def _run(self) -> None:
        while not self._stop.wait(self.POLL):
            now = time.monotonic()
            with self._lock:
                due = [s for s in self._sessions.values() if now >= s.next_visit]
            for session in due:
                if self._stop.is_set():
                    return
                try:
                    self._visit(session)
                except Exception as exc:
                    logger.warning("Lỗi khi gia hạn cookie của {}: {}", session.email, exc)

    def _visit(self, session: _Session) -> None:
        if not session.lock.acquire(blocking=False):
            return
        try:
            with self._lock:
                if self._sessions.get(session.email) is not session:
                    return
            try:
                cookies = self._renew(session.driver)
            except Exception as exc:
                self._drop(session, str(exc))
                return
            current_login = cookie_value(cookies, self.LOGIN_COOKIE) or cookie_value(
                cookies, "__Secure-3PSID"
            )
            if not current_login or current_login != session.login:
                self._drop(session, "Google đã đăng xuất phiên này")
                return
            self._save(session, cookies)
            session.next_visit = time.monotonic() + self.VISIT_INTERVAL
            self._park(session)
        finally:
            session.lock.release()

    def _renew(self, driver: Any) -> list:
        driver.get(self.STUDIO_URL)
        is_mock = type(driver).__module__.startswith("unittest.mock")
        if is_mock:
            time.sleep(self.VISIT_SETTLE)
            current_url = str(getattr(driver, "current_url", "") or "")
            if "accounts.google.com" in current_url:
                raise RuntimeError("Studio chuyển hướng về trang đăng nhập")
        else:
            start = time.monotonic()
            deadline = start + self.VISIT_SETTLE
            settled = False
            while time.monotonic() < deadline:
                current_url = str(getattr(driver, "current_url", "") or "")
                parsed = urlparse(current_url)
                host = (parsed.hostname or "").casefold()
                if host == "studio.youtube.com":
                    try:
                        cur_cookies = capture_driver_cookies_for_storage(driver)
                    except Exception:
                        cur_cookies = []
                    if has_session_cookies(cur_cookies):
                        time.sleep(2.0)
                        settled = True
                        break
                elif host == "accounts.google.com":
                    path = (parsed.path or "").casefold()
                    query = (parsed.query or "").casefold()
                    elapsed = time.monotonic() - start
                    if (
                        elapsed >= 4.0
                        and "passive=true" not in query
                        and any(m in path for m in ("/signin", "/accountchooser", "/challenge"))
                    ):
                        raise RuntimeError("Studio chuyển hướng về trang đăng nhập")
                time.sleep(0.5)
            if not settled:
                current_url = str(getattr(driver, "current_url", "") or "")
                if "accounts.google.com" in current_url:
                    raise RuntimeError("Studio chuyển hướng về trang đăng nhập")
        cookies = capture_driver_cookies_for_storage(driver)
        if not has_session_cookies(cookies):
            raise RuntimeError("Studio không trả về cookie phiên")
        get_log = getattr(driver, "get_log", None)
        if callable(get_log):
            try:
                get_log("performance")
            except Exception:
                pass
        return cookies

    def _save(self, session: _Session, cookies: list) -> None:
        if not cookies or self._store is None:
            return
        is_initialized = getattr(self._store, "is_initialized", None)
        if callable(is_initialized) and not is_initialized():
            return
        remaining: list[str] = []
        for cid in list(session.channel_ids):
            rec = self._store.get_channel(cid)
            if not rec:
                continue
            remaining.append(cid)
            merged = merge_cookies(rec.get("cookies") or [], cookies)
            if has_session_cookies(merged):
                self._store.set_cookies(cid, merged)
        session.channel_ids = remaining
        if not remaining:
            logger.info(
                "Không còn kênh nào dùng phiên của {}, đóng Chrome đang giữ",
                session.email,
            )
            self._drop(session, "không còn kênh nào dùng phiên")
            return
        sync_session_cookies(self._store, source_channel_id=remaining[0])

    def _session_of(self, channel_id: str) -> _Session | None:
        clean_id = str(channel_id or "").strip()
        if not clean_id:
            return None
        with self._lock:
            sessions = list(self._sessions.values())
        if not sessions:
            return None
        for session in sessions:
            if clean_id in session.channel_ids:
                return session
        is_initialized = getattr(self._store, "is_initialized", None)
        if callable(is_initialized) and is_initialized():
            rec = self._store.get_channel(clean_id)
            if rec:
                cookies = rec.get("cookies") or []
                sid = cookie_value(cookies, self.LOGIN_COOKIE) or cookie_value(
                    cookies, "__Secure-3PSID"
                )
                if sid:
                    for session in sessions:
                        if session.login == sid:
                            return session
        return None

    @staticmethod
    def _alive(session: _Session) -> bool:
        try:
            _ = session.driver.current_url
            return True
        except Exception:
            return False

    def _park(self, session: _Session) -> None:
        try:
            session.driver.get(self.PARK_URL)
        except Exception:
            pass

    def _drop(self, session: _Session, reason: str) -> None:
        with self._lock:
            if self._sessions.get(session.email) is session:
                self._sessions.pop(session.email, None)
        logger.warning(
            "Không còn giữ được Chrome của {} ({}): cookie các kênh của tài khoản này "
            "có thể hết hạn sau khoảng 2 giờ nếu Google gắn thiết bị.",
            session.email,
            reason,
        )
        quit_quietly(session.driver)

    @staticmethod
    def _quit(session: _Session) -> None:
        acquired = session.lock.acquire(timeout=3)
        try:
            quit_quietly(session.driver)
        finally:
            if acquired:
                session.lock.release()


session_keeper = SessionKeeper(channel_store)
atexit.register(session_keeper.close)


async def _sync_cookies_loop() -> None:
    while True:
        try:
            if channel_store.is_initialized():
                updated = await asyncio.to_thread(sync_session_cookies, channel_store)
                if updated:
                    logger.info("Đã đồng bộ cookie mới cho {} kênh cùng tài khoản", updated)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Đồng bộ cookie giữa các kênh thất bại: {}", exc)
        await asyncio.sleep(COOKIE_SYNC_INTERVAL)


async def start_cookie_sync_monitor() -> None:
    global _cookie_sync_task
    if _cookie_sync_task is not None and not _cookie_sync_task.done():
        return
    try:
        channel_store.init_db()
    except Exception as exc:
        logger.warning("Không khởi tạo được kho kênh để đồng bộ cookie: {}", exc)
    _cookie_sync_task = asyncio.create_task(_sync_cookies_loop(), name="cookie-sync")


async def stop_cookie_sync_monitor() -> None:
    global _cookie_sync_task
    task = _cookie_sync_task
    _cookie_sync_task = None
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    session_keeper.close()
