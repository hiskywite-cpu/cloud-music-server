"""从网易云分享链接/分享文案直接解析歌单曲目（纯标准库，公开歌单免登录）。"""
from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
IOS_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1"
)


def _http_get(url: str, timeout: float = 15.0, ua: str = UA) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Referer": "https://music.163.com/"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def extract_playlist_id(text: str) -> tuple[str | None, bool]:
    """从文本提取歌单 ID，返回 (playlist_id, is_short_link)。"""
    if not text:
        return None, False
    # 常见歌单链接：music.163.com/playlist?id=xxx 或 music.163.com/#/playlist?id=xxx 或 /m/playlist?id=xxx
    m = re.search(r"[?&/]id[=](\d{5,14})", text)
    if m and "playlist" in text:
        return m.group(1), False
    if re.fullmatch(r"\s*\d{6,12}\s*", text):
        return text.strip(), False
    # 短链接：http://163cn.tv/xxxx 或 https://y.music.163.com/m/playlist?...（无 id 时跟随重定向）
    m2 = re.search(r"https?://(?:163cn\.tv|y\.music\.163\.cn|music\.163\.cn)/[^\s<>\"'）)，,]+", text)
    if m2:
        short = m2.group(0)
        try:
            req = urllib.request.Request(short, headers={"User-Agent": IOS_UA})
            with urllib.request.urlopen(req, timeout=12) as r:
                final_url = r.geturl()
                html = r.read().decode("utf-8", "ignore")
            m3 = re.search(r"[?&]id=(\d{5,14})", final_url)
            if m3:
                return m3.group(1), True
            m4 = re.search(r"playlist/(\d{5,14})", final_url)
            if m4:
                return m4.group(1), True
            m5 = re.search(r'playlist\?id["\']?\s*[:=]\s*["\']?(\d{5,14})', html)
            if m5:
                return m5.group(1), True
        except Exception:
            pass
    return None, False


def _get_song_details(ids: list[str]) -> list[dict]:
    out: list[dict] = []
    for i in range(0, len(ids), 200):
        batch = ids[i : i + 200]
        body = urllib.parse.urlencode({"c": json.dumps([{"id": int(x)} for x in batch])}).encode("utf-8")
        req = urllib.request.Request(
            "https://music.163.com/api/v3/song/detail",
            data=body,
            headers={"User-Agent": UA, "Referer": "https://music.163.com/", "Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            d = json.loads(r.read().decode("utf-8", "ignore"))
        for t in d.get("songs") or []:
            ars = t.get("ar") or t.get("artists") or []
            artist_str = "/".join(a.get("name", "") for a in ars if a.get("name"))
            out.append({"artist": artist_str, "title": t.get("name") or "", "id": str(t.get("id") or "")})
    return out


def fetch_netease_playlist(playlist_id_or_text: str, max_tracks: int = 2000) -> dict:
    """拉取网易云歌单完整曲目列表（兼容私密歌单：v3 拿全量 trackIds + song/detail 换歌名）。"""
    pid, _ = extract_playlist_id(playlist_id_or_text)
    if not pid:
        raise ValueError(f"未能从输入中识别出网易云歌单链接或 ID: {playlist_id_or_text[:120]}")

    # 优先 v3 接口：即使老接口返回 20001（私密歌单），v3 也通常能拿到 trackIds 全量列表
    raw_v3 = _http_get(f"https://music.163.com/api/v3/playlist/detail?id={pid}")
    dv3 = json.loads(raw_v3.decode("utf-8", "ignore"))
    pl = dv3.get("playlist") or {}

    if not pl or dv3.get("code") != 200:
        raw_old = _http_get(f"https://music.163.com/api/playlist/detail?id={pid}")
        d_old = json.loads(raw_old.decode("utf-8", "ignore"))
        if d_old.get("code") != 200:
            raise RuntimeError(f"获取歌单失败（可能是私密歌单或已被删除）: code={d_old.get('code')}")
        pl = d_old.get("result") or d_old.get("playlist") or {}

    track_ids = [str(x.get("id")) for x in (pl.get("trackIds") or []) if x.get("id")]
    tracks = pl.get("tracks") or []

    by_id: dict[str, dict] = {}
    for t in tracks:
        ars = t.get("artists") or t.get("ar") or []
        artist_str = "/".join(a.get("name", "") for a in ars if a.get("name"))
        tid = str(t.get("id") or "")
        if tid and t.get("name"):
            by_id[tid] = {"artist": artist_str, "title": t.get("name"), "id": tid}

    if track_ids:
        # 用 trackIds 全集补齐所有歌曲详情（保持歌单原始顺序）
        missing = [tid for tid in track_ids if tid not in by_id]
        if missing:
            for d in _get_song_details(missing):
                by_id[d["id"]] = d
        ordered = [by_id[tid] for tid in track_ids if tid in by_id]
    else:
        ordered = list(by_id.values())

    items = ordered[:max_tracks]
    clean_items = [{"artist": x["artist"], "title": x["title"]} for x in items if x["title"]]
    playlist_text = "\n".join(f"{x['artist']} - {x['title']}" for x in clean_items)
    return {
        "playlist_id": pid,
        "playlist_name": pl.get("name") or "",
        "creator": ((pl.get("creator") or {}).get("nickname")) or "",
        "track_count": len(clean_items),
        "tracks": clean_items,
        "playlist_text": playlist_text,
    }
