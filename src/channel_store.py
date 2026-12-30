# RECOVERED: reconstructed from CPython 3.12 bytecode
"""
SQLite-based channel storage.

Replaces the old file-based (info.json + cookies.pkl) approach with a single
SQLite database stored in the platform-specific application data directory.
"""

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

from src.paths import get_data_dir


def _default_db_path() -> Path:
    return get_data_dir() / "channels.db"


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError:
        pass
    return conn


def _compute_cookies_expires_at(cookies: list) -> Optional[int]:
    """Return the earliest expiration timestamp among all cookies (unix seconds)."""
    expiries = []
    for c in cookies or []:
        if not isinstance(c, dict):
            continue
        raw = c.get("expiry") or c.get("expirationDate")
        if raw is None:
            continue
        expiries.append(int(float(raw)))
    return min(expiries) if expiries else None


_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS channels (
    id                    TEXT PRIMARY KEY,
    name                  TEXT,
    img_src               TEXT,
    sapisidhash           TEXT,
    delegated_session_id  TEXT,
    role                  TEXT,
    challenge             TEXT,
    botguardResponse      TEXT,
    cookies_json          TEXT NOT NULL DEFAULT '[]',
    cookies_expires_at    INTEGER,
    owner_email           TEXT NOT NULL DEFAULT '',
    studio_context_json   TEXT NOT NULL DEFAULT '{}',
    session_token         TEXT NOT NULL DEFAULT '',
    session_token_updated_at INTEGER NOT NULL DEFAULT 0,
    created_at            INTEGER NOT NULL,
    updated_at            INTEGER NOT NULL
)
"""


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(_CREATE_TABLE_SQL)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(channels)").fetchall()}
    if "cookies_expires_at" not in cols:
        conn.execute("ALTER TABLE channels ADD COLUMN cookies_expires_at INTEGER")
    if "overlay_png" not in cols:
        conn.execute("ALTER TABLE channels ADD COLUMN overlay_png TEXT")
    if "owner_email" not in cols:
        conn.execute("ALTER TABLE channels ADD COLUMN owner_email TEXT NOT NULL DEFAULT ''")
    if "studio_context_json" not in cols:
        conn.execute("ALTER TABLE channels ADD COLUMN studio_context_json TEXT NOT NULL DEFAULT '{}'")
    if "session_token" not in cols:
        conn.execute("ALTER TABLE channels ADD COLUMN session_token TEXT NOT NULL DEFAULT ''")
    if "session_token_updated_at" not in cols:
        conn.execute("ALTER TABLE channels ADD COLUMN session_token_updated_at INTEGER NOT NULL DEFAULT 0")
    conn.commit()


def _row_to_record(row: sqlite3.Row) -> dict:
    cookies = []
    raw = row["cookies_json"]
    if raw:
        try:
            cookies = json.loads(raw)
        except Exception:
            cookies = []
    try:
        studio_context = json.loads(row["studio_context_json"] or "{}")
    except (ValueError, TypeError):
        studio_context = {}
    return {
        "id": row["id"],
        "name": row["name"] or "",
        "img_src": row["img_src"] or "",
        "sapisidhash": row["sapisidhash"] or "",
        "delegated_session_id": row["delegated_session_id"] or "",
        "role": row["role"] or "",
        "challenge": row["challenge"] or "",
        "botguardResponse": row["botguardResponse"] or "",
        "cookies": cookies,
        "cookies_expires_at": row["cookies_expires_at"],
        "owner_email": row["owner_email"] or "",
        "studio_context": studio_context if isinstance(studio_context, dict) else {},
        "session_token": (
            row["session_token"] if "session_token" in row.keys() else ""
        ) or "",
        "session_token_updated_at": int(
            (row["session_token_updated_at"] if "session_token_updated_at" in row.keys() else 0) or 0
        ),
        "overlay_png": (
            row["overlay_png"] if "overlay_png" in row.keys() else ""
        ) or "",
    }


class ChannelStore:
    """Thin wrapper around an SQLite database for channel CRUD."""

    def __init__(self, db_path: Optional[Path] = None):
        # Production always uses this build's isolated AppData namespace.
        # An explicit path remains available only for unit tests.
        self._db_path = Path(db_path) if db_path is not None else _default_db_path()
        self._conn = None
        self._lock = threading.RLock()

    def is_initialized(self) -> bool:
        with self._lock:
            return self._conn is not None

    def init_db(self) -> None:
        with self._lock:
            if self._conn is None:
                self._conn = _connect(self._db_path)
                _ensure_schema(self._conn)

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.init_db()
        return self._conn

    def upsert_channel(self, record: dict) -> None:
        channel_id = record.get("id")
        now = int(time.time())
        name = record.get("name", "")
        img_src = record.get("img_src", "")
        sapisidhash = record.get("sapisidhash", "")
        delegated_session_id = record.get("delegated_session_id", "")
        role = record.get("role", "")
        challenge = record.get("challenge", "")
        botguardResponse = record.get("botguardResponse", "")
        cookies = record.get("cookies") or []
        cookies_json = json.dumps(cookies, ensure_ascii=False)
        cookies_expires_at = _compute_cookies_expires_at(cookies)
        owner_email = str(record.get("owner_email") or "").strip().casefold()
        studio_context = record.get("studio_context")
        studio_context_json = json.dumps(
            studio_context if isinstance(studio_context, dict) else {}, ensure_ascii=False
        )
        session_token = str(record.get("session_token") or "").strip()
        session_token_updated_at = (
            int(record.get("session_token_updated_at") or now)
            if session_token
            else 0
        )

        with self._lock:
            self.conn.execute(
                """
                INSERT INTO channels (
                    id, name, img_src, sapisidhash, delegated_session_id,
                    role, challenge, botguardResponse, cookies_json, cookies_expires_at,
                    owner_email, studio_context_json, session_token, session_token_updated_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,
                    img_src=excluded.img_src,
                    sapisidhash=excluded.sapisidhash,
                    delegated_session_id=excluded.delegated_session_id,
                    role=excluded.role,
                    challenge=excluded.challenge,
                    botguardResponse=excluded.botguardResponse,
                    cookies_json=excluded.cookies_json,
                    cookies_expires_at=excluded.cookies_expires_at,
                    owner_email=CASE WHEN excluded.owner_email != ''
                        THEN excluded.owner_email ELSE channels.owner_email END,
                    studio_context_json=CASE WHEN excluded.studio_context_json != '{}'
                        THEN excluded.studio_context_json ELSE channels.studio_context_json END,
                    session_token=excluded.session_token,
                    session_token_updated_at=excluded.session_token_updated_at,
                    updated_at=excluded.updated_at
                """,
                (
                    channel_id,
                    name,
                    img_src,
                    sapisidhash,
                    delegated_session_id,
                    role,
                    challenge,
                    botguardResponse,
                    cookies_json,
                    cookies_expires_at,
                    owner_email,
                    studio_context_json,
                    session_token,
                    session_token_updated_at,
                    now,
                    now,
                ),
            )
            self.conn.commit()

    def set_session_token(
        self,
        channel_id: str,
        session_token: str,
        *,
        updated_at: int | None = None,
    ) -> None:
        """Persist only the channel's active Studio session token."""
        clean_channel_id = str(channel_id or "").strip()
        clean_token = str(session_token or "").strip()
        if not clean_channel_id:
            return
        ts = int(time.time() if updated_at is None else updated_at) if clean_token else 0
        with self._lock:
            self.conn.execute(
                "UPDATE channels SET session_token=?, session_token_updated_at=? WHERE id=?",
                (clean_token, ts, clean_channel_id),
            )
            self.conn.commit()

    def clear_session_token(self, channel_id: str) -> None:
        """Remove a stored Studio session token without touching other fields."""
        self.set_session_token(channel_id, "")

    def set_cookies(self, channel_id: str, cookies: list) -> bool:
        """Update only stored cookies without touching updated_at or other metadata."""
        sapisidhash = ""
        try:
            from src.youtube_auth import generate_sapisidhash

            sapisidhash = generate_sapisidhash(cookies)
        except Exception:
            sapisidhash = ""
        return self.update_channel_cookies(channel_id, cookies, sapisidhash=sapisidhash)

    def update_channel_cookies(
        self,
        channel_id: str,
        cookies: list,
        *,
        sapisidhash: str = "",
    ) -> bool:
        """Update only rotated cookies (and optional sapisidhash) without clearing session_token."""
        clean_channel_id = str(channel_id or "").strip()
        if not clean_channel_id or not isinstance(cookies, list) or not cookies:
            return False
        cookies_json = json.dumps(cookies, ensure_ascii=False)
        cookies_expires_at = _compute_cookies_expires_at(cookies)
        with self._lock:
            if sapisidhash:
                cur = self.conn.execute(
                    "UPDATE channels SET cookies_json=?, cookies_expires_at=?, sapisidhash=? WHERE id=?",
                    (cookies_json, cookies_expires_at, str(sapisidhash), clean_channel_id),
                )
            else:
                cur = self.conn.execute(
                    "UPDATE channels SET cookies_json=?, cookies_expires_at=? WHERE id=?",
                    (cookies_json, cookies_expires_at, clean_channel_id),
                )
            self.conn.commit()
            return (cur.rowcount or 0) > 0

    def list_channels(self) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM channels ORDER BY updated_at DESC"
            ).fetchall()
        return [_row_to_record(r) for r in rows]

    def get_channel(self, channel_id: str) -> Optional[dict]:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM channels WHERE id = ?",
                (channel_id,),
            ).fetchone()
        return _row_to_record(row) if row else None

    def get_overlay_png(self, channel_id: str) -> str:
        """Đọc đường dẫn PNG overlay của kênh; trả chuỗi rỗng nếu chưa có."""
        with self._lock:
            row = self.conn.execute(
                "SELECT overlay_png FROM channels WHERE id = ?",
                (channel_id,),
            ).fetchone()
        if not row:
            return ""
        return row["overlay_png"] or ""

    def set_overlay_png(self, channel_id: str, path: str) -> None:
        """Lưu đường dẫn PNG tên kênh cho một kênh."""
        with self._lock:
            self.conn.execute(
                "UPDATE channels SET overlay_png=?, updated_at=? WHERE id=?",
                (path, int(time.time()), channel_id),
            )
            self.conn.commit()

    def delete_channel(self, channel_id: str) -> bool:
        with self._lock:
            cur = self.conn.execute(
                "DELETE FROM channels WHERE id = ?",
                (channel_id,),
            )
            self.conn.commit()
            return (cur.rowcount or 0) > 0


channel_store = ChannelStore()
