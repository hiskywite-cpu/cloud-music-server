"""阿里云盘开放平台官方 API 客户端 + 分片/秒传上传（纯 Python 标准库）。"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import mimetypes
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

API_URL = "https://openapi.alipan.com"
DEFAULT_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
RENEW_API = "https://api.oplist.org/alicloud/renewapi"


class AliyunError(Exception):
    def __init__(self, message: str, code: Any = None) -> None:
        self.message = message
        self.code = code
        super().__init__(message)


class AliyunClient:
    """阿里云盘开放平台客户端，接口与夸克客户端对齐（list_dir / find_dir / ensure_dir / walk_files / test_connection）。"""

    def __init__(
        self,
        refresh_token: str,
        timeout: float = 25.0,
        drive_type: str = "resource",
        access_token: str = "",
        token_file: str | None = None,
    ) -> None:
        self.refresh_token = (refresh_token or "").strip()
        if self.refresh_token.lower().startswith("bearer "):
            self.refresh_token = self.refresh_token[7:].strip()
        self.timeout = timeout
        self.ua = DEFAULT_UA
        self.drive_type = drive_type
        self.access_token = (access_token or "").strip()
        self.token_file = token_file
        self.drive_id = ""
        self.token_expires_at = (time.time() + 7000) if self.access_token else 0.0

    # ------------------------------------------------------------------
    # Token 管理
    # ------------------------------------------------------------------
    def refresh_access_token(self) -> str:
        """通过 OpenList OAuth 回调通道轮换令牌（带必要的会话 Cookie）。"""
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                q = urllib.parse.urlencode(
                    {"grant_type": "refresh_token", "refresh_token": self.refresh_token}
                )
                url = f"https://api.oplist.org/alicloud/callback?{q}"
                req = urllib.request.Request(
                    url,
                    headers={
                        "User-Agent": self.ua,
                        "Origin": "https://api.oplist.org",
                        "Referer": "https://api.oplist.org/",
                        "Cookie": "driver_txt=alicloud_qr; server_use=true",
                    },
                )
                with urllib.request.urlopen(req, timeout=20) as r:
                    obj = json.loads(r.read().decode("utf-8", "ignore"))
                at = obj.get("access_token")
                rt = obj.get("refresh_token")
                if at and rt:
                    self.access_token = at
                    self.refresh_token = rt  # 阿里云盘刷新后旧 refresh_token 作废，必须使用新值
                    self.token_expires_at = time.time() + int(obj.get("expires_in") or 7000) - 120
                    self._persist_tokens()
                    return at
                last_err = AliyunError(str(obj.get("message") or obj.get("text") or obj)[:200])
            except Exception as exc:
                last_err = exc
            time.sleep(1.5)
        raise AliyunError(f"阿里云盘刷新 Token 失败: {last_err}") from last_err

    def _persist_tokens(self) -> None:
        try:
            fp = Path(self.token_file) if self.token_file else (Path(__file__).resolve().parents[1] / "aliyun_token.json")
            fp.write_text(
                json.dumps({"refresh_token": self.refresh_token, "access_token": self.access_token}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def _ensure_token(self) -> None:
        if not self.access_token or time.time() > self.token_expires_at - 120:
            self.refresh_access_token()
        if not self.drive_id:
            info = self._request("POST", "/adrive/v1.0/user/getDriveInfo", body={}, _raw=True)
            self._set_drive_id_from_info(info)

    def _set_drive_id_from_info(self, info: dict) -> None:
        dtype = self.drive_type
        for key in ("default_drive_id", "resource_drive_id", "backup_drive_id"):
            val = info.get(key)
            if val:
                if (key == "resource_drive_id" and dtype == "resource") or (
                    key == "backup_drive_id" and dtype == "backup"
                ) or (key == "default_drive_id" and dtype == "default"):
                    self.drive_id = val
                    return
        self.drive_id = info.get("default_drive_id") or info.get("resource_drive_id") or ""
        if not self.drive_id:
            raise AliyunError(f"未能获取阿里云盘 drive_id: {info}")

    def _load_drive_info(self) -> None:
        info = self._request("POST", "/adrive/v1.0/user/getDriveInfo", body={}, _raw=True)
        self._set_drive_id_from_info(info)

    def _request(
        self, method: str, endpoint: str, body: dict | None = None, params: dict | None = None, _retry: bool = True, _raw: bool = False, _rl: int = 5
    ) -> dict:
        if not _raw:
            self._ensure_token()

        url = f"{API_URL}{endpoint}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
            "User-Agent": self.ua,
        }
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                raw = r.read().decode("utf-8", "ignore")
            return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", "ignore")
            try:
                err_obj = json.loads(err_body)
                code = err_obj.get("code") or str(exc.code)
                msg = err_obj.get("message") or err_body[:200]
            except Exception:
                code, msg = str(exc.code), err_body[:200]
            if _retry and code in ("AccessTokenInvalid", "AccessTokenExpired", "I400JD"):
                self.refresh_access_token()
                return self._request(method, endpoint, body=body, params=params, _retry=False)
            # 阿里云盘限流（TooManyRequests / 请求过快）：按服务端提示毫秒数退避后自动重试最多 5 次
            if _retry and ("请求过快" in str(msg) or code in ("TooManyRequests", "QpsLimitExceeded", 429, "429") or exc.code == 429):
                import re as _re
                import time as _time
                m = _re.search(r"(\d+)\s*毫秒", str(msg))
                wait_s = min(15.0, (int(m.group(1)) / 1000.0 + 0.5)) if m else 2.0
                _time.sleep(wait_s)
                if _rl > 0:
                    return self._request(method, endpoint, body=body, params=params, _retry=_retry, _raw=_raw, _rl=_rl - 1)
            raise AliyunError(f"阿里云盘接口错误 ({method} {endpoint}): {msg}", code=code) from exc

    # ------------------------------------------------------------------
    # 公开网盘操作（与 QuarkClient 接口对齐）
    # ------------------------------------------------------------------
    def test_connection(self) -> dict:
        self._ensure_token()
        me = self._request("POST", "/adrive/v1.0/user/getDriveInfo", body={}, _raw=True)
        return {
            "nickname": "阿里云盘用户",
            "drive_id": self.drive_id,
            "total_capacity_gb": round((me.get("total_size") or 0) / (1024**3), 2),
            "used_gb": round((me.get("used_size") or 0) / (1024**3), 2),
            "raw": me,
        }

    def list_dir(self, pdir_fid: str = "root", page_size: int = 100) -> list[dict]:
        self._ensure_token()
        root = pdir_fid or "root"
        result: list[dict] = []
        marker = ""
        while True:
            body: dict[str, Any] = {
                "drive_id": self.drive_id,
                "parent_file_id": root,
                "limit": page_size,
                "order_by": "name",
                "order_direction": "ASC",
            }
            if marker:
                body["marker"] = marker
            payload = self._request("POST", "/adrive/v1.0/openFile/list", body=body)
            items = payload.get("items") or payload.get("files") or []
            for it in items:
                is_dir = it.get("type") == "folder"
                result.append(
                    {
                        "fid": it.get("file_id"),
                        "file_id": it.get("file_id"),
                        "file_name": it.get("name") or "",
                        "name": it.get("name") or "",
                        "is_dir": is_dir,
                        "size": int(it.get("size") or 0),
                        "content_hash": it.get("content_hash") or "",
                        "category": it.get("category") or "",
                        "raw": it,
                    }
                )
            marker = payload.get("next_marker") or ""
            if not marker or not items:
                break
        return result

    def find_dir(self, path: str) -> str | None:
        parts = [p for p in (path or "").replace("\\", "/").split("/") if p]
        current = "root"
        for part in parts:
            found = None
            for item in self.list_dir(current):
                if item["is_dir"] and item["file_name"] == part:
                    found = item["fid"]
                    break
            if not found:
                return None
            current = found
        return current

    def ensure_dir(self, path: str) -> str:
        parts = [p for p in (path or "").replace("\\", "/").split("/") if p]
        current = "root"
        for part in parts:
            found = None
            for item in self.list_dir(current):
                if item["is_dir"] and item["file_name"] == part:
                    found = item["fid"]
                    break
            if not found:
                payload = self._request(
                    "POST",
                    "/adrive/v1.0/openFile/create",
                    body={
                        "drive_id": self.drive_id,
                        "parent_file_id": current,
                        "name": part,
                        "type": "folder",
                        "check_name_mode": "ignore",
                    },
                )
                found = payload.get("file_id")
            current = found
        return current or "root"

    def walk_files(self, root_fid: str = "root", max_depth: int = 4) -> list[dict]:
        results: list[dict] = []

        def _walk(fid: str, prefix: str, dir_name: str, depth: int) -> None:
            for item in self.list_dir(fid):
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


# ---------------------------------------------------------------------------
# 阿里云盘秒传 + 分片上传器（官方 upload.go 流程实现）
# ---------------------------------------------------------------------------
def _proof_range(token: str, size: int) -> tuple[int, int]:
    if size == 0:
        return 0, 0
    digest = hashlib.md5(token.encode("utf-8")).hexdigest()[:16]
    idx = int(digest, 16) % size
    start = idx
    end = min(idx + 8, size)
    return start, end


class AliyunUploader:
    """阿里云盘上传器（接口兼容 QuarkUploader：upload_file(local_path, pdir_fid, remote_name)）。"""

    def __init__(self, client: AliyunClient) -> None:
        self.client = client

    def upload_file(self, local_path: str, pdir_fid: str = "root", remote_name: str | None = None) -> dict:
        self.client._ensure_token()
        clean_name = (remote_name or os.path.basename(local_path)).strip().replace("/", "_").replace("\\", "_")
        size = os.path.getsize(local_path)
        parent_id = pdir_fid or "root"

        # 计算 SHA1 全文件哈希
        sha1 = hashlib.sha1()
        with open(local_path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                sha1.update(chunk)
        content_hash = sha1.hexdigest().upper()

        # 默认 20MB 分片
        part_size = 20 * 1024 * 1024
        part_count = max(1, math.ceil(size / part_size))
        part_info_list = [{"part_number": i + 1} for i in range(part_count)]

        # 1. 先尝试带 pre_hash 的秒传预检
        with open(local_path, "rb") as f:
            pre_hash = hashlib.sha1(f.read(1024)).hexdigest().upper()

        create_body: dict[str, Any] = {
            "drive_id": self.client.drive_id,
            "parent_file_id": parent_id,
            "name": clean_name,
            "type": "file",
            "check_name_mode": "auto_rename",  # 防重名冲突
            "part_info_list": part_info_list,
        }
        rapid = False
        if size > 100 * 1024:
            create_body["size"] = size
            create_body["pre_hash"] = pre_hash
            try:
                create_res = self.client._request("POST", "/adrive/v1.0/openFile/create", body=create_body)
                if create_res.get("rapid_upload"):
                    rapid = True
            except AliyunError as exc:
                if str(exc.code) != "PreHashMatched":
                    # 预检其他错误则走普通上传兜底（部分错误码就是正常继续）
                    pass
                create_res = {}

            if not rapid:
                # PreHashMatched 或 rapid_upload=False 后，带完整 content_hash + proof_code 再试一次秒传
                start, end = _proof_range(self.client.access_token, size)
                with open(local_path, "rb") as f:
                    f.seek(start)
                    proof_code = base64.b64encode(f.read(end - start)).decode("ascii")
                body2 = dict(create_body)
                body2.pop("pre_hash", None)
                body2["proof_version"] = "v1"
                body2["content_hash_name"] = "sha1"
                body2["content_hash"] = content_hash
                body2["proof_code"] = proof_code
                create_res = self.client._request("POST", "/adrive/v1.0/openFile/create", body=body2)
                if create_res.get("rapid_upload"):
                    rapid = True
        else:
            create_res = self.client._request("POST", "/adrive/v1.0/openFile/create", body=create_body)

        file_id = create_res.get("file_id")
        upload_id = create_res.get("upload_id")
        if not file_id:
            raise AliyunError(f"阿里云盘创建文件失败: {create_res}")

        if not rapid:
            # 2. 分片上传（PUT upload_url）
            self.client._ensure_token()
            # 获取最新上传 URL
            if upload_id and not create_res.get("part_info_list"):
                pass
            infos = create_res.get("part_info_list") or []
            if not infos:
                up_resp = self.client._request(
                    "POST",
                    "/adrive/v1.0/openFile/getUploadUrl",
                    body={
                        "drive_id": self.client.drive_id,
                        "file_id": file_id,
                        "upload_id": upload_id,
                        "part_info_list": part_info_list,
                    },
                )
                infos = up_resp.get("part_info_list") or []

            with open(local_path, "rb") as f:
                for idx, info in enumerate(infos):
                    up_url = info.get("upload_url")
                    data = f.read(part_size)
                    self._put_part(up_url, data)
            if not infos:
                raise AliyunError("未获取到上传 URL")

            # 3. 完成上传
            comp = self.client._request(
                "POST",
                "/adrive/v1.0/openFile/complete",
                body={"drive_id": self.client.drive_id, "file_id": file_id, "upload_id": upload_id},
            )
            file_id = comp.get("file_id") or file_id
            clean_name = comp.get("name") or clean_name
        else:
            # 秒传成功 file_id 已存在（若服务端需要 complete，多数 rapid_upload 无需再 complete）
            pass

        return {
            "fid": file_id,
            "file_name": clean_name,
            "size": size,
            "instant": rapid,
        }

    def _put_part(self, url: str, data: bytes) -> None:
        import http.client

        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                parsed = urllib.parse.urlsplit(url)
                path_q = parsed.path + ("?" + parsed.query if parsed.query else "")
                if parsed.scheme == "https":
                    conn = http.client.HTTPSConnection(parsed.netloc, timeout=self.client.timeout)
                else:
                    conn = http.client.HTTPConnection(parsed.netloc, timeout=self.client.timeout)
                try:
                    # 预签名 URL 按空 Content-Type 签名，严禁发送非空 Content-Type
                    conn.putrequest("PUT", path_q, skip_host=True, skip_accept_encoding=True)
                    conn.putheader("Host", parsed.netloc)
                    conn.putheader("Content-Length", str(len(data)))
                    conn.endheaders(data)
                    resp = conn.getresponse()
                    body = resp.read()
                    if resp.status not in (200, 201):
                        raise AliyunError(f"阿里云分片 PUT 失败 HTTP {resp.status}: {body[:200]!r}")
                    return
                finally:
                    conn.close()
            except Exception as exc:
                last_exc = exc
                time.sleep(1.0 * (attempt + 1))
        raise AliyunError(f"阿里云分片上传重试失败: {last_exc}")
