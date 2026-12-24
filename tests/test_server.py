from __future__ import annotations

import base64
import http.client
import json
import os
import tempfile
import threading
import types
import sys
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

from app import server
from app.db import SCHEMA_SQL

DATA = bytes(range(256)) * 4


class UpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    deny_once = False

    def do_GET(self):
        if self.path == "/switch" and self.server.denials == 0:
            self.server.denials += 1
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.server.seen_headers.append(dict(self.headers))
        start, end = 0, len(DATA) - 1
        value = self.headers.get("Range")
        partial = False
        if value and value.startswith("bytes="):
            a, b = value[6:].split("-", 1)
            start = int(a) if a else max(0, len(DATA) - int(b))
            end = int(b) if b else len(DATA) - 1
            partial = True
        body = DATA[start:end + 1]
        self.send_response(206 if partial else 200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", "application/octet-stream")
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(DATA)}")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_HEAD = do_GET

    def log_message(self, *args):
        pass


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls.temp.name) / "test.db"
        import sqlite3
        cls.con = sqlite3.connect(cls.db_path, check_same_thread=False)
        cls.con.row_factory = sqlite3.Row
        cls.con.executescript(SCHEMA_SQL)
        cls.upstream = ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
        cls.upstream.seen_headers = []
        cls.upstream.denials = 0
        threading.Thread(target=cls.upstream.serve_forever, daemon=True).start()
        cls.httpd = server.create_server("127.0.0.1", 0)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.upstream.shutdown()
        cls.upstream.server_close()
        cls.con.close()
        cls.temp.cleanup()

    def setUp(self):
        self.con.execute("DELETE FROM tracks")
        self.con.commit()
        self.cfg = {"server": {"host": "0.0.0.0", "port": self.port, "username": "admin",
                              "password": "music123", "web_token": "test-token"},
                    "scan": {"audio_formats": [".flac", ".mp3"]},
                    "providers": {"quark": {"cookie_file": "quark.txt"},
                                  "aliyun": {"token_file": "aliyun.json"}}}
        patches = [patch.object(server, "load_config", return_value=self.cfg),
                   patch.object(server, "_conn", side_effect=self.connect),
                   patch.object(server, "_provider_status", return_value={"ok": True, "configured": False})]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def connect(self):
        import sqlite3
        con = sqlite3.connect(self.db_path, check_same_thread=False)
        con.row_factory = sqlite3.Row
        return con

    def request(self, path, method="GET", headers=None, body=None):
        con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        con.request(method, path, body=body, headers=headers or {})
        response = con.getresponse()
        data = response.read()
        result = response.status, dict(response.getheaders()), data
        con.close()
        return result

    def insert(self, track_id="quark_test", ext=".flac", missing=0, cover=""):
        self.con.execute("INSERT INTO tracks(id,provider,fid,name,path,ext,size,title,artist,album,artist_id,album_id,suffix,content_type,cover_path,missing) "
                         "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (track_id, "quark", track_id, "Song" + ext, "/music/Song" + ext, ext, len(DATA),
                          "Song", "Artist", "Album", "ar_1", "al_1", ext[1:], "audio/flac" if ext == ".flac" else "audio/mpeg", cover, missing))
        self.con.commit()

    def test_auth_and_login(self):
        status, _, data = self.request("/api/bootstrap")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["token"], "test-token")
        status, _, _ = self.request("/api/login", "POST", {"Content-Type": "application/json"},
                                   json.dumps({"username": "admin", "password": "wrong"}))
        self.assertEqual(status, 401)
        status, headers, data = self.request("/api/login", "POST", {"Content-Type": "application/json"},
                                            json.dumps({"username": "admin", "password": "music123"}))
        self.assertEqual(status, 200)
        self.assertIn("cms_token=test-token", headers["Set-Cookie"])
        status, _, _ = self.request("/api/tracks", headers={"X-Admin-Token": "test-token"})
        self.assertEqual(status, 200)

    def test_subsonic_auth_json_xml_multi_and_root(self):
        fake = MagicMock(status=200, body=b"<ok/>", content_type="text/xml", stream=None)
        subsonic = types.ModuleType("app.subsonic")
        subsonic.check_auth = MagicMock(return_value="bad")
        subsonic.dispatch = MagicMock(return_value=fake)
        with patch.dict(sys.modules, {"app.subsonic": subsonic}):
            status, _, data = self.request("/rest/ping.view?u=a")
            self.assertEqual(status, 200)
            self.assertIn(b'code="40"', data)
            status, _, data = self.request("/rest/ping.view?f=json")
            self.assertEqual(json.loads(data)["subsonic-response"]["error"]["code"], 40)
            subsonic.check_auth.return_value = None
            self.request("/rest/createPlaylist.view?songId=a&songId=b")
            self.assertEqual(subsonic.dispatch.call_args[0][1]["songId"], ["a", "b"])
            self.request("/ping.view?u=a")
            self.assertEqual(subsonic.dispatch.call_args[0][0], "ping")

    def test_stream_ranges_headers_retry_and_head(self):
        self.insert()
        url = f"http://127.0.0.1:{self.upstream.server_address[1]}/audio"
        provider = MagicMock()
        provider.download_url.return_value = (url, {"User-Agent": "Cloud-Test", "Cookie": "session=secret"})
        with patch.object(server, "get_provider", return_value=provider), patch.object(server, "_URL_CACHE", {}):
            status, headers, body = self.request("/stream/quark_test?token=test-token")
            self.assertEqual((status, body), (200, DATA))
            self.assertEqual(headers["Content-Type"], "audio/flac")
            self.assertEqual(self.upstream.seen_headers[-1]["Cookie"], "session=secret")
            self.assertEqual(self.upstream.seen_headers[-1]["User-Agent"], "Cloud-Test")
            status, headers, body = self.request("/stream/quark_test?token=test-token", headers={"Range": "bytes=10-19"})
            self.assertEqual((status, body), (206, DATA[10:20]))
            self.assertEqual(headers["Content-Range"], f"bytes 10-19/{len(DATA)}")
            status, _, body = self.request("/stream/quark_test?token=test-token", headers={"Range": "bytes=10-"})
            self.assertEqual((status, body), (206, DATA[10:]))
            status, _, body = self.request("/stream/quark_test?token=test-token", headers={"Range": "bytes=-17"})
            self.assertEqual((status, body), (206, DATA[-17:]))
            status, headers, _ = self.request("/stream/quark_test?token=test-token", headers={"Range": "bytes=99999-"})
            self.assertEqual(status, 416)
            self.assertEqual(headers["Content-Range"], f"bytes */{len(DATA)}")
            status, headers, body = self.request("/stream/quark_test?token=test-token", "HEAD")
            self.assertEqual((status, body), (200, b""))
            self.assertEqual(int(headers["Content-Length"]), len(DATA))

    def test_stream_refreshes_expired_url(self):
        self.insert("quark_switch")
        url = f"http://127.0.0.1:{self.upstream.server_address[1]}/switch"
        provider = MagicMock()
        provider.download_url.return_value = (url, {"Cookie": "a=b"})
        self.upstream.denials = 0
        with patch.object(server, "get_provider", return_value=provider), patch.object(server, "_URL_CACHE", {}):
            status, _, body = self.request("/stream/quark_switch?token=test-token")
        self.assertEqual((status, body), (200, DATA))
        self.assertEqual(provider.download_url.call_count, 2)

    def test_cover_and_resize(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow unavailable")
        image = Path(self.temp.name) / "cover.jpg"
        Image.new("RGB", (320, 200), "red").save(image)
        self.insert(cover=str(image))
        status, headers, body = self.request("/api/cover/quark_test")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "image/jpeg")
        status, headers, body = self.request("/api/cover/quark_test?size=100")
        self.assertEqual(status, 200)
        import io
        self.assertLessEqual(max(Image.open(io.BytesIO(body)).size), 100)
        status, headers, body = self.request("/api/cover/no-such-cover")
        self.assertEqual(status, 200)
        self.assertIn(headers["Content-Type"], ("image/svg+xml", "image/jpeg"))
        self.assertTrue(body.startswith((b"\xff\xd8", b"<svg")))

    def test_static_traversal_and_missing_web(self):
        # 安全：绝不覆盖/删除真实 config.json！在临时目录里测试防穿越（../../.. 试图逃逸到上级目录的假文件）
        outside = Path(self.temp.name) / "outside_secret.txt"
        outside.write_text("TOP-SECRET-NOT-STATIC", encoding="utf-8")
        web_root = Path(self.temp.name) / "web"
        web_root.mkdir(exist_ok=True)
        with patch.object(server, "WEB_DIR", web_root):
            for path in ("/../outside_secret.txt", "/..%2foutside_secret.txt", "/../../outside_secret.txt"):
                status, _, body = self.request(path)
                self.assertIn(status, (403, 404))
                self.assertNotIn(b"TOP-SECRET", body)
        with patch.object(server, "WEB_DIR", Path(self.temp.name) / "missing-web"):
            status, _, body = self.request("/")
        self.assertEqual(status, 404)
        self.assertIn(b"index.html", body)

    def test_track_whitelist_filters(self):
        self.insert("quark_flac", ".flac")
        self.insert("quark_mp3", ".mp3")
        self.insert("quark_lrc", ".lrc")
        self.insert("quark_missing", ".flac", missing=1)
        status, _, body = self.request("/api/tracks?token=test-token")
        result = json.loads(body)
        self.assertEqual(result["total"], 2)
        self.assertEqual({item["id"] for item in result["items"]}, {"quark_flac", "quark_mp3"})


if __name__ == "__main__":
    unittest.main()
