"""搜歌/歌单导入 MCP 服务器（已并入 cloud-music-server，纯 Python 标准库）。

同一套导入引擎既服务于主 HTTP 服务（POST /mcp 端点，Streamable HTTP），
也可以独立跑 stdio 模式（DSH 直接拉起作为 MCP 子进程）。

用法：
  python -m app.mcp_server              # stdio 模式（DSH 自动拉起）
  python -m app.mcp_server --http 8765  # 独立 HTTP 模式（常驻 127.0.0.1:8765/mcp）
  或在主服务运行后直接连 http://<host>:4533/mcp （推荐，无需另起进程）
"""
from __future__ import annotations

import json
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from .importer.musiclib import parse_playlist
from .importer.pipeline import MusicImporter


SERVER_NAME = "cloud-music-importer"
SERVER_VERSION = "2.0.0"
PROTOCOL_VERSION = "2024-11-05"

_qr_sessions: dict = {}
_qr_sessions_lock = threading.Lock()
_mcp_lock = threading.RLock()


def _query_user_wait(provider: str, qr_url: str = "") -> dict:
    """在用户手机扫码后阻塞等待，并保存凭证到 data/secrets（供独立 stdio 模式使用）。"""
    if provider == "quark":
        from .providers import quark_provider as module
        return module.poll_quark_qr(qr_url, timeout_seconds=240)
    from .providers import aliyun_provider as module
    return module.poll_aliyun_qr(qr_url, timeout_seconds=240)


def _importer_config(provider: str | None = None) -> dict:
    from .config import load_config

    cfg = dict(load_config().get("importer") or {})
    if provider in ("aliyun", "quark"):
        cfg["storage_provider"] = provider
    return cfg

TOOLS: list[dict[str, Any]] = [
    {
        "name": "search_library",
        "description": (
            "在已扫描的云盘音乐曲库中查找歌曲（主服务正在运行的曲库，只含音乐文件）。"
            "可按关键词（歌名/歌手/专辑）搜索，返回 id、歌名、歌手、专辑、格式、时长、以及可直接播放的 stream_url。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键词：歌名 / 歌手 / 专辑"},
                "limit": {"type": "integer", "default": 20, "description": "最多返回多少首（默认 20，最大 200）"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_now_playing_url",
        "description": "根据歌名/歌手在曲库中找一首歌并返回可直接用浏览器/播放器打开的流媒体地址（http://127.0.0.1:4533/stream/<id>）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "歌名或歌手"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "parse_playlist_text",
        "description": (
            "解析歌单文本（或网易云歌单分享链接 / 分享文案 / 纯歌单ID），返回识别出的歌手和歌名列表（不写入网盘）。"
            "如果输入包含网易云链接（music.163.com、163cn.tv、y.music.163.com）会自动联网拉取完整歌单曲目。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "playlist_text": {"type": "string"},
                "order": {"type": "string", "enum": ["artist_first", "title_first"], "default": "artist_first"},
            },
            "required": ["playlist_text"],
        },
    },
    {
        "name": "import_music_playlist",
        "description": (
            "把歌单文本或网易云歌单分享链接批量下载最优音质（优先FLAC无损，其次320K）并上传到网盘指定目录（自动去重：已导入记录 + 网盘目录已有歌曲都不重复上传）。"
            "支持网易云分享链接/163cn.tv短链（自动拉取全部曲目），也支持粘贴的'歌手 - 歌名'列表、编号列表、JSON、纯歌名列表。"
            "通过 provider 指定上传到 'aliyun'（阿里云盘）或 'quark'（夸克网盘）。"
            "上传文件统一命名为'歌手 - 歌名.flac/mp3'（默认在目标目录下按歌手分子目录，可顺带传同名 .lrc 歌词）。"
            "预演可传 dry_run=true（只下载检验音质不写网盘）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "playlist_text": {"type": "string", "description": "歌单文本或网易云歌单分享链接（分享文案整段粘贴也行）"},
                "provider": {"type": "string", "enum": ["aliyun", "quark"], "description": "上传到哪个网盘：aliyun=阿里云盘，quark=夸克网盘（默认读配置）"},
                "order": {"type": "string", "enum": ["artist_first", "title_first"], "default": "artist_first", "description": "分隔符左边是歌手还是歌名"},
                "target_dir": {"type": "string", "description": "夸克网盘目标目录，默认读配置（如 /音乐/歌单）"},
                "extra_scan_dirs": {"type": "array", "items": {"type": "string"}, "description": "额外需要查重的夸克目录列表（例如已有的音乐目录）"},
                "dry_run": {"type": "boolean", "default": False, "description": "预演模式：下载到本地临时目录确认音质和匹配，但不上传网盘，结束后删除临时文件"},
                "force": {"type": "boolean", "default": False, "description": "忽略查重强制重新下载上传"},
                "limit": {"type": "integer", "default": 0, "description": "最多处理前 N 首（0=全部）"},
                "download_extras": {"type": "boolean", "description": "是否同时上传同名 .lrc 歌词（默认读取配置，通常为 True）"},
                "workers": {"type": "integer", "default": 3, "description": "并发下载上传的歌曲数（默认 3）"},
            },
            "required": ["playlist_text"],
        },
    },
    {
        "name": "preview_music_quality",
        "description": "只搜索某一首歌在多个音源上的可用音质候选（无损/320k等）及匹配度，不下载不上传。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "artist": {"type": "string"},
                "title": {"type": "string"},
            },
            "required": ["title"],
        },
    },
    {
        "name": "check_quark_music_status",
        "description": "检查夸克 Cookie 是否有效、当前默认保存目录和索引统计。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_music_import_history",
        "description": "查看最近导入到夸克的音乐记录。",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "default": 50}},
        },
    },
    {
        "name": "quark_music_login_qr",
        "description": (
            "获取夸克登录二维码（返回 qr_url），用户在手机夸克 App 扫码确认后，"
            "调用 quark_music_login_wait 完成 Cookie 获取与自动保存。Cookie 过期或首次使用前调用。"
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "quark_music_login_wait",
        "description": "在你生成二维码并用户已扫码后调用，等待手机确认并把 Cookie 自动保存到 quark_cookie.txt。",
        "inputSchema": {
            "type": "object",
            "properties": {"token": {"type": "string", "description": "quark_music_login_qr 返回的 token"}},
            "required": ["token"],
        },
    },
    {
        "name": "aliyun_music_login_qr",
        "description": "获取阿里云盘登录二维码（返回 session_id 与 qr_url），用阿里云盘 App 扫码确认后调用 aliyun_music_login_wait 保存令牌。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "aliyun_music_login_wait",
        "description": "等待阿里云盘扫码确认，自动保存 refresh_token 到 aliyun_token.json 并将默认网盘切为 aliyun。",
        "inputSchema": {
            "type": "object",
            "properties": {"session_id": {"type": "string"}},
            "required": ["session_id"],
        },
    },
]


def _text_result(payload: Any, is_error: bool = False) -> dict:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2)
    res: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if is_error:
        res["isError"] = True
    return res


def _library_tool(name: str, args: dict) -> dict:
    """主服务曲库检索（只查已入库且 missing=0 的音乐文件）。"""
    from . import library

    query = str(args.get("query") or "").strip()
    limit = int(args.get("limit") or 20)
    limit = max(1, min(200, limit))
    items = library.query_tracks(q=query, page=1, page_size=limit) if query else {"items": [], "total": 0}
    rows = items.get("items") or []
    if name == "get_now_playing_url":
        if not rows:
            return _text_result({"found": False, "message": f"曲库中没有找到与「{query}」匹配的歌曲。"})
        t = rows[0]
        port = 4533
        try:
            port = int(__import__("app.config", fromlist=["load_config"]).load_config()["server"].get("port") or 4533)
        except Exception:
            pass
        return _text_result({
            "found": True,
            "title": t.get("title"), "artist": t.get("artist"), "album": t.get("album"),
            "duration": t.get("duration"), "suffix": t.get("suffix"),
            "id": t.get("id"),
            "stream_url": f"http://127.0.0.1:{port}/stream/{t.get('id')}?u=admin&p=music123",
        })
    brief = [
        {k: t.get(k) for k in ("id", "title", "artist", "album", "suffix", "duration", "bitrate", "size", "provider")}
        for t in rows
    ]
    return _text_result({"total": items.get("total", len(rows)), "count": len(brief), "items": brief})


def call_tool(name: str, args: dict) -> dict:
    args = args or {}
    try:
        if name in ("search_library", "get_now_playing_url"):
            return _library_tool(name, args)
        if name == "parse_playlist_text":
            raw_text = args.get("playlist_text", "")
            from .importer.netease import extract_playlist_id, fetch_netease_playlist
            pid, _ = extract_playlist_id(raw_text)
            if pid and ("163" in raw_text or "http" in raw_text or raw_text.strip().isdigit()):
                f = fetch_netease_playlist(pid)
                items = parse_playlist(f["playlist_text"], order="artist_first")
                return _text_result({"playlist_id": f["playlist_id"], "playlist_name": f["playlist_name"], "count": len(items), "tracks": items})
            items = parse_playlist(raw_text, order=args.get("order", "artist_first"))
            return _text_result({"count": len(items), "tracks": items})

        if name == "preview_music_quality":
            from .importer.music_source import search_candidates
            cands, errs = search_candidates(args.get("artist", ""), args.get("title", ""))
            brief = [
                {k: c.get(k) for k in ("source", "quality", "ext", "title", "artist", "duration", "match_score")}
                for c in cands[:15]
            ]
            return _text_result({"count": len(cands), "candidates": brief, "errors": errs})

        if name == "quark_music_login_qr":
            from .providers import quark_provider as module
            sess = module.start_quark_qr()
            with _qr_sessions_lock:
                _qr_sessions[sess["token"]] = sess
            return _text_result({
                "token": sess["token"],
                "qr_url": sess["qr_url"],
                "tip": "把 qr_url 生成二维码（或直接打开 Web 后台「网盘账号」页扫码）用夸克 App 扫码并确认，"
                       "然后调用 quark_music_login_wait 传入 token；也可以直接在 Web 后台扫码登录。",
            })

        if name == "quark_music_login_wait":
            from .providers import quark_provider as module
            token = args.get("token") or ""
            r = module.poll_quark_qr(token, timeout_seconds=180)
            try:
                module.QuarkProvider.get().invalidate()
            except Exception:
                pass
            info = {"ok": True, "nickname": "", "saved_to": str(module._cookie_file_path())}
            try:
                tc = module.QuarkProvider.get().test_connection()
                info["nickname"] = tc.get("nickname") or ""
                info["ok"] = bool(tc.get("ok", True))
            except Exception:
                pass
            try:
                from .server import _apply_active_provider, start_scan
                _apply_active_provider("quark")
                start_scan()
                info["active"] = "quark"
            except Exception:
                pass
            return _text_result(info)

        if name == "aliyun_music_login_qr":
            from .providers import aliyun_provider as module
            sess = module.start_aliyun_qr()
            with _qr_sessions_lock:
                _qr_sessions[sess["sid"]] = sess
            return _text_result({
                "session_id": sess["sid"],
                "qr_url": sess["qr_url"],
                "tip": "qr_url 本身就是二维码图片地址，用阿里云盘 App 扫码并确认授权，然后调用 aliyun_music_login_wait 传入 session_id。",
            })

        if name == "aliyun_music_login_wait":
            from .providers import aliyun_provider as module
            sid = args.get("session_id") or ""
            r = module.poll_aliyun_qr(sid, timeout_seconds=180)
            try:
                module.AliyunProvider.get().invalidate()
            except Exception:
                pass
            info = {"ok": True, "provider": "aliyun", "nickname": ""}
            try:
                tc = module.AliyunProvider.get().test_connection()
                info["nickname"] = tc.get("nickname") or ""
            except Exception:
                pass
            try:
                from .server import _apply_active_provider, start_scan
                _apply_active_provider("aliyun")
                start_scan()
                info["active"] = "aliyun"
            except Exception:
                pass
            return _text_result(info)

        prov = (args.get("provider") or "").strip().lower()
        if prov not in ("aliyun", "quark"):
            try:
                from .config import active_provider as _active_p
                prov = _active_p() or "aliyun"
            except Exception:
                prov = "aliyun"
        cfg_override = _importer_config(prov if prov in ("aliyun", "quark") else None)
        imp = MusicImporter(config=cfg_override, cookie=args.get("cookie") if isinstance(args, dict) else None)

        if name == "check_quark_music_status":
            st = imp.check_connection()
            st["provider"] = imp.provider
            st["target_root"] = imp.cfg.get("target_root")
            st["history_count"] = len(imp.store.list_history(10000))
            return _text_result(st)

        if name == "list_music_import_history":
            return _text_result({"items": imp.store.list_history(int(args.get("limit") or 50))})

        if name == "import_music_playlist":
            res = imp.import_playlist(
                args.get("playlist_text", ""),
                order=args.get("order", "artist_first"),
                target_dir=args.get("target_dir"),
                extra_scan_dirs=args.get("extra_scan_dirs"),
                dry_run=bool(args.get("dry_run", False)),
                force=bool(args.get("force", False)),
                limit=int(args.get("limit") or 0),
                download_extras=args.get("download_extras"),
                workers=int(args.get("workers") or 3),
            )
            return _text_result(res)

        return _text_result(f"未知工具: {name}", is_error=True)
    except Exception as exc:
        return _text_result(f"执行出错: {type(exc).__name__}: {exc}", is_error=True)


def handle_request(msg: dict) -> dict | None:
    method = msg.get("method", "")
    msg_id = msg.get("id")
    is_notification = "id" not in msg

    def reply(result: Any = None, error: Any = None) -> dict | None:
        if is_notification:
            return None
        resp: dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id}
        if error is not None:
            resp["error"] = error
        else:
            resp["result"] = result
        return resp

    if method == "initialize":
        client_ver = (msg.get("params") or {}).get("protocolVersion") or PROTOCOL_VERSION
        return reply({
            "protocolVersion": client_ver,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        })
    if method in ("notifications/initialized", "initialized"):
        return None
    if method == "ping":
        return reply({})
    if method == "tools/list":
        return reply({"tools": TOOLS})
    if method == "tools/call":
        params = msg.get("params") or {}
        return reply(call_tool(params.get("name", ""), params.get("arguments") or {}))
    if method in ("resources/list", "prompts/list"):
        return reply({"resources": []} if method == "resources/list" else {"prompts": []})
    return reply(error={"code": -32601, "message": f"Method not found: {method}"})


def run_stdio() -> None:
    # 二进制层按行读写，避免 Windows 换行或编码干扰
    inp = sys.stdin.buffer
    out = sys.stdout.buffer
    for raw in inp:
        line = raw.strip()
        if not line:
            continue
        if line.lower().startswith(b"content-length:"):
            # 兼容 Content-Length 帧格式
            length = int(line.split(b":", 1)[1].strip())
            # 跳过随后的空行
            while True:
                hdr_end = inp.readline()
                if not hdr_end or hdr_end.strip() == b"":
                    break
                if hdr_end.lower().startswith(b"content-length:"):
                    length = int(hdr_end.split(b":", 1)[1].strip())
            payload = inp.read(length).decode("utf-8")
            try:
                msg = json.loads(payload)
                resp = handle_request(msg)
                if resp is not None:
                    body = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                    out.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
                    out.flush()
            except Exception:
                traceback.print_exc(file=sys.stderr)
            continue
        try:
            msg = json.loads(line.decode("utf-8"))
            resp = handle_request(msg)
            if resp is not None:
                out.write(json.dumps(resp, ensure_ascii=False).encode("utf-8") + b"\n")
                out.flush()
        except Exception:
            traceback.print_exc(file=sys.stderr)


def handle_http_post(body_text: str) -> tuple[int, Any]:
    """处理一条 MCP JSON-RPC POST 请求体，返回 (http_status, response_obj_or_None)。

    主服务 app/server.py 的 /mcp 路由和独立 HTTP 模式共用这个函数。
    """
    try:
        data = json.loads(body_text)
    except Exception:
        return 400, {"jsonrpc": "2.0", "error": {"code": -32700, "message": "Parse error"}, "id": None}
    with _mcp_lock:
        if isinstance(data, list):
            out = [r for m in data if (r := handle_request(m)) is not None]
            return 200, out
        out = handle_request(data)
        return 200, out


def run_http(port: int, host: str = "127.0.0.1") -> None:
    """独立 HTTP 模式（只在单独部署 MCP、不用主服务 /mcp 时使用）。"""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send_json(self, obj, status: int = 200, session_id: str = "music-mcp"):
            if obj is None:
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Mcp-Session-Id", session_id)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Mcp-Session-Id, MCP-Protocol-Version")
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Mcp-Session-Id, MCP-Protocol-Version")
            self.end_headers()

        def do_GET(self):
            if self.path.rstrip("/") == "/mcp":
                self._send_json({"name": SERVER_NAME, "version": SERVER_VERSION, "status": "ok"})
            else:
                self._send_json({"error": "not found"}, status=404)

        def do_DELETE(self):
            self._send_json(None)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8")
            status, out = handle_http_post(raw)
            self._send_json(out, status=status, session_id=self.headers.get("Mcp-Session-Id") or "music-mcp")

    httpd = ThreadingHTTPServer((host, port), Handler)
    print(f"cloud-music-importer MCP listening on http://{host}:{port}/mcp", file=sys.stderr, flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--http" in args:
        idx = args.index("--http")
        port = int(args[idx + 1]) if len(args) > idx + 1 else 8765
        run_http(port)
    else:
        run_stdio()
