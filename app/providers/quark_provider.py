"""夸克网盘 Provider：目录列表、直链获取（Cookie 鉴权）、Range 读取、扫码登录。"""
from __future__ import annotations

import http.cookiejar
import json
import logging
import threading
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from ..config import ROOT_DIR, load_config
from .base import DEFAULT_UA, RangeReaderMixin, syncsafe_int

logger = logging.getLogger("cloud-music.providers.quark")

PRIMARY_BASE = "https://drive-pc.quark.cn/1/clouddrive"
FALLBACK_BASE = "https://drive.uc.cn/1/clouddrive"

# 扫码会话共享 CookieJar（start 和 poll 必须共享同一个 store）
_QUARK_SESSIONS: dict[str, "CookieStore"] = {}
_QR_SESS_LOCK = threading.Lock()


def _importer_client_cls():
    # 搜歌导入引擎已并入本项目 app/importer（不再依赖外部 music-importer 目录）
    from ..importer.quark import QuarkClient
    return QuarkClient


def _cookie_file_path() -> Path:
    cfg = load_config()
    p = cfg["providers"]["quark"].get("cookie_file") or "data/secrets/quark_cookie.txt"
    fp = Path(p)
    return fp if fp.is_absolute() else ROOT_DIR / fp


class CookieStore:
    def __init__(self) -> None:
        self.cj = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cj))

    def cookie_header(self) -> str:
        by_name: dict[str, http.cookiejar.Cookie] = {}
        for c in self.cj:
            if not c.value:
                continue
            prev = by_name.get(c.name)
            if prev is None or "uc" in c.domain:
                by_name[c.name] = c
        return "; ".join(f"{k}={c.value}" for k, c in by_name.items())


class QuarkProvider(RangeReaderMixin):
    name = "quark"
    label = "夸克网盘"

    _singleton: "QuarkProvider | None" = None
    _singleton_lock = threading.Lock()

    def __init__(self) -> None:
        self._client = None
        self._client_cookie = ""
        self._api_lock = threading.RLock()
        self._dir_cache: dict[str, tuple[float, list[dict]]] = {}
        self._init_range_cache()

    @classmethod
    def get(cls) -> "QuarkProvider":
        with cls._singleton_lock:
            if cls._singleton is None:
                cls._singleton = cls()
            return cls._singleton

    def invalidate(self) -> None:
        with self._api_lock:
            self._client = None
            self._client_cookie = ""
            self._dir_cache.clear()
        self.invalidate_url_cache()

    def invalidate_dir_cache(self) -> None:
        with self._api_lock:
            self._dir_cache.clear()

    def _read_cookie(self) -> str:
        try:
            fp = _cookie_file_path()
            if fp.exists():
                c = fp.read_text(encoding="utf-8").strip()
                if c.lower().startswith("cookie:"):
                    c = c.split(":", 1)[1].strip()
                return c
        except Exception:
            pass
        return ""

    def _get_client(self):
        with self._api_lock:
            cookie = self._read_cookie()
            if not cookie:
                raise RuntimeError("未配置夸克 Cookie，请在「网盘账号」页扫码登录或粘贴 Cookie。")
            cls = _importer_client_cls()
            if self._client is None or self._client_cookie != cookie:
                self._client = cls(cookie, timeout=25.0)
                self._client_cookie = cookie
            return self._client

    def _call(self, fn, *args, **kwargs):
        # QuarkClient 共享 cookie jar / base_url，加锁保证多线程安全
        with self._api_lock:
            return fn(*args, **kwargs)

    def test_connection(self) -> dict:
        try:
            client = self._get_client()
            info = self._call(client.test_connection)
            return {"ok": True, "nickname": info.get("nickname") or "夸克用户", **{k: v for k, v in info.items() if k != "root_sample"}}
        except Exception as exc:
            msg = str(exc)
            return {"ok": False, "error": msg[:200]}

    def list_dir(self, fid: str = "") -> list[dict]:
        key = fid or "0"
        now = time.time()
        with self._api_lock:
            hit = self._dir_cache.get(key)
            if hit and now - hit[0] < 120:
                return [dict(x) for x in hit[1]]
        last_err: Exception | None = None
        raw_items = None
        for attempt in range(3):
            try:
                client = self._get_client()
                raw_items = self._call(client.list_dir, key, page_size=100)
                break
            except Exception as exc:
                last_err = exc
                time.sleep(0.6 * (attempt + 1))
        if raw_items is None:
            raise last_err or RuntimeError("夸克目录列表拉取失败")

        out: list[dict] = []
        for it in raw_items:
            f_id = it.get("fid")
            if not f_id:
                continue
            mtime = 0
            raw = it.get("raw") or {}
            ts = raw.get("updated_at") or raw.get("created_at") or it.get("l_updated_at") or 0
            try:
                ts = int(ts)
                if ts > 10**12:
                    ts //= 1000
                if 10**9 < ts < 10**11:
                    mtime = ts
            except Exception:
                mtime = 0
            out.append(
                {
                    "fid": str(f_id),
                    "name": it.get("file_name") or it.get("name") or "",
                    "is_dir": bool(it.get("is_dir")),
                    "size": int(it.get("size") or 0),
                    "mtime": mtime,
                }
            )
        with self._api_lock:
            self._dir_cache[key] = (now, out)
        return [dict(x) for x in out]

    def find_fid(self, path: str) -> str | None:
        clean = (path or "").strip().replace("\\", "/")
        if clean in ("", "/", "0"):
            return "0"
        parts = [p for p in clean.split("/") if p]
        cur = "0"
        for part in parts:
            found = None
            for item in self.list_dir(cur):
                if item["is_dir"] and item["name"] == part:
                    found = item["fid"]
                    break
            if found is None:
                return None
            cur = found
        return cur

    def _fetch_download_url(self, fid: str) -> tuple[str, dict]:
        def _do():
            client = self._get_client()
            payload = self._call(client._request, "POST", "/file/download", body={"fids": [fid]})
            data = payload.get("data") or []
            if not data or not data[0].get("download_url"):
                raise RuntimeError(f"夸克未返回下载直链 (fid={fid[:8]}...)")
            d = data[0]
            return d["download_url"], d.get("size")

        last_exc = None
        for attempt in range(3):
            try:
                url, _ = _do()
                # 关键：夸克 OSS 直链必须带 Cookie 和 User-Agent，否则 403 require login
                client = self._get_client()
                headers = {
                    "User-Agent": client.ua or DEFAULT_UA,
                    "Cookie": client._cookie_str() or self._read_cookie(),
                    "Referer": "https://pan.quark.cn/",
                    "Accept": "*/*",
                }
                return url, headers
            except Exception as exc:
                last_exc = exc
                time.sleep(0.8 * (attempt + 1))
        raise last_exc or RuntimeError("夸克获取下载链接失败")

    def download_url(self, fid: str) -> tuple[str, dict]:
        return self._get_cached_download(fid, self._fetch_download_url)

    def download_range(self, fid: str, start: int, end: int, _retry: bool = True) -> bytes:
        size = None
        return self._range_bytes(fid, start, end, self._fetch_download_url, size=size)

    def get_tags_chunk(self, fid: str, size: int, max_bytes: int) -> bytes:
        size = int(size or 0)
        want = max(64 * 1024, int(max_bytes or 524288))
        if size > 0:
            want = min(want, size)
        end = want - 1
        head = self.download_range(fid, 0, end)

        # MP3 若 ID3v2 tag 很大（封面常在几百 KB 后），补齐完整 ID3v2 区
        if head[:3] == b"ID3" and len(head) >= 10:
            tag_len = 10 + syncsafe_int(head[6:10])
            if tag_len > len(head) and tag_len <= 4 * 1024 * 1024 and (size == 0 or tag_len < size):
                try:
                    more = self.download_range(fid, 0, tag_len - 1)
                    if len(more) >= tag_len:
                        head = more
                except Exception as exc:
                    logger.debug("读取完整 ID3v2 扩展段失败: %s", exc)

        # MP3 没有 ID3v2 或只有少量 tag 时，再补末尾 128 字节（ID3v1）与 2KB 音频帧头辅助 mutagen 估码率
        if size and (len(head) < 3 or head[:3] != b"ID3") and size > 4096:
            try:
                tail_start = max(0, size - 128)
                tail = self.download_range(fid, tail_start, size - 1)
                if tail[:3] == b"TAG":
                    head = head + tail
            except Exception:
                pass
        return head


# ---------------------------------------------------------------------------
# 夸克扫码登录（官方 CAS 协议）
# ---------------------------------------------------------------------------
CAS_BASE = "https://uop.quark.cn/cas/ajax"


def start_quark_qr() -> dict:
    url = f"{CAS_BASE}/getTokenForQrcodeLogin?client_id=532&v=1.2&request_id={uuid.uuid4()}"
    store = CookieStore()
    req = urllib.request.Request(url, headers={"User-Agent": DEFAULT_UA, "Referer": "https://pan.quark.cn/"})
    with store.opener.open(req, timeout=15) as r:
        data = json.loads(r.read().decode("utf-8"))
    token = (data.get("data") or {}).get("members", {}).get("token")
    if not token:
        raise RuntimeError(f"获取夸克二维码 token 失败: {data.get('message') or data}")

    params = {
        "token": token,
        "client_id": "532",
        "ssb": "weblogin",
        "uc_param_str": "",
        "uc_biz_str": "S:custom|OPT:SAREA@0|OPT:IMMERSIVE@1|OPT:BACK_BTN_STYLE@0",
    }
    qr_url = f"https://su.quark.cn/4_eMHBJ?{urllib.parse.urlencode(params)}"
    with _QR_SESS_LOCK:
        # 限制缓存数量
        if len(_QUARK_SESSIONS) > 50:
            for k in list(_QUARK_SESSIONS.keys())[:-25]:
                _QUARK_SESSIONS.pop(k, None)
        _QUARK_SESSIONS[token] = store
    return {"token": token, "qr_url": qr_url}


def poll_quark_qr(token: str, timeout_seconds: int = 180) -> dict:
    with _QR_SESS_LOCK:
        store = _QUARK_SESSIONS.get(token)
    if store is None:
        raise RuntimeError("二维码会话不存在或已过期，请重新获取二维码")

    deadline = time.time() + timeout_seconds
    last_msg = "等待扫码"
    while time.time() < deadline:
        params = urllib.parse.urlencode(
            {"client_id": "532", "v": "1.2", "token": token, "request_id": str(uuid.uuid4())}
        )
        url = f"{CAS_BASE}/getServiceTicketByQrcodeToken?{params}"
        req = urllib.request.Request(url, headers={"User-Agent": DEFAULT_UA, "Referer": "https://pan.quark.cn/"})
        try:
            with store.opener.open(req, timeout=10) as r:
                raw = r.read().decode("utf-8", "ignore").strip()
            obj = json.loads(raw) if raw else {}
        except Exception as exc:
            last_msg = str(exc)[:80]
            time.sleep(2)
            continue

        service_ticket = ((obj.get("data") or {}).get("members") or {}).get("service_ticket")
        if obj.get("status") == 2000000 and service_ticket:
            acc_url = "https://pan.quark.cn/account/info?" + urllib.parse.urlencode(
                {"st": service_ticket, "lw": "scan"}
            )
            req2 = urllib.request.Request(acc_url, headers={"User-Agent": DEFAULT_UA, "Referer": "https://pan.quark.cn/"})
            with store.opener.open(req2, timeout=15) as r2:
                r2.read()
            try:
                req3 = urllib.request.Request(
                    "https://pan.quark.cn/account/info",
                    headers={"User-Agent": DEFAULT_UA, "Cookie": store.cookie_header(), "Referer": "https://pan.quark.cn/"},
                )
                with store.opener.open(req3, timeout=10) as r3:
                    r3.read(500)
            except Exception:
                pass
            ck = store.cookie_header()
            if len(ck) > 30:
                fp = _cookie_file_path()
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(ck, encoding="utf-8")
                QuarkProvider.get().invalidate()
                with _QR_SESS_LOCK:
                    _QUARK_SESSIONS.pop(token, None)
                return {"ok": True}
            raise RuntimeError(f"登录成功但未拿到有效 Cookie: {raw[:150]}")

        code = obj.get("status")
        if code == 50004003:
            raise RuntimeError("夸克二维码已过期，请重新获取二维码")
        last_msg = f"status={code} msg={obj.get('message') or '待扫码确认'}"
        time.sleep(2)
    raise TimeoutError(f"夸克扫码登录超时（最后状态：{last_msg}），请重新扫码")
