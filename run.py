"""Cloud Music Server launcher."""
from __future__ import annotations

import argparse
import logging
import signal
import subprocess
import sys
import threading
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def ensure_dependencies() -> None:
    """检查可选依赖（绝不阻塞 HTTP 服务启动）。

    - mutagen：纯 Python 已内置在 vendor/ 中，离线即可用；若都没有才在后台尝试安装。
    - Pillow：仅用于封面缩略图与 JPEG 占位图，缺失时服务端会自动降级为内置占位图；
      把 Pillow 放到后台守护线程静默安装，装好后后续请求自动可用，新用户双击启动无需干等 pip。
    """
    root = Path(__file__).resolve().parent
    vendor = root / "vendor"
    if str(vendor) not in sys.path:
        sys.path.append(str(vendor))
    missing = []
    try:
        import mutagen  # noqa: F401
    except ImportError:
        missing.append("mutagen")
    try:
        import PIL  # noqa: F401
    except ImportError:
        missing.append("Pillow")
    if not missing:
        return

    def _install_bg():
        print(f"[setup] 后台自动安装可选依赖（不影响现在使用）: {', '.join(missing)} ...", flush=True)
        try:
            subprocess.run(
                [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                 "--target", str(vendor), *missing],
                timeout=300, check=False,
            )
        except Exception as exc:
            print(f"[warn] 可选依赖自动安装跳过（{exc}）；基础播放与曲库功能不受影响", flush=True)

    threading.Thread(target=_install_bg, name="dep-setup", daemon=True).start()


ensure_dependencies()

from app.config import DATA_DIR, load_config  # noqa: E402
from app.db import init_db  # noqa: E402
from app.server import create_server, start_auto_scan  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Cloud Music Subsonic Server (Quark / Aliyun + MCP)")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    init_db()
    cfg = load_config()
    host = args.host or cfg["server"]["host"]
    port = args.port or cfg["server"]["port"]
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    pid_file = DATA_DIR / "server.pid"
    pid_file.write_text(str(__import__("os").getpid()), encoding="ascii")
    stop = threading.Event()
    server = create_server(host, port)
    print(f"Cloud Music Server: http://127.0.0.1:{port}")
    print(f"MCP (music search/import): http://127.0.0.1:{port}/mcp")
    from app.server import _local_ips
    for ip in _local_ips():
        if ip != "127.0.0.1":
            print(f"LAN / Subsonic URL: http://{ip}:{port}")
    print(f"Default account: {cfg['server']['username']} / {cfg['server']['password']} (change it in Settings)")
    start_auto_scan(stop)
    try:
        from app import enrich
        enrich.start_enrich_worker()
    except Exception:
        logging.getLogger(__name__).exception("Enrichment worker failed to start")

    def shutdown(*_):
        stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    try:
        server.serve_forever()
    finally:
        stop.set()
        server.server_close()
        pid_file.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
