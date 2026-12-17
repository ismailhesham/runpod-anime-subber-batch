#!/usr/bin/env python3
"""Headless automation engine for Animerza:
- Monitors Nyaa RSS for new ongoing episodes (`watchlist`)
- Processes multi-episode older seasons (`old_queue`) in configurable batches
- Subtitle chain: MiraiAnime human subs -> Gemini API -> DeepSeek API fallback (Celestial style + series glossary)
- Burns with NVENC, uploads to configured hosts (Cloudflare R2 + mirrors), publishes directly to WordPress
- Cleans temp files & optionally self-stops Vast.ai instance when queues are drained.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import media_ops
import wp_publisher


AUTO_STATE_FILE = Path(os.environ.get("ANIMERZA_AUTO_STATE", "/workspace/auto_queues.json"))


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(path))


def load_queues() -> Dict[str, List[Dict[str, Any]]]:
    """Load ongoing watchlist and old-seasons queue (WordPress live plan first, local/Vault fallback)."""
    site_url, ingest_key = wp_publisher.resolve_wp_credentials()
    if site_url and ingest_key:
        try:
            wp_plan = wp_publisher.fetch_auto_plan(site_url, ingest_key)
            if isinstance(wp_plan, dict) and wp_plan.get("ok"):
                return {
                    "watchlist": list(wp_plan.get("watchlist") or []),
                    "old_queue": list(wp_plan.get("old_queue") or []),
                }
        except Exception:
            pass

    local = _read_json(AUTO_STATE_FILE, {})
    if isinstance(local, dict) and (local.get("watchlist") or local.get("old_queue")):
        return {
            "watchlist": list(local.get("watchlist") or []),
            "old_queue": list(local.get("old_queue") or []),
        }

    cfg_path = Path(os.environ.get("RUNPOD_SETTINGS_FILE", "/workspace/subber_settings.json"))
    cfg = _read_json(cfg_path, {})

    watchlist: List[Dict[str, Any]] = []
    old_queue: List[Dict[str, Any]] = []

    raw_wl = os.environ.get("NYAA_WATCHLIST_JSON") or str(cfg.get("nyaa_watchlist_json") or "")
    raw_oq = os.environ.get("AUTO_OLD_QUEUE_JSON") or str(cfg.get("auto_old_queue_json") or "")
    try:
        if raw_wl.strip():
            w_parsed = json.loads(raw_wl)
            if isinstance(w_parsed, list):
                watchlist = w_parsed
    except Exception:
        pass
    try:
        if raw_oq.strip():
            o_parsed = json.loads(raw_oq)
            if isinstance(o_parsed, list):
                old_queue = o_parsed
    except Exception:
        pass
    return {"watchlist": watchlist, "old_queue": old_queue}


def load_live_plan(log_cb: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    """Fetch complete Monthly Plan (budget, limits, watchlist, old_queue, movie_queue) from WordPress or local fallback."""
    site_url, ingest_key = wp_publisher.resolve_wp_credentials()
    if site_url and ingest_key:
        try:
            plan = wp_publisher.fetch_auto_plan(site_url, ingest_key)
            if isinstance(plan, dict) and plan.get("ok"):
                return plan
        except Exception as exc:
            if log_cb:
                log_cb(f"⚠️ تعذر سحب الخطة من ووردبريس ({exc}) — استخدام الطابور المحلي.")
    q = load_queues()
    return {
        "ok": True,
        "auto_enabled": True,
        "monthly_budget_usd": 0.0,
        "spent_this_month_usd": 0.0,
        "remaining_budget_usd": 9999.0,
        "max_vast_dph": 0.25,
        "max_episodes_per_run": 12,
        "extra_qualities": [720, 480],
        "movies_per_week": 2,
        "movies_week_start": _today_str(),
        "movies_done_this_week": 0,
        "watchlist": q["watchlist"],
        "old_queue": q["old_queue"],
        "movie_queue": [],
    }


def save_queues(watchlist: List[Dict[str, Any]], old_queue: List[Dict[str, Any]], push_vault: bool = False) -> None:
    data = {"watchlist": watchlist, "old_queue": old_queue}
    _write_json(AUTO_STATE_FILE, data)
    cfg_path = Path(os.environ.get("RUNPOD_SETTINGS_FILE", "/workspace/subber_settings.json"))
    cfg = _read_json(cfg_path, {})
    if isinstance(cfg, dict):
        cfg["nyaa_watchlist_json"] = json.dumps(watchlist, ensure_ascii=False)
        cfg["auto_old_queue_json"] = json.dumps(old_queue, ensure_ascii=False)
        _write_json(cfg_path, cfg)
    if push_vault:
        try:
            import vault_cli
            creds = vault_cli._saved_vault_creds()
            if creds:
                url, user, pw = creds
                vault_cli.call_worker(
                    url, user, pw, "set",
                    keys={
                        "NYAA_WATCHLIST_JSON": json.dumps(watchlist, ensure_ascii=False),
                        "AUTO_OLD_QUEUE_JSON": json.dumps(old_queue, ensure_ascii=False),
                    },
                )
        except Exception:
            pass


def build_nyaa_rss_url(item: Dict[str, Any]) -> str:
    custom = str(item.get("rss_url") or "").strip()
    if custom:
        return custom
    q = str(item.get("rss_query") or item.get("title") or "").strip()
    if not q:
        return ""
    return f"https://nyaa.si/?page=rss&c=1_2&f=0&q={urllib.parse.quote_plus(q)}"


_RAW_RELEASE_RE = re.compile(
    r"(?:ohys-raws|leopard-raws|beatrice-raws|vcb-studio|snow-raws|ank-raws|lilith-raws|reinforce|"
    r"\bsubless\b|\bno[\s_-]?sub\b|\bunsubbed\b)",
    re.I,
)
_KNOWN_SOFTSUB_GROUPS: Tuple[Tuple[str, int], ...] = (
    ("subsplease", 100),
    ("erai-raws", 95),
    ("toonshub", 88),
    ("varyg", 85),
    ("tsundere-raws", 82),
    ("asw", 78),
    ("judas", 76),
    ("ember", 74),
    ("horriblesubs", 70),
)


def _nyaa_english_release_score(title: str, preferred_quality: str = "1080p") -> Optional[int]:
    """Return preference score for English-subbed Nyaa releases, or None if the title looks RAW/subless."""
    t_low = (title or "").lower()
    if _RAW_RELEASE_RE.search(t_low):
        return None
    # Strip trusted '-raws' softsub release group names before checking standalone 'raw'/'raws'
    t_clean = re.sub(r"\b(?:erai|tsundere)-raws\b", "", t_low)
    if re.search(r"(?:^|[\[\(\s._-])raws?(?:$|[\]\)\s._-])", t_clean):
        return None

    score = 50
    pref = (preferred_quality or "1080p").lower()
    if pref and pref in t_low:
        score += 40
    elif any(q in t_low for q in ("2160p", "1080p", "720p", "480p")):
        score -= 15

    for grp, bonus in _KNOWN_SOFTSUB_GROUPS:
        if grp in t_low:
            score += bonus
            break
    if "multi" in t_low or "eng" in t_low:
        score += 8
    return score


_ORDINAL_SEASON_MAP = {1: "1st", 2: "2nd", 3: "3rd"}


def _ordinal_word(n: int) -> str:
    return _ORDINAL_SEASON_MAP.get(int(n), f"{int(n)}th")


def _extract_explicit_season(title: str) -> Optional[int]:
    """Extract an explicit season number (S2, S02, Season 2, 2nd Season) from a Nyaa title, or None."""
    t = (title or "").strip()
    for pat in (
        re.compile(r"\bS0*(\d{1,2})\s*E\d{1,4}\b", re.I),
        re.compile(r"(?:^|[\s._\-\[\(])S0*(\d{1,2})(?:$|[\s._\-\]\)\[])", re.I),
        re.compile(r"\bSeason\s*0*(\d{1,2})\b", re.I),
        re.compile(r"\b0*(\d{1,2})(?:st|nd|rd|th)\s+Season\b", re.I),
    ):
        m = pat.search(t)
        if m:
            val = int(m.group(1))
            if 1 <= val <= 30:
                return val
    return None


def _title_matches_season(title: str, expected_season: int, require_explicit: bool = False) -> bool:
    """Prevent Season 1/3 releases from matching a Season 2 watchlist entry (and vice versa)."""
    exp = max(1, int(expected_season or 1))
    found = _extract_explicit_season(title)
    if found is not None:
        return found == exp
    if exp >= 2 and require_explicit:
        return False
    return True


def _strip_season_markers(title: str) -> str:
    s = re.sub(r"\b(?:\d{1,2}(?:st|nd|rd|th)\s+Season|Season\s*\d{1,2}|S0*\d{1,2}|Part\s*\d{1,2}|Cour\s*\d{1,2})\b", " ", title or "", flags=re.I)
    return re.sub(r"\s{2,}", " ", s).strip(" -:_")


def _build_season_safe_queries(item: Dict[str, Any]) -> List[Tuple[str, bool]]:
    """Return ordered list of `(rss_url_or_query_url, require_explicit_season_tag)`."""
    custom = str(item.get("rss_url") or "").strip()
    if custom:
        return [(custom, False)]

    season_num = max(1, int(item.get("season") or 1))
    raw_q = str(item.get("rss_query") or item.get("title") or "").strip()
    title_only = str(item.get("title") or "").strip()
    if not raw_q and not title_only:
        return []

    seen: set = set()
    queries: List[Tuple[str, bool]] = []

    def _add(q_txt: str, req_exp: bool) -> None:
        qn = re.sub(r"\s{2,}", " ", (q_txt or "").strip())
        if not qn:
            return
        kl = qn.lower()
        if kl in seen:
            return
        seen.add(kl)
        url = f"https://nyaa.si/?page=rss&c=1_2&f=0&q={urllib.parse.quote_plus(qn)}"
        queries.append((url, req_exp))

    _add(raw_q, False)
    # Remove pinned release group / quality to include Erai-raws, ToonsHub, ASW
    relaxed = re.sub(r"\b(?:SubsPlease|Erai-raws|ToonsHub|ASW|1080p|720p|480p)\b", " ", raw_q, flags=re.I)
    _add(relaxed, False)

    base = _strip_season_markers(title_only or relaxed)
    if base:
        if season_num >= 2:
            # NEVER search bare title alone for Season 2+; always constrain by explicit season marker
            _add(f"{base} S{season_num}", True)
            _add(f"{base} S{season_num:02d}", True)
            _add(f"{base} Season {season_num}", True)
            _add(f"{base} {_ordinal_word(season_num)} Season", True)
        else:
            _add(base, False)
    return queries


def parse_nyaa_rss_xml(
    xml_text: str,
    preferred_quality: str = "1080p",
    expected_season: Optional[int] = None,
    require_explicit_season: bool = False,
) -> List[Dict[str, Any]]:
    """Parse Nyaa RSS XML into English-subbed single-episode candidates (strictly skipping RAW & mismatched seasons)."""
    root = ET.fromstring(xml_text)
    items: List[Dict[str, Any]] = []

    for node in root.findall("./channel/item"):
        title = (node.findtext("title") or "").strip()
        link = (node.findtext("link") or "").strip()
        pub_date = (node.findtext("pubDate") or "").strip()
        info_hash = ""
        for ch in node:
            tag_low = ch.tag.lower().split("}")[-1]
            if tag_low == "infohash" and ch.text:
                info_hash = ch.text.strip()
        if not title or not link:
            continue
        # Skip multi-episode batch releases (e.g. (01-12), [1-24], 01-12, Batch, Complete) without false-matching 'S2 - 05' or '86 - 05'
        if re.search(r"(?:\bbatch\b|\bcomplete\b|[\[\(]\s*\d{1,3}\s*[-~]\s*\d{1,3}\s*[\]\)]|\b(?:ep|eps|episodes?)\s*\d{1,3}\s*[-~]\s*\d{1,3}\b|\b\d{1,3}[-~]\d{1,3}\b)", title, re.I):
            continue
        if expected_season is not None and not _title_matches_season(title, expected_season, require_explicit=require_explicit_season):
            continue
        # Strip S02/Season 2 tag before fallback episode scanning so 'S2 - 05' resolves ep 5 reliably
        ep_scan = re.sub(r"\b(?:Season\s*\d{1,2}|\d{1,2}(?:st|nd|rd|th)\s+Season)\b", " ", title, flags=re.I)
        ep_n = media_ops.extract_episode_number(ep_scan)
        if ep_n is None:
            continue
        rel_score = _nyaa_english_release_score(title, preferred_quality=preferred_quality)
        if rel_score is None:
            continue
        magnet = ""
        if info_hash:
            magnet = f"magnet:?xt=urn:btih:{info_hash}&dn={urllib.parse.quote_plus(title)}"
        items.append({
            "title": title,
            "episode": int(ep_n),
            "score": rel_score,
            "torrent_url": link,
            "magnet": magnet,
            "download_source": link if link.endswith(".torrent") or "/download/" in link else (magnet or link),
            "pub_date": pub_date,
            "info_hash": info_hash,
        })

    # Group per episode, ordered best English-softsub group first with alt_sources fallback
    by_ep: Dict[int, List[Dict[str, Any]]] = {}
    for cand in items:
        by_ep.setdefault(cand["episode"], []).append(cand)
    out: List[Dict[str, Any]] = []
    for ep in sorted(by_ep):
        ranked = sorted(by_ep[ep], key=lambda c: c["score"], reverse=True)
        best = dict(ranked[0])
        best["alt_sources"] = [r["download_source"] for r in ranked[1:]]
        out.append(best)
    return out


def fetch_nyaa_candidates(item: Dict[str, Any], timeout: float = 20.0) -> List[Dict[str, Any]]:
    pref_q = str(item.get("quality") or "1080p")
    exp_season = max(1, int(item.get("season") or 1)) if item.get("season") else None
    queries = _build_season_safe_queries(item)
    last_exc: Optional[Exception] = None
    for idx_q, (rss_url, req_exp) in enumerate(queries):
        try:
            req = urllib.request.Request(rss_url, headers={"User-Agent": "AnimerzaRSS/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                xml_text = resp.read().decode("utf-8", errors="replace")
            cands = parse_nyaa_rss_xml(
                xml_text,
                preferred_quality=pref_q,
                expected_season=exp_season,
                require_explicit_season=req_exp,
            )
            if cands:
                return cands
        except Exception as exc:
            last_exc = exc
            if idx_q == 0 and len(queries) == 1:
                raise
    if last_exc and not queries:
        raise last_exc
    return []


def find_pending_ongoing_releases(
    watchlist: List[Dict[str, Any]],
    site_url: str,
    ingest_key: str,
    log_cb: Optional[Callable[[str], None]] = None,
) -> List[Dict[str, Any]]:
    """Compare Nyaa RSS episodes against published WordPress episodes without needing a GPU."""
    pending: List[Dict[str, Any]] = []
    for entry in watchlist:
        if not entry.get("enabled", True):
            continue
        anime_title = str(entry.get("title") or "").strip()
        season_num = max(1, int(entry.get("season") or 1))
        if not anime_title:
            continue
        try:
            cands = fetch_nyaa_candidates(entry)
        except Exception as exc:
            if log_cb:
                log_cb(f"⚠️ تعذر قراءة RSS للأنمي {anime_title}: {exc}")
            continue
        if not cands:
            continue

        published_set = set()
        entry_anime_id = int(entry.get("anime_id") or 0)
        entry_season_id = int(entry.get("season_id") or 0)
        if site_url and ingest_key:
            try:
                st = wp_publisher.check_wp_status(
                    site_url, ingest_key,
                    anime_title=anime_title,
                    season_number=season_num,
                    anilist_id=str(entry.get("anilist_id") or ""),
                    anime_id=entry_anime_id,
                    season_id=entry_season_id,
                )
                for p_ep in st.get("published_episodes") or []:
                    try:
                        published_set.add(int(p_ep))
                    except Exception:
                        pass
            except Exception as exc:
                if log_cb:
                    log_cb(f"⚠️ تعذر فحص حالة {anime_title} على ووردبريس: {exc}")

        min_ep = int(entry.get("min_episode") or 1)
        for c in cands:
            ep = int(c["episode"])
            if ep < min_ep or ep in published_set:
                continue
            pending.append({
                "kind": "ongoing",
                "watchlist_entry": entry,
                "anime_id": entry_anime_id,
                "season_id": entry_season_id,
                "season_title": str(entry.get("season_title") or ""),
                "mirai_slug": str(entry.get("mirai_slug") or ""),
                "anime_title": anime_title,
                "season_number": season_num,
                "episode_number": ep,
                "release_title": c["title"],
                "source": c["download_source"],
                "alt_sources": list(c.get("alt_sources") or []),
                "status": str(entry.get("status") or "airing"),
                "anilist_id": str(entry.get("anilist_id") or ""),
                "poster_url": str(entry.get("poster_url") or ""),
                "extra_qualities": tuple(int(q) for q in (entry.get("extra_qualities") or [720, 480]) if int(q) in (720, 480)),
            })
    return pending


def _resolve_runtime_secrets_and_settings() -> Tuple[Dict[str, Any], Dict[str, Any]]:
    sec_path = Path(os.environ.get("RUNPOD_SECRETS_FILE", "/workspace/subber_secrets.json"))
    cfg_path = Path(os.environ.get("RUNPOD_SETTINGS_FILE", "/workspace/subber_settings.json"))
    return _read_json(sec_path, {}), _read_json(cfg_path, {})


def _pick_translation_config(secrets: Dict[str, Any]) -> Tuple[str, str, str, str]:
    """Return DeepSeek-only translation config for Single-Episode runs (Mirai first -> DeepSeek fallback)."""
    deepseek_key = (os.environ.get("DEEPSEEK_API_KEY") or str(secrets.get("DEEPSEEK_API_KEY") or "")).strip()
    return "DeepSeek (الأسرع + أرخص)", deepseek_key, "deepseek-chat", "https://api.deepseek.com"


def _detect_torrent_file_season(rel_path: str, default_season: int = 1) -> int:
    """Detect the season number from a file's relative folder path/name inside a multi-season torrent."""
    parts = [p for p in Path(str(rel_path or "")).parts if p]
    # Check folders from innermost parent up to root, then filename, so 'Anime/Season 3/01.mkv' -> 3
    for seg in reversed(parts):
        found = _extract_explicit_season(seg)
        if found is not None:
            return found
    return max(1, int(default_season or 1))


def _resolve_mirai_aliases(anime_title: str, season_number: int) -> Tuple[List[str], List[str]]:
    """Fetch AniList Romaji/English/Synonym aliases so MiraiAnime matches across title variants."""
    try:
        meta = media_ops.split_anime_season_meta([anime_title], use_anilist=True)
        base_al = list(meta.get("base_aliases") or [])
        seas_al = list(meta.get("season_aliases") or [])
        if season_number > 1:
            seas_al.append(f"Season {season_number}")
        return list(dict.fromkeys(base_al)), list(dict.fromkeys(seas_al))
    except Exception:
        return [], ([f"Season {season_number}"] if season_number > 1 else [])


def _process_video_files(
    vids: List[Path],
    anime_title: str,
    season_number: int,
    status_slug: str,
    extra_qualities: Tuple[int, ...],
    anilist_id: str,
    poster_url: str,
    log_cb: Callable[[str], None],
    cleanup_after: bool = True,
    allow_r2: Optional[bool] = None,
    mirai_only: bool = False,
    cq: int = 18,
    preset: str = "p6",
    provider_override: str = "",
    api_key_override: str = "",
    mirai_slug: str = "",
    anime_id: int = 0,
    season_id: int = 0,
    season_title: str = "",
    post_type: str = "episode",
    movie_id: int = 0,
) -> Dict[str, Any]:
    """Run Mirai (-> DeepSeek unless mirai_only) -> NVENC burn -> Upload hosts -> Publish WP -> Cleanup."""
    import app as subber_app

    secrets, cfg = _resolve_runtime_secrets_and_settings()
    site_url, ingest_key = wp_publisher.resolve_wp_credentials()
    if mirai_only:
        provider_label, api_key, llm_model, base_url = "Mirai Only (بدون API)", "", "", ""
    elif (provider_override or "").strip() or (api_key_override or "").strip():
        p_low = (provider_override or "deepseek").lower()
        if "gemini" in p_low:
            provider_label = "Gemini (AI Studio)"
            api_key = (api_key_override or os.environ.get("GEMINI_API_KEY") or str(secrets.get("GEMINI_API_KEY") or "")).strip()
            llm_model = "gemini-4-hydrogen"
            base_url = ""
        else:
            provider_label = "DeepSeek (الأسرع + أرخص)"
            api_key = (api_key_override or os.environ.get("DEEPSEEK_API_KEY") or str(secrets.get("DEEPSEEK_API_KEY") or "")).strip()
            llm_model = "deepseek-chat"
            base_url = "https://api.deepseek.com"
    else:
        provider_label, api_key, llm_model, base_url = _pick_translation_config(secrets)

    base_aliases, season_aliases = _resolve_mirai_aliases(anime_title, season_number)
    season_label = f"Season {season_number}" if season_number > 1 else ""
    manifest: List[Dict[str, Any]] = []
    for vp in sorted(vids, key=media_ops.episode_sort_key):
        ep_n = media_ops.extract_episode_number(vp.name)
        ep_lbl = "EP1" if post_type == "movie" else (f"EP{int(ep_n)}" if ep_n is not None else vp.stem)
        manifest.append({
            "flow": "batch",
            "path": str(vp.resolve()),
            "name": vp.name,
            "size": vp.stat().st_size,
            "series": anime_title,
            "season_label": "" if post_type == "movie" else season_label,
            "base_aliases": base_aliases,
            "season_aliases": season_aliases,
            "ep_label": ep_lbl,
        })

    # 1. Prefetch Mirai human Arabic subtitles first; require embedded English subs on any episode missing from Mirai (no RAW!)
    log_cb(f"🔎 [1/4] البحث عن ترجمة بشرية في ميراي لـ {anime_title} (S{season_number:02d})...")
    choices, mirai_notes = subber_app._mirai_prefetch(manifest, {}, forced_slug=(mirai_slug or "").strip())
    if mirai_notes:
        for note in mirai_notes[:8]:
            log_cb(f"   • {note}")

    import subtitles_ai as _sai_mod
    verified_manifest: List[Dict[str, Any]] = []
    skipped_eps: List[int] = []
    for item_m in manifest:
        ch_m = choices.get(item_m["path"], {})
        if ch_m.get("source_kind") == "mirai" and ch_m.get("subtitle"):
            verified_manifest.append(item_m)
            continue
        ep_skip_n = media_ops.extract_episode_number(item_m["name"])
        if mirai_only:
            log_cb(f"🕊️ تخطي {item_m['name']} (وضع المجمّع ميراي فقط $0 API): لا توجد ترجمة عربية متاحة على ميراي.")
            if ep_skip_n is not None:
                skipped_eps.append(int(ep_skip_n))
            continue
        if _sai_mod.probe_embedded_subtitles(item_m["path"], english_required=True) is not None:
            verified_manifest.append(item_m)
        else:
            log_cb(f"🚫 تم رفض {item_m['name']}: ملف خام (RAW) بدون ترجمة إنجليزي مدمجة ولا ترجمة على ميراي.")
            if ep_skip_n is not None:
                skipped_eps.append(int(ep_skip_n))

    if not verified_manifest:
        if mirai_only:
            log_cb(f"🕊️ لا توجد ترجمات على ميراي لحلقات {anime_title} المحددة في هذه الدفعة — حفظ المتخطى وتخطي دون API.")
            return {
                "uploaded": None,
                "published": [],
                "episodes_done": 0,
                "skipped_episodes": sorted(set(skipped_eps)),
                "bulk_text": "",
                "files": [],
            }
        raise RuntimeError(f"🚫 جميع الملفات المحددة لـ {anime_title} خام (RAW) بدون ترجمة إنجليزي مدمجة — تم إيقاف المعالجة.")
    manifest = verified_manifest

    final_state: Dict[str, Any] = {}
    gen_proc = subber_app.step_batch_process(
        batch_links="",
        series_name=anime_title,
        series_pick=subber_app.SERIES_NEW_OPT,
        style_preset="Celestial-Dragons (الأزرق الاحترافي)",
        wrap_mode="تقسيم متوازن بحد سطرين (الموصى به)",
        soften_exclaim=True,
        sub_mode="Embedded English Sub Only (No RAW)",
        whisper_model="large-v3-turbo",
        provider=provider_label,
        api_key=api_key,
        llm_model=llm_model,
        base_url=base_url,
        codec="h264_nvenc",
        cq=int(cq or 18),
        preset=preset or "p6",
        x265_preset="slow",
        audio_bitrate="192k",
        credit_translator="Animerza",
        credit_typesetter="Animerza",
        credit_encoder="Animerza",
        cleanup_temp=cleanup_after,
        logo_position="Top-Left",
        logo_opacity=0.88,
        logo_scale=0.11,
        enable_telegram=False,
        concurrency=3,
        downloaded_manifest=manifest,
        subtitle_choices=choices,
        extra_qualities=extra_qualities,
        season_label=season_label,
    )
    for step_out in gen_proc:
        if isinstance(step_out, tuple) and len(step_out) > 7 and isinstance(step_out[7], dict) and step_out[7].get("files"):
            final_state = step_out[7]

    if not final_state or not final_state.get("files"):
        raise RuntimeError(f"لم تُنتج ملفات محروقة للعمل {anime_title}")

    # 2. Upload to Cloudflare R2 + any mirror hosts whose keys exist in Vault
    r2_acct = (os.environ.get("R2_ACCOUNT_ID") or str(secrets.get("R2_ACCOUNT_ID") or "")).strip()
    r2_ak = (os.environ.get("R2_ACCESS_KEY_ID") or str(secrets.get("R2_ACCESS_KEY_ID") or "")).strip()
    r2_sk = (os.environ.get("R2_SECRET_ACCESS_KEY") or str(secrets.get("R2_SECRET_ACCESS_KEY") or "")).strip()
    r2_bkt = (os.environ.get("R2_BUCKET") or str(cfg.get("r2_bucket") or secrets.get("R2_BUCKET") or "")).strip()
    r2_pub = (os.environ.get("R2_PUBLIC_URL") or str(cfg.get("r2_public_url") or secrets.get("R2_PUBLIC_URL") or "")).strip()
    enable_r2 = (allow_r2 is not False) and bool(r2_acct and r2_ak and r2_sk and r2_bkt and r2_pub)

    mp4_k = (os.environ.get("MP4UPLOAD_API_KEY") or str(secrets.get("MP4UPLOAD_API_KEY") or "")).strip()
    sw_k = (os.environ.get("STREAMWISH_API_KEY") or str(secrets.get("STREAMWISH_API_KEY") or "")).strip()
    px_k = (os.environ.get("PIXELDRAIN_API_KEY") or str(secrets.get("PIXELDRAIN_API_KEY") or "")).strip()
    tg_bt = (os.environ.get("TELEGRAM_BOT_TOKEN") or str(secrets.get("TELEGRAM_BOT_TOKEN") or "")).strip()
    tg_cid = (os.environ.get("TELEGRAM_CHAT_ID") or str(secrets.get("TELEGRAM_CHAT_ID") or "")).strip()

    log_cb(f"☁️ [3/4] رفع {len(final_state['files'])} ملف إلى السيرفرات المفعلة...")
    bulk_text = ""
    status_box: Dict[str, Any] = {}
    up_gen = subber_app.step2_approve_and_upload(
        job_state=final_state,
        enable_dood=False, dood_api_key="", dood_mirror=str(cfg.get("dood_mirror") or ""),
        enable_mp4upload=bool(mp4_k), mp4upload_key=mp4_k,
        enable_uqload=False, uqload_key="", uqload_domain=str(cfg.get("uqload_domain") or ""),
        enable_streamwish=bool(sw_k), streamwish_key=sw_k,
        enable_filemoon=False, filemoon_key="",
        enable_pixeldrain=bool(px_k), pixeldrain_key=px_k,
        enable_gofile=False, gofile_token="",
        enable_telegram=False, series_name=anime_title, series_pick=subber_app.SERIES_NEW_OPT,
        status_box=status_box,
        enable_upfiles=False, upfiles_key="",
        upload_concurrency=5,
        send_tg_bot=bool(tg_bt and tg_cid), tg_bot_token=tg_bt, tg_bot_chat_id=tg_cid,
        enable_r2=enable_r2, r2_account_id=r2_acct, r2_access_key=r2_ak,
        r2_secret_key=r2_sk, r2_bucket=r2_bkt, r2_public_url=r2_pub,
    )
    for u_out in up_gen:
        if isinstance(u_out, tuple) and len(u_out) >= 6:
            last_b = u_out[5]
            if isinstance(last_b, dict) and "value" in last_b:
                bulk_text = str(last_b["value"] or "")
            elif isinstance(last_b, str) and last_b.strip():
                bulk_text = last_b

    # 3. Direct WordPress publish (triggers Telegram channel autopost & mobile app notification)
    if post_type == "movie":
        log_cb(f"🎬 [4/4] النشر المباشر للفيلم على WordPress: {anime_title}...")
        wp_one = wp_publisher.publish_movie_to_wp(
            site_url=site_url,
            ingest_key=ingest_key,
            movie_meta={
                "movie_id": int(movie_id or 0),
                "movie_title": anime_title,
                "anilist_id": anilist_id,
                "poster_url": poster_url,
            },
            bulk_text=bulk_text,
            log_cb=log_cb,
        )
        wp_res = [wp_one] if wp_one else []
    else:
        log_cb(f"🌐 [4/4] النشر المباشر على WordPress لـ {anime_title}...")
        wp_res = wp_publisher.publish_bulk_to_wp(
            site_url=site_url,
            ingest_key=ingest_key,
            anime_meta={
                "anime_id": int(anime_id or 0),
                "season_id": int(season_id or 0),
                "season_title": season_title,
                "anime_title": anime_title,
                "season_number": season_number,
                "anilist_id": anilist_id,
                "poster_url": poster_url,
            },
            bulk_text=bulk_text,
            status=status_slug,
            log_cb=log_cb,
        )

    if cleanup_after and final_state.get("folder"):
        try:
            out_dir = Path(final_state["folder"])
            if out_dir.is_dir():
                shutil.rmtree(out_dir, ignore_errors=True)
                log_cb(f"🧹 تم تنظيف مجلد الإخراج المؤقت: {out_dir}")
        except Exception:
            pass

    out_files = [] if cleanup_after else list(final_state.get("files") or [])
    return {
        "uploaded": status_box.get("state"),
        "published": wp_res,
        "episodes_done": len(manifest),
        "skipped_episodes": sorted(set(skipped_eps)),
        "bulk_text": bulk_text,
        "files": out_files,
    }


def _estimate_session_gpu_rate(plan: Dict[str, Any]) -> float:
    try:
        import cost_tracker
        _, rate = cost_tracker.detect_gpu_and_rate()
        if rate and rate > 0:
            return float(rate)
    except Exception:
        pass
    return float(plan.get("max_vast_dph") or 0.20)


def _budget_has_headroom(plan: Dict[str, Any], spent_now: float) -> bool:
    cap = float(plan.get("monthly_budget_usd") or 0.0)
    if cap <= 0.0:
        return True
    rem = float(plan.get("remaining_budget_usd") or 0.0) - spent_now
    return rem > 0.05


def _today_str() -> str:
    import time as _t
    return _t.strftime("%Y-%m-%d")


def _filter_torrent_videos_by_folder(
    raw_files: List[Tuple[int, str, int]],
    folder_filter: str = "",
) -> List[Tuple[int, str, int]]:
    """Filter torrent file entries to video files, optionally locked strictly to one folder."""
    vid_entries = [
        (int(idx), str(rel), int(sz))
        for idx, rel, sz in (raw_files or [])
        if Path(str(rel)).suffix.lower() in media_ops.VIDEO_EXTENSIONS
    ]
    f_norm = str(folder_filter or "").replace("\\", "/").strip("/")
    if not f_norm:
        return vid_entries
    if f_norm == ".":
        root_only = [t for t in vid_entries if "/" not in t[1].replace("\\", "/").strip("/")]
        return root_only or vid_entries

    def _match_with_prefix(prefix: str) -> List[Tuple[int, str, int]]:
        p_low = prefix.casefold()
        hits: List[Tuple[int, str, int]] = []
        for idx, rel, sz in vid_entries:
            rel_norm = rel.replace("\\", "/").strip("/")
            rel_dir = rel_norm.rsplit("/", 1)[0].casefold() if "/" in rel_norm else ""
            if rel_dir == p_low or rel_dir.startswith(p_low + "/"):
                hits.append((idx, rel, sz))
        return hits

    matched = _match_with_prefix(f_norm)
    if not matched and "/" in f_norm:
        matched = _match_with_prefix(f_norm.split("/", 1)[1])
    return matched


def _is_movie_week_headroom(plan: Dict[str, Any], today: Optional[str] = None) -> Tuple[bool, int]:
    """Return (can_run_more_movies, remaining_this_week) inside the rolling 7-day movie quota."""
    import datetime as _dt

    cap = max(0, int(plan.get("movies_per_week") or 0))
    if cap <= 0:
        return False, 0
    done = max(0, int(plan.get("movies_done_this_week") or 0))
    start_s = str(plan.get("movies_week_start") or "").strip()
    cur_s = today or _today_str()
    if start_s:
        try:
            d0 = _dt.date.fromisoformat(start_s)
            d1 = _dt.date.fromisoformat(cur_s)
            if (d1 - d0).days >= 7:
                done = 0
        except Exception:
            pass
    rem = max(0, cap - done)
    return rem > 0, rem


def _execute_old_queue_job(
    job: Dict[str, Any],
    *,
    plan_quals: Tuple[int, ...],
    eff_max_eps: int,
    processed_total: int,
    session_spent: float,
    hourly_rate: float,
    allow_r2_plan: bool,
    batch_mirai_only: bool,
    site_url: str,
    ingest_key: str,
    today_s: str,
    watchlist: List[Dict[str, Any]],
    old_queue: List[Dict[str, Any]],
    log: Callable[[str], None],
    ignore_daily_cap: bool = False,
) -> Tuple[int, float, int]:
    """Run one old-season / folder job up to its share (or remaining daily pool in Pass 2)."""
    import time as _time_mod

    anime_title = str(job.get("title") or "").strip()
    anime_id_job = int(job.get("anime_id") or 0)
    season_id_job = int(job.get("season_id") or 0)
    season_title_job = str(job.get("season_title") or "").strip()
    folder_filter = str(job.get("folder_filter") or "").strip()
    season_num = max(1, int(job.get("season") or 1))
    src = str(job.get("source_link") or "").strip()
    mirai_slug_job = str(job.get("mirai_slug") or "").strip()
    if not anime_title or not src:
        job["state"] = "failed"
        save_queues(watchlist, old_queue, push_vault=True)
        return 0, 0.0, 0

    if not ignore_daily_cap and not _is_old_job_due_today(job, today=today_s):
        log(f"⏭️ {anime_title} (S{season_num:02d}) استوفى حصته اليومية بالفعل ({today_s}) — يكمل غداً من نفس رابط التورنت.")
        return 0, 0.0, 0

    job["state"] = "in_progress"
    save_queues(watchlist, old_queue, push_vault=True)

    skipped_pairs: set = set()
    for sk_tok in (job.get("skipped_episodes") or []):
        s_tok = str(sk_tok).strip()
        if ":" in s_tok:
            sa, sb = s_tok.split(":", 1)
            if sa.isdigit() and sb.isdigit():
                skipped_pairs.add((int(sa), int(sb)))
        elif s_tok.isdigit():
            skipped_pairs.add((season_num, int(s_tok)))

    done_files_set: set = {str(df).replace("\\", "/").strip() for df in (job.get("done_files") or []) if str(df).strip()}

    try:
        t0_job = _time_mod.monotonic()
        raw_files = media_ops.list_torrent_files(src)
        vid_files = _filter_torrent_videos_by_folder(raw_files, folder_filter)
        parsed_files = []
        for idx, rel, sz in vid_files:
            # When locked to a user-chosen folder or WP season_id, never misguess season from filename text!
            f_seas = season_num if (folder_filter or season_id_job > 0) else _detect_torrent_file_season(str(rel), default_season=season_num)
            f_ep = media_ops.extract_episode_number(Path(str(rel)).name)
            parsed_files.append((int(idx), f_seas, f_ep, str(rel), int(sz)))
        parsed_files.sort(key=lambda t: (t[1], t[2] if t[2] is not None else 99999, t[3].lower()))

        seasons_in_torrent = sorted({t[1] for t in parsed_files}) or [season_num]
        published_by_season: Dict[int, set] = {s_i: set() for s_i in seasons_in_torrent}
        for s_k, ep_k in skipped_pairs:
            published_by_season.setdefault(s_k, set()).add(ep_k)

        if site_url and ingest_key:
            for s_i in seasons_in_torrent:
                try:
                    st = wp_publisher.check_wp_status(
                        site_url, ingest_key,
                        anime_title=anime_title,
                        season_number=s_i,
                        anilist_id=str(job.get("anilist_id") or ""),
                        anime_id=anime_id_job,
                        season_id=season_id_job if (len(seasons_in_torrent) == 1 and season_id_job > 0) else 0,
                    )
                    for p_ep in st.get("published_episodes") or []:
                        try:
                            published_by_season[s_i].add(int(p_ep))
                        except Exception:
                            pass
                except Exception:
                    pass

        sel_indices: List[int] = []
        sel_meta_by_name: Dict[str, Tuple[int, str, Optional[int]]] = {}
        remaining_day_budget = max(1, eff_max_eps - processed_total)
        batch_limit = remaining_day_budget if ignore_daily_cap else min(int(job.get("batch_size") or 12), remaining_day_budget)
        for idx_t, f_seas, ep_n, rel_t, _sz_t in parsed_files:
            norm_rel = rel_t.replace("\\", "/").strip()
            if norm_rel in done_files_set:
                continue
            if ep_n is not None and int(ep_n) in published_by_season.get(f_seas, set()):
                continue
            sel_indices.append(idx_t)
            sel_meta_by_name[Path(rel_t).name] = (f_seas, norm_rel, int(ep_n) if ep_n is not None else None)
            if len(sel_indices) >= batch_limit:
                break

        if not sel_indices:
            job["state"] = "done"
            save_queues(watchlist, old_queue, push_vault=True)
            try:
                wp_publisher.report_auto_plan(
                    site_url, ingest_key,
                    old_queue_updates=[{"id": job.get("id"), "state": "done"}],
                    event_log=f"اكتمل {anime_title} بالكامل ({folder_filter or f'{len(seasons_in_torrent)} موسم'})",
                )
            except Exception:
                pass
            log(f"✅ {anime_title} مكتمل بالكامل على ووردبريس!")
            return 0, 0.0, 0

        cdir = Path(os.environ.get("RUNPOD_RAW_ROOT", "/workspace/raw_cache")) / "_auto_old" / re.sub(r"[^A-Za-z0-9._-]+", "_", anime_title)
        cdir.mkdir(parents=True, exist_ok=True)
        vids = media_ops.download_season_batch(src, None, str(cdir), select_files=sel_indices or None, log_cb=log)

        vids_by_season: Dict[int, List[Path]] = {}
        for vp in vids:
            if folder_filter or season_id_job > 0:
                v_seas = season_num
            else:
                try:
                    rel_vp = str(vp.relative_to(cdir))
                except Exception:
                    rel_vp = vp.name
                v_seas = _detect_torrent_file_season(rel_vp, default_season=season_num)
            vids_by_season.setdefault(v_seas, []).append(vp)

        ep_done_job = 0
        newly_skipped_tokens: List[str] = []
        newly_done_files: List[str] = []
        for s_grp in sorted(vids_by_season):
            is_single_target = (len(seasons_in_torrent) == 1) or bool(folder_filter) or (season_id_job > 0)
            res = _process_video_files(
                vids=vids_by_season[s_grp],
                anime_title=anime_title,
                season_number=s_grp,
                status_slug=str(job.get("status") or "completed"),
                extra_qualities=tuple(int(q) for q in (job.get("extra_qualities") or plan_quals) if int(q) in (720, 480)),
                anilist_id=str(job.get("anilist_id") or ""),
                poster_url=str(job.get("poster_url") or ""),
                log_cb=log,
                cleanup_after=True,
                allow_r2=allow_r2_plan,
                mirai_only=batch_mirai_only,
                mirai_slug=mirai_slug_job if is_single_target else "",
                anime_id=anime_id_job,
                season_id=season_id_job if is_single_target else 0,
                season_title=season_title_job if is_single_target else "",
            )
            ep_done_grp = int(res.get("episodes_done", 0))
            ep_done_job += ep_done_grp
            sk_grp_set = {int(x) for x in (res.get("skipped_episodes") or [])}
            for sk_n in sorted(sk_grp_set):
                tok = f"{s_grp}:{int(sk_n)}"
                newly_skipped_tokens.append(tok)
                published_by_season.setdefault(s_grp, set()).add(int(sk_n))
            if ep_done_grp > 0:
                for vp in vids_by_season[s_grp]:
                    meta_f = sel_meta_by_name.get(vp.name)
                    if meta_f:
                        _fs, norm_rel, ep_m = meta_f
                        if ep_m is None or ep_m not in sk_grp_set:
                            newly_done_files.append(norm_rel)
                            done_files_set.add(norm_rel)

        if newly_skipped_tokens:
            cur_sk = [str(x) for x in (job.get("skipped_episodes") or [])]
            job["skipped_episodes"] = sorted(set(cur_sk) | set(newly_skipped_tokens))
        if newly_done_files:
            cur_df = [str(x) for x in (job.get("done_files") or [])]
            job["done_files"] = sorted(set(cur_df) | set(newly_done_files))

        shutil.rmtree(cdir, ignore_errors=True)

        remaining_eps = 0
        for idx_t, f_seas, ep_n, rel_t, _sz_t in parsed_files:
            norm_rel = rel_t.replace("\\", "/").strip()
            if idx_t not in sel_indices and norm_rel not in done_files_set and (ep_n is None or int(ep_n) not in published_by_season.get(f_seas, set())):
                remaining_eps += 1
        job["state"] = "pending" if remaining_eps > 0 else "done"
        job["last_run_date"] = today_s
        save_queues(watchlist, old_queue, push_vault=True)

        delta_usd = round(((_time_mod.monotonic() - t0_job) / 3600.0) * hourly_rate, 4)
        try:
            wp_publisher.report_auto_plan(
                site_url, ingest_key,
                spent_delta_usd=delta_usd,
                old_queue_updates=[{
                    "id": job.get("id"),
                    "state": job["state"],
                    "last_run_date": today_s,
                    "skipped_episodes": newly_skipped_tokens,
                    "done_files": newly_done_files,
                }],
                event_log=f"{'تكميل ' if ignore_daily_cap else 'دفعة '}{anime_title}: نشر {ep_done_job} حلقة (متبقي ~{remaining_eps} · ${delta_usd:.3f})",
            )
        except Exception:
            pass
        return ep_done_job, delta_usd, remaining_eps
    except Exception as exc:
        job["state"] = "failed"
        job["last_error"] = str(exc)
        save_queues(watchlist, old_queue, push_vault=True)
        try:
            wp_publisher.report_auto_plan(
                site_url, ingest_key,
                old_queue_updates=[{"id": job.get("id"), "state": "failed"}],
                event_log=f"تعثر {anime_title}: {str(exc)[:100]}",
            )
        except Exception:
            pass
        log(f"❌ فشل معالجة موسم قديم ({anime_title}): {exc}")
        return 0, 0.0, 0


def _is_old_job_due_today(job: Dict[str, Any], today: Optional[str] = None) -> bool:
    """Return True if an old-season torrent job is active and hasn't already completed today's daily quota."""
    if str(job.get("state") or "pending") not in ("pending", "in_progress"):
        return False
    if not str(job.get("source_link") or "").strip():
        return False
    once_daily = bool(job.get("once_per_day", True))
    last_d = str(job.get("last_run_date") or "").strip()
    cur_d = today or _today_str()
    if once_daily and last_d == cur_d:
        return False
    return True


def run_once(
    max_episodes: int = 60,
    self_stop: bool = False,
    log_cb: Optional[Callable[[str], None]] = None,
    mode: str = "both",
) -> Dict[str, Any]:
    """Execute headless automation pass (`single` = Ongoing RSS+AI, `batch` = Old Seasons Mirai-only, `both`)."""
    import time as _time_mod

    eff_mode = (mode or "both").strip().lower()
    if eff_mode not in ("single", "batch", "both"):
        eff_mode = "both"

    log = log_cb or (lambda m: print(m, flush=True))
    plan = load_live_plan(log_cb=log)
    if not plan.get("auto_enabled", True):
        log("⏸️ الأتمتة متوقفة حالياً من لوحة ووردبريس.")
        if self_stop:
            _try_self_stop_vast(log)
        return {"processed": 0, "reason": "disabled"}

    single_on = bool(plan.get("single_enabled", True)) and eff_mode in ("single", "both")
    batch_on = bool(plan.get("batch_enabled", True)) and eff_mode in ("batch", "both")
    batch_mirai_only = bool(plan.get("batch_mirai_only", True))
    if not single_on and not batch_on:
        log(f"⏸️ الوضع المطلوب ({eff_mode}) متوقف حالياً من لوحة ووردبريس.")
        if self_stop:
            _try_self_stop_vast(log)
        return {"processed": 0, "reason": "mode_disabled"}

    session_spent = 0.0
    if not _budget_has_headroom(plan, session_spent):
        log("🛑 تم الوصول للحد الأقصى للميزانية الشهرية — إيقاف المعالجة لحماية رصيدك.")
        if self_stop:
            _try_self_stop_vast(log)
        return {"processed": 0, "reason": "budget_exhausted"}

    watchlist = list(plan.get("watchlist") or [])
    old_queue = list(plan.get("old_queue") or [])
    movie_queue = list(plan.get("movie_queue") or [])
    plan_quals = tuple(int(q) for q in (plan.get("extra_qualities") or [720, 480]) if int(q) in (720, 480))
    eff_max_eps = min(int(max_episodes), max(1, int(plan.get("max_episodes_per_run") or max_episodes)))
    site_url, ingest_key = wp_publisher.resolve_wp_credentials()
    hourly_rate = _estimate_session_gpu_rate(plan)
    allow_r2_plan = bool(plan.get("enable_r2", False))

    processed_total = 0

    # A) Ongoing Nyaa RSS episodes (Single-Episode Worker)
    pending_ongoing = find_pending_ongoing_releases(watchlist, site_url, ingest_key, log_cb=log) if single_on else []
    if pending_ongoing:
        log(f"🆕 تم العثور على {len(pending_ongoing)} حلقة جديدة جاهزة للمعالجة من Watchlist.")
    for item in pending_ongoing:
        if processed_total >= eff_max_eps or not _budget_has_headroom(plan, session_spent):
            break
        t0_item = _time_mod.monotonic()
        anime_title = item["anime_title"]
        season_num = item["season_number"]
        ep_num = item["episode_number"]
        cdir = Path(os.environ.get("RUNPOD_RAW_ROOT", "/workspace/raw_cache")) / "_auto" / re.sub(r"[^A-Za-z0-9._-]+", "_", anime_title) / f"s{season_num}_ep{ep_num}"
        cdir.mkdir(parents=True, exist_ok=True)
        log(f"⬇️ تحميل {anime_title} S{season_num:02d} EP{ep_num}...")
        cand_sources = [item["source"]] + list(item.get("alt_sources") or [])
        res: Optional[Dict[str, Any]] = None
        last_err: Optional[Exception] = None
        for s_idx, src_cand in enumerate(cand_sources):
            try:
                vids = media_ops.download_season_batch(src_cand, None, str(cdir), log_cb=log)
                res = _process_video_files(
                    vids=vids,
                    anime_title=anime_title,
                    season_number=season_num,
                    status_slug=item["status"],
                    extra_qualities=item.get("extra_qualities") or plan_quals,
                    anilist_id=item["anilist_id"],
                    poster_url=item["poster_url"],
                    log_cb=log,
                    cleanup_after=True,
                    allow_r2=allow_r2_plan,
                    mirai_slug=str(item.get("mirai_slug") or ""),
                    anime_id=int(item.get("anime_id") or 0),
                    season_id=int(item.get("season_id") or 0),
                    season_title=str(item.get("season_title") or ""),
                )
                break
            except Exception as cand_exc:
                last_err = cand_exc
                if s_idx + 1 < len(cand_sources):
                    log(f"⚠️ المصدر #{s_idx + 1} لـ {anime_title} EP{ep_num} فشل أو طلع RAW ({cand_exc}) — تجربة البديل #{s_idx + 2}...")
                    shutil.rmtree(cdir, ignore_errors=True)
                    cdir.mkdir(parents=True, exist_ok=True)
        if res is None:
            if last_err:
                log(f"🚫 تخطي {anime_title} EP{ep_num}: لم يتوفر مصدر بترجمة إنجليزي مدمجة ({last_err}).")
            shutil.rmtree(cdir, ignore_errors=True)
            continue
        ep_done = int(res.get("episodes_done", 1))
        processed_total += ep_done
        delta_usd = round(((_time_mod.monotonic() - t0_item) / 3600.0) * hourly_rate, 4)
        session_spent += delta_usd
        try:
            wp_publisher.report_auto_plan(
                site_url, ingest_key,
                spent_delta_usd=delta_usd,
                event_log=f"نشر {anime_title} S{season_num:02d} EP{ep_num} تلقائياً (${delta_usd:.3f})",
            )
        except Exception:
            pass
        shutil.rmtree(cdir, ignore_errors=True)

    # B) Old Seasons / Torrent Folders queue — Pass 1 (fair per-job share) + Pass 2 (fill remaining daily quota)
    today_s = _today_str()
    auto_fill_quota = bool(plan.get("auto_fill_daily_quota", True))
    if batch_on:
        for job in old_queue:
            if processed_total >= eff_max_eps or not _budget_has_headroom(plan, session_spent):
                break
            if str(job.get("state") or "pending") in ("done", "skipped"):
                continue
            ep_d, d_usd, _rem = _execute_old_queue_job(
                job,
                plan_quals=plan_quals,
                eff_max_eps=eff_max_eps,
                processed_total=processed_total,
                session_spent=session_spent,
                hourly_rate=hourly_rate,
                allow_r2_plan=allow_r2_plan,
                batch_mirai_only=batch_mirai_only,
                site_url=site_url,
                ingest_key=ingest_key,
                today_s=today_s,
                watchlist=watchlist,
                old_queue=old_queue,
                log=log,
                ignore_daily_cap=False,
            )
            processed_total += ep_d
            session_spent += d_usd

        # Pass 2: If daily cap still has headroom (e.g. Naruto finished early), spill over into remaining active folders/jobs
        if auto_fill_quota and processed_total < eff_max_eps and _budget_has_headroom(plan, session_spent):
            rem_pool = eff_max_eps - processed_total
            pending_more = [j for j in old_queue if str(j.get("state") or "pending") in ("pending", "in_progress") and str(j.get("source_link") or "").strip()]
            if pending_more:
                log(f"🔄 بدء الدورة الثانية (تكميل باقي السقف اليومي): متبقي {rem_pool} حلقة متاحة لليوم...")
            pass2_done_ids: set = set()
            for job in old_queue:
                if processed_total >= eff_max_eps or not _budget_has_headroom(plan, session_spent):
                    break
                jid_p2 = str(job.get("id") or id(job))
                if jid_p2 in pass2_done_ids:
                    continue
                if str(job.get("state") or "pending") not in ("pending", "in_progress"):
                    continue
                pass2_done_ids.add(jid_p2)
                ep_d2, d_usd2, _rem2 = _execute_old_queue_job(
                    job,
                    plan_quals=plan_quals,
                    eff_max_eps=eff_max_eps,
                    processed_total=processed_total,
                    session_spent=session_spent,
                    hourly_rate=hourly_rate,
                    allow_r2_plan=allow_r2_plan,
                    batch_mirai_only=batch_mirai_only,
                    site_url=site_url,
                    ingest_key=ingest_key,
                    today_s=today_s,
                    watchlist=watchlist,
                    old_queue=old_queue,
                    log=log,
                    ignore_daily_cap=True,
                )
                processed_total += ep_d2
                session_spent += d_usd2

    # C) Weekly Anime Movies Queue (1-2 movies per week quota -> publishes directly to WP Movies CPT)
    can_mv, rem_mv_quota = _is_movie_week_headroom(plan, today=today_s)
    if batch_on and can_mv:
        mv_done_now = 0
        for mv in movie_queue:
            if mv_done_now >= rem_mv_quota or processed_total >= eff_max_eps or not _budget_has_headroom(plan, session_spent):
                break
            if str(mv.get("state") or "pending") not in ("pending", "in_progress"):
                continue
            mv_title = str(mv.get("title") or "").strip()
            mv_src = str(mv.get("source_link") or "").strip()
            if not mv_title or not mv_src:
                continue
            mv_id_wp = int(mv.get("movie_id") or 0)
            mv_mirai = str(mv.get("mirai_slug") or "").strip()
            t0_mv = _time_mod.monotonic()
            cdir_mv = Path(os.environ.get("RUNPOD_RAW_ROOT", "/workspace/raw_cache")) / "_auto_movies" / re.sub(r"[^A-Za-z0-9._-]+", "_", mv_title)
            cdir_mv.mkdir(parents=True, exist_ok=True)
            try:
                raw_mv_files = media_ops.list_torrent_files(mv_src)
                mv_folder = str(mv.get("folder_filter") or "").strip()
                vid_entries = _filter_torrent_videos_by_folder(raw_mv_files, mv_folder)
                sel_mv_idx = None
                if vid_entries:
                    main_vid = max(vid_entries, key=lambda t: t[2])
                    sel_mv_idx = [main_vid[0]]
                vids_mv = media_ops.download_season_batch(mv_src, None, str(cdir_mv), select_files=sel_mv_idx, log_cb=log)
                if not vids_mv:
                    raise RuntimeError("لم يتم العثور على ملف فيديو داخل تورنت الفيلم.")
                main_v_file = max(vids_mv, key=lambda p: p.stat().st_size if p.exists() else 0)
                res_mv = _process_video_files(
                    vids=[main_v_file],
                    anime_title=mv_title,
                    season_number=1,
                    status_slug="completed",
                    extra_qualities=plan_quals,
                    anilist_id=str(mv.get("anilist_id") or ""),
                    poster_url=str(mv.get("poster_url") or ""),
                    log_cb=log,
                    cleanup_after=True,
                    allow_r2=allow_r2_plan,
                    mirai_only=batch_mirai_only,
                    mirai_slug=mv_mirai,
                    post_type="movie",
                    movie_id=mv_id_wp,
                )
                delta_mv = round(((_time_mod.monotonic() - t0_mv) / 3600.0) * hourly_rate, 4)
                session_spent += delta_mv
                ep_mv_done = int(res_mv.get("episodes_done", 0))
                if ep_mv_done > 0:
                    mv["state"] = "done"
                    mv["last_run_date"] = today_s
                    mv_done_now += 1
                    processed_total += 1
                    wp_publisher.report_auto_plan(
                        site_url, ingest_key,
                        spent_delta_usd=delta_mv,
                        movie_queue_updates=[{"id": mv.get("id"), "state": "done", "last_run_date": today_s}],
                        movies_done_delta=1,
                        event_log=f"فيلم أسبوعي: نشر {mv_title} (${delta_mv:.3f})",
                    )
                else:
                    mv["state"] = "skipped"
                    wp_publisher.report_auto_plan(
                        site_url, ingest_key,
                        movie_queue_updates=[{"id": mv.get("id"), "state": "skipped"}],
                        event_log=f"تخطي فيلم {mv_title} (لا توجد ترجمة متاحة على ميراي حالياً)",
                    )
            except Exception as exc:
                mv["state"] = "failed"
                wp_publisher.report_auto_plan(
                    site_url, ingest_key,
                    movie_queue_updates=[{"id": mv.get("id"), "state": "failed"}],
                    event_log=f"تعثر فيلم {mv_title}: {str(exc)[:100]}",
                )
                log(f"❌ فشل معالجة فيلم أسبوعي ({mv_title}): {exc}")
            finally:
                shutil.rmtree(cdir_mv, ignore_errors=True)

    if self_stop:
        _try_self_stop_vast(log)

    return {"processed": processed_total, "spent_usd": round(session_spent, 4)}


def _try_self_stop_vast(log_cb: Callable[[str], None]) -> None:
    vast_key = os.environ.get("VAST_API_KEY", "").strip()
    if not vast_key:
        secs, _ = _resolve_runtime_secrets_and_settings()
        vast_key = str(secs.get("VAST_API_KEY") or "").strip()
    container_id = (os.environ.get("CONTAINER_ID") or os.environ.get("VAST_CONTAINERLABEL") or "").strip()
    m_id = re.search(r"(\d+)$", container_id)
    if not vast_key or not m_id:
        log_cb("ℹ️ تخطي الإيقاف التلقائي لـ Vast.ai (لا يوجد CONTAINER_ID أو VAST_API_KEY).")
        return
    try:
        import vast_orchestrator
        vast_orchestrator.stop_or_destroy_instance(vast_key, int(m_id.group(1)), destroy=True)
        log_cb(f"🛑 تم إيقاف/حذف جهاز Vast.ai ({m_id.group(1)}) بنجاح لمنع أي سحب مجاني أو خمول.")
    except Exception as exc:
        log_cb(f"⚠️ تعذر إيقاف جهاز Vast.ai تلقائياً: {exc}")


def main(default_mode: str = "both") -> int:
    parser = argparse.ArgumentParser(description="Animerza Automated Episode & Season Queue Worker")
    parser.add_argument("--once", action="store_true", help="Run one pass and exit")
    parser.add_argument("--max-episodes", type=int, default=60, help="Max episodes to process in one GPU wake session")
    parser.add_argument("--self-stop", action="store_true", help="Stop/destroy current Vast.ai instance when done")
    parser.add_argument("--mode", choices=("single", "batch", "both"), default=default_mode, help="Worker mode: single (Nyaa+AI), batch (Old Seasons Mirai-only), or both")
    args = parser.parse_args()

    try:
        import vault_cli
        creds = vault_cli._saved_vault_creds()
        if creds:
            v_url, v_user, v_pw = creds
            resp = vault_cli.call_worker(v_url, v_user, v_pw, "get")
            if isinstance(resp.get("keys"), dict):
                vault_cli.save_pulled_keys(v_url, v_user, v_pw, resp["keys"])
            vault_cli.sync_glossaries_pull()
    except Exception:
        pass

    run_once(max_episodes=max(1, args.max_episodes), self_stop=args.self_stop, mode=args.mode)
    return 0


if __name__ == "__main__":
    sys.exit(main())
