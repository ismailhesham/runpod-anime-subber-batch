"""Find and fetch ready Arabic subtitle packs from miraianime.net (public pages, no login).

Flow: search the anime by name -> read its /subtitle/<slug>/ page -> list the packs (translator,
episode range, release) -> choose one that covers the episode -> download the zip/7z/rar once ->
extract the file for that episode number. Nothing here translates. The burn step restyles the
file to our visual style, so the translator's words and timing stay as they are.
"""
import html as _html
import json
import re
import shutil
import subprocess
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BASE = "https://miraianime.net"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
PREFERRED_TRANSLATORS = ["celestial dragons"]
SUB_EXT = (".ass", ".srt")
ARCHIVE_EXT = (".zip", ".7z", ".rar")


def _get(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def search_anime(name: str, limit: int = 20) -> List[Dict[str, str]]:
    """Return [{title, slug}] for an anime base name."""
    q = urllib.parse.quote(name.strip())
    data = json.loads(_get(f"{BASE}/wp-json/wp/v2/anime?search={q}&per_page={limit}&_fields=title,slug").decode("utf8"))
    return [{"title": _html.unescape(d["title"]["rendered"]), "slug": d["slug"]} for d in data]


def search_anime_multi(names: List[str], limit: int = 20) -> List[Dict[str, str]]:
    """Query MiraiAnime using ONLY clean base anime names (all Romaji/English aliases first, then symbol-stripped fallbacks)."""
    exact_q = [(raw or "").strip() for raw in names if (raw or "").strip()]
    nosym_q: List[str] = []
    short_q: List[str] = []
    for q in exact_q:
        no_sym = re.sub(r"[:.;,!?'\"()\[\]\-]+", " ", q)
        no_sym = re.sub(r"\s+", " ", no_sym).strip()
        if no_sym and no_sym.casefold() != q.casefold():
            nosym_q.append(no_sym)
        words = no_sym.split()
        if len(words) >= 4:
            short_q.append(" ".join(words[:3]))

    seen: set = set()
    out: List[Dict[str, str]] = []
    tried_q: set = set()

    for tier in (exact_q, nosym_q, short_q):
        for q in tier:
            qk = q.casefold()
            if not q or qk in tried_q:
                continue
            tried_q.add(qk)
            try:
                rows = search_anime(q, limit=limit)
            except Exception:
                rows = []
            for h in rows:
                sl = h.get("slug", "")
                if sl and sl not in seen:
                    seen.add(sl)
                    out.append(h)
        if out:
            break
    return out


def list_season_candidates(base_name: str, extra_bases: Optional[List[str]] = None) -> List[Dict[str, str]]:
    """Return all MiraiAnime season pages matching the base anime (for UI inspection / override)."""
    return search_anime_multi([base_name, *(extra_bases or [])], limit=20)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", s.lower())


_AR_ORD_SEASON = {
    "الاول": 1, "الأول": 1, "اول": 1,
    "الثاني": 2, "التاني": 2, "ثاني": 2,
    "الثالث": 3, "التالت": 3, "ثالث": 3,
    "الرابع": 4, "رابع": 4,
    "الخامس": 5, "خامس": 5,
    "السادس": 6, "سادس": 6,
    "السابع": 7, "سابع": 7,
    "الثامن": 8, "تامن": 8,
}
_ROMAN_SEASON = {"ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7}


def _extract_season_num(text: str) -> Optional[int]:
    s = (text or "").lower()
    for pat in (
        r"\bs(?:eason)?\s*0*(\d{1,2})\b",
        r"\b(\d{1,2})(?:st|nd|rd|th)\s*season\b",
        r"(?:الموسم|الجزء)\s*(?:ال)?(\d{1,2})",
    ):
        m = re.search(pat, s, re.I)
        if m:
            return int(m.group(1))
    m_ar = re.search(r"(?:الموسم|الجزء)\s+([^\s\-–—:]+)", text or "")
    if m_ar:
        w = m_ar.group(1).strip()
        if w in _AR_ORD_SEASON:
            return _AR_ORD_SEASON[w]
    m_rom = re.search(r"\b(ii|iii|iv|v|vi|vii)\b", s)
    if m_rom and m_rom.group(1) in _ROMAN_SEASON:
        return _ROMAN_SEASON[m_rom.group(1)]
    return None


def _strip_season_tokens(s: str) -> str:
    t = re.sub(r"\bs(?:eason)?\s*\d+\b|\b\d+(?:st|nd|rd|th)\s*season\b|\b(ii|iii|iv|v|vi|vii)\b", " ", s, flags=re.I)
    return _norm(t)


def _arc_tokens_from_hints(base_name: str, season_hint: str, season_aliases: Optional[List[str]]) -> Tuple[List[str], set]:
    base_toks = {w for w in re.findall(r"[a-z0-9]{2,}", (base_name or "").lower())}
    base_compact = re.sub(r"[^a-z0-9]+", "", (base_name or "").lower())
    stop = {"season", "part", "cour", "arc", "hen", "anime", "the", "and", "for", "with"} | base_toks
    phrases: List[str] = []
    toks: set = set()
    for raw in [season_hint, *(season_aliases or [])]:
        s = re.sub(r"\bs(?:eason)?\s*\d+\b|\b\d+(?:st|nd|rd|th)\s*season\b", " ", str(raw or ""), flags=re.I).strip()
        if not s:
            continue
        # Remove leading base name if present (even when punctuation/spacing differs like 'Dr.STONE')
        if base_name and s.lower().startswith(base_name.lower()):
            s = s[len(base_name) :].strip(" :-_")
        elif base_compact:
            parts = re.split(r"[:\-–—]+", s, maxsplit=1)
            if parts and re.sub(r"[^a-z0-9]+", "", parts[0].lower()) == base_compact:
                s = parts[1].strip(" :-_") if len(parts) > 1 else ""
        cleaned = _norm(s)
        c_toks = {w for w in re.findall(r"[a-z0-9]{2,}", cleaned) if w not in stop and not w.isdigit()}
        # Only keep a phrase as an arc phrase if it actually adds non-base, non-stop tokens
        if len(cleaned) >= 4 and not cleaned.isdigit() and c_toks and re.sub(r"[^a-z0-9]+", "", cleaned) != base_compact:
            phrases.append(cleaned)
        for w in re.findall(r"[a-z0-9]{3,}", s.lower()):
            if w not in stop and not w.isdigit():
                toks.add(w)
    return list(dict.fromkeys(phrases)), toks


def best_match(
    name: str,
    hits: List[Dict[str, str]],
    video_name: str = "",
    season_hint: str = "",
    season_aliases: Optional[List[str]] = None,
    base_aliases: Optional[List[str]] = None,
) -> Optional[Dict[str, str]]:
    """Pick the exact season (by season number OR special arc name) from Mirai's search results."""
    if not hits:
        return None
    all_names = [x.strip() for x in [name, *(base_aliases or [])] if str(x or "").strip()]
    norm_pairs = [(_norm(nm), _strip_season_tokens(nm)) for nm in all_names]
    n = norm_pairs[0][0] if norm_pairs else _norm(name)
    n_base = norm_pairs[0][1] if norm_pairs else _strip_season_tokens(name)
    wanted_season = _extract_season_num(season_hint) or _extract_season_num(name) or _extract_season_num(video_name)
    arc_phrases, arc_tokens = _arc_tokens_from_hints(name, season_hint, season_aliases)
    has_named_arc = bool(arc_phrases or arc_tokens)
    want_special = bool(re.search(r"\b(ova|oad|special|movie|recap|film)\b", f"{name} {season_hint} {video_name}", re.I))

    scored = []
    for h in hits:
        ht = h.get("title", "")
        hs = h.get("slug", "")
        hn = _norm(ht)
        hs_n = _norm(hs)
        hn_base = _strip_season_tokens(ht)
        h_season = _extract_season_num(ht)
        h_special = bool(re.search(r"\b(ova|oad|special|movie|recap|film)\b", ht, re.I))
        h_toks = set(re.findall(r"[a-z0-9]{3,}", f"{ht} {hs}".lower()))

        # Base name match across ALL Romaji/English/Synonym aliases + arc phrase match
        arc_phrase_hit = any(p in hn or p in hs_n for p in arc_phrases)
        arc_tok_hits = len(arc_tokens & h_toks) if arc_tokens else 0
        alias_exact = False
        alias_base_ok = False
        for a_norm, a_base in norm_pairs:
            if hn == a_norm or hs_n == a_norm or (a_norm and a_norm in hn):
                alias_exact = True
                alias_base_ok = True
                break
            if (a_base and a_base == hn_base) or (a_base and len(a_base) >= 4 and (a_base in hn_base or hn_base in a_base)):
                alias_base_ok = True
        base_ok = bool(alias_base_ok or arc_phrase_hit)
        if not base_ok:
            continue

        if has_named_arc:
            if arc_phrase_hit:
                arc_pen = 0
            elif arc_tok_hits >= min(2, len(arc_tokens)) and arc_tok_hits >= 1:
                arc_pen = 1
            elif arc_tok_hits == 1:
                arc_pen = 2
            else:
                arc_pen = 5
        else:
            arc_pen = 0

        if wanted_season and wanted_season >= 2:
            season_pen = 0 if h_season == wanted_season else (3 if h_season is None else 6)
        else:
            season_pen = 0 if (h_season in (None, 1)) else 4

        exact_tier = 0 if alias_exact else (1 if any(ab and ab == hn_base for _, ab in norm_pairs) else 2)
        special_pen = 0 if (h_special == want_special) else 6
        scored.append((arc_pen, season_pen, special_pen, exact_tier, len(ht), h))

    if not scored:
        return None
    scored.sort(key=lambda x: x[:5])
    best = scored[0]
    best_arc_pen, best_season_pen, _, _, _, hit = best

    if has_named_arc and best_arc_pen >= 5 and len(hits) > 1:
        # Explicit named season/arc was requested and Mirai candidates did not match it (unless numbered season matched explicitly)
        if not (wanted_season and best_season_pen == 0):
            return None
    if wanted_season and wanted_season >= 2 and best_season_pen >= 6:
        return None
    if wanted_season and wanted_season >= 2 and best_season_pen >= 3 and best_arc_pen >= 2 and len(hits) > 1:
        return None
    return hit


def list_packs(slug: str) -> List[Dict]:
    """Packs & standalone episode cards on /subtitle/<slug>/: archives (.zip/.7z/.rar) AND direct .ass/.srt files."""
    page = _get(f"{BASE}/subtitle/{slug}/").decode("utf8", "replace")
    chunks = page.split("معلومات عن الملف")[1:]
    packs = []
    for idx, raw_chunk in enumerate(chunks):
        # Stop before any unrelated footer/comments section if last card
        chunk = raw_chunk.split('id="comments"', 1)[0]
        row_nums = re.search(r"ارقام الحلقات المتوفرة</th>(.*?)</tr>", chunk, re.S)
        translator = re.search(r"<th>المترجم</th>(.*?)</tr>", chunk, re.S)
        release = re.search(r"الاصدار المتوافق</th>(.*?)</tr>", chunk, re.S)
        link = re.search(r'href=["\'](https?://[^"\']+?\.(?:ass|srt|zip|7z|rar)(?:\?[^"\']*)?)["\']', chunk, re.I)
        if not link:
            link = re.search(r'<a[^>]+href=["\'](https?://[^"\']+)["\'][^>]*>[\s\S]{0,120}?تحميل', chunk, re.I)
        if not (row_nums and link):
            continue

        nums_raw = _text(row_nums.group(1))
        nums_clean = re.sub(r"\b(?:360|480|540|576|720|900|1080|1440|2160)p?\b|\b(?:10bit|8bit|x264|x265)\b|\b(?:19\d\d|20[0-3]\d)\b", " ", nums_raw, flags=re.I)
        episodes_set: set = set()
        range_matches = re.findall(r"(\d{1,4})\s*(?:[-–~—]|إلى|الى|حتى)+\s*(\d{1,4})", nums_clean)
        if range_matches:
            for a_s, b_s in range_matches:
                a, b = min(int(a_s), int(b_s)), max(int(a_s), int(b_s))
                if b - a <= 2500:
                    episodes_set.update(range(a, b + 1))
        if not episodes_set:
            nums = [int(x) for x in re.findall(r"(\d{1,4})", nums_clean) if int(x) not in (360, 480, 576, 720, 1080, 2160)]
            if not nums:
                continue
            episodes_set = set(nums)
        ep_first, ep_last = min(episodes_set), max(episodes_set)

        size = re.search(r"حجم الملف</th>(.*?)</tr>", chunk, re.S)
        size_text = _text(size.group(1)) if size else ""
        size_num = re.search(r"([\d.]+)", size_text)
        size_mb = float(size_num.group(1)) if size_num else 0.0
        if "كيلو" in size_text:
            size_mb /= 1024.0
        elif "جيجا" in size_text:
            size_mb *= 1024.0
        packs.append({
            "idx": idx,
            "size_mb": size_mb,
            "first": ep_first,
            "last": ep_last,
            "episodes": sorted(episodes_set),
            "is_single": len(episodes_set) == 1,
            "translator": _text(translator.group(1)) if translator else "",
            "release": _text(release.group(1)) if release else "",
            "url": _html.unescape(link.group(1)),
        })
    return packs


def release_hint(video_name: str) -> str:
    """BD or WEB guess from the video file name. Timing differs between releases, so match it when we can."""
    n = (video_name or "").lower()
    if re.search(r"\bbd\b|blu-?ray|bdrip|bdmv", n):
        return "BD"
    if re.search(r"\bweb\b|web-?dl|webrip|crunchyroll|\bcr\b|\bnf\b", n):
        return "WEB"
    return ""


def pick_pack(packs: List[Dict], episode: int, release: str = "") -> Optional[Dict]:
    """Covering packs/files ranked: preferred translator (Celestial Dragons), same release (BD/WEB),
    single-episode exact file before bulk archive, then smallest size."""
    covering = [
        p for p in packs
        if (episode in p["episodes"] if p.get("episodes") else (p["first"] <= episode <= p["last"]))
    ]
    if not covering:
        return None
    def rank(p):
        pref = 0 if any(w in p["translator"].lower() for w in PREFERRED_TRANSLATORS) else 1
        rel = 0 if (release and release.lower() in p["release"].lower()) else 1
        single_pen = 0 if p.get("is_single") else 1
        return (pref, rel, single_pen, p.get("size_mb", 0.0), p.get("idx", 0))
    return sorted(covering, key=rank)[0]


def _sniff_file_ext(raw_bytes: bytes, fallback_name: str = "") -> str:
    low = (fallback_name or "").lower()
    for ext in (".ass", ".srt", ".zip", ".7z", ".rar"):
        if low.endswith(ext):
            return ext
    if raw_bytes.startswith(b"PK\x03\x04"):
        return ".zip"
    if raw_bytes.startswith(b"Rar!"):
        return ".rar"
    if raw_bytes.startswith(b"7z\xbc\xaf\x27\x1c"):
        return ".7z"
    head = raw_bytes[:2048].decode("utf-8", errors="ignore")
    if "[Script Info]" in head or "Dialogue:" in head or "[V4+" in head:
        return ".ass"
    if re.search(r"\d{2}:\d{2}:\d{2}[,.]\d{3}", head):
        return ".srt"
    return ""


def download_pack(pack: Dict, cache_dir: Path) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    raw_url = pack["url"]
    name = urllib.parse.unquote(raw_url.split("?", 1)[0].rsplit("/", 1)[-1]) or f"pack_{pack.get('idx', 0)}"
    safe_name = re.sub(r"[^\w.\-]+", "_", name)
    dest = cache_dir / safe_name
    if not dest.is_file() or dest.stat().st_size == 0:
        data = _get(raw_url, timeout=120)
        ext = _sniff_file_ext(data, safe_name)
        if ext and not safe_name.lower().endswith(ext):
            dest = cache_dir / (Path(safe_name).stem + ext)
        tmp = dest.with_suffix(dest.suffix + ".part")
        tmp.write_bytes(data)
        tmp.replace(dest)
    return dest


def _list_archive(archive: Path) -> List[str]:
    out = subprocess.run(["7z", "l", "-slt", "-ba", str(archive)], capture_output=True, text=True, timeout=60)
    if out.returncode not in (0, 1):
        raise RuntimeError("7z failed: install p7zip-full on the pod")
    return [l[7:] for l in out.stdout.splitlines() if l.startswith("Path = ")]


_IGNORE_SUB_PATH_RE = re.compile(r"(?:^|[\\/_\-\s])(ncop|nced|pv|trailer|preview|signs|songs|fonts|extras?|ova|oad)(?:[\\/_\-\s.]|$)", re.I)


def episode_number_in_name(name: str, anime_name: str = "") -> Optional[int]:
    """Extract episode number cleanly while ignoring title numbers, episode-title numbers, bitdepth, fps, codec, resolution, and years."""
    stem = re.sub(r"\.(ass|srt)$", "", Path(name).name, flags=re.I)
    if anime_name.strip():
        base_tokens = [re.escape(w) for w in re.findall(r"[A-Za-z0-9]+", anime_name) if len(w) >= 2]
        if len(base_tokens) >= 1 and any(w.isdigit() for w in base_tokens):
            title_pat = r"[\s._\-:]*".join(base_tokens)
            stem = re.sub(title_pat, " ", stem, count=1, flags=re.I)

    stem = re.sub(r"\[[0-9A-Fa-f]{8}\]", " ", stem)
    stem = re.sub(r"\b\d{3,4}x\d{3,4}\b|\b(?:360|480|540|576|720|900|1080|1440|2160)p?\b", " ", stem, flags=re.I)
    stem = re.sub(r"\b(?:x|h)\.?26[45]\b|\b(?:hevc|avc|10bit|8bit|hi10p?|flac|aac\d*(?:\.\d)?|ddp?\d*(?:\.\d)?|\d+fps)\b", " ", stem, flags=re.I)
    stem = re.sub(r"(?<=\d)v\d\b|\bpart\s*\d+\b", " ", stem, flags=re.I)
    stem = re.sub(r"\b(?:19\d\d|20[0-3]\d)\b", " ", stem)

    # Priority 1: S02E05, [S2 - 05], or Ep 05
    m_se = re.search(r"\bS\d{1,2}\s*(?:E|[-–—])\s*0*(\d{1,4})\b|\bEp(?:isode)?\.?\s*0*(\d{1,4})\b", stem, re.I)
    if m_se:
        return int(m_se.group(1) or m_se.group(2))
    # Priority 2: ' - 05 ' fansub separator (first match wins, avoids trailing numbers in episode titles)
    m_dash = re.search(r"(?:^|\s)-\s*0*(\d{1,4})(?:\s|\[|\(|$)", stem)
    if m_dash:
        return int(m_dash.group(1))
    # Priority 3: Arabic 'الحلقة 05'
    m_ar = re.search(r"الحلقة\s*0*(\d{1,4})", stem)
    if m_ar:
        return int(m_ar.group(1))
    # Priority 4: leading '05 - Title' or bare '05'
    m_lead = re.match(r"^\s*(?:\[[^\]]*\]\s*)*0*(\d{1,4})(?:\s*[-._\[]|\s*$)", stem)
    if m_lead:
        return int(m_lead.group(1))
    # Priority 5: bracketed '[05]'
    m_brk = re.search(r"[\[\(]\s*0*(\d{1,4})\s*[\]\)]", stem)
    if m_brk:
        return int(m_brk.group(1))

    clean_stem = re.sub(r"\bS\d{1,2}\b|\[[^\]]*\]|\([^)]*\)", " ", stem, flags=re.I)
    nums = re.findall(r"(?<![\d.])0*(\d{1,4})(?![\d.])", clean_stem)
    if not nums:
        nums = re.findall(r"(?<![\d.])0*(\d{1,4})(?![\d.])", stem)
    return int(nums[-1]) if nums else None


def _file_season_conflict(sub_path_name: str, wanted_season: Optional[int]) -> bool:
    if not wanted_season:
        return False
    m = re.search(r"\bS0*(\d{1,2})\s*(?:E|[-–—])\s*\d+\b", sub_path_name, re.I)
    if m and int(m.group(1)) != wanted_season:
        return True
    # Also reject conflicting folder names inside multi-season archives (e.g. Season 1/05.ass when S02 is wanted)
    m_dir = re.search(r"(?:^|[\\/])(?:season|s)\s*0*(\d{1,2})(?:[\\/]|$)", sub_path_name, re.I)
    if m_dir and int(m_dir.group(1)) != wanted_season:
        return True
    return False


def _path_season_priority(sub_path_name: str, wanted_season: Optional[int]) -> int:
    if not wanted_season:
        return 0
    if re.search(rf"(?:^|[\\/])(?:season|s)\s*0*{wanted_season}(?:[\\/]|$)|\bS0*{wanted_season}\s*E\d+\b", sub_path_name, re.I):
        return 0
    return 1


def _has_arabic_dialogue(sub_path: Path, min_lines: int = 15) -> bool:
    try:
        raw = sub_path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return False
    ar_lines = re.findall(r"[\u0600-\u06FF]", raw)
    # Require enough Arabic characters so empty or Signs-only files don't hijack dialogue
    return len(ar_lines) >= (min_lines * 4)


def extract_episode(archive: Path, episode: int, out_dir: Path, _depth: int = 0, anime_name: str = "", wanted_season: Optional[int] = None, is_single_pack: bool = False) -> Optional[Tuple[Path, str]]:
    """Extract only this episode's Arabic dialogue subtitle file (handles both standalone .ass/.srt and .zip/.7z/.rar)."""
    if archive.is_file() and archive.suffix.lower() in SUB_EXT:
        if _file_season_conflict(archive.name, wanted_season) or not _has_arabic_dialogue(archive):
            return None
        out_dir.mkdir(parents=True, exist_ok=True)
        dest = out_dir / f"ep{episode:04d}{archive.suffix.lower()}"
        shutil.copy2(archive, dest)
        return dest, archive.name

    all_names = _list_archive(archive)
    names = [n for n in all_names if n.lower().endswith(SUB_EXT)]
    matches = [
        n for n in names
        if not _IGNORE_SUB_PATH_RE.search(n)
        and not _file_season_conflict(n, wanted_season)
        and episode_number_in_name(n, anime_name=anime_name) == episode
    ]
    if not matches:
        matches = [
            n for n in names
            if not _file_season_conflict(n, wanted_season)
            and episode_number_in_name(n, anime_name=anime_name) == episode
        ]
    if not matches and is_single_pack:
        # Single-episode ZIP (e.g. Mirai explicitly says '10' only) whose inner .ass uses absolute ep (180) or no number
        dlg_cands = [n for n in names if not _IGNORE_SUB_PATH_RE.search(n) and not _file_season_conflict(n, wanted_season)]
        if len(dlg_cands) == 1:
            inner_ep = episode_number_in_name(dlg_cands[0], anime_name=anime_name)
            if inner_ep is None or inner_ep == episode or inner_ep >= 100:
                matches = dlg_cands
    if not matches:
        nested = [n for n in all_names if n.lower().endswith(ARCHIVE_EXT)]
        if nested and _depth < 1:  # some packs are a zip holding one rar/7z
            inner_dir = out_dir / "_inner"
            shutil.rmtree(inner_dir, ignore_errors=True)
            inner_dir.mkdir(parents=True, exist_ok=True)
            subprocess.run(["7z", "e", "-y", "-spd", f"-o{inner_dir}", str(archive), nested[0]], capture_output=True, text=True, timeout=300)
            inner = next(iter(inner_dir.glob("*")), None)
            result = extract_episode(inner, episode, out_dir, _depth + 1, anime_name=anime_name, wanted_season=wanted_season, is_single_pack=is_single_pack) if inner else None
            shutil.rmtree(inner_dir, ignore_errors=True)
            return result
        return None
    matches.sort(key=lambda n: (_path_season_priority(n, wanted_season), bool(_IGNORE_SUB_PATH_RE.search(n)), not n.lower().endswith(".ass"), len(n)))  # Exact season folder + Arabic ASS dialogue first
    chosen = matches[0]
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out_dir / "_x"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    r = subprocess.run(["7z", "e", "-y", "-spd", f"-o{tmp}", str(archive), chosen], capture_output=True, text=True, timeout=120)
    got = list(tmp.glob("*"))
    if (r.returncode not in (0, 1) or not got) and shutil.which("unrar") and archive.suffix.lower() == ".rar":
        # p7zip 16 cannot read some RAR5 files; the real unrar can.
        r = subprocess.run(["unrar", "e", "-y", "-o+", str(archive), chosen, str(tmp) + "/"], capture_output=True, text=True, timeout=120)
        got = list(tmp.glob("*"))
    if r.returncode not in (0, 1) or not got:
        shutil.rmtree(tmp, ignore_errors=True)
        return None
    if not _has_arabic_dialogue(got[0]):
        shutil.rmtree(tmp, ignore_errors=True)
        return None
    dest = out_dir / f"ep{episode:04d}{got[0].suffix.lower()}"
    shutil.move(str(got[0]), dest)
    shutil.rmtree(tmp, ignore_errors=True)
    return dest, Path(chosen).name


def fetch_subtitle(
    anime_name: str,
    episode: int,
    work_dir: Path,
    log=lambda m: None,
    packs_cache: Optional[Dict] = None,
    video_name: str = "",
    season_hint: str = "",
    season_aliases: Optional[List[str]] = None,
    base_aliases: Optional[List[str]] = None,
    forced_slug: str = "",
) -> Optional[Dict]:
    """Search Mirai ONLY by base anime name, then pick the matching season (number or named arc) and extract episode.
    Never raises on 'not found' or a network hiccup: the caller then falls back to the AI translation."""
    packs_cache = packs_cache if packs_cache is not None else {}
    forced_slug = (forced_slug or "").strip()
    if forced_slug.startswith("http"):
        m_sl = re.search(r"/subtitle/([^/?#]+)", forced_slug)
        if m_sl:
            forced_slug = m_sl.group(1)
    wanted_season = _extract_season_num(season_hint) or _extract_season_num(video_name) or _extract_season_num(anime_name)
    cache_key = f"{forced_slug}|{anime_name}|{season_hint}|s{wanted_season or ''}"
    try:
        if cache_key not in packs_cache:
            if forced_slug:
                hit = {"title": season_hint or anime_name, "slug": forced_slug}
            else:
                queries = [anime_name, *(base_aliases or [])]
                hits = search_anime_multi(queries, limit=20)
                hit = best_match(
                    anime_name, hits, video_name=video_name,
                    season_hint=season_hint, season_aliases=season_aliases,
                    base_aliases=base_aliases,
                )
            if not hit:
                packs_cache[cache_key] = (None, [])
            else:
                packs_cache[cache_key] = (hit, list_packs(hit["slug"]))
        hit, packs = packs_cache[cache_key]
        if not hit:
            log(f"miraianime: no season-exact match for '{anime_name}' ({season_hint or 'S01'})")
            return None
        # Try the best pack first, then the other packs that cover the episode.
        tried = []
        while True:
            left = [p for p in packs if p not in tried]
            pack = pick_pack(left, episode, release_hint(video_name))
            if not pack:
                log(f"miraianime: '{hit['title']}' has no Arabic subtitle file for episode {episode}")
                return None
            tried.append(pack)
            archive = download_pack(pack, work_dir / "_packs" / hit["slug"])
            res_ex = extract_episode(
                archive, episode, work_dir / "_subs" / hit["slug"],
                anime_name=anime_name, wanted_season=wanted_season,
                is_single_pack=bool(pack.get("is_single")),
            )
            if res_ex:
                path, matched_file = res_ex
                return {
                    "path": str(path),
                    "translator": pack["translator"],
                    "release": pack["release"],
                    "pack_url": pack["url"],
                    "title": hit["title"],
                    "matched_file": matched_file,
                }
    except Exception as exc:  # network / archive problems: fall back to the AI translation
        log(f"miraianime: lookup failed for episode {episode}: {exc}")
        return None
