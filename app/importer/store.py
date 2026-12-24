"""SQLite 持久化导入历史与 KV 配置（纯标准库）。"""

from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime

from .musiclib import core_title, norm_text, track_key


class Store:
    def __init__(self, db_path: str):
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(self.db_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS imports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    artist TEXT,
                    title TEXT,
                    track_key TEXT,
                    file_name TEXT,
                    quark_fid TEXT,
                    target_dir_fid TEXT,
                    target_path TEXT,
                    share_url TEXT,
                    status TEXT DEFAULT 'success',
                    created_at TEXT
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS kv (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
                """
            )
            self._conn.commit()

    def find_existing(self, artist: str, title: str) -> dict | None:
        key = track_key(artist, title)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM imports WHERE track_key = ? AND status = 'success' "
                "ORDER BY id DESC LIMIT 1",
                (key,),
            ).fetchone()
            if row is not None:
                d = dict(row)
                d["_fuzzy_artist"] = False
                return d
            if artist and norm_text(artist):
                ct = core_title(title)
                row = self._conn.execute(
                    "SELECT * FROM imports WHERE status = 'success' "
                    "AND substr(track_key, instr(track_key, '::') + 2) = ? "
                    "ORDER BY id DESC LIMIT 1",
                    (ct,),
                ).fetchone()
                if row is not None:
                    d = dict(row)
                    d["_fuzzy_artist"] = True
                    return d
        return None

    def record_import(
        self,
        artist,
        title,
        file_name,
        quark_fid,
        target_dir_fid,
        target_path,
        share_url,
        status="success",
    ) -> None:
        created_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        tk = track_key(artist or "", title or "")
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO imports
                (artist, title, track_key, file_name, quark_fid, target_dir_fid,
                 target_path, share_url, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    artist,
                    title,
                    tk,
                    file_name,
                    quark_fid,
                    target_dir_fid,
                    target_path,
                    share_url,
                    status,
                    created_at,
                ),
            )
            self._conn.commit()

    def list_history(self, limit: int = 100) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM imports ORDER BY id DESC LIMIT ?", (int(limit),)
            ).fetchall()
            return [dict(r) for r in rows]

    def set_kv(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)",
                (key, value),
            )
            self._conn.commit()

    def get_kv(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM kv WHERE key = ?", (key,)
            ).fetchone()
            return row["value"] if row is not None else None

    def close(self) -> None:
        with self._lock:
            self._conn.close()
