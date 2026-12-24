"""Subsonic REST API 1.16.1 + OpenSubsonic 部分扩展（纯标准库实现）。

约定：
- 所有 SQLite 连接统一走 ``_conn()``（默认 ``db.connect()``），测试可 patch 该函数指向临时库。
- 所有配置统一走 ``_cfg()``（默认 ``config.load_config()``），测试可 patch 该函数。
- ``dispatch`` 返回 ``SubsonicResult``；二进制流（音频/封面）通过 ``stream`` 字段交给 server 接管。
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import random
import re
import time
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from . import config as _config_mod
from . import db as _db_mod

log = logging.getLogger("subsonic")

VERSION = "1.16.1"
SERVER_TYPE = "cloud-music-server"
SERVER_VERSION = "1.0.0"
XML_NS = "http://subsonic.org/restapi"

MUSIC_FOLDER_NAMES = {"quark": "夸克网盘", "aliyun": "阿里云盘"}

# ---------------------------------------------------------------------------
# 基础辅助
# ---------------------------------------------------------------------------


def _cfg() -> dict:
    """读取配置（便于测试 patch）。"""
    return _config_mod.load_config()


def _conn():
    """建立数据库连接（便于测试 patch）。"""
    return _db_mod.connect()


def _now() -> int:
    return int(time.time())


def _iso(ts: Any) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(int(ts)).astimezone().isoformat(timespec="seconds")
    except Exception:
        return ""


def _norm_path(p: str) -> str:
    p = (p or "").replace("\\", "/").strip("/")
    while "//" in p:
        p = p.replace("//", "/")
    return p


def _multi(params: dict, key: str) -> list[str]:
    """把参数统一成 list[str]（兼容 str / list[str] / 逗号分隔）。"""
    v = params.get(key)
    if v is None:
        return []
    out: list[str] = []
    if isinstance(v, (list, tuple)):
        for item in v:
            if item is None:
                continue
            out.append(str(item))
    elif isinstance(v, str):
        out = [s for s in v.split(",") if s]
    else:
        out = [str(v)]
    return out


def _one(params: dict, key: str, default: str = "") -> str:
    v = params.get(key, default)
    if isinstance(v, (list, tuple)):
        return str(v[0]) if v else default
    if v is None:
        return default
    return str(v)


def _int_param(params: dict, key: str, default: int, minv: int | None = None, maxv: int | None = None) -> int:
    raw = _one(params, key, "")
    try:
        v = int(raw) if raw not in ("", None) else default
    except (TypeError, ValueError):
        v = default
    if minv is not None:
        v = max(v, minv)
    if maxv is not None:
        v = min(v, maxv)
    return v


def _scope_tracks_sql(sql: str, args: tuple | list) -> tuple[str, list]:
    """单网盘模式：所有对 tracks 表的查询自动限制在当前激活网盘内。

    与 library.sync_active_provider_visibility 的 missing 开关配合，形成双保险：
    即便曲库尚未重新扫描或切换瞬间，也绝不会展出未激活网盘的歌曲。
    """
    active = _active_provider_id()
    if not active:
        # 没有激活网盘 -> 一个曲目都不展出
        return " AND 1=0 ".join([sql, ""]) if "WHERE " in sql.upper() or " where " in sql else f"{sql} WHERE 1=0", list(args)
    # 已经带 provider=? 的查询（如按 musicFolderId / 目录 id 查特定网盘）若指向非激活网盘则返回空
    if "provider=?" in sql or "provider = ?" in sql:
        try:
            a2 = list(args)
            # 找到传给 provider=? 的参数值（保守：只处理 args 里出现过的 quark/aliyun）
            vals = [str(x) for x in a2 if str(x) in ("quark", "aliyun")]
            if vals and all(v != active for v in vals):
                return f"{sql} AND 1=0" if " WHERE " in sql or " WHERE\n" in sql else f"{sql} WHERE 1=0", list(args)
        except Exception:
            pass
        return sql, list(args)
    if " FROM tracks" not in sql and " from tracks" not in sql:
        return sql, list(args)
    # 插入到 GROUP BY / ORDER BY / LIMIT 之前
    import re as _re
    m = _re.search(r"\b(GROUP BY|ORDER BY|LIMIT)\b", sql, flags=_re.I)
    if " WHERE " in sql or " where " in sql:
        clause = f" AND provider='{active}'"
    else:
        clause = f" WHERE provider='{active}'"
    if m:
        pos = m.start()
        return sql[:pos] + clause + " " + sql[pos:].lstrip(), list(args)
    return sql + clause, list(args)


def _active_provider_id() -> str:
    try:
        return _config_mod.active_provider(_cfg())
    except Exception:
        try:
            prov = (_cfg().get("providers") or {})
            a = prov.get("active")
            return a if a in ("quark", "aliyun") else ""
        except Exception:
            return ""


def _q(sql: str, args: tuple | list = ()) -> list[dict]:
    sql, args = _scope_tracks_sql(sql, args)
    con = _conn()
    try:
        return [dict(r) for r in con.execute(sql, args).fetchall()]
    finally:
        con.close()


def _q1(sql: str, args: tuple | list = ()) -> dict | None:
    rows = _q(sql, args)
    return rows[0] if rows else None


# ---------------------------------------------------------------------------
# 虚拟目录 ID（可逆、无状态）
# ---------------------------------------------------------------------------


def _canon_dir_path(path: str) -> str:
    p = (path or "").replace("\\", "/").strip()
    if not p or p == "/":
        return ""
    return "/" + p.strip("/")


def make_dir_id(provider: str, path: str) -> str:
    raw = f"{provider}:{_canon_dir_path(path)}".encode("utf-8")
    return "dir_" + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def parse_dir_id(s: str) -> tuple[str, str]:
    s = (s or "").strip()
    if s.startswith("dir_"):
        s = s[4:]
    s += "=" * (-len(s) % 4)
    try:
        raw = base64.urlsafe_b64decode(s.encode("ascii")).decode("utf-8", "replace")
    except Exception:
        return "", ""
    provider, _, path = raw.partition(":")
    return provider, _canon_dir_path(path)


# ---------------------------------------------------------------------------
# SubsonicResult 与渲染
# ---------------------------------------------------------------------------


@dataclass
class SubsonicResult:
    status: int = 200
    body: bytes = b""
    content_type: str = "application/xml;charset=UTF-8"
    stream: dict | None = None


TEXT_KEYS = {"value"}
FORCE_CHILD_KEYS = {"folder"}


def _scalar(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def _obj_to_xml(tag: str, obj: Any) -> ET.Element:
    elem = ET.Element(tag)
    if isinstance(obj, dict):
        for key, val in obj.items():
            if val is None:
                continue
            if key in TEXT_KEYS:
                elem.text = _scalar(val)
            elif key in FORCE_CHILD_KEYS and not isinstance(val, (list, dict)):
                sub = ET.SubElement(elem, key)
                sub.text = _scalar(val)
            elif isinstance(val, list):
                for item in val:
                    elem.append(_obj_to_xml(key, item))
            elif isinstance(val, dict):
                elem.append(_obj_to_xml(key, val))
            else:
                elem.set(key, _scalar(val))
    elif isinstance(obj, list):
        for item in obj:
            elem.append(_obj_to_xml(tag, item))
    else:
        elem.text = _scalar(obj)
    return elem


def _make_root(status: str) -> ET.Element:
    return ET.Element(
        "subsonic-response",
        {
            "xmlns": XML_NS,
            "status": status,
            "version": VERSION,
            "type": SERVER_TYPE,
            "serverVersion": SERVER_VERSION,
            "openSubsonic": "true",
        },
    )


def _response_payload(ok: bool, payload: dict | None, error: dict | None) -> dict:
    base = {
        "status": "ok" if ok else "failed",
        "version": VERSION,
        "type": SERVER_TYPE,
        "serverVersion": SERVER_VERSION,
        "openSubsonic": True,
    }
    if ok and payload:
        base.update(payload)
    if not ok:
        base["error"] = error or {"code": 0, "message": "Unknown error"}
    return base


def _render_xml(root: dict) -> bytes:
    elem = _make_root(root.get("status", "ok"))
    for key, val in root.items():
        if key in ("status", "version", "type", "serverVersion", "openSubsonic"):
            continue
        elem.append(_obj_to_xml(key, val))
    return ET.tostring(elem, encoding="utf-8", xml_declaration=True)


def _render_json(root: dict, callback: str | None) -> bytes:
    text = json.dumps({"subsonic-response": root}, ensure_ascii=False)
    if callback:
        text = f"{callback}({text})"
    return text.encode("utf-8")


def _render_result(root: dict, fmt: str, callback: str | None) -> SubsonicResult:
    if fmt == "json":
        return SubsonicResult(
            body=_render_json(root, None),
            content_type="application/json;charset=UTF-8",
        )
    if fmt == "jsonp":
        if callback:
            return SubsonicResult(
                body=_render_json(root, callback),
                content_type="application/javascript;charset=UTF-8",
            )
        return SubsonicResult(
            body=_render_json(root, None),
            content_type="application/json;charset=UTF-8",
        )
    return SubsonicResult(
        body=_render_xml(root),
        content_type="application/xml;charset=UTF-8",
    )


def _fmt_info(params: dict) -> tuple[str, str | None]:
    fmt = (_one(params, "f") or "xml").lower()
    callback = _one(params, "callback") if fmt == "jsonp" else None
    return fmt, callback


def _ok(payload: dict, params: dict) -> SubsonicResult:
    fmt, cb = _fmt_info(params)
    return _render_result(_response_payload(True, payload, None), fmt, cb)


def _err(code: int, message: str, params: dict) -> SubsonicResult:
    fmt, cb = _fmt_info(params)
    return _render_result(_response_payload(False, None, {"code": code, "message": message}), fmt, cb)


# ---------------------------------------------------------------------------
# 鉴权
# ---------------------------------------------------------------------------


def check_auth(params: dict[str, Any]) -> str | None:
    """返回 None 表示通过；否则返回错误信息字符串。"""
    params = params or {}
    cfg = _cfg()
    server = cfg.get("server", {}) if isinstance(cfg, dict) else {}
    expected_username = server.get("username", "admin")
    username = params.get("u")
    if username is None:
        username = params.get("username")
    if username is None or str(username) != str(expected_username):
        return "Invalid username or password"
    password = server.get("password") or ""

    # 1) token + salt
    token = params.get("t") or params.get("token")
    salt = params.get("s") or params.get("salt")
    if token and salt:
        try:
            digest = hashlib.md5((password + str(salt)).encode("utf-8")).hexdigest()
        except Exception:
            digest = ""
        if digest.lower() == str(token).strip().lower():
            return None

    # 2) enc: 前缀
    p = params.get("p")
    if p is not None and isinstance(p, str) and p.startswith("enc:"):
        try:
            plain = bytes.fromhex(p[4:]).decode("utf-8", "replace")
        except Exception:
            plain = ""
        if plain == password:
            return None

    # 3) 明文
    if p is not None and str(p) == password:
        return None

    return "Invalid username or password"


# ---------------------------------------------------------------------------
# 数据转换
# ---------------------------------------------------------------------------


def _safe_component(s: str) -> str:
    s = (s or "").replace("/", "-").replace("\\", "-").strip()
    return s or "未知"


def _track_to_song(row: dict) -> dict:
    album_id = row.get("album_id") or ""
    artist_id = row.get("artist_id") or ""
    cover = row.get("cover_id") or row.get("id") or ""
    title = row.get("title") or row.get("name") or ""
    artist = row.get("artist") or ""
    album = row.get("album") or ""
    suffix = (row.get("suffix") or "").lstrip(".")
    song: dict = {
        "id": row.get("id") or "",
        "parent": album_id,
        "isDir": False,
        "title": title,
        "album": album,
        "artist": artist,
        "type": "music",
        "isVideo": False,
        "albumId": album_id,
        "artistId": artist_id,
        "coverArt": cover,
        "size": int(row.get("size") or 0),
        "contentType": row.get("content_type") or "audio/mpeg",
        "suffix": suffix,
        "path": f"{_safe_component(artist)}/{_safe_component(album)}/{_safe_component(title)}.{suffix}",
        "playCount": int(row.get("play_count") or 0),
        "created": _iso(row.get("added_at")),
    }
    track_no = int(row.get("track_no") or 0)
    if track_no:
        song["track"] = track_no
    disc_no = int(row.get("disc_no") or 0)
    if disc_no:
        song["discNumber"] = disc_no
    year = int(row.get("year") or 0)
    if year:
        song["year"] = year
    genre = row.get("genre") or ""
    if genre:
        song["genre"] = genre
    duration = int(float(row.get("duration") or 0))
    if duration:
        song["duration"] = duration
    bitrate = int(row.get("bitrate") or 0)
    if bitrate:
        song["bitRate"] = bitrate
    rating = int(row.get("rating") or 0)
    if rating:
        song["rating"] = rating
        song["userRating"] = rating
    starred = int(row.get("starred") or 0)
    if starred:
        song["starred"] = _iso(starred)
    return song


def _album_dict_from_rows(rows: list[dict]) -> dict:
    first = rows[0]
    duration = 0
    year = 0
    created = 0
    for r in rows:
        duration += int(float(r.get("duration") or 0))
        y = int(r.get("year") or 0)
        if not year and y:
            year = y
        a = int(r.get("added_at") or 0)
        if a and (not created or a < created):
            created = a
    cover = first.get("cover_id") or first.get("id") or first.get("album_id") or ""
    d = {
        "id": first.get("album_id") or "",
        "name": first.get("album") or "未知专辑",
        "artist": first.get("artist") or "",
        "artistId": first.get("artist_id") or "",
        "coverArt": cover,
        "songCount": len(rows),
        "duration": duration,
        "created": _iso(created),
        "isDir": True,
        "parent": first.get("artist_id") or "",
    }
    if year:
        d["year"] = year
    return d


def _album_summary(r: dict) -> dict:
    cover = r.get("cover") or r.get("album_id") or ""
    d = {
        "id": r.get("album_id") or "",
        "name": r.get("album") or "未知专辑",
        "artist": r.get("artist") or "",
        "artistId": r.get("artist_id") or "",
        "coverArt": cover,
        "songCount": int(r.get("song_count") or 0),
        "duration": int(float(r.get("duration") or 0)),
        "created": _iso(r.get("created_ts") or 0),
        "isDir": True,
        "parent": r.get("artist_id") or "",
    }
    if r.get("year"):
        d["year"] = int(r["year"])
    return d


def _first_letter(name: str) -> str:
    s = (name or "").strip()
    if not s:
        return "#"
    c = s[0]
    if "a" <= c.lower() <= "z":
        return c.upper()
    return "#"


def _group_artists(artists: list[dict]) -> list[dict]:
    groups: dict[str, list[dict]] = {}
    for a in artists:
        groups.setdefault(_first_letter(a["name"]), []).append(a)
    letters = sorted(groups.keys(), key=lambda k: (k == "#", k))
    return [{"name": k, "artist": groups[k]} for k in letters]


def _artist_list(params: dict) -> list[dict]:
    mf = _one(params, "musicFolderId")
    sql = (
        "SELECT artist_id, artist, COUNT(*) AS song_count, "
        "COUNT(DISTINCT CASE WHEN album_id!='' THEN album_id ELSE NULL END) AS album_count, "
        "MAX(cover_id) AS cover "
        "FROM tracks WHERE missing=0 AND artist_id!='' AND artist!=''"
    )
    args: list = []
    if mf in ("quark", "aliyun"):
        sql += " AND provider=?"
        args.append(mf)
    sql += " GROUP BY artist_id, artist ORDER BY artist COLLATE NOCASE"
    out = []
    for r in _q(sql, args):
        out.append(
            {
                "id": r["artist_id"],
                "name": r["artist"],
                "albumCount": int(r["album_count"] or 0),
                "songCount": int(r["song_count"] or 0),
                "coverArt": r["cover"] or r["artist_id"],
            }
        )
    return out


# ---------------------------------------------------------------------------
# 目录浏览
# ---------------------------------------------------------------------------


def _dir_children(provider: str, full: str) -> tuple[list[dict], list[str]]:
    """返回 (直接音乐文件列表, 直接子目录 norm path 列表)。full 为带前导斜杠的目录路径，空串表示根。"""
    con = _conn()
    try:
        if full == "":
            files = [
                dict(r)
                for r in con.execute(
                    "SELECT * FROM tracks WHERE provider=? AND missing=0 "
                    "AND (parent_path='' OR parent_path='/')",
                    (provider,),
                ).fetchall()
            ]
            sub_rows = [
                dict(r)
                for r in con.execute(
                    "SELECT DISTINCT parent_path FROM tracks WHERE provider=? AND missing=0 "
                    "AND parent_path NOT IN ('', '/')",
                    (provider,),
                ).fetchall()
            ]
        else:
            files = [
                dict(r)
                for r in con.execute(
                    "SELECT * FROM tracks WHERE provider=? AND missing=0 AND parent_path=?",
                    (provider, full),
                ).fetchall()
            ]
            sub_rows = [
                dict(r)
                for r in con.execute(
                    "SELECT DISTINCT parent_path FROM tracks WHERE provider=? AND missing=0 "
                    "AND parent_path!=? AND parent_path LIKE ?",
                    (provider, full, full + "/%"),
                ).fetchall()
            ]
    finally:
        con.close()

    prefix = _norm_path(full)
    seen: set[str] = set()
    subdirs: list[str] = []
    for r in sub_rows:
        pp = _norm_path(r.get("parent_path") or "")
        if not pp:
            continue
        if full == "":
            first = pp.split("/")[0]
        else:
            if not pp.startswith(prefix + "/"):
                continue
            first = pp[len(prefix) + 1 :].split("/")[0]
        if not first:
            continue
        child = first if full == "" else f"{prefix}/{first}"
        if child not in seen:
            seen.add(child)
            subdirs.append(child)
    subdirs.sort()
    return files, subdirs


def _directory_dict(provider: str, norm_path: str) -> dict:
    canon = _canon_dir_path(norm_path)  # "" 或 "/音乐/..."
    inner_norm = canon.strip("/")       # "" 或 "音乐/..."
    full = canon                        # "" 或 "/音乐/..."
    dir_id = make_dir_id(provider, canon)
    name = inner_norm.rsplit("/", 1)[-1] if inner_norm else "根目录"
    node: dict = {"id": dir_id, "name": name, "title": name, "isDir": True, "child": []}
    if canon:
        parent_norm = canon.rsplit("/", 1)[0] or "/"
        node["parent"] = make_dir_id(provider, parent_norm)
    files, subdirs = _dir_children(provider, full)
    for cn in subdirs:
        display = cn.rsplit("/", 1)[-1]
        child_canon = "/" + cn.strip("/")
        node["child"].append(
            {
                "id": make_dir_id(provider, child_canon),
                "parent": dir_id,
                "isDir": True,
                "title": display,
                "album": display,
            }
        )
    for row in files:
        node["child"].append(_track_to_song(row))
    return node


# ---------------------------------------------------------------------------
# LRC 解析
# ---------------------------------------------------------------------------

_LRC_TAG = re.compile(r"\[(\d+):(\d+)(?:[.:](\d+))?\]")
_META_TAG = re.compile(r"^\[(ti|ar|al|by|offset|re|ve|length|au|la)\s*:", re.IGNORECASE)


def _parse_lrc(text: str) -> tuple[list[dict], bool]:
    out: list[dict] = []
    has_sync = False
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if _META_TAG.match(line):
            continue
        tags = list(_LRC_TAG.finditer(line))
        if not tags:
            out.append({"value": line})
            continue
        content = _LRC_TAG.sub("", line).strip()
        if not content:
            continue
        has_sync = True
        for m in tags:
            mm = int(m.group(1))
            ss = int(m.group(2))
            frac = (m.group(3) or "0").ljust(3, "0")[:3]
            start = (mm * 60 + ss) * 1000 + int(frac)
            out.append({"value": content, "start": start})
    if has_sync:
        out.sort(key=lambda x: x.get("start", 0))
    return out, has_sync


# ---------------------------------------------------------------------------
# 歌单
# ---------------------------------------------------------------------------


def _playlist_entries(pid: str) -> list[dict]:
    return _q(
        "SELECT t.* FROM playlist_tracks pt JOIN tracks t ON t.id = pt.track_id "
        "WHERE pt.playlist_id=? ORDER BY pt.pos",
        (pid,),
    )


def _playlist_dict(pl: dict, include_entries: bool = True) -> dict:
    entries = _playlist_entries(pl["id"])
    duration = sum(int(float(r.get("duration") or 0)) for r in entries)
    d = {
        "id": pl["id"],
        "name": pl.get("name") or "",
        "comment": pl.get("comment") or "",
        "owner": pl.get("owner") or "admin",
        "public": bool(pl.get("public")),
        "songCount": len(entries),
        "duration": duration,
        "created": _iso(pl.get("created_at")),
        "changed": _iso(pl.get("changed")),
    }
    if entries:
        d["coverArt"] = entries[0].get("cover_id") or entries[0].get("id") or ""
    if include_entries:
        d["entry"] = [_track_to_song(r) for r in entries]
    return d


# ---------------------------------------------------------------------------
# 各端点 handler
# ---------------------------------------------------------------------------


def _h_ping(params: dict) -> SubsonicResult:
    return _ok({}, params)


def _h_getlicense(params: dict) -> SubsonicResult:
    return _ok({"license": {"valid": True}}, params)


def _h_getmusicfolders(params: dict) -> SubsonicResult:
    cfg = _cfg()
    providers = cfg.get("providers", {}) if isinstance(cfg, dict) else {}
    active = _active_provider_id()
    items = []
    for pid in ("quark", "aliyun"):
        prov = providers.get(pid, {}) if isinstance(providers, dict) else {}
        # 单网盘模式：媒体库只列出当前激活的那个网盘
        if (active and pid == active) or (not active and prov.get("enabled", False)):
            items.append({"id": pid, "name": MUSIC_FOLDER_NAMES.get(pid, pid)})
    return _ok({"musicFolders": {"musicFolder": items}}, params)


def _user_node(params: dict) -> dict:
    cfg = _cfg()
    server = cfg.get("server", {}) if isinstance(cfg, dict) else {}
    username = _one(params, "u") or server.get("username", "admin")
    return {
        "username": username,
        "scrobbleEnabled": True,
        "adminRole": True,
        "settingsRole": True,
        "downloadRole": True,
        "uploadRole": False,
        "playlistRole": True,
        "coverArtRole": True,
        "commentRole": True,
        "podcastRole": False,
        "streamRole": True,
        "jukeboxRole": False,
        "shareRole": True,
        "videoConversionRole": False,
        "folder": [1],
    }


def _h_getuser(params: dict) -> SubsonicResult:
    return _ok({"user": _user_node(params)}, params)


def _h_getusers(params: dict) -> SubsonicResult:
    return _ok({"users": {"user": [_user_node(params)]}}, params)


def _h_getmusicdirectory(params: dict) -> SubsonicResult:
    raw_id = _one(params, "id")
    if not raw_id:
        return _err(10, "Missing required parameter: id", params)

    if raw_id.startswith("dir_"):
        provider, norm = parse_dir_id(raw_id)
        if provider not in ("quark", "aliyun"):
            return _err(60, "Directory not found", params)
        return _ok({"directory": _directory_dict(provider, norm)}, params)

    if raw_id in ("quark", "aliyun"):
        return _ok({"directory": _directory_dict(raw_id, "")}, params)

    if raw_id.startswith("al_"):
        rows = _q(
            "SELECT * FROM tracks WHERE album_id=? AND missing=0 ORDER BY disc_no, track_no",
            (raw_id,),
        )
        if not rows:
            return _err(60, "Album not found", params)
        node = _album_dict_from_rows(rows)
        node["child"] = [_track_to_song(r) for r in rows]
        return _ok({"directory": node}, params)

    if raw_id.startswith("ar_"):
        rows = _q(
            "SELECT * FROM tracks WHERE artist_id=? AND missing=0 ORDER BY album_id, disc_no, track_no",
            (raw_id,),
        )
        if not rows:
            return _err(60, "Artist not found", params)
        children: list[dict] = []
        seen: set[str] = set()
        for r in rows:
            if r.get("album_id") and r["album_id"] not in seen:
                seen.add(r["album_id"])
                children.append(
                    {
                        "id": r["album_id"],
                        "parent": raw_id,
                        "isDir": True,
                        "title": r.get("album") or "未知专辑",
                        "album": r.get("album") or "未知专辑",
                        "artist": r.get("artist") or "",
                        "coverArt": r.get("cover_id") or r.get("id") or "",
                    }
                )
        for r in rows:
            if not r.get("album_id"):
                children.append(_track_to_song(r))
        return _ok({"directory": {"id": raw_id, "name": rows[0].get("artist") or "未知艺术家", "child": children}}, params)

    row = _q1("SELECT * FROM tracks WHERE id=? AND missing=0", (raw_id,))
    if not row:
        return _err(60, "Media not found", params)
    song = _track_to_song(row)
    return _ok(
        {
            "directory": {
                "id": row.get("id") or raw_id,
                "name": row.get("title") or row.get("name") or "",
                "parent": row.get("album_id") or "",
                "child": [song],
            }
        },
        params,
    )


def _h_getindexes(params: dict) -> SubsonicResult:
    artists = _artist_list(params)
    return _ok({"indexes": {"index": _group_artists(artists)}}, params)


def _h_getartists(params: dict) -> SubsonicResult:
    artists = _artist_list(params)
    return _ok({"artists": {"index": _group_artists(artists)}}, params)


def _h_getartist(params: dict) -> SubsonicResult:
    aid = _one(params, "id")
    if not aid:
        return _err(10, "Missing required parameter: id", params)
    rows = _q(
        "SELECT * FROM tracks WHERE artist_id=? AND missing=0 ORDER BY album_id, disc_no, track_no",
        (aid,),
    )
    if not rows:
        return _err(60, "Artist not found", params)
    name = rows[0].get("artist") or "未知艺术家"
    by_album: dict[str, list[dict]] = {}
    for r in rows:
        if r.get("album_id"):
            by_album.setdefault(r["album_id"], []).append(r)
    albums = [_album_dict_from_rows(arows) for arows in by_album.values()]
    albums.sort(key=lambda a: (a.get("year") or 0, a["name"].lower()), reverse=True)
    return _ok({"artist": {"id": aid, "name": name, "albumCount": len(albums), "album": albums}}, params)


def _h_getalbum(params: dict) -> SubsonicResult:
    aid = _one(params, "id")
    if not aid:
        return _err(10, "Missing required parameter: id", params)
    rows = _q(
        "SELECT * FROM tracks WHERE album_id=? AND missing=0 ORDER BY disc_no, track_no",
        (aid,),
    )
    if not rows:
        return _err(60, "Album not found", params)
    node = _album_dict_from_rows(rows)
    node["song"] = [_track_to_song(r) for r in rows]
    return _ok({"album": node}, params)


def _album_rows(params: dict) -> list[dict]:
    mf = _one(params, "musicFolderId")
    genre = _one(params, "genre")
    where = ["missing=0", "album_id!=''"]
    args: list = []
    if mf in ("quark", "aliyun"):
        where.append("provider=?")
        args.append(mf)
    if genre:
        where.append("genre=?")
        args.append(genre)
    sql = (
        "SELECT album_id, album, artist_id, artist, COUNT(*) AS song_count, "
        "SUM(duration) AS duration, MAX(year) AS year, MIN(added_at) AS created_ts, "
        "MAX(cover_id) AS cover, MAX(starred) AS starred_any, SUM(play_count) AS play_total, "
        "MAX(last_played) AS last_played FROM tracks WHERE "
        + " AND ".join(where)
        + " GROUP BY album_id, album, artist_id, artist"
    )
    return _q(sql, args)


def _h_albumlist(params: dict, wrapper: str) -> SubsonicResult:
    rows = _album_rows(params)
    atype = (_one(params, "type") or "newest").strip().lower()

    if atype == "starred":
        rows = [r for r in rows if int(r.get("starred_any") or 0) > 0]
    if atype in ("year", "byyear"):
        fy = _int_param(params, "fromYear", 0, 0, 9999)
        ty = _int_param(params, "toYear", 0, 0, 9999)
        if fy:
            rows = [r for r in rows if int(r.get("year") or 0) >= fy]
        if ty:
            rows = [r for r in rows if int(r.get("year") or 0) <= ty]

    if atype == "random":
        random.shuffle(rows)
    else:
        if atype == "alphabeticalbyname":
            key = lambda r: (str(r.get("album") or "").lower(), str(r.get("artist") or "").lower())
            rev = False
        elif atype == "alphabeticalbyartist":
            key = lambda r: (str(r.get("artist") or "").lower(), str(r.get("album") or "").lower())
            rev = False
        elif atype == "recent":
            key = lambda r: int(r.get("last_played") or 0)
            rev = True
        elif atype in ("highest", "frequent"):
            key = lambda r: int(r.get("play_total") or 0)
            rev = True
        elif atype in ("year", "byyear"):
            key = lambda r: int(r.get("year") or 0)
            rev = True
        else:
            key = lambda r: int(r.get("created_ts") or 0)
            rev = True
        rows = sorted(rows, key=key, reverse=rev)

    size = _int_param(params, "size", 10, 1, 500)
    offset = _int_param(params, "offset", 0, 0, 10**9)
    albums = [_album_summary(r) for r in rows[offset : offset + size]]
    return _ok({wrapper: {"album": albums}}, params)


def _h_getgenres(params: dict) -> SubsonicResult:
    rows = _q(
        "SELECT genre, COUNT(*) AS song_count, COUNT(DISTINCT album_id) AS album_count "
        "FROM tracks WHERE missing=0 AND genre!='' GROUP BY genre ORDER BY genre COLLATE NOCASE"
    )
    items = [
        {
            "value": r["genre"],
            "songCount": int(r["song_count"] or 0),
            "albumCount": int(r["album_count"] or 0),
        }
        for r in rows
    ]
    return _ok({"genres": {"genre": items}}, params)


def _h_getsongsbygenre(params: dict) -> SubsonicResult:
    genre = _one(params, "genre")
    if not genre:
        return _err(10, "Missing required parameter: genre", params)
    count = _int_param(params, "count", 10, 1, 500)
    offset = _int_param(params, "offset", 0, 0, 10**9)
    rows = _q(
        "SELECT * FROM tracks WHERE missing=0 AND genre=? "
        "ORDER BY artist COLLATE NOCASE, album, disc_no, track_no LIMIT ? OFFSET ?",
        (genre, count, offset),
    )
    return _ok({"songsByGenre": {"song": [_track_to_song(r) for r in rows]}}, params)


def _h_getrandomsongs(params: dict) -> SubsonicResult:
    size = _int_param(params, "size", 10, 1, 500)
    genre = _one(params, "genre")
    mf = _one(params, "musicFolderId")
    where = ["missing=0"]
    args: list = []
    if genre:
        where.append("genre=?")
        args.append(genre)
    if mf in ("quark", "aliyun"):
        where.append("provider=?")
        args.append(mf)
    rows = _q("SELECT * FROM tracks WHERE " + " AND ".join(where), args)
    random.shuffle(rows)
    return _ok({"randomSongs": {"song": [_track_to_song(r) for r in rows[:size]]}}, params)


def _h_starred(params: dict, wrapper: str) -> SubsonicResult:
    rows = _q("SELECT * FROM tracks WHERE starred>0 AND missing=0 ORDER BY starred DESC")
    songs = [_track_to_song(r) for r in rows]

    artists: list[dict] = []
    seen_artists: set[str] = set()
    for r in rows:
        if r.get("artist_id") and r["artist_id"] not in seen_artists:
            seen_artists.add(r["artist_id"])
            artists.append({"id": r["artist_id"], "name": r.get("artist") or "", "albumCount": 0})

    albums: list[dict] = []
    seen_albums: set[str] = set()
    for r in rows:
        if r.get("album_id") and r["album_id"] not in seen_albums:
            seen_albums.add(r["album_id"])
            cnt = sum(1 for x in rows if x.get("album_id") == r["album_id"])
            dur = sum(int(float(x.get("duration") or 0)) for x in rows if x.get("album_id") == r["album_id"])
            albums.append(
                {
                    "id": r["album_id"],
                    "name": r.get("album") or "未知专辑",
                    "artist": r.get("artist") or "",
                    "artistId": r.get("artist_id") or "",
                    "coverArt": r.get("cover_id") or r.get("id") or "",
                    "songCount": cnt,
                    "duration": dur,
                    "created": _iso(r.get("added_at")),
                    "isDir": True,
                    "parent": r.get("artist_id") or "",
                }
            )

    if seen_artists:
        ph = ",".join("?" * len(seen_artists))
        counts = _q(
            f"SELECT artist_id, COUNT(DISTINCT album_id) AS c FROM tracks "
            f"WHERE missing=0 AND artist_id IN ({ph}) GROUP BY artist_id",
            list(seen_artists),
        )
        cmap = {c["artist_id"]: int(c["c"] or 0) for c in counts}
        for a in artists:
            a["albumCount"] = cmap.get(a["id"], 0)

    return _ok({wrapper: {"artist": artists, "album": albums, "song": songs}}, params)


def _h_getnowplaying(params: dict) -> SubsonicResult:
    rows = _q("SELECT * FROM tracks WHERE last_played>0 AND missing=0 ORDER BY last_played DESC LIMIT 10")
    return _ok({"nowPlaying": {"entry": [_track_to_song(r) for r in rows]}}, params)


def _h_gettopsongs(params: dict) -> SubsonicResult:
    count = _int_param(params, "count", 50, 1, 500)
    artist = _one(params, "artist")
    if artist:
        rows = _q(
            "SELECT * FROM tracks WHERE missing=0 AND artist=? "
            "ORDER BY play_count DESC, last_played DESC LIMIT ?",
            (artist, count),
        )
    else:
        rows = _q(
            "SELECT * FROM tracks WHERE missing=0 ORDER BY play_count DESC, last_played DESC LIMIT ?",
            (count,),
        )
    return _ok({"topSongs": {"song": [_track_to_song(r) for r in rows]}}, params)


def _h_similar(params: dict, wrapper: str) -> SubsonicResult:
    size = _int_param(params, "size", 10, 1, 500)
    if "size" not in params and "count" in params:
        size = _int_param(params, "count", 10, 1, 500)
    tid = _one(params, "id")
    out: list[dict] = []
    seen: set[str] = set()
    if tid:
        base = _q1("SELECT * FROM tracks WHERE id=? AND missing=0", (tid,))
        if base:
            seen.add(tid)
            for r in _q(
                "SELECT * FROM tracks WHERE missing=0 AND artist_id=? AND id!=? "
                "ORDER BY play_count DESC LIMIT ?",
                (base.get("artist_id"), tid, size),
            ):
                if r["id"] not in seen:
                    out.append(r)
                    seen.add(r["id"])
            if len(out) < size and base.get("genre"):
                for r in _q(
                    "SELECT * FROM tracks WHERE missing=0 AND genre=? AND id!=? "
                    "ORDER BY play_count DESC LIMIT ?",
                    (base["genre"], tid, size - len(out)),
                ):
                    if r["id"] not in seen:
                        out.append(r)
                        seen.add(r["id"])
    if len(out) < size:
        for r in _q("SELECT * FROM tracks WHERE missing=0 ORDER BY RANDOM() LIMIT ?", (size - len(out) + 5,)):
            if len(out) >= size:
                break
            if r["id"] not in seen:
                out.append(r)
                seen.add(r["id"])
    return _ok({wrapper: {"song": [_track_to_song(r) for r in out[:size]]}}, params)


# ---- 搜索 ---------------------------------------------------------------


def _split_terms(query: str) -> list[str]:
    q = (query or "").strip().strip('"').strip("'")
    return [t for t in re.split(r"[\s,]+", q) if t]


def _search_artists(q: str, mf: str, limit: int, offset: int) -> list[dict]:
    terms = _split_terms(q)
    if not terms:
        return []
    where = ["missing=0", "artist!=''"]
    args: list = []
    for t in terms:
        where.append("artist LIKE ?")
        args.append(f"%{t}%")
    if mf in ("quark", "aliyun"):
        where.append("provider=?")
        args.append(mf)
    sql = (
        "SELECT artist_id, artist, COUNT(*) AS song_count, COUNT(DISTINCT album_id) AS album_count, "
        "MAX(cover_id) AS cover FROM tracks WHERE "
        + " AND ".join(where)
        + " GROUP BY artist_id, artist ORDER BY artist COLLATE NOCASE LIMIT ? OFFSET ?"
    )
    out = []
    for r in _q(sql, args + [limit, offset]):
        out.append(
            {
                "id": r["artist_id"],
                "name": r["artist"],
                "albumCount": int(r["album_count"] or 0),
                "songCount": int(r["song_count"] or 0),
                "coverArt": r["cover"] or r["artist_id"],
            }
        )
    return out


def _search_albums(q: str, mf: str, limit: int, offset: int) -> list[dict]:
    terms = _split_terms(q)
    if not terms:
        return []
    where = ["missing=0", "album_id!=''"]
    args: list = []
    for t in terms:
        where.append("(album LIKE ? OR artist LIKE ?)")
        args += [f"%{t}%", f"%{t}%"]
    if mf in ("quark", "aliyun"):
        where.append("provider=?")
        args.append(mf)
    sql = (
        "SELECT album_id, album, artist_id, artist, COUNT(*) AS song_count, SUM(duration) AS duration, "
        "MAX(year) AS year, MIN(added_at) AS created_ts, MAX(cover_id) AS cover FROM tracks WHERE "
        + " AND ".join(where)
        + " GROUP BY album_id, album, artist_id, artist ORDER BY album COLLATE NOCASE LIMIT ? OFFSET ?"
    )
    return [_album_summary(r) for r in _q(sql, args + [limit, offset])]


def _search_songs(q: str, mf: str, limit: int, offset: int) -> list[dict]:
    terms = _split_terms(q)
    if not terms:
        return []
    where = ["missing=0"]
    args: list = []
    for t in terms:
        like = f"%{t}%"
        where.append("(title LIKE ? OR artist LIKE ? OR album LIKE ? OR name LIKE ?)")
        args += [like, like, like, like]
    if mf in ("quark", "aliyun"):
        where.append("provider=?")
        args.append(mf)
    rows = _q(
        "SELECT * FROM tracks WHERE "
        + " AND ".join(where)
        + " ORDER BY artist COLLATE NOCASE, album, disc_no, track_no LIMIT ? OFFSET ?",
        args + [limit, offset],
    )
    return [_track_to_song(r) for r in rows]


def _h_search1(params: dict) -> SubsonicResult:
    q = _one(params, "query")
    mf = _one(params, "musicFolderId")
    ac = _int_param(params, "artistCount", 20, 0, 500)
    ao = _int_param(params, "artistOffset", 0, 0, 10**9)
    alc = _int_param(params, "albumCount", 20, 0, 500)
    alo = _int_param(params, "albumOffset", 0, 0, 10**9)
    sc = _int_param(params, "songCount", 20, 0, 500)
    so = _int_param(params, "songOffset", 0, 0, 10**9)
    matches = _search_artists(q, mf, ac, ao) + _search_albums(q, mf, alc, alo) + _search_songs(q, mf, sc, so)
    return _ok({"searchResult": {"match": matches}}, params)


def _h_search23(params: dict, wrapper: str) -> SubsonicResult:
    q = _one(params, "query")
    mf = _one(params, "musicFolderId")
    ac = _int_param(params, "artistCount", 20, 0, 500)
    ao = _int_param(params, "artistOffset", 0, 0, 10**9)
    alc = _int_param(params, "albumCount", 20, 0, 500)
    alo = _int_param(params, "albumOffset", 0, 0, 10**9)
    sc = _int_param(params, "songCount", 20, 0, 500)
    so = _int_param(params, "songOffset", 0, 0, 10**9)
    return _ok(
        {
            wrapper: {
                "artist": _search_artists(q, mf, ac, ao),
                "album": _search_albums(q, mf, alc, alo),
                "song": _search_songs(q, mf, sc, so),
            }
        },
        params,
    )


# ---- 歌单 CRUD -----------------------------------------------------------


def _h_getplaylists(params: dict) -> SubsonicResult:
    rows = _q("SELECT * FROM playlists ORDER BY changed DESC")
    return _ok({"playlists": {"playlist": [_playlist_dict(r, include_entries=False) for r in rows]}}, params)


def _h_getplaylist(params: dict) -> SubsonicResult:
    pid = _one(params, "id")
    if not pid:
        return _err(10, "Missing required parameter: id", params)
    pl = _q1("SELECT * FROM playlists WHERE id=?", (pid,))
    if not pl:
        return _err(70, "Playlist not found", params)
    return _ok({"playlist": _playlist_dict(pl, include_entries=True)}, params)


def _h_createplaylist(params: dict) -> SubsonicResult:
    name = _one(params, "name")
    pid = _one(params, "playlistId")
    if not name and not pid:
        return _err(10, "Missing required parameter: name or playlistId", params)
    now = _now()
    con = _conn()
    try:
        if name:
            new_id = uuid.uuid4().hex
            con.execute(
                "INSERT INTO playlists (id, name, comment, owner, public, created_at, changed) "
                "VALUES (?,?,?,?,?,?,?)",
                (new_id, name, "", "admin", 0, now, now),
            )
            pid = new_id
        else:
            row = con.execute("SELECT * FROM playlists WHERE id=?", (pid,)).fetchone()
            if not row:
                return _err(70, "Playlist not found", params)

        existing = {r[0] for r in con.execute("SELECT track_id FROM playlist_tracks WHERE playlist_id=?", (pid,))}
        max_row = con.execute(
            "SELECT MAX(pos) AS m FROM playlist_tracks WHERE playlist_id=?", (pid,)
        ).fetchone()
        max_pos = -1 if max_row is None or max_row["m"] is None else int(max_row["m"])

        for sid in _multi(params, "songId"):
            sid = (sid or "").strip()
            if not sid or sid in existing:
                continue
            if not con.execute("SELECT id FROM tracks WHERE id=?", (sid,)).fetchone():
                continue
            max_pos += 1
            con.execute(
                "INSERT INTO playlist_tracks (playlist_id, pos, track_id, added_at) VALUES (?,?,?,?)",
                (pid, max_pos, sid, now),
            )
            existing.add(sid)

        con.execute("UPDATE playlists SET changed=? WHERE id=?", (now, pid))
        con.commit()
        row = con.execute("SELECT * FROM playlists WHERE id=?", (pid,)).fetchone()
        pl = dict(row)
    finally:
        con.close()
    return _ok({"playlist": _playlist_dict(pl, include_entries=True)}, params)


def _h_updateplaylist(params: dict) -> SubsonicResult:
    pid = _one(params, "playlistId")
    if not pid:
        return _err(10, "Missing required parameter: playlistId", params)
    now = _now()
    con = _conn()
    try:
        row = con.execute("SELECT * FROM playlists WHERE id=?", (pid,)).fetchone()
        if not row:
            return _err(70, "Playlist not found", params)

        sets: list[str] = []
        args: list = []
        if _one(params, "name"):
            sets.append("name=?")
            args.append(_one(params, "name"))
        if "comment" in params:
            sets.append("comment=?")
            args.append(_one(params, "comment") or "")
        if "public" in params:
            sets.append("public=?")
            args.append(1 if str(_one(params, "public")).lower() in ("true", "1", "yes") else 0)
        sets.append("changed=?")
        args.append(now)
        args.append(pid)
        con.execute("UPDATE playlists SET " + ", ".join(sets) + " WHERE id=?", args)

        existing = {r[0] for r in con.execute("SELECT track_id FROM playlist_tracks WHERE playlist_id=?", (pid,))}
        max_row = con.execute(
            "SELECT MAX(pos) AS m FROM playlist_tracks WHERE playlist_id=?", (pid,)
        ).fetchone()
        max_pos = -1 if max_row is None or max_row["m"] is None else int(max_row["m"])
        for sid in _multi(params, "songIdToAdd"):
            sid = (sid or "").strip()
            if not sid or sid in existing:
                continue
            if not con.execute("SELECT id FROM tracks WHERE id=?", (sid,)).fetchone():
                continue
            max_pos += 1
            con.execute(
                "INSERT INTO playlist_tracks (playlist_id, pos, track_id, added_at) VALUES (?,?,?,?)",
                (pid, max_pos, sid, now),
            )
            existing.add(sid)

        remove = _multi(params, "songIndexToRemove")
        if remove:
            idxs = set()
            for x in remove:
                try:
                    idxs.add(int(str(x).strip()))
                except (TypeError, ValueError):
                    pass
            idxs = sorted(idxs, reverse=True)
            ids = [
                r[0]
                for r in con.execute(
                    "SELECT track_id FROM playlist_tracks WHERE playlist_id=? ORDER BY pos", (pid,)
                )
            ]
            for i in idxs:
                if 0 <= i < len(ids):
                    ids.pop(i)
            con.execute("DELETE FROM playlist_tracks WHERE playlist_id=?", (pid,))
            for newpos, tid in enumerate(ids):
                con.execute(
                    "INSERT INTO playlist_tracks (playlist_id, pos, track_id, added_at) VALUES (?,?,?,?)",
                    (pid, newpos, tid, now),
                )
        con.commit()
    finally:
        con.close()
    return _ok({}, params)


def _h_deleteplaylist(params: dict) -> SubsonicResult:
    pid = _one(params, "id")
    if not pid:
        return _err(10, "Missing required parameter: id", params)
    con = _conn()
    try:
        con.execute("DELETE FROM playlists WHERE id=?", (pid,))
        con.execute("DELETE FROM playlist_tracks WHERE playlist_id=?", (pid,))
        con.commit()
    finally:
        con.close()
    return _ok({}, params)


# ---- 收藏 / 评分 / 播放记录 -------------------------------------------------


def _set_star(params: dict, on: bool) -> SubsonicResult:
    now = _now()
    val = now if on else 0
    con = _conn()
    try:
        for sid in _multi(params, "id"):
            sid = (sid or "").strip()
            if sid:
                con.execute("UPDATE tracks SET starred=? WHERE id=?", (val, sid))
        artist_id = _one(params, "artistId")
        if artist_id:
            con.execute("UPDATE tracks SET starred=? WHERE artist_id=? AND missing=0", (val, artist_id))
        album_id = _one(params, "albumId")
        if album_id:
            con.execute("UPDATE tracks SET starred=? WHERE album_id=? AND missing=0", (val, album_id))
        con.commit()
    finally:
        con.close()
    return _ok({}, params)


def _h_star(params: dict) -> SubsonicResult:
    return _set_star(params, True)


def _h_unstar(params: dict) -> SubsonicResult:
    return _set_star(params, False)


def _h_setrating(params: dict) -> SubsonicResult:
    rating = _int_param(params, "rating", 0, 0, 5)
    con = _conn()
    try:
        for sid in _multi(params, "id"):
            sid = (sid or "").strip()
            if sid:
                con.execute("UPDATE tracks SET rating=? WHERE id=?", (rating, sid))
        con.commit()
    finally:
        con.close()
    return _ok({}, params)


def _h_scrobble(params: dict) -> SubsonicResult:
    submission = str(_one(params, "submission") or "true").lower() != "false"
    now = _now()
    con = _conn()
    try:
        for sid in _multi(params, "id"):
            sid = (sid or "").strip()
            if not sid:
                continue
            if submission:
                con.execute(
                    "UPDATE tracks SET play_count=play_count+1, last_played=? WHERE id=?", (now, sid)
                )
            else:
                con.execute("UPDATE tracks SET last_played=? WHERE id=?", (now, sid))
        con.commit()
    finally:
        con.close()
    return _ok({}, params)


# ---- 歌词 / 艺术家信息 / 杂项 -------------------------------------------------


def _h_getlyrics(params: dict) -> SubsonicResult:
    artist = _one(params, "artist")
    title = _one(params, "title")
    tid = _one(params, "id")
    row: dict | None = None
    if tid:
        candidate = _q1("SELECT * FROM tracks WHERE id=? AND missing=0", (tid,))
        if candidate and (candidate.get("lyrics") or "").strip():
            row = candidate
    if row is None:
        where = ["missing=0", "lyrics!=''"]
        args: list = []
        if title:
            where.append("title LIKE ?")
            args.append(f"%{title}%")
        if artist:
            where.append("artist LIKE ?")
            args.append(f"%{artist}%")
        row = _q1(
            "SELECT * FROM tracks WHERE " + " AND ".join(where) + " ORDER BY artist LIMIT 1",
            args,
        )
    if row and (row.get("lyrics") or "").strip():
        return _ok(
            {
                "lyrics": {
                    "artist": row.get("artist") or artist,
                    "title": row.get("title") or title,
                    "lang": "zh",
                    "value": row["lyrics"],
                }
            },
            params,
        )
    return _ok({"lyrics": {}}, params)


def _h_getlyricsbysongid(params: dict) -> SubsonicResult:
    tid = _one(params, "id")
    if not tid:
        return _err(10, "Missing required parameter: id", params)
    row = _q1("SELECT * FROM tracks WHERE id=?", (tid,))
    text = (row or {}).get("lyrics") or ""
    if not row or not text.strip():
        return _ok({"lyricsList": {"structuredLyrics": []}}, params)
    lines, synced = _parse_lrc(text)
    item = {
        "lang": "zh",
        "synced": synced,
        "displayArtist": row.get("artist") or "",
        "displayTitle": row.get("title") or "",
        "line": lines,
    }
    return _ok({"lyricsList": {"structuredLyrics": [item]}}, params)


def _h_artistinfo(params: dict, wrapper: str) -> SubsonicResult:
    aid = _one(params, "id")
    artist_name = ""
    if aid:
        row = _q1("SELECT artist FROM tracks WHERE artist_id=? LIMIT 1", (aid,))
        if row:
            artist_name = row.get("artist") or ""
    similar: list[dict] = []
    if artist_name and aid:
        letter = _first_letter(artist_name)
        rows = _q(
            "SELECT artist_id, artist FROM tracks WHERE missing=0 AND artist!='' AND artist_id!=? "
            "GROUP BY artist_id, artist ORDER BY artist COLLATE NOCASE",
            (aid,),
        )
        for r in rows:
            if _first_letter(r["artist"]) == letter and len(similar) < 3:
                similar.append({"id": r["artist_id"], "name": r["artist"]})
    node: dict = {"biography": "", "similarArtist": similar}
    if aid:
        node["smallImageUrl"] = "/rest/getCoverArt.view?id=" + aid
    return _ok({wrapper: node}, params)


def _h_albuminfo(params: dict, wrapper: str) -> SubsonicResult:
    return _ok({wrapper: {"notes": "", "musicBrainzId": ""}}, params)


def _h_extensions(params: dict) -> SubsonicResult:
    fmt, cb = _fmt_info(params)
    if fmt in ("json", "jsonp"):
        return _ok(
            {
                "openSubsonicExtensions": [
                    {"name": "formPost", "versions": [1]},
                    {"name": "songLyrics", "versions": [1]},
                ]
            },
            params,
        )
    root = _make_root("ok")
    ext_el = ET.SubElement(root, "openSubsonicExtensions")
    for name, ver in (("formPost", "1"), ("songLyrics", "1")):
        ET.SubElement(ext_el, "openSubsonicExtension", {"name": name, "version": ver})
    return SubsonicResult(
        body=ET.tostring(root, encoding="utf-8", xml_declaration=True),
        content_type="application/xml;charset=UTF-8",
    )


def _h_getshares(params: dict) -> SubsonicResult:
    return _ok({"shares": {"share": []}}, params)


def _h_getpodcasts(params: dict) -> SubsonicResult:
    return _ok({"podcasts": {"channel": []}}, params)


def _h_getnewestpodcasts(params: dict) -> SubsonicResult:
    return _ok({"newestPodcasts": {"episode": []}}, params)


def _h_jukeboxcontrol(params: dict) -> SubsonicResult:
    return _err(70, "Jukebox is not supported", params)


# ---- 流与封面 -------------------------------------------------------------


def _stream_result(params: dict, is_download: bool) -> SubsonicResult:
    tid = _one(params, "id")
    if not tid:
        return _err(10, "Missing required parameter: id", params)
    row = _q1("SELECT id, missing FROM tracks WHERE id=?", (tid,))
    if not row or int(row.get("missing") or 0):
        return SubsonicResult(
            status=404,
            body=b"Media not found",
            content_type="text/plain; charset=utf-8",
        )
    try:
        max_br = int(_one(params, "maxBitRate") or 0)
    except (TypeError, ValueError):
        max_br = 0
    return SubsonicResult(
        stream={
            "kind": "audio",
            "track_id": tid,
            "max_bit_rate": max_br,
            "is_download": is_download,
        }
    )


def _h_stream(params: dict) -> SubsonicResult:
    return _stream_result(params, False)


def _h_download(params: dict) -> SubsonicResult:
    return _stream_result(params, True)


def _h_coverart(params: dict) -> SubsonicResult:
    try:
        size = int(_one(params, "size") or 0)
    except (TypeError, ValueError):
        size = 0
    return SubsonicResult(stream={"kind": "cover", "cover_id": _one(params, "id") or "", "size": size})


# ---------------------------------------------------------------------------
# dispatch
# ---------------------------------------------------------------------------

_HANDLERS: dict[str, Any] = {
    "ping": _h_ping,
    "getlicense": _h_getlicense,
    "getmusicfolders": _h_getmusicfolders,
    "getuser": _h_getuser,
    "getusers": _h_getusers,
    "getmusicdirectory": _h_getmusicdirectory,
    "getindexes": _h_getindexes,
    "getartists": _h_getartists,
    "getartist": _h_getartist,
    "getalbum": _h_getalbum,
    "getalbumlist": lambda p: _h_albumlist(p, "albumList"),
    "getalbumlist2": lambda p: _h_albumlist(p, "albumList2"),
    "getgenres": _h_getgenres,
    "getsongsbygenre": _h_getsongsbygenre,
    "getrandomsongs": _h_getrandomsongs,
    "getstarred": lambda p: _h_starred(p, "starred"),
    "getstarred2": lambda p: _h_starred(p, "starred2"),
    "getnowplaying": _h_getnowplaying,
    "gettopsongs": _h_gettopsongs,
    "getsimilarsongs": lambda p: _h_similar(p, "similarSongs"),
    "getsimilarsongs2": lambda p: _h_similar(p, "similarSongs2"),
    "search": _h_search1,
    "search2": lambda p: _h_search23(p, "searchResult2"),
    "search3": lambda p: _h_search23(p, "searchResult3"),
    "getplaylists": _h_getplaylists,
    "getplaylist": _h_getplaylist,
    "createplaylist": _h_createplaylist,
    "updateplaylist": _h_updateplaylist,
    "deleteplaylist": _h_deleteplaylist,
    "star": _h_star,
    "unstar": _h_unstar,
    "setrating": _h_setrating,
    "scrobble": _h_scrobble,
    "getlyrics": _h_getlyrics,
    "getlyricsbysongid": _h_getlyricsbysongid,
    "getartistinfo": lambda p: _h_artistinfo(p, "artistInfo"),
    "getartistinfo2": lambda p: _h_artistinfo(p, "artistInfo2"),
    "getalbuminfo": lambda p: _h_albuminfo(p, "albumInfo"),
    "getalbuminfo2": lambda p: _h_albuminfo(p, "albumInfo2"),
    "getopensubsonicextensions": _h_extensions,
    "getshares": _h_getshares,
    "getpodcasts": _h_getpodcasts,
    "getnewestpodcasts": _h_getnewestpodcasts,
    "jukeboxcontrol": _h_jukeboxcontrol,
    "stream": _h_stream,
    "download": _h_download,
    "getcoverart": _h_coverart,
    "getavatar": _h_coverart,
}


def dispatch(endpoint: str, params: dict[str, Any]) -> SubsonicResult:
    ep = (endpoint or "").strip().lower().strip("/")
    if ep.endswith(".view"):
        ep = ep[:-5]
    ep = ep.strip("/")
    if ep.startswith("rest/"):
        ep = ep[5:]
    if not ep:
        ep = "ping"

    params = params or {}

    auth_err = check_auth(params)
    if auth_err is not None:
        return _err(40, auth_err, params)

    handler = _HANDLERS.get(ep)
    if handler is None:
        return _err(70, "Requested operation not supported", params)
    return handler(params)
