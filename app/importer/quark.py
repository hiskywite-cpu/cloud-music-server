"""夸克网盘 API 客户端（纯 Python 标准库实现）。"""

from __future__ import annotations

import http.cookiejar
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
PRIMARY_BASE = "https://drive-pc.quark.cn/1/clouddrive"
FALLBACK_BASE = "https://drive.uc.cn/1/clouddrive"


class QuarkError(Exception):
    """夸克接口错误。"""

    def __init__(self, message: str, code: Any = None) -> None:
        self.message = message
        self.code = code
        super().__init__(message)


def _is_dir_item(item: dict) -> bool:
    return bool(item.get("dir")) or bool(item.get("is_dir"))


def _split_path(path: str) -> list[str]:
    return [p for p in (path or "").replace("\\", "/").split("/") if p]


class QuarkClient:
    def __init__(self, cookie: str, timeout: float = 20.0) -> None:
        raw_cookie = (cookie or "").strip()
        if raw_cookie.lower().startswith("cookie:"):
            raw_cookie = raw_cookie.split(":", 1)[1].strip()
        self.cookie = raw_cookie
        self.timeout = timeout
        self.ua = DEFAULT_UA
        self.base_url = PRIMARY_BASE
        self.cookie_jar = http.cookiejar.CookieJar()
        self._load_cookie_string(raw_cookie)
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookie_jar)
        )

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    def _load_cookie_string(self, cookie_str: str) -> None:
        if not cookie_str:
            return
        for domain in (".quark.cn", ".uc.cn"):
            for part in cookie_str.split(";"):
                part = part.strip()
                if not part or "=" not in part:
                    continue
                name, value = part.split("=", 1)
                name = name.strip()
                if not name:
                    continue
                cookie = http.cookiejar.Cookie(
                    version=0,
                    name=name,
                    value=value.strip(),
                    port=None,
                    port_specified=False,
                    domain=domain,
                    domain_specified=True,
                    domain_initial_dot=True,
                    path="/",
                    path_specified=True,
                    secure=False,
                    expires=None,
                    discard=True,
                    comment=None,
                    comment_url=None,
                    rest={},
                    rfc2109=False,
                )
                self.cookie_jar.set_cookie(cookie)

    def _build_url(
        self,
        endpoint: str,
        params: dict | None = None,
        base_url: str | None = None,
    ) -> str:
        base = (base_url or self.base_url).rstrip("/")
        ep = endpoint.lstrip("/")
        query_params = dict(params) if params else {}
        query_params.setdefault("pr", "ucpro")
        query_params.setdefault("fr", "pc")
        query = urllib.parse.urlencode(query_params)
        return f"{base}/{ep}?{query}" if query else f"{base}/{ep}"

    def _cookie_str(self) -> str:
        return '; '.join(f'{c.name}={c.value}' for c in self.cookie_jar)

    def _open(self, req: urllib.request.Request):
        return self.opener.open(req, timeout=self.timeout)

    def _request_once(
        self,
        method: str,
        endpoint: str,
        params: dict | None,
        body: dict | None,
        base_url: str,
    ) -> dict:
        url = self._build_url(endpoint, params=params, base_url=base_url)
        headers = {
            "User-Agent": self.ua,
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://pan.quark.cn/",
        }
        data_bytes = None
        if body is not None:
            data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json;charset=UTF-8"
        req = urllib.request.Request(
            url, data=data_bytes, headers=headers, method=method.upper()
        )
        try:
            with self._open(req) as resp:
                status = getattr(resp, "status", None) or resp.getcode()
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            try:
                err_raw = exc.read()
            except Exception:
                err_raw = b""
            err_text = err_raw.decode("utf-8", errors="replace")[:500]
            err_code: Any = exc.code
            try:
                err_json = json.loads(err_raw.decode("utf-8", errors="replace"))
                if isinstance(err_json, dict):
                    err_code = err_json.get("code", exc.code)
                    err_msg = err_json.get("message") or err_json.get("msg") or err_text
                else:
                    err_msg = err_text
            except Exception:
                err_msg = err_text or str(exc)
            raise QuarkError(
                f"夸克请求失败 HTTP {exc.code} ({method} {endpoint}): {err_msg}",
                code=err_code,
            ) from exc
        except urllib.error.URLError as exc:
            raise QuarkError(
                f"夸克网络请求异常 ({method} {endpoint}): {exc.reason}"
            ) from exc

        text = raw.decode("utf-8", errors="replace") if raw else ""
        if not status or not (200 <= int(status) < 300):
            raise QuarkError(
                f"夸克请求 HTTP 状态异常: {status} ({method} {endpoint})"
            )
        try:
            payload = json.loads(text) if text else {}
        except ValueError as exc:
            raise QuarkError(
                f"夸克返回非 JSON 响应 ({method} {endpoint})"
            ) from exc
        if not isinstance(payload, dict):
            raise QuarkError(f"夸克返回格式异常 ({method} {endpoint})")
        code = payload.get("code", 0)
        if code != 0:
            msg = payload.get("message") or payload.get("msg") or f"业务错误 code={code}"
            raise QuarkError(
                f"夸克接口错误 ({method} {endpoint}): {msg}", code=code
            )
        return payload

    def _request(
        self,
        method: str,
        endpoint: str,
        params: dict | None = None,
        body: dict | None = None,
    ) -> dict:
        try:
            return self._request_once(
                method, endpoint, params, body, self.base_url
            )
        except QuarkError as exc:
            msg = str(exc)
            msg_l = msg.lower()
            need_fallback = (
                exc.code in (401, 403, 31001, 40001, 41004, 41006)
                or "http 401" in msg_l
                or "http 403" in msg_l
                or "风控" in msg
            )
            fallback = (
                FALLBACK_BASE if self.base_url == PRIMARY_BASE else PRIMARY_BASE
            )
            if need_fallback and fallback != self.base_url:
                result = self._request_once(
                    method, endpoint, params, body, fallback
                )
                self.base_url = fallback
                return result
            raise

    def _list_page(
        self, endpoint: str, params: dict, page: int, page_size: int
    ) -> tuple[list[dict], int | None, dict]:
        p = dict(params)
        p.update({"_page": page, "_size": page_size, "_fetch_total": 1})
        payload = self._request("GET", endpoint, params=p)
        data = payload.get("data") or {}
        if isinstance(data, list):
            return data, None, payload
        items = data.get("list") or []
        meta = data.get("metadata") or payload.get("metadata") or {}
        total = meta.get("_total")
        try:
            total = int(total) if total is not None else None
        except (TypeError, ValueError):
            total = None
        return list(items), total, data

    # ------------------------------------------------------------------
    # 公开接口
    # ------------------------------------------------------------------
    def test_connection(self) -> dict:
        # 用网盘接口直接验证登录态和 Cookie 权限
        items = self.list_dir("0", page_size=10)
        nickname = ""
        try:
            req = urllib.request.Request(
                "https://pan.quark.cn/account/info",
                headers={"User-Agent": self.ua, "Cookie": self._cookie_str(), "Referer": "https://pan.quark.cn/"},
            )
            with self._open(req) as resp:
                info = json.loads(resp.read().decode("utf-8", "ignore"))
            nickname = ((info.get("data") or {}).get("nickname")) or ""
        except Exception:
            pass
        return {"nickname": nickname, "root_item_count": len(items), "root_sample": [x.get("file_name") for x in items[:5]]}

    def list_dir(self, pdir_fid: str = "0", page_size: int = 100) -> list[dict]:
        result: list[dict] = []
        page = 1
        base_params = {
            "pdir_fid": pdir_fid,
            "_sort": "file_type:asc,updated_at:desc",
        }
        while True:
            raw_items, total, _ = self._list_page(
                "/file/sort", base_params, page, page_size
            )
            for item in raw_items:
                fname = item.get("file_name") or item.get("name") or ""
                result.append(
                    {
                        "fid": item.get("fid"),
                        "file_name": fname,
                        "name": fname,
                        "is_dir": bool(item.get("dir")),
                        "size": item.get("size", 0),
                        "file_type": item.get("file_type"),
                        "obj_category": item.get("obj_category"),
                        "format_type": item.get("format_type"),
                        "raw": item,
                    }
                )
            if not raw_items:
                break
            if total is not None and page * page_size >= total:
                break
            if total is None and len(raw_items) < page_size:
                break
            page += 1
        return result

    def find_dir(self, path: str) -> str | None:
        parts = _split_path(path)
        current = "0"
        for part in parts:
            found = None
            for item in self.list_dir(current):
                if item["is_dir"] and item["file_name"] == part:
                    found = item["fid"]
                    break
            if found is None:
                return None
            current = found
        return current

    def ensure_dir(self, path: str) -> str:
        parts = _split_path(path)
        current = "0"
        for part in parts:
            found = None
            for item in self.list_dir(current):
                if item["is_dir"] and item["file_name"] == part:
                    found = item["fid"]
                    break
            if found is None:
                body = {
                    "pdir_fid": current,
                    "file_name": part,
                    "dir_path": "",
                    "dir_init_lock": False,
                }
                last_err: QuarkError | None = None
                try:
                    payload = self._request("POST", "/file", body=body)
                    data = payload.get("data") or {}
                    found = data.get("fid") or (data.get("dir") or {}).get("fid")
                except QuarkError as exc:
                    last_err = exc
                    found = None
                if not found:
                    # 缓存延迟或并发创建时，重新查询一次目录
                    for item in self.list_dir(current):
                        if item["is_dir"] and item["file_name"] == part:
                            found = item["fid"]
                            break
                if not found:
                    if last_err is not None:
                        raise last_err
                    raise QuarkError(f"创建夸克目录失败: {part}")
            current = found
        return current

    def walk_files(self, root_fid: str, max_depth: int = 4) -> list[dict]:
        results: list[dict] = []

        def _walk(
            dir_fid: str, prefix: str, dir_name: str, depth: int
        ) -> None:
            for item in self.list_dir(dir_fid):
                name = item["file_name"]
                rel = f"{prefix}/{name}" if prefix else name
                if item["is_dir"]:
                    if depth < max_depth:
                        _walk(item["fid"], rel, name, depth + 1)
                else:
                    entry = dict(item)
                    entry["path"] = rel
                    entry["parent_name"] = dir_name
                    results.append(entry)

        _walk(root_fid, "", "", 0)
        return results

    def get_share_token(self, pwd_id: str, passcode: str = "") -> str:
        payload = self._request(
            "POST",
            "/share/sharepage/token",
            body={"pwd_id": pwd_id, "passcode": passcode or ""},
        )
        data = payload.get("data") or {}
        stoken = data.get("stoken")
        if not stoken:
            raise QuarkError("获取分享 stoken 失败", code=payload.get("code"))
        return stoken

    def list_share(
        self, pwd_id: str, passcode: str = "", max_items: int = 2000
    ) -> dict:
        stoken = self.get_share_token(pwd_id, passcode)
        items: list[dict] = []
        title = ""
        base_params = {
            "pwd_id": pwd_id,
            "stoken": stoken,
            "_sort": "file_type:asc,file_name:asc",
        }

        def _walk_share(
            pdir_fid: str, prefix: str, depth: int, is_root: bool = False
        ) -> None:
            nonlocal title
            page = 1
            while len(items) < max_items:
                params = dict(base_params)
                params["pdir_fid"] = pdir_fid
                raw_items, total, data = self._list_page(
                    "/share/sharepage/detail", params, page, 100
                )
                if is_root and not title and isinstance(data, dict):
                    title = data.get("title") or ""
                for r in raw_items:
                    if len(items) >= max_items:
                        break
                    fname = r.get("file_name") or r.get("name") or ""
                    if _is_dir_item(r):
                        if depth < 5:
                            sub_prefix = (
                                f"{prefix}/{fname}" if prefix else fname
                            )
                            _walk_share(r.get("fid"), sub_prefix, depth + 1)
                    else:
                        rel = f"{prefix}/{fname}" if prefix else fname
                        items.append(
                            {
                                "fid": r.get("fid"),
                                "file_token": (
                                    r.get("fid_token")
                                    or r.get("fidToken")
                                    or ""
                                ),
                                "file_name": fname,
                                "is_dir": False,
                                "size": r.get("size", 0),
                                "format_type": r.get("format_type"),
                                "obj_category": r.get("obj_category"),
                                "path": rel,
                            }
                        )
                if not raw_items:
                    break
                if total is not None and page * 100 >= total:
                    break
                if total is None and len(raw_items) < 100:
                    break
                page += 1

        _walk_share("0", "", 0, is_root=True)
        return {
            "title": title,
            "total": len(items),
            "stoken": stoken,
            "items": items,
        }

    def save_share_files(
        self,
        pwd_id: str,
        stoken: str,
        fid_list: list[str],
        fid_token_list: list[str],
        to_pdir_fid: str,
    ) -> dict:
        if not fid_list:
            raise ValueError("fid_list 不能为空")
        body = {
            "fid_list": fid_list,
            "fid_token_list": fid_token_list,
            "to_pdir_fid": to_pdir_fid,
            "pwd_id": pwd_id,
            "stoken": stoken,
        }
        payload = self._request("POST", "/share/sharepage/save", body=body)
        data = payload.get("data") or {}
        task_id = data.get("task_id") or data.get("taskId")
        if not task_id:
            raise QuarkError("转存请求未返回 task_id")

        last_task_data: dict = {}
        for retry_index in range(90):
            tpayload = self._request(
                "GET",
                "/task",
                params={"task_id": task_id, "retry_index": retry_index},
            )
            tdata = tpayload.get("data") or {}
            last_task_data = tdata
            status = tdata.get("status")
            if status == 2:
                save_as = tdata.get("save_as") or {}
                saved_fids = (
                    save_as.get("save_as_top_fids")
                    or tdata.get("save_as_top_fids")
                )
                if not saved_fids:
                    try:
                        saved_fids = [
                            f["fid"]
                            for f in self.list_dir(to_pdir_fid)
                            if f.get("fid")
                        ]
                    except Exception:
                        saved_fids = []
                return {
                    "task_id": task_id,
                    "saved_fids": list(saved_fids or []),
                    "raw": tdata,
                }
            if status in (3, 4):
                raise QuarkError(
                    f"夸克转存任务失败 (status={status}): {tdata.get('message') or ''}",
                    code=status,
                )
            time.sleep(1)
        raise QuarkError(
            "夸克转存任务轮询超时", code=last_task_data.get("status")
        )

    def move_files(self, fids: list[str], to_pdir_fid: str) -> None:
        self._request(
            "POST",
            "/file/move",
            body={
                "action": "move",
                "to_pdir_fid": to_pdir_fid,
                "filelist": fids,
            },
        )

    def rename_file(self, fid: str, new_name: str) -> None:
        self._request(
            "POST",
            "/file/rename",
            body={"fid": fid, "file_name": new_name},
        )
