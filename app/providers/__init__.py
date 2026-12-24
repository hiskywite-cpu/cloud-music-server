"""网盘 Provider 注册与统一数据结构说明。

所有 Provider 子类（QuarkProvider / AliyunProvider）必须实现以下接口：

    name: str  # "quark" 或 "aliyun"
    label: str # 展示名，如 "夸克网盘" / "阿里云盘"

    def test_connection(self) -> dict:
        # 成功返回 {"ok": True, "nickname": "...", ...}，失败抛异常或返回 {"ok": False, "error": "..."}
    def list_dir(self, fid: str = "") -> list[dict]:
        # 返回目录直接子项，fid 为空/根时返回根目录列表。每项 dict:
        #   {"fid": str, "name": str, "is_dir": bool, "size": int, "mtime": int(秒级时间戳)}
        # 注意：mtime 没有则返回 0。
    def find_fid(self, path: str) -> str | None:
        # 根据 "/音乐/歌单" 这样的路径逐层解析目录 fid（或文件 fid）。找不到返回 None。
    def download_url(self, fid: str) -> tuple[str, dict]:
        # 返回 (url, extra_headers)
        # Quark 必须返回 extra_headers={"User-Agent": ua, "Cookie": cookie_str}（缺一不可，否则 403）！
        # Aliyun 返回 {"User-Agent": ua} 即可。
    def download_range(self, fid: str, start: int, end: int) -> bytes:
        # 读取 [start, end] 闭区间字节（HTTP Range: bytes=start-end）。失败抛异常。
    def get_tags_chunk(self, fid: str, size: int, max_bytes: int) -> bytes:
        # 默认读前 max_bytes 字节；MP3 若无 ID3 或 ID3v2 尺寸超过 max_bytes，可扩展读取尾部 128 字节 ID3v1。
        ...

扫码登录接口（由 webui / 管理接口直接调用）：
- Quark:  start_quark_qr() -> {"token", "qr_url"}; finish_quark_qr(token) -> cookie str（阻塞轮询直到成功，后台线程跑）
- Aliyun: start_aliyun_qr() -> {"qr_url", "sid"}; finish_aliyun_qr(sid) -> tokens dict（后台线程轮询，成功后保存到 token_file）
"""
from __future__ import annotations


def get_provider(provider: str):
    """获取网盘 Provider 单例。懒加载避免循环依赖。"""
    if provider == "quark":
        from .quark_provider import QuarkProvider
        return QuarkProvider.get()
    if provider == "aliyun":
        from .aliyun_provider import AliyunProvider
        return AliyunProvider.get()
    raise ValueError(f"未知网盘类型: {provider}")


def all_providers() -> list:
    return [get_provider("quark"), get_provider("aliyun")]
