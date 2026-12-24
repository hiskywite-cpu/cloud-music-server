"""夸克网盘文件上传模块（纯 Python 标准库实现）。

协议流程对齐 OpenList `drivers/quark_uc`（util.go / driver.go / types.go）：

1. `POST /file/upload/pre` 预上传（注意字段名为 ``size``，不是 ``file_size``）。
2. `POST /file/update/hash` 携带文件 MD5 / SHA1（hex）与 ``task_id`` 检测秒传，
   返回 ``data.finish == True`` 时直接拿到 ``fid``，无需上传分片。
3. 非秒传时按 ``metadata.part_size``（或本地指定 chunk_size）切分文件：
   - 每个分片先向 `POST /file/upload/auth` 提交 ``auth_info`` 与 OSS V1 待签串
     ``auth_meta``，服务端返回已签名的 ``auth_key``（即 ``Authorization`` 头），
     因此主流程**不需要 AES 解密 auth_info**，也不需要本地持有 STS 密钥。
   - 然后携带 ``x-oss-date`` / ``x-oss-user-agent`` 等头向
     ``https://{bucket}.{upload_host}/{obj_key}?partNumber=N&uploadId=...``
     直接 PUT 二进制分片（不带夸克业务 Cookie），从响应头取 ``ETag``。
   - 所有分片完成后构造 OSS CompleteMultipartUpload XML，再经
     `/file/upload/auth` 签名后 POST 到 OSS（带 ``x-oss-callback``）。
4. 调用 `POST /file/upload/finish`（``obj_key`` + ``task_id``）触发入库，
   如返回任务信息则轮询 `/task` 直到 ``status == 2``。

同时提供独立工具函数：
- ``compute_file_hashes``
- ``oss_authorization``（标准阿里云 OSS V1 HMAC-SHA1 签名）
- ``aes_cbc_decrypt``（纯标准库 AES-128-CBC 解密 + PKCS7 去填充，备无签名接口时使用）
"""

from __future__ import annotations

import base64
import email.utils
import hashlib
import http.cookiejar
import json
import mimetypes
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .quark import QuarkClient, QuarkError

OSS_USER_AGENT = (
    "aliyun-sdk-js/6.6.1 Chrome 98.0.4758.80 on Windows 10 64-bit"
)
UPLOAD_UA_REFERER = "https://pan.quark.cn/"

_INVALID_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


# ----------------------------------------------------------------------
# 纯函数辅助
# ----------------------------------------------------------------------
def sanitize_filename(name: str) -> str:
    """清洗夸克/Windows 不支持的文件名字符。"""
    cleaned = _INVALID_FILENAME_CHARS.sub("_", (name or "").strip())
    cleaned = cleaned.strip(". ")
    return cleaned or "file"


def compute_file_hashes(path: str, chunk_size: int = 4 * 1024 * 1024) -> dict:
    """计算文件大小、完整 MD5/SHA1（hex）以及各分片 Content-MD5（base64）列表。

    返回字段：
    - ``size``: 文件字节数
    - ``md5`` / ``sha1``: 完整文件哈希的小写十六进制字符串
    - ``chunk_md5s``: 各分片 MD5 的 base64 编码列表（OSS Content-MD5 格式）
    - ``md5_list``: ``chunk_md5s`` 的别名，方便合并接口使用
    """
    if chunk_size <= 0:
        raise ValueError("chunk_size 必须为正整数")
    size = os.path.getsize(path)
    md5_all = hashlib.md5()
    sha1_all = hashlib.sha1()
    chunk_md5s: list[str] = []
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            md5_all.update(chunk)
            sha1_all.update(chunk)
            chunk_md5s.append(base64.b64encode(hashlib.md5(chunk).digest()).decode("ascii"))
    md5_hex = md5_all.hexdigest()
    sha1_hex = sha1_all.hexdigest()
    return {
        "size": size,
        "md5": md5_hex,
        "sha1": sha1_hex,
        "chunk_md5s": chunk_md5s,
        "md5_list": list(chunk_md5s),
    }


def oss_authorization(
    access_key_id: str,
    access_key_secret: str,
    method: str,
    resource: str,
    content_md5: str = "",
    content_type: str = "",
    date: str = "",
    oss_headers: dict[str, str] | None = None,
) -> str:
    """按阿里云 OSS V1 规则生成 ``Authorization: OSS {ak}:{sign}`` 头。

    若调用方只需要签名部分（不带 ``OSS ak:`` 前缀），见 :func:`oss_signature`。
    """
    signature = oss_signature(
        access_key_secret=access_key_secret,
        method=method,
        resource=resource,
        content_md5=content_md5,
        content_type=content_type,
        date=date,
        oss_headers=oss_headers,
    )
    return f"OSS {access_key_id}:{signature}"


def oss_signature(
    access_key_secret: str,
    method: str,
    resource: str,
    content_md5: str = "",
    content_type: str = "",
    date: str = "",
    oss_headers: dict[str, str] | None = None,
) -> str:
    """计算 OSS V1 HMAC-SHA1 base64 签名。

    StringToSign::

        {METHOD}\\n{Content-MD5}\\n{Content-Type}\\n{Date}\\n{CanonicalizedOSSHeaders}{Resource}

    注意：当使用 ``x-oss-date`` 头时，规范做法是不再在标准 Date 位置重复传值
    （与 OpenList ``auth_meta`` 中 ``PUT\\n\\n{mime}\\n{time}\\nx-oss-date:...`` 略有不同，
    本函数忠实实现通用 OSS V1 规则，默认原样拼接传入的 ``date``）。
    """
    canonical_oss = ""
    if oss_headers:
        items = []
        for k, v in oss_headers.items():
            kl = k.strip().lower()
            if kl.startswith("x-oss-"):
                items.append((kl, str(v).strip()))
        items.sort(key=lambda kv: kv[0])
        canonical_oss = "".join(f"{k}:{v}\n" for k, v in items)
    string_to_sign = (
        f"{method.upper()}\n{content_md5}\n{content_type}\n{date}\n"
        f"{canonical_oss}{resource}"
    )
    import hmac

    digest = hmac.new(
        access_key_secret.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        hashlib.sha1,
    ).digest()
    return base64.b64encode(digest).decode("ascii")


# ----------------------------------------------------------------------
# 纯 Python AES-128-CBC（标准库实现，仅作备用解密工具）
# ----------------------------------------------------------------------
_SBOX = [
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
]
_INV_SBOX = [0] * 256
for _i, _v in enumerate(_SBOX):
    _INV_SBOX[_v] = _i
_RCON = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36]


def _xtime(a: int) -> int:
    return ((a << 1) ^ 0x1B) & 0xFF if (a & 0x80) else (a << 1)


def _gf_mul(a: int, b: int) -> int:
    res = 0
    for _ in range(8):
        if b & 1:
            res ^= a
        a = _xtime(a)
        b >>= 1
    return res


def _expand_key_128(key: bytes) -> list[list[int]]:
    words = [list(key[i : i + 4]) for i in range(0, 16, 4)]
    for i in range(4, 44):
        temp = list(words[i - 1])
        if i % 4 == 0:
            temp = temp[1:] + temp[:1]
            temp = [_SBOX[b] for b in temp]
            temp[0] ^= _RCON[i // 4 - 1]
        words.append([words[i - 4][j] ^ temp[j] for j in range(4)])
    return [sum(words[r : r + 4], []) for r in range(0, 44, 4)]


def _decrypt_block(block: bytes, round_keys: list[list[int]]) -> bytes:
    # AES 状态矩阵按列优先存储：state[row + 4*col]
    s = list(block)

    def add_round_key(rk: list[int]) -> None:
        nonlocal s
        s = [s[i] ^ rk[i] for i in range(16)]

    add_round_key(round_keys[10])
    for rnd in range(9, -1, -1):
        # InvShiftRows: 第 r 行向右循环移 r 位（按列存储时等价下标变换）
        prev = list(s)
        for r in range(4):
            for c in range(4):
                s[r + 4 * c] = prev[r + 4 * ((c - r) % 4)]
        s = [_INV_SBOX[b] for b in s]
        add_round_key(round_keys[rnd])
        if rnd != 0:
            # InvMixColumns
            mixed = []
            for c in range(4):
                a0, a1, a2, a3 = s[4 * c : 4 * c + 4]
                mixed.extend(
                    [
                        _gf_mul(a0, 14) ^ _gf_mul(a1, 11) ^ _gf_mul(a2, 13) ^ _gf_mul(a3, 9),
                        _gf_mul(a0, 9) ^ _gf_mul(a1, 14) ^ _gf_mul(a2, 11) ^ _gf_mul(a3, 13),
                        _gf_mul(a0, 13) ^ _gf_mul(a1, 9) ^ _gf_mul(a2, 14) ^ _gf_mul(a3, 11),
                        _gf_mul(a0, 11) ^ _gf_mul(a1, 13) ^ _gf_mul(a2, 9) ^ _gf_mul(a3, 14),
                    ]
                )
            s = mixed
    return bytes(s)


def aes_cbc_decrypt(
    key: bytes, iv: bytes, data: bytes, unpad: bool = True
) -> bytes:
    """AES-128-CBC 解密（纯标准库）。

    默认执行 PKCS#7 unpad；若传入 ``unpad=False`` 则返回原始分块明文，
    可用于核对无填充的标准 NIST SP 800-38A 测试向量。
    """
    if len(key) != 16:
        raise ValueError("AES-128 密钥长度必须为 16 字节")
    if len(iv) != 16:
        raise ValueError("CBC IV 长度必须为 16 字节")
    if len(data) == 0 or len(data) % 16 != 0:
        raise ValueError("密文长度必须为 16 的非零倍数")
    round_keys = _expand_key_128(key)
    out = bytearray()
    prev = iv
    for offset in range(0, len(data), 16):
        block = data[offset : offset + 16]
        dec = _decrypt_block(block, round_keys)
        out.extend(bytes(dec[i] ^ prev[i] for i in range(16)))
        prev = block
    if not unpad:
        return bytes(out)
    pad = out[-1]
    if pad < 1 or pad > 16 or out[-pad:] != bytes([pad]) * pad:
        raise ValueError("PKCS7 填充无效")
    return bytes(out[:-pad])


# ----------------------------------------------------------------------
# 上传器
# ----------------------------------------------------------------------
class QuarkUploader:
    """基于 :class:`QuarkClient` 的夸克网盘上传器。"""

    def __init__(
        self, client: QuarkClient, chunk_size: int = 4 * 1024 * 1024
    ) -> None:
        if chunk_size <= 0:
            raise ValueError("chunk_size 必须为正整数")
        self.client = client
        self.chunk_size = chunk_size
        # OSS 分片请求使用全新空 CookieJar，避免携带夸克业务 Cookie
        self.cookie_jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookie_jar)
        )
        # 别名，方便外部按需 mock
        self.oss_opener = self.opener

    # ------------------------------------------------------------------
    # 公开入口
    # ------------------------------------------------------------------
    def upload_file(
        self,
        local_path: str,
        pdir_fid: str,
        remote_name: str | None = None,
    ) -> dict:
        """上传本地文件到夸克目录 ``pdir_fid``，返回 fid 等信息。"""
        if not os.path.isfile(local_path):
            raise FileNotFoundError(f"本地文件不存在: {local_path}")

        file_name = sanitize_filename(remote_name or os.path.basename(local_path))
        size = os.path.getsize(local_path)
        mimetype = mimetypes.guess_type(file_name)[0] or "application/octet-stream"
        timeout = getattr(self.client, "timeout", 20.0) or 20.0

        now_ms = int(time.time() * 1000)
        pre_payload = self.client._request(
            "POST",
            "/file/upload/pre",
            body={
                "ccp_hash_update": True,
                "dir_name": "",
                "file_name": file_name,
                "format_type": mimetype,
                "l_created_at": now_ms,
                "l_updated_at": now_ms,
                "pdir_fid": pdir_fid,
                "size": size,
            },
        )
        pre = pre_payload.get("data") or {}
        task_id = pre.get("task_id")
        if not task_id:
            raise QuarkError("预上传未返回 task_id", code=pre_payload.get("code"))

        # 预上传直接命中秒传（少见但协议允许）
        if pre.get("finish") and pre.get("fid"):
            return {
                "fid": pre["fid"],
                "file_name": file_name,
                "size": size,
                "instant": True,
                "task_id": task_id,
            }

        hashes = compute_file_hashes(local_path, self.chunk_size)
        hash_payload = self.client._request(
            "POST",
            "/file/update/hash",
            body={"md5": hashes["md5"], "sha1": hashes["sha1"], "task_id": task_id},
        )
        hash_data = hash_payload.get("data") or {}
        if hash_data.get("finish"):
            time.sleep(1.5)  # 夸克秒传后台异步入库，稍等片刻让目录列表立即可见
            return {
                "fid": hash_data.get("fid") or pre.get("fid"),
                "file_name": file_name,
                "size": size,
                "instant": True,
                "task_id": task_id,
            }

        part_size = self.chunk_size
        meta = pre_payload.get("metadata") or {}
        if isinstance(meta, dict) and meta.get("part_size"):
            try:
                ps = int(meta["part_size"])
                if ps > 0:
                    part_size = ps
            except (TypeError, ValueError):
                pass

        upload_id = pre.get("upload_id")
        obj_key = pre.get("obj_key")
        bucket = pre.get("bucket")
        upload_url = pre.get("upload_url") or ""
        if not (upload_id and obj_key and bucket):
            raise QuarkError(f"预上传缺少 OSS 分片参数: {pre}")

        etags: list[str] = []
        with open(local_path, "rb") as fh:
            part_number = 1
            while True:
                data_bytes = fh.read(part_size)
                if not data_bytes and size > 0:
                    break
                if not data_bytes and size == 0 and part_number > 1:
                    break
                etag = self._upload_part(
                    pre=pre,
                    data=data_bytes,
                    mimetype=mimetype,
                    part_number=part_number,
                    timeout=timeout,
                )
                if etag == "finish":
                    return {
                        "fid": pre.get("fid"),
                        "file_name": file_name,
                        "size": size,
                        "instant": True,
                        "task_id": task_id,
                    }
                etags.append(etag)
                part_number += 1
                if size == 0:
                    break

        fid_after_commit = self._commit_parts(
            pre=pre,
            etags=etags,
            mimetype=mimetype,
            timeout=timeout,
        )

        finish_payload = self.client._request(
            "POST",
            "/file/upload/finish",
            body={"obj_key": obj_key, "task_id": task_id},
        )
        finish_data = finish_payload.get("data") or {}

        fid = (
            finish_data.get("fid")
            or fid_after_commit
            or pre.get("fid")
            or (finish_data.get("save_as") or {}).get("save_as_top_fids", [None])[0]
        )
        poll_task_id = finish_data.get("task_id") or task_id
        self._poll_task(poll_task_id, timeout=timeout)

        return {
            "fid": fid,
            "file_name": file_name,
            "size": size,
            "instant": False,
            "task_id": task_id,
        }

    # ------------------------------------------------------------------
    # OSS 分片上传内部步骤
    # ------------------------------------------------------------------
    def _oss_target(self, pre: dict) -> tuple[str, str]:
        upload_url = pre.get("upload_url") or ""
        bucket = pre["bucket"]
        obj_key = pre["obj_key"]
        if upload_url.startswith("https://"):
            host = upload_url[len("https://") :].rstrip("/")
            url = f"https://{bucket}.{host}/{obj_key}"
        elif upload_url.startswith("http://"):
            host = upload_url[len("http://") :].rstrip("/")
            url = f"http://{bucket}.{host}/{obj_key}"
        else:
            url = f"https://{bucket}.oss-cn-shenzhen.aliyuncs.com/{obj_key}"
        return url, f"/{bucket}/{obj_key}"

    def _get_auth_key(
        self, pre: dict, auth_meta: str, method: str, content_md5: str, content_type: str, date_str: str
    ) -> str:
        auth_payload = self.client._request(
            "POST",
            "/file/upload/auth",
            body={
                "auth_info": pre.get("auth_info", ""),
                "auth_meta": auth_meta,
                "task_id": pre["task_id"],
            },
        )
        data = auth_payload.get("data") or {}
        auth_key = data.get("auth_key")
        if auth_key:
            return auth_key
        # 兼容直接下发 STS AK/SK 的服务端响应
        ak = data.get("access_key_id")
        sk = data.get("access_key_secret")
        if ak and sk:
            _, resource = self._oss_target(pre)
            query = ""
            if method.upper() == "PUT" and "partnumber=" in auth_meta.lower():
                query = auth_meta.splitlines()[-1].split("?", 1)[1]
                query = urllib.parse.urlencode(
                    urllib.parse.parse_qsl(query, keep_blank_values=True)
                )
            elif method.upper() == "POST":
                query = f"uploadId={urllib.parse.quote(str(pre.get('upload_id', '')), safe='')}"
            full_resource = resource + (f"?{query}" if query else "")
            oss_headers = {"x-oss-user-agent": OSS_USER_AGENT}
            if data.get("security_token") or data.get("sts_token"):
                oss_headers["x-oss-security-token"] = (
                    data.get("security_token") or data.get("sts_token")
                )
            return oss_authorization(
                ak,
                sk,
                method,
                full_resource,
                content_md5=content_md5 if method.upper() == "POST" else "",
                content_type=content_type if method.upper() == "POST" else "",
                date=date_str,
                oss_headers=oss_headers,
            )
        raise QuarkError("上传凭证接口未返回 auth_key")

    def _open_oss(self, req: urllib.request.Request, timeout: float):
        # 优先走 self.opener（__init__ 中两者指向同一实例）
        return self.opener.open(req, timeout=timeout)

    def _upload_part(
        self,
        pre: dict,
        data: bytes,
        mimetype: str,
        part_number: int,
        timeout: float,
    ) -> str:
        time_str = email.utils.formatdate(time.time(), usegmt=True)
        auth_meta = (
            f"PUT\n\n{mimetype}\n{time_str}\n"
            f"x-oss-date:{time_str}\n"
            f"x-oss-user-agent:{OSS_USER_AGENT}\n"
            f"/{pre['bucket']}/{pre['obj_key']}?partNumber={part_number}&uploadId={pre['upload_id']}"
        )
        url, _ = self._oss_target(pre)
        sep = "&" if "?" in url else "?"
        put_url = (
            f"{url}{sep}partNumber={part_number}"
            f"&uploadId={urllib.parse.quote(str(pre['upload_id']), safe='')}"
        )

        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                auth_key = self._get_auth_key(
                    pre, auth_meta, "PUT", "", mimetype, time_str
                )
                headers = {
                    "Authorization": auth_key,
                    "Content-Type": mimetype,
                    "Referer": UPLOAD_UA_REFERER,
                    "x-oss-date": time_str,
                    "x-oss-user-agent": OSS_USER_AGENT,
                }
                token = (pre.get("security_token") or "")
                if token:
                    headers["x-oss-security-token"] = token
                req = urllib.request.Request(
                    put_url, data=data, headers=headers, method="PUT"
                )
                with self._open_oss(req, timeout) as resp:
                    status = getattr(resp, "status", None) or resp.getcode()
                    raw = resp.read() if hasattr(resp, "read") else b""
                    if status != 200:
                        raise QuarkError(
                            f"OSS 分片上传失败 HTTP {status}: {raw[:200]!r}"
                        )
                    etag = self._extract_header(resp, "ETag")
                if not etag:
                    raise QuarkError("OSS 分片上传响应缺少 ETag")
                return etag.strip('"')
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
        raise QuarkError(f"OSS 分片 {part_number} 上传失败: {last_exc}")

    def _commit_parts(
        self,
        pre: dict,
        etags: list[str],
        mimetype: str,
        timeout: float,
    ) -> str | None:
        xml_lines = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            "<CompleteMultipartUpload>",
        ]
        for idx, etag in enumerate(etags, start=1):
            clean_etag = etag.strip('"')
            xml_lines.extend(
                [
                    "<Part>",
                    f"<PartNumber>{idx}</PartNumber>",
                    f"<ETag>{clean_etag}</ETag>",
                    "</Part>",
                ]
            )
        xml_lines.append("</CompleteMultipartUpload>")
        xml_body = "\n".join(xml_lines) + "\n"
        xml_bytes = xml_body.encode("utf-8")
        content_md5 = base64.b64encode(hashlib.md5(xml_bytes).digest()).decode("ascii")

        callback = pre.get("callback")
        if isinstance(callback, dict) and callback:
            callback_json = json.dumps(callback, separators=(",", ":"), ensure_ascii=False)
            callback_b64 = base64.b64encode(callback_json.encode("utf-8")).decode("ascii")
        elif isinstance(callback, str) and callback:
            callback_b64 = callback
        else:
            callback_b64 = ""

        time_str = email.utils.formatdate(time.time(), usegmt=True)
        auth_meta = (
            f"POST\n{content_md5}\napplication/xml\n{time_str}\n"
            f"x-oss-callback:{callback_b64}\n"
            f"x-oss-date:{time_str}\n"
            f"x-oss-user-agent:{OSS_USER_AGENT}\n"
            f"/{pre['bucket']}/{pre['obj_key']}?uploadId={pre['upload_id']}"
        )
        auth_key = self._get_auth_key(
            pre, auth_meta, "POST", content_md5, "application/xml", time_str
        )
        url, _ = self._oss_target(pre)
        sep = "&" if "?" in url else "?"
        post_url = f"{url}{sep}uploadId={urllib.parse.quote(str(pre['upload_id']), safe='')}"

        headers = {
            "Authorization": auth_key,
            "Content-MD5": content_md5,
            "Content-Type": "application/xml",
            "Referer": UPLOAD_UA_REFERER,
            "x-oss-date": time_str,
            "x-oss-user-agent": OSS_USER_AGENT,
        }
        if callback_b64:
            headers["x-oss-callback"] = callback_b64

        req = urllib.request.Request(
            post_url, data=xml_bytes, headers=headers, method="POST"
        )
        with self._open_oss(req, timeout) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            body = resp.read() if hasattr(resp, "read") else b""
            if status != 200:
                raise QuarkError(f"OSS 合并分片失败 HTTP {status}: {body[:300]!r}")
            # OSS callback 模式下响应体为夸克 JSON，可能直接包含 fid
            try:
                payload = json.loads(body.decode("utf-8")) if body else {}
                if isinstance(payload, dict):
                    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
                    if isinstance(data, dict):
                        return data.get("fid")
            except (ValueError, UnicodeDecodeError):
                pass
        return None

    def _poll_task(self, task_id: str, timeout: float, max_retries: int = 30) -> dict:
        last: dict = {}
        for retry_index in range(max_retries):
            payload = self.client._request(
                "GET",
                "/task",
                params={"task_id": task_id, "retry_index": retry_index},
            )
            data = payload.get("data") or {}
            if isinstance(data, list):
                data = data[0] if data else {}
            if not isinstance(data, dict):
                data = {}
            last = data
            status = data.get("status")
            if status == 2:
                return data
            if status in (3, 4):
                raise QuarkError(
                    f"夸克上传任务失败 (status={status}): {data.get('message') or ''}",
                    code=status,
                )
            if status is None and retry_index >= 1:
                # finish 接口成功但 task 不返回状态字段时，避免死循环
                return data
            time.sleep(0.5)
        # 超时但 finish 已成功返回，不阻断主流程，返回最后状态供上层参考
        return last

    @staticmethod
    def _extract_header(resp: Any, name: str) -> str | None:
        headers = getattr(resp, "headers", None)
        if headers is not None and hasattr(headers, "get"):
            val = headers.get(name) or headers.get(name.lower())
            if val:
                return val
        if hasattr(resp, "getheader"):
            val = resp.getheader(name)
            if val:
                return val
        info = resp.info() if hasattr(resp, "info") else None
        if info is not None and hasattr(info, "get"):
            return info.get(name) or info.get(name.lower())
        return None
