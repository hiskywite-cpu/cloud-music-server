"""Subsonic 协议层单元测试（离线临时 SQLite DB）。"""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import db, subsonic

NS = "{http://subsonic.org/restapi}"


class SubsonicTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        con = db.connect(self.db_path)
        con.executescript(db.SCHEMA_SQL)
        now = int(time.time())

        tracks = [
            # (id, provider, fid, name, title, artist, album, artist_id, album_id, ext, suffix, track_no, starred, rating, lyrics, genre)
            ("quark_f1", "quark", "f1", "周杰伦 - 晴天.flac", "晴天", "周杰伦", "叶惠美", "ar_jay", "al_yhm", ".flac", "flac", 1, int(now), 5, "[00:01.20]故事的小黄花\n[00:03.50]从出生那年就飘着", "流行"),
            ("quark_f2", "quark", "f2", "周杰伦 - 以父之名.flac", "以父之名", "周杰伦", "叶惠美", "ar_jay", "al_yhm", ".flac", "flac", 2, 0, 0, "", "流行"),
            ("aliyun_f3", "quark", "f3", "Leah - Nothin' <&>.mp3", "Nothin' <&>", "Leah & Co", "Single", "ar_leah", "al_sg", ".mp3", "mp3", 1, 0, 3, "", "Rock"),
        ]
        for t in tracks:
            con.execute(
                """INSERT INTO tracks (id,provider,fid,name,path,parent_path,ext,size,title,artist,album,artist_id,album_id,
                   track_no,duration,bitrate,suffix,content_type,cover_id,starred,rating,lyrics,genre,added_at,missing)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
                (t[0], t[1], t[2], t[3], f"/音乐/{t[3]}", "/音乐", t[9], 10000000, t[4], t[5], t[6], t[7], t[8],
                 t[11], 200.0, 1000 if t[9] == ".flac" else 320, t[10],
                 "audio/flac" if t[10] == "flac" else "audio/mpeg", t[0], t[12], t[13], t[14], t[15], now),
            )
        # 插入一个 missing=1 的歌，验证不出现在列表中
        con.execute(
            "INSERT INTO tracks (id,provider,fid,name,path,parent_path,ext,size,title,artist,album,artist_id,album_id,suffix,added_at,missing) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
            ("quark_missing", "quark", "fm", "丢失.mp3", "/音乐/丢失.mp3", "/音乐", ".mp3", 100, "丢失歌", "周杰伦", "旧专", "ar_jay", "al_old", "mp3", now),
        )
        con.commit()
        con.close()

        self._orig_connect = db.connect

        def _test_conn(*a, **kw):
            return self._orig_connect(self.db_path)

        self.cfg = {
            "server": {"username": "admin", "password": "secret123"},
            "providers": {"active": "quark", "quark": {"enabled": True}, "aliyun": {"enabled": False}},
            "scan": {"audio_formats": [".flac", ".mp3"]},
        }
        self._p1 = mock.patch.object(db, "connect", side_effect=_test_conn)
        self._p2 = mock.patch.object(subsonic, "_conn", side_effect=_test_conn)
        self._p3 = mock.patch.object(subsonic, "_cfg", return_value=self.cfg)
        self._p1.start()
        self._p2.start()
        self._p3.start()
        self.auth = {"u": "admin", "p": "secret123"}

    def tearDown(self):
        self._p1.stop()
        self._p2.stop()
        self._p3.stop()
        self.tmp.cleanup()

    def call_json(self, ep, extra=None):
        params = dict(self.auth, f="json")
        if extra:
            params.update(extra)
        r = subsonic.dispatch(ep, params)
        self.assertEqual(r.status, 200)
        obj = json.loads(r.body.decode("utf-8"))["subsonic-response"]
        self.assertEqual(obj.get("status"), "ok", f"{ep} failed: {obj.get('error')}")
        return obj

    def call_xml(self, ep, extra=None):
        params = dict(self.auth, f="xml")
        if extra:
            params.update(extra)
        r = subsonic.dispatch(ep, params)
        self.assertEqual(r.status, 200)
        root = ET.fromstring(r.body)
        self.assertEqual(root.attrib.get("status"), "ok", f"{ep} xml failed: {[e.attrib for e in root]}")
        return root

    def test_auth_modes(self):
        salt = "abc123"
        token = hashlib.md5(b"secret123" + salt.encode()).hexdigest()
        self.assertIsNone(subsonic.check_auth({"u": "admin", "token": token, "salt": salt}))
        self.assertIsNotNone(subsonic.check_auth({"u": "admin", "token": "bad", "salt": salt}))
        enc = "enc:" + b"secret123".hex()
        self.assertIsNone(subsonic.check_auth({"u": "admin", "p": enc}))
        self.assertIsNone(subsonic.check_auth({"u": "admin", "p": "secret123"}))
        self.assertIsNotNone(subsonic.check_auth({"u": "admin", "p": "wrong"}))
        self.assertIsNotNone(subsonic.check_auth({"u": "other", "p": "secret123"}))

        r = subsonic.dispatch("ping", {"u": "admin", "p": "wrong", "f": "json"})
        obj = json.loads(r.body)["subsonic-response"]
        self.assertEqual(obj["status"], "failed")
        self.assertEqual(obj["error"]["code"], 40)
        root = ET.fromstring(subsonic.dispatch("ping", {"u": "admin", "p": "wrong"}).body)
        self.assertEqual(root.attrib["status"], "failed")
        self.assertEqual(root.find(f"{NS}error").attrib["code"], "40")

    def test_ping_and_user_and_folders(self):
        self.assertEqual(self.call_json("ping")["status"], "ok")
        self.assertEqual(self.call_xml("ping").attrib["status"], "ok")
        u = self.call_json("getUser", {"username": "admin"})["user"]
        self.assertTrue(u["streamRole"])
        self.assertEqual(u["folder"], [1])
        root = self.call_xml("getUser", {"username": "admin"})
        self.assertIsNotNone(root.find(f"{NS}user/{NS}folder"))
        mf = self.call_json("getMusicFolders")["musicFolders"]["musicFolder"]
        self.assertIsInstance(mf, list)
        self.assertEqual(len(mf), 1)
        self.assertEqual(mf[0]["id"], "quark")

    def test_lists_are_arrays_and_xml_equivalence(self):
        # 只有 1 首歌的专辑 Leah & Co 测试列表仍为数组
        al = self.call_json("getAlbum", {"id": "al_sg"})["album"]
        self.assertIsInstance(al["song"], list)
        self.assertEqual(len(al["song"]), 1)
        self.assertEqual(al["song"][0]["title"], "Nothin' <&>")

        root = self.call_xml("getAlbum", {"id": "al_sg"})
        a_elem = root.find(f"{NS}album")
        songs = a_elem.findall(f"{NS}song")
        self.assertEqual(len(songs), 1)
        self.assertEqual(songs[0].attrib["title"], "Nothin' <&>")
        # 未星标歌曲不应带 starred 属性
        self.assertNotIn("starred", songs[0].attrib)

        # star 后再取应包含 starred
        self.call_json("star", {"id": "aliyun_f3"})
        al2 = self.call_json("getAlbum", {"id": "al_sg"})["album"]
        self.assertIn("starred", al2["song"][0])

    def test_missing_tracks_hidden(self):
        sr = self.call_json("search3", {"query": "丢失"})["searchResult3"]
        self.assertEqual(sr.get("song", []), [])
        # getAlbumList2 newest
        al = self.call_json("getAlbumList2", {"type": "newest", "size": 20})["albumList2"]["album"]
        names = [x["name"] for x in al]
        self.assertNotIn("旧专", names)

    def test_dir_id_and_get_music_directory(self):
        did = subsonic.make_dir_id("quark", "/音乐")
        self.assertEqual(subsonic.parse_dir_id(did), ("quark", "/音乐"))
        md = self.call_json("getMusicDirectory", {"id": did})["directory"]
        self.assertTrue(md["isDir"])
        self.assertIsInstance(md["child"], list)
        # 只有 1 首 mp3 的子目录测试：为 aliyun 建一级目录或验证根列表
        md_root = self.call_json("getMusicDirectory", {"id": "quark"})["directory"]
        self.assertIsInstance(md_root["child"], list)
        root = self.call_xml("getMusicDirectory", {"id": "quark"})
        self.assertIsNotNone(root.find(f"{NS}directory"))

    def test_playlist_lifecycle(self):
        cp = self.call_json("createPlaylist", {"name": "我的歌单", "songId": ["quark_f1", "quark_f2"]})
        pl = cp["playlist"]
        pid = pl["id"]
        self.assertEqual(pl["songCount"], 2)
        self.assertIsInstance(pl["entry"], list)

        # update: 加一首再删第 0 个
        self.call_json("updatePlaylist", {"playlistId": pid, "songIdToAdd": "aliyun_f3", "songIndexToRemove": "0"})
        g = self.call_json("getPlaylist", {"id": pid})["playlist"]
        self.assertIsInstance(g["entry"], list)
        self.assertEqual([e["id"] for e in g["entry"]], ["quark_f2", "aliyun_f3"])

        # XML 检查 playlist 子节点是 entry
        rx = self.call_xml("getPlaylist", {"id": pid})
        pl_el = rx.find(f"{NS}playlist")
        self.assertEqual(len(pl_el.findall(f"{NS}entry")), 2)

        l1 = self.call_json("getPlaylists")["playlists"]["playlist"]
        self.assertIsInstance(l1, list)
        self.call_json("deletePlaylist", {"id": pid})
        l2 = self.call_json("getPlaylists")["playlists"]["playlist"]
        self.assertEqual(l2, [])

    def test_star_rating_scrobble(self):
        self.call_json("star", {"artistId": "ar_jay"})
        s = self.call_json("getStarred2")["starred2"]
        self.assertIsInstance(s["song"], list)
        self.assertEqual(len(s["song"]), 2)  # 不含 missing=1 的丢失歌
        self.call_json("unstar", {"id": ["quark_f1", "quark_f2"]})
        s2 = self.call_json("getStarred2")["starred2"]
        self.assertEqual(s2.get("song", []), [])

        self.call_json("setRating", {"id": "quark_f1", "rating": 4})
        c = db.connect(self.db_path)
        row = c.execute("SELECT rating, play_count FROM tracks WHERE id='quark_f1'").fetchone()
        self.assertEqual(row["rating"], 4)
        c.close()

        self.call_json("scrobble", {"id": "quark_f1", "submission": "true"})
        self.call_json("scrobble", {"id": "quark_f1", "submission": "false"})
        c = db.connect(self.db_path)
        row = c.execute("SELECT play_count FROM tracks WHERE id='quark_f1'").fetchone()
        self.assertEqual(row["play_count"], 1)
        c.close()

    def test_lyrics_and_opensubsonic(self):
        ly = self.call_json("getLyricsBySongId", {"id": "quark_f1"})
        sl = ly["lyricsList"]["structuredLyrics"]
        self.assertEqual(len(sl), 1)
        self.assertTrue(sl[0]["synced"])
        self.assertEqual(sl[0]["line"][0]["value"], "故事的小黄花")
        self.assertEqual(sl[0]["line"][0]["start"], 1200)

        ly2 = self.call_json("getLyrics", {"artist": "周杰伦", "title": "晴天"})["lyrics"]
        self.assertIn("故事的小黄花", ly2["value"])
        root = self.call_xml("getLyrics", {"artist": "周杰伦", "title": "晴天"})
        l_el = root.find(f"{NS}lyrics")
        self.assertIn("故事的小黄花", l_el.text)

        ex = self.call_json("getOpenSubsonicExtensions")
        self.assertIsInstance(ex["openSubsonicExtensions"], list)
        exx = self.call_xml("getOpenSubsonicExtensions")
        self.assertIsNotNone(exx.find(f"{NS}openSubsonicExtensions"))

    def test_stream_and_cover_stream(self):
        r = subsonic.dispatch("stream", dict(self.auth, id="quark_f1"))
        self.assertIsNotNone(r.stream)
        self.assertEqual(r.stream["kind"], "audio")
        self.assertEqual(r.stream["track_id"], "quark_f1")

        r2 = subsonic.dispatch("stream", dict(self.auth, id="not_exist"))
        self.assertEqual(r2.status, 404)

        c = subsonic.dispatch("getCoverArt", dict(self.auth, id="al_yhm", size="200"))
        self.assertEqual(c.stream["kind"], "cover")
        self.assertEqual(c.stream["cover_id"], "al_yhm")

    def test_getjson_default_is_xml(self):
        # 不传 f 参数默认 XML
        r = subsonic.dispatch("ping", dict(self.auth))
        self.assertIn("xml", r.content_type)


if __name__ == "__main__":
    unittest.main()
