"""library / enrich 单元测试：FakeProvider + 临时 sqlite，完全离线。"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import config, db, enrich, library  # noqa: E402


def _cfg(formats=(".flac", ".mp3"), roots=None, read_tags=True):
    c = json.loads(json.dumps(config.DEFAULT_CONFIG))
    c["scan"]["audio_formats"] = list(formats)
    if roots is not None:
        c["scan"]["roots"] = roots
    c["scan"]["roots"]["quark"] = ["/音乐", "/Music"] if roots is None else roots["quark"]
    c["scan"]["read_tags"] = read_tags
    c["scan"]["concurrency"] = 4
    c["importer"]["imports_db"] = ""
    return c


class FakeProvider:
    """files: {path: (is_dir, size, mtime)}；dirs 由 path 推导。"""
    name = "quark"

    def __init__(self, files: dict, tags: dict | None = None, fail_roots=()):
        self.files = files
        self.tags = tags or {}
        self.fail_roots = set(fail_roots)
        self.tag_calls = 0
        self.list_calls = 0
        self.lock = threading.Lock()

    def _fid(self, path):
        return "f" + str(abs(hash(path)) % (10 ** 12))

    def find_fid(self, path):
        if path in self.fail_roots:
            raise RuntimeError("root fail " + path)
        if path == "/":
            return ""
        if path in self.files and self.files[path][0]:
            return self._fid(path)
        return None

    def list_dir(self, fid=""):
        self.list_calls += 1
        if fid == "":
            base = ""
        else:
            base = next((p for p in self.files if self._fid(p) == fid and self.files[p][0]), None)
            if base is None:
                raise RuntimeError("bad fid")
            if base in self.fail_roots:
                raise RuntimeError("root fail " + base)
        out = []
        seen = set()
        for p, (is_dir, size, mtime) in self.files.items():
            parent = os.path.dirname(p)
            if parent != base:
                continue
            name = os.path.basename(p)
            if name in seen:
                continue
            seen.add(name)
            out.append({"fid": self._fid(p), "name": name, "is_dir": is_dir, "size": size, "mtime": mtime})
        return out

    def get_tags_chunk(self, fid, size, max_bytes):
        with self.lock:
            self.tag_calls += 1
        for p in self.files:
            if self._fid(p) == fid and p in self.tags:
                return self.tags[p]
        return b""

    def download_url(self, fid):
        return "http://x/", {}


def _files(spec: dict):
    """spec: {path: (is_dir, size, mtime)}"""
    return spec


def build_tree(extra=None):
    f = {
        "/音乐": (True, 0, 0),
        "/音乐/歌单": (True, 0, 0),
        "/音乐/歌单/周杰伦": (True, 0, 0),
        "/音乐/歌单/周杰伦/周杰伦 - 晴天.flac": (False, 1000, 100),
        "/音乐/歌单/周杰伦/周杰伦 - 稻香.mp3": (False, 2000, 100),
        "/音乐/歌单/周杰伦/歌词.lrc": (False, 10, 100),
        "/音乐/歌单/周杰伦/cover.jpg": (False, 10, 100),
        "/音乐/歌单/周杰伦/视频.mp4": (False, 10, 100),
        "/音乐/歌单/周杰伦/文档.txt": (False, 10, 100),
        "/Music": (True, 0, 0),
        "/Music/以父之名-周杰伦.flac": (False, 3000, 100),
    }
    if extra:
        f.update(extra)
    return f

def make_flac_bytes(title="", artist="", album="", track="", cover=b"") -> bytes:
    """手工拼最小合法 FLAC：fLaC 魔数 + STREAMINFO + VORBIS_COMMENT (+ PICTURE)，再由 mutagen 读回验证。"""
    from mutagen.flac import StreamInfo, VCFLACDict as VComment, Picture
    hdr = (4096).to_bytes(2, "big") * 2 + (0).to_bytes(3, "big") * 2
    bits = (44100 << 44) | (2 << 41) | (16 << 36) | (44100 * 10)
    hdr += bits.to_bytes(8, "big") + b"\x00" * 16
    si = StreamInfo(hdr)
    vc = VComment()
    if title:
        vc["title"] = title
    if artist:
        vc["artist"] = artist
    if album:
        vc["album"] = album
    if track:
        vc["tracknumber"] = track
    blocks = [(0, si.write()), (4, vc.write())]
    if cover:
        pic = Picture()
        pic.type = 3
        pic.mime = "image/jpeg"
        pic.data = cover
        blocks.append((6, pic.write()))
    out = io.BytesIO()
    out.write(b"fLaC")
    for i, (bt, body) in enumerate(blocks):
        out.write(bytes([bt | (0x80 if i == len(blocks) - 1 else 0)]) + len(body).to_bytes(3, "big") + body)
    return out.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.dbp = os.path.join(self.tmp, "t.db")
        con = db.connect(self.dbp)
        con.executescript(db.SCHEMA_SQL)
        con.commit()
        con.close()
        self.p_conns = []
        for mod in (library, enrich):
            p = mock.patch.object(mod, "_conn", lambda dbp=self.dbp: db.connect(dbp))
            p.start()
            self.p_conns.append(p)
        self.p_cov = mock.patch.object(library, "COVERS_DIR", Path(self.tmp) / "covers")
        self.p_cov.start()
        self.p_cov2 = mock.patch.object(enrich, "COVERS_DIR", Path(self.tmp) / "covers")
        self.p_cov2.start()
        self.base_cfg = _cfg()
        p = mock.patch.object(config, "load_config", lambda: self.base_cfg)
        p.start()
        self.p_conns.append(p)

    def tearDown(self):
        for p in self.p_conns + [self.p_cov, self.p_cov2]:
            p.stop()

    def q(self, sql, *a):
        con = db.connect(self.dbp)
        try:
            return [dict(r) for r in con.execute(sql, a)]
        finally:
            con.close()

    def scan(self, provider, cfg=None):
        cfg = cfg or _cfg()
        # 单网盘模式：测试显式指定只扫 quark，同步把激活网盘设为 quark
        cfg.setdefault("providers", {})["active"] = "quark"
        with mock.patch.object(config, "load_config", lambda: cfg), \
                mock.patch.object(library, "get_provider", lambda p: provider), \
                mock.patch("app.enrich.wake_enrich_worker"):
            return library.scan_all(only_providers=["quark"])


class TestParse(unittest.TestCase):
    def test_nospace_dash_no_tag(self):
        r = library.parse_from_path("/Music/以父之名-周杰伦.flac")
        self.assertEqual((r["title"], r["artist"]), ("以父之名", "周杰伦"))

    def test_nospace_dash_with_tag_artist(self):
        r = library.parse_from_path("/Music/以父之名-周杰伦.flac", None, tag_artist="周杰伦")
        self.assertEqual((r["title"], r["artist"]), ("以父之名", "周杰伦"))

    def test_nospace_dash_tag_matches_left(self):
        r = library.parse_from_path("/Music/周杰伦-以父之名.flac", None, tag_artist="周杰伦")
        self.assertEqual((r["title"], r["artist"]), ("以父之名", "周杰伦"))

    def test_nospace_dash_parent_dir(self):
        r = library.parse_from_path("/音乐/歌单/周杰伦/晴天-周杰伦.flac")
        self.assertEqual((r["title"], r["artist"]), ("晴天", "周杰伦"))

    def test_spaced_dash(self):
        r = library.parse_from_path("/音乐/歌单/周杰伦/周杰伦 - 晴天.flac")
        self.assertEqual((r["title"], r["artist"]), ("晴天", "周杰伦"))

    def test_number_prefix(self):
        r = library.parse_from_path("/x/01. 晴天.mp3")
        self.assertEqual((r["title"], r["track_no"]), ("晴天", 1))
        r = library.parse_from_path("/x/03 - 稻香.flac")
        self.assertEqual((r["title"], r["artist"], r["track_no"]), ("稻香", "", 3))

    def test_en_dash_multi_artist(self):
        r = library.parse_from_path("/Music/谢兴阳 王翰闻 李知谦 – 海娃与三丫.mp3")
        self.assertEqual(r["title"], "海娃与三丫")
        self.assertIn("谢兴阳", r["artist"])

    def test_html_unescape(self):
        r = library.parse_from_path("/x/Jay - Don&#39;t Stop.flac")
        self.assertEqual(r["title"], "Don't Stop")

    def test_is_audio(self):
        self.assertTrue(library.is_audio_file("a.flac"))
        self.assertTrue(library.is_audio_file("a.MP3"))
        self.assertFalse(library.is_audio_file("a.lrc"))
        self.assertFalse(library.is_audio_file("a.mp4"))


class TestReadTags(unittest.TestCase):
    def test_flac(self):
        data = make_flac_bytes("晴天", "周杰伦", "叶惠美", "3/10")
        t = library.read_tags_from_bytes(data, ".flac")
        self.assertEqual(t["title"], "晴天")
        self.assertEqual(t["artist"], "周杰伦")
        self.assertEqual(t["album"], "叶惠美")
        self.assertEqual(t["track_no"], 3)
        self.assertGreater(t["duration"], 0)

    def test_garbage(self):
        t = library.read_tags_from_bytes(b"not audio", ".mp3")
        self.assertEqual(t["title"], "")

    def test_mislabeled_flac_as_mp3(self):
        data = make_flac_bytes("稻香", "周杰伦", "魔杰座", "3/10")
        t = library.read_tags_from_bytes(data, ".mp3")  # 扩展名错但魔数是 fLaC
        self.assertEqual((t["title"], t["artist"], t["album"]), ("稻香", "周杰伦", "魔杰座"))
        self.assertGreater(t["duration"], 0)

    def test_empty(self):
        self.assertEqual(library.read_tags_from_bytes(b"", ".flac")["title"], "")

    def test_truncated_flac_still_gets_tags(self):
        data = make_flac_bytes("晴天", "周杰伦", "叶惠美", "3/10", b"\xff\xd8cover")
        # 只保留前 4KB（PICTURE 块被截断）
        t = library.read_tags_from_bytes(data[:4096], ".flac")
        self.assertEqual((t["title"], t["artist"], t["album"]), ("晴天", "周杰伦", "叶惠美"))
        self.assertEqual(t["track_no"], 3)


class TestScan(Base):
    def test_scan_filters_and_parses(self):
        prov = FakeProvider(build_tree())
        res = self.scan(prov)
        self.assertTrue(res["ok"], res)
        rows = self.q("SELECT * FROM tracks ORDER BY path")
        self.assertEqual(len(rows), 3)
        exts = {r["ext"] for r in rows}
        self.assertEqual(exts, {".flac", ".mp3"})
        by = {r["path"]: r for r in rows}
        self.assertEqual((by["/Music/以父之名-周杰伦.flac"]["title"], by["/Music/以父之名-周杰伦.flac"]["artist"]),
                         ("以父之名", "周杰伦"))
        q = by["/音乐/歌单/周杰伦/周杰伦 - 晴天.flac"]
        self.assertEqual((q["title"], q["artist"], q["album"]), ("晴天", "周杰伦", "单曲合集"))
        self.assertEqual(q["tag_status"], "filename")
        self.assertEqual(q["id"], "quark_" + prov._fid("/音乐/歌单/周杰伦/周杰伦 - 晴天.flac"))
        self.assertEqual(len(q["artist_id"]), 19)
        self.assertTrue(q["artist_id"].startswith("ar_"))
        # browse 只含音乐
        tops = library.browse_dir()
        self.assertEqual([d["path"] for d in tops], ["/Music", "/音乐"])
        sub = library.browse_dir("/音乐")
        self.assertEqual([d["name"] for d in sub], ["歌单"])
        leaf = library.browse_dir("/音乐/歌单/周杰伦")
        self.assertEqual(sorted(d["kind"] for d in leaf), ["track", "track"])
        self.assertTrue(all(d["kind"] != "track" or d["ext"] in (".flac", ".mp3") for d in leaf))
        self.assertEqual(library.parse_dir_id(tops[0]["id"]), ("quark", "/Music"))

    def test_tags_read_and_cover(self):
        cover = b"\xff\xd8\xff\xe0fakejpeg"
        data = make_flac_bytes("七里香", "周杰伦", "七里香", "2/10", cover)
        tree = build_tree({"/音乐/歌单/周杰伦/周杰伦 - 晴天.flac": (False, 1000, 100)})
        prov = FakeProvider(tree, {"/音乐/歌单/周杰伦/周杰伦 - 晴天.flac": data})
        self.scan(prov)
        self.assertEqual(prov.tag_calls, 3)
        r = self.q("SELECT * FROM tracks WHERE path LIKE '%晴天%'")[0]
        self.assertEqual(r["title"], "七里香")
        self.assertEqual(r["album"], "七里香")
        self.assertEqual(r["track_no"], 2)
        self.assertEqual(r["tag_status"], "ok")
        self.assertEqual(r["cover_id"], r["id"])
        self.assertEqual(r["netease_cover_done"], 1)
        self.assertTrue(os.path.isfile(r["cover_path"]))
        self.assertEqual(r["album_id"], library.album_id_for("周杰伦", "七里香"))

    def test_incremental_skips_tags(self):
        prov = FakeProvider(build_tree())
        self.scan(prov)
        self.assertEqual(prov.tag_calls, 3)
        res = self.scan(prov)
        self.assertEqual(prov.tag_calls, 3)
        self.assertEqual(res["skipped"], 3)
        self.assertEqual(res["added"], 0)

    def test_incremental_keeps_user_data(self):
        prov = FakeProvider(build_tree())
        self.scan(prov)
        con = db.connect(self.dbp)
        con.execute("UPDATE tracks SET starred=1, rating=5, play_count=7 WHERE path LIKE '%晴天%'")
        con.commit()
        con.close()
        self.scan(prov)
        r = self.q("SELECT * FROM tracks WHERE path LIKE '%晴天%'")[0]
        self.assertEqual((r["starred"], r["rating"], r["play_count"]), (1, 5, 7))

    def test_root_failure_protects_missing(self):
        prov = FakeProvider(build_tree())
        self.scan(prov)
        # 文件从网盘消失，且 /Music 根目录拉取失败 -> 保留
        new_files = build_tree()
        del new_files["/Music/以父之名-周杰伦.flac"]
        del new_files["/音乐/歌单/周杰伦/周杰伦 - 晴天.flac"]
        prov2 = FakeProvider(new_files, fail_roots={"/Music"})
        res = self.scan(prov2)
        self.assertTrue(res["errors"], "应记录 root 失败")
        keep = self.q("SELECT missing FROM tracks WHERE path LIKE '/Music/%'")[0]["missing"]
        gone = self.q("SELECT missing FROM tracks WHERE path LIKE '%晴天%'")[0]["missing"]
        self.assertEqual(keep, 0)
        self.assertEqual(gone, 1)

    def test_roots_shrunk_marks_missing(self):
        prov = FakeProvider(build_tree())
        self.scan(prov)
        cfg = _cfg(roots={"quark": ["/音乐"]})
        res = self.scan(prov, cfg)
        self.assertEqual(self.q("SELECT missing FROM tracks WHERE path LIKE '/Music/%'")[0]["missing"], 1)
        self.assertEqual(self.q("SELECT missing FROM tracks WHERE path LIKE '/音乐/%'")[0]["missing"], 0)
        self.assertEqual(len(library.browse_dir()), 1)

    def test_read_tags_off(self):
        prov = FakeProvider(build_tree())
        self.scan(prov, _cfg(read_tags=False))
        self.assertEqual(prov.tag_calls, 0)
        self.assertEqual(self.q("SELECT tag_status FROM tracks WHERE path LIKE '%稻香%'")[0]["tag_status"], "filename")

    def test_query_tracks_whitelist(self):
        prov = FakeProvider(build_tree())
        self.scan(prov)
        con = db.connect(self.dbp)
        con.execute("INSERT INTO tracks(id,provider,fid,name,path,parent_path,ext,size,mtime,title,missing) "
                    "VALUES('x_1','quark','1','a.lrc','/音乐/a.lrc','/音乐','.lrc',1,1,'a',0)")
        con.commit()
        con.close()
        res = library.query_tracks(q="", page_size=50)
        self.assertEqual(res["total"], 3)
        res = library.query_tracks(fmt=".mp3")
        self.assertEqual(res["total"], 1)
        self.assertNotIn("lyrics", res["items"][0])

    def test_already_running(self):
        library._RUNNING = True
        try:
            r = library.scan_all()
        finally:
            library._RUNNING = False
        self.assertEqual(r, {"ok": False, "error": "扫描正在进行中", "already_running": True})

    def test_scan_status(self):
        prov = FakeProvider(build_tree())
        self.scan(prov)
        st = library.get_scan_status()
        self.assertFalse(st["running"])
        self.assertEqual(st["added"], 3)
        con = db.connect(self.dbp)
        saved = json.loads(con.execute("SELECT value FROM kv WHERE key='scan_status'").fetchone()[0])
        con.close()
        self.assertEqual(saved["added"], 3)


def _song(nid, name, artists, pic="", dt=0, album="专辑A"):
    return {"id": nid, "name": name, "artists": [{"id": 1, "name": a} for a in artists],
            "al": {"id": 1, "name": album, "picUrl": pic}, "dt": dt}


class FakeResp(io.BytesIO):
    def close(self):
        pass


def _mock_net(miss=False, detail_album="叶惠美", pic="http://img/x.jpg"):
    calls = []

    def urlopen(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        calls.append(url)
        if "search/get" in url:
            body = urllib.parse.unquote(req.data.decode()) if req.data else ""
            if miss:
                out = {"result": {"songs": []}}
            elif "晴天" in body:
                out = {"result": {"songs": [
                    _song(1, "晴天", ["周杰伦"], pic, 269000, detail_album),
                    _song(2, "晴天 (Live)", ["周杰伦"], pic, 300000),
                    _song(3, "晴天", ["某人翻唱"], pic, 200000),
                    _song(4, "七里香", ["周杰伦"], pic, 200000),
                ]}}
            elif "全部都是你" in body:
                out = {"result": {"songs": [_song(9, "全部都是你", ["峻峻"])]}}
            else:
                out = {"result": {"songs": []}}
        elif "song/detail" in url:
            out = {"songs": [_song(1, "晴天", ["周杰伦"], pic, 269000, detail_album)]}
        elif "song/lyric" in url:
            out = {"lrc": {"lyric": "[00:01.00]故事的小黄花"}, "tlyric": {"lyric": ""}}
        elif url.startswith("http://img"):
            return FakeResp(b"\xff\xd8\xff\xe0cover")
        else:
            raise RuntimeError("unexpected " + url)
        return FakeResp(json.dumps(out).encode())

    return urlopen, calls


class TestEnrich(Base):
    def _row(self, title="晴天", artist="周杰伦", **kw):
        con = db.connect(self.dbp)
        con.execute("INSERT INTO tracks(id,provider,fid,name,path,parent_path,ext,size,mtime,title,artist,album,artist_id,album_id,"
                    "tag_status,added_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("quark_t1", "quark", "t1", "x.flac", "/音乐/周杰伦 - 晴天.flac", "/音乐", ".flac", 1, 1, title, artist,
                     kw.get("album", "单曲合集"), "ar_1", "al_1", "filename", 1))
        con.commit()
        con.close()

    def test_enrich_ok(self):
        self._row()
        urlopen, calls = _mock_net()
        with mock.patch.object(enrich, "USE_KUGOU", False), mock.patch.object(enrich.config, "load_config", lambda: _cfg()), \
                mock.patch.object(enrich, "USE_KUGOU", False), mock.patch("urllib.request.urlopen", urlopen):
            r = enrich.enrich_pending(limit=10)
        self.assertEqual(r["ok"], 1, r)
        row = self.q("SELECT * FROM tracks")[0]
        self.assertEqual(row["netease_id"], "1")
        self.assertEqual(row["enriched"], 1)
        self.assertEqual(row["album"], "叶惠美")
        self.assertEqual(row["album_id"], enrich.album_id_for("周杰伦", "叶惠美"))
        self.assertEqual(row["duration"], 269.0)
        self.assertTrue(os.path.isfile(row["cover_path"]))
        self.assertEqual(row["cover_id"], "quark_t1")
        self.assertEqual(row["netease_cover_done"], 1)
        self.assertIn("故事的小黄花", row["lyrics"])
        self.assertEqual(row["lyrics_checked"], 1)
        self.assertEqual(enrich.get_enrich_status()["pending"], 0)

    def test_cover_not_overwritten_if_exists(self):
        self._row()
        con = db.connect(self.dbp)
        con.execute("UPDATE tracks SET cover_path=? , cover_id='quark_t1'", (__file__,))
        con.commit()
        con.close()
        urlopen, calls = _mock_net()
        with mock.patch.object(enrich.config, "load_config", lambda: _cfg()), \
                mock.patch.object(enrich, "USE_KUGOU", False), mock.patch("urllib.request.urlopen", urlopen):
            enrich.enrich_pending()
        row = self.q("SELECT * FROM tracks")[0]
        self.assertEqual(row["cover_path"], __file__)
        self.assertFalse(any(u.startswith("http://img") for u in calls))

    def test_miss_sets_tries_then_give_up(self):
        self._row()
        urlopen, _ = _mock_net(miss=True)
        with mock.patch.object(enrich.config, "load_config", lambda: _cfg()), \
                mock.patch.object(enrich, "USE_KUGOU", False), mock.patch("urllib.request.urlopen", urlopen):
            enrich.enrich_pending()
            self.assertEqual(self.q("SELECT enriched,enrich_tries FROM tracks")[0]["enriched"], 0)
            self.assertEqual(self.q("SELECT enrich_tries FROM tracks")[0]["enrich_tries"], 1)
            enrich.enrich_pending()
            r = enrich.enrich_pending()
            self.assertEqual(r["ok"], 0)
        row = self.q("SELECT enriched,enrich_tries,lyrics_checked FROM tracks")[0]
        self.assertEqual((row["enriched"], row["enrich_tries"]), (2, 3))
        self.assertEqual(row["lyrics_checked"], 1)
        # force 重置
        with mock.patch.object(enrich.config, "load_config", lambda: _cfg()), \
                mock.patch.object(enrich, "USE_KUGOU", False), mock.patch("urllib.request.urlopen", urlopen):
            enrich.enrich_pending(force=True)
        self.assertEqual(self.q("SELECT enrich_tries FROM tracks")[0]["enrich_tries"], 1)

    def test_pick_song_scoring(self):
        songs = [_song(2, "晴天 (Live)", ["周杰伦"]), _song(3, "晴天", ["峻峻"]), _song(1, "晴天", ["周杰伦"])]
        self.assertEqual(enrich.pick_song(songs, "晴天", "周杰伦")["id"], 1)
        self.assertIsNone(enrich.pick_song([_song(9, "全部都是你", ["峻峻"])], "全部都是你", "程响"))
        self.assertEqual(enrich.pick_song([_song(9, "全部都是你", ["程响"])], "全部都是你", "程响")["id"], 9)


if __name__ == "__main__":
    unittest.main()
