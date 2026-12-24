"""Provider 公共工具：下载 URL 缓存、HTTP Range 下载、ID3v2 尺寸解析。"""
from __future__ import annotations

import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

logger = logging.getLogger("cloud-music.providers")

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def http_get(url: str, headers: dict | None = None, timeout: float = 15.0):
    """发起 GET 请求，自动附带 Range/UA/Cookie 跟随重定向。返回 response 对象（需调用方关闭）。"""
    hdrs = {"User-Agent": DEFAULT_UA, "Accept": "*/*", "Accept-Encoding": "identity"}
    if headers:
        for k, v in headers.items():
            if v:
                hdrs[k] = v
    req = urllib.request.Request(url, headers=hdrs, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(req, timeout=timeout)


def syncsafe_int(b: bytes) -> int:
    """ID3v2 syncsafe integer 解码（每字节只用低 7 位）。"""
    if not b or len(b) < 4:
        return 0
    return ((b[0] & 0x7F) << 21) | ((b[1] & 0x7F) << 14) | ((b[2] & 0x7F) << 7) | (b[3] & 0x7F)


class RangeReaderMixin:
    """基于 download_url(fid) -> (url, extra_headers) 实现分片/整段字节拉取与 URL 缓存。"""

    name: str = ""

    def _init_range_cache(self) -> None:
        self._url_cache: dict[str, tuple[str, dict, float]] = {}
        self._url_lock = threading.RLock()

    def invalidate_url_cache(self, fid: str | None = None) -> None:
        with self._url_lock:
            if fid is None:
                self._url_cache.clear()
            else:
                self._url_cache.pop(fid, None)

    def _url_ttl(self, url: str, default_ttl: float) -> float:
        # 优先解析 URL query 里的 Expires 参数（秒），提前 5 分钟失效
        try:
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            exp = q.get("Expires", [None])[0]
            if exp:
                remain = float(exp) - time.time()
                if remain > 60:
                    return max(60.0, remain - 300.0)
        except Exception:
            pass
        return default_ttl

    def _get_cached_download(self, fid: str, fetch_fn: Callable[[str], tuple[str, dict]], force: bool = False) -> tuple[str, dict]:
        now = time.time()
        if not force:
            with self._url_lock:
                hit = self._url_cache.get(fid)
                if hit and hit[2] > now + 15:
                    return hit[0], hit[1]
        url, headers = fetch_fn(fid)
        ttl = self._url_ttl(url, 1200.0 if self.name == "quark" else 3000.0)
        with self._url_lock:
            self._url_cache[fid] = (url, dict(headers or {}), now + ttl)
        return url, dict(headers or {})

    def _fetch_range_raw(self, url: str, extra_headers: dict, start: int, end: int, timeout: float = 15.0) -> tuple[bytes, int, dict]:
        """从上游拉 [start, end] 闭区间字节。end<0 表示开放区间（返回原始响应字节与状态码）。"""
        range_val = f"bytes={start}-" if end is None or end < 0 else f"bytes={start}-{end}"
        hdrs = dict(extra_headers or {})
        hdrs["Range"] = range_val
        hdrs.setdefault("User-Agent", DEFAULT_UA)
        req = urllib.request.Request(url, headers=hdrs, method="GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                with opener.open(req, timeout=timeout) as resp:
                    status = getattr(resp, "status", None) or resp.getcode()
                    body = resp.read()
                    return body, int(status), dict(resp.headers.items())
            except urllib.error.HTTPError as exc:
                if exc.code in (403, 401, 410, 429) or attempt == 1:
                    raise
                last_exc = exc
                time.sleep(0.6)
            except Exception as exc:
                last_exc = exc
                if attempt == 1:
                    raise
                time.sleep(0.6)
        raise last_exc or RuntimeError("下载失败")

    def _range_bytes(self, fid: str, start: int, end: int, fetch_fn, size: int | None = None) -> bytes:
        last_err: Exception | None = None
        for attempt in range(2):
            force = attempt > 0
            url, headers = self._get_cached_download(fid, fetch_fn, force=force)
            try:
                body, status, resp_headers = self._fetch_range_raw(url, headers, start, end)
                want_len = None if (end is None or end < 0) else max(0, end - start + 1)
                # 上游忽略 Range 返回 200 全量时，本地切片
                if status == 200 and (start > 0 or want_len is not None):
                    if want_len is not None:
                        return body[start : start + want_len]
                    return body[start:]
                if want_len is not None and len(body) > want_len:
                    return body[:want_len]
                return body
            except urllib.error.HTTPError as exc:
                last_err = exc
                if exc.code in (403, 401, 410, 400) and attempt == 0:
                    self.invalidate_url_cache(fid)
                    continue
                raise
            except Exception as exc:
                last_err = exc
                if attempt == 0:
                    self.invalidate_url_cache(fid)
                    continue
                raise
        raise last_err or RuntimeError("Range 下载失败")
