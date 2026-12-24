"""Subsonic 协议层对抗性测试（dev-subsonic-2 补充）。

覆盖点（对 app/subsonic.py 的实现做对抗性验证）：
- XML/JSON 双格式解析与等价性
- 特殊字符（<>& 与中文）在 XML 属性/文本节点中的转义
- 多值参数（list 与逗号分隔 str）
- 1 个 / 0 个元素时 JSON 列表仍是数组
- OpenSubsonic songLyrics 格式（LRC 多时间标签拆分、纯文本 synced=false）
- 未授权 code=40、错误码 10/60/70
- 歌单增删改查顺序、去重追加、索引移除重排
- artistId / albumId / 多 id 收藏
- 分页边界（size 上限、offset 越界、负值钳制）
- missing=1 的曲目全量排除
- 与 library.dir_id 的目录 ID 互通
"""
from __future__ import annotations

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

from app import db, library, subsonic

NS = "{http://subsonic.org/restapi}"


def _insert(con, row: dict) -> None:
    cols = [
        "id", "provider", "fid", "name", "path", "parent_path", "ext", "size",
        "title", "artist", "album", "artist_id", "album_id", "track_no", "year",
        "genre", "duration", "bitrate", "suffix", "content_type", "cover_id",
        "starred", "rating", "play_count", "last_played", "lyrics", "added_at", "missing",
    ]
    values = [row.get(c) for c in cols]
    sql = f"INSERT INTO tracks ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})"
    con.execute(sql, values)


class SubsonicExtraTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "extra.db"
        con = db.connect(self.db_path)
        con.executescript(db.SCHEMA_SQL)
        now = int(time.time())

        rows = [
            # 周杰伦：中文、双曲目专辑、1 首 starred+rating+LRC
            dict(id="quark_t1", provider="quark", fid="q1", name="周杰伦 - 晴天.flac",
                 path="/音乐/叶惠美/周杰伦 - 晴天.flac", parent_path="/音乐/叶惠美", ext=".flac",
                 size=30_000_000, title="晴天", artist="周杰伦", album="叶惠美",
                 artist_id="ar_jay", album_id="al_yhm", track_no=1, year=2003, genre="流行",
                 duration=269.0, bitrate=900, suffix="flac", content_type="audio/flac",
                 cover_id="quark_t1", starred=now - 100, rating=5, play_count=12,
                 last_played=now - 50,
                 lyrics="[00:01.20][00:03.50]故事的小黄花\n[00:05.000]从出生那年就飘着",
                 added_at=now - 10000, missing=0),
            dict(id="quark_t2", provider="quark", fid="q2", name="周杰伦 - 以父之名.flac",
                 path="/音乐/叶惠美/周杰伦 - 以父之名.flac", parent_path="/音乐/叶惠美", ext=".flac",
                 size=28_000_000, title="以父之名", artist="周杰伦", album="叶惠美",
                 artist_id="ar_jay", album_id="al_yhm", track_no=2, year=2003, genre="流行",
                 duration=230.0, bitrate=950, suffix="flac", content_type="audio/flac",
                 cover_id="quark_t2", starred=0, rating=0, play_count=3, last_played=0,
                 lyrics="", added_at=now - 9000, missing=0),
            # 单曲专辑：Leah & Co，特殊字符
            dict(id="aliyun_t3", provider="quark", fid="a3", name="Leah - Nothin' <&>.mp3",
                 path="/Music/Single/Leah - Nothin' <&>.mp3", parent_path="/Music/Single", ext=".mp3",
                 size=8_000_000, title="Nothin' <&>", artist="Leah & Co", album="Single",
                 artist_id="ar_leah", album_id="al_sg", track_no=1, year=2020, genre="Rock",
                 duration=201.0, bitrate=320, suffix="mp3", content_type="audio/mpeg",
                 cover_id="aliyun_t3", starred=0, rating=3, play_count=7, last_played=0,
                 lyrics="第一行\n第二行", added_at=now - 8000, missing=0),
            # AB&<Band>：两曲目专辑，含特殊字符与 & 流派
            dict(id="aliyun_t4", provider="quark", fid="a4", name="AB - Song & Dance <Remix>.flac",
                 path="/Music/Live <&> Album/AB - Song & Dance <Remix>.flac",
                 parent_path="/Music/Live <&> Album", ext=".flac",
                 size=25_000_000, title="Song & Dance <Remix>", artist="AB&<Band>",
                 album="Live <&> Album", artist_id="ar_band", album_id="al_live", track_no=1,
                 year=2021, genre="Pop & Rock", duration=310.0, bitrate=880, suffix="flac",
                 content_type="audio/flac", cover_id="aliyun_t4", starred=0, rating=0,
                 play_count=1, last_played=0, lyrics="", added_at=now - 7000, missing=0),
            dict(id="aliyun_t5", provider="quark", fid="a5", name="AB - 第二首歌.flac",
                 path="/Music/Live <&> Album/AB - 第二首歌.flac",
                 parent_path="/Music/Live <&> Album", ext=".flac",
                 size=26_000_000, title="第二首歌", artist="AB&<Band>", album="Live <&> Album",
                 artist_id="ar_band", album_id="al_live", track_no=2, year=2021, genre="Pop & Rock",
                 duration=300.0, bitrate=890, suffix="flac", content_type="audio/flac",
                 cover_id="aliyun_t5", starred=0, rating=0, play_count=4, last_played=0,
                 lyrics="", added_at=now - 6000, missing=0),
            # 已丢失曲目：任何列表都不应出现
            dict(id="quark_gone", provider="quark", fid="qg", name="已丢失.mp3",
                 path="/音乐/旧专/已丢失.mp3", parent_path="/音乐/旧专", ext=".mp3",
                 size=1_000, title="已丢失", artist="旧歌手", album="旧专",
                 artist_id="ar_gone", album_id="al_gone", track_no=1, year=1999, genre="Old",
                 duration=60.0, bitrate=128, suffix="mp3", content_type="audio/mpeg",
                 cover_id="quark_gone", starred=1, rating=0, play_count=0, last_played=0,
                 lyrics="", added_at=now - 20000, missing=1),
        ]
        for r in rows:
            _insert(con, r)
        con.commit()
        con.close()

        self._orig_connect = db.connect

        def _test_conn(*a, **kw):
            return self._orig_connect(self.db_path)

        self.cfg = {
            "server": {"username": "admin", "password": "secret123"},
            "providers": {"active": "quark", "quark": {"enabled": True}, "aliyun": {"enabled": False}},
            "scan": {"audio_formats": [".flac", ".mp3"], "roots": {"quark": ["/音乐"], "aliyun": ["/Music"]}},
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

    # ---- 通用调用 ---------------------------------------------------------
    def call_json(self, ep, extra=None):
        params = dict(self.auth, f="json")
        if extra:
            params.update(extra)
        r = subsonic.dispatch(ep, params)
        self.assertEqual(r.status, 200, f"{ep} -> {r.status}")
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
        self.assertEqual(root.attrib.get("status"), "ok", f"{ep} xml failed")
        return root

    # ======================================================================
    def test_xml_special_char_escaping(self):
        al = self.call_json("getAlbum", {"id": "al_sg"})["album"]
        s = al["song"][0]
        self.assertEqual(s["title"], "Nothin' <&>")
        self.assertEqual(s["artist"], "Leah & Co")

        root = self.call_xml("getAlbum", {"id": "al_sg"})
        song = root.find(f"{NS}album/{NS}song")
        self.assertEqual(song.attrib["title"], "Nothin' <&>")
        self.assertEqual(song.attrib["artist"], "Leah & Co")

        # 文本节点转义：流派含 &
        root = self.call_xml("getGenres")
        texts = [g.text for g in root.findall(f"{NS}genres/{NS}genre")]
        self.assertIn("Pop & Rock", texts)

        # JSON 里流派文本原样
        gs = self.call_json("getGenres")["genres"]["genre"]
        self.assertIn("Pop & Rock", [g["value"] for g in gs])

        # 搜索特殊字符标题
        sr = self.call_json("search3", {"query": "Nothin' <&>"})["searchResult3"]
        self.assertEqual(len(sr["song"]), 1)
        self.assertEqual(sr["song"][0]["id"], "aliyun_t3")

    def test_json_lists_always_arrays(self):
        # 单曲专辑 song 仍是 list
        al = self.call_json("getAlbum", {"id": "al_sg"})["album"]
        self.assertIsInstance(al["song"], list)
        self.assertEqual(len(al["song"]), 1)

        # 空歌单列表仍是数组
        pls = self.call_json("getPlaylists")["playlists"]["playlist"]
        self.assertIsInstance(pls, list)
        self.assertEqual(pls, [])

        # starred 三个列表都是数组（artist/album/song）
        st = self.call_json("getStarred2")["starred2"]
        for k in ("artist", "album", "song"):
            self.assertIsInstance(st[k], list)
        self.assertEqual(len(st["song"]), 1)  # 只有 quark_t1 starred 且 missing=0

        # getIndexes：index 数组，每个 index 内 artist 数组
        idx = self.call_json("getIndexes")["indexes"]["index"]
        self.assertIsInstance(idx, list)
        self.assertTrue(all(isinstance(i["artist"], list) for i in idx))

        # 空结果：search3 空 query
        sr = self.call_json("search3", {"query": ""})["searchResult3"]
        self.assertEqual(sr["artist"], [])
        self.assertEqual(sr["album"], [])
        self.assertEqual(sr["song"], [])

        # 空 nowPlaying
        np_ = self.call_json("getNowPlaying")["nowPlaying"]["entry"]
        self.assertIsInstance(np_, list)

    def test_multi_value_params(self):
        # list 形式
        cp = self.call_json("createPlaylist", {"name": "list形式", "songId": ["quark_t1", "quark_t2"]})
        self.assertEqual(cp["playlist"]["songCount"], 2)

        # 逗号分隔 str 形式
        cp2 = self.call_json("createPlaylist", {"name": "逗号形式", "songId": "quark_t1,quark_t2,aliyun_t3"})
        self.assertEqual(cp2["playlist"]["songCount"], 3)

        # star 多 id list；unstar 逗号分隔
        self.call_json("star", {"id": ["quark_t2", "aliyun_t3"]})
        st = self.call_json("getStarred2")["starred2"]["song"]
        self.assertEqual({s["id"] for s in st}, {"quark_t1", "quark_t2", "aliyun_t3"})
        self.call_json("unstar", {"id": "quark_t2,aliyun_t3"})
        st = self.call_json("getStarred2")["starred2"]["song"]
        self.assertEqual([s["id"] for s in st], ["quark_t1"])

        # setRating / scrobble 多 id
        self.call_json("setRating", {"id": ["quark_t1", "quark_t2"], "rating": 2})
        self.call_json("scrobble", {"id": "quark_t1,quark_t2", "submission": "true"})
        con = db.connect(self.db_path)
        for tid in ("quark_t1", "quark_t2"):
            row = con.execute("SELECT rating, play_count FROM tracks WHERE id=?", (tid,)).fetchone()
            self.assertEqual(row["rating"], 2)
            self.assertGreaterEqual(row["play_count"], 1)
        con.close()

    def test_auth_and_error_codes(self):
        # 未授权 code=40（JSON 与 XML）
        r = subsonic.dispatch("ping", {"u": "admin", "p": "wrong", "f": "json"})
        obj = json.loads(r.body)["subsonic-response"]
        self.assertEqual(obj["status"], "failed")
        self.assertEqual(obj["error"]["code"], 40)

        r2 = subsonic.dispatch("ping", {"u": "admin", "p": "wrong", "f": "xml"})
        root = ET.fromstring(r2.body)
        self.assertEqual(root.attrib["status"], "failed")
        self.assertEqual(root.find(f"{NS}error").attrib["code"], "40")

        # token/salt 错误
        self.assertIsNotNone(subsonic.check_auth({"u": "admin", "token": "deadbeef", "salt": "s"}))

        # 未知端点 code=70
        r3 = subsonic.dispatch("notarealendpoint", dict(self.auth, f="json"))
        self.assertEqual(json.loads(r3.body)["subsonic-response"]["error"]["code"], 70)
        # jukeboxControl code=70
        r4 = subsonic.dispatch("jukeboxControl", dict(self.auth, f="json"))
        self.assertEqual(json.loads(r4.body)["subsonic-response"]["error"]["code"], 70)

        # 缺少参数 code=10
        for ep, extra in (("getAlbum", {}), ("getMusicDirectory", {}),
                          ("createPlaylist", {}), ("updatePlaylist", {}),
                          ("deletePlaylist", {}), ("getPlaylist", {}),
                          ("getLyricsBySongId", {}), ("stream", {})):
            rr = subsonic.dispatch(ep, dict(self.auth, f="json", **(extra or {})))
            self.assertEqual(json.loads(rr.body)["subsonic-response"]["error"]["code"], 10, ep)

        # 媒体不存在 code=60
        for ep, extra in (("getAlbum", {"id": "al_nope"}), ("getArtist", {"id": "ar_nope"}),
                          ("getMusicDirectory", {"id": "dir_!!!"})):
            rr = subsonic.dispatch(ep, dict(self.auth, f="json", **extra))
            self.assertEqual(json.loads(rr.body)["subsonic-response"]["error"]["code"], 60, ep)

        # jsonp + callback
        rj = subsonic.dispatch("ping", dict(self.auth, f="jsonp", callback="myCb"))
        self.assertIn("javascript", rj.content_type)
        self.assertTrue(rj.body.startswith(b"myCb({"))

        # 默认 XML
        self.assertIn("xml", subsonic.dispatch("ping", dict(self.auth)).content_type)

    def test_playlist_crud_order(self):
        cp = self.call_json("createPlaylist", {"name": "顺序", "songId": ["quark_t1", "quark_t2"]})
        pid = cp["playlist"]["id"]
        self.assertEqual([e["id"] for e in cp["playlist"]["entry"]], ["quark_t1", "quark_t2"])

        # 追加去重：重复加 quark_t2 应被忽略，aliyun_t3 追加
        cp2 = self.call_json("createPlaylist", {"playlistId": pid, "songId": ["quark_t2", "aliyun_t3"]})
        self.assertEqual([e["id"] for e in cp2["playlist"]["entry"]],
                         ["quark_t1", "quark_t2", "aliyun_t3"])

        # updatePlaylist：改名 + comment + public + add + remove 索引
        self.call_json("updatePlaylist", {
            "playlistId": pid, "name": "新名字", "comment": "备注 <&>", "public": "true",
            "songIdToAdd": ["aliyun_t4"], "songIndexToRemove": ["0"],
        })
        g = self.call_json("getPlaylist", {"id": pid})["playlist"]
        self.assertEqual(g["name"], "新名字")
        self.assertEqual(g["comment"], "备注 <&>")
        self.assertTrue(g["public"])
        self.assertEqual([e["id"] for e in g["entry"]], ["quark_t2", "aliyun_t3", "aliyun_t4"])

        # XML 子节点是 entry 且属性转义
        root = self.call_xml("getPlaylist", {"id": pid})
        entries = root.findall(f"{NS}playlist/{NS}entry")
        self.assertEqual(len(entries), 3)
        self.assertEqual(root.find(f"{NS}playlist").attrib["comment"], "备注 <&>")

        # getPlaylists 不含 entry、含 songCount（当前库中只有 1 个歌单）
        pls = self.call_json("getPlaylists")["playlists"]["playlist"]
        self.assertEqual(len(pls), 1)
        self.assertNotIn("entry", pls[0])

        # deletePlaylist：删除后该歌单消失（此时还有另外两个测试歌单）
        self.call_json("deletePlaylist", {"id": pid})
        pls_after = self.call_json("getPlaylists")["playlists"]["playlist"]
        self.assertNotIn(pid, [p["id"] for p in pls_after])

    def test_star_album_artist(self):
        self.call_json("star", {"artistId": "ar_jay"})
        st = self.call_json("getStarred2")["starred2"]
        self.assertEqual({s["id"] for s in st["song"]}, {"quark_t1", "quark_t2"})
        self.assertEqual(st["artist"], [{"id": "ar_jay", "name": "周杰伦", "albumCount": 1}])

        self.call_json("unstar", {"albumId": "al_yhm"})
        self.assertEqual(self.call_json("getStarred2")["starred2"]["song"], [])

        self.call_json("star", {"albumId": "al_live"})
        st = self.call_json("getStarred2")["starred2"]
        self.assertEqual({s["id"] for s in st["song"]}, {"aliyun_t4", "aliyun_t5"})
        self.assertEqual(st["album"][0]["id"], "al_live")
        self.call_json("unstar", {"albumId": "al_live"})

    def test_rating_scrobble_nowplaying(self):
        # 评分钳制 0..5
        self.call_json("setRating", {"id": "quark_t1", "rating": "9"})
        con = db.connect(self.db_path)
        self.assertEqual(con.execute("SELECT rating FROM tracks WHERE id='quark_t1'").fetchone()["rating"], 5)
        con.close()
        self.call_json("setRating", {"id": "quark_t1", "rating": "-3"})
        con = db.connect(self.db_path)
        self.assertEqual(con.execute("SELECT rating FROM tracks WHERE id='quark_t1'").fetchone()["rating"], 0)
        con.close()

        # scrobble submission=false 只更新 last_played 不累加
        self.call_json("scrobble", {"id": "quark_t2", "submission": "false"})
        con = db.connect(self.db_path)
        row = con.execute("SELECT play_count, last_played FROM tracks WHERE id='quark_t2'").fetchone()
        self.assertEqual(row["play_count"], 3)
        self.assertGreater(row["last_played"], 0)
        con.close()

        # nowPlaying 应有 quark_t2
        np_ = self.call_json("getNowPlaying")["nowPlaying"]["entry"]
        ids = [e["id"] for e in np_]
        self.assertIn("quark_t2", ids)
        self.assertNotIn("quark_gone", ids)

    def test_lyrics_variants(self):
        # LRC 多时间标签拆行
        sl = self.call_json("getLyricsBySongId", {"id": "quark_t1"})["lyricsList"]["structuredLyrics"]
        self.assertEqual(len(sl), 1)
        self.assertTrue(sl[0]["synced"])
        lines = sl[0]["line"]
        self.assertEqual([(l["value"], l["start"]) for l in lines],
                         [("故事的小黄花", 1200), ("故事的小黄花", 3500), ("从出生那年就飘着", 5000)])
        self.assertEqual(sl[0]["displayArtist"], "周杰伦")
        self.assertEqual(sl[0]["lang"], "zh")

        # 纯文本 → synced=false，line 不带 start
        sl2 = self.call_json("getLyricsBySongId", {"id": "aliyun_t3"})["lyricsList"]["structuredLyrics"]
        self.assertFalse(sl2[0]["synced"])
        self.assertEqual(sl2[0]["line"], [{"value": "第一行"}, {"value": "第二行"}])

        # 无歌词 → 空数组
        sl3 = self.call_json("getLyricsBySongId", {"id": "quark_t2"})["lyricsList"]["structuredLyrics"]
        self.assertEqual(sl3, [])

        # getLyrics 文本节点
        ly = self.call_json("getLyrics", {"artist": "周杰伦", "title": "晴天"})["lyrics"]
        self.assertIn("故事的小黄花", ly["value"])
        self.assertEqual(ly["artist"], "周杰伦")
        self.assertEqual(ly["lang"], "zh")
        root = self.call_xml("getLyrics", {"artist": "周杰伦", "title": "晴天"})
        l_el = root.find(f"{NS}lyrics")
        self.assertIn("故事的小黄花", l_el.text or "")

        # 找不到 → 空 lyrics 对象，不报错
        ly2 = self.call_json("getLyrics", {"artist": "不存在", "title": "不存在"})["lyrics"]
        self.assertEqual(ly2, {})

    def test_directory_ids_interop(self):
        # 与 library.dir_id 互通
        for path in ("/音乐", "/音乐/叶惠美", "/Music/Live <&> Album"):
            lid = library.dir_id("quark" if path.startswith("/音乐") else "aliyun", path)
            self.assertEqual(subsonic.make_dir_id(
                "quark" if path.startswith("/音乐") else "aliyun", path), lid)
            self.assertEqual(subsonic.parse_dir_id(lid), ("quark" if path.startswith("/音乐") else "aliyun", path))

        # getMusicDirectory 识别 library 生成的 dir id
        lid = library.dir_id("quark", "/音乐/叶惠美")
        md = self.call_json("getMusicDirectory", {"id": lid})["directory"]
        self.assertTrue(md["isDir"])
        self.assertEqual(md["name"], "叶惠美")
        self.assertEqual(len(md["child"]), 2)

        # musicFolder id
        root = self.call_json("getMusicDirectory", {"id": "quark"})["directory"]
        self.assertTrue(root["isDir"])
        self.assertIsInstance(root["child"], list)
        self.assertTrue(all(c["isDir"] for c in root["child"] if c.get("isDir") is not False))

        # album id / artist id / track id 兜底
        al = self.call_json("getMusicDirectory", {"id": "al_yhm"})["directory"]
        self.assertEqual(len(al["child"]), 2)
        ar = self.call_json("getMusicDirectory", {"id": "ar_band"})["directory"]
        self.assertGreaterEqual(len(ar["child"]), 1)
        tk = self.call_json("getMusicDirectory", {"id": "aliyun_t3"})["directory"]
        self.assertEqual(tk["child"][0]["id"], "aliyun_t3")

    def test_search_pagination_and_filters(self):
        sr = self.call_json("search3", {"query": "周杰伦"})["searchResult3"]
        self.assertEqual([a["id"] for a in sr["artist"]], ["ar_jay"])
        self.assertEqual(len(sr["song"]), 2)

        # 分页
        p1 = self.call_json("search3", {"query": "周杰伦", "songCount": 1, "songOffset": 0})["searchResult3"]
        self.assertEqual(len(p1["song"]), 1)
        p2 = self.call_json("search3", {"query": "周杰伦", "songCount": 1, "songOffset": 1})["searchResult3"]
        self.assertEqual(len(p2["song"]), 1)
        self.assertNotEqual(p1["song"][0]["id"], p2["song"][0]["id"])

        # musicFolderId 过滤：周杰伦 只在 quark
        pq = self.call_json("search3", {"query": "周杰伦", "musicFolderId": "aliyun"})["searchResult3"]
        self.assertEqual(pq["song"], [])
        self.assertEqual(pq["artist"], [])
        pf = self.call_json("search3", {"query": "周杰伦", "musicFolderId": "quark"})["searchResult3"]
        self.assertEqual(len(pf["song"]), 2)

        # 多词 AND
        andq = self.call_json("search3", {"query": "Nothin Co"})["searchResult3"]
        self.assertEqual(len(andq["song"]), 1)

    def test_albumlist_wrappers_and_pagination(self):
        l2 = self.call_json("getAlbumList2", {"type": "alphabeticalByName", "size": 10})["albumList2"]
        self.assertIsInstance(l2["album"], list)
        self.assertGreaterEqual(len(l2["album"]), 3)
        # 每个 album 都有 isDir
        self.assertTrue(all(a.get("isDir") for a in l2["album"]))
        self.assertNotIn("al_gone", [a["id"] for a in l2["album"]])

        l1 = self.call_json("getAlbumList", {"type": "newest", "size": 10})["albumList"]
        self.assertIsInstance(l1["album"], list)
        self.assertNotIn("al_gone", [a["id"] for a in l1["album"]])

        # size 钳制：0 → 1，超大 → 500（这里数据集小，只验证不报错且 >= 1）
        s0 = self.call_json("getAlbumList2", {"type": "newest", "size": "0"})["albumList2"]["album"]
        self.assertEqual(len(s0), 1)
        sbig = self.call_json("getAlbumList2", {"type": "newest", "size": "999999"})["albumList2"]["album"]
        self.assertEqual(len(sbig), 3)

        # offset 越界 → 空数组
        so = self.call_json("getAlbumList2", {"type": "newest", "size": 10, "offset": "999"})["albumList2"]["album"]
        self.assertEqual(so, [])

        # genre 过滤
        sg = self.call_json("getAlbumList2", {"type": "newest", "genre": "流行"})["albumList2"]["album"]
        self.assertEqual([a["id"] for a in sg], ["al_yhm"])

        # byGenre 类型不报错
        self.call_json("getAlbumList2", {"type": "byGenre", "genre": "流行", "size": 10})

    def test_genres_and_songs_by_genre(self):
        gs = self.call_json("getGenres")["genres"]["genre"]
        # 排序为 COLLATE NOCASE：ASCII 在前、中文在后
        self.assertEqual(sorted(g["value"] for g in gs), ["Pop & Rock", "Rock", "流行"])
        self.assertIn("Pop & Rock", [g["value"] for g in gs])
        self.assertEqual(gs[0]["songCount"], 2)
        root = self.call_xml("getGenres")
        self.assertEqual(sorted(g.text for g in root.findall(f"{NS}genres/{NS}genre")), ["Pop & Rock", "Rock", "流行"])

        sbg = self.call_json("getSongsByGenre", {"genre": "流行", "count": 10})["songsByGenre"]["song"]
        self.assertEqual([s["id"] for s in sbg], ["quark_t1", "quark_t2"])
        # 缺失 genre → code 10
        r = subsonic.dispatch("getSongsByGenre", dict(self.auth, f="json"))
        self.assertEqual(json.loads(r.body)["subsonic-response"]["error"]["code"], 10)

    def test_indexes_and_artists_grouping(self):
        idx = self.call_json("getIndexes")["indexes"]["index"]
        names = {i["name"] for i in idx}
        self.assertIn("A", names)  # AB&<Band>
        self.assertIn("L", names)  # Leah & Co
        self.assertIn("#", names)  # 周杰伦
        for i in idx:
            self.assertIsInstance(i["artist"], list)

        arts = self.call_json("getArtists")["artists"]["index"]
        self.assertEqual({i["name"] for i in arts}, {"A", "L", "#"})

        # musicFolderId 过滤（当前激活网盘是 quark；非激活网盘 musicFolderId 应过滤为空）
        arts_q = self.call_json("getArtists", {"musicFolderId": "quark"})["artists"]["index"]
        flat = [a["name"] for i in arts_q for a in i["artist"]]
        self.assertEqual(sorted(flat), sorted(["AB&<Band>", "Leah & Co", "周杰伦"]))
        arts_a = self.call_json("getArtists", {"musicFolderId": "aliyun"})["artists"]["index"]
        self.assertEqual(arts_a, [])

        # getArtist 含 album 列表
        ar = self.call_json("getArtist", {"id": "ar_band"})["artist"]
        self.assertEqual(ar["name"], "AB&<Band>")
        self.assertEqual(ar["albumCount"], 1)
        self.assertEqual(len(ar["album"]), 1)
        self.assertEqual(ar["album"][0]["id"], "al_live")

    def test_user_folder_and_misc_endpoints(self):
        u = self.call_json("getUser")["user"]
        self.assertEqual(u["folder"], [1])
        self.assertTrue(u["streamRole"])
        self.assertTrue(u["downloadRole"])
        self.assertTrue(u["adminRole"])
        self.assertFalse(u["uploadRole"])
        root = self.call_xml("getUser")
        self.assertIsNotNone(root.find(f"{NS}user/{NS}folder"))

        us = self.call_json("getUsers")["users"]["user"]
        self.assertIsInstance(us, list)
        self.assertEqual(us[0]["username"], "admin")

        self.assertTrue(self.call_json("getLicense")["license"]["valid"])
        mf = self.call_json("getMusicFolders")["musicFolders"]["musicFolder"]
        self.assertEqual(len(mf), 1)
        self.assertEqual(mf[0]["id"], "quark")

        # OpenSubsonic 扩展
        ex = self.call_json("getOpenSubsonicExtensions")["openSubsonicExtensions"]
        self.assertEqual([e["name"] for e in ex], ["formPost", "songLyrics"])
        exx = self.call_xml("getOpenSubsonicExtensions")
        ext_els = exx.findall(f"{NS}openSubsonicExtensions/{NS}openSubsonicExtension")
        self.assertEqual([e.attrib["name"] for e in ext_els], ["formPost", "songLyrics"])

        # 空列表端点
        self.assertEqual(self.call_json("getShares")["shares"]["share"], [])
        self.assertEqual(self.call_json("getPodcasts")["podcasts"]["channel"], [])
        self.assertEqual(self.call_json("getNewestPodcasts")["newestPodcasts"]["episode"], [])

        # artistInfo / albumInfo 基础结构
        ai = self.call_json("getArtistInfo2", {"id": "ar_jay"})["artistInfo2"]
        self.assertIsInstance(ai.get("similarArtist", []), list)
        self.assertIn("biography", ai)
        ab = self.call_json("getAlbumInfo", {"id": "al_yhm"})["albumInfo"]
        self.assertIsInstance(ab, dict)
        self.call_json("getAlbumInfo2", {"id": "al_yhm"})

        # 随机与相似与 top
        self.assertEqual(len(self.call_json("getRandomSongs", {"size": 2})["randomSongs"]["song"]), 2)
        tops = self.call_json("getTopSongs", {"count": 50})["topSongs"]["song"]
        self.assertEqual(tops[0]["id"], "quark_t1")  # play_count 12 最大
        sim = self.call_json("getSimilarSongs2", {"id": "quark_t1", "size": 5})["similarSongs2"]["song"]
        self.assertIsInstance(sim, list)

    def test_missing_track_fully_excluded(self):
        self.assertEqual(self.call_json("search3", {"query": "已丢失"})["searchResult3"]["song"], [])
        r = subsonic.dispatch("getAlbum", dict(self.auth, f="json", id="al_gone"))
        self.assertEqual(json.loads(r.body)["subsonic-response"]["error"]["code"], 60)
        arts = self.call_json("getArtists")["artists"]["index"]
        flat = [a["name"] for i in arts for a in i["artist"]]
        self.assertNotIn("旧歌手", flat)
        # missing 曲目流式返回 404
        rr = subsonic.dispatch("stream", dict(self.auth, id="quark_gone"))
        self.assertEqual(rr.status, 404)

    def test_stream_cover_and_endpoint_normalization(self):
        # stream / download
        st = subsonic.dispatch("stream", dict(self.auth, id="quark_t1", maxBitRate="320"))
        self.assertEqual(st.stream["kind"], "audio")
        self.assertEqual(st.stream["track_id"], "quark_t1")
        self.assertEqual(st.stream["max_bit_rate"], 320)
        self.assertFalse(st.stream["is_download"])

        dl = subsonic.dispatch("download", dict(self.auth, id="quark_t1"))
        self.assertTrue(dl.stream["is_download"])

        # getCoverArt：track / album / artist 三种 id 原样透传
        for cid in ("quark_t1", "al_yhm", "ar_jay"):
            c = subsonic.dispatch("getCoverArt", dict(self.auth, id=cid, size="200"))
            self.assertEqual(c.stream["kind"], "cover")
            self.assertEqual(c.stream["cover_id"], cid)
            self.assertEqual(c.stream["size"], 200)

        # 端点归一化：大小写、.view 后缀、/rest/ 前缀
        self.assertEqual(subsonic.dispatch("PING", dict(self.auth, f="json")).status, 200)
        self.assertEqual(subsonic.dispatch("ping.view", dict(self.auth, f="json")).status, 200)
        self.assertEqual(subsonic.dispatch("rest/ping", dict(self.auth, f="json")).status, 200)
        self.assertEqual(subsonic.dispatch("/rest/getAlbum.view", dict(self.auth, f="json", id="al_sg")).status, 200)


if __name__ == "__main__":
    unittest.main()
