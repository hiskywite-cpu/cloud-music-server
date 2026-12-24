"""夸克分享链接搜索（可插拔多源实现，纯标准库）。"""
from __future__ import annotations

import json
import re
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 实测可用：so.252035.xyz 为开源 PanSou 的公开实例（TG 频道聚合搜索）
DEFAULT_PANSOU_URLS = [
    "https://so.252035.xyz",
]

QUARK_LINK_RE = re.compile(r"https?://(?:www\.)?pan\.quark\.cn/s/([A-Za-z0-9]+)(?:\?pwd=([A-Za-z0-9]+))?")


def extract_quark_links(text: str) -> list[dict]:
    """从任意文本提取夸克链接（兼容 pwd 参数和'提取码：xxxx'文字），按 pwd_id 去重。"""
    if not text:
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for m in QUARK_LINK_RE.finditer(text):
        pwd_id = m.group(1)
        if not pwd_id or pwd_id in seen:
            continue
        seen.add(pwd_id)
        passcode = m.group(2) or ""
        if not passcode:
            tail = text[m.end(): m.end() + 80]
            pm = re.search(r"(?:提取码|密码|访问码)\s*[:：]?\s*([A-Za-z0-9]{4})\b", tail)
            if pm:
                passcode = pm.group(1)
        out.append(
            {
                "url": f"https://pan.quark.cn/s/{pwd_id}",
                "pwd_id": pwd_id,
                "passcode": passcode,
                "title": "",
                "note": "",
                "source": "manual",
            }
        )
    return out


def _norm_url(pwd_id: str) -> str:
    return f"https://pan.quark.cn/s/{pwd_id}"


def _dedup(items: list[dict], exclude_keywords: list[str] | None = None) -> list[dict]:
    exclude_keywords = exclude_keywords or []
    out: list[dict] = []
    seen: set[str] = set()
    for it in items:
        pwd_id = it.get("pwd_id") or ""
        if not pwd_id or pwd_id in seen:
            continue
        note = (it.get("note") or "") + " " + (it.get("title") or "")
        if any(kw and kw in note for kw in exclude_keywords):
            continue
        seen.add(pwd_id)
        it["url"] = _norm_url(pwd_id)
        out.append(it)
    return out


def search_pansou(
    query: str,
    base_url: str,
    timeout: float = 15.0,
    extra_body: dict | None = None,
    headers: dict | None = None,
) -> list[dict]:
    """调用 PanSou /api/search 搜索夸克分享链接（优先 src=tg，命中率最高）。"""
    base = base_url.rstrip("/")
    if base.endswith("/api"):
        endpoint = base + "/search"
    else:
        endpoint = base + "/api/search"

    body = {"kw": query, "cloud_types": ["quark"], "res": "all", "src": "tg"}
    if extra_body:
        body.update(extra_body)

    hdrs = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": DEFAULT_UA,
    }
    if headers:
        hdrs.update(headers)

    last_exc: Exception | None = None
    raw_text = ""
    for src in ([body.get("src", "tg"), "all"] if body.get("src") != "all" else ["all"]):
        body["src"] = src
        try:
            req = urllib.request.Request(
                endpoint,
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers=hdrs,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_text = resp.read().decode("utf-8", "ignore")
            parsed = json.loads(raw_text)
            inner = parsed.get("data") if isinstance(parsed, dict) and isinstance(parsed.get("data"), dict) else parsed
            results: list[dict] = []
            if isinstance(inner, dict):
                merged = inner.get("merged_by_type")
                if isinstance(merged, dict):
                    for item in merged.get("quark") or []:
                        for lnk in extract_quark_links(item.get("url") or ""):
                            lnk["title"] = item.get("note") or item.get("title") or ""
                            lnk["note"] = item.get("note") or ""
                            lnk["source"] = "pansou:" + (item.get("source") or base)
                            if item.get("password") and not lnk.get("passcode"):
                                lnk["passcode"] = item["password"]
                            results.append(lnk)
                for r in inner.get("results") or []:
                    if not isinstance(r, dict):
                        continue
                    for l in r.get("links") or []:
                        url = (l or {}).get("url") or ""
                        if l.get("type") != "quark" and "pan.quark.cn" not in url:
                            continue
                        for lnk in extract_quark_links(url):
                            lnk["title"] = l.get("work_title") or r.get("title") or ""
                            lnk["note"] = r.get("title") or ""
                            lnk["source"] = "pansou:" + (r.get("channel") or base)
                            if l.get("password") and not lnk.get("passcode"):
                                lnk["passcode"] = l["password"]
                            results.append(lnk)
                results = _dedup(results)
                if results:
                    return results
        except Exception as exc:  # 尝试下一个 src
            last_exc = exc
            continue
    if not raw_text and last_exc is not None:
        raise last_exc
    return []


def search_bing(query: str, timeout: float = 12.0) -> list[dict]:
    """必应网页检索兜底（尽力而为）。"""
    q = urllib.parse.quote(f'{query} pan.quark.cn/s')
    url = f"https://cn.bing.com/search?q={q}&setlang=zh-hans&ensearch=0"
    req = urllib.request.Request(url, headers={"User-Agent": DEFAULT_UA, "Accept-Language": "zh-CN,zh;q=0.9"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        html = resp.read().decode("utf-8", "ignore")
    out: list[dict] = []
    for block in re.findall(r'<li class="b_algo".*?</li>', html, re.S):
        title_m = re.search(r"<h2.*?>(.*?)</h2>", block, re.S)
        title = re.sub(r"<.*?>", "", title_m.group(1)).strip() if title_m else ""
        for lnk in extract_quark_links(block):
            lnk["title"] = title
            lnk["source"] = "bing"
            out.append(lnk)
    for lnk in extract_quark_links(html):
        lnk["source"] = "bing"
        out.append(lnk)
    return _dedup(out)


def search_shares_with_errors(
    query: str,
    config: dict | None = None,
    limit: int = 15,
    timeout: float = 15.0,
) -> tuple[list[dict], list[str]]:
    """多源并发搜索，单个源失败不影响整体；返回 (候选列表, 错误信息列表)。"""
    cfg = dict(config or {})
    pansou_urls = cfg.get("pansou_urls") or DEFAULT_PANSOU_URLS
    enable_bing = bool(cfg.get("enable_bing", False))
    exclude_keywords = cfg.get("exclude_keywords") or ["广告推广", "引流", "加微信"]
    pansou_token = cfg.get("pansou_token") or ""
    extra_body = cfg.get("pansou_extra_body") or {}

    items: list[dict] = []
    errors: list[str] = []

    # 输入本身就是链接时直接返回
    direct = extract_quark_links(query)
    if direct and len(direct) > 0 and len(query.strip()) < 300:
        return direct[:limit], []

    per_timeout = min(timeout, 12.0)
    with ThreadPoolExecutor(max_workers=min(len(pansou_urls) + (1 if enable_bing else 0), 6)) as pool:
        futs = {}
        for u in pansou_urls:
            hdrs = {"Authorization": f"Bearer {pansou_token}"} if pansou_token else {}
            fut = pool.submit(search_pansou, query, u, per_timeout, extra_body, hdrs)
            futs[fut] = u
        if enable_bing:
            futs[pool.submit(search_bing, query, per_timeout)] = "bing"

        for fut in as_completed(futs):
            src_label = futs[fut]
            try:
                items.extend(fut.result(timeout=per_timeout + 2))
            except Exception as exc:
                errors.append(f"{src_label}: {exc}")

    merged = _dedup(items, exclude_keywords)
    return merged[: max(limit * 4, limit)], errors


def search_shares(
    query: str,
    config: dict | None = None,
    limit: int = 15,
    timeout: float = 15.0,
) -> list[dict]:
    res, _ = search_shares_with_errors(query, config=config, limit=limit, timeout=timeout)
    return res
