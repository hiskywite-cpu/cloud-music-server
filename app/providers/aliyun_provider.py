"""阿里云盘 Provider：官方开放平台 Token 管理、目录列表、下载直链、Range 读取、扫码登录。"""
from __future__ import annotations

import datetime
import json
import logging
import threading
import time
import urllib.parse
import urllib.error
import urllib.request
from pathlib import Path

from ..config import ROOT_DIR, load_config
from .base import DEFAULT_UA, RangeReaderMixin, syncsafe_int

logger = logging.getLogger("cloud-music.providers.aliyun")

OP_BASE = "https://api.oplist.org"

_ALIYUN_SESSIONS: dict[str, object] = {}
_QR_SESS_LOCK = threading.Lock()


def _importer_classes():
    # 搜歌导入引擎已并入本项目 app/importer（不再依赖外部 music-importer 目录）
    from ..importer.aliyun import AliyunClient
    return AliyunClient


def _parse_iso_ts(s: str) -> int:
    if not s or not isinstance(s, str):
        return 0
    try:
        s2 = s.replace("Z", "+00:00")
        return int(datetime.datetime.fromisoformat(s2).timestamp())
    except Exception:
        return 0


def _token_file_path() -> Path:
    cfg = load_config()
    p = cfg["providers"]["aliyun"].get("token_file") or "data/secrets/aliyun_token.json"
    fp = Path(p)
    return fp if fp.is_absolute() else ROOT_DIR / fp


def _read_token_file() -> dict:
    try:
        fp = _token_file_path()
        if fp.exists():
            return json.loads(fp.read_text(encoding="utf-8")) or {}
    except Exception:
        pass
    return {}


class AliyunProvider(RangeReaderMixin):
    name = "aliyun"
    label = "阿里云盘"

    _singleton: "AliyunProvider | None" = None
    _singleton_lock = threading.Lock()

    def __init__(self) -> None:
        self._client = None
        self._api_lock = threading.RLock()
        self._dir_cache: dict[str, tuple[float, list[dict]]] = {}
        self._init_range_cache()

    @classmethod
    def get(cls) -> "AliyunProvider":
        with cls._singleton_lock:
            if cls._singleton is None:
                cls._singleton = cls()
            return cls._singleton

    def invalidate(self) -> None:
        with self._api_lock:
            self._client = None
            self._dir_cache.clear()
        self.invalidate_url_cache()

    def invalidate_dir_cache(self) -> None:
        with self._api_lock:
            self._dir_cache.clear()

    def _ensure_client(self):
        """在锁内构造/复用 AliyunClient。refresh_token 每次轮换，始终以 token_file 最新内容为准。"""
        AliyunClient = _importer_classes()
        cfg = load_config()["providers"]["aliyun"]
        dtype = cfg.get("drive_type") or "resource"
        fp = _token_file_path()
        tok = _read_token_file()
        rt = (tok.get("refresh_token") or "").strip()
        if not rt:
            raise RuntimeError("未配置阿里云盘 refresh_token，请在「网盘账号」页扫码授权或填写 Token。")
        at = (tok.get("access_token") or "").strip()

        # 检查 token 文件是否已被外部刷新/替换，若是则重建 client（避免拿旧 refresh_token 覆盖新 token）
        if self._client is not None:
            cur_file_rt = (tok.get("refresh_token") or "").strip()
            if self._client.refresh_token != cur_file_rt and self._client.access_token != at:
                # 文件里的 rt 和 client 的 rt 不同：如果 client 已经刷新过并写了文件，则 client.rt == cur_file_rt
                # 走到这说明文件被外部改了，重新加载文件的凭证
                self._client = AliyunClient(
                    rt, timeout=25.0, drive_type=dtype, access_token=at, token_file=str(fp)
                )
        if self._client is None:
            self._client = AliyunClient(
                rt, timeout=25.0, drive_type=dtype, access_token=at, token_file=str(fp)
            )
        self._client.drive_type = dtype
        if self._client.token_file != str(fp):
            self._client.token_file = str(fp)
        return self._client

    # 阿里云盘开放平台对请求频率敏感（并发 list 会返回「请求过快，请等待 N 毫秒后再请求」）。
    # 实测：API 调用严格串行 + 最小间隔 ~0.12s，143 个子目录约 35 秒扫完且不触发限流。
    _MIN_API_GAP = 0.12

    def _call_api(self, fn, *args, **kwargs):
        last_err = None
        for attempt in range(4):
            client = None
            try:
                with self._api_lock:
                    client = self._ensure_client()
                    client._ensure_token()
                    # 全局限速：两次 API 请求之间至少间隔 _MIN_API_GAP 秒
                    wait = self._MIN_API_GAP - (time.time() - getattr(self, "_last_api_at", 0.0))
                    if wait > 0:
                        time.sleep(wait)
                    self._last_api_at = time.time()
                    fn_bound = getattr(client, fn) if isinstance(fn, str) else fn.__get__(client)
                    return fn_bound(*args, **kwargs)
            except Exception as exc:
                last_err = exc
                msg = str(exc)
                import re as _re
                m = _re.search(r"等待\s*(\d+)\s*毫秒", msg)
                if m:
                    # 按服务端要求等待（上限 12s）+ 重试
                    time.sleep(min(12.0, int(m.group(1)) / 1000.0 + 0.5))
                    continue
                if "请求过快" in msg or "too many" in msg.lower():
                    time.sleep(2.0 * (attempt + 1))
                    continue
                if "AccessToken" in msg or "401" in msg:
                    with self._api_lock:
                        self._client = None
                time.sleep(0.5 * (attempt + 1))
        raise last_err or RuntimeError("阿里云盘接口调用失败")

    def test_connection(self) -> dict:
        try:
            info = self._call_api("test_connection")
            raw = info.get("raw") or {}
            nickname = info.get("nickname") or raw.get("nick_name") or "阿里云盘用户"
            # 若 nickname 是默认名，尝试取 raw user_name/nick_name
            if nickname == "阿里云盘用户":
                nickname = raw.get("nick_name") or raw.get("user_name") or nickname
            return {
                "ok": True,
                "nickname": nickname,
                "drive_id": info.get("drive_id") or self._client_drive_id(),
                "total_capacity_gb": info.get("total_capacity_gb", 0),
                "used_gb": info.get("used_gb", 0),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:200]}

    def _client_drive_id(self) -> str:
        try:
            with self._api_lock:
                if self._client:
                    return self._client.drive_id or ""
        except Exception:
            pass
        return ""

    def _list_dir_api(self, pdir_fid: str) -> list[dict]:
        return self._call_api("list_dir", pdir_fid, 100)

    def list_dir(self, fid: str = "") -> list[dict]:
        key = fid or "root"
        now = time.time()
        with self._api_lock:
            hit = self._dir_cache.get(key)
            if hit and now - hit[0] < 120:
                return [dict(x) for x in hit[1]]
        raw_items = self._list_dir_api(key)
        out: list[dict] = []
        for it in raw_items:
            f_id = it.get("fid") or it.get("file_id")
            if not f_id:
                continue
            raw = it.get("raw") or {}
            mtime = _parse_iso_ts(raw.get("updated_at") or raw.get("created_at") or "")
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
        if clean in ("", "/", "root"):
            return "root"
        parts = [p for p in clean.split("/") if p]
        cur = "root"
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

    def _get_download_url_req(self, body: dict) -> dict:
        with self._api_lock:
            client = self._ensure_client()
            client._ensure_token()
            return client._request("POST", "/adrive/v1.0/openFile/getDownloadUrl", body=body)

    def _fetch_download_url(self, fid: str) -> tuple[str, dict]:
        with self._api_lock:
            client = self._ensure_client()
            drive_id = client.drive_id
            if not drive_id:
                client._ensure_token()
                drive_id = client.drive_id
        resp = self._get_download_url_req({"drive_id": drive_id, "file_id": fid, "expire_sec": 3600})
        url = resp.get("url") or ""
        if not url:
            raise RuntimeError(f"阿里云盘未返回下载地址 (fid={fid[:8]}...)")
        return url, {"User-Agent": DEFAULT_UA}

    def download_url(self, fid: str) -> tuple[str, dict]:
        return self._get_cached_download(fid, self._fetch_download_url)

    def download_range(self, fid: str, start: int, end: int, _retry: bool = True) -> bytes:
        return self._range_bytes(fid, start, end, self._fetch_download_url)

    def get_tags_chunk(self, fid: str, size: int, max_bytes: int) -> bytes:
        size = int(size or 0)
        want = max(64 * 1024, int(max_bytes or 524288))
        if size > 0:
            want = min(want, size)
        head = self.download_range(fid, 0, want - 1)

        if head[:3] == b"ID3" and len(head) >= 10:
            tag_len = 10 + syncsafe_int(head[6:10])
            if tag_len > len(head) and tag_len <= 4 * 1024 * 1024 and (size == 0 or tag_len < size):
                try:
                    more = self.download_range(fid, 0, tag_len - 1)
                    if len(more) >= tag_len:
                        head = more
                except Exception as exc:
                    logger.debug("阿里读取完整 ID3v2 失败: %s", exc)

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
# 阿里云盘扫码登录（官方 OAuth）
# ---------------------------------------------------------------------------
def start_aliyun_qr() -> dict:
    import http.cookiejar
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    u = f"{OP_BASE}/alicloud/requests?driver_txt=alicloud_qr&server_use=true"
    req = urllib.request.Request(u, headers={"User-Agent": DEFAULT_UA, "Origin": OP_BASE, "Referer": OP_BASE + "/"})
    with opener.open(req, timeout=20) as r:
        obj = json.loads(r.read().decode("utf-8", "ignore"))
    qr_url = obj.get("text") or ""
    sid = obj.get("sid") or ""
    if not qr_url.startswith("http") or not sid:
        raise RuntimeError(f"获取阿里云盘 OAuth 二维码失败: {obj.get('message') or obj}")
    with _QR_SESS_LOCK:
        if len(_ALIYUN_SESSIONS) > 50:
            for k in list(_ALIYUN_SESSIONS.keys())[:-25]:
                _ALIYUN_SESSIONS.pop(k, None)
        _ALIYUN_SESSIONS[sid] = opener
    # qr_url 本身就是图片 URL，前端直接 <img src> 展示
    return {"sid": sid, "qr_url": qr_url}


def _exchange_code(auth_code: str, opener, sid: str = "") -> dict:
    q = urllib.parse.urlencode({"client_id": "", "client_secret": "", "server_use": "true", "grant_type": "authorization_code", "code": sid or auth_code, "sid": sid or auth_code})
    cb_url = f"{OP_BASE}/alicloud/callback?{q}"
    tok = None
    last_exc = None
    for cookie in (None, "driver_txt=alicloud_qr; server_use=true"):
        headers = {"User-Agent": DEFAULT_UA, "Origin": OP_BASE, "Referer": OP_BASE + "/"}
        if cookie:
            headers["Cookie"] = cookie
        req = urllib.request.Request(cb_url, headers=headers)
        try:
            with opener.open(req, timeout=20) as r:
                tok = json.loads(r.read().decode("utf-8", "ignore"))
            break
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "ignore")[:300]
            logger.warning("aliyun exchange HTTP %s cookie=%s body=%s", exc.code, bool(cookie), body)
            last_exc = exc
    if tok is None:
        raise last_exc
    if not tok.get("access_token") or not tok.get("refresh_token"):
        raise RuntimeError(f"阿里云盘换取令牌失败: {tok.get('message') or '返回缺少令牌'}")
    return {"access_token": tok["access_token"], "refresh_token": tok["refresh_token"]}


def poll_aliyun_qr(sid: str, timeout_seconds: int = 180) -> dict:
    with _QR_SESS_LOCK:
        opener = _ALIYUN_SESSIONS.get(sid)
    if opener is None:
        opener = urllib.request.build_opener()

    deadline = time.time() + timeout_seconds
    last_msg = "WaitLogin"
    while time.time() < deadline:
        q_u = f"https://openapi.aliyundrive.com/oauth/qrcode/{urllib.parse.quote(sid, safe='')}/status"
        try:
            req_q = urllib.request.Request(q_u, headers={"User-Agent": DEFAULT_UA})
            with urllib.request.urlopen(req_q, timeout=12) as r:
                st_obj = json.loads(r.read().decode("utf-8", "ignore"))
            q_status = st_obj.get("status") or ""
            if q_status != last_msg:
                logger.warning("aliyun QR status: %s", q_status)
            last_msg = q_status
            if q_status == "LoginSuccess":
                logger.warning("aliyun QR success keys=%s authCode_len=%s", sorted(st_obj.keys()), len(st_obj.get("authCode") or ""))
                tokens = _exchange_code(st_obj.get("authCode") or sid, opener, sid)
                fp = _token_file_path()
                fp.parent.mkdir(parents=True, exist_ok=True)
                existing = _read_token_file()
                existing.update({"access_token": tokens["access_token"], "refresh_token": tokens["refresh_token"]})
                fp.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
                AliyunProvider.get().invalidate()
                with _QR_SESS_LOCK:
                    _ALIYUN_SESSIONS.pop(sid, None)
                return {"ok": True}
            if "Expire" in q_status or q_status in ("Cancel",):
                raise RuntimeError("阿里云盘二维码已过期或被取消，请重新获取二维码")
        except RuntimeError:
            raise
        except Exception as exc:
            logger.warning("aliyun QR poll error: %s: %s", type(exc).__name__, str(exc)[:200])
            last_msg = str(exc)[:60]
        time.sleep(2)
    raise TimeoutError(f"阿里云盘扫码超时（最后状态：{last_msg}），请重新扫码")
