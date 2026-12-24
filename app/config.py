"""全局配置管理：config.json 读写、默认值合并、首次运行凭证种子复制。"""
from __future__ import annotations

import copy
import json
import shutil
import threading
import uuid
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config.json"
DATA_DIR = ROOT_DIR / "data"
SECRETS_DIR = DATA_DIR / "secrets"
COVERS_DIR = DATA_DIR / "covers"

# 音频格式白名单：默认只扫 FLAC 和 MP3，其余格式用户可在设置里勾选开启
DEFAULT_FORMATS = [".flac", ".mp3"]
EXTRA_FORMATS = [".m4a", ".aac", ".wav", ".ogg", ".oga", ".opus", ".ape", ".wma", ".aiff", ".aif", ".dsf", ".dff"]

# 旧 music-importer 目录仅作为「首次迁移来源」（复制历史导入库/凭证一次），
# 运行期不再依赖它；找不到旧目录也能正常工作。
IMPORTER_DIR = Path(__file__).resolve().parent.parent.parent / "music-importer"

DEFAULT_CONFIG: dict = {
    "server": {
        "host": "0.0.0.0",
        "port": 4533,
        "username": "admin",
        "password": "music123",
        "web_token": "",
        "mcp_token": "",
        "subsonic_max_bit_rate": 0,
    },
    "scan": {
        "audio_formats": DEFAULT_FORMATS,
        "roots": {
            "quark": ["/音乐"],
            "aliyun": ["/音乐", "/Music"],
        },
        "auto_scan_interval_minutes": 60,
        "scan_on_startup": True,
        "concurrency": 6,
        "read_tags": True,
        "max_tag_bytes": 524288,
    },
    # 单网盘模式：同一时间只激活并使用一个网盘（quark=夸克网盘 / aliyun=阿里云盘），
    # 切换后只扫描、只展出该网盘的音乐。providers.<p>.enabled 保留作可登录开关，
    # 实际"当前使用哪个网盘"以 providers.active 为准。
    "providers": {
        "active": "",
        "quark": {
            "enabled": True,
            "cookie_file": "data/secrets/quark_cookie.txt",
        },
        "aliyun": {
            "enabled": True,
            "token_file": "data/secrets/aliyun_token.json",
            "drive_type": "resource",
        },
    },
    "enrich": {
        "netease_enabled": True,
        "concurrency": 2,
        "fetch_lyrics": True,
        "fetch_covers": True,
    },
    "importer": {
        # 搜歌/歌单导入引擎（合并自 music-importer）：导入历史库、目标目录、默认上传网盘
        "imports_db": "data/music_import.db",
        "storage_provider": "aliyun",
        "target_root": "/音乐/歌单",
        "scan_extra_dirs": [],
        "group_by_artist": True,
        "preferred_formats": ["flac", "320k", "128k"],
        "max_candidates": 6,
        "download_timeout": 20,
        "download_extras": True,
        "cleanup_after_upload": True,
        "index_cache_ttl": 300,
        "workers": 3,
    },
}

_LOCK = threading.RLock()
_SEEDED = False

PROVIDER_IDS = ("quark", "aliyun")


def normalize_provider_fields(cfg: dict, explicit_active: bool = False) -> bool:
    """规范化「单网盘激活」字段并返回是否有改动。

    - providers.active 必须是 "quark"/"aliyun" 之一，或 ""（未登录/未启用）。
    - 旧配置（磁盘上还没写过 active）按历史 enabled 推断一次：只勾了一个 → 用它；
      两个都勾 → 默认 aliyun（原导入默认网盘）；都没勾 → ""。
    - 显式写 active（含 ""）表示用户已切换/退出登录，按 active 为准，不再反推。
    - providers.<p>.enabled 始终与 active 同步：只有 active 那个为 True。
    """
    prov = cfg.get("providers") or {}
    changed = False
    active = str(prov.get("active") or "").strip().lower()
    if active not in PROVIDER_IDS:
        if explicit_active:
            active = ""
        else:
            enabled = [p for p in PROVIDER_IDS if (prov.get(p) or {}).get("enabled", False)]
            if len(enabled) == 1:
                active = enabled[0]
            elif len(enabled) > 1:
                active = "aliyun" if "aliyun" in enabled else enabled[0]
            else:
                active = ""
    if prov.get("active") != active:
        prov["active"] = active
        changed = True
    for p in PROVIDER_IDS:
        if not isinstance(prov.get(p), dict):
            prov[p] = {}
        want = (active == p)
        if bool(prov[p].get("enabled", False)) != want:
            prov[p]["enabled"] = want
            changed = True
    cfg["providers"] = prov
    return changed


def active_provider(cfg: dict | None = None) -> str:
    """返回当前激活使用的网盘 ID（"quark"/"aliyun"），未激活时返回 ""。

    正常情况读 providers.active；兼容没有 active 字段的旧配置（按 enabled 推断）。
    """
    c = cfg or load_config()
    prov = c.get("providers") or {}
    a = str(prov.get("active") or "").strip().lower()
    if a in PROVIDER_IDS:
        return a
    if isinstance(prov.get("active"), str):  # 显式写了 active=""（已退出/未激活）
        return ""
    enabled = [p for p in PROVIDER_IDS if (prov.get(p) or {}).get("enabled", False)]
    if len(enabled) == 1:
        return enabled[0]
    if len(enabled) > 1:
        return "aliyun" if "aliyun" in enabled else enabled[0]
    return ""


def ensure_dirs() -> None:
    for d in (DATA_DIR, SECRETS_DIR, COVERS_DIR):
        d.mkdir(parents=True, exist_ok=True)


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def seed_credentials_once(cfg: dict) -> None:
    """首次启动若 secrets 目录还没有凭证文件，尝试从旧 music-importer 目录复制（仅迁移一次，绝不覆盖）。"""
    global _SEEDED
    if _SEEDED:
        return
    ensure_dirs()
    q_target = ROOT_DIR / cfg["providers"]["quark"]["cookie_file"]
    q_src = IMPORTER_DIR / "quark_cookie.txt"
    try:
        if not q_target.exists() and IMPORTER_DIR.is_dir() and q_src.exists() and q_src.read_text(encoding="utf-8").strip():
            shutil.copy2(q_src, q_target)
    except Exception:
        pass
    a_target = ROOT_DIR / cfg["providers"]["aliyun"]["token_file"]
    a_src = IMPORTER_DIR / "aliyun_token.json"
    try:
        if not a_target.exists() and IMPORTER_DIR.is_dir() and a_src.exists():
            obj = json.loads(a_src.read_text(encoding="utf-8"))
            if obj.get("refresh_token"):
                shutil.copy2(a_src, a_target)
    except Exception:
        pass
    _SEEDED = True


def load_config() -> dict:
    ensure_dirs()
    with _LOCK:
        raw: dict = {}
        if CONFIG_PATH.exists():
            try:
                # utf-8-sig 兼容 Windows 记事本保存的带 BOM 的 UTF-8 JSON
                raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
            except Exception:
                raw = {}
        cfg = _deep_merge(DEFAULT_CONFIG, raw)
        # 清洗音频格式，统一带点的小写后缀
        fmts = []
        for f in cfg["scan"].get("audio_formats", DEFAULT_FORMATS):
            if not isinstance(f, str):
                continue
            f = f.strip().lower()
            if not f:
                continue
            if not f.startswith("."):
                f = "." + f
            if f not in fmts:
                fmts.append(f)
        cfg["scan"]["audio_formats"] = fmts or list(DEFAULT_FORMATS)
        changed = False
        if not cfg["server"].get("web_token"):
            cfg["server"]["web_token"] = uuid.uuid4().hex
            changed = True
        raw_providers = raw.get("providers") if isinstance(raw, dict) else None
        explicit_active = isinstance(raw_providers, dict) and "active" in raw_providers
        if normalize_provider_fields(cfg, explicit_active=explicit_active):
            changed = True
        seed_credentials_once(cfg)
        if not CONFIG_PATH.exists() or changed:
            save_config(cfg)
        return cfg


def save_config(cfg: dict) -> None:
    ensure_dirs()
    with _LOCK:
        tmp = CONFIG_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(CONFIG_PATH)


def update_config(patch: dict) -> dict:
    with _LOCK:
        cfg = _deep_merge(load_config(), patch or {})
        # 规范化格式列表
        fmts = []
        for f in cfg["scan"].get("audio_formats", DEFAULT_FORMATS):
            if isinstance(f, str) and f.strip():
                f = f.strip().lower()
                if not f.startswith("."):
                    f = "." + f
                if f not in fmts:
                    fmts.append(f)
        cfg["scan"]["audio_formats"] = fmts or list(DEFAULT_FORMATS)
        normalize_provider_fields(cfg, explicit_active=True)
        save_config(cfg)
        return cfg


def public_config(cfg: dict | None = None) -> dict:
    """返回给前端的安全配置副本（不含密码与完整凭证）。"""
    c = copy.deepcopy(cfg or load_config())
    c["server"]["password_set"] = bool(c["server"].get("password"))
    c["server"]["password"] = ""
    c["server"]["web_token"] = ""
    c["providers"]["active"] = active_provider(c)
    return c
