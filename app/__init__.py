"""云盘音乐 Subsonic 服务器（夸克网盘 / 阿里云盘，内置搜歌 MCP）。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
VENDOR_DIR = ROOT_DIR / "vendor"
# vendor 放到 sys.path 末尾兜底：若环境已通过 pip install 安装了对应平台的 mutagen/Pillow 则优先使用系统包，
# 只有没安装时才使用项目内置 vendor（Windows 本地零安装开箱即用）。
if str(VENDOR_DIR) not in sys.path:
    sys.path.append(str(VENDOR_DIR))
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

__version__ = "1.1.0"
