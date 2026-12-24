"""歌单解析、名称归一化、匹配打分与音频识别（纯标准库）。"""

from __future__ import annotations

import difflib
import json
import os
import re
import unicodedata

AUDIO_EXTS = {
    ".mp3", ".flac", ".wav", ".ape", ".m4a", ".aac", ".ogg", ".oga",
    ".opus", ".wma", ".dsf", ".dff", ".aiff", ".aif", ".alac", ".m4b",
}
COVER_LYRIC_EXTS = {".lrc", ".jpg", ".jpeg", ".png", ".webp"}

_URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"'）】]+", re.IGNORECASE)
_SEP_LINE_RE = re.compile(r"^[\-—–_=+*#~·.\s]{3,}$")
_HEADER_LINE_RE = re.compile(
    r"^(?:歌单|歌单名称|播放列表|曲目列表|歌曲列表|列表|playlist)\s*[:：]",
    re.IGNORECASE,
)
_INDEX_RES = (
    re.compile(r"^\s*\d{1,3}[.、]\s*"),
    re.compile(r"^\s*\d{1,2}\s+-\s+"),
)
_AUDIO_SUFFIX_RE = re.compile(
    r"\.(?:mp3|flac|wav|ape|m4a|aac|ogg|oga|opus|wma|dsf|dff|aiff|aif|alac|m4b)\s*$",
    re.IGNORECASE,
)
_BRACKET_RE = re.compile(r"\(([^()]*)\)|\[([^\[\]]*)\]|【([^【】]*)】")
_TRAILING_LIVE_RE = re.compile(r"\s*[-—–]\s*live\s*$", re.IGNORECASE)
_BOOK_RE = re.compile(r"^(.*?)《([^》]+)》(.*)$")

_EN_TAGS = (
    "live", "dj", "feat.", "feat ", "remix", "mix", "hq", "flac",
    "hires", "hi-res", "instrumental", "cover", "version", "edit",
)
_ZH_TAGS = (
    "现场", "伴奏", "翻唱", "纯音乐", "版本", "版", "剪辑", "铃声",
    "国語", "国语", "粤语", "重制", "重录",
)
_LIVE_PENALTY_WORDS = ("live", "现场", "伴奏", "instrumental", "铃声")
_BAD_WORDS = ("伴奏", "instrumental", "铃声", "剪辑", "片段", "试听", "小样", "demo")


def is_audio_file(filename: str) -> bool:
    if not filename or not isinstance(filename, str):
        return False
    return os.path.splitext(filename.strip())[1].lower() in AUDIO_EXTS


def norm_text(s: str) -> str:
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", str(s)).lower()
    return "".join(ch for ch in s if ch.isalnum())


def core_title(title: str) -> str:
    if not title:
        return ""
    name = unicodedata.normalize("NFKC", str(title)).strip()
    stem, ext = os.path.splitext(name)
    if ext.lower() in AUDIO_EXTS:
        name = stem.strip()

    def _repl(m: re.Match) -> str:
        inner = next(g for g in m.groups() if g is not None)
        low = inner.lower()
        if any(t in low for t in _EN_TAGS) or any(t in low for t in _ZH_TAGS):
            return " "
        return m.group(0)

    stripped = _BRACKET_RE.sub(_repl, name).strip()
    if not stripped or not norm_text(stripped):
        stripped = name
    stripped = _TRAILING_LIVE_RE.sub("", stripped).strip()
    result = norm_text(stripped)
    if not result:
        return norm_text(name)
    return result


def track_key(artist: str, title: str) -> str:
    return norm_text(artist) + "::" + core_title(title)


def _strip_index(s: str) -> str:
    for rx in _INDEX_RES:
        s2 = rx.sub("", s, count=1)
        if s2 != s:
            return s2.strip()
    return s.strip()


def _clean_piece(s: str) -> str:
    s = s.strip()
    s = s.strip("♪▶♫♬ \t")
    return re.sub(r"\s+", " ", s).strip()


def _extract_from_json_obj(obj) -> list[tuple[str, str, str]]:
    """从已解析 JSON 中提取 (artist, title, raw) 列表；无法识别返回 []。"""
    if isinstance(obj, dict):
        if isinstance(obj.get("playlist"), dict) and isinstance(obj["playlist"].get("tracks"), list):
            return _extract_from_json_obj(obj["playlist"]["tracks"])
        for key in ("songs", "tracks", "list", "data"):
            if isinstance(obj.get(key), list):
                res = _extract_from_json_obj(obj[key])
                if res or not obj[key]:
                    return res
        if isinstance(obj.get("songname"), str) or isinstance(obj.get("song"), str) or (
            isinstance(obj.get("name"), str) or isinstance(obj.get("title"), str)
        ):
            title = obj.get("name") or obj.get("title") or obj.get("song") or obj.get("songname") or ""
            title = str(title).strip()
            artist_val = obj.get("artist")
            if artist_val is None:
                artist_val = obj.get("singer")
            if artist_val is None:
                artist_val = obj.get("artists") or obj.get("ar")
            artists: list[str] = []
            if isinstance(artist_val, str):
                artists = [artist_val.strip()]
            elif isinstance(artist_val, list):
                for a in artist_val:
                    if isinstance(a, dict) and a.get("name"):
                        artists.append(str(a["name"]).strip())
                    elif isinstance(a, str) and a.strip():
                        artists.append(a.strip())
            elif isinstance(artist_val, dict) and artist_val.get("name"):
                artists = [str(artist_val["name"]).strip()]
            for extra_key in ("artistName", "singerName"):
                if not artists and obj.get(extra_key):
                    artists = [str(obj[extra_key]).strip()]
            artist = "/".join(a for a in artists if a)
            raw = json.dumps(obj, ensure_ascii=False)
            return [(artist, title, raw)] if title else []
        return []
    if isinstance(obj, list):
        out: list[tuple[str, str, str]] = []
        for item in obj:
            out.extend(_extract_from_json_obj(item))
        return out
    return []


def parse_playlist(text: str, order: str = "artist_first") -> list[dict]:
    if not text or not isinstance(text, str):
        return []

    collected: list[tuple[str, str, str]] = []
    parsed_json = False
    stripped = text.strip()
    if stripped.startswith(("[", "{")):
        try:
            obj = json.loads(stripped)
            rows = _extract_from_json_obj(obj)
            if rows:
                collected = rows
                parsed_json = True
        except Exception:
            pass

    if not parsed_json and "\n" in stripped:
        # 尝试 JSON Lines
        jl_rows: list[tuple[str, str, str]] = []
        hit = False
        for line in stripped.splitlines():
            ls = line.strip()
            if ls.startswith("{"):
                try:
                    obj = json.loads(ls)
                    rows = _extract_from_json_obj(obj)
                    if rows:
                        jl_rows.extend(rows)
                        hit = True
                except Exception:
                    pass
        if hit and jl_rows:
            collected = jl_rows
            parsed_json = True

    if not parsed_json:
        for raw_line in text.splitlines():
            line = _URL_RE.sub("", raw_line).strip()
            if not line:
                continue
            if _SEP_LINE_RE.match(line):
                continue
            if _HEADER_LINE_RE.match(line):
                continue
            line = line.lstrip("♪▶♫♬ \t").strip()
            line = _strip_index(line)
            line = _AUDIO_SUFFIX_RE.sub("", line).strip()
            line = _URL_RE.sub("", line).strip()
            if not line or _SEP_LINE_RE.match(line):
                continue

            artist, title = "", ""
            m_book = _BOOK_RE.match(line)
            if m_book:
                before, inside, after = _clean_piece(m_book.group(1)), _clean_piece(m_book.group(2)), _clean_piece(m_book.group(3))
                title = inside
                before = before.rstrip("-—–:：/").strip()
                after = after.lstrip("-—–:：/").strip()
                if before:
                    artist = before
                elif after:
                    artist = after
            else:
                parts = None
                if " - " in line:
                    parts = line.split(" - ", 1)
                elif re.search(r"\s+-\s+", line):
                    parts = re.split(r"\s+-\s+", line, maxsplit=1)
                else:
                    for sep in ("：", ":", "/"):
                        if sep in line:
                            parts = line.split(sep, 1)
                            break
                if parts is not None:
                    left, right = _clean_piece(parts[0]), _clean_piece(parts[1])
                    if order == "title_first":
                        title, artist = left, right
                    else:
                        artist, title = left, right
                else:
                    if len(line) > 120:
                        continue
                    title = _clean_piece(line)
                    artist = ""
            title = title.strip()
            artist = artist.strip()
            if not title:
                continue
            collected.append((artist, title, raw_line))

    result: list[dict] = []
    seen: set[str] = set()
    for artist, title, raw in collected:
        title = (title or "").strip()
        artist = (artist or "").strip()
        if not title:
            continue
        key = track_key(artist, title)
        if key in seen:
            continue
        seen.add(key)
        result.append({"artist": artist, "title": title, "raw": raw})
    return result


def extract_title_artist_from_filename(file_name: str, path: str = "") -> tuple[str, str]:
    name = os.path.basename(str(file_name or "").strip())
    stem, ext = os.path.splitext(name)
    clean_name = stem.strip() if ext.lower() in AUDIO_EXTS or ext else name.strip()
    clean_name = clean_name.lstrip("♪▶♫♬ \t").strip()
    clean_name = _strip_index(clean_name)
    clean_name = re.sub(r"\s+", " ", clean_name).strip()

    parts = None
    if " - " in clean_name:
        parts = clean_name.split(" - ", 1)
    elif "-" in clean_name:
        parts = clean_name.split("-", 1)
    if parts is None:
        return "", clean_name
    a, b = parts[0].strip(), parts[1].strip()
    if not a and not b:
        return "", clean_name
    nb, na = norm_text(b), norm_text(a)
    npath = norm_text(path)
    if b and nb and nb in npath and (not na or na not in npath):
        return b, a
    return a, b


def score_file_match(file_name: str, path: str, artist: str, title: str) -> float:
    if not is_audio_file(file_name):
        return -1.0

    fa, ft = extract_title_artist_from_filename(file_name, path)
    ct_ft = core_title(ft)
    ct_target = core_title(title)
    stem = os.path.splitext(file_name)[0]
    ct_full_stem = core_title(stem)
    ft_plain = norm_text(_AUDIO_SUFFIX_RE.sub("", ft))

    score = 0.0
    exact = bool(ct_target) and (
        (bool(ct_ft) and ct_ft == ct_target)
        or ct_full_stem == ct_target
        or ft_plain == ct_target
    )
    file_l = (file_name or "").lower()
    title_l = (title or "").lower()

    if exact:
        score += 70.0
        if (ct_ft and ct_ft == ct_target) or ft_plain == ct_target:
            for w in _LIVE_PENALTY_WORDS:
                if w in file_l and w not in title_l:
                    score -= 15.0
                    break
    elif ct_ft and ct_target and (ct_ft in ct_target or ct_target in ct_ft) and min(len(ct_ft), len(ct_target)) >= 2:
        score += 45.0
    else:
        cand = ct_ft or ft_plain
        if cand and ct_target:
            ratio = difflib.SequenceMatcher(None, cand, ct_target).ratio()
            if ratio > 0.75:
                score += ratio * 40.0

    na = norm_text(artist or "")
    if artist and na:
        fa_n = norm_text(fa)
        if (
            na in norm_text(path or "")
            or na in norm_text(file_name or "")
            or (fa_n and (fa_n in na or na in fa_n))
        ):
            score += 25.0
        else:
            score -= 15.0

    combined_l = ((path or "") + " " + (file_name or "")).lower()
    for w in _BAD_WORDS:
        if w in combined_l and w not in title_l:
            score -= 30.0
            break

    ext = os.path.splitext(file_name)[1].lower()
    if ext in (".flac", ".ape", ".wav", ".dsf"):
        score += 3.0
    elif ext in (".mp3", ".m4a"):
        score += 2.0

    return round(min(100.0, max(0.0, score)), 1)


def score_share_candidate(title: str, note: str, artist: str, song_title: str) -> float:
    merged = ((title or "") + " " + (note or "")).strip()
    merged_n = norm_text(merged)
    merged_l = merged.lower()

    score = 0.0
    na = norm_text(artist or "")
    if na and na in merged_n:
        score += 30.0
    ct = core_title(song_title or "")
    if ct and ct in merged_n:
        score += 40.0
    if any(k in merged_l for k in ("flac", "无损", "hires", "wav")):
        score += 5.0
    if "伴奏" in merged and "伴奏" not in (song_title or ""):
        score -= 30.0

    return round(min(100.0, max(0.0, score)), 1)
