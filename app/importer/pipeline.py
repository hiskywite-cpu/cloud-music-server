"""音乐歌单导入流水线（上传优先）：

你发歌单 -> 解析「歌手 / 歌名」 -> 本地记录+夸克目录双重查重（重复跳过）
-> 多源搜索并下载该曲最优音质（FLAC 无损 > 320K MP3 > 128K）到本地临时目录
-> 通过夸克官方分片上传（支持 MD5/SHA1 秒传）写入你指定的夸克目录，统一命名为「歌手 - 歌名.扩展名」
-> 记录到 SQLite 并清理本地临时文件。
"""
from __future__ import annotations

import json
import shutil
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .musiclib import (
    is_audio_file,
    parse_playlist,
    score_file_match,
)
from .music_source import clean_filename_part, cleanup_downloaded_file, find_best_track
from .quark import QuarkClient, QuarkError
from .quark_upload import QuarkUploader
from .store import Store

# app/importer/pipeline.py -> 项目根目录为 parents[2]（cloud-music-server/）
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "data" / "importer_config.json"
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "music_import.db"

DEFAULT_DOWNLOAD_DIR = PROJECT_ROOT / "downloads_cache"


def load_config(config_path: str | Path | None = None) -> dict:
    """读取搜歌/导入配置。

    默认直接复用 cloud-music-server 主配置 `config.json` 的 `importer` 段，
    并且网盘凭证与主服务共用同一份文件（data/secrets/ 下的夸克 Cookie / 阿里 Token），
    无需在旧 music-importer 目录里再维护一份。
    """
    cfg: dict[str, Any] = {
        "target_root": "/音乐/歌单",
        "scan_extra_dirs": [],
        "group_by_artist": True,        # 是否在目标目录下按歌手建子目录
        "preferred_formats": ["flac", "320k", "128k"],
        "max_candidates": 6,            # 单曲最多尝试下载的候选数
        "download_timeout": 20,         # 单次下载超时基数（秒）
        "download_extras": True,        # 尝试同时上传同名 .lrc 歌词
        "cleanup_after_upload": True,   # 上传成功后删除本地临时音频
        "index_cache_ttl": 300,
        "storage_provider": "aliyun",
    }
    import os

    p = Path(config_path or os.environ.get("MUSIC_IMPORTER_CONFIG") or DEFAULT_CONFIG_PATH)
    if p.exists():
        try:
            cfg.update(json.loads(p.read_text(encoding="utf-8")))
        except Exception as exc:
            raise ValueError(f"读取配置文件失败 {p}: {exc}") from exc

    # 叠加主服务 config.json 的 importer 段与共享凭证路径
    try:
        from .. import config as _main_config

        mc = _main_config.load_config()
        imp = mc.get("importer") or {}
        for key in ("storage_provider", "target_root", "scan_extra_dirs", "group_by_artist",
                    "preferred_formats", "max_candidates", "download_timeout", "download_extras",
                    "cleanup_after_upload", "index_cache_ttl"):
            if imp.get(key) is not None:
                cfg[key] = imp[key]
        root = _main_config.ROOT_DIR

        def _abs(rel: str) -> str:
            q = Path(rel)
            return str(q if q.is_absolute() else root / q)

        cfg["quark_cookie_file"] = _abs(mc["providers"]["quark"]["cookie_file"])
        cfg["aliyun_token_file"] = _abs(mc["providers"]["aliyun"]["token_file"])
    except Exception:
        pass

    # 环境变量覆盖（便于 Docker / 容器部署）
    if os.environ.get("STORAGE_PROVIDER"):
        cfg["storage_provider"] = os.environ["STORAGE_PROVIDER"].strip()
    if os.environ.get("TARGET_ROOT"):
        cfg["target_root"] = os.environ["TARGET_ROOT"].strip()
    return cfg


def resolve_cookie(cfg: dict, config_path: str | Path | None = None) -> str:
    """优先级：config.json 的 quark_cookie -> quark_cookie_file -> 环境变量 QUARK_COOKIE。"""
    import os

    cookie = (cfg.get("quark_cookie") or "").strip()
    cookie_file = cfg.get("quark_cookie_file") or "quark_cookie.txt"
    if not cookie and cookie_file:
        fp = Path(cookie_file)
        if not fp.is_absolute():
            fp = Path(config_path or DEFAULT_CONFIG_PATH).parent / fp
        if fp.exists():
            cookie = fp.read_text(encoding="utf-8").strip()
    if not cookie:
        cookie = os.environ.get("QUARK_COOKIE", "").strip()
    if cookie.lower().startswith("cookie:"):
        cookie = cookie.split(":", 1)[1].strip()
    if not cookie:
        raise QuarkError(
            "未配置夸克 Cookie。请把夸克网页版 Cookie 粘贴保存到 "
            f"{Path(config_path or DEFAULT_CONFIG_PATH).parent / 'quark_cookie.txt'}，"
            "或在 config.json 的 quark_cookie 字段中填写。"
        )
    return cookie


class MusicImporter:
    """流水线门面（供 CLI 和 MCP 共用）。"""

    def __init__(
        self,
        cookie: str | None = None,
        config: dict | None = None,
        config_path: str | Path | None = None,
        store: Store | None = None,
        client: QuarkClient | None = None,
        uploader: QuarkUploader | None = None,
    ) -> None:
        self.config_path = config_path or DEFAULT_CONFIG_PATH
        # 无论是否自定义 config，都先合并一次主配置（保证共享凭证路径/默认字段齐全）
        base = load_config(self.config_path)
        if config:
            base.update(config)
        self.cfg = dict(base)
        self._client = client
        self._cookie_override = cookie
        self.uploader = uploader
        self.store = store or Store(str(DEFAULT_DB_PATH))
        # 必须用 RLock（可重入锁）！原代码用 threading.Lock()，
        # get_uploader() 在持有锁时访问 self.client 属性（内部再次 with self._lock），
        # 导致首次上传时 100% 死锁，下载完成后任务永远卡死无进度。
        self._lock = threading.RLock()

    @property
    def provider(self) -> str:
        return (self.cfg.get("storage_provider") or "quark").strip().lower()

    @property
    def provider_label(self) -> str:
        return "阿里云盘" if self.provider == "aliyun" else "夸克网盘"

    def _load_aliyun_token(self) -> str:
        tok_file = self.cfg.get("aliyun_token_file") or "aliyun_token.json"
        fp = Path(tok_file)
        if not fp.is_absolute():
            fp = Path(self.config_path).parent / fp
        if fp.exists():
            try:
                d = json.loads(fp.read_text(encoding="utf-8"))
                return d.get("refresh_token") or ""
            except Exception:
                pass
        import os
        return os.environ.get("ALIYUN_REFRESH_TOKEN", "").strip()

    @property
    def client(self):
        with self._lock:
            if self._client is None:
                if self.provider == "aliyun":
                    from .aliyun import AliyunClient
                    rt = self.cfg.get("aliyun_refresh_token") or self._load_aliyun_token()
                    if not rt:
                        raise RuntimeError("未配置阿里云盘 refresh_token，请先扫码授权阿里云盘。")
                    # 与主服务共用同一份 token 文件，刷新后写回（阿里 refresh_token 每次刷新都会轮换）
                    tok_file = self.cfg.get("aliyun_token_file") or ""
                    access = ""
                    try:
                        if tok_file and Path(tok_file).exists():
                            d = json.loads(Path(tok_file).read_text(encoding="utf-8"))
                            access = d.get("access_token") or ""
                            rt = d.get("refresh_token") or rt
                    except Exception:
                        pass
                    self._client = AliyunClient(rt, access_token=access, token_file=tok_file or None)
                else:
                    ck = self._cookie_override or resolve_cookie(load_config(self.config_path), self.config_path)
                    self._client = QuarkClient(ck)
                self.uploader = None
            return self._client

    def get_uploader(self):
        if self.uploader is not None:
            return self.uploader
        # 先取 client（自带 RLock），再进锁赋值，双重避免嵌套死锁
        c = self.client
        with self._lock:
            if self.uploader is None:
                if self.provider == "aliyun":
                    from .aliyun import AliyunUploader
                    self.uploader = AliyunUploader(c)
                else:
                    self.uploader = QuarkUploader(c)
            return self.uploader

    # ------------------------------------------------------------------
    # 查重索引
    # ------------------------------------------------------------------
    def _get_remote_files_index(
        self, target_root: str, extra_dirs: list[str], refresh: bool = False
    ) -> list[dict]:
        ttl = int(self.cfg.get("index_cache_ttl", 300))
        key = f"file_index:{self.provider}:" + target_root + ":" + ",".join(extra_dirs or [])
        now = time.time()
        if not refresh:
            cached = self.store.get_kv(key)
            ts_raw = self.store.get_kv(key + ":ts")
            if cached and ts_raw:
                try:
                    if now - float(ts_raw) < ttl:
                        return json.loads(cached)
                except Exception:
                    pass

        files: list[dict] = []
        seen_fids: set[str] = set()
        for d in [target_root] + list(extra_dirs or []):
            if not d:
                continue
            root_fid = self.client.find_dir(d)
            if not root_fid:
                continue
            try:
                walked = self.client.walk_files(root_fid, max_depth=5)
            except Exception:
                continue
            for f in walked:
                fid = f.get("fid")
                if fid in seen_fids:
                    continue
                seen_fids.add(fid)
                files.append(
                    {
                        "file_name": f.get("file_name", ""),
                        "path": (d.rstrip("/") + "/" + f.get("path", "")),
                    }
                )
        try:
            self.store.set_kv(key, json.dumps(files, ensure_ascii=False))
            self.store.set_kv(key + ":ts", str(now))
        except Exception:
            pass
        return files

    @staticmethod
    def _match_in_index(index: list[dict], artist: str, title: str) -> dict | None:
        for item in index:
            fn = item["file_name"]
            if not is_audio_file(fn):
                continue
            sc = score_file_match(fn, item["path"], artist, title)
            if sc >= 68:
                return {"file_name": fn, "path": item["path"], "score": sc}
        return None

    def _storage_tag(self, p: str) -> str:
        return f"aliyun:{p}" if self.provider == "aliyun" and not p.startswith("aliyun:") else p

    def _target_subdir(self, target_root: str, artist: str) -> str:
        root = target_root.rstrip("/") or "/"
        if self.cfg.get("group_by_artist", True) and artist:
            return f"{root}/{clean_filename_part(artist)}"
        return root

    # ------------------------------------------------------------------
    # 单曲导入（下载 -> 上传）
    # ------------------------------------------------------------------
    def import_candidate_track(
        self,
        candidate: dict,
        target_root: str,
        index: list[dict],
        dry_run: bool = False,
        force: bool = False,
        download_extras: bool | None = None,
        stage_cb=None,
    ) -> dict:
        """按用户明确选中的候选（音质/版本固定）下载并上传到网盘。"""
        from .music_source import download_track

        artist = str(candidate.get("artist") or "")
        title = str(candidate.get("title") or "track")
        track_info = {"artist": artist, "title": title}
        dest_subdir = self._target_subdir(target_root, artist)
        extras_flag = bool(self.cfg.get("download_extras", True)) if download_extras is None else bool(download_extras)

        if not force:
            existing = self.store.find_existing(artist, title)
            if existing and not existing.get("_fuzzy_artist"):
                hist_path = existing.get("target_path") or ""
                hist_provider = "aliyun" if hist_path.startswith("aliyun:/") else "quark"
                if hist_provider == self.provider and self._match_in_index(index, artist, title):
                    return {
                        "status": "skipped_existing",
                        "reason": f"已导入过到{self.provider_label}（歌手+歌名一致）",
                        "track": track_info, "existing_path": hist_path.replace("aliyun:", "", 1) if hist_path.startswith("aliyun:") else hist_path,
                    }
            dup = self._match_in_index(index, artist, title)
            if dup and not force:
                return {
                    "status": "skipped_existing",
                    "reason": f"{self.provider_label}目录已存在（{dup['file_name']}）",
                    "track": track_info, "existing_path": dup["path"],
                }

        def _stage(msg):
            if stage_cb:
                try:
                    stage_cb(msg)
                except Exception:
                    pass

        work_dir = tempfile.mkdtemp(prefix="music_dl_")
        try:
            timeout = float(self.cfg.get("download_timeout", 20))
            _stage("正在从音源下载音频文件…")
            dl = download_track(candidate, work_dir, timeout=max(20.0, timeout * 2), download_extras=False)
            _stage("下载完成（" + str(round(dl.get('size', 0) / 1048576, 1)) + " MB），准备上传网盘…")
            real_artist = clean_filename_part(artist)
            real_title = clean_filename_part(title)
            ext = dl.get("ext") or "mp3"
            from .. import config as _mcfg
            allowed={e.lower() for e in _mcfg.load_config()["scan"]["audio_formats"]}
            if "."+ext.lower() not in allowed: raise RuntimeError(f"下载产物 .{ext} 不在曲库白名单 {sorted(allowed)}")
            remote_name = f"{real_artist} - {real_title}.{ext}" if real_artist else f"{real_title}.{ext}"
            if dry_run:
                return {
                    "status": "dry_run", "track": track_info, "quality": dl.get("quality"), "ext": ext,
                    "size_mb": round(dl.get("size", 0) / (1024 * 1024), 2), "source": candidate.get("source"),
                    "dest_path": f"{dest_subdir}/{remote_name}",
                }
            _stage(f"正在上传到{self.provider_label}：{dest_subdir}（优先秒传，失败则分片上传）…")
            dest_fid = self.client.ensure_dir(dest_subdir)
            up = self.get_uploader().upload_file(dl["path"], dest_fid, remote_name=remote_name)
            _stage("上传完成" + ("（秒传成功）" if up.get("instant") else ""))
            target_path = f"{dest_subdir}/{up.get('file_name') or remote_name}"
            self.store.record_import(
                artist, title, up.get("file_name") or remote_name,
                str(up.get("fid") or ""), dest_fid,
                self._storage_tag(target_path), f"music:{candidate.get('source', '')}",
            )
            index.append({"file_name": up.get("file_name") or remote_name, "path": target_path})
            return {
                "status": "imported", "track": track_info, "quality": dl.get("quality"), "ext": ext,
                "size_mb": round(dl.get("size", 0) / (1024 * 1024), 2), "instant_upload": bool(up.get("instant")),
                "file_name": up.get("file_name") or remote_name, "target_path": target_path,
                "source": candidate.get("source"),
            }
        except Exception as exc:
            return {"status": "not_found", "reason": f"下载/上传失败: {str(exc)[:220]}", "track": track_info}
        finally:
            if dry_run or bool(self.cfg.get("cleanup_after_upload", True)):
                try:
                    shutil.rmtree(work_dir, ignore_errors=True)
                except Exception:
                    pass

    def import_track(
        self,
        artist: str,
        title: str,
        target_root: str,
        index: list[dict],
        dry_run: bool = False,
        force: bool = False,
        download_extras: bool | None = None,
    ) -> dict:
        track_info = {"artist": artist, "title": title}
        dest_subdir = self._target_subdir(target_root, artist)

        # 1. 本地历史查重（仅当目标目录与历史记录所属网盘一致时才跳过）
        if not force:
            existing = self.store.find_existing(artist, title)
            if existing and not existing.get("_fuzzy_artist"):
                hist_path = existing.get("target_path") or ""
                # 阿里云盘路径存为 aliyun:/...，夸克为普通路径；若历史路径前缀不一致则说明是另一块网盘
                hist_provider = "aliyun" if hist_path.startswith("aliyun:/") else "quark"
                if hist_provider == self.provider:
                    return {
                        "status": "skipped_existing",
                        "reason": f"本地已导入过到{self.provider_label}（歌手+歌名一致）",
                        "track": track_info,
                        "existing_path": hist_path.replace("aliyun:", "", 1) if hist_path.startswith("aliyun:") else hist_path,
                    }

        # 2. 当前网盘现有文件查重
        dup = self._match_in_index(index, artist, title)
        if dup and not force:
            self.store.record_import(
                artist, title, dup["file_name"], "", "", self._storage_tag(dup["path"]), "", status="success"
            )
            return {
                "status": "skipped_existing",
                "reason": f"{self.provider_label}目录已存在（{dup['file_name']}，匹配度 {dup['score']}）",
                "track": track_info,
                "existing_path": dup["path"],
            }

        # 3. 下载最优音质
        extras_flag = (
            bool(download_extras)
            if download_extras is not None
            else bool(self.cfg.get("download_extras", True))
        )
        work_dir = tempfile.mkdtemp(prefix="music_dl_")
        try:
            dl = find_best_track(
                artist,
                title,
                dest_dir=work_dir,
                timeout=float(self.cfg.get("download_timeout", 20)),
                max_candidates=int(self.cfg.get("max_candidates", 6)),
                download_extras=extras_flag,
            )
            cand = dl.get("candidate") or {}
            real_artist = clean_filename_part(artist) if artist else clean_filename_part(cand.get("artist") or "")
            real_title = clean_filename_part(title or cand.get("title") or "track")
            ext = dl.get("ext") or "mp3"
            remote_name = f"{real_artist} - {real_title}.{ext}" if real_artist else f"{real_title}.{ext}"

            if dry_run:
                return {
                    "status": "dry_run",
                    "track": track_info,
                    "quality": dl.get("quality"),
                    "ext": ext,
                    "size_mb": round(dl.get("size", 0) / (1024 * 1024), 2),
                    "source": cand.get("source"),
                    "matched_artist": cand.get("artist"),
                    "matched_title": cand.get("title"),
                    "dest_path": f"{dest_subdir}/{remote_name}",
                }

            # 4. 上传到夸克
            dest_fid = self.client.ensure_dir(dest_subdir)
            up = self.get_uploader().upload_file(dl["path"], dest_fid, remote_name=remote_name)
            target_path = f"{dest_subdir}/{up.get('file_name') or remote_name}"

            # 5. 可选上传同名歌词（best-effort，失败不影响歌曲）
            lrc_uploaded = False
            try:
                local_lrc = Path(dl["path"]).with_suffix(".lrc")
                if extras_flag and local_lrc.exists():
                    lrc_remote = Path(remote_name).stem + ".lrc"
                    self.get_uploader().upload_file(str(local_lrc), dest_fid, remote_name=lrc_remote)
                    lrc_uploaded = True
            except Exception:
                lrc_uploaded = False

            self.store.record_import(
                artist,
                title,
                up.get("file_name") or remote_name,
                str(up.get("fid") or ""),
                dest_fid,
                self._storage_tag(target_path),
                f"music:{cand.get('source', '')}",
            )
            index.append({"file_name": up.get("file_name") or remote_name, "path": target_path})
            return {
                "status": "imported",
                "track": track_info,
                "quality": dl.get("quality"),
                "ext": ext,
                "size_mb": round(dl.get("size", 0) / (1024 * 1024), 2),
                "instant_upload": bool(up.get("instant")),
                "lrc_uploaded": lrc_uploaded,
                "file_name": up.get("file_name") or remote_name,
                "target_path": target_path,
                "source": cand.get("source"),
            }
        except Exception as exc:
            return {
                "status": "not_found",
                "reason": f"未能下载并上传: {str(exc)[:240]}",
                "track": track_info,
            }
        finally:
            cleanup_after = bool(self.cfg.get("cleanup_after_upload", True))
            if dry_run or cleanup_after:
                try:
                    import shutil

                    shutil.rmtree(work_dir, ignore_errors=True)
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # 歌单批量导入
    # ------------------------------------------------------------------
    def import_playlist(
        self,
        text: str,
        order: str = "artist_first",
        target_dir: str | None = None,
        extra_scan_dirs: list[str] | None = None,
        dry_run: bool = False,
        force: bool = False,
        limit: int = 0,
        download_extras: bool | None = None,
        progress: Callable[[str], None] | None = None,
        workers: int = 1,
        **_: Any,
    ) -> dict:
        playlist_name = ""
        from .netease import extract_playlist_id, fetch_netease_playlist

        pid, _ = extract_playlist_id(text)
        if pid and ("163" in text or "http" in text or text.strip().isdigit()):
            fetched = fetch_netease_playlist(pid)
            tracks = parse_playlist(fetched["playlist_text"], order="artist_first")
            playlist_name = fetched.get("playlist_name") or ""
        else:
            tracks = parse_playlist(text, order=order)
        if limit and limit > 0:
            tracks = tracks[:limit]
        target_root = (target_dir or self.cfg.get("target_root") or "/音乐/歌单").strip()
        extra_dirs = extra_scan_dirs if extra_scan_dirs is not None else self.cfg.get("scan_extra_dirs", [])

        index: list[dict] = []
        if tracks and not dry_run:
            index = self._get_remote_files_index(target_root, extra_dirs, refresh=False)
        elif tracks and dry_run:
            try:
                index = self._get_remote_files_index(target_root, extra_dirs, refresh=False)
            except Exception:
                index = []

        result: dict[str, Any] = {
            "playlist_name": playlist_name,
            "target_dir": target_root,
            "mode": "download_upload",
            "dry_run": dry_run,
            "total_parsed": len(tracks),
            "imported": [],
            "skipped_existing": [],
            "not_found": [],
            "failed": [],
            "dry_run_items": [],
        }

        if not tracks:
            result["summary"] = "未解析到有效歌曲，请检查歌单格式。"
            return result

        from concurrent.futures import ThreadPoolExecutor, as_completed

        def _process_item(idx: int, t: dict) -> tuple[int, dict]:
            artist, title = t["artist"], t["title"]
            label = f"{artist + ' - ' if artist else ''}{title}"
            if progress:
                progress(f"[{idx}/{len(tracks)}] 正在处理：{label}")
            try:
                r = self.import_track(
                    artist=artist,
                    title=title,
                    target_root=target_root,
                    index=index,
                    dry_run=dry_run,
                    force=force,
                    download_extras=download_extras,
                )
            except Exception as exc:
                r = {"status": "failed", "track": {"artist": artist, "title": title}, "reason": str(exc)[:200]}
            return idx, r

        if workers and workers > 1:
            out_pairs: list[tuple[int, dict]] = []
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = [pool.submit(_process_item, i, t) for i, t in enumerate(tracks, 1)]
                for fut in as_completed(futs):
                    out_pairs.append(fut.result())
            ordered_results = [r for _, r in sorted(out_pairs, key=lambda x: x[0])]
        else:
            ordered_results = [_process_item(i, t)[1] for i, t in enumerate(tracks, 1)]

        for r in ordered_results:
            st = r.get("status")
            if st == "imported":
                result["imported"].append(r)
            elif st == "skipped_existing":
                result["skipped_existing"].append(r)
            elif st == "not_found":
                result["not_found"].append(r)
            elif st == "dry_run":
                result["dry_run_items"].append(r)
            else:
                result["failed"].append(r)

        if dry_run:
            result["summary"] = (
                f"预演完成：共 {len(tracks)} 首，查到最优音质可导入 {len(result['dry_run_items'])} 首，"
                f"已存在跳过 {len(result['skipped_existing'])} 首，未找到 {len(result['not_found'])} 首（未写入网盘）。"
            )
        else:
            result["summary"] = (
                f"处理 {len(tracks)} 首：成功上传 {len(result['imported'])} 首，"
                f"重复跳过 {len(result['skipped_existing'])} 首，未找到/失败 {len(result['not_found'])} 首。"
                f"目标目录：{target_root}"
            )
        return result

    def check_connection(self) -> dict:
        info = self.client.test_connection()
        return {"ok": True, "nickname": info.get("nickname") or info.get("member_name") or info, "raw": info}
