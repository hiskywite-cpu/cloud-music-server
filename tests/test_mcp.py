"""合并后的 MCP（搜歌/歌单导入）服务测试。"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import mcp_server


class McpProtocolTests(unittest.TestCase):
    def req(self, method, params=None, msg_id=1):
        msg = {"jsonrpc": "2.0", "id": msg_id, "method": method}
        if params is not None:
            msg["params"] = params
        return mcp_server.handle_request(msg)

    def test_initialize_and_tools_list(self):
        r = self.req("initialize", {"protocolVersion": "2025-03-26"})
        self.assertIn("result", r)
        self.assertIn("capabilities", r["result"])
        self.assertIn("serverInfo", r["result"])
        r = self.req("tools/list")
        names = [t["name"] for t in r["result"]["tools"]]
        # 原有搜歌导入工具全部保留
        for n in ("parse_playlist_text", "import_music_playlist", "preview_music_quality",
                  "check_quark_music_status", "list_music_import_history",
                  "quark_music_login_qr", "quark_music_login_wait",
                  "aliyun_music_login_qr", "aliyun_music_login_wait"):
            self.assertIn(n, names)
        # 新增曲库检索工具
        self.assertIn("search_library", names)
        self.assertIn("get_now_playing_url", names)

    def test_notification_returns_none(self):
        self.assertIsNone(mcp_server.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_unknown_method(self):
        r = self.req("no/such/method")
        self.assertIn("error", r)
        self.assertEqual(r["error"]["code"], -32601)

    def test_parse_playlist_tool(self):
        r = self.req("tools/call", {"name": "parse_playlist_text",
                                     "arguments": {"playlist_text": "周杰伦 - 晴天\n林俊杰 - 江南"}})
        payload = json.loads(r["result"]["content"][0]["text"])
        self.assertEqual(payload["count"], 2)
        self.assertEqual(payload["tracks"][0]["artist"], "周杰伦")

    def test_search_library_and_now_playing(self):
        fake_items = {"total": 1, "items": [{
            "id": "quark_f1", "title": "晴天", "artist": "周杰伦", "album": "叶惠美",
            "suffix": "flac", "duration": 269.0, "bitrate": 1000, "size": 100, "provider": "quark",
        }]}
        with mock.patch("app.library.query_tracks", return_value=fake_items) as qt:
            r = self.req("tools/call", {"name": "search_library", "arguments": {"query": "晴天", "limit": 5}})
            payload = json.loads(r["result"]["content"][0]["text"])
            self.assertEqual(payload["count"], 1)
            self.assertEqual(payload["items"][0]["title"], "晴天")
            self.assertEqual(qt.call_args.kwargs.get("q"), "晴天")

            r2 = self.req("tools/call", {"name": "get_now_playing_url", "arguments": {"query": "晴天"}})
            p2 = json.loads(r2["result"]["content"][0]["text"])
            self.assertTrue(p2["found"])
            self.assertIn("/stream/quark_f1", p2["stream_url"])

    def test_search_library_empty_query(self):
        r = self.req("tools/call", {"name": "search_library", "arguments": {"query": ""}})
        payload = json.loads(r["result"]["content"][0]["text"])
        self.assertEqual(payload["count"], 0)

    def test_http_post_envelope(self):
        status, out = mcp_server.handle_http_post(json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}))
        self.assertEqual(status, 200)
        self.assertEqual(out["id"], 7)
        self.assertEqual(out.get("result"), {})
        status, out = mcp_server.handle_http_post("{not json")
        self.assertEqual(status, 400)
        self.assertEqual(out["error"]["code"], -32700)

    def test_tool_errors_are_reported_not_raised(self):
        with mock.patch("app.library.query_tracks", side_effect=RuntimeError("boom")):
            r = self.req("tools/call", {"name": "search_library", "arguments": {"query": "x"}})
            self.assertTrue(r["result"].get("isError"))


if __name__ == "__main__":
    unittest.main()
