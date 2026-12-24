"""SQLite 数据库连接与表结构（所有模块共用本文件的 schema）。"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from .config import DATA_DIR, ensure_dirs

DB_PATH = DATA_DIR / "music.db"
_INIT_LOCK = threading.Lock()

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tracks (
    id TEXT PRIMARY KEY,              -- f"{provider}_{fid}"，只含字母数字下划线
    provider TEXT NOT NULL,           -- 'quark' / 'aliyun'
    fid TEXT NOT NULL,                -- 网盘文件 ID
    name TEXT NOT NULL,               -- 文件名（含扩展名）
    path TEXT NOT NULL,               -- 盘内完整路径，如 /音乐/歌单/周杰伦/周杰伦 - 晴天.flac
    parent_path TEXT NOT NULL DEFAULT '', -- 父目录完整路径
    parent_fid TEXT NOT NULL DEFAULT '',  -- 父目录 fid
    ext TEXT NOT NULL DEFAULT '',     -- 小写带点后缀，如 .flac
    size INTEGER NOT NULL DEFAULT 0,
    mtime INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT '',
    artist TEXT NOT NULL DEFAULT '',
    album TEXT NOT NULL DEFAULT '',
    artist_id TEXT NOT NULL DEFAULT '',
    album_id TEXT NOT NULL DEFAULT '',
    track_no INTEGER DEFAULT 0,
    disc_no INTEGER DEFAULT 0,
    year INTEGER DEFAULT 0,
    genre TEXT DEFAULT '',
    duration REAL DEFAULT 0,
    bitrate INTEGER DEFAULT 0,        -- kbps
    sample_rate INTEGER DEFAULT 0,
    suffix TEXT NOT NULL DEFAULT '',  -- flac / mp3 / ...
    content_type TEXT NOT NULL DEFAULT 'audio/mpeg',
    cover_path TEXT NOT NULL DEFAULT '', -- 本地缓存封面文件绝对路径（可空）
    cover_id TEXT NOT NULL DEFAULT '',   -- 对外 cover id（默认用 track id）
    tag_status TEXT NOT NULL DEFAULT '', -- ok / partial / filename / error（用于增量判断）
    importer_known INTEGER NOT NULL DEFAULT 0,
    netease_id TEXT NOT NULL DEFAULT '',
    netease_cover_done INTEGER NOT NULL DEFAULT 0,
    enriched INTEGER NOT NULL DEFAULT 0,
    enrich_tries INTEGER NOT NULL DEFAULT 0,
    lyrics TEXT NOT NULL DEFAULT '',
    lyrics_checked INTEGER NOT NULL DEFAULT 0,
    starred INTEGER NOT NULL DEFAULT 0,
    rating INTEGER NOT NULL DEFAULT 0,
    play_count INTEGER NOT NULL DEFAULT 0,
    last_played INTEGER NOT NULL DEFAULT 0,
    added_at INTEGER NOT NULL DEFAULT 0,
    missing INTEGER NOT NULL DEFAULT 0,   -- 可见性：0=展出，1=隐藏（文件不在 or 所属网盘未激活）
    gone INTEGER NOT NULL DEFAULT 0,      -- 1=文件确实已不在网盘/扫描目录（与"网盘未激活被隐藏"区分）
    UNIQUE(provider, fid)
);
CREATE INDEX IF NOT EXISTS idx_tracks_artist_id ON tracks(artist_id);
CREATE INDEX IF NOT EXISTS idx_tracks_album_id ON tracks(album_id);
CREATE INDEX IF NOT EXISTS idx_tracks_provider ON tracks(provider, missing);
CREATE INDEX IF NOT EXISTS idx_tracks_title ON tracks(title);
CREATE INDEX IF NOT EXISTS idx_tracks_path ON tracks(path);

CREATE TABLE IF NOT EXISTS playlists (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    comment TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT 'admin',
    public INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    changed INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS playlist_tracks (
    playlist_id TEXT NOT NULL,
    pos INTEGER NOT NULL,
    track_id TEXT NOT NULL,
    added_at INTEGER NOT NULL,
    PRIMARY KEY (playlist_id, pos)
);
CREATE INDEX IF NOT EXISTS idx_pt_pid ON playlist_tracks(playlist_id, pos);

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS dir_cache (
    provider TEXT NOT NULL,
    parent_fid TEXT NOT NULL,
    path TEXT NOT NULL DEFAULT '',
    items_json TEXT NOT NULL DEFAULT '[]',
    updated_at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (provider, parent_fid)
);
"""


def connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    ensure_dirs()
    # isolation_level=None 启用 autocommit：每条 SQL 执行完立即提交，
    # 杜绝隐式事务未 commit 导致的长期写锁占用（并发扫描/enrich/Web 查询不再互锁）。
    con = sqlite3.connect(str(db_path or DB_PATH), timeout=5, isolation_level=None, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=5000")
    con.execute("PRAGMA foreign_keys=ON")
    return con


def init_db() -> None:
    with _INIT_LOCK:
        con = connect()
        try:
            con.executescript(SCHEMA_SQL)
            # 迁移：老库补 gone 列（1=文件已不在网盘；0=可见/仅被"网盘未激活"隐藏）
            cols = {r[1] for r in con.execute("PRAGMA table_info(tracks)").fetchall()}
            if "gone" not in cols:
                con.execute("ALTER TABLE tracks ADD COLUMN gone INTEGER NOT NULL DEFAULT 0")
                # 老库里 missing=1 只可能是"文件真的没了"（当时还没有单网盘隐藏概念）
                con.execute("UPDATE tracks SET gone = CASE WHEN missing = 1 THEN 1 ELSE 0 END")
            con.commit()
        finally:
            con.close()
