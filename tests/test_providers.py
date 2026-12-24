"""Provider 单元测试（mock 网络）+ 手动真实网盘验证脚本。"""
from __future__ import annotations

import struct
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.providers.base import syncsafe_int
from app.providers.quark_provider import QuarkProvider
from app.providers.aliyun_provider import AliyunProvider


class _FakeResp:
    def __init__(self, body: bytes, status: int = 206, headers: dict | None = None):
        self._body = body
        self.status = status
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def getcode(self):
        return self.status

    def read(self):
        return self._body


def _make_opener(payload: bytes, fail_403_once: bool = False, ignore_range: bool = False):
    state = {"calls": 0, "last_range": None, "last_headers": {}}

    class FakeOpener:
        def open(self, req, timeout=30):
            state["calls"] += 1
            hdrs = {k.lower(): v for k, v in req.header_items()}
            state["last_headers"] = hdrs
            rv = hdrs.get("range", "")
            state["last_range"] = rv
            if "range" in hdrs:
                spec = rv.replace("bytes=", "")
                a, b = spec.split("-")
                start = int(a)
                end = int(b) if b else len(payload) - 1
            else:
                start, end = 0, len(payload) - 1
            if fail_403_once and state["calls"] == 1:
                import urllib.error
                raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", hdrs={}, fp=None)
            if ignore_range:
                # 模拟上游真的忽略 Range、返回完整 200 文件
                body = payload
                status = 200
            else:
                body = payload[start : end + 1]
                status = 206
            return _FakeResp(body, status)

    return FakeOpener(), state


class SyncsafeTests(unittest.TestCase):
    def test_syncsafe(self):
        self.assertEqual(syncsafe_int(bytes([0, 0, 0, 0])), 0)
        self.assertEqual(syncsafe_int(bytes([0, 0, 0, 1])), 1)
        self.assertEqual(syncsafe_int(bytes([0, 0, 1, 0])), 128)
        self.assertEqual(syncsafe_int(bytes([0, 0, 2, 0])), 256)


class QuarkRangeTests(unittest.TestCase):
    def test_range_and_403_refresh(self):
        payload = bytes([i % 251 for i in range(200000)])
        q = QuarkProvider()
        opener, state = _make_opener(payload, fail_403_once=True)
        q._fetch_download_url = mock.Mock(
            side_effect=[
                ("https://fake1.local/a", {"Cookie": "k=v", "User-Agent": "UA"}),
                ("https://fake2.local/b", {"Cookie": "k=v", "User-Agent": "UA"}),
            ]
        )
        with mock.patch("urllib.request.build_opener", return_value=opener):
            chunk = q.get_tags_chunk("fid123", len(payload), 4096)
        self.assertEqual(len(chunk), 65536)
        self.assertEqual(chunk, payload[:65536])
        # 第一次 403 后重新调了一次 download_url
        self.assertEqual(q._fetch_download_url.call_count, 2)


class AliyunTests(unittest.TestCase):
    def test_range_and_ignore_range(self):
        payload = bytes([(i * 7) % 256 for i in range(100000)])
        a = AliyunProvider()
        opener, state = _make_opener(payload, ignore_range=True)
        a._fetch_download_url = mock.Mock(return_value=("https://fake-aliyun.local/f", {"User-Agent": "UA"}))
        with mock.patch("urllib.request.build_opener", return_value=opener):
            part = a.download_range("afid", 100, 199)
        self.assertEqual(part, payload[100:200])
        self.assertEqual(len(part), 100)


if __name__ == "__main__":
    unittest.main()
