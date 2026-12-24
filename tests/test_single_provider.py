"""单网盘模式（active provider）与退出登录功能单元测试。"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import config, db, library, subsonic


class SingleProviderConfigTests(unittest.TestCase):
    def test_normalize_infers_from_old_enabled(self):
        # 旧配置只开 quark
        c = {"providers": {"quark": {"enabled": True}, "aliyun": {"enabled": False}}}
        config.normalize_provider_fields(c, explicit_active=False)
        self.assertEqual(c["providers"]["active"], "quark")
        self.assertTrue(c["providers"]["quark"]["enabled"])
        self.assertFalse(c["providers"]["aliyun"]["enabled"])

        # 旧配置两个都开 -> 默认 aliyun
        c2 = {"providers": {"quark": {"enabled": True}, "aliyun": {"enabled": True}}}
        config.normalize_provider_fields(c2, explicit_active=False)
        self.assertEqual(c2["providers"]["active"], "aliyun")
        self.assertFalse(c2["providers"]["quark"]["enabled"])

    def test_explicit_empty_active_clears_all_enabled(self):
        c = {"providers": {"active": "", "quark": {"enabled": True}, "aliyun": {"enabled": True}}}
        config.normalize_provider_fields(c, explicit_active=True)
        self.assertEqual(c["providers"]["active"], "")
        self.assertFalse(c["providers"]["quark"]["enabled"])
        self.assertFalse(c["providers"]["aliyun"]["enabled"])

    def test_switching_updates_enabled_flags(self):
        c = {"providers": {"active": "aliyun", "quark": {"enabled": False}, "aliyun": {"enabled": True}}}
        c["providers"]["active"] = "quark"
        config.normalize_provider_fields(c, explicit_active=True)
        self.assertTrue(c["providers"]["quark"]["enabled"])
        self.assertFalse(c["providers"]["aliyun"]["enabled"])


class ActiveVisibilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "t.db"
        con = db.connect(self.db_path)
        con.executescript(db.SCHEMA_SQL)
        now = int(time.time())
        for prov, idx in (("quark", 1), ("aliyun", 2)):
            con.execute(
                "INSERT INTO tracks (id,provider,fid,name,path,parent_path,ext,size,title,artist,album,artist_id,album_id,"
                "suffix,content_type,cover_id,added_at,missing,gone) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,0)",
                (f"{prov}_t{idx}", prov, f"f{idx}", f"{prov}歌.mp3", f"/音乐/{prov}歌.mp3", "/音乐", ".mp3",
                 1000, f"{prov}歌", f"{prov}歌手", f"{prov}专辑", f"ar_{prov}", f"al_{prov}", "mp3", "audio/mpeg",
                 f"{prov}_t{idx}", now),
            )
        # gone=1 表示文件真的从网盘没了
        con.execute(
            "INSERT INTO tracks (id,provider,fid,name,path,parent_path,ext,size,title,artist,album,artist_id,album_id,"
            "suffix,content_type,added_at,missing,gone) VALUES ('quark_gone','quark','fg','gone.mp3','/音乐/gone.mp3','/音乐','.mp3',1,'没了','歌手','专辑','ar_x','al_x','mp3','audio/mpeg',0,1,1)"
        )
        con.commit()
        con.close()

        orig_conn = db.connect
        self.cfg = {"providers": {"active": "quark", "quark": {"enabled": True}, "aliyun": {"enabled": False}},
                    "scan": {"audio_formats": [".flac", ".mp3"]},
                    "server": {"username": "admin", "password": "pw"}}
        self._p1 = mock.patch.object(db, "connect", side_effect=lambda *a, **k: orig_conn(self.db_path))
        self._p2 = mock.patch.object(subsonic, "_conn", side_effect=lambda: orig_conn(self.db_path))
        self._p3 = mock.patch.object(subsonic, "_cfg", side_effect=lambda: self.cfg)
        self._p1.start()
        self._p2.start()
        self._p3.start()

    def tearDown(self):
        self._p1.stop()
        self._p2.stop()
        self._p3.stop()
        self.tmp.cleanup()

    def vis_rows(self):
        con = db.connect(self.db_path)
        rows = {r["id"]: (r["missing"], r["gone"]) for r in con.execute("SELECT id, missing, gone FROM tracks")}
        con.close()
        return rows

    def test_switch_and_logout_visibility(self):
        # active=quark：只展出 quark 的，且 gone 的不恢复
        library.sync_active_provider_visibility("quark")
        rows = self.vis_rows()
        self.assertEqual(rows["quark_t1"], (0, 0))
        self.assertEqual(rows["aliyun_t2"], (1, 0))
        self.assertEqual(rows["quark_gone"], (1, 1))

        # Subsonic search 只搜到 quark 的歌
        sr = json.loads(subsonic.dispatch("search3", {"u": "admin", "p": "pw", "f": "json", "query": "歌"}).body)["subsonic-response"]["searchResult3"]["song"]
        self.assertEqual([s["id"] for s in sr], ["quark_t1"])
        # getMusicFolders 只返回 quark
        mf = json.loads(subsonic.dispatch("getMusicFolders", {"u": "admin", "p": "pw", "f": "json"}).body)["subsonic-response"]["musicFolders"]["musicFolder"]
        self.assertEqual([m["id"] for m in mf], ["quark"])

        # 切到 aliyun（切换接口会同时更新配置 active 和曲库可见性）
        self.cfg["providers"]["active"] = "aliyun"
        self.cfg["providers"]["quark"]["enabled"] = False
        self.cfg["providers"]["aliyun"]["enabled"] = True
        library.sync_active_provider_visibility("aliyun")
        rows = self.vis_rows()
        self.assertEqual(rows["quark_t1"], (1, 0))
        self.assertEqual(rows["aliyun_t2"], (0, 0))
        mf2 = json.loads(subsonic.dispatch("getMusicFolders", {"u": "admin", "p": "pw", "f": "json"}).body)["subsonic-response"]["musicFolders"]["musicFolder"]
        self.assertEqual([m["id"] for m in mf2], ["aliyun"])

        # 退出登录 -> active 为空：全部隐藏，一个都不展出
        self.cfg["providers"]["active"] = ""
        self.cfg["providers"]["aliyun"]["enabled"] = False
        library.sync_active_provider_visibility("")
        rows = self.vis_rows()
        self.assertEqual(rows["aliyun_t2"], (1, 0))
        sr3 = json.loads(subsonic.dispatch("search3", {"u": "admin", "p": "pw", "f": "json", "query": "歌"}).body)["subsonic-response"]["searchResult3"]["song"]
        self.assertEqual(sr3, [])
        mf3 = json.loads(subsonic.dispatch("getMusicFolders", {"u": "admin", "p": "pw", "f": "json"}).body)["subsonic-response"]["musicFolders"]["musicFolder"]
        self.assertEqual(len(mf3), 0)  # 已退出登录且未激活网盘时，不暴露任何媒体库

    def test_logout_removes_credential_file(self):
        from app import server
        tmp_secrets = Path(self.tmp.name) / "quark_cookie.txt"
        tmp_secrets.write_text("k=v", encoding="utf-8")
        with mock.patch.object(server, "_credential_path", return_value=tmp_secrets), \
             mock.patch.object(server, "_provider_active", return_value=False), \
             mock.patch("app.providers.get_provider", return_value=mock.Mock()):
            res = server._logout_provider("quark")
        self.assertTrue(res["ok"])
        self.assertFalse(tmp_secrets.exists())


if __name__ == "__main__":
    unittest.main()
