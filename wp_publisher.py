#!/usr/bin/env python3
"""Direct WordPress REST publisher for Jet Animerco (/wp-json/animerza/v1/ingest-*)."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple


DEFAULT_TIMEOUT = 30.0


def _read_json(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def resolve_wp_credentials(
    site_url: str = "",
    ingest_key: str = "",
) -> Tuple[str, str]:
    """Resolve WordPress site URL and X-Animerza-Key from args, env, or vault files."""
    sec_path = Path(os.environ.get("RUNPOD_SECRETS_FILE", "/workspace/subber_secrets.json"))
    cfg_path = Path(os.environ.get("RUNPOD_SETTINGS_FILE", "/workspace/subber_settings.json"))
    secrets = _read_json(sec_path)
    settings = _read_json(cfg_path)

    url = (
        site_url
        or os.environ.get("WP_SITE_URL", "")
        or str(settings.get("wp_site_url") or "")
        or str(secrets.get("WP_SITE_URL") or "")
    ).strip().rstrip("/")
    key = (
        ingest_key
        or os.environ.get("WP_INGEST_KEY", "")
        or str(secrets.get("WP_INGEST_KEY") or "")
    ).strip()
    return url, key


def _wp_request(
    url: str,
    ingest_key: str,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> Dict[str, Any]:
    headers = {
        "Accept": "application/json",
        "X-Animerza-Key": ingest_key,
        "User-Agent": "AnimerzaAutoPipeline/1.0",
    }
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            return parsed if isinstance(parsed, dict) else {"ok": False, "raw": raw}
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        raise RuntimeError(f"WordPress HTTP {exc.code}: {body[:300] or exc.reason}") from exc
    except Exception as exc:
        raise RuntimeError(f"WordPress request failed: {exc}") from exc


def parse_bulk_links(bulk_text: str) -> Dict[int, Dict[str, List[Dict[str, str]]]]:
    """Parse animerza bulk output lines into per-episode `servers` and `downloads`.

    Supported line formats (from `step2_approve_and_upload`):
      - Watch:    `11 | Cloudflare R2 | FHD | https://cdn.../ep11.mp4`
      - Download: `[DL] 11 | Cloudflare R2 | 1080p | مترجم | https://cdn.../ep11.mp4`
    """
    episodes: Dict[int, Dict[str, List[Dict[str, str]]]] = {}
    for raw_ln in (bulk_text or "").splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if ln.startswith("[DL]"):
            parts = [p.strip() for p in ln[4:].split("|")]
            if len(parts) < 5:
                continue
            m_ep = re.search(r"(\d+)", parts[0])
            if not m_ep:
                continue
            ep_n = int(m_ep.group(1))
            url = parts[4]
            if not url.startswith(("http://", "https://")):
                continue
            bucket = episodes.setdefault(ep_n, {"servers": [], "downloads": []})
            bucket["downloads"].append({
                "server": parts[1] or "Direct",
                "quality": parts[2] or "1080p",
                "language": parts[3] or "مترجم",
                "url": url,
            })
        else:
            parts = [p.strip() for p in ln.split("|")]
            if len(parts) < 4:
                continue
            m_ep = re.search(r"(\d+)", parts[0])
            if not m_ep:
                continue
            ep_n = int(m_ep.group(1))
            url = parts[3]
            if not url.startswith(("http://", "https://")):
                continue
            bucket = episodes.setdefault(ep_n, {"servers": [], "downloads": []})
            bucket["servers"].append({
                "name": parts[1] or "Server",
                "quality": parts[2] or "FHD",
                "url": url,
            })
    return episodes


def check_wp_status(
    site_url: str,
    ingest_key: str,
    anime_title: str = "",
    season_number: int = 1,
    episode_number: str = "",
    anilist_id: str = "",
    anime_id: int = 0,
    season_id: int = 0,
) -> Dict[str, Any]:
    """Query `/wp-json/animerza/v1/ingest-status` to inspect existing published episodes."""
    base = site_url.strip().rstrip("/")
    if not base or not ingest_key.strip():
        return {"ok": False, "found_anime": False, "published_episodes": [], "episode_exists": False}

    params: Dict[str, str] = {"season": str(max(1, int(season_number or 1)))}
    if int(anime_id or 0) > 0:
        params["anime_id"] = str(int(anime_id))
    if int(season_id or 0) > 0:
        params["season_id"] = str(int(season_id))
    if anime_title.strip():
        params["anime"] = anime_title.strip()
    if anilist_id.strip():
        params["anilist_id"] = anilist_id.strip()
    if str(episode_number).strip():
        params["episode"] = str(episode_number).strip()

    url = f"{base}/wp-json/animerza/v1/ingest-status?{urllib.parse.urlencode(params)}"
    return _wp_request(url, ingest_key.strip(), method="GET")


def fetch_auto_plan(
    site_url: str = "",
    ingest_key: str = "",
) -> Dict[str, Any]:
    """Pull live Monthly Budget, Ongoing Watchlist & Old Queue from `/wp-json/animerza/v1/auto-plan`."""
    base, key = resolve_wp_credentials(site_url, ingest_key)
    if not base or not key:
        return {}
    url = f"{base}/wp-json/animerza/v1/auto-plan"
    return _wp_request(url, key, method="GET")


def report_auto_plan(
    site_url: str = "",
    ingest_key: str = "",
    spent_delta_usd: float = 0.0,
    old_queue_updates: Optional[List[Dict[str, Any]]] = None,
    event_log: str = "",
    movie_queue_updates: Optional[List[Dict[str, Any]]] = None,
    movies_done_delta: int = 0,
) -> Dict[str, Any]:
    """Report spend delta, completed old-season/movie job states, and activity log back to WordPress."""
    base, key = resolve_wp_credentials(site_url, ingest_key)
    if not base or not key:
        return {}
    payload: Dict[str, Any] = {"spent_delta_usd": round(max(0.0, float(spent_delta_usd)), 4)}
    if old_queue_updates:
        payload["old_queue_updates"] = old_queue_updates
    if movie_queue_updates:
        payload["movie_queue_updates"] = movie_queue_updates
    if int(movies_done_delta or 0) > 0:
        payload["movies_done_delta"] = int(movies_done_delta)
    if event_log.strip():
        payload["event_log"] = event_log.strip()
    url = f"{base}/wp-json/animerza/v1/auto-plan/report"
    return _wp_request(url, key, method="POST", payload=payload)


def publish_episode_to_wp(
    site_url: str,
    ingest_key: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Create or update an anime/season/episode directly via `/wp-json/animerza/v1/ingest-episode`."""
    base = site_url.strip().rstrip("/")
    if not base or not ingest_key.strip():
        raise ValueError("WP_SITE_URL and WP_INGEST_KEY are required.")
    url = f"{base}/wp-json/animerza/v1/ingest-episode"
    return _wp_request(url, ingest_key.strip(), method="POST", payload=payload, timeout=45.0)


def publish_bulk_to_wp(
    site_url: str,
    ingest_key: str,
    anime_meta: Dict[str, Any],
    bulk_text: str,
    status: str = "airing",
    log_cb: Optional[Callable[[str], None]] = None,
) -> List[Dict[str, Any]]:
    """Publish every episode parsed from `bulk_text` directly into WordPress."""
    base, key = resolve_wp_credentials(site_url, ingest_key)
    if not base or not key:
        if log_cb:
            log_cb("ℹ️ النشر المباشر على ووردبريس متخطي (WP_SITE_URL أو WP_INGEST_KEY غير مضبوط).")
        return []

    parsed = parse_bulk_links(bulk_text)
    if not parsed:
        if log_cb:
            log_cb("⚠️ لا توجد روابط صالحة للنشر التلقائي على ووردبريس.")
        return []

    results: List[Dict[str, Any]] = []
    anime_title = str(anime_meta.get("anime_title") or anime_meta.get("title") or anime_meta.get("base_anime") or "").strip()
    season_number = max(1, int(anime_meta.get("season_number") or anime_meta.get("season") or 1))

    for ep_n in sorted(parsed):
        ep_data = parsed[ep_n]
        if not ep_data["servers"] and not ep_data["downloads"]:
            continue
        payload: Dict[str, Any] = {
            "anime_id": int(anime_meta.get("anime_id") or 0),
            "season_id": int(anime_meta.get("season_id") or 0),
            "anime_title": anime_title,
            "anime_subtitle": str(anime_meta.get("anime_subtitle") or ""),
            "aliases": anime_meta.get("aliases") or [],
            "anilist_id": str(anime_meta.get("anilist_id") or ""),
            "poster_url": str(anime_meta.get("poster_url") or ""),
            "backdrop_url": str(anime_meta.get("backdrop_url") or ""),
            "rating": str(anime_meta.get("rating") or ""),
            "genres": anime_meta.get("genres") or [],
            "release_year": str(anime_meta.get("release_year") or ""),
            "status": status or str(anime_meta.get("status") or "airing"),
            "season_number": season_number,
            "season_title": str(anime_meta.get("season_title") or ""),
            "episode_number": str(ep_n),
            "servers": ep_data["servers"],
            "downloads": ep_data["downloads"],
            "merge_links": True,
            "trigger_telegram": True,
        }
        try:
            res = publish_episode_to_wp(base, key, payload)
            results.append(res)
            if log_cb:
                ep_url = res.get("episode_url") or ""
                log_cb(
                    f"🌐✅ نُشرت الحلقة {ep_n} من {anime_title} مباشرة على ووردبريس "
                    f"(سيرفرات: {res.get('servers_count', 0)}, تحميل: {res.get('downloads_count', 0)}) {ep_url}"
                )
        except Exception as exc:
            if log_cb:
                log_cb(f"❌ فشل النشر التلقائي للحلقة {ep_n} على ووردبريس: {exc}")
            results.append({"ok": False, "episode_number": ep_n, "error": str(exc)})
    return results


def publish_movie_to_wp(
    site_url: str,
    ingest_key: str,
    movie_meta: Dict[str, Any],
    bulk_text: str,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Publish a single anime movie directly to WordPress via `/wp-json/animerza/v1/ingest-movie`."""
    base, key = resolve_wp_credentials(site_url, ingest_key)
    if not base or not key:
        if log_cb:
            log_cb("ℹ️ النشر المباشر للفيلم متخطي (WP_SITE_URL أو WP_INGEST_KEY غير مضبوط).")
        return {"ok": False}

    parsed = parse_bulk_links(bulk_text)
    servers: List[Dict[str, str]] = []
    downloads: List[Dict[str, str]] = []
    for key_n in sorted(parsed):
        servers.extend(parsed[key_n].get("servers") or [])
        downloads.extend(parsed[key_n].get("downloads") or [])
    if not servers and not downloads:
        if log_cb:
            log_cb("⚠️ لا توجد روابط صالحة لنشر الفيلم على ووردبريس.")
        return {"ok": False}

    movie_title = str(movie_meta.get("movie_title") or movie_meta.get("title") or movie_meta.get("anime_title") or "").strip()
    payload: Dict[str, Any] = {
        "movie_id": int(movie_meta.get("movie_id") or 0),
        "movie_title": movie_title,
        "aliases": movie_meta.get("aliases") or [],
        "anilist_id": str(movie_meta.get("anilist_id") or ""),
        "poster_url": str(movie_meta.get("poster_url") or ""),
        "backdrop_url": str(movie_meta.get("backdrop_url") or ""),
        "rating": str(movie_meta.get("rating") or ""),
        "genres": movie_meta.get("genres") or [],
        "release_year": str(movie_meta.get("release_year") or ""),
        "duration": str(movie_meta.get("duration") or ""),
        "quality": str(movie_meta.get("quality") or "1080p"),
        "servers": servers,
        "downloads": downloads,
        "merge_links": True,
        "trigger_telegram": True,
    }
    url = f"{base}/wp-json/animerza/v1/ingest-movie"
    res = _wp_request(url, key, method="POST", payload=payload, timeout=45.0)
    if log_cb:
        log_cb(
            f"🎬✅ نُشر فيلم {movie_title} مباشرة على ووردبريس "
            f"(سيرفرات: {res.get('servers_count', 0)}, تحميل: {res.get('downloads_count', 0)}) {res.get('movie_url', '')}"
        )
    return res
