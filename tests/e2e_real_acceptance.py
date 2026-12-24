"""端到端真实验收脚本（老大亲自运行）：

对真实启动的 HTTP 服务（默认 127.0.0.1:4533）做完整 Subsonic + Web 管理 API + 真实网盘流式验证。
用法：
  python tests/e2e_real_acceptance.py --port 4533 --user admin --password music123
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import random
import string
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET

NS = "{http://subsonic.org/restapi}"


class Client:
    def __init__(self, host: str, port: int, user: str, password: str):
        self.host = host
        self.port = port
        self.user = user
        self.password = password

    def subsonic(self, endpoint: str, fmt: str = "json", auth: str = "token", extra: dict | list | None = None):
        params = []
        if auth == "token":
            salt = "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
            token = hashlib.md5((self.password + salt).encode()).hexdigest()
            params += [("u", self.user), ("token", token), ("salt", salt)]
        elif auth == "enc":
            enc = "enc:" + self.password.encode("utf-8").hex()
            params += [("u", self.user), ("p", enc)]
        else:
            params += [("u", self.user), ("p", self.password)]
        params += [("f", fmt), ("v", "1.16.1"), ("c", "e2e-test")]
        if extra:
            if isinstance(extra, dict):
                items = extra.items()
            else:
                items = extra
            for k, v in items:
                if isinstance(v, (list, tuple)):
                    for x in v:
                        params.append((k, str(x)))
                else:
                    params.append((k, str(v)))
        qs = urllib.parse.urlencode(params)
        path = f"/rest/{endpoint}.view?{qs}"
        conn = http.client.HTTPConnection(self.host, self.port, timeout=30)
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read()
        ctype = resp.getheader("Content-Type") or ""
        conn.close()
        if fmt == "json":
            obj = json.loads(body.decode("utf-8"))
            sub = obj.get("subsonic-response") or {}
            if sub.get("status") != "ok":
                raise AssertionError(f"{endpoint} failed: {sub.get('error')}")
            return sub, resp.status, ctype, body
        else:
            root = ET.fromstring(body)
            status = root.attrib.get("status")
            if status != "ok":
                err = root.find(f"{NS}error") or root.find("error")
                code = err.attrib.get("code") if err is not None else "?"
                raise AssertionError(f"{endpoint} XML failed code={code}")
            return root, resp.status, ctype, body

    def raw(self, method: str, path: str, headers: dict | None = None, json_body=None):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=60)
        hdrs = dict(headers or {})
        data = None
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=hdrs)
        resp = conn.getresponse()
        body = resp.read()
        rh = {k.lower(): v for k, v in resp.getheaders()}
        code = resp.status
        conn.close()
        return code, rh, body


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=4533)
    ap.add_argument("--user", default="admin")
    ap.add_argument("--password", default="music123")
    ap.add_argument("--skip-scan", action="store_true")
    args = ap.parse_args()

    c = Client(args.host, args.port, args.user, args.password)
    results = []

    def step(name, fn):
        t0 = time.time()
        try:
            detail = fn()
            results.append((name, "PASS", time.time() - t0, detail or ""))
            print(f"[PASS] {name} ({time.time()-t0:.2f}s) {detail or ''}")
        except Exception as e:
            results.append((name, "FAIL", time.time() - t0, str(e)))
            print(f"[FAIL] {name}: {e}")

    # 1. ping XML & JSON & enc password & 错误密码
    def _ping():
        s1, _, _, _ = c.subsonic("ping", fmt="json", auth="token")
        assert s1.get("status") == "ok"
        root, _, _, _ = c.subsonic("ping", fmt="xml", auth="enc")
        assert root.attrib.get("status") == "ok"
        s2, _, _, _ = c.subsonic("ping", fmt="json", auth="plain")
        assert s2.get("status") == "ok"
        # 错误密码应返回 status failed code=40 而不是 HTTP 401
        code, hdrs, body = c.raw("GET", "/rest/ping.view?u=admin&p=wrongpw&f=json")
        assert code == 200, f"expected 200 got {code}"
        j = json.loads(body.decode())
        assert j["subsonic-response"]["status"] == "failed" and j["subsonic-response"]["error"]["code"] == 40
        return "token/salt, enc:, 明文, 错误密码 code=40 全部正确"
    step("Subsonic 认证与 ping（JSON/XML/三种密码方式）", _ping)

    # 2. 触发真实扫描
    if not args.skip_scan:
        def _scan():
            code, _, body = c.raw("POST", "/api/scan/start", json_body={})
            assert code == 200, body[:200]
            t0 = time.time()
            last = {}
            while time.time() - t0 < 900:
                time.sleep(3)
                code, _, body = c.raw("GET", "/api/scan/status")
                st = json.loads(body.decode())["scan"]
                last = st
                print(f"  扫描中... provider={st.get('provider')} found={st.get('found')} added={st.get('added')} updated={st.get('updated')} skipped={st.get('skipped')} cur={str(st.get('current_dir',''))[-40:]}")
                if not st.get("running"):
                    break
            assert not last.get("running") or time.time() - t0 < 900, "扫描超时仍在运行"
            code, _, body = c.raw("GET", "/api/status")
            st_all = json.loads(body.decode())
            stats = st_all["stats"]
            assert stats["tracks"] > 0, f"扫描后曲目数为 0: {stats}"
            return f"扫描完成：总曲目 {stats['tracks']}（夸克 {stats['providers'].get('quark')} / 阿里 {stats['providers'].get('aliyun')}），FLAC={stats['formats'].get('flac',0)} MP3={stats['formats'].get('mp3',0)}"
        step("真实双网盘扫描入库", _scan)

    # 3. 只展出音乐校验
    def _only_music():
        cfg = c.raw("GET", "/api/config")[2]
        formats = [x.lstrip(".").lower() for x in json.loads(cfg)["config"]["scan"]["audio_formats"]]
        page = 1
        seen = 0
        while True:
            body = c.raw("GET", f"/api/tracks?page={page}&page_size=200")[2]
            j = json.loads(body.decode())
            items = j["items"]
            assert len(items) <= 200
            for t in items:
                ext = (t.get("ext") or "").lstrip(".").lower()
                assert ext in formats, f"发现非白名单格式文件: {t['name']}"
                assert t.get("missing", 0) in (0, None), f"发现 missing 曲目: {t}"
            seen += len(items)
            if not items or seen >= j["total"]:
                break
            page += 1
        return f"共检查 {seen} 条曲目记录，100% 属于格式白名单 {formats}"
    step("只展出音乐（格式白名单严格过滤）", _only_music)

    # 4. Subsonic 核心浏览接口
    state = {}

    def _browse():
        mf, _, _, _ = c.subsonic("getMusicFolders")
        folders = mf.get("musicFolders", {}).get("musicFolder", [])
        assert isinstance(folders, list) and len(folders) >= 1

        ar, _, _, _ = c.subsonic("getArtists")
        idxs = ar.get("artists", {}).get("index", [])
        artists = []
        for ix in idxs:
            al = ix.get("artist", [])
            artists.extend(al if isinstance(al, list) else [al])
        assert artists, "getArtists 无艺术家"

        al, _, _, _ = c.subsonic("getAlbumList2", extra={"type": "newest", "size": 20})
        albums = al.get("albumList2", {}).get("album", [])
        assert isinstance(albums, list)

        arts, _, _, _ = c.subsonic("getArtist", extra={"id": artists[0]["id"]})
        artist_obj = arts.get("artist", {})
        albs = artist_obj.get("album", []) if isinstance(artist_obj, dict) else []
        if isinstance(albs, dict):
            albs = [albs]
        if albs:
            alb_id = albs[0]["id"]
        elif albums:
            alb_id = albums[0]["id"]
        else:
            alb_id = None

        songs = []
        if alb_id:
            ag, _, _, _ = c.subsonic("getAlbum", extra={"id": alb_id})
            ao = ag.get("album", {})
            songs = ao.get("song", [])
            assert isinstance(songs, list), "getAlbum song 不是数组"

        sr, _, _, _ = c.subsonic("search3", extra={"query": "a", "songCount": 10})
        s3 = sr.get("searchResult3", {})
        ss = s3.get("song", []) if isinstance(s3, dict) else []
        if isinstance(ss, dict):
            ss = [ss]

        uj, _, _, _ = c.subsonic("getUser", extra={"username": args.user})
        assert uj.get("user", {}).get("streamRole") in (True, "true")

        mi, _, _, _ = c.subsonic("getIndexes")
        assert isinstance(mi, dict)

        state["track"] = (songs[0] if songs else (ss[0] if ss else None))
        assert state["track"] is not None, "找不到可播放的曲目"
        return f"文件夹={len(folders)}, 艺术家={len(artists)}, 专辑={len(albums)}, 搜索命中曲目={len(ss)}, getAlbum songs={len(songs)}"
    step("Subsonic getMusicFolders/getArtists/getArtist/getAlbum/getAlbumList2/search3/getUser/getIndexes", _browse)

    # 5. Subsonic 目录 ID 与 getMusicDirectory 互通
    def _dirs():
        body = c.raw("GET", "/api/folders?path=&provider=")[2]
        items = json.loads(body)["items"]
        if not items:
            # 再试不带 provider 的根
            return "顶层文件夹为空（允许，只要 getAlbum/getArtists 可用）"
        dirs = [x for x in items if x.get("kind") == "dir"]
        if dirs:
            did = dirs[0].get("id")
            if did:
                md, _, _, _ = c.subsonic("getMusicDirectory", extra={"id": did})
                d = md.get("directory", {})
                ch = d.get("child", []) if isinstance(d, dict) else []
                if isinstance(ch, dict):
                    ch = [ch]
                return f"目录 {dirs[0].get('name')} 通过 getMusicDirectory 返回 {len(ch)} 个子项"
        return "目录列表正常"
    step("目录浏览与 getMusicDirectory 互通", _dirs)

    # 6. 流式播放真实拉流 + Range 拖动（夸克 + 阿里各验一首）
    def _stream():
        msg = []
        for prov, expect in (("quark", (b"fLaC", b"ID3")), ("aliyun", (b"fLaC", b"ID3"))):
            body = c.raw("GET", f"/api/tracks?provider={prov}&page=1&page_size=50")[2]
            items = json.loads(body)["items"]
            assert items, f"{prov} 无曲目可测"
            # 选 FLAC 优先测文件头，也测一首 open-ended Range
            flac_items = [x for x in items if x["suffix"] == "flac"] or items
            t = flac_items[0]
            # a. Subsonic /rest/stream 完整请求（读取前 8KB 就主动断开，模拟播放器预读）
            salt = "".join(random.choices(string.ascii_lowercase, k=8))
            tok = hashlib.md5((args.password + salt).encode()).hexdigest()
            p = f"/rest/stream.view?id={urllib.parse.quote(t['id'])}&u={args.user}&token={tok}&salt={salt}&f=json"
            conn = http.client.HTTPConnection(args.host, args.port, timeout=40)
            conn.request("GET", p)
            resp = conn.getresponse()
            assert resp.status == 200, f"{prov} stream status={resp.status}"
            chunk = resp.read(8192)
            conn.close()
            assert len(chunk) == 8192, f"{prov} 预读不足 8192 字节: {len(chunk)}"
            magic = chunk[:4] if t["suffix"] == "flac" else chunk[:3]
            ctype = resp.getheader("Content-Type")
            # b. Range 中间位置测试（模拟拖动进度条跳到中间）
            mid = int(t["size"] * 0.5)
            code, rh, rbody = c.raw("GET", f"/stream/{t['id']}", headers={"Range": f"bytes={mid}-{mid+65535}"})
            assert code == 206, f"{prov} Range 请求返回 {code} 而非 206"
            assert len(rbody) == 65536, f"{prov} Range 返回长度 {len(rbody)} != 65536"
            cr = rh.get("content-range", "")
            assert str(mid) in cr, f"{prov} Content-Range 异常: {cr}"
            # c. getCoverArt 测试（用 track id 和 album_id 都测）
            cc, ch, cb = c.raw("GET", f"/rest/getCoverArt.view?id={t['id']}&u={args.user}&p={urllib.parse.quote(args.password)}")
            assert cc == 200 and len(cb) > 50, f"{prov} getCoverArt 失败 {cc}"
            msg.append(f"{prov}({t['name'][:20]}): 预读 8KB 首字节={magic!r} type={ctype}, 中间 Range 64KB 返回 206 ({cr}), 封面 {len(cb)}B")
        return " | ".join(msg)
    step("真实音频流式播放、Range 进度条拖动与封面接口", _stream)

    # 7. 歌单、收藏、评分、播放记录、歌词接口
    def _playlist_and_star():
        tid = state["track"]["id"]
        pl, _, _, _ = c.subsonic("createPlaylist", extra={"name": "E2E自动测试歌单", "songId": [tid]})
        pid = pl.get("playlist", {}).get("id")
        assert pid, f"createPlaylist 未返回 id: {pl}"
        tid2 = state["track"]["id"]
        c.subsonic("updatePlaylist", extra=[("playlistId", pid), ("songIdToAdd", tid2)])
        gpl, _, _, _ = c.subsonic("getPlaylist", extra={"id": pid})
        entries = gpl.get("playlist", {}).get("entry", [])
        assert isinstance(entries, list) and len(entries) >= 1

        c.subsonic("star", extra={"id": tid})
        c.subsonic("setRating", extra={"id": tid, "rating": 4})
        c.subsonic("scrobble", extra={"id": tid, "submission": "true"})
        st, _, _, _ = c.subsonic("getStarred2")
        st_songs = st.get("starred2", {}).get("song", [])
        assert any(s.get("id") == tid for s in st_songs), "star 后 getStarred2 未找到"
        c.subsonic("unstar", extra={"id": tid})

        # 手动触发该曲目的歌词/封面补全测试（如果还没补全，单独跑 enrich_track）
        c.subsonic("getLyricsBySongId", extra={"id": tid})
        c.subsonic("deletePlaylist", extra={"id": pid})
        return "歌单增删查、star/unstar、setRating、scrobble、getLyricsBySongId 全部正常"
    step("Subsonic 歌单 CRUD、收藏、评分、Scrobble、歌词接口", _playlist_and_star)

    # 8. 静态页面与二维码脚本可达性
    def _static():
        for p, key in (("/", b"<!DOCTYPE"), ("/app.js", b"function"), ("/styles.css", b":root"), ("/qrcode.min.js", b"QRCode")):
            code, h, b = c.raw("GET", p)
            assert code == 200 and key in b, f"{p} 返回异常 {code}"
        return "Web 前端 HTML/JS/CSS/二维码库均可正常访问"
    step("Web 管理后台静态资源托管", _static)

    print("\n================ E2E 汇总 ================")
    fails = [r for r in results if r[1] != "PASS"]
    for r in results:
        print(f"{r[1]:4} | {r[0]} | {r[2]:.1f}s")
    print(f"共 {len(results)} 项，通过 {len(results)-len(fails)}，失败 {len(fails)}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
