"""网易云音乐补全：封面、专辑名、时长、歌词。全部网络请求集中在本模块，便于 mock。"""
from __future__ import annotations

import io
import json
import logging
import os
import random
import threading
import time
import unicodedata
import urllib.parse
import urllib.request

from . import config, db
from .config import COVERS_DIR

log = logging.getLogger(__name__)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
NETEASE_HEADERS = {"User-Agent": UA, "Referer": "https://music.163.com/"}
SEARCH_URL = "https://music.163.com/api/search/get/web"
DETAIL_URL = "https://music.163.com/api/v3/song/detail"
LYRIC_URL = "https://music.163.com/api/song/lyric"

MAX_TRIES = 3
_WAKE = threading.Event()
_STOP = threading.Event()
_LOCK = threading.RLock()
_THREAD: threading.Thread | None = None
_BUSY = False


def _conn():
    return db.connect()


def norm_text(s) -> str:
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", str(s)).lower()
    return "".join(ch for ch in s if ch.isalnum())


# ---------------------------------------------------------------- HTTP
# 全局网易云请求节流锁：防止并发/无间隔请求触发 405「操作频繁」风控。
_RATE_LOCK = threading.Lock()
_LAST_REQ_AT = 0.0
MIN_REQ_GAP = float(os.environ.get("CMS_ENRICH_GAP", "1.8"))  # 秒：任何两次网易云 API 请求之间至少间隔（默认 1.8s 防风控）
RISK_CONTROL = False  # 连续风控时置 True 暂停补全
USE_KUGOU = True  # 主源开关：True 优先酷狗（可在单元测试中 patch 为 False 隔离外网）


def _http_bytes(url: str, data: bytes | None, headers: dict, timeout: float = 12.0) -> bytes:
    global _LAST_REQ_AT, RISK_CONTROL
    is_api = "music.163.com/api/" in (url or "")
    with _RATE_LOCK:
        if is_api and MIN_REQ_GAP > 0:
            wait = MIN_REQ_GAP - (time.time() - _LAST_REQ_AT)
            if wait > 0:
                time.sleep(wait)
            _LAST_REQ_AT = time.time()
        # 透传给网易云前的外部 mock 时 unit test 会 patch urlopen 或 _http_bytes，保持 urlopen 调用一致
        req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
        resp = urllib.request.urlopen(req, timeout=timeout)
        try:
            body = resp.read()
        finally:
            try:
                resp.close()
            except Exception:
                pass
        if is_api and b'"code":405' in body.replace(b" ", b""):
            RISK_CONTROL = True
        elif is_api and b'"code":200' in body:
            RISK_CONTROL = False
        return body


def _http_json(url: str, form: dict | None, headers: dict | None = None) -> dict:
    data = urllib.parse.urlencode(form).encode("utf-8") if form is not None else None
    raw = _http_bytes(url, data, headers or NETEASE_HEADERS)
    obj = json.loads(raw.decode("utf-8", "replace"))
    return obj if isinstance(obj, dict) else {}


def _download(url: str) -> bytes:
    return _http_bytes(url, None, NETEASE_HEADERS)


# ---------------------------------------------------------------- 搜索与打分
def _clean_title(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "")
    s = "".join(ch for ch in s if ch not in "()（）[]【】{}「」\"'《》 ")
    return norm_text(s)


def netease_search(title: str, artist: str) -> list[dict]:
    query = f"{title} {artist}".strip()
    if not query:
        return []
    try:
        obj = _http_json(SEARCH_URL, {"s": query, "type": 1, "limit": 5, "offset": 0})
    except Exception:
        log.warning("网易云搜索失败: %s", query, exc_info=True)
        return []
    res = obj.get("result") or {}
    songs = res.get("songs") if isinstance(res, dict) else None
    return [s for s in (songs or []) if isinstance(s, dict)]


def score_candidate(song: dict, title: str, artist: str) -> int:
    name = str(song.get("name") or "")
    artists = song.get("artists") or song.get("ar") or []
    ars = [str(a.get("name") or "") for a in artists if isinstance(a, dict)]
    nt, na, nn = _clean_title(title), norm_text(artist), _clean_title(name)
    score = 0
    if nt and nn:
        if nt == nn:
            score += 60
        elif nt in nn or nn in nt:
            score += 40
    if na:
        joined = norm_text(" ".join(ars))
        if any(na and norm_text(a) and (norm_text(a) in na or na in norm_text(a)) for a in ars) \
                or (joined and (joined in na or na in joined)):
            score += 30
    low_t, low_n = title.lower(), name.lower()
    if not any(k in low_t for k in ("live", "现场", "演唱会")) and any(k in low_n for k in ("live", "现场", "演唱会")):
        score -= 30
    if "翻唱" in name and "翻唱" not in title:
        score -= 20
    return score


def pick_song(songs: list[dict], title: str, artist: str, min_score: int = 50) -> dict | None:
    """最高分 >= min_score 且歌手必须匹配（歌手对不上的翻唱宁可不贴）。"""
    best, best_score = None, 0
    for s in songs:
        sc = score_candidate(s, title, artist)
        artist_matched = sc - score_candidate(s, title, "") >= 30
        if artist_matched and sc > best_score:
            best, best_score = s, sc
    return best if best is not None and best_score >= min_score else None


def song_detail(nid) -> dict | None:
    try:
        obj = _http_json(DETAIL_URL, {"c": json.dumps([{"id": int(nid)}])})
    except Exception:
        log.warning("网易云歌曲详情失败 id=%s", nid, exc_info=True)
        return None
    songs = obj.get("songs") or []
    return songs[0] if songs and isinstance(songs[0], dict) else None


def fetch_lyrics(nid) -> str:
    try:
        obj = _http_json(f"{LYRIC_URL}?id={int(nid)}&lv=1&kv=1&tv=-1", None)
    except Exception:
        log.warning("网易云歌词失败 id=%s", nid, exc_info=True)
        return ""
    lrc = obj.get("lrc") or {}
    return str(lrc.get("lyric") or "") if isinstance(lrc, dict) else ""


def _save_cover_rel(data: bytes, fp_hint: str = "") -> str:
    """保存封面（JPEG, <=600px），按内容哈希去重存为 cover_<md5>.jpg，返回最终文件路径或 ''。"""
    import hashlib

    os.makedirs(str(COVERS_DIR), exist_ok=True)
    try:
        from PIL import Image  # vendor 里的 Pillow
        img = Image.open(io.BytesIO(data))
        img = img.convert("RGB")
        img.thumbnail((600, 600))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=88)
        out_bytes = buf.getvalue()
    except Exception:
        out_bytes = data
    try:
        h = hashlib.md5(out_bytes).hexdigest()
        fp = os.path.join(str(COVERS_DIR), f"cover_{h}.jpg")
        if not os.path.exists(fp):
            tmp = fp + f".{os.getpid()}.tmp"
            with open(tmp, "wb") as f:
                f.write(out_bytes)
            os.replace(tmp, fp)
        return fp
    except Exception:
        log.warning("封面写盘失败 %s", fp_hint, exc_info=True)
        return ""


def _save_cover(data: bytes, fp: str) -> bool:
    """兼容旧签名：保存封面；去重后真实文件可能不同于 fp，返回是否成功。"""
    got = _save_cover_rel(data, fp)
    return bool(got)


def album_id_for(artist: str, album: str) -> str:
    import hashlib
    return "al_" + hashlib.md5(f"{artist.strip().lower()}::{album.strip().lower()}".encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- 酷狗补全（主源：无 405 风控，封面+时长+专辑+歌词一站式）
KUGOU_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
_KUGOU_GAP = 0.45
_KG_LAST = [0.0]


def _kg_get_json(url: str, referer: str = "https://www.kugou.com/") -> dict:
    now = time.time()
    wait = _KUGOU_GAP - (now - _KG_LAST[0])
    if wait > 0:
        time.sleep(wait)
    _KG_LAST[0] = time.time()
    req = urllib.request.Request(url, headers={"User-Agent": KUGOU_UA, "Referer": referer})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def kugou_search(title: str, artist: str) -> list[dict]:
    q = f"{artist} {title}".strip()
    url = "http://mobilecdn.kugou.com/api/v3/search/song?format=json&page=1&pagesize=5&keyword=" + urllib.parse.quote(q)
    d = _kg_get_json(url)
    return (d.get("data") or {}).get("info") or []


def kugou_score(song: dict, title: str, artist: str) -> int:
    name = str(song.get("songname") or song.get("songname_original") or "")
    sname = str(song.get("singername") or "")
    nt, nn = _clean_title(title), _clean_title(name)
    na, ns = norm_text(artist), norm_text(sname)
    score = 0
    if nt and nn:
        if nt == nn:
            score += 60
        elif (nt in nn or nn in nt) and min(len(nt), len(nn)) >= 2:
            score += 42
    if na and ns:
        if na == ns or na in ns or ns in na:
            score += 32
        else:
            # 多歌手拼接情况检查交集片段
            for part in artist.replace("/", " ").split():
                np = norm_text(part)
                if len(np) >= 2 and np in ns:
                    score += 18
                    break
    low_t, low_n = (title or "").lower(), name.lower()
    if not any(k in low_t for k in ("live", "现场", "翻唱")) and any(k in low_n for k in ("live", "现场", "翻唱")):
        score -= 35
    if "伴奏" in name and "伴奏" not in title:
        score -= 40
    return score


def kugou_detail(hash_val: str) -> dict:
    u = f"https://m.kugou.com/app/i/getSongInfo.php?cmd=playInfo&hash={urllib.parse.quote(hash_val)}"
    return _kg_get_json(u, "https://m.kugou.com/")


def kugou_lyrics(hash_val: str, duration_ms: int = 0) -> str:
    import base64
    lu = f"http://lyrics.kugou.com/search?ver=1&man=yes&client=pc&keyword=&duration={int(duration_ms or 0)}&hash={urllib.parse.quote(hash_val)}"
    ld = _kg_get_json(lu)
    cands = ld.get("candidates") or []
    if not cands:
        return ""
    c0 = cands[0]
    du = f"http://lyrics.kugou.com/download?ver=1&client=pc&id={c0['id']}&accesskey={c0['accesskey']}&fmt=lrc&charset=utf8"
    dd = _kg_get_json(du)
    raw = dd.get("content") or ""
    if not raw:
        return ""
    return base64.b64decode(raw).decode("utf-8", "ignore")


# ---------------------------------------------------------------- 单曲补全
def _has_cover(row) -> bool:
    p = row["cover_path"] if "cover_path" in row.keys() else ""
    return bool(p) and os.path.isfile(p)


def enrich_track(con, row, force: bool = False) -> str:
    """优先走酷狗（封面+时长+专辑+歌词），无结果再尝试网易云。返回 'ok' / 'miss' / 'skip' / 'error'。"""
    global _STOP
    tid, title, artist = row["id"], row["title"] or "", row["artist"] or ""
    if not title:
        return "skip"
    # 注意：不要用 fetch_lyrics 作局部变量名，会遮蔽同名的网易云歌词函数 fetch_lyrics(nid)！
    want_covers = True
    want_lyrics = True
    try:
        ecfg = config.load_config().get("enrich", {})
        want_covers = bool(ecfg.get("fetch_covers", True))
        want_lyrics = bool(ecfg.get("fetch_lyrics", True))
    except Exception:
        pass

    sets: dict = {}
    got_something = False

    # ---- 1. 酷狗主源 ----
    try:
        ks = kugou_search(title, artist) if USE_KUGOU else []
        best_k = None
        best_score = 0
        for s in ks:
            sc = kugou_score(s, title, artist)
            if sc > best_score:
                best_score, best_k = sc, s
        if best_k and best_score >= 52:
            got_something = True
            kname = best_k.get("album_name") or ""
            kdur = float(best_k.get("duration") or 0)
            h = best_k.get("hash") or ""
            det = {}
            if h:
                try:
                    det = kugou_detail(h) or {}
                except Exception:
                    det = {}
            img_tpl = det.get("album_img") or det.get("imgUrl") or ""
            if img_tpl and "{size}" in img_tpl:
                img_tpl = img_tpl.replace("{size}", "300")
            # 酷狗 imgUrl 若没有 http 补前缀；部分返回为 // 开头
            if img_tpl.startswith("//"):
                img_tpl = "http:" + img_tpl
            if kdur <= 0:
                try:
                    kdur = float(det.get("timeLength") or 0)
                except Exception:
                    kdur = 0
            if not row["duration"] or float(row["duration"]) < 1:
                if kdur > 0:
                    sets["duration"] = kdur
            if kname and (row["album"] or "") in ("", "单曲合集"):
                sets["album"] = kname
                sets["album_id"] = album_id_for(artist, kname)
            if img_tpl and want_covers and (force or not _has_cover(row)):
                try:
                    data = _download(img_tpl)
                    if data and len(data) > 1024:
                        fp = _save_cover_rel(data, str(COVERS_DIR / f"{tid}.jpg"))
                        if fp:
                            sets.update({"cover_path": fp, "cover_id": tid, "netease_cover_done": 1})
                except Exception:
                    log.debug("酷狗封面下载失败 %s", tid, exc_info=True)
            if want_lyrics and h:
                try:
                    lrc = kugou_lyrics(h, int((kdur or 0) * 1000))
                    if lrc and "[00:" in lrc:
                        sets["lyrics"] = lrc
                except Exception:
                    pass
            sets["lyrics_checked"] = 1
            sets["enriched"] = 1
            # 标记 netease_id 字段为 kugou:<hash> 表示已通过主源完成
            sets["netease_id"] = f"kg:{best_k.get('hash')}"
            con.execute("UPDATE tracks SET " + ", ".join(f"{k}=?" for k in sets) + " WHERE id=?",
                        list(sets.values()) + [tid])
            return "ok"
    except Exception:
        log.debug("酷狗补全异常 %s，尝试网易云兜底", tid, exc_info=True)

    # ---- 2. 网易云备源（低频）----
    try:
        songs = netease_search(title, artist)
        song = pick_song(songs, title, artist)
        if not song:
            tries = int(row["enrich_tries"] or 0) + 1
            con.execute("UPDATE tracks SET enrich_tries=?, enriched=?, lyrics_checked=1 WHERE id=?",
                        (tries, 2 if tries >= MAX_TRIES else 0, tid))
            return "miss"
        nid = int(song.get("id") or 0)
        if not nid:
            return "miss"
        sets: dict = {"netease_id": str(nid), "enriched": 1, "lyrics_checked": 1}
        detail = song_detail(nid) or song
        al = detail.get("al") or detail.get("album") or {}
        dt = detail.get("dt") or (detail.get("dt") == 0 and 0) or 0
        try:
            if dt and (not row["duration"] or float(row["duration"]) < 1):
                sets["duration"] = float(dt) / 1000.0
        except Exception:
            pass
        album_name = str(al.get("name") or "").strip()
        if album_name and (row["album"] or "") == "单曲合集":
            sets["album"] = album_name
            sets["album_id"] = album_id_for(artist, album_name)
        pic = str(al.get("picUrl") or "")
        if pic and config.load_config()["enrich"].get("fetch_covers", True) and (force or not _has_cover(row)):
            try:
                data = _download(pic + "?param=300y300")
                fp = _save_cover_rel(data, str(COVERS_DIR / f"{tid}.jpg"))
                if fp:
                    sets.update({"cover_path": fp, "cover_id": tid, "netease_cover_done": 1})
            except Exception:
                log.warning("封面下载失败 %s", tid, exc_info=True)
        if config.load_config()["enrich"].get("fetch_lyrics", True):
            try:
                lrc = fetch_lyrics(nid)
            except Exception:
                lrc = ""
            if lrc:
                sets["lyrics"] = lrc
        con.execute("UPDATE tracks SET " + ", ".join(f"{k}=?" for k in sets) + " WHERE id=?",
                    list(sets.values()) + [tid])
        return "ok"
    except Exception:
        log.warning("补全异常 %s", tid, exc_info=True)
        return "error"


def enrich_pending(limit: int = 50, force: bool = False, only_ids: list | None = None,
                   progress_cb=None) -> dict:
    global _BUSY
    with _LOCK:
        if _BUSY:
            return {"ok": False, "error": "补全正在进行中", "already_running": True}
        _BUSY = True
    stats = {"ok": 0, "miss": 0, "error": 0, "skip": 0}
    try:
        con = _conn()
        try:
            if only_ids:
                ids = list(only_ids)
                # 不重置已完成的（enriched=1），只重试缺失的
            elif force:
                con.execute("UPDATE tracks SET enriched=0, enrich_tries=0 WHERE enriched=2 AND missing=0")
            # 立即把取出的 id 对应连接释放，避免把读游标挂在未提交事务里
            rows = con.execute(
                "SELECT * FROM tracks WHERE (enriched=0 OR cover_path='' OR lyrics='') AND missing=0 AND title<>'' "
                "AND enrich_tries < 6 ORDER BY enriched ASC, enrich_tries ASC, added_at ASC LIMIT ?", (int(limit),)).fetchall()
            con.commit()
        finally:
            con.close()
        # 网络请求阶段绝不持有数据库写事务；每首歌的 UPDATE 用全新短连接立即 commit 释放
        for i, row in enumerate(rows):
            short_con = _conn()
            try:
                r = enrich_track(short_con, row, force=force)
                short_con.commit()
            finally:
                short_con.close()
            stats[r if r in stats else "error"] += 1
            if progress_cb:
                try:
                    progress_cb(i + 1, len(rows), row["id"])
                except Exception:
                    pass
            if _STOP.is_set():
                break
    finally:
        with _LOCK:
            _BUSY = False
    return {"ok": True, **stats}


def get_enrich_status() -> dict:
    try:
        con = _conn()
        try:
            pending = con.execute("SELECT COUNT(*) FROM tracks WHERE enriched=0 AND missing=0").fetchone()[0]
            enriched = con.execute("SELECT COUNT(*) FROM tracks WHERE enriched=1").fetchone()[0]
            covers = con.execute("SELECT COUNT(*) FROM tracks WHERE cover_id<>'' AND missing=0").fetchone()[0]
        finally:
            con.close()
    except Exception:
        pending = enriched = covers = 0
    return {"running": _BUSY or (_THREAD is not None and _THREAD.is_alive()),
            "busy": _BUSY, "pending": pending, "enriched": enriched, "total_covers": covers}


# ---------------------------------------------------------------- 后台 worker
def _worker():
    while not _STOP.is_set():
        try:
            cfg = config.load_config()
            if cfg["enrich"].get("netease_enabled", True):
                con = _conn()
                try:
                    pending = con.execute("SELECT COUNT(*) FROM tracks WHERE (enriched=0 OR cover_path='' OR lyrics='') AND missing=0 AND enrich_tries < 6").fetchone()[0]
                finally:
                    con.close()
                if pending:
                    # 酷狗主源可快速连续处理，每批 25 首后短暂休息 1.5s
                    enrich_pending(limit=25)
                    _WAKE.wait(1.5)
                    continue
        except Exception:
            log.warning("enrich worker 异常", exc_info=True)
        _WAKE.wait(5.0)
        _WAKE.clear()


def start_enrich_worker() -> bool:
    global _THREAD
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return False
        _STOP.clear()
        t = threading.Thread(target=_worker, name="enrich-worker", daemon=True)
        _THREAD = t
        t.start()
        return True


def wake_enrich_worker() -> None:
    _WAKE.set()
    try:
        if config.load_config()["enrich"].get("netease_enabled", True):
            start_enrich_worker()
    except Exception:
        pass


def stop_enrich_worker() -> None:
    _STOP.set()
    _WAKE.set()
