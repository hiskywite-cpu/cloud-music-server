"""曲库扫描入库：网盘目录遍历 → 标签/文件名解析 → tracks 表；目录聚合浏览。"""
from __future__ import annotations

import base64
import hashlib
import html
import io
import json
import logging
import os
import re
import sqlite3
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor

from . import config, db
from .config import COVERS_DIR
from .providers import get_provider

log = logging.getLogger(__name__)

SINGLE_ALBUM = "单曲合集"
UNKNOWN_ARTIST = "未知歌手"
GENERIC_DIRS = {"", "歌单", "音乐", "music", "无损", "flac", "mp3", "songs", "song", "音乐库", "我的音乐", "audio"}
MAX_DEPTH = 15
RETRY = 2

CONTENT_TYPES = {
    ".flac": "audio/flac", ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac",
    ".wav": "audio/wav", ".ogg": "audio/ogg", ".oga": "audio/ogg", ".opus": "audio/opus",
    ".ape": "audio/ape", ".wma": "audio/x-ms-wma", ".aiff": "audio/aiff", ".aif": "audio/aiff",
    ".dsf": "audio/x-dsf", ".dff": "audio/x-dff",
}

_STOP_EVENT = threading.Event()
_STATUS_LOCK = threading.Lock()
_RUNNING = False
_RESCAN_PENDING = False
_STATUS: dict = {}


def _conn():
    return db.connect()


# ---------------------------------------------------------------- 基础工具
def norm_text(s) -> str:
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", str(s)).lower()
    return "".join(ch for ch in s if ch.isalnum())


def _formats(formats=None) -> list[str]:
    if formats is None:
        try:
            formats = config.load_config()["scan"]["audio_formats"]
        except Exception:
            formats = config.DEFAULT_FORMATS
    return [f if f.startswith(".") else "." + f for f in (formats or []) if f]


def is_audio_file(name: str, formats: list[str] | None = None) -> bool:
    ext = os.path.splitext(name or "")[1].lower()
    return ext in _formats(formats)


def artist_id_for(artist: str) -> str:
    return "ar_" + hashlib.md5(artist.strip().lower().encode("utf-8")).hexdigest()[:16]


def album_id_for(artist: str, album: str) -> str:
    return "al_" + hashlib.md5(f"{artist.strip().lower()}::{album.strip().lower()}".encode("utf-8")).hexdigest()[:16]


def dir_id(provider: str, path: str) -> str:
    return "dir_" + base64.urlsafe_b64encode(f"{provider}:{path}".encode()).decode().rstrip("=")


def parse_dir_id(did: str) -> tuple[str, str] | None:
    if not did or not did.startswith("dir_"):
        return None
    try:
        s = did[4:]
        s += "=" * (-len(s) % 4)
        p, _, path = base64.urlsafe_b64decode(s.encode()).decode().partition(":")
        return p, path
    except Exception:
        return None


def join_path(parent: str, name: str) -> str:
    parent = (parent or "").rstrip("/")
    return (parent + "/" + name) if parent else "/" + name


# ---------------------------------------------------------------- 文件名解析
_NUM_PREFIX = re.compile(r"^\s*\d{1,3}\s*[._\-、)]\s*")
_TRACK_ONLY = re.compile(r"^\s*\d{1,3}\s*$")


def _split_stem(stem: str):
    """返回 (left, right, track_no, sep) 或 None。"""
    track_no = 0
    s = html.unescape(stem).strip()
    m = _NUM_PREFIX.match(s)
    if m:
        n = int(re.sub(r"\D", "", m.group(0)) or 0)
        rest = s[m.end():].strip()
        if rest:
            track_no, s = n, rest
    s = re.sub(r"\s+", " ", s).strip(" -_")
    for sep in (" - ", " – ", " — ", " _ ", "-"):
        if sep in s:
            left, right = (p.strip() for p in s.split(sep, 1))
            if left and right:
                return left, right, track_no, sep
    return s, "", track_no, ""


def _parent_name(parent_path: str) -> str:
    return (parent_path or "").rstrip("/").rsplit("/", 1)[-1]


def _is_generic(name: str) -> bool:
    return norm_text(name) in {norm_text(g) for g in GENERIC_DIRS}


def parse_from_path(path: str, name: str | None = None, tag_artist: str = "", tag_title: str = "") -> dict:
    """融合文件名、父目录歌手名、tag 歌手，返回 {"title","artist","album","track_no"}。"""
    name = html.unescape(name or os.path.basename(path or ""))
    stem = os.path.splitext(name)[0]
    parent = _parent_name(os.path.dirname(path or ""))
    parent_n, tag_n = norm_text(parent), norm_text(tag_artist)
    sp = _split_stem(stem)
    if sp is None:
        return {"title": stem.strip(), "artist": "", "album": "", "track_no": 0}
    left, right, track_no, sep = sp
    title, artist = "", ""

    def _pick_by_tag(a: str, b: str):
        """tag_artist 对齐：tag 命中哪段哪段是歌手。"""
        if tag_n:
            na, nb = norm_text(a), norm_text(b)
            ha = bool(na) and (na in tag_n or tag_n in na)
            hb = bool(nb) and (nb in tag_n or tag_n in nb)
            if ha and not hb:
                return b, a
            if hb and not ha:
                return a, b
        return None

    if sep in (" - ", " – ", " — ", " _ "):
        res = _pick_by_tag(left, right)
        if res:
            title, artist = res
        elif not _is_generic(parent) and parent_n and norm_text(right) and (
                norm_text(right) == parent_n or norm_text(right) in parent_n or parent_n in norm_text(right)):
            # 目录是歌手，且右侧与歌手目录匹配：左歌名右歌手
            title, artist = left, parent
        else:
            title, artist = right, left
            if not _is_generic(parent) and parent_n and norm_text(left) == parent_n:
                artist = parent
    else:  # 无空格 '-'
        res = _pick_by_tag(left, right)
        if res:
            title, artist = res
        elif parent_n and norm_text(left) == parent_n:
            title, artist = right, parent
        elif parent_n and norm_text(right) == parent_n:
            title, artist = left, parent
        else:
            title, artist = left, right  # 「歌名-歌手」习惯
    # 若 tag title 与某段吻合，另一段是歌手
    if not artist and norm_text(tag_title):
        if norm_text(tag_title) == norm_text(left):
            artist = right
        elif norm_text(tag_title) == norm_text(right):
            artist = left
    artist = (artist or "").strip(" -_")
    title = (title or stem).strip(" -_")
    album = ""
    if artist and not _is_generic(parent) and parent_n and norm_text(parent) != norm_text(artist):
        # 歌手下的二级目录可能是专辑：parent 的父目录名若是歌手，parent 是专辑
        grand = _parent_name(os.path.dirname((path or "").rstrip("/")))
        if grand and norm_text(grand) == norm_text(artist):
            album = parent
    return {"title": title, "artist": artist, "album": album, "track_no": track_no}


def _decide_artist(fn_artist: str, tag_artist: str, path: str) -> str:
    fn_artist = (fn_artist or "").strip(" -_")
    tag_artist = (tag_artist or "").strip(" -_")
    if not tag_artist:
        return fn_artist
    if not fn_artist or norm_text(fn_artist) == norm_text(tag_artist):
        return tag_artist
    # 冲突：文件名歌手出现在目录路径里 → 信任文件名（防翻唱 tag 污染）
    segs = [norm_text(s) for s in (path or "").split("/")[:-1]]
    fn_n = norm_text(fn_artist)
    if fn_n and any(fn_n == s or (len(fn_n) >= 2 and (fn_n in s or s in fn_n)) for s in segs if s):
        return fn_artist
    return tag_artist


# ---------------------------------------------------------------- 标签解析
def _tag_map(tags) -> dict:
    out = {}
    if not tags:
        return out
    try:
        items = tags.items()
    except Exception:
        return out
    for k, v in items:
        try:
            key = str(k).lower()
            val = v
            if isinstance(v, (list, tuple)):
                val = v[0] if v else ""
            if hasattr(val, "text"):
                val = val.text
                if isinstance(val, (list, tuple)):
                    val = val[0] if val else ""
            if isinstance(val, bytes):
                continue
            out[key] = str(val).strip() if val is not None else ""
        except Exception:
            continue
    return out


def _first(m: dict, *keys) -> str:
    for k in keys:
        if m.get(k):
            return m[k]
    return ""


def _int(s) -> int:
    try:
        return int(str(s).split("/")[0].strip())
    except Exception:
        return 0


def _bitrate(bps) -> int:
    try:
        b = int(bps or 0)
    except Exception:
        return 0
    return b // 1000 if b > 10000 else b


def _flac_manual(head: bytes, out: dict) -> None:
    """截断头部时手工解析 FLAC metadata block 链（STREAMINFO=0, VORBIS_COMMENT=4, PICTURE=6）。"""
    if len(head) < 4 or head[:4] != b"fLaC":
        return
    pos = 4
    try:
        while pos + 4 <= len(head):
            bt = head[pos]
            length = int.from_bytes(head[pos + 1:pos + 4], "big")
            body = head[pos + 4:pos + 4 + length]
            if len(body) < length:
                break
            if bt & 0x7F == 4:
                from mutagen.vorbis import VComment
                m = _tag_map(VComment(body))
                if m.get("title"):
                    out["title"] = m["title"]
                if m.get("artist"):
                    out["artist"] = m["artist"]
                if m.get("album"):
                    out["album"] = m["album"]
                if m.get("tracknumber"):
                    out["track_no"] = _int(m["tracknumber"])
            elif bt & 0x7F == 6 and not out["cover_bytes"]:
                # Picture: type(4) mime_len(4) mime desc_len(4) desc w/h/depth/colors(20) data_len(4) data
                try:
                    q = 4
                    ml = int.from_bytes(body[q:q + 4], "big"); q += 4 + ml
                    dl = int.from_bytes(body[q:q + 4], "big"); q += 4 + dl + 20
                    n = int.from_bytes(body[q:q + 4], "big"); q += 4
                    out["cover_bytes"] = bytes(body[q:q + n])
                except Exception:
                    pass
            pos += 4 + length
            if bt & 0x80:
                break
    except Exception:
        return


def read_tags_from_bytes(head: bytes, ext: str) -> dict:
    out = {"title": "", "artist": "", "album": "", "track_no": 0, "duration": 0.0, "bitrate": 0,
           "sample_rate": 0, "year": 0, "genre": "", "cover_bytes": b"", "disc_no": 0}
    ext = (ext or "").lower()
    if not head:
        return out
    # 网盘里常有「扩展名与实际格式不符」的文件（如 .mp3 实为 FLAC），按魔数纠正
    if head[:4] == b"fLaC":
        ext = ".flac"
    elif head[:4] == b"OggS":
        ext = ".ogg"
    elif head[4:8] == b"ftyp":
        ext = ".m4a"
    try:
        import mutagen.flac
        import mutagen.id3
        import mutagen.mp3
    except Exception:
        return out
    try:
        import mutagen.mp4
    except Exception:
        mutagen.mp4 = None
    for mod in ("oggvorbis", "opus"):
        try:
            __import__(f"mutagen.{mod}")
        except Exception:
            setattr(mutagen, mod, None)
    bio = io.BytesIO(head)
    info = None

    def _apply(tags):
        m = _tag_map(tags)
        if m.get("title"):
            out["title"] = m["title"]
        if m.get("artist"):
            out["artist"] = m["artist"]
        if m.get("album"):
            out["album"] = m["album"]
        if m.get("genre"):
            out["genre"] = m["genre"]
        if m.get("tracknumber") or m.get("track"):
            out["track_no"] = _int(_first(m, "tracknumber", "track"))
        if m.get("discnumber") or m.get("disc"):
            out["disc_no"] = _int(_first(m, "discnumber", "disc"))
        y = _first(m, "date", "year", "originaldate")
        if y:
            mm = re.match(r"\s*(\d{4})", y)
            if mm:
                out["year"] = int(mm.group(1))
        pics = getattr(tags, "pictures", None)
        if pics:
            out["cover_bytes"] = bytes(pics[0].data)
        elif m.get("apic:") is not None:
            pass
        apic = None
        try:
            apic = tags.get("APIC:") if hasattr(tags, "get") else None
        except Exception:
            apic = None
        if apic is not None and not out["cover_bytes"]:
            try:
                out["cover_bytes"] = bytes(apic.data)
            except Exception:
                pass

    try:
        if ext == ".flac":
            try:
                f = mutagen.flac.FLAC(bio)
            except Exception:
                f = None
            if f is None:
                # 头部被截断：手工解析 metadata block 链，尽力拿标签
                _flac_manual(head, out)
            else:
                _apply(f.tags)
                pics = getattr(f, "pictures", None)
                if pics and not out["cover_bytes"]:
                    out["cover_bytes"] = bytes(pics[0].data)
                info = f.info
        elif ext == ".mp3":
            try:
                t = mutagen.id3.ID3(bio)
                _apply(t)
            except Exception:
                pass
            try:
                bio.seek(0)
                m = mutagen.mp3.MP3(bio)
                info = m.info
            except Exception:
                info = None
        elif ext in (".m4a", ".aac", ".mp4") and getattr(mutagen, "mp4", None) is not None:
            f = mutagen.mp4.MP4(bio)
            m = _tag_map(f.tags)
            if m.get("\xa9nam"):
                out["title"] = m["\xa9nam"]
            if m.get("\xa9ART"):
                out["artist"] = m["\xa9ART"]
            if m.get("\xa9alb"):
                out["album"] = m["\xa9alb"]
            if m.get("trkn"):
                out["track_no"] = _int(m["trkn"])
            info = f.info
            try:
                cov = f.tags.get("covr") if f.tags else None
                if cov:
                    out["cover_bytes"] = bytes(cov[0])
            except Exception:
                pass
        elif ext == ".opus" and getattr(mutagen, "opus", None) is not None:
            f = mutagen.opus.OggOpus(bio)
            _apply(f.tags)
            info = f.info
        elif ext in (".ogg", ".oga") and getattr(mutagen, "oggvorbis", None) is not None:
            f = mutagen.oggvorbis.OggVorbis(bio)
            _apply(f.tags)
            info = f.info
    except Exception:
        log.debug("tag 解析失败 ext=%s", ext, exc_info=True)
    try:
        if info is not None:
            out["duration"] = float(getattr(info, "length", 0) or 0)
            out["bitrate"] = _bitrate(getattr(info, "bitrate", 0))
            out["sample_rate"] = int(getattr(info, "sample_rate", 0) or 0)
    except Exception:
        pass
    return out


def _save_cover(track_id: str, data: bytes) -> str:
    """保存封面并按内容哈希去重：同一张图全局只存一份 cover_<md5>.jpg。"""
    import hashlib

    os.makedirs(COVERS_DIR, exist_ok=True)
    out_bytes = data
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(data)).convert("RGB")
        img.thumbnail((800, 800))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=88)
        out_bytes = buf.getvalue()
    except Exception:
        try:
            out_bytes = data
        except Exception:
            return ""
    try:
        h = hashlib.md5(out_bytes).hexdigest()
        fp = COVERS_DIR / f"cover_{h}.jpg"
        if not fp.exists():
            tmp = COVERS_DIR / f".cover_{h}.{os.getpid()}.tmp"
            tmp.write_bytes(out_bytes)
            tmp.replace(fp)
        return str(fp)
    except Exception:
        return ""


# ---------------------------------------------------------------- importer 标记
def _load_importer_known() -> tuple[set[str], set[str]]:
    paths, names = set(), set()
    try:
        p = config.load_config()["importer"]["imports_db"]
        if p and not os.path.isabs(p):
            p = str(config.ROOT_DIR / p)
        if not p or not os.path.isfile(p):
            return paths, names
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        try:
            for tp, fn in con.execute("SELECT target_path, file_name FROM imports"):
                tp = re.sub(r"^(aliyun|quark):", "", str(tp or ""))
                if tp:
                    paths.add("/" + tp.strip("/"))
                if fn:
                    names.add(str(fn))
        finally:
            con.close()
    except Exception:
        log.debug("读取 importer 记录失败", exc_info=True)
    return paths, names


def _match_importer(path: str, paths: set[str], names: set[str]) -> int:
    if path in paths:
        return 1
    if os.path.basename(path) in names:
        return 1
    for p in paths:
        if path == p or path.endswith("/" + p.strip("/")):
            return 1
    return 0


# ---------------------------------------------------------------- 扫描状态
def _now() -> int:
    return int(time.time())


def get_scan_status() -> dict:
    if not _STATUS:
        try:
            con = _conn()
            try:
                r = con.execute("SELECT value FROM kv WHERE key='scan_status'").fetchone()
                if r:
                    with _STATUS_LOCK:
                        _STATUS.update(json.loads(r[0] or "{}"))
            finally:
                con.close()
        except Exception:
            pass
    with _STATUS_LOCK:
        return dict(_STATUS)


def request_stop() -> None:
    _STOP_EVENT.set()


def _set_status(**kw):
    with _STATUS_LOCK:
        _STATUS.update(kw)
        snap = dict(_STATUS)
    try:
        con = _conn()
        try:
            con.execute("INSERT INTO kv(key,value) VALUES('scan_status',?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(snap, ensure_ascii=False),))
            con.commit()
        finally:
            con.close()
    except Exception:
        pass


def _err(msg: str):
    with _STATUS_LOCK:
        errs = _STATUS.setdefault("errors", [])
        errs.append(str(msg))


# ---------------------------------------------------------------- 目录遍历
def _list_dir(provider_obj, fid: str, path: str) -> list[dict]:
    last = None
    for _ in range(RETRY + 1):
        try:
            return provider_obj.list_dir(fid="" if fid is None else fid) or []
        except Exception as e:
            last = e
            time.sleep(0.3)
    raise RuntimeError(f"列目录失败 {path}: {last}")


def _walk_root(provider_obj, root: str, depth_limit: int = MAX_DEPTH, failed_dirs: set | None = None) -> list[dict]:
    """返回 root 下的音频条目 [{"fid","name","size","mtime","path","parent_path","parent_fid"}]。

    failed_dirs（可选 set）：遍历中目录列表失败的父目录路径会记入其中，
    调用方据此在 missing 对账时跳过这些目录下的旧曲目（避免限流瞬间误标丢失）。
    """
    files = []
    root_fid = "" if root == "/" else provider_obj.find_fid(root)
    if root != "/" and not root_fid:
        raise RuntimeError(f"根目录不存在: {root}")
    base = "" if root == "/" else root.rstrip("/")
    seen: set[str] = set()
    futures = {}
    queue = [(root_fid, base, 0)]
    max_workers = 4
    try:
        max_workers = max(2, min(8, int(config.load_config()["scan"].get("concurrency", 6))))
    except Exception:
        pass
    # 阿里云盘接口有限流（请求过快会返回「请等待 N 毫秒后再请求」），其 provider 内部已加锁串行
    # 并把速率压到不会触发的水平；这里仍做失败重试以免偶发误报。
    def _list_with_retry(fid, ppath):
        last = None
        for attempt in range(3):
            try:
                return provider_obj.list_dir(fid="" if fid is None else fid)
            except Exception as e:
                last = e
                msg = str(e)
                wait = 1.0 * (attempt + 1)
                import re as _re
                m = _re.search(r"等待\s*(\d+)\s*毫秒", msg)
                if m:
                    wait = min(10.0, int(m.group(1)) / 1000.0 + 0.3)
                if _STOP_EVENT.is_set():
                    break
                time.sleep(wait)
        raise last or RuntimeError("list_dir failed")

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        def submit(fid, ppath, depth):
            futures[ex.submit(_list_with_retry, fid, ppath or "/")] = (fid, ppath, depth)

        if queue:
            f, p, d = queue.pop(0)
            submit(f, p, d)
        while futures:
            done = next((k for k in futures if k.done()), None)
            if done is None:
                time.sleep(0.02)
                continue
            fid, ppath, depth = futures.pop(done)
            try:
                items = done.result()
            except Exception as e:
                _err(f"列目录失败 {ppath or '/'}: {e}")
                if failed_dirs is not None:
                    failed_dirs.add((ppath or "/").rstrip("/") or "/")
                if depth == 0:
                    raise
                continue
            if _STOP_EVENT.is_set():
                break
            dirs = []
            for it in items:
                nm = str(it.get("name") or "")
                f_id = str(it.get("fid") or "")
                if not nm or not f_id or f_id in seen:
                    continue
                seen.add(f_id)
                full = join_path(ppath, nm)
                if it.get("is_dir"):
                    if depth + 1 < depth_limit:
                        dirs.append((f_id, full, depth + 1))
                    continue
                if not is_audio_file(nm):
                    continue
                files.append({"fid": f_id, "name": nm, "size": int(it.get("size") or 0),
                              "mtime": int(it.get("mtime") or 0), "path": full,
                              "parent_path": ppath or "/", "parent_fid": fid})
            for d in dirs:
                if _STOP_EVENT.is_set():
                    break
                submit(*d)
    return files


# ---------------------------------------------------------------- 扫描主流程
def _parse_tag_chunk(entry: dict, provider_obj, max_bytes: int) -> dict:
    try:
        head = provider_obj.get_tags_chunk(entry["fid"], entry["size"], max_bytes)
    except Exception:
        log.debug("读取标签失败 %s", entry["path"], exc_info=True)
        return {}
    try:
        return read_tags_from_bytes(head or b"", os.path.splitext(entry["name"])[1].lower())
    except Exception:
        return {}


def _build_row(provider: str, e: dict, tags: dict | None, importer_paths, importer_names) -> dict:
    tags = tags or {}
    parsed = parse_from_path(e["path"], e["name"], tags.get("artist", ""), tags.get("title", ""))
    ext = os.path.splitext(e["name"])[1].lower()
    title = (tags.get("title") or "").strip() or parsed["title"] or os.path.splitext(e["name"])[0]
    # 部分上传者内嵌 tag title 仍带 "05_唯一" 这类序号前缀，顺手剥掉纯数字序号（不影响 1984 之类无分隔符标题）
    m_num = re.match(r"^\s*(\d{1,3})[._\-、\s]\s*(.+)$", title)
    if m_num and int(m_num.group(1)) < 500 and m_num.group(2).strip():
        # 只有当文件名也带同样序号或分隔符为 _ 时才剥（避免误伤 "500 Miles" 等标题）
        if m_num.group(1) + "_" in title or " - " in title[:6] or ". " in title[:6] or "_" in title[:6]:
            if int(m_num.group(1)) < 100 or "_" in title[:6]:
                track_no_tag = int(m_num.group(1)) if not tags.get("track_no") else int(tags.get("track_no") or 0)
                title = m_num.group(2).strip()
    artist = _decide_artist(parsed["artist"], tags.get("artist", ""), e["path"]) or parsed["artist"]
    if not artist:
        pn = _parent_name(e["parent_path"])
        artist = pn if pn and not _is_generic(pn) else UNKNOWN_ARTIST
    album = (tags.get("album") or "").strip() or parsed["album"] or SINGLE_ALBUM
    track_no = int(tags.get("track_no") or 0) or int(parsed.get("track_no") or 0)
    tid = f"{provider}_{e['fid']}"
    row = {
        "id": tid, "provider": provider, "fid": e["fid"], "name": e["name"], "path": e["path"],
        "parent_path": e["parent_path"], "parent_fid": e["parent_fid"], "ext": ext,
        "size": int(e.get("size") or 0), "mtime": int(e.get("mtime") or 0),
        "title": title, "artist": artist, "album": album,
        "artist_id": artist_id_for(artist), "album_id": album_id_for(artist, album),
        "track_no": track_no, "disc_no": int(tags.get("disc_no") or 0),
        "year": int(tags.get("year") or 0), "genre": tags.get("genre") or "",
        "duration": float(tags.get("duration") or 0), "bitrate": int(tags.get("bitrate") or 0),
        "sample_rate": int(tags.get("sample_rate") or 0), "suffix": ext.lstrip("."),
        "content_type": CONTENT_TYPES.get(ext, "application/octet-stream"),
        "tag_status": (("ok" if tags.get("title") else "partial") if tags.get("title") or tags.get("artist")
                       or tags.get("album") else "filename"),
        "importer_known": _match_importer(e["path"], importer_paths, importer_names),
    }
    cov = tags.get("cover_bytes") or b""
    if cov:
        fp = _save_cover(tid, cov)
        if fp:
            row.update({"cover_path": fp, "cover_id": tid, "netease_cover_done": 1})
    return row


ROW_COLS = ["id", "provider", "fid", "name", "path", "parent_path", "parent_fid", "ext", "size", "mtime",
            "title", "artist", "album", "artist_id", "album_id", "track_no", "disc_no", "year", "genre",
            "duration", "bitrate", "sample_rate", "suffix", "content_type", "cover_path", "cover_id",
            "tag_status", "importer_known", "netease_cover_done"]


def _provider_roots(cfg: dict, p: str) -> list[str]:
    roots = (cfg.get("scan", {}).get("roots", {}) or {}).get(p) or []
    return [r if r.startswith("/") else "/" + r for r in roots if r]


def _root_of(path: str, roots: list[str]) -> str | None:
    for r in roots:
        if r == "/" or path == r or path.startswith(r.rstrip("/") + "/"):
            return r
    return None


def _existing(con, provider: str) -> dict:
    # 注意：转成 dict，后面 o.get("gone") / 取新列时才不会报 sqlite3.Row 无 .get 的错
    return {r["id"]: dict(r) for r in con.execute("SELECT * FROM tracks WHERE provider=?", (provider,))}


def sync_active_provider_visibility(active: str | None = None) -> dict:
    """单网盘模式可见性同步：只展出「当前激活网盘」的音乐。

    规则（以 missing 作统一可见性开关）：
      - 激活网盘 p：missing=0, gone=0（它之前被隐藏的曲目恢复展出）
      - 其他网盘（以及 active 为空=未登录时全部）：missing=1, gone=0（标记为"仅隐藏"，不是文件没了）
    这样切换网盘瞬间生效，且换回来时不需要重新扫描即可恢复。
    """
    cfg = config.load_config()
    if active is None:
        active = config.active_provider(cfg)
    con = _conn()
    try:
        if active:
            con.execute("UPDATE tracks SET missing=0, gone=0 WHERE provider=? AND gone=0", (active,))
            con.execute("UPDATE tracks SET missing=1, gone=0 WHERE provider!=? AND gone=0", (active,))
        else:
            con.execute("UPDATE tracks SET missing=1, gone=0 WHERE gone=0")
        con.commit()
        rows = con.execute("SELECT provider, SUM(CASE WHEN missing=0 THEN 1 ELSE 0 END) visible, COUNT(*) total FROM tracks GROUP BY provider").fetchall()
        return {"ok": True, "active": active, "visible": {r[0]: int(r[1] or 0) for r in rows},
                "total": {r[0]: int(r[2] or 0) for r in rows}}
    finally:
        con.close()


def scan_all(trigger: str = "manual", progress_cb=None, only_providers: list[str] | None = None) -> dict:
    global _RUNNING, _RESCAN_PENDING
    with _STATUS_LOCK:
        if _RUNNING:
            _RESCAN_PENDING = True
            return {"ok": False, "error": "扫描正在进行中", "already_running": True}
        _RUNNING = True
    _STOP_EVENT.clear()
    started = time.time()
    cfg = config.load_config()
    formats = _formats()
    scan_cfg = cfg["scan"]
    read_tags = bool(scan_cfg.get("read_tags", True))
    max_bytes = int(scan_cfg.get("max_tag_bytes", 524288))
    try:
        workers = max(2, min(8, int(scan_cfg.get("concurrency", 6))))
    except Exception:
        workers = 4
    stats = {"total_files": 0, "added": 0, "updated": 0, "removed": 0, "skipped": 0}
    errors: list[str] = []
    importer_paths, importer_names = _load_importer_known()
    _STATUS.clear()
    _STATUS.update({"running": True, "trigger": trigger, "provider": "", "current_dir": "", "found": 0,
                     "added": 0, "updated": 0, "skipped": 0, "removed": 0,
                     "started_at": started, "finished_at": None, "error": "", "errors": errors})
    _set_status()
    try:
        db.init_db()
        # 单网盘模式：只扫描「当前激活的网盘」（providers.active）；未激活任何网盘则不扫描。
        # 调用方显式传 only_providers 且 == 激活网盘时才使用它（不再允许同时扫两个网盘）。
        active = config.active_provider(cfg)
        if only_providers:
            wanted = [p for p in only_providers if p == active] if active else []
            if active and wanted:
                providers = wanted
            elif active:
                providers = [active]
            else:
                providers = []
        else:
            providers = [active] if active else []
        if not providers:
            errors.append("当前没有已激活（已登录）的网盘：请先到「网盘账号」页扫码登录并启用一个网盘")
            result = {"ok": False, "error": errors[-1], **stats, "duration_sec": round(time.time() - started, 1),
                      "errors": errors, "stopped": False}
            _set_status(running=False, finished_at=_now(), last_result=result, provider="", current_dir="",
                        error=errors[-1])
            return result
        for p in providers:
            if _STOP_EVENT.is_set():
                break
            roots = _provider_roots(cfg, p)
            if not roots:
                errors.append(f"{p}: 未配置扫描目录，请到设置页填写扫描目录")
                continue
            _set_status(provider=p, current_dir="")
            try:
                prov = get_provider(p)
            except Exception as e:
                errors.append(f"{p}: 获取网盘客户端失败: {e}")
                continue
            ok_roots: set[str] = set()
            all_files: list[dict] = []
            failed_dirs: set[str] = set()
            for root in roots:
                if _STOP_EVENT.is_set():
                    break
                _set_status(current_dir=root)
                try:
                    fl = _walk_root(prov, root, failed_dirs=failed_dirs)
                    ok_roots.add(root)
                    all_files.extend(fl)
                    _set_status(found=stats["total_files"] + len(all_files))
                except Exception as e:
                    msg = f"{p} {root}: {e}"
                    log.warning("扫描根目录失败 %s", msg)
                    errors.append(msg)
                    _err(msg)
                    _set_status(error=msg)
            if _STOP_EVENT.is_set():
                break
            try:
                stats["total_files"] += len(all_files)
                _set_status(found=stats["total_files"])
                con = _conn()
                try:
                    old = _existing(con, p)
                    need_tags: list[tuple[dict, dict | None]] = []
                    seen_ids: set[str] = set()
                    def note(kind):
                        stats[kind] += 1
                        if (stats["added"] + stats["updated"] + stats["skipped"]) % 10 == 0:
                            _set_status(added=stats["added"], updated=stats["updated"], skipped=stats["skipped"],
                                        found=stats["total_files"])
                    for e in all_files:
                        tid = f"{p}_{e['fid']}"
                        seen_ids.add(tid)
                        ext = os.path.splitext(e["name"])[1].lower()
                        if ext not in formats:
                            continue
                        o = old.get(tid)
                        if (o and o["size"] == int(e.get("size") or 0)
                                and (not o["mtime"] or not e.get("mtime") or o["mtime"] == int(e["mtime"]))
                                and o["tag_status"] and o["ext"] == ext):
                            con.execute("UPDATE tracks SET path=?,parent_path=?,parent_fid=?,name=?,ext=?,mtime=?,missing=0,gone=0 WHERE id=?",
                                        (e["path"], e["parent_path"], e["parent_fid"], e["name"], ext, int(e["mtime"] or 0), tid))
                            note("skipped")
                            continue
                        if read_tags:
                            need_tags.append((e, o))
                        else:
                            _upsert(con, _build_row(p, e, {}, importer_paths, importer_names), o, note)
                    if need_tags:
                        from concurrent.futures import as_completed
                        def work(item):
                            e, _o = item
                            return e, _parse_tag_chunk(e, prov, max_bytes)
                        with ThreadPoolExecutor(max_workers=workers) as ex:
                            futs = [ex.submit(work, item) for item in need_tags]
                            for i, fut in enumerate(as_completed(futs)):
                                if _STOP_EVENT.is_set():
                                    for f2 in futs:
                                        f2.cancel()
                                    break
                                try:
                                    e, tags = fut.result()
                                except Exception:
                                    continue
                                row = _build_row(p, e, tags, importer_paths, importer_names)
                                # 每首独立短事务提交，避免长时间占用写锁阻塞 enrich/查询
                                con.commit()
                                _upsert(con, row, old.get(f"{p}_{e['fid']}"), note)
                                con.commit()
                                if i % 5 == 0:
                                    _set_status(added=stats["added"], updated=stats["updated"], skipped=stats["skipped"],
                                                current_dir=e["parent_path"])
                        # 被停止打断时把未完成曲目按文件名直接入库，保证扫描结果完整
                        done_tids = set()
                        for row in con.execute("SELECT id FROM tracks WHERE provider=?", (p,)).fetchall():
                            done_tids.add(row[0])
                        for e, _o in need_tags:
                            tid = f"{p}_{e['fid']}"
                            if tid not in done_tids:
                                _upsert(con, _build_row(p, e, {}, importer_paths, importer_names), old.get(tid), note)
                        con.commit()
                    # 对账 missing（有目录拉取失败时，该目录子树下的旧曲目一律不标 missing，防止限流误判）
                    def _under_failed_dir(path: str) -> bool:
                        for fd in failed_dirs:
                            if fd == "/" or path == fd or path.startswith(fd.rstrip("/") + "/"):
                                return True
                        return False

                    for tid, o in old.items():
                        if tid in seen_ids or o.get("gone"):
                            continue
                        if _under_failed_dir(o["path"]):
                            continue
                        r = _root_of(o["path"], roots)
                        if r is None or r in ok_roots:
                            # 文件确实不在网盘/配置的扫描目录了：标 gone 并隐藏
                            con.execute("UPDATE tracks SET missing=1, gone=1 WHERE id=?", (tid,))
                            stats["removed"] += 1
                    con.commit()
                    # 若扫描未完整（有目录失败），有删除也保守恢复之前被标 missing/gone 但本次失败的目录下的曲目
                    if failed_dirs:
                        for tid, o in old.items():
                            if o.get("missing") and o.get("gone", 1) and _under_failed_dir(o["path"]):
                                con.execute("UPDATE tracks SET missing=0, gone=0 WHERE id=?", (tid,))
                        con.commit()
                finally:
                    con.close()
            except Exception as e:
                msg = f"{p}: 入库失败: {e}"
                log.error(msg, exc_info=True)
                errors.append(msg)
                _set_status(error=msg)
            _set_status(added=stats["added"], updated=stats["updated"], skipped=stats["skipped"], removed=stats["removed"])
        result = {"ok": True, **stats, "duration_sec": round(time.time() - started, 1), "errors": errors,
                  "stopped": _STOP_EVENT.is_set()}
        _set_status(running=False, finished_at=_now(), last_result=result, provider="", current_dir="")
        if stats["added"] or stats["updated"]:
            try:
                from .enrich import wake_enrich_worker
                wake_enrich_worker()
            except Exception:
                pass
        return result
    except Exception as e:
        msg = f"扫描异常: {e}"
        log.error(msg, exc_info=True)
        errors.append(msg)
        _set_status(running=False, finished_at=_now(), error=msg)
        return {"ok": False, **stats, "duration_sec": round(time.time() - started, 1), "errors": errors}
    finally:
        with _STATUS_LOCK:
            _RUNNING = False
            pending = _RESCAN_PENDING
            _RESCAN_PENDING = False
        if pending:
            threading.Thread(target=scan_all, kwargs={"trigger": "rescan_after_import"}, name="library-rescan", daemon=True).start()


def _upsert(con, row: dict, old, note):
    tid = row["id"]
    if old:
        keep = {k: old[k] for k in ("cover_path", "cover_id", "netease_cover_done", "netease_id", "enriched",
                                    "enrich_tries", "lyrics", "lyrics_checked", "starred", "rating", "play_count",
                                    "last_played", "added_at")}
        if old["title"] != row["title"] or old["artist"] != row["artist"] or old["album"] != row["album"]:
            # 元数据变化：清空网易云补全结果，让 enrich 重做
            for k in ("enriched", "enrich_tries", "netease_id"):
                keep[k] = 0 if k != "netease_id" else ""
            if not old["netease_cover_done"]:
                keep["cover_id"] = ""
        else:
            if not keep["cover_id"]:
                keep["cover_id"] = row["cover_id"]
        row = {**row, **keep, "missing": 0, "gone": 0}
        con.execute("UPDATE tracks SET " + ", ".join(f"{k}=?" for k in row) + " WHERE id=?",
                    list(row.values()) + [tid])
        note("updated")
    else:
        row["added_at"] = _now()
        con.execute("INSERT OR REPLACE INTO tracks(" + ", ".join(row) + ") VALUES(" + ",".join("?" * len(row)) + ")",
                    list(row.values()))
        note("added")


# ---------------------------------------------------------------- 查询与浏览
def query_tracks(q: str = "", artist: str = "", album: str = "", folder: str = "", provider: str = "",
                 fmt: str = "", page: int = 1, page_size: int = 100, sort: str = "added",
                 con=None) -> dict:
    formats = _formats()
    where = ["missing=0", f"ext IN ({','.join('?' * len(formats))})"]
    args: list = list(formats)
    if q:
        where.append("(title LIKE ? OR artist LIKE ? OR album LIKE ?)")
        args += [f"%{q}%"] * 3
    for col, val in (("artist", artist), ("album", album), ("provider", provider), ("ext", fmt)):
        if val:
            where.append(f"{col}=?")
            args.append(val if val.startswith(".") or col != "ext" else "." + val)
    if folder:
        where.append("(path=? OR path LIKE ?)")
        args += [folder, folder.rstrip("/") + "/%"]
    orders = {"added": "added_at DESC", "title": "title", "artist": "artist, album, track_no, title",
              "album": "album, track_no, title"}
    order = orders.get(sort, orders["added"])
    own = con is None
    if own:
        con = _conn()
    try:
        total = con.execute(f"SELECT COUNT(*) FROM tracks WHERE {' AND '.join(where)}", args).fetchone()[0]
        items = [dict(r) for r in con.execute(
            f"SELECT * FROM tracks WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ? OFFSET ?",
            args + [int(page_size), (max(1, int(page)) - 1) * int(page_size)])]
        for it in items:
            it.pop("lyrics", None)
    finally:
        if own:
            con.close()
    return {"items": items, "total": total}


def _in_roots(path: str, cfg: dict, provider: str | None) -> bool:
    roots_cfg = cfg["scan"].get("roots", {}) or {}
    provs = [provider] if provider else list(roots_cfg)
    for p in provs:
        for r in roots_cfg.get(p) or []:
            r = r if r.startswith("/") else "/" + r
            if r == "/" or path == r or path.startswith(r.rstrip("/") + "/"):
                if provider or (p, path):
                    return True
    return False


def browse_dir(parent_path: str = "", provider: str = "") -> list[dict]:
    cfg = config.load_config()
    formats = _formats()
    con = _conn()
    try:
        sql = f"SELECT id, provider, title, artist, album, album_id, artist_id, parent_path, path, cover_id, " \
              f"cover_path, duration, suffix, ext, size, bitrate FROM tracks WHERE missing=0 " \
              f"AND ext IN ({','.join('?' * len(formats))})"
        args = list(formats)
        if provider:
            sql += " AND provider=?"
            args.append(provider)
        rows = [dict(r) for r in con.execute(sql, args)]
    finally:
        con.close()
    base = (parent_path or "").rstrip("/") if parent_path != "/" else "/"
    if parent_path == "":
        base = ""
    # 顶层：按网盘 root 聚合
    if not parent_path:
        tops: dict[str, dict] = {}
        for r in rows:
            roots = _provider_roots(cfg, r["provider"])
            root = _root_of(r["path"], roots)
            if root is None:
                continue
            t = tops.setdefault((r["provider"], root), {"kind": "dir", "name": os.path.basename(root.rstrip("/")) or root,
                                                        "path": root, "provider": r["provider"], "track_count": 0,
                                                        "id": dir_id(r["provider"], root), "cover_art": ""})
            t["track_count"] += 1
            if not t["cover_art"]:
                t["cover_art"] = r["cover_id"] or r["id"]
        return sorted(tops.values(), key=lambda d: (d["provider"], d["path"]))

    dirs: dict[str, dict] = {}
    files: list[dict] = []
    for r in rows:
        dp = r["parent_path"] if r["parent_path"] != "/" else "/"
        if dp == base or dp == base + "/":
            if provider or True:
                item = dict(r)
                item["kind"] = "track"
                files.append(item)
            continue
        if not dp.startswith(base.rstrip("/") + "/"):
            continue
        rest = dp[len(base.rstrip("/")) + 1:]
        if not rest:
            continue
        seg = rest.split("/", 1)[0]
        child = base.rstrip("/") + "/" + seg
        d = dirs.setdefault(child, {"kind": "dir", "name": seg, "path": child, "provider": r["provider"],
                                    "id": dir_id(r["provider"], child), "track_count": 0, "cover_art": ""})
        d["track_count"] += 1
        if not d["cover_art"]:
            d["cover_art"] = r["cover_id"] or r["id"]
    return sorted(dirs.values(), key=lambda d: d["name"]) + sorted(files, key=lambda f: (f.get("track_no") or 0, f["title"]))
