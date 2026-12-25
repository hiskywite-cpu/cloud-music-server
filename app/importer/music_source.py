"""多源音乐下载模块（纯标准库，优先无损 FLAC -> 320K MP3 -> 128K MP3）。

主力链路（已在真实网络验证，周杰伦/林俊杰/陈奕迅原唱无损均一次下载成功）：
  酷狗原生搜索（获取原版歌手 sqhash / 320hash） + 星海 lx 节点按 hash 取无损/320K 直链
备选链路：
  GDStudio music-api（NetEase 源 br=999 无损，限速防 429） + 酷我车机版 320K 接口
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .musiclib import core_title, norm_text

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

QUALITY_ORDER = ["flac", "320k", "128k", "other"]
QUALITY_RANK = {"flac": 40, "320k": 25, "128k": 10, "other": 3}

_INVALID_CHARS = re.compile(r'[\\/:*?"<>|\r\n]+')


def clean_filename_part(name: str) -> str:
    s = _INVALID_CHARS.sub(" ", (name or "").strip())
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:90] or "track"


def _http_get(
    url: str,
    headers: dict | None = None,
    timeout: float = 12.0,
    range_bytes: str | None = None,
):
    h = {"User-Agent": DEFAULT_UA, "Accept": "*/*"}
    if headers:
        h.update(headers)
    if range_bytes:
        h["Range"] = range_bytes
    req = urllib.request.Request(url, headers=h)
    return urllib.request.urlopen(req, timeout=timeout)


def _clean_url(u: str) -> str:
    return (u or "").replace("\\/", "/").strip()


# ---------------------------------------------------------------------------
# 各音源搜索适配器
# ---------------------------------------------------------------------------
def _search_kugou(artist: str, title: str, timeout: float = 10.0) -> list[dict]:
    kw = f"{artist} {title}".strip() or title
    url = (
        "http://mobilecdn.kugou.com/api/v3/search/song?format=json&keyword="
        + urllib.parse.quote(kw)
        + "&page=1&pagesize=12"
    )
    with _http_get(url, {"Referer": "https://www.kugou.com/"}, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8", "ignore"))
    infos = (data.get("data") or {}).get("info") or []
    out: list[dict] = []
    for s in infos:
        song_name = s.get("songname") or ""
        singer = s.get("singername") or ""
        duration = float(s.get("duration") or 0)
        hashes = [
            ("flac", s.get("sqhash") or "", "flac"),
            ("320k", s.get("320hash") or "", "mp3"),
            ("128k", s.get("hash") or "", "mp3"),
        ]
        for q, hsh, ext in hashes:
            if not hsh:
                continue
            out.append(
                {
                    "title": song_name,
                    "artist": singer,
                    "source": "kugou",
                    "quality": q,
                    "url": "",
                    "_hash": hsh,
                    "_song_id": str(s.get("id") or hsh),
                    "song_id": str(s.get("id") or hsh),
                    "ext": ext,
                    "size": int(s.get("filesize") or s.get("size") or 0),
                    "duration": duration,
                    "lyric_url": "",
                    "pic_url": "",
                    "_referer": "https://www.kugou.com/",
                }
            )
    return out


def _lx_resolve_kugou(hsh: str, quality: str, timeout: float = 10.0) -> str:
    u = (
        f"https://yy.kxwa.top/lx/api/?source=kg&quality={urllib.parse.quote(quality)}"
        f"&mainHash={urllib.parse.quote(hsh)}"
    )
    with _http_get(u, timeout=timeout) as r:
        obj = json.loads(r.read().decode("utf-8", "ignore"))
    url = _clean_url(obj.get("url") or "")
    if obj.get("code") != 200 or not url.startswith("http"):
        raise RuntimeError(f"lx 取链失败: {obj.get('msg') or obj.get('code')}")
    return url


def _kugou_fallback_url(hsh: str, timeout: float = 8.0) -> str:
    u = f"https://m.kugou.com/app/i/getSongInfo.php?cmd=playInfo&hash={urllib.parse.quote(hsh)}"
    with _http_get(u, {"Referer": "https://m.kugou.com/"}, timeout=timeout) as r:
        obj = json.loads(r.read().decode("utf-8", "ignore"))
    play = obj.get("play_url") or obj.get("url") or ""
    if isinstance(play, list):
        play = play[0] if play else ""
    play = _clean_url(str(play))
    if not play.startswith("http"):
        raise RuntimeError("酷狗备用取链为空")
    return play


_gd_lock = threading.Lock()
_gd_last_ts = 0.0


def _search_gdstudio(artist: str, title: str, timeout: float = 10.0) -> list[dict]:
    kw = f"{artist} {title}".strip() or title
    u = (
        "https://music-api.gdstudio.xyz/api.php?types=search&source=netease&name="
        + urllib.parse.quote(kw)
        + "&count=10"
    )
    with _http_get(u, {"Referer": "https://music.gdstudio.xyz/"}, timeout=timeout) as r:
        arr = json.loads(r.read().decode("utf-8", "ignore"))
    if not isinstance(arr, list):
        return []
    out: list[dict] = []
    for item in arr:
        if not isinstance(item, dict):
            continue
        arts = item.get("artist") or []
        artist_str = "/".join(arts) if isinstance(arts, list) else str(arts)
        out.append(
            {
                "title": item.get("name") or "",
                "artist": artist_str,
                "source": "gdstudio_netease",
                "quality": "flac",
                "url": "",
                "_gd_id": str(item.get("id") or item.get("url_id") or ""),
                "song_id": str(item.get("id") or ""),
                "ext": "flac",
                "size": 0,
                "duration": 0,
                "lyric_id": str(item.get("lyric_id") or ""),
                "pic_id": str(item.get("pic_id") or ""),
                "_referer": "https://music.gdstudio.xyz/",
            }
        )
    return out


def _gd_fetch_url(gd_id: str, br: int, timeout: float = 10.0) -> tuple[str, int, int]:
    global _gd_last_ts
    with _gd_lock:
        wait = 0.75 - (time.time() - _gd_last_ts)
        if wait > 0:
            time.sleep(wait)
        u = f"https://music-api.gdstudio.xyz/api.php?types=url&id={urllib.parse.quote(gd_id)}&source=netease&br={br}"
        last_err: Exception | None = None
        for attempt in range(2):
            try:
                with _http_get(u, {"Referer": "https://music.gdstudio.xyz/"}, timeout=timeout) as r:
                    obj = json.loads(r.read().decode("utf-8", "ignore"))
                _gd_last_ts = time.time()
                url = _clean_url(obj.get("url") or "")
                if url.startswith("http"):
                    return url, int(obj.get("br") or 0), int(obj.get("size") or 0)
                last_err = RuntimeError(f"GD url 为空(br={br})")
            except Exception as exc:
                last_err = exc
                time.sleep(1.2)
        raise RuntimeError(f"GD 取链失败: {last_err}")


def _search_kuwo_car(artist: str, title: str, timeout: float = 10.0) -> list[dict]:
    kw = f"{artist} {title}".strip() or title
    u = (
        "http://search.kuwo.cn/r.s?all="
        + urllib.parse.quote(kw)
        + "&ft=music&itemset=web_2013&client=kt&pn=0&rn=10&rformat=json&encoding=utf8"
    )
    with _http_get(u, {"Referer": "https://www.kuwo.cn/"}, timeout=timeout) as r:
        txt = r.read().decode("utf-8", "ignore")
    txt_clean = txt.replace("'", '"')
    txt_clean = re.sub(r"([{,])\s*([a-zA-Z_]\w*)\s*:", r'\1"\2":', txt_clean)
    try:
        obj = json.loads(txt_clean)
        arr = obj.get("abslist") or obj.get("musiclist") or []
    except Exception:
        arr = []
    out: list[dict] = []
    for s in arr:
        rid = str(s.get("MUSICRID") or s.get("rid") or "").replace("MUSIC_", "")
        if not rid:
            continue
        name = re.sub(r"<[^>]+>", "", s.get("SONGNAME") or s.get("name") or "")
        artist_name = re.sub(r"<[^>]+>", "", s.get("ARTIST") or s.get("artist") or "")
        out.append(
            {
                "title": name,
                "artist": artist_name,
                "source": "kuwo_car",
                "quality": "320k",
                "url": "",
                "_kw_rid": rid,
                "song_id": rid,
                "ext": "mp3",
                "size": 0,
                "duration": float(s.get("DURATION") or 0),
                "_referer": "https://www.kuwo.cn/",
            }
        )
    return out


def _kuwo_car_url(rid: str, br: str = "320kmp3", timeout: float = 10.0) -> tuple[str, str, str]:
    u = (
        f"https://mobi.kuwo.cn/mobi.s?f=web&user=0"
        f"&source=kwplayercar_ar_6.0.0.9_B_jiakong_vh.apk&type=convert_url_with_sign&br={br}&sig=0&rid={urllib.parse.quote(rid)}"
    )
    with _http_get(u, {"Referer": "https://www.kuwo.cn/"}, timeout=timeout) as r:
        obj = json.loads(r.read().decode("utf-8", "ignore"))
    data = obj.get("data") or {}
    url = _clean_url(data.get("url") or "")
    if obj.get("code") != 200 or not url.startswith("http"):
        raise RuntimeError(f"kuwo 车机取链失败 code={obj.get('code')}")
    fmt = str(data.get("format") or "mp3").lower()
    ext = "flac" if fmt == "flac" else ("aac" if fmt in ("aac", "m4a") else "mp3")
    return url, ext, str(data.get("bitrate") or 0)


# ---------------------------------------------------------------------------
# 排序与匹配打分
# ---------------------------------------------------------------------------
def _candidate_score(c: dict, artist: str, title: str) -> float:
    ct_target = core_title(title)
    ct_name = core_title(c.get("title") or "")
    n_art_target = norm_text(artist)
    n_art_cand = norm_text(c.get("artist") or "")

    sc = 0.0
    if ct_name and ct_name == ct_target:
        sc += 45.0
    elif ct_target and (ct_target in ct_name or ct_name in ct_target) and min(len(ct_name), len(ct_target)) >= 2:
        sc += 22.0
    else:
        return -1.0

    if n_art_target:
        if n_art_cand and (n_art_target in n_art_cand or n_art_cand in n_art_target):
            sc += 35.0
        else:
            sc -= 25.0

    raw_name_l = (c.get("title") or "").lower()
    raw_title_l = (title or "").lower()
    for tag in ("live", "现场", "伴奏", "instrumental", "dj", "remix", "铃声", "纯音乐", "钢琴", "翻唱", "粤语"):
        if tag in raw_name_l and tag not in raw_title_l:
            sc -= 25.0

    dur = float(c.get("duration") or 0)
    if 0 < dur < 90:
        sc -= 40.0

    q = c.get("quality") or "other"
    sc += QUALITY_RANK.get(q, 3)
    return round(sc, 1)


def _resolve_candidate_url(c: dict, timeout: float = 12.0) -> tuple[str, str, str]:
    if c.get("source") == "kugou":
        hsh = c.get("_hash") or ""
        q = c.get("quality") or "128k"
        try:
            url = _lx_resolve_kugou(hsh, q, timeout=timeout)
            ext = "flac" if q == "flac" else "mp3"
            return url, q, ext
        except Exception:
            url = _kugou_fallback_url(hsh, timeout=timeout)
            return url, "128k", "mp3"

    if c.get("source") == "gdstudio_netease":
        gid = c.get("_gd_id") or c.get("song_id") or ""
        last_exc: Exception | None = None
        for br in (999, 320, 128):
            try:
                url, real_br, _size = _gd_fetch_url(gid, br, timeout=timeout)
                if real_br >= 700:
                    q, ext = "flac", "flac"
                elif real_br >= 256:
                    q, ext = "320k", "mp3"
                else:
                    q, ext = "128k", "mp3"
                return url, q, ext
            except Exception as exc:
                last_exc = exc
                continue
        raise RuntimeError(f"GD 各码率均失败: {last_exc}")

    if c.get("source") == "kuwo_car":
        url, ext, _bitrate = _kuwo_car_url(c.get("_kw_rid") or "", "320kmp3", timeout=timeout)
        return url, "320k", ext

    if c.get("url"):
        return c["url"], c.get("quality") or "other", c.get("ext") or "mp3"
    raise RuntimeError(f"未知音源: {c.get('source')}")


def search_candidates(
    artist: str,
    title: str,
    timeout: float = 12.0,
    max_per_source: int = 8,
) -> tuple[list[dict], list[str]]:
    all_cands: list[dict] = []
    errors: list[str] = []

    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = {
            pool.submit(_search_kugou, artist, title, timeout): "kugou",
            pool.submit(_search_gdstudio, artist, title, timeout): "gdstudio",
            pool.submit(_search_kuwo_car, artist, title, timeout): "kuwo",
        }
        for fut, label in futs.items():
            try:
                all_cands.extend(fut.result(timeout=timeout + 2))
            except Exception as exc:
                errors.append(f"{label}: {str(exc)[:120]}")

    scored: list[tuple[float, int, dict]] = []
    for idx, c in enumerate(all_cands):
        sc = _candidate_score(c, artist, title)
        if sc < 15:
            continue
        scored.append((sc, -idx, c))

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    result: list[dict] = []
    seen: set[tuple] = set()
    for sc, _, c in scored:
        key = (c.get("source"), c.get("_hash") or c.get("_gd_id") or c.get("_kw_rid") or c.get("song_id"), c.get("quality"))
        if key in seen:
            continue
        seen.add(key)
        c["match_score"] = sc
        result.append(c)
        if len(result) >= max_per_source * 3:
            break
    return result, errors


# ---------------------------------------------------------------------------
# 下载与校验
# ---------------------------------------------------------------------------
def _probe_magic(url: str, referer: str, timeout: float) -> tuple[bool, str]:
    try:
        with _http_get(url, {"Referer": referer}, timeout=timeout, range_bytes="bytes=0-15") as r:
            head = r.read(16)
            if not head:
                return False, "空响应"
            low = head.lstrip().lower()
            if low.startswith(b"<") or low.startswith(b"{"):
                return False, f"返回非音频内容({head[:20]!r})"
            if head.startswith(b"fLaC"):
                return True, "flac"
            if head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
                return True, "mp3"
            return True, "unknown"
    except Exception as exc:
        return True, f"range_skip:{exc}"


def download_track(
    candidate: dict,
    dest_dir: str | Path,
    timeout: float = 35.0,
    min_bytes: int = 800_000,
    download_extras: bool = False,
) -> dict:
    candidate=dict(candidate)
    Path(dest_dir).mkdir(parents=True, exist_ok=True)
    url, actual_q, actual_ext = _resolve_candidate_url(candidate, timeout=min(timeout, 15.0))

    referer = candidate.get("_referer") or "https://www.kugou.com/"
    ok, magic_info = _probe_magic(url, referer, min(timeout, 12.0))
    if not ok:
        raise RuntimeError(f"链接校验未通过: {magic_info}")

    title_part = clean_filename_part(candidate.get("title") or "track")
    artist_part = clean_filename_part(candidate.get("artist") or "")
    base_name = f"{artist_part} - {title_part}" if artist_part else title_part
    ext = actual_ext if actual_ext in ("flac", "mp3", "ape", "wav", "m4a", "aac") else ("flac" if actual_q == "flac" else "mp3")

    final_path = Path(dest_dir) / f"{base_name}.{ext}"
    part_path = Path(dest_dir) / f"{base_name}.{ext}.part"

    req_headers = {"User-Agent": DEFAULT_UA, "Referer": referer}
    req = urllib.request.Request(url, headers=req_headers)
    total = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(part_path, "wb") as fh:
            first_chunk = resp.read(65536)
            if first_chunk.lstrip().lower().startswith(b"<") or first_chunk.lstrip().lower().startswith(b'{"'):
                raise RuntimeError(f"下载内容非音频: {first_chunk[:60]!r}")
            fh.write(first_chunk)
            total += len(first_chunk)
            while True:
                buf = resp.read(262144)
                if not buf:
                    break
                fh.write(buf)
                total += len(buf)
        threshold = max(min_bytes, 1_500_000 if ext == "flac" else 1_200_000)
        if total < threshold:
            raise RuntimeError(f"下载文件过小({total} 字节)，疑似试听片段或失效链接")
        os.replace(part_path, final_path)
    except Exception:
        try:
            if part_path.exists():
                part_path.unlink()
        except Exception:
            pass
        raise

    candidate["quality"] = actual_q
    candidate["ext"] = ext
    candidate["size"] = total
    return {"path": str(final_path), "size": total, "ext": ext, "quality": actual_q, "extras": {}}


def find_best_track(
    artist: str,
    title: str,
    dest_dir: str | None = None,
    timeout: float = 20.0,
    max_candidates: int = 6,
    min_bytes: int = 800_000,
    download_extras: bool = False,
) -> dict:
    own_tmp = dest_dir is None
    work_dir = dest_dir or tempfile.mkdtemp(prefix="music_dl_")
    Path(work_dir).mkdir(parents=True, exist_ok=True)

    cands, errors = search_candidates(artist, title, timeout=timeout)
    if not cands:
        raise RuntimeError(f"各音乐源均未搜到匹配歌曲（{artist} - {title}），源错误: {'; '.join(errors[:3])}")

    fail_notes: list[str] = []
    tried = 0
    for c in cands[:max_candidates]:
        tried += 1
        try:
            dl = download_track(c, work_dir, timeout=timeout * 2, min_bytes=min_bytes, download_extras=download_extras)
            out = dict(dl)
            out["candidate"] = c
            out["tried_count"] = tried
            out["temp_dir"] = str(work_dir)
            return out
        except Exception as exc:
            fail_notes.append(f"{c.get('source')}/{c.get('quality')}: {str(exc)[:80]}")
            continue

    raise RuntimeError(
        f"尝试了 {tried} 个候选均下载失败: " + " | ".join(fail_notes[:5])
    )


def cleanup_downloaded_file(local_path: str, extra_dir: str | None = None, keep_extras: bool = False) -> None:
    p = Path(local_path)
    try:
        if p.exists():
            p.unlink()
    except Exception:
        pass
    if extra_dir and keep_extras is False:
        try:
            d = Path(extra_dir)
            if d.name.startswith("music_dl_") and d.is_dir():
                shutil.rmtree(d, ignore_errors=True)
        except Exception:
            pass
