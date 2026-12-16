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
    """Fetch complete Monthly Plan (budget, limits, watchlist, old_queue) from WordPress or local fallback."""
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
        "watchlist": q["watchlist"],
        "old_queue": q["old_queue"],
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


def parse_nyaa_rss_xml(xml_text: str, preferred_quality: str = "1080p") -> List[Dict[str, Any]]:
    """Parse Nyaa RSS XML into sorted candidate single-episode entries."""
    root = ET.fromstring(xml_text)
    items: List[Dict[str, Any]] = []
    pref = (preferred_quality or "1080p").lower()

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
        # Skip multi-episode batch releases when scanning ongoing single releases
        if re.search(r"(?:\bbatch\b|complete|\d{1,3}\s*[-~]\s*\d{1,3})", title, re.I):
            continue
        ep_n = media_ops.extract_episode_number(title)
        if ep_n is None:
            continue
        if pref and pref not in title.lower():
            # Keep fallback if user didn't enforce strict quality filter
            if any(q in title.lower() for q in ("2160p", "1080p", "720p", "480p")):
                continue
        magnet = ""
        if info_hash:
            magnet = f"magnet:?xt=urn:btih:{info_hash}&dn={urllib.parse.quote_plus(title)}"
        items.append({
            "title": title,
            "episode": int(ep_n),
            "torrent_url": link,
            "magnet": magnet,
            "download_source": link if link.endswith(".torrent") or "/download/" in link else (magnet or link),
            "pub_date": pub_date,
            "info_hash": info_hash,
        })

    # Keep highest/newest entry per episode number
    by_ep: Dict[int, Dict[str, Any]] = {}
    for cand in items:
        ep = cand["episode"]
        if ep not in by_ep:
            by_ep[ep] = cand
    return [by_ep[k] for k in sorted(by_ep)]


def fetch_nyaa_candidates(item: Dict[str, Any], timeout: float = 20.0) -> List[Dict[str, Any]]:
    rss_url = build_nyaa_rss_url(item)
    if not rss_url:
        return []
    req = urllib.request.Request(rss_url, headers={"User-Agent": "AnimerzaRSS/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        xml_text = resp.read().decode("utf-8", errors="replace")
    return parse_nyaa_rss_xml(xml_text, preferred_quality=str(item.get("quality") or "1080p"))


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
        if site_url and ingest_key:
            try:
                st = wp_publisher.check_wp_status(
                    site_url, ingest_key,
                    anime_title=anime_title,
                    season_number=season_num,
                    anilist_id=str(entry.get("anilist_id") or ""),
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
                "anime_title": anime_title,
                "season_number": season_num,
                "episode_number": ep,
                "release_title": c["title"],
                "source": c["download_source"],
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
    """Return (provider_ui_label, api_key, model_name, base_url) prioritizing Gemini -> DeepSeek."""
    gemini_key = (os.environ.get("GEMINI_API_KEY") or str(secrets.get("GEMINI_API_KEY") or "")).strip()
    deepseek_key = (os.environ.get("DEEPSEEK_API_KEY") or str(secrets.get("DEEPSEEK_API_KEY") or "")).strip()
    if gemini_key:
        return "Gemini (AI Studio)", gemini_key, "gemini-4-hydrogen", ""
    if deepseek_key:
        return "DeepSeek (الأسرع + أرخص)", deepseek_key, "deepseek-flash", "https://api.deepseek.com"
    return "Gemini (AI Studio)", "", "gemini-4-hydrogen", ""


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
) -> Dict[str, Any]:
    """Run Mirai -> Gemini/DeepSeek -> NVENC burn -> Upload hosts -> Publish WordPress -> Cleanup."""
    import app as subber_app

    secrets, cfg = _resolve_runtime_secrets_and_settings()
    site_url, ingest_key = wp_publisher.resolve_wp_credentials()
    provider_label, api_key, llm_model, base_url = _pick_translation_config(secrets)

    season_label = f"Season {season_number}" if season_number > 1 else ""
    manifest: List[Dict[str, Any]] = []
    for vp in sorted(vids, key=media_ops.episode_sort_key):
        ep_n = media_ops.extract_episode_number(vp.name)
        manifest.append({
            "flow": "batch",
            "path": str(vp.resolve()),
            "name": vp.name,
            "size": vp.stat().st_size,
            "series": anime_title,
            "season_label": season_label,
            "ep_label": f"EP{int(ep_n)}" if ep_n is not None else vp.stem,
        })

    # 1. Prefetch Mirai human Arabic subtitles first; missing ones stay empty and auto-translate via Gemini->DeepSeek
    log_cb(f"🔎 [1/4] البحث عن ترجمة بشرية في ميراي لـ {anime_title} (S{season_number:02d})...")
    choices, mirai_notes = subber_app._mirai_prefetch(manifest, {})
    if mirai_notes:
        for note in mirai_notes[:8]:
            log_cb(f"   • {note}")

    final_state: Dict[str, Any] = {}
    gen_proc = subber_app.step_batch_process(
        batch_links="",
        series_name=anime_title,
        series_pick=subber_app.SERIES_NEW_OPT,
        style_preset="Celestial-Dragons (الأزرق الاحترافي)",
        wrap_mode="تقسيم متوازن بحد سطرين (الموصى به)",
        soften_exclaim=True,
        sub_mode="Auto (embedded sub -> Whisper if RAW)",
        whisper_model="large-v3-turbo",
        provider=provider_label,
        api_key=api_key,
        llm_model=llm_model,
        base_url=base_url,
        codec="h264_nvenc",
        cq=16,
        preset="p7",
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
    log_cb(f"🌐 [4/4] النشر المباشر على WordPress لـ {anime_title}...")
    wp_res = wp_publisher.publish_bulk_to_wp(
        site_url=site_url,
        ingest_key=ingest_key,
        anime_meta={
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

    return {"uploaded": status_box.get("state"), "published": wp_res, "episodes_done": len(manifest)}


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


def run_once(
    max_episodes: int = 12,
    self_stop: bool = False,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Execute one full headless pass: WP Plan + Budget Guard -> Ongoing RSS -> Old Seasons."""
    import time as _time_mod

    log = log_cb or (lambda m: print(m, flush=True))
    plan = load_live_plan(log_cb=log)
    if not plan.get("auto_enabled", True):
        log("⏸️ الأتمتة متوقفة حالياً من لوحة ووردبريس.")
        if self_stop:
            _try_self_stop_vast(log)
        return {"processed": 0, "reason": "disabled"}

    session_spent = 0.0
    if not _budget_has_headroom(plan, session_spent):
        log("🛑 تم الوصول للحد الأقصى للميزانية الشهرية — إيقاف المعالجة لحماية رصيدك.")
        if self_stop:
            _try_self_stop_vast(log)
        return {"processed": 0, "reason": "budget_exhausted"}

    watchlist = list(plan.get("watchlist") or [])
    old_queue = list(plan.get("old_queue") or [])
    plan_quals = tuple(int(q) for q in (plan.get("extra_qualities") or [720, 480]) if int(q) in (720, 480))
    eff_max_eps = min(int(max_episodes), max(1, int(plan.get("max_episodes_per_run") or max_episodes)))
    site_url, ingest_key = wp_publisher.resolve_wp_credentials()
    hourly_rate = _estimate_session_gpu_rate(plan)
    allow_r2_plan = bool(plan.get("enable_r2", False))

    processed_total = 0

    # A) Ongoing Nyaa RSS episodes
    pending_ongoing = find_pending_ongoing_releases(watchlist, site_url, ingest_key, log_cb=log)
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
        res = _process_video_files(
            vids=media_ops.download_season_batch(item["source"], None, str(cdir), log_cb=log),
            anime_title=anime_title,
            season_number=season_num,
            status_slug=item["status"],
            extra_qualities=item.get("extra_qualities") or plan_quals,
            anilist_id=item["anilist_id"],
            poster_url=item["poster_url"],
            log_cb=log,
            cleanup_after=True,
            allow_r2=allow_r2_plan,
        )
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

    # B) Old Seasons queue
    for job in old_queue:
        if processed_total >= eff_max_eps or not _budget_has_headroom(plan, session_spent):
            break
        if str(job.get("state") or "pending") in ("done", "skipped"):
            continue
        anime_title = str(job.get("title") or "").strip()
        season_num = max(1, int(job.get("season") or 1))
        src = str(job.get("source_link") or "").strip()
        if not anime_title or not src:
            job["state"] = "failed"
            save_queues(watchlist, old_queue, push_vault=True)
            continue

        job["state"] = "in_progress"
        save_queues(watchlist, old_queue, push_vault=True)

        published_set = set()
        if site_url and ingest_key:
            try:
                st = wp_publisher.check_wp_status(
                    site_url, ingest_key,
                    anime_title=anime_title,
                    season_number=season_num,
                    anilist_id=str(job.get("anilist_id") or ""),
                )
                for p_ep in st.get("published_episodes") or []:
                    try:
                        published_set.add(int(p_ep))
                    except Exception:
                        pass
            except Exception:
                pass

        try:
            t0_job = _time_mod.monotonic()
            raw_files = media_ops.list_torrent_files(src)
            t_files = [
                (int(idx), str(rel), int(sz))
                for idx, rel, sz in raw_files
                if Path(str(rel)).suffix.lower() in media_ops.VIDEO_EXTENSIONS
            ]
            t_files.sort(key=lambda t: media_ops.episode_sort_key(Path(t[1])))
            sel_indices: List[int] = []
            batch_limit = min(int(job.get("batch_size") or 12), max(1, eff_max_eps - processed_total))
            for idx_t, rel_t, _sz_t in t_files:
                ep_n = media_ops.extract_episode_number(Path(rel_t).name)
                if ep_n is not None and int(ep_n) in published_set:
                    continue
                sel_indices.append(idx_t)
                if len(sel_indices) >= batch_limit:
                    break

            if not sel_indices and t_files:
                job["state"] = "done"
                save_queues(watchlist, old_queue, push_vault=True)
                try:
                    wp_publisher.report_auto_plan(
                        site_url, ingest_key,
                        old_queue_updates=[{"id": job.get("id"), "state": "done"}],
                        event_log=f"اكتمل الموسم القديم {anime_title} S{season_num:02d}",
                    )
                except Exception:
                    pass
                log(f"✅ الموسم {anime_title} (S{season_num:02d}) مكتمل بالفعل على ووردبريس!")
                continue

            cdir = Path(os.environ.get("RUNPOD_RAW_ROOT", "/workspace/raw_cache")) / "_auto_old" / re.sub(r"[^A-Za-z0-9._-]+", "_", anime_title) / f"s{season_num}"
            cdir.mkdir(parents=True, exist_ok=True)
            vids = media_ops.download_season_batch(src, None, str(cdir), select_files=sel_indices or None, log_cb=log)
            res = _process_video_files(
                vids=vids,
                anime_title=anime_title,
                season_number=season_num,
                status_slug=str(job.get("status") or "completed"),
                extra_qualities=tuple(int(q) for q in (job.get("extra_qualities") or plan_quals) if int(q) in (720, 480)),
                anilist_id=str(job.get("anilist_id") or ""),
                poster_url=str(job.get("poster_url") or ""),
                log_cb=log,
                cleanup_after=True,
                allow_r2=allow_r2_plan,
            )
            ep_done = int(res.get("episodes_done", len(vids)))
            processed_total += ep_done
            shutil.rmtree(cdir, ignore_errors=True)

            remaining_eps = 0
            for idx_t, rel_t, _sz_t in t_files:
                ep_n = media_ops.extract_episode_number(Path(rel_t).name)
                if idx_t not in sel_indices and (ep_n is None or int(ep_n) not in published_set):
                    remaining_eps += 1
            job["state"] = "pending" if remaining_eps > 0 else "done"
            save_queues(watchlist, old_queue, push_vault=True)

            delta_usd = round(((_time_mod.monotonic() - t0_job) / 3600.0) * hourly_rate, 4)
            session_spent += delta_usd
            try:
                wp_publisher.report_auto_plan(
                    site_url, ingest_key,
                    spent_delta_usd=delta_usd,
                    old_queue_updates=[{"id": job.get("id"), "state": job["state"]}],
                    event_log=f"معالجة {ep_done} حلقة من {anime_title} S{season_num:02d} (${delta_usd:.3f})",
                )
            except Exception:
                pass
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


def main() -> int:
    parser = argparse.ArgumentParser(description="Animerza Automated Episode & Season Queue Worker")
    parser.add_argument("--once", action="store_true", help="Run one full pass over RSS + Old Seasons queue and exit")
    parser.add_argument("--max-episodes", type=int, default=12, help="Max episodes to process in one GPU wake session")
    parser.add_argument("--self-stop", action="store_true", help="Stop/destroy current Vast.ai instance when done")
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

    run_once(max_episodes=max(1, args.max_episodes), self_stop=args.self_stop)
    return 0


if __name__ == "__main__":
    sys.exit(main())
