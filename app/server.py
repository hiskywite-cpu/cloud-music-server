"""HTTP server, Subsonic adapter, management API and upstream audio proxy."""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
import xml.etree.ElementTree as ET
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import db
from .config import (DEFAULT_FORMATS, EXTRA_FORMATS, ROOT_DIR, active_provider,
                     load_config, public_config, update_config)
from .providers import get_provider

LOG = logging.getLogger(__name__)
WEB_DIR = ROOT_DIR / "web"
KNOWN_SUBSONIC_ENDPOINTS = {
    "ping", "getlicense", "getmusicfolders", "getindexes", "getmusicdirectory",
    "getartists", "getartist", "getalbum", "getartistinfo", "getartistinfo2",
    "getalbuminfo", "getalbuminfo2", "getsimilarsongs", "getsimilarsongs2",
    "getsongsbygenre", "getgenres", "getalbumlist", "getalbumlist2",
    "getrandomsongs", "getstarred", "getstarred2", "search", "search2", "search3",
    "getplaylists", "getplaylist", "createplaylist", "updateplaylist", "deleteplaylist",
    "star", "unstar", "setrating", "scrobble", "getnowplaying", "getlyrics",
    "getlyricsbysongid", "gettopsongs", "getuser", "getusers", "getopensubsonicextensions",
    "getshares", "getpodcasts", "jukeboxcontrol", "stream", "download", "getcoverart",
}
AUDIO_TYPES = {
    "flac": "audio/flac", "mp3": "audio/mpeg", "m4a": "audio/mp4", "aac": "audio/aac",
    "wav": "audio/wav", "ogg": "audio/ogg", "oga": "audio/ogg", "opus": "audio/opus",
    "ape": "audio/ape", "wma": "audio/x-ms-wma", "aiff": "audio/aiff", "aif": "audio/aiff",
    "dsf": "audio/dsf", "dff": "audio/dff",
}
_URL_CACHE: dict[tuple[str, str], tuple[str, dict, float]] = {}
_URL_LOCK = threading.Lock()
_PROVIDER_CACHE: dict[str, tuple[float, dict]] = {}
_PROVIDER_LOCK = threading.Lock()
_QR_SESSIONS: dict[str, dict] = {}
_QR_LOCK = threading.Lock()
_COVER_CACHE: OrderedDict[tuple[str, int], tuple[bytes, str]] = OrderedDict()
_COVER_LOCK = threading.Lock()
_STOP = threading.Event()


def _conn() -> sqlite3.Connection:
    return db.connect()


def row_val(row, key: str, default=None):
    try:
        value = row[key]
        return default if value is None else value
    except (KeyError, IndexError):
        return default


def _parse_range(range_header: str | None, total_size: int):
    """Return (inclusive start, inclusive end, partial), or None if unsatisfiable."""
    if total_size <= 0:
        return (0, -1, False)
    if not range_header:
        return (0, total_size - 1, False)
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
    if not match or (not match.group(1) and not match.group(2)):
        return (0, total_size - 1, False)
    first, last = match.groups()
    if not first:
        count = int(last)
        if count <= 0:
            return None
        return (max(0, total_size - count), total_size - 1, True)
    start = int(first)
    end = int(last) if last else total_size - 1
    end = min(end, total_size - 1)
    if start >= total_size or start > end:
        return None
    return (start, end, True)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """urllib may otherwise remove provider credentials on a redirect."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is None:
            return None
        for key, value in req.header_items():
            if key.lower() in ("user-agent", "cookie", "range"):
                new.add_unredirected_header(key, value)
        return new


_OPENER = urllib.request.build_opener(_SafeRedirectHandler(), urllib.request.ProxyHandler({}))


def _download_target(provider: str, fid: str, refresh: bool = False):
    key = (provider, fid)
    now = time.time()
    with _URL_LOCK:
        cached = _URL_CACHE.get(key)
    if cached and not refresh and cached[2] > now:
        return cached[0], dict(cached[1])
    url, headers = get_provider(provider).download_url(fid)
    ttl = 50 * 60 if provider == "aliyun" else 20 * 60
    with _URL_LOCK:
        _URL_CACHE[key] = (url, dict(headers or {}), now + ttl)
    return url, dict(headers or {})


def _upstream(url: str, headers: dict, start: int, end: int):
    request_headers = dict(headers)
    if end >= 0:
        request_headers["Range"] = f"bytes={start}-{end}"
    elif start > 0:
        request_headers["Range"] = f"bytes={start}-"
    request = urllib.request.Request(url, headers=request_headers)
    return _OPENER.open(request, timeout=30)


def _aliyun_counterpart(track_row):
    """夸克 FLAC 上游限速严重(~11KB/s)，同路径有阿里副本时改走阿里。"""
    if str(row_val(track_row, "provider", "")) != "quark":
        return None
    path = str(row_val(track_row, "path", "") or "")
    if not path:
        return None
    try:
        con = _conn()
        try:
            row = con.execute(
                "SELECT fid, size FROM tracks WHERE provider='aliyun' AND path=? LIMIT 1",
                (path,)).fetchone()
        finally:
            con.close()
    except Exception:
        return None
    if row and row[0]:
        return str(row[0]), int(row[1] or 0)
    return None


def _fetch_segment(provider, fid, start, end):
    last = None
    for attempt in range(3):
        try:
            url, extra = _download_target(provider, fid, refresh=attempt > 0)
            resp = _upstream(url, extra, start, end)
            try:
                data = resp.read()
            finally:
                resp.close()
            if len(data) == end - start + 1:
                return data
            last = RuntimeError(f"segment short {len(data)}/{end-start+1}")
        except Exception as exc:
            last = exc
            with _URL_LOCK:
                _URL_CACHE.pop((provider, fid), None)
    raise last or RuntimeError("segment fetch failed")


def _parallel_body(handler, provider, fid, start, end):
    """阿里单连接~90KB/s限速，4路并行分段可达~350KB/s；按序写出。"""
    _download_target(provider, fid)
    seg = 512 * 1024
    bounds = []
    cur = start
    first = True
    while cur <= end:
        size = 256 * 1024 if first else seg
        bounds.append((cur, min(end, cur + size - 1)))
        cur += size
        first = False
    window = 6
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {}
        nxt = 0
        for idx, (s0, e0) in enumerate(bounds):
            while nxt < len(bounds) and nxt < idx + window:
                futures[nxt] = pool.submit(_fetch_segment, provider, fid, *bounds[nxt])
                nxt += 1
            handler.wfile.write(futures.pop(idx).result())


def proxy_stream(handler, track_row, range_header: str | None, is_download: bool = False,
                 method: str = "GET") -> None:
    """Proxy an audio response, forwarding credentials and ranges through redirects."""
    provider = str(row_val(track_row, "provider", "quark"))
    fid = str(row_val(track_row, "fid", ""))
    total = max(0, int(row_val(track_row, "size", 0) or 0))
    parsed = _parse_range(range_header, total)
    if parsed is None:
        handler.send_response(416)
        handler.send_header("Content-Range", f"bytes */{total}")
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return
    start, end, partial = parsed
    suffix0 = str(row_val(track_row, "suffix", "") or "").lower().lstrip(".")
    parallel = False
    if suffix0 == "flac" and not is_download:
        counterpart = _aliyun_counterpart(track_row)
        if counterpart:
            fid, alt_size = counterpart
            if alt_size > 0 and alt_size != total:
                total = alt_size
                parsed = _parse_range(range_header, total)
                if parsed is None:
                    handler.send_response(416)
                    handler.send_header("Content-Range", f"bytes */{total}")
                    handler.send_header("Content-Length", "0")
                    handler.end_headers()
                    return
                start, end, partial = parsed
            provider = "aliyun"
            parallel = True
        elif provider == "aliyun":
            parallel = True
    if parallel and method != "HEAD":
        # 阿里直链无鉴权且支持 Range：302 让播放器国内直连 CDN，
        # 绕开新加坡代理限速（夸克 FLAC 11KB/s、阿里代理 ~90KB/s 且间歇卡死）
        try:
            _url, _extra = _download_target(provider, fid)
            handler.send_response(302)
            handler.send_header("Location", _url)
            handler.send_header("Cache-Control", "private, max-age=600")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        except Exception:
            pass
    resp = None
    try:
        for attempt in range(0 if parallel else 3):
            try:
                url, extra = _download_target(provider, fid, refresh=attempt > 0)
                resp = _upstream(url, extra, start, end)
                break
            except urllib.error.HTTPError as exc:
                if exc.code in (400, 401, 403, 410) and attempt < 2:
                    with _URL_LOCK:
                        _URL_CACHE.pop((provider, fid), None)
                    continue
                if exc.code in (400, 401, 403, 410):
                    handler._send_bytes(502, b"Upstream audio URL expired or denied", "text/plain; charset=utf-8")
                    return
                handler._send_bytes(502, f"Upstream HTTP {exc.code}".encode(), "text/plain; charset=utf-8")
                return
        if resp is None and not parallel:
            handler._send_bytes(502, b"Upstream unavailable", "text/plain; charset=utf-8")
            return
        upstream_range = resp.headers.get("Content-Range") if resp is not None else None
        is_partial = partial
        status = 206 if is_partial else 200
        handler.send_response(status)
        if is_partial:
            content_range = upstream_range or (f"bytes {start}-{end}/{total}" if total else None)
            if content_range:
                handler.send_header("Content-Range", content_range)
        content_length = resp.headers.get("Content-Length") if resp is not None else None
        if not content_length and total > 0:
            content_length = str(max(0, end - start + 1))
        if content_length:
            handler.send_header("Content-Length", content_length)
        else:
            handler.send_header("Connection", "close")
            handler.close_connection = True
        handler.send_header("Accept-Ranges", "bytes")
        suffix = str(row_val(track_row, "suffix", "") or "").lower().lstrip(".")
        ctype = row_val(track_row, "content_type", "") or AUDIO_TYPES.get(suffix, "application/octet-stream")
        handler.send_header("Content-Type", ctype)
        handler.send_header("Cache-Control", "private, max-age=3600")
        handler.send_header("Access-Control-Allow-Origin", "*")
        if is_download:
            name = str(row_val(track_row, "name", "music") or "music")
            safe = name.replace("\\", "_").replace("/", "_").replace('"', "_")
            handler.send_header("Content-Disposition",
                                f'attachment; filename="{safe}"; filename*=UTF-8\'\'{urllib.parse.quote(name)}')
        handler.end_headers()
        if method == "HEAD":
            return
        if parallel:
            _parallel_body(handler, provider, fid, start, end)
            return
        while True:
            chunk = resp.read(64 * 1024)
            if not chunk:
                break
            handler.wfile.write(chunk)
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, socket.timeout):
        handler.close_connection = True
        LOG.debug("Audio client disconnected")
    except Exception as exc:
        LOG.warning("Audio proxy failed: %s", exc)
        if not handler.wfile.closed:
            handler.close_connection = True
    finally:
        if resp is not None:
            resp.close()


def _cover_row(cover_id: str):
    con = _conn()
    try:
        for where in ("id = ?", "album_id = ? AND missing = 0", "artist_id = ? AND missing = 0"):
            row = con.execute(f"SELECT * FROM tracks WHERE {where} LIMIT 1", (cover_id,)).fetchone()
            if row:
                return row
        return None
    finally:
        con.close()


def _placeholder_cover(cover_id: str) -> bytes:
    palettes = [("#6d28d9", "#db2777"), ("#2563eb", "#06b6d4"), ("#059669", "#84cc16"),
                ("#ea580c", "#facc15"), ("#be123c", "#fb7185"), ("#4338ca", "#818cf8")]
    index = int(hashlib.md5(cover_id.encode()).hexdigest(), 16) % len(palettes)
    a, b = palettes[index]
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="300" height="300" viewBox="0 0 300 300">'
           f'<defs><linearGradient id="g" x2="1" y2="1"><stop stop-color="{a}"/>'
           f'<stop offset="1" stop-color="{b}"/></linearGradient></defs>'
           '<rect width="300" height="300" rx="36" fill="url(#g)"/>'
           '<path fill="white" d="M115 205V88l110-23v108a38 38 0 1 1-18-32V96l-74 16v93a38 38 0 1 1-18 0z"/>'
           '</svg>').encode()
    # 原生播放器（Symfonium/Tempo/DSub 等）大多用 JPEG 解码器，不支持 SVG：
    # 优先用 PIL 把渐变占位图渲染成 JPEG（不支持直接渲染 SVG 时用渐变矩阵+字体绘制音符块），失败再退回 SVG。
    try:
        from PIL import Image, ImageDraw
        import colorsys
        hue = (int(hashlib.md5(cover_id.encode()).hexdigest()[:8], 16) % 360) / 360.0
        img = Image.new("RGB", (300, 300))
        px = img.load()
        c1 = colorsys.hsv_to_rgb(hue, 0.65, 0.85)
        c2 = colorsys.hsv_to_rgb((hue + 0.12) % 1.0, 0.72, 0.55)
        for y in range(300):
            t = y / 299.0
            col = tuple(int((c1[i] * (1 - t) + c2[i] * t) * 255) for i in range(3))
            for x in range(300):
                px[x, y] = col
        draw = ImageDraw.Draw(img)
        # 简约白色音符几何图形（圆 + 竖杆 + 横杠），原生绘制清晰无毛边
        draw.rectangle((128, 92, 138, 198), fill=(255, 255, 255))
        draw.rectangle((128, 92, 192, 104), fill=(255, 255, 255))
        draw.rectangle((182, 92, 192, 178), fill=(255, 255, 255))
        draw.ellipse((102, 180, 138, 210), fill=(255, 255, 255))
        draw.ellipse((156, 162, 192, 192), fill=(255, 255, 255))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=88)
        return buf.getvalue()
    except Exception:
        return svg


def serve_cover(handler, cover_id: str, size_param: int = 0) -> None:
    key = (cover_id, max(0, size_param))
    with _COVER_LOCK:
        cached = _COVER_CACHE.get(key)
        if cached:
            _COVER_CACHE.move_to_end(key)
    if cached:
        data, content_type = cached
    else:
        row = _cover_row(cover_id)
        path = str(row_val(row, "cover_path", "") or "") if row else ""
        if path and os.path.isfile(path):
            try:
                data = Path(path).read_bytes()
                content_type = "image/png" if data.startswith(b"\x89PNG") else "image/jpeg"
                if size_param > 0:
                    from PIL import Image
                    image = Image.open(io.BytesIO(data))
                    image.thumbnail((size_param, size_param))
                    if image.mode not in ("RGB", "L"):
                        image = image.convert("RGB")
                    output = io.BytesIO()
                    image.save(output, format="JPEG", quality=85)
                    data, content_type = output.getvalue(), "image/jpeg"
            except Exception:
                data = Path(path).read_bytes()
                content_type = "image/png" if data.startswith(b"\x89PNG") else "image/jpeg"
        else:
            ph = _placeholder_cover(cover_id)
            data, content_type = ph, ("image/jpeg" if ph.startswith(b"\xff\xd8") else "image/svg+xml")
        with _COVER_LOCK:
            _COVER_CACHE[key] = (data, content_type)
            _COVER_CACHE.move_to_end(key)
            while len(_COVER_CACHE) > 200:
                _COVER_CACHE.popitem(last=False)
    handler._send_bytes(200, data, content_type, extra={"Cache-Control": "public, max-age=86400"})


def _formats() -> list[str]:
    return load_config()["scan"]["audio_formats"]


def _base_audio_sql():
    formats = _formats()
    return "missing=0 AND ext IN (" + ",".join("?" for _ in formats) + ")", list(formats)


def _int_param(query, key, default, minimum=1, maximum=10000):
    try:
        return min(maximum, max(minimum, int(query.get(key, [str(default)])[0])))
    except (ValueError, TypeError):
        return default


def _api_tracks(query):
    where, args = _base_audio_sql()
    clauses = [where]
    for key, column in (("provider", "provider"), ("format", "suffix"), ("album_id", "album_id"),
                        ("artist_id", "artist_id")):
        value = query.get(key, [""])[0]
        if value:
            clauses.append(f"{column} = ?")
            args.append(value.lstrip(".") if key == "format" else value)
    for key, column in (("artist", "artist"), ("album", "album")):
        value = query.get(key, [""])[0]
        if value:
            clauses.append(f"{column} LIKE ?")
            args.append(f"%{value}%")
    q = query.get("q", [""])[0]
    if q:
        clauses.append("(title LIKE ? OR artist LIKE ? OR album LIKE ? OR name LIKE ?)")
        args.extend([f"%{q}%"] * 4)
    folder = query.get("folder", [""])[0]
    if folder and folder != "/":
        clauses.append("path LIKE ?")
        args.append(folder.rstrip("/") + "/%")
    sql_where = " AND ".join(clauses)
    page = _int_param(query, "page", 1)
    size = _int_param(query, "page_size", 50, maximum=200)
    order = {"title": "title COLLATE NOCASE, id", "artist": "artist COLLATE NOCASE, title",
             "album": "album COLLATE NOCASE, track_no, id", "added": "added_at DESC, id",
             "random": "RANDOM()"}.get(query.get("sort", ["title"])[0], "title COLLATE NOCASE, id")
    con = _conn()
    try:
        total = con.execute(f"SELECT COUNT(*) FROM tracks WHERE {sql_where}", args).fetchone()[0]
        rows = con.execute(f"SELECT * FROM tracks WHERE {sql_where} ORDER BY {order} LIMIT ? OFFSET ?",
                           args + [size, (page - 1) * size]).fetchall()
        token = load_config()["server"]["web_token"]
        items = []
        for row in rows:
            item = dict(row)
            item["stream_url"] = f"/stream/{item['id']}?token={token}"
            item["cover_url"] = f"/api/cover/{item['id']}"
            items.append(item)
        return {"ok": True, "total": total, "items": items, "page": page, "page_size": size}
    finally:
        con.close()


def _api_artists(query):
    base, args = _base_audio_sql()
    if query.get("q", [""])[0]:
        base += " AND artist LIKE ?"
        args.append("%" + query["q"][0] + "%")
    con = _conn()
    try:
        total = con.execute(f"SELECT COUNT(DISTINCT artist_id) FROM tracks WHERE {base}", args).fetchone()[0]
        rows = con.execute(f"SELECT artist_id, MIN(artist) artist, COUNT(DISTINCT album_id) album_count, "
                           f"COUNT(*) song_count, COALESCE(MIN(CASE WHEN cover_path != '' THEN id END), MIN(id)) cover_id "
                           f"FROM tracks WHERE {base} GROUP BY artist_id ORDER BY artist COLLATE NOCASE", args).fetchall()
        return {"ok": True, "total": total, "items": [{"id": r["artist_id"], "name": r["artist"],
                "album_count": r["album_count"], "song_count": r["song_count"], "cover_id": r["cover_id"]} for r in rows]}
    finally:
        con.close()


def _api_albums(query):
    base, args = _base_audio_sql()
    if query.get("q", [""])[0]:
        base += " AND (album LIKE ? OR artist LIKE ?)"
        args.extend(["%" + query["q"][0] + "%"] * 2)
    if query.get("artist_id", [""])[0]:
        base += " AND artist_id = ?"
        args.append(query["artist_id"][0])
    page, size = _int_param(query, "page", 1), _int_param(query, "page_size", 50, maximum=200)
    con = _conn()
    try:
        total = con.execute(f"SELECT COUNT(DISTINCT album_id) FROM tracks WHERE {base}", args).fetchone()[0]
        rows = con.execute(f"SELECT album_id, MIN(album) name, MIN(artist) artist, COUNT(*) song_count, "
                           f"SUM(duration) duration, MAX(year) year, COALESCE(MIN(CASE WHEN cover_path != '' THEN id END), MIN(id)) cover_id "
                           f"FROM tracks WHERE {base} GROUP BY album_id ORDER BY name COLLATE NOCASE LIMIT ? OFFSET ?",
                           args + [size, (page - 1) * size]).fetchall()
        return {"ok": True, "total": total, "page": page, "page_size": size,
                "items": [{"id": r["album_id"], "name": r["name"], "artist": r["artist"],
                           "song_count": r["song_count"], "duration": r["duration"], "year": r["year"],
                           "cover_id": r["cover_id"]} for r in rows]}
    finally:
        con.close()


def _credential_path(provider: str):
    cfg = load_config()["providers"][provider]
    path = Path(cfg["cookie_file" if provider == "quark" else "token_file"])
    return path if path.is_absolute() else ROOT_DIR / path


def _provider_configured(provider: str) -> bool:
    path = _credential_path(provider)
    try:
        if provider == "quark":
            return bool(path.read_text(encoding="utf-8").strip())
        return bool(json.loads(path.read_text(encoding="utf-8")).get("refresh_token"))
    except Exception:
        return False


def _provider_active(provider: str) -> bool:
    try:
        return active_provider() == provider
    except Exception:
        return False


def _provider_status(provider: str, refresh: bool = False):
    """返回某网盘的登录状态。注意：未激活的网盘即使留有余粮凭证，只要已退出登录就显示未登录。"""
    now = time.time()
    with _PROVIDER_LOCK:
        cached = _PROVIDER_CACHE.get(provider)
    configured = _provider_configured(provider)
    active = _provider_active(provider)
    if cached and now - cached[0] < 60 and not refresh:
        out = dict(cached[1])
        out["configured"] = configured
        out["active"] = active
        return out
    if not configured:
        result = {"ok": False, "error": "未登录"}
    else:
        try:
            result = dict(get_provider(provider).test_connection())
        except Exception as exc:
            result = {"ok": False, "error": str(exc)}
    result["configured"] = configured
    result["active"] = active
    with _PROVIDER_LOCK:
        _PROVIDER_CACHE[provider] = (now, dict(result))
    return dict(result)


def _invalidate_provider_cache(provider: str | None = None) -> None:
    with _PROVIDER_LOCK:
        if provider:
            _PROVIDER_CACHE.pop(provider, None)
        else:
            _PROVIDER_CACHE.clear()


def _apply_active_provider(provider: str) -> dict:
    """切换当前使用的网盘（单网盘模式）：更新配置 active、同步曲库可见性。

    provider 必须是 "quark"/"aliyun" 之一，或 ""（表示退出登录/未激活）。
    """
    if provider not in ("quark", "aliyun", ""):
        raise ValueError("provider 必须是 quark / aliyun / ''")
    update_config({"providers": {"active": provider}})
    for p in ("quark", "aliyun"):
        try:
            get_provider(p).invalidate()
        except Exception:
            pass
    _invalidate_provider_cache()
    # 同步曲库可见性：只展出激活网盘的曲目（missing 作统一可见开关）
    vis = _library_call("sync_active_provider_visibility", None, active=provider or "")
    LOG.info("active provider -> %s | visibility=%s", provider or "(none)", vis)
    return {"active": provider, "visibility": vis or {}}


def _logout_provider(provider: str) -> dict:
    """退出登录：清掉该网盘凭证文件、清缓存；如果它正是当前激活网盘，则同时取消激活并隐藏其曲库。"""
    if provider not in ("quark", "aliyun"):
        raise ValueError("provider 必须是 quark / aliyun")
    path = _credential_path(provider)
    try:
        if path.exists():
            path.unlink()
    except Exception as exc:
        LOG.warning("删除凭证文件失败 %s: %s", path, exc)
    try:
        get_provider(provider).invalidate()
    except Exception:
        pass
    _invalidate_provider_cache(provider)
    was_active = _provider_active(provider)
    if was_active:
        _apply_active_provider("")
    return {"ok": True, "provider": provider, "was_active": was_active}


def _library_call(name: str, default=None, **kwargs):
    try:
        from . import library
        return getattr(library, name)(**kwargs)
    except (ImportError, AttributeError) as exc:
        LOG.debug("Library %s unavailable: %s", name, exc)
        return default


def _enrich_call(name: str, default=None, **kwargs):
    try:
        from . import enrich
        return getattr(enrich, name)(**kwargs)
    except (ImportError, AttributeError) as exc:
        LOG.debug("Enrich %s unavailable: %s", name, exc)
        return default


def _local_ips() -> list[str]:
    addresses = set()
    try:
        addresses.update(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        pass
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            addresses.add(sock.getsockname()[0])
        finally:
            sock.close()
    except OSError:
        pass
    addresses.add("127.0.0.1")
    return sorted(addresses, key=lambda ip: (ip == "127.0.0.1", ip))


# ---------------------------------------------------------------- 搜歌与后台导入任务
_SEARCH_JOBS: dict[str, dict] = {}
_SEARCH_CANDIDATES: dict[str, dict] = {}  # cid -> 完整候选 dict（供「点哪条下哪条」精确下载）
_SEARCH_LOCK = threading.RLock()


def _search_music(query: str, limit: int = 20) -> dict:
    """在线搜歌：返回带音源、歌名、歌手、专辑、时长、封面的可下载候选列表。"""
    try:
        from .importer import music_source
    except Exception as exc:
        return {"ok": False, "error": f"搜索模块未就绪: {exc}", "items": []}
    query = (query or "").strip()
    if not query:
        return {"ok": True, "query": "", "total": 0, "items": []}
    # 支持「歌手 - 歌名」或「歌手 歌名」直接搜
    artist, title = "", query
    if " - " in query:
        a, b = query.split(" - ", 1)
        artist, title = a.strip(), b.strip()
    else:
        # 支持「黄霄雲 星辰大海」这种空格分隔的「歌手 歌名」输入，提高歌手匹配精准度
        parts = query.split(None, 1)
        if len(parts) == 2 and 1 <= len(parts[0]) <= 8:
            artist, title = parts[0], parts[1]
    try:
        cands, errs = music_source.search_candidates(artist, title)
    except TypeError:
        try:
            cands, errs = music_source.search_candidates(artist, title, timeout=10.0)
        except Exception as exc:
            return {"ok": False, "error": str(exc), "items": []}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "items": []}

    def _norm(s: str) -> str:
        import re as _re
        return _re.sub(r"[^0-9a-zA-Z一-龥]", "", (s or "").lower())

    nt, na = _norm(title), _norm(artist)
    seen: set = set()
    items: list[dict] = []
    for c in cands or []:
        if not isinstance(c, dict):
            continue
        ct = _norm(c.get("title") or "")
        ca = _norm(c.get("artist") or "")
        # 展示匹配度足够的候选供用户挑选（允许同歌名的不同音质/版本候选，但不要纯伴奏/完全无关的）
        score = float(c.get("match_score") or 0)
        if nt and (nt in ct or (ct and ct in nt and len(ct) >= 2)):
            pass
        elif score < 60:
            continue
        key = (ca or artist, ct or title, str(c.get("ext") or "").lower(), str(c.get("quality") or ""))
        if key in seen:
            continue
        seen.add(key)
        dur = float(c.get("duration") or 0)
        items.append({
            "key": f"{len(items)}",
            "title": c.get("title") or title,
            "artist": c.get("artist") or artist,
            "album": c.get("album") or c.get("album_name") or "",
            "duration": dur,
            "quality": c.get("quality") or ("flac" if str(c.get("ext") or "") == "flac" else "mp3"),
            "ext": (c.get("ext") or "mp3").lower(),
            "source": c.get("source") or "",
            "match_score": round(score, 1),
            "hash": c.get("_hash") or c.get("hash") or "",
            "_candidate": c,
        })
    def _artist_rank(it):
        ca = _norm(it.get("artist") or "")
        if na and ca == na:
            return 0  # 歌手完全一致最优
        if na and na in ca:
            return 1  # 歌手部分包含
        if not na:
            return 0  # 用户没指定歌手则不按歌手降权
        return 2      # 其他歌手（如翻唱版）排在后面

    items.sort(key=lambda x: (_artist_rank(x), -int(x["ext"] == "flac"), -float(x["match_score"] or 0)))
    out_items = items[:limit]
    with _SEARCH_LOCK:
        for idx, it in enumerate(out_items):
            raw = it.pop("_candidate", None)
            cid = uuid.uuid4().hex[:12]
            it["cid"] = cid
            if isinstance(raw, dict):
                _SEARCH_CANDIDATES[cid] = raw
        # 防止内存膨胀：候选缓存最多保留 400 条
        while len(_SEARCH_CANDIDATES) > 400:
            _SEARCH_CANDIDATES.pop(next(iter(_SEARCH_CANDIDATES)))
    return {"ok": True, "query": query, "artist": artist, "title": title, "total": len(items),
            "items": out_items, "errors": (errs or [])[:3]}


def _preview_music_quality(artist: str, title: str) -> dict:
    try:
        from .importer.music_source import search_candidates
        cands, errs = search_candidates(artist, title)
        brief = [
            {k: c.get(k) for k in ("source", "quality", "ext", "title", "artist", "duration", "match_score")}
            for c in (cands or [])[:20]
        ]
        return {"ok": True, "count": len(cands or []), "candidates": brief, "errors": (errs or [])[:3]}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "candidates": []}


def _parse_playlist_text(text: str, order: str = "artist_first") -> dict:
    try:
        from .importer.musiclib import parse_playlist
        from .importer.netease import extract_playlist_id, fetch_netease_playlist
        pid, _ = extract_playlist_id(text or "")
        if pid and ("163" in text or "http" in text or (text or "").strip().isdigit()):
            f = fetch_netease_playlist(pid)
            items = parse_playlist(f["playlist_text"], order="artist_first")
            return {"ok": True, "playlist_id": f["playlist_id"], "playlist_name": f["playlist_name"],
                    "count": len(items), "tracks": items, "from_netease": True}
        items = parse_playlist(text or "", order=order if order in ("artist_first", "title_first") else "artist_first")
        return {"ok": True, "count": len(items), "tracks": items, "from_netease": False}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "tracks": []}


def _search_job_status() -> dict:
    with _SEARCH_LOCK:
        active = [j for j in _SEARCH_JOBS.values() if j.get("status") == "running"]
        j = active[-1] if active else (list(_SEARCH_JOBS.values())[-1] if _SEARCH_JOBS else None)
        if not j:
            return {"running": False}
        return {k: v for k, v in j.items() if k != "results"}


def _search_local_tracks(q: str, limit: int = 30) -> dict:
    """优先检索当前已启用网盘曲库里的音乐（支持「歌手 歌名」与「歌手 - 歌名」智能匹配）。"""
    from . import library
    prov = active_provider() or ""
    q_clean = (q or "").strip()
    # 若用户输入「孙燕姿 - 遇见」，既用全串模糊查，也用拆开的 歌名+歌手 精确过滤提升命中率
    candidates_queries = [q_clean]
    artist_hint, title_hint = "", ""
    if " - " in q_clean:
        artist_hint, title_hint = [x.strip() for x in q_clean.split(" - ", 1)]
    else:
        parts = q_clean.split(None, 1)
        if len(parts) == 2 and len(parts[0]) <= 6:
            artist_hint, title_hint = parts[0], parts[1]
    if title_hint and title_hint not in candidates_queries:
        candidates_queries.insert(0, title_hint)

    found: list[dict] = []
    seen_ids: set[str] = set()
    for cq in candidates_queries[:2]:
        try:
            res = library.query_tracks(q=cq, provider=prov, page=1, page_size=max(60, limit * 3), sort="title")
            for t in res.get("items") or []:
                tid = str(t.get("id") or "")
                if tid and tid not in seen_ids:
                    seen_ids.add(tid)
                    found.append(t)
        except Exception:
            pass
    # 如果有歌手提示，把同时命中歌手的排在最前面
    def _score(item):
        s = 0
        title = str(item.get("title") or "")
        art = str(item.get("artist") or "")
        if title_hint and title_hint.lower() in title.lower():
            s += 5
        if artist_hint and artist_hint.lower() in art.lower():
            s += 4
        if q_clean.lower() in title.lower() or q_clean.lower() in art.lower():
            s += 2
        return -s, title
    found.sort(key=_score)
    top = found[:limit]
    items = []
    for t in top:
        ext = str(t.get("ext") or "").replace(".", "").upper()
        items.append({
            "id": t.get("id"), "title": t.get("title") or t.get("name") or "",
            "artist": t.get("artist") or "", "album": t.get("album") or "",
            "duration": t.get("duration") or 0, "size": t.get("size") or 0,
            "ext": (t.get("ext") or "").lower(), "quality": ext,
            "cover_id": t.get("cover_id") or "",
            "path": t.get("path") or "",
        })
    return {"total": len(found), "items": items}


def _search_job_list(limit: int = 10) -> list[dict]:
    with _SEARCH_LOCK:
        js = sorted(_SEARCH_JOBS.values(), key=lambda x: x.get("created_at", 0), reverse=True)
        return [{k: v for k, v in j.items() if k != "results"} for j in js[:limit]]


def _search_job_get(jid: str) -> dict | None:
    with _SEARCH_LOCK:
        j = _SEARCH_JOBS.get(jid)
        if not j:
            return None
        return dict(j)


def _start_import_job(tracks: list, text: str, provider: str, target_dir: str | None = None,
                      dry_run: bool = False, force: bool = False, candidate_ids: list | None = None) -> dict:
    with _SEARCH_LOCK:
        for j in _SEARCH_JOBS.values():
            if j.get("status") == "running":
                return {"ok": False, "error": "已有下载导入任务正在进行中，请等待完成或查看进度",
                        "running_job": {k: v for k, v in j.items() if k != "results"}}
        job_id = uuid.uuid4().hex[:16]
        now = time.time()
        job = {
            "id": job_id, "status": "running", "created_at": now, "updated_at": now,
            "provider": provider, "target_dir": target_dir, "dry_run": dry_run,
            "total": len(tracks), "done": 0, "imported": 0, "skipped": 0, "failed": 0,
            "current": "", "results": [], "error": "",
        }
        _SEARCH_JOBS[job_id] = job
        while len(_SEARCH_JOBS) > 30:
            _SEARCH_JOBS.pop(next(iter(_SEARCH_JOBS)))

    def run():
        try:
            from .importer.pipeline import MusicImporter
            from .importer.musiclib import parse_playlist
            imp = MusicImporter(config=_importer_cfg_for_provider(provider))
            task_list: list = []
            if candidate_ids:
                missing=[]
                with _SEARCH_LOCK:
                    for cid in candidate_ids:
                        c=_SEARCH_CANDIDATES.get(str(cid))
                        if c: task_list.append({"__candidate__": dict(c), "artist": c.get("artist") or "", "title": c.get("title") or ""})
                        else: missing.append(str(cid))
                if missing: LOG.warning("import job %s cid missing %s", job_id, missing[:5])
                if not task_list: raise RuntimeError("所选候选已过期，请重新搜索后再点下载")
                job["total"]=len(task_list)
            elif text:
                parsed = _parse_playlist_text(text, "artist_first")
                if parsed.get("ok"):
                    task_list = parsed.get("tracks") or []
                    with _SEARCH_LOCK:
                        job["total"] = len(task_list)
                else:
                    raise RuntimeError(parsed.get("error") or "歌单解析失败")
            elif tracks:
                task_list = tracks[:200]

            target_root = (target_dir or imp.cfg.get("target_root") or "/音乐/歌单").strip()
            index: list = []
            if not dry_run and task_list:
                try:
                    index = imp._get_remote_files_index(target_root, imp.cfg.get("scan_extra_dirs") or [], refresh=False)
                except Exception:
                    index = []

            for idx, t in enumerate(task_list, 1):
                artist = str(t.get("artist") or "")
                title = str(t.get("title") or "")
                with _SEARCH_LOCK:
                    job["current"] = f"{artist + ' - ' if artist else ''}{title}"
                    job["stage"] = "正在检查本地与网盘是否已存在…"
                    job["updated_at"] = time.time()
                def _set_stage(text):
                    with _SEARCH_LOCK:
                        job["stage"] = text
                        job["updated_at"] = time.time()

                try:
                    if isinstance(t, dict) and t.get("__candidate__"):
                        r = imp.import_candidate_track(
                            candidate=t["__candidate__"], target_root=target_root,
                            index=index, dry_run=dry_run, force=force,
                            download_extras=imp.cfg.get("download_extras", True),
                            stage_cb=_set_stage,
                        )
                    else:
                        r = imp.import_track(
                            artist=artist, title=title, target_root=target_root,
                            index=index, dry_run=dry_run, force=force,
                            download_extras=imp.cfg.get("download_extras", True),
                        )
                except Exception as exc:
                    r = {"status": "not_found", "track": {"artist": artist, "title": title}, "reason": str(exc)[:200]}
                st = r.get("status")
                with _SEARCH_LOCK:
                    job["done"] = idx
                    if st in ("imported", "dry_run"):
                        job["imported"] += 1
                    elif st == "skipped_existing":
                        job["skipped"] += 1
                    else:
                        job["failed"] += 1
                    job["results"].append(r)
                    job["updated_at"] = time.time()
            with _SEARCH_LOCK:
                job["status"] = "done"
                job["current"] = ""
                job["updated_at"] = time.time()
            # 导入完成后自动触发增量扫描，让新下载的歌直接出现在曲库
            if not dry_run and job.get("imported"):
                try:
                    start_scan()
                except Exception:
                    LOG.debug("post-import scan failed", exc_info=True)
        except Exception as exc:
            with _SEARCH_LOCK:
                job["status"] = "error"
                job["error"] = str(exc)[:300]
                job["updated_at"] = time.time()
            LOG.warning("import job %s failed: %s", job_id, exc)

    threading.Thread(target=run, name=f"import-{job_id}", daemon=True).start()
    return {"ok": True, "started": True, "job_id": job_id, "job": _search_job_get(job_id)}


def _importer_cfg_for_provider(provider: str) -> dict:
    cfg = dict(load_config().get("importer") or {})
    cfg["storage_provider"] = provider
    return cfg


def _stats():
    base, args = _base_audio_sql()
    con = _conn()
    try:
        row = con.execute(f"SELECT COUNT(*) tracks, COUNT(DISTINCT artist_id) artists, "
                          f"COUNT(DISTINCT album_id) albums, COALESCE(SUM(size),0) total_bytes, "
                          f"COALESCE(SUM(starred),0) starred FROM tracks WHERE {base}", args).fetchone()
        formats = {r["suffix"]: r["n"] for r in con.execute(
            f"SELECT suffix, COUNT(*) n FROM tracks WHERE {base} GROUP BY suffix", args)}
        providers = {r["provider"]: r["n"] for r in con.execute(
            f"SELECT provider, COUNT(*) n FROM tracks WHERE {base} GROUP BY provider", args)}
        return {"tracks": row["tracks"], "artists": row["artists"], "albums": row["albums"],
                "total_bytes": row["total_bytes"], "formats": formats, "providers": providers,
                "starred": row["starred"]}
    finally:
        con.close()


def start_scan(providers=None):
    def run():
        try:
            from . import library
            import inspect
            params = inspect.signature(library.scan_all).parameters
            kwargs = {"trigger": "manual"}
            if providers and "only_providers" in params:
                kwargs["only_providers"] = providers
            r=library.scan_all(**kwargs)
            if r and r.get("already_running"): LOG.info("scan deferred, will rescan")
        except Exception:
            LOG.exception("Background scan failed")
        finally:
            _enrich_call("wake_enrich_worker")
    threading.Thread(target=run, name="library-scan", daemon=True).start()


def _subsonic_error(message: str, json_format: bool):
    if json_format:
        body = json.dumps({"subsonic-response": {"status": "failed", "version": "1.16.1",
                          "error": {"code": 40, "message": message}}}).encode()
        return body, "application/json; charset=utf-8"
    root = ET.Element("subsonic-response", xmlns="http://subsonic.org/restapi", status="failed", version="1.16.1")
    ET.SubElement(root, "error", code="40", message=message)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True), "text/xml; charset=utf-8"


def _flatten(query: dict[str, list[str]]):
    return {key: values[0] if len(values) == 1 else values for key, values in query.items()}


def _subsonic_endpoint(path: str):
    # 修复路由冲突：/api/*、/mcp*、/stream/* 等后台路径永远不能被误判成 Subsonic 端点
    # （例如 /api/search 原本会被 path.rsplit('/',1)[-1] == 'search' 误判为 Subsonic search 导致返回 code=40）
    p0 = (path or "").strip()
    if p0.startswith(("/api/", "/mcp", "/stream/", "/play/")):
        return None
    path = path.removeprefix("/index.php")
    if "/rest/" in path:
        path = path.rsplit("/rest/", 1)[1]
    elif path == "/rest":
        return ""
    elif path.startswith("/rest"):
        path = path[5:].lstrip("/")
    else:
        path = path.lstrip("/")
    endpoint = path.rsplit("/", 1)[-1]
    if endpoint.lower().endswith(".view"):
        endpoint = endpoint[:-5]
    endpoint = endpoint.lower()
    return endpoint if endpoint in KNOWN_SUBSONIC_ENDPOINTS else None


class CloudMusicHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "CloudMusic/1.0"

    def log_message(self, fmt, *args):
        LOG.debug("%s %s", self.client_address[0], fmt % args)

    def _send_bytes(self, status: int, data: bytes, content_type="application/json; charset=utf-8",
                    extra=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if self.path.startswith(("/api", "/rest", "/stream", "/play")):
            self.send_header("Access-Control-Allow-Origin", "*")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD" and data:
            self.wfile.write(data)

    def _json(self, value, status=200, extra=None):
        self._send_bytes(status, json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"), extra=extra)

    def _body(self):
        try:
            length = min(int(self.headers.get("Content-Length", 0)), 2 * 1024 * 1024)
        except ValueError:
            return {}
        raw = self.rfile.read(length) if length else b""
        if "application/x-www-form-urlencoded" in self.headers.get("Content-Type", ""):
            return urllib.parse.parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
        try:
            value = json.loads(raw or b"{}")
            return value if isinstance(value, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return {}

    def _local(self):
        return self.client_address[0] in ("127.0.0.1", "::1")

    def _authorized(self, query):
        token = load_config()["server"]["web_token"]
        cookie = self.headers.get("Cookie", "")
        cookies = dict(part.strip().split("=", 1) for part in cookie.split(";") if "=" in part)
        return (self._local() or self.headers.get("X-Admin-Token") == token
                or query.get("token", [""])[0] == token or query.get("t", [""])[0] == token
                or cookies.get("cms_token") == token)

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        self._route()

    def do_GET(self):
        self._route()

    def do_POST(self):
        self._route()

    def _route(self):
        try:
            split = urllib.parse.urlsplit(self.path)
            path = urllib.parse.unquote(split.path)
            query = urllib.parse.parse_qs(split.query, keep_blank_values=True)
            if "\x00" in path or any(part == ".." for part in path.split("/")):
                self._send_bytes(403, b"Forbidden", "text/plain; charset=utf-8")
                return
            endpoint = _subsonic_endpoint(path)
            if endpoint:
                self._subsonic(endpoint, query)
                return
            if path.startswith("/api/"):
                if path not in ("/api/login", "/api/bootstrap") and not self._authorized(query):
                    self._json({"ok": False, "error": "未登录或登录已过期"}, 401)
                    return
                self._api(path, query)
                return
            if path.startswith(("/stream/", "/play/")):
                self._stream(path, query)
                return
            if path in ("/mcp", "/mcp/") or path.startswith("/mcp/"):
                self._mcp(path, query)
                return
            if self.command in ("GET", "HEAD"):
                self._static(path, query)
                return
            self._send_bytes(405, b"Method not allowed", "text/plain; charset=utf-8")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
        except Exception as exc:
            LOG.exception("Request failed: %s", self.path)
            try:
                self._json({"ok": False, "error": str(exc)}, 500)
            except Exception:
                self.close_connection = True

    def _subsonic(self, endpoint, query):
        if self.command == "POST":
            form = self._body()
            for key, values in form.items():
                if isinstance(values, list):
                    query.setdefault(key, []).extend(values)
                else:
                    query.setdefault(key, []).append(str(values))
        from .subsonic import check_auth, dispatch
        params = _flatten(query)
        auth_error = check_auth(params)
        if auth_error:
            body, ctype = _subsonic_error(auth_error, query.get("f", [""])[0].lower() == "json")
            self._send_bytes(200, body, ctype)
            return
        result = dispatch(endpoint, params)
        stream = getattr(result, "stream", None)
        if stream:
            if stream.get("kind") == "cover":
                serve_cover(self, str(stream.get("cover_id", "")), int(stream.get("size") or 0))
                return
            track = self._track(str(stream.get("track_id", "")))
            if track:
                proxy_stream(self, track, self.headers.get("Range"), endpoint == "download", self.command)
            else:
                self._send_bytes(404, b"Track not found", "text/plain; charset=utf-8")
            return
        self._send_bytes(getattr(result, "status", 200), getattr(result, "body", b"") or b"",
                         getattr(result, "content_type", "text/xml; charset=utf-8"))

    # ---- MCP (搜歌/歌单导入) 端点，与主服务同端口 ----
    def _mcp_authorized(self):
        import os, hmac
        token = os.environ.get("CMS_MCP_TOKEN") or load_config()["server"].get("mcp_token", "")
        if not token:
            return True
        auth = self.headers.get("Authorization", "")
        return auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].strip(), token)

    def _mcp(self, path, query):
        """Streamable HTTP MCP 端点：POST /mcp 走 JSON-RPC，GET /mcp 返回服务信息。"""
        if not self._mcp_authorized():
            self._json({"ok": False, "error": "unauthorized"}, 401)
            return
        if self.command in ("GET", "HEAD"):
            try:
                from .mcp_server import TOOLS, SERVER_NAME, SERVER_VERSION
                names = [t.get("name") for t in TOOLS]
            except Exception:
                SERVER_NAME, SERVER_VERSION, names = "cloud-music-importer", "2.0.0", []
            self._json({"ok": True, "name": SERVER_NAME, "version": SERVER_VERSION,
                        "description": "搜歌/歌单导入 MCP（Streamable HTTP，JSON-RPC 2.0）", "tools": names})
            return
        if self.command == "DELETE":
            self._send_bytes(202, b"")
            return
        if self.command != "POST":
            self._send_bytes(405, b"Method not allowed", "text/plain; charset=utf-8")
            return
        try:
            length = min(int(self.headers.get("Content-Length", 0)), 4 * 1024 * 1024)
        except ValueError:
            length = 0
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        try:
            from .mcp_server import handle_http_post
            status, out = handle_http_post(raw)
        except Exception as exc:
            LOG.exception("MCP handler failed")
            self._json({"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32603, "message": f"Internal error: {exc}"}}, 500)
            return
        if out is None:
            self._send_bytes(202, b"", extra={"Mcp-Session-Id": "cloud-music"})
            return
        body = json.dumps(out, ensure_ascii=False, default=str).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8",
                         extra={"Mcp-Session-Id": "cloud-music"})

    def _track(self, track_id):
        con = _conn()
        try:
            return con.execute("SELECT * FROM tracks WHERE id=? AND missing=0", (track_id,)).fetchone()
        finally:
            con.close()

    def _stream(self, path, query):
        allowed = self._authorized(query)
        if not allowed:
            try:
                from .subsonic import check_auth
                allowed = check_auth(_flatten(query)) is None
            except Exception:
                allowed = False
        if not allowed:
            self._json({"ok": False, "error": "未登录或登录已过期"}, 401)
            return
        track = self._track(path.split("/", 2)[2])
        if not track:
            self._send_bytes(404, b"Track not found", "text/plain; charset=utf-8")
            return
        proxy_stream(self, track, self.headers.get("Range"), query.get("dl") == ["1"], self.command)

    def _api(self, path, query):
        cfg = load_config()
        if path == "/api/bootstrap" and self.command in ("GET", "HEAD"):
            if self._local():
                self._json({"ok": True, "token": cfg["server"]["web_token"]})
            else:
                self._json({"ok": False, "error": "请登录"}, 403)
            return
        if path == "/api/login" and self.command == "POST":
            body = self._body()
            if body.get("username") == cfg["server"]["username"] and body.get("password") == cfg["server"]["password"]:
                token = cfg["server"]["web_token"]
                self._json({"ok": True, "token": token},
                           extra={"Set-Cookie": f"cms_token={token}; Path=/; Max-Age=604800; SameSite=Lax"})
            else:
                self._json({"ok": False, "error": "用户名或密码错误"}, 401)
            return
        if path == "/api/mcp-token" and self.command in ("GET", "HEAD"):
            self._json({"ok": True, "mcp_token": cfg["server"].get("mcp_token", "")})
            return
        if path == "/api/status":
            port = cfg["server"]["port"]
            active_p = active_provider()
            providers = {p: _provider_status(p, query.get("refresh") == ["1"]) for p in ("quark", "aliyun")}
            self._json({"server": {"host": cfg["server"]["host"], "port": port,
                        "urls": [f"http://{ip}:{port}" for ip in _local_ips()], "active_provider": active_p,
                        "username": cfg["server"]["username"], "version": "1.0.0",
                        "subsonic_protocol": "Subsonic 1.16.1 / OpenSubsonic"},
                        "stats": _stats(), "providers": providers, "active_provider": active_p,
                        "scan": _library_call("get_scan_status", {}), "enrich": _enrich_call("get_enrich_status", {}),
                        "search_job": _search_job_status()})
            return
        if path == "/api/config" and self.command in ("GET", "HEAD"):
            self._json({"ok": True, "config": {**public_config(cfg), "extra_formats": EXTRA_FORMATS,
                                               "default_formats": DEFAULT_FORMATS}})
            return
        if path == "/api/config" and self.command == "POST":
            patch = self._body()
            server = patch.get("server", {})
            if isinstance(server, dict) and not server.get("password"):
                server.pop("password", None)
            need_restart = server.get("port") not in (None, cfg["server"]["port"])
            p_patch = patch.get("providers") if isinstance(patch.get("providers"), dict) else None
            # 若通过 config 提交了 active / enabled，统一走单网盘同步逻辑（只保留一个激活网盘）
            if p_patch and ("active" in p_patch or "enabled" in p_patch or any(k in p_patch for k in ("quark", "aliyun"))):
                target = p_patch.get("active") if "active" in p_patch else ""
                if not target:
                    for cand in ("quark", "aliyun"):
                        sub = p_patch.get(cand)
                        if isinstance(sub, dict) and sub.get("enabled") is True:
                            target = cand
                            break
                if target in ("quark", "aliyun", ""):
                    _apply_active_provider(target)
                patch = {k: v for k, v in patch.items() if k != "providers"}
            new_cfg = update_config(patch) if patch else load_config()
            self._json({"ok": True, "config": public_config(new_cfg), "need_restart": need_restart})
            return
        if path == "/api/config/reset-password" and self.command == "POST":
            body = self._body()
            if not body.get("password"):
                self._json({"ok": False, "error": "密码不能为空"}, 400)
            else:
                self._json({"ok": True, "config": public_config(update_config({"server": {"password": body["password"]}}))})
            return
        # 二维码图片代理：把外部二维码图片 URL 转为同源返回（部分服务器/浏览器跨域或防盗链会导致阿里二维码 img 裂开）
        if path == "/api/qr/image" and self.command == "GET":
            target_url = (query.get("u", [""])[0] or "").strip()
            allowed = target_url.startswith("https://openapi.alipan.com/oauth/qrcode/") or target_url.startswith("https://openapi.aliyundrive.com/oauth/qrcode/")
            if not allowed:
                self._json({"ok": False, "error": "不支持的二维码地址"}, 400)
                return
            try:
                rq = urllib.request.Request(target_url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(rq, timeout=15) as rq_resp:
                    img_bytes = rq_resp.read()
                self._send_bytes(200, img_bytes, "image/jpeg", extra={"Cache-Control": "no-store"})
            except Exception as exc:
                self._json({"ok": False, "error": f"拉取二维码图片失败: {exc}"}, 502)
            return
        if path == "/api/providers/status":
            result = {"ok": True, "active": active_provider()}
            for provider in ("quark", "aliyun"):
                result[provider] = _provider_status(provider, query.get("refresh") == ["1"])
                result[provider]["cookie_file_exists" if provider == "quark" else "token_file_exists"] = _credential_path(provider).is_file()
                result[provider]["active"] = provider == active_provider()
            self._json(result)
            return
        # 切换当前使用的网盘（单网盘模式）：POST /api/providers/switch {provider: "quark"|"aliyun"}
        if path == "/api/providers/switch" and self.command == "POST":
            body = self._body()
            target = str(body.get("provider") or body.get("target") or "").strip().lower()
            if target not in ("quark", "aliyun"):
                self._json({"ok": False, "error": "provider 必须是 quark 或 aliyun"}, 400)
                return
            if not _provider_configured(target):
                self._json({"ok": False, "error": "该网盘尚未登录，请先扫码或填写凭证登录", "need_login": True}, 400)
                return
            res = _apply_active_provider(target)
            self._json({"ok": True, "active": target, **res})
            return
        # 退出登录：POST /api/providers/logout {provider: "quark"|"aliyun"|"all"}
        match = re.fullmatch(r"/api/providers/(quark|aliyun|all)/logout", path)
        if path == "/api/providers/logout" and self.command == "POST":
            target = str(self._body().get("provider") or "").strip().lower()
            targets = ["quark", "aliyun"] if target in ("all", "") else ([target] if target in ("quark", "aliyun") else [])
            if not targets:
                self._json({"ok": False, "error": "请指定要退出登录的网盘（quark / aliyun）"}, 400)
                return
            for p in targets:
                _logout_provider(p)
            # 若退出的是当前激活网盘（或全部退出），已在 _logout_provider 中自动取消激活并隐藏其曲库
            self._json({"ok": True, "logged_out": targets, "active": active_provider()})
            return
        if match and self.command == "POST":
            target = match.group(1)
            targets = ["quark", "aliyun"] if target == "all" else [target]
            for p in targets:
                _logout_provider(p)
            self._json({"ok": True, "logged_out": targets, "active": active_provider()})
            return
        match = re.fullmatch(r"/api/providers/(quark|aliyun)/save", path)
        if match and self.command == "POST":
            provider = match.group(1)
            body = self._body()
            value = str(body.get("cookie" if provider == "quark" else "refresh_token", "")).strip()
            if not value:
                self._json({"ok": False, "error": "凭证不能为空"}, 400)
                return
            target = _credential_path(provider)
            target.parent.mkdir(parents=True, exist_ok=True)
            if provider == "quark":
                target.write_text(value, encoding="utf-8")
            else:
                target.write_text(json.dumps({"refresh_token": value, "access_token": ""}), encoding="utf-8")
            get_provider(provider).invalidate()
            _invalidate_provider_cache(provider)
            st = _provider_status(provider, refresh=True)
            # 手动保存凭证成功后：自动把该网盘设为当前激活网盘（单网盘模式），并触发同步
            auto_scan = True
            if body.get("auto_scan") is False:
                auto_scan = False
            if st.get("ok"):
                _apply_active_provider(provider)
                if auto_scan:
                    try:
                        start_scan()
                    except Exception:
                        pass
            st["active"] = _provider_active(provider)
            self._json({"ok": bool(st.get("ok")), "active": active_provider(), provider: st})
            return
        # ---- 搜歌 / 歌单导入后台 API ----
        if path == "/api/search" and self.command == "GET":
            q = query.get("q", [""])[0].strip()
            if not q:
                self._json({"ok": True, "total": 0, "items": [], "local_items": [], "mode": "local", "query": ""})
                return
            limit = _int_param(query, "limit", 20, minimum=1, maximum=50)
            source_param = query.get("source", ["auto"])[0]
            # source=online 时强制只搜外部音源（供“网盘已有但想看其他音质版本”使用）；
            # source=local 时只查本地曲库；
            # 默认 auto：优先查当前网盘已有音乐，搜到直接返回播放列表；搜不到才自动走在线搜歌下载。
            if source_param == "local":
                local_res = _search_local_tracks(q, limit)
                self._json({"ok": True, "mode": "local", "query": q, "local_total": local_res["total"],
                            "local_items": local_res["items"], "total": 0, "items": [], "provider": active_provider()})
                return
            if source_param != "online":
                local_res = _search_local_tracks(q, limit)
                if local_res["total"] > 0:
                    self._json({"ok": True, "mode": "local", "query": q, "local_total": local_res["total"],
                                "local_items": local_res["items"], "total": 0, "items": [], "provider": active_provider()})
                    return
            online = _search_music(q, limit)
            online["mode"] = "online"
            online["local_total"] = 0
            online["local_items"] = []
            online["provider"] = active_provider()
            self._json(online)
            return
        if path == "/api/search/quality" and self.command == "POST":
            body = self._body()
            self._json(_preview_music_quality(str(body.get("artist") or ""), str(body.get("title") or "")))
            return
        if path == "/api/playlist/parse" and self.command == "POST":
            body = self._body()
            self._json(_parse_playlist_text(str(body.get("playlist_text") or ""), str(body.get("order") or "artist_first")))
            return
        if path == "/api/import/jobs" and self.command == "GET":
            self._json({"ok": True, "jobs": _search_job_list(10)})
            return
        m = re.fullmatch(r"/api/import/jobs/([0-9a-f]+)", path)
        if m and self.command == "GET":
            job = _search_job_get(m.group(1))
            if not job:
                self._json({"ok": False, "error": "任务不存在"}, 404)
            else:
                self._json({"ok": True, "job": job})
            return
        if path == "/api/import/start" and self.command == "POST":
            body = self._body()
            target_dir = body.get("target_dir")
            prov = str(body.get("provider") or active_provider() or "aliyun").strip().lower()
            if prov not in ("aliyun", "quark"):
                prov = active_provider() or "aliyun"
            items = body.get("tracks") or []
            text = str(body.get("playlist_text") or "").strip()
            self._json(_start_import_job(
                tracks=items if isinstance(items, list) else [],
                text=text,
                provider=prov,
                target_dir=str(target_dir or "").strip() or None,
                dry_run=bool(body.get("dry_run", False)),
                force=bool(body.get("force", False)),
                candidate_ids=body.get("candidate_ids") if isinstance(body.get("candidate_ids"), list) else None,
            ))
            return
        match = re.fullmatch(r"/api/providers/(quark|aliyun)/qr/start", path)
        if match and self.command == "POST":
            self._qr_start(match.group(1))
            return
        match = re.fullmatch(r"/api/providers/(?:(quark|aliyun)/)?qr/status(?:/([0-9a-f]+))?", path)
        if match:
            sid = match.group(2) or query.get("session_id", [""])[0]
            with _QR_LOCK:
                session = dict(_QR_SESSIONS.get(sid, {}))
            if session:
                self._json({"ok": True, "status": session["status"], "error": session.get("error", "")})
            else:
                # 返回 HTTP 200 + status:"error"，前端更容易识别并展示「二维码会话不存在/已失效，请刷新二维码」，而不是 404 被误当成网络故障静默
                self._json({"ok": True, "status": "error", "error": "二维码会话不存在或已失效（例如服务重启过），请点击刷新二维码"})
            return
        if path == "/api/scan/start" and self.command == "POST":
            if _library_call("get_scan_status", {}).get("running"):
                self._json({"ok": True, "running": True})
            else:
                start_scan(self._body().get("providers"))
                self._json({"ok": True, "started": True})
            return
        if path == "/api/scan/stop" and self.command == "POST":
            _library_call("request_stop")
            self._json({"ok": True})
            return
        if path == "/api/scan/status":
            self._json({"ok": True, "scan": _library_call("get_scan_status", {}),
                        "enrich": _enrich_call("get_enrich_status", {})})
            return
        if path == "/api/enrich/start" and self.command == "POST":
            body = self._body()
            limit, force = int(body.get("limit", 100)), bool(body.get("force", False))
            def run_enrich():
                _enrich_call("enrich_pending", limit=limit, force=force)
            threading.Thread(target=run_enrich, name="manual-enrich", daemon=True).start()
            self._json({"ok": True, "started": True})
            return
        if path == "/api/tracks":
            self._json(_api_tracks(query))
            return
        if path == "/api/artists":
            self._json(_api_artists(query))
            return
        if path == "/api/albums":
            self._json(_api_albums(query))
            return
        if path == "/api/album":
            album_id = query.get("id", [""])[0]
            self._json({"ok": True, **_api_tracks(urllib.parse.parse_qs("album_id=" + urllib.parse.quote(album_id)))})
            return
        if path == "/api/folders":
            try:
                from . import library
                items = library.browse_dir(parent_path=query.get("path", [""])[0],
                                           provider=query.get("provider", [""])[0])
            except Exception:
                items = []
            self._json({"ok": True, "items": items})
            return
        match = re.fullmatch(r"/api/cover/(.+)", path)
        if match or path == "/api/cover":
            cover_id = match.group(1) if match else query.get("id", [""])[0]
            serve_cover(self, cover_id, _int_param(query, "size", 0, minimum=0, maximum=4096))
            return
        if re.fullmatch(r"/api/stream/[^/]+", path):
            self._stream(path.replace("/api/stream", "/stream", 1), query)
            return
        self._json({"ok": False, "error": "Not found"}, 404)

    def _qr_start(self, provider):
        try:
            # 清理同网盘旧的未完成二维码会话，避免用户重复点「获取二维码」后多个旧轮询同时抢状态
            with _QR_LOCK:
                stale = [k for k, v in _QR_SESSIONS.items() if v.get("provider") == provider and v.get("status") == "pending"]
                for k in stale:
                    _QR_SESSIONS[k]["status"] = "error"
                    _QR_SESSIONS[k]["error"] = "已生成新的二维码，此旧码已作废"
            result = None
            last_exc = None
            for _attempt in range(3):
                try:
                    if provider == "quark":
                        from .providers import quark_provider as module
                        result = module.start_quark_qr()
                    else:
                        from .providers import aliyun_provider as module
                        result = module.start_aliyun_qr()
                    break
                except Exception as exc:
                    last_exc = exc
                    time.sleep(1.0)
            if not result:
                raise last_exc or RuntimeError("获取二维码失败")
            if provider == "quark":
                credential, poller = result["token"], module.poll_quark_qr
            else:
                credential, poller = result["sid"], module.poll_aliyun_qr
            sid = uuid.uuid4().hex
            with _QR_LOCK:
                if len(_QR_SESSIONS) >= 50:
                    _QR_SESSIONS.pop(next(iter(_QR_SESSIONS)))
                _QR_SESSIONS[sid] = {"status": "pending", "error": "", "provider": provider,
                                     "qr_url": result["qr_url"]}
            def poll():
                ok_qr = False
                status, error = "pending", ""
                try:
                    poller(credential, timeout_seconds=180)
                    ok_qr = True
                    try:
                        get_provider(provider).invalidate()
                    except Exception:
                        pass
                except TypeError:
                    try:
                        poller(credential)
                        ok_qr = True
                        try:
                            get_provider(provider).invalidate()
                        except Exception:
                            pass
                    except Exception as exc:
                        error = str(exc)
                except Exception as exc:
                    error = str(exc)
                if ok_qr:
                    status = "success"
                    # 扫码登录成功后：自动把该网盘设为当前激活网盘（单网盘模式），并触发后台扫描
                    try:
                        _apply_active_provider(provider)
                        try:
                            start_scan()
                        except Exception:
                            pass
                    except Exception as exc:
                        LOG.warning("auto-activate after QR failed: %s", exc)
                with _QR_LOCK:
                    if sid in _QR_SESSIONS:
                        _QR_SESSIONS[sid].update(status=status, error=error)
            threading.Thread(target=poll, name=f"qr-{provider}", daemon=True).start()
            self._json({"ok": True, "session_id": sid, "qr_url": result["qr_url"]})
        except Exception as exc:
            self._json({"ok": False, "error": str(exc)}, 500)

    def _static(self, path, query):
        if path in ("", "/"):
            path = "/index.html"
        relative = path.lstrip("/")
        candidate = (WEB_DIR / relative).resolve()
        try:
            candidate.relative_to(WEB_DIR.resolve())
        except ValueError:
            self._send_bytes(403, b"Forbidden", "text/plain; charset=utf-8")
            return
        if not candidate.is_file() and "." not in Path(relative).name:
            candidate = WEB_DIR / "index.html"
        if not candidate.is_file():
            self._send_bytes(404, "Cloud Music Server: web/index.html is not available yet.".encode(),
                             "text/plain; charset=utf-8")
            return
        ctype = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml",
                 ".woff2": "font/woff2", ".woff": "font/woff", ".json": "application/json; charset=utf-8"}.get(candidate.suffix.lower(), "application/octet-stream")
        self._send_bytes(200, candidate.read_bytes(), ctype, extra={"Cache-Control": "no-cache"})


Handler = CloudMusicHandler


def create_server(host="0.0.0.0", port=4533):
    server = ThreadingHTTPServer((host, port), CloudMusicHandler)
    server.daemon_threads = True
    return server


def start_auto_scan(stop_event=None):
    stop_event = stop_event or _STOP
    def worker():
        cfg = load_config()["scan"]
        if cfg.get("scan_on_startup"):
            if stop_event.wait(5):
                return
            start_scan()
        while not stop_event.wait(max(1, int(cfg.get("auto_scan_interval_minutes", 60))) * 60):
            cfg = load_config()["scan"]
            start_scan()
    thread = threading.Thread(target=worker, name="auto-scan", daemon=True)
    thread.start()
    return thread


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    cfg = load_config()["server"]
    create_server(cfg["host"], cfg["port"]).serve_forever()
