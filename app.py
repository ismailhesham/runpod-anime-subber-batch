import hashlib
import html
import inspect
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import gradio as gr
from ippo_theme import THEME_HEAD, THEME_CSS, HEADER_HTML
import mirai_subs
import cost_tracker

from media_ops import (
    VIDEO_EXTENSIONS,
    _has_nvenc,
    burn_and_compress_native,
    burn_episode,
    qc_burned_episode,
    collect_episode_videos,
    download_season_batch,
    download_torrent_or_url,
    episode_sort_key,
    list_torrent_files,
    extract_episode_number,
    make_browser_preview,
    make_rar_archive,
    make_season_quality_zips,
    transcode_burned_variant,
    extract_card_frame,
    probe_video_info,
    branded_stem,
    clean_torrent_title,
    dotted_core,
    magnet_display_name,
    quality_token,
    split_anime_season_meta,
    torrent_episode_name,
    BRAND_TAG,
)
from cloud_uploaders import (
    r2_bucket_usage,
    upload_to_xfs_host,
    upload_to_cloudflare_r2,
    upload_to_pixeldrain,
    upload_to_gofile,
    upload_to_upfiles,
)
from subtitles_ai import (
    _glossary_dir,
    _glossary_slug,
    auto_align_subtitle_entries,
    auto_align_subtitle_to_audio,
    ensure_style_profile,
    extract_embedded_subtitle,
    learn_glossary_from_translation,
    load_or_extract_series_glossary,
    parse_source_subtitles,
    probe_embedded_subtitles,
    save_series_glossary,
    shift_subtitle_entries,
    transcribe_with_whisper,
    translate_entries,
    whisper_prompt_from_glossary,
    write_responsive_ass,
)

# رفع تيليجرام اختياري: لو الملف أو مكتبة telethon مش موجودين، الأداة تفضل شغالة عادي
try:
    import telegram_channel as tgchan
except Exception:
    tgchan = None

BASE_DIR = Path(__file__).resolve().parent
FONTS_DIR = BASE_DIR / "fonts"
LOGO_FILE = BASE_DIR / "assets" / "logo.png"
BATCH_SIZE = 10
STORAGE_ROOT = Path(os.environ.get("RUNPOD_OUTPUT_ROOT", "/workspace/outputs"))
RAW_CACHE_ROOT = Path(os.environ.get("RUNPOD_RAW_CACHE", "/workspace/raw_episodes"))
LEGACY_TEMP_ROOT = Path(os.environ.get("RUNPOD_TEMP_ROOT", "/workspace/tmp_downloads"))
SETTINGS_FILE = Path(os.environ.get("RUNPOD_SETTINGS_FILE", "/workspace/subber_settings.json"))

# المفاتيح مش بتتخزن في الريبو خالص.
# بتتقري بالترتيب: متغيرات البيئة ← /workspace/subber_secrets.json ← subber_secrets.json جنب الكود (متجاهَل في git).
_SECRETS_FILE = Path(os.environ.get("RUNPOD_SECRETS_FILE", "/workspace/subber_secrets.json"))
_LOCAL_SECRETS_FILE = BASE_DIR / "subber_secrets.json"
_SECRET_NAMES = (
    "DEEPSEEK_API_KEY",
    "DOODSTREAM_API_KEY",
    "MP4UPLOAD_API_KEY",
    "UQLOAD_API_KEY",
    "STREAMWISH_API_KEY",
    "FILEMOON_API_KEY",
    "PIXELDRAIN_API_KEY",
    "GOFILE_API_TOKEN",
    "UPFILES_API_KEY",
    "UPLOADY_API_KEY",
    "USERSDRIVE_API_KEY",
    "UP4EVER_API_KEY",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "R2_ACCOUNT_ID",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_BUCKET",
    "R2_PUBLIC_URL",
    "CF_VAULT_URL",
    "CF_VAULT_USER",
    "CF_VAULT_PASS",
)


def _load_secrets_file(path: Path) -> None:
    try:
        if path.is_file():
            for _k, _v in json.loads(path.read_text(encoding="utf-8")).items():
                if isinstance(_v, str) and _v.strip():
                    os.environ.setdefault(_k.strip(), _v.strip())
    except Exception:
        pass


for _sf in (_SECRETS_FILE, _LOCAL_SECRETS_FILE):
    _load_secrets_file(_sf)


def _persist_secrets(values: Dict[str, str]) -> None:
    """Save keys to /workspace/subber_secrets.json (chmod 600, outside git)."""
    try:
        cur: Dict[str, str] = {}
        if _SECRETS_FILE.is_file():
            try:
                cur = json.loads(_SECRETS_FILE.read_text(encoding="utf-8"))
            except Exception:
                cur = {}
        for k, v in values.items():
            v = (v or "").strip()
            if v:
                cur[k] = v
                os.environ[k] = v
        _SECRETS_FILE.parent.mkdir(parents=True, exist_ok=True)
        _SECRETS_FILE.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(_SECRETS_FILE, 0o600)
        except Exception:
            pass
    except Exception:
        pass


ensure_style_profile()


SERIES_NEW_OPT = "➕ أنمي جديد — اكتب الاسم بنفسك"
_REMOTE_SERIES_CACHE: Dict[str, Any] = {"ts": 0.0, "names": []}


def _resolve_series_name(selected_series: Any, typed_series: Any) -> str:
    sel = str(selected_series or "").strip()
    typed = str(typed_series or "").strip()
    if not sel or sel == SERIES_NEW_OPT:
        return typed
    return sel


def _build_naming_series(base_anime: str, season_label: str = "") -> str:
    b = (base_anime or "").strip()
    s = (season_label or "").strip()
    if not s:
        return b
    if not b:
        return s
    if b.casefold().endswith(s.casefold()):
        return b
    return f"{b} {s}".strip()


def _preview_naming_md(base_anime: str, season_label: str, selected_picks: Any, mapping: Any) -> str:
    b = (base_anime or "").strip() or "AnimeName"
    s = (season_label or "").strip()
    ep_lbl = "EP01"
    picks_list = list(selected_picks or [])
    if picks_list and isinstance(mapping, dict):
        first_val = picks_list[0]
        # Clean fallback number from choice value or sample ep
        m = re.search(r"EP0*(\d+)", str(first_val), re.I)
        if m:
            ep_lbl = f"EP{int(m.group(1))}"
    core = _build_naming_series(b, s)
    stem = branded_stem(f"{dotted_core(core) or 'Anime'}.{ep_lbl}", "1080p")
    return f"**4. معاينة التسمية النهائية (الأنمي ← الموسم ← الحلقة ← وسم الموقع في الآخر فقط):**\n`{stem}.mp4`"


def _fetch_remote_series_names(force: bool = False) -> List[str]:
    now_t = time.monotonic()
    if not force and (now_t - float(_REMOTE_SERIES_CACHE.get("ts", 0.0))) < 120.0:
        return list(_REMOTE_SERIES_CACHE.get("names") or [])

    names: List[str] = []
    # 1) Cloudflare Vault KV glossaries (auto-restores glossaries onto fresh pods)
    try:
        import vault_cli
        if force or not list(_glossary_dir().glob("*.json")):
            vault_cli.sync_glossaries_pull(_glossary_dir())
        for item in vault_cli.fetch_remote_series_list():
            if isinstance(item, dict) and str(item.get("series") or "").strip():
                names.append(str(item["series"]).strip())
    except Exception:
        pass

    # 2) Optional WordPress site REST anime list (if WP_SITE_URL is saved in settings/env)
    try:
        wp_url = os.environ.get("WP_SITE_URL", "").strip()
        if not wp_url and SETTINGS_FILE.is_file():
            wp_url = str(json.loads(SETTINGS_FILE.read_text(encoding="utf-8")).get("wp_site_url", "")).strip()
        if wp_url:
            import urllib.request as _ureq
            req = _ureq.Request(
                wp_url.rstrip("/") + "/wp-json/wp/v2/anime?per_page=100&_fields=title",
                headers={"User-Agent": "Animerza-Batch-Subber/1.0"},
            )
            with _ureq.urlopen(req, timeout=8) as resp:
                rows = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(rows, list):
                    for r in rows:
                        ttl = html.unescape(str(((r.get("title") or {}).get("rendered") or "")).strip())
                        if ttl:
                            names.append(ttl)
    except Exception:
        pass

    _REMOTE_SERIES_CACHE["ts"] = now_t
    _REMOTE_SERIES_CACHE["names"] = names
    return names


def list_saved_series(force_remote: bool = False) -> List[Tuple[str, str]]:
    """(label, value) choices for every saved per-series glossary + remote Vault/WordPress + local outputs."""
    out: List[Tuple[str, str]] = []
    known: set[str] = set()
    try:
        remote_names = _fetch_remote_series_names(force=force_remote)
    except Exception:
        remote_names = []

    try:
        gdir = _glossary_dir()
        if gdir.is_dir():
            files = sorted(gdir.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True)
            for fp in files:
                name = ""
                try:
                    data = json.loads(fp.read_text(encoding="utf-8"))
                    name = str(data.get("series", "")).strip()
                except Exception:
                    pass
                if not name:
                    name = fp.stem.replace("_", " ").strip().title()
                if name and name.casefold() not in known:
                    out.append((f"📚 {name}", name))
                    known.add(name.casefold())
    except Exception:
        pass
    for rname in remote_names:
        if rname and rname.casefold() not in known:
            out.append((f"☁️ {rname}", rname))
            known.add(rname.casefold())
    # Include the actual output library even when no glossary exists yet.
    if STORAGE_ROOT.is_dir():
        for folder in sorted(STORAGE_ROOT.iterdir(), key=lambda p: p.name.casefold()):
            if folder.is_dir() and not folder.name.startswith("_") and folder.name.casefold() not in known:
                out.append(("📁 " + folder.name, folder.name))
                known.add(folder.name.casefold())
    return out


def _default_series_pick() -> str:
    saved = list_saved_series()
    return saved[0][1] if saved else SERIES_NEW_OPT

def _rescue_legacy_tmp_downloads() -> None:
    RAW_CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    if not LEGACY_TEMP_ROOT.is_dir():
        return
    for vid in LEGACY_TEMP_ROOT.rglob("*"):
        if not vid.is_file() or vid.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        if vid.stat().st_size < 1024 * 1024 or any(vid.parent.glob("*.aria2")):
            continue
        dest_dir = RAW_CACHE_ROOT / f"rescued_{vid.parent.name}"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_file = dest_dir / vid.name
        if not dest_file.exists():
            try:
                shutil.move(str(vid), str(dest_file))
            except Exception:
                pass


_rescue_legacy_tmp_downloads()


def _grind_rank(overall: float) -> str:
    if overall >= 99.5:
        return "S+"
    if overall >= 80:
        return "S"
    if overall >= 60:
        return "A"
    if overall >= 40:
        return "B"
    if overall >= 20:
        return "C"
    return "D"


def render_progress_hud(
    pct: float = 0.0,
    badge: str = "HUNTER HUD · STANDBY",
    title: str = "جاهز — اختار الحلقات وحمّلها الأول",
    metric: str = "السرعة: — · المتبقي: —",
    detail: str = "الحلقات الخام والقواميس والموديلات محفوظة دائماً في /workspace",
    mode: str = "cyan",
    overall_pct: Optional[float] = None,
    grind_label: str = "",
) -> str:
    clamped = max(0.0, min(100.0, float(pct)))
    mode_cls = {"violet": "sb-mode-violet", "done": "sb-mode-done", "error": "sb-mode-error"}.get(mode, "")
    grind_html = ""
    if overall_pct is not None:
        ov = max(0.0, min(100.0, float(overall_pct)))
        rank = _grind_rank(ov)
        grind_html = f"""
        <div class="sb-grind">
            <div class="sb-grind-head">
                <span class="sb-rank-live" id="sb-rank-live">RANK {rank}</span>
                <span class="sb-grind-label">{html.escape(grind_label)}</span>
                <span class="sb-grind-sub">إجمالي الموسم {ov:.1f}%</span>
            </div>
            <div class="sb-prog-track">
                <div class="sb-prog-fill sb-fill-violet" style="width: {ov:.1f}%;"></div>
            </div>
        </div>
        """
    return f"""
    <div class="sb-prog-card {mode_cls}">
        <div class="sb-prog-top">
            <div>
                <div class="sb-prog-badge">{html.escape(badge)}</div>
                <div class="sb-prog-title">{html.escape(title)}</div>
            </div>
            <div class="sb-prog-pct">{clamped:.1f}%</div>
        </div>
        <div class="sb-prog-track">
            <div class="sb-prog-fill" style="width: {clamped:.1f}%;"></div>
        </div>
        <div class="sb-prog-meta">
            <span>⚡ {html.escape(metric)}</span>
            <span>📦 {html.escape(detail)}</span>
        </div>
        {grind_html}
    </div>
    """


def render_multi_hud(
    cards: List[Dict[str, Any]],
    queued: List[str],
    layout: str,
    done_n: int,
    fail_n: int,
    total: int,
    conc: int,
    warn: str = "",
) -> str:
    """لوحة تقدم متعددة الحلقات: كارت لكل حلقة شغالة (صورة + خطوة + شريط) بشكل شبكة أو صفوف.
    الشبكة = الشكل A، الصفوف = الشكل B."""
    ov = max(0.0, min(100.0, (done_n / max(1, total)) * 100.0))
    rank = _grind_rank(ov)
    warn_html = (
        f'<div style="margin-top:8px;font-size:12.5px;font-weight:700;color:var(--sb-amber);">⚠️ {html.escape(warn)}</div>'
        if warn else ""
    )
    head = f"""
    <div class="sb-prog-card sb-mode-violet" style="margin-bottom:12px;">
        <div class="sb-prog-top">
            <div>
                <div class="sb-prog-badge">MULTI GRIND · {conc}X</div>
                <div class="sb-prog-title">طحن الموسم: {done_n} من {total} حلقة خلصت{(' · ' + str(fail_n) + ' فشلت') if fail_n else ''}</div>
            </div>
            <div class="sb-prog-pct">{ov:.1f}%</div>
        </div>
        <div class="sb-prog-track"><div class="sb-prog-fill sb-fill-violet" style="width: {ov:.1f}%;"></div></div>
        <div class="sb-prog-meta"><span>🏆 RANK {rank}</span><span>⚡ {len(cards)} شغالة دلوقتي</span></div>
        {warn_html}
    </div>
    """

    def _card_html(c: Dict[str, Any], compact: bool = False) -> str:
        mode_cls = {"violet": "sb-mode-violet", "done": "sb-mode-done", "error": "sb-mode-error"}.get(c.get("mode", "cyan"), "")
        pct = max(0.0, min(100.0, float(c.get("pct", 0.0))))
        frame = c.get("frame") or ""
        if frame:
            thumb = f'<img src="data:image/jpeg;base64,{frame}" style="width:100%;aspect-ratio:16/9;object-fit:cover;border-radius:5px;border:1px solid rgba(56,189,248,0.25);display:block;">'
        else:
            thumb = (
                '<div style="width:100%;aspect-ratio:16/9;border-radius:5px;border:1px dashed rgba(56,189,248,0.3);'
                'background:#060B18;display:flex;align-items:center;justify-content:center;'
                'color:var(--sb-muted);font-size:12px;">الصورة هتظهر أول ما الحرق يبدأ</div>'
            )
        return f"""
        <div class="sb-prog-card {mode_cls}" style="margin:0;">
            {thumb}
            <div class="sb-prog-top" style="margin-top:8px;margin-bottom:4px;">
                <div>
                    <div class="sb-prog-badge">BURN · {html.escape(str(c.get('ep','')))}</div>
                    <div class="sb-prog-title">{html.escape(str(c.get('name','')))}</div>
                </div>
                <div style="font-family:'JetBrains Mono',monospace;font-weight:900;color:var(--sb-cyan-bright);direction:ltr;font-size:19px;">{pct:.1f}%</div>
            </div>
            <div class="sb-prog-track"><div class="sb-prog-fill" style="width:{pct:.1f}%;"></div></div>
            <div class="sb-prog-meta" style="margin-top:5px;"><span>⚡ {html.escape(str(c.get('step','')))}</span></div>
        </div>
        """

    queue_html = ""
    if queued:
        queue_html = (
            '<div style="margin-top:10px;font-size:12px;color:var(--sb-muted);">⏳ في الطابور: '
            + " · ".join(html.escape(q) for q in queued) + "</div>"
        )

    cards_joined = "".join(_card_html(c) for c in cards)
    if layout == "rows":
        body = f'<div style="display:flex;flex-direction:column;gap:10px;">{cards_joined}</div>'
    else:
        body = f'<div style="display:grid;grid-template-columns:repeat(3,1fr);gap:12px;">{cards_joined}</div>'
    return head + body + queue_html


def load_settings() -> Dict:
    for _sf_path in (_SECRETS_FILE, _LOCAL_SECRETS_FILE):
        _load_secrets_file(_sf_path)
    defaults = {
        "provider": "DeepSeek API (موصى به)",
        "llm_model": "deepseek-flash",
        "api_key": os.environ.get("DEEPSEEK_API_KEY", os.environ.get("GEMINI_API_KEY", "")),
        "base_url": "https://api.deepseek.com",
        "style_preset": "bleach_style",
        "wrap_mode": "sequential",
        "soften_exclaim": True,
        "dood_api_key": os.environ.get("DOODSTREAM_API_KEY", ""),
        "dood_mirror": os.environ.get("DOOD_MIRROR", "https://playmogo.com"),
        "mp4upload_api_key": os.environ.get("MP4UPLOAD_API_KEY", ""),
        "uqload_api_key": os.environ.get("UQLOAD_API_KEY", ""),
        "uqload_domain": os.environ.get("UQLOAD_DOMAIN", "https://uqload.cx"),
        "streamwish_api_key": os.environ.get("STREAMWISH_API_KEY", ""),
        "filemoon_api_key": os.environ.get("FILEMOON_API_KEY", ""),
        "pixeldrain_api_key": os.environ.get("PIXELDRAIN_API_KEY", ""),
        "gofile_api_token": os.environ.get("GOFILE_API_TOKEN", ""),
        "upfiles_api_key": os.environ.get("UPFILES_API_KEY", ""),
        "telegram_bot_token": os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        "telegram_chat_id": os.environ.get("TELEGRAM_CHAT_ID", ""),
        "r2_account_id": os.environ.get("R2_ACCOUNT_ID", ""),
        "r2_access_key_id": os.environ.get("R2_ACCESS_KEY_ID", ""),
        "r2_secret_access_key": os.environ.get("R2_SECRET_ACCESS_KEY", ""),
        "r2_bucket": os.environ.get("R2_BUCKET", ""),
        "r2_public_url": os.environ.get("R2_PUBLIC_URL", ""),
        "cf_vault_url": os.environ.get("CF_VAULT_URL", "https://animerza.marway831.workers.dev"),
        "cf_vault_user": os.environ.get("CF_VAULT_USER", ""),
        "cf_vault_pass": os.environ.get("CF_VAULT_PASS", ""),
        "batch_size": BATCH_SIZE,
        "extra_720p": True,
        "extra_480p": True,
        "disable_api_handoff": True,
        "codec": "h264_nvenc",
        "preset": "p6",
        "x265_preset": "slow",
        "cq": 18,
        "audio_bitrate": "copy",
        "concurrency": 10,
        "upload_concurrency": 5,
        "hosts": {},
        "queue_layout": "grid",
        "credit_translator": "",
        "credit_typesetter": "",
        "credit_encoder": "",
        "logo_position": "top-right",
        "logo_opacity": 0.47,
        "logo_scale": 0.115,
        "gpu_hourly_rate": None,
        "r2_monthly_budget": 10.0,
        "pod_storage_usd_month": 0.0,
    }
    if SETTINGS_FILE.is_file():
        try:
            saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            defaults.update({k: v for k, v in saved.items() if v is not None})
        except Exception:
            pass
    # ترحيل إجباري: ديب سيك فلاش بدل البرو (توفير استهلاك التوكنز)
    if defaults.get("llm_model") == "deepseek-v4-pro":
        defaults["llm_model"] = "deepseek-flash"
    # الكوديك بقى ثابت H.264 بكرت الشاشة (مفيش اختيار في الواجهة)
    defaults["codec"] = "h264_nvenc"
    if tgchan:
        try:
            _bcfg = tgchan.bot_load_config()
            if not defaults.get("telegram_bot_token") and _bcfg.get("bot_token"):
                defaults["telegram_bot_token"] = _bcfg["bot_token"]
            if not defaults.get("telegram_chat_id") and _bcfg.get("chat_id"):
                defaults["telegram_chat_id"] = _bcfg["chat_id"]
        except Exception:
            pass
    return defaults


HOST_KEY_PAIRS = [
    ("Cloudflare R2 (مباشر للمشغل)", "r2"),
    ("Dood / Playmogo", "dood"),
    ("Mp4upload", "mp4upload"),
    ("Streamwish", "streamwish"),
    ("Filemoon", "filemoon"),
    ("Pixeldrain", "pixeldrain"),
    ("GoFile", "gofile"),
    ("UpFiles", "upfiles"),
    ("Uqload", "uqload"),
]


def _r2_has_creds(c: Dict[str, Any]) -> bool:
    return all(
        str(c.get(k, "") or "").strip()
        for k in ("r2_account_id", "r2_access_key_id", "r2_secret_access_key", "r2_bucket", "r2_public_url")
    )


def _resolve_hosts_state(c: Dict[str, Any]) -> Tuple[Dict[str, bool], List[str]]:
    saved_h = c.get("hosts") if isinstance(c.get("hosts"), dict) else {}
    r2_ready = _r2_has_creds(c)
    by_key = {
        hk: bool(saved_h.get(hk, hk in ("dood", "mp4upload") or (hk == "r2" and r2_ready)))
        for _, hk in HOST_KEY_PAIRS
    }
    if r2_ready and not c.get("r2_defaulted"):
        by_key["r2"] = True
    ap_list = [lbl for lbl, hk in HOST_KEY_PAIRS if by_key.get(hk)]
    return by_key, ap_list


def save_upload_keys(
    dood_key_v: str, dood_mirror_v: str,
    mp4_key_v: str, uq_key_v: str, uq_dom_v: str,
    sw_key_v: str, fm_key_v: str, px_key_v: str, gf_tok_v: str,
    deepseek_key_v: str = "",
    upfiles_key_v: str = "",
    tg_bot_token_v: str = "",
    tg_bot_chat_id_v: str = "",
    r2_acct_v: Optional[str] = None,
    r2_ak_v: Optional[str] = None,
    r2_sk_v: Optional[str] = None,
    r2_bkt_v: Optional[str] = None,
    r2_pub_v: Optional[str] = None,
) -> str:
    cur: Dict[str, Any] = {}
    if SETTINGS_FILE.is_file():
        try:
            cur = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except Exception:
            cur = {}
    cur["dood_mirror"] = (dood_mirror_v or "").strip() or "https://playmogo.com"
    cur["uqload_domain"] = (uq_dom_v or "").strip() or "https://uqload.cx"
    if (tg_bot_token_v or "").strip():
        cur["telegram_bot_token"] = tg_bot_token_v.strip()
    if (tg_bot_chat_id_v or "").strip():
        cur["telegram_chat_id"] = tg_bot_chat_id_v.strip()
    if r2_bkt_v is not None and r2_bkt_v.strip():
        cur["r2_bucket"] = r2_bkt_v.strip()
    if r2_pub_v is not None and r2_pub_v.strip():
        cur["r2_public_url"] = r2_pub_v.strip().rstrip("/")
    secrets_payload = {
        "DOODSTREAM_API_KEY": dood_key_v,
        "MP4UPLOAD_API_KEY": mp4_key_v,
        "UQLOAD_API_KEY": uq_key_v,
        "STREAMWISH_API_KEY": sw_key_v,
        "FILEMOON_API_KEY": fm_key_v,
        "PIXELDRAIN_API_KEY": px_key_v,
        "GOFILE_API_TOKEN": gf_tok_v,
        "UPFILES_API_KEY": upfiles_key_v,
        "TELEGRAM_BOT_TOKEN": tg_bot_token_v,
        "TELEGRAM_CHAT_ID": tg_bot_chat_id_v,
    }
    for _ek, _ev in (
        ("R2_ACCOUNT_ID", r2_acct_v),
        ("R2_ACCESS_KEY_ID", r2_ak_v),
        ("R2_SECRET_ACCESS_KEY", r2_sk_v),
        ("R2_BUCKET", r2_bkt_v),
        ("R2_PUBLIC_URL", r2_pub_v),
    ):
        if _ev is not None:
            secrets_payload[_ek] = _ev
    if (deepseek_key_v or "").strip():
        secrets_payload["DEEPSEEK_API_KEY"] = deepseek_key_v
    _persist_secrets(secrets_payload)
    r2_ready_now = all(
        str(secrets_payload.get(ek, "") or os.environ.get(ek, "")).strip()
        for ek in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET", "R2_PUBLIC_URL")
    )
    if r2_ready_now and not cur.get("r2_defaulted"):
        hosts_cur = dict(cur.get("hosts") or {}) if isinstance(cur.get("hosts"), dict) else {}
        hosts_cur["r2"] = True
        cur["hosts"] = hosts_cur
        cur["r2_defaulted"] = True
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    if tgchan and (tg_bot_token_v or "").strip():
        try:
            tgchan.bot_save_config(tg_bot_token_v, tg_bot_chat_id_v)
        except Exception:
            pass
    return "✅ تم حفظ جميع المفاتيح والدومينات محلياً في /workspace/subber_secrets.json."


def _cf_vault_call(vault_url: str, vault_user: str, vault_pass: str, action: str, keys: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    url = (vault_url or "").strip()
    if not url:
        raise ValueError("اكتب رابط Cloudflare Worker الأول.")
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    user_s = (vault_user or "").strip()
    pass_s = str(vault_pass or "")
    if not user_s or not pass_s:
        raise ValueError("اكتب اسم المستخدم وكلمة السر بتوع Cloudflare Worker.")
    payload: Dict[str, Any] = {"action": action, "username": user_s, "password": pass_s}
    if keys is not None:
        payload["keys"] = keys
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "AnimeSubber/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        try:
            err_json = json.loads(err_body)
            raise RuntimeError(err_json.get("error") or f"HTTP {exc.code}")
        except Exception:
            raise RuntimeError(f"Cloudflare HTTP {exc.code}: {err_body[:160]}")
    if not data.get("ok"):
        raise RuntimeError(data.get("error") or "Cloudflare Vault error")
    return data


def _recall_tuple(msg: str):
    c = load_settings()
    if _r2_has_creds(c) and not c.get("r2_defaulted"):
        try:
            cur_s = json.loads(SETTINGS_FILE.read_text(encoding="utf-8")) if SETTINGS_FILE.is_file() else {}
        except Exception:
            cur_s = {}
        hosts_cur = dict(cur_s.get("hosts") or {}) if isinstance(cur_s.get("hosts"), dict) else {}
        hosts_cur["r2"] = True
        cur_s["hosts"] = hosts_cur
        cur_s["r2_defaulted"] = True
        try:
            SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            SETTINGS_FILE.write_text(json.dumps(cur_s, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        c["hosts"] = hosts_cur
        c["r2_defaulted"] = True
    by_key, ap_list = _resolve_hosts_state(c)
    return (
        c.get("dood_api_key", ""),
        c.get("dood_mirror", "https://playmogo.com"),
        c.get("mp4upload_api_key", ""),
        c.get("uqload_api_key", ""),
        c.get("uqload_domain", "https://uqload.cx"),
        c.get("streamwish_api_key", ""),
        c.get("filemoon_api_key", ""),
        c.get("pixeldrain_api_key", ""),
        c.get("gofile_api_token", ""),
        c.get("api_key", ""),
        c.get("upfiles_api_key", ""),
        c.get("telegram_bot_token", ""),
        c.get("telegram_chat_id", ""),
        c.get("r2_account_id", ""),
        c.get("r2_access_key_id", ""),
        c.get("r2_secret_access_key", ""),
        c.get("r2_bucket", ""),
        c.get("r2_public_url", ""),
        c.get("cf_vault_url", "https://animerza.marway831.workers.dev"),
        c.get("cf_vault_user", ""),
        c.get("cf_vault_pass", ""),
        msg,
        gr.update(value=by_key["r2"]),
        gr.update(value=ap_list),
    )


def recall_all_keys():
    """Auto-load saved keys from /workspace/subber_secrets.json, RunPod Env Vars, or Cloudflare Worker."""
    c = load_settings()
    has_api = any(str(c.get(k, "")).strip() for k in (
        "dood_api_key", "mp4upload_api_key", "uqload_api_key",
        "streamwish_api_key", "filemoon_api_key", "api_key", "r2_access_key_id",
    ))
    if not has_api and c.get("cf_vault_url") and c.get("cf_vault_user") and c.get("cf_vault_pass"):
        try:
            return cf_vault_pull(c["cf_vault_url"], c["cf_vault_user"], c["cf_vault_pass"])
        except Exception:
            pass
    c = load_settings()
    found_n = sum(1 for k in (
        c.get("dood_api_key", ""), c.get("mp4upload_api_key", ""), c.get("uqload_api_key", ""),
        c.get("streamwish_api_key", ""), c.get("filemoon_api_key", ""), c.get("pixeldrain_api_key", ""),
        c.get("gofile_api_token", ""), c.get("api_key", ""), c.get("telegram_bot_token", ""),
        c.get("r2_access_key_id", ""),
    ) if str(k or "").strip())
    msg = f"✅ تم استدعاء {found_n} مفاتيح تلقائياً من الذاكرة الدائمة / متغيرات البيئة." if found_n else "ℹ️ مفيش مفاتيح محفوظة لسه — اكتب رابط Cloudflare Worker + اليوزر والباسورد ودوس استدعاء، أو اكتب مفاتيحك واحفظها."
    return _recall_tuple(msg)


def cf_vault_pull(vault_url: str, vault_user: str, vault_pass: str):
    try:
        res = _cf_vault_call(vault_url, vault_user, vault_pass, "get")
        keys = res.get("keys") or {}
        if not isinstance(keys, dict) or not keys:
            _persist_secrets({"CF_VAULT_URL": vault_url, "CF_VAULT_USER": vault_user, "CF_VAULT_PASS": vault_pass})
            return _recall_tuple("⚠️ اتصلت بـ Cloudflare بنجاح، لكن الخزنة لسه فاضية — اكتب مفاتيحك واضغط «حفظ ورفع على Cloudflare» أول مرة.")
        clean = {str(k).strip(): str(v).strip() for k, v in keys.items() if isinstance(v, str) and v.strip()}
        clean["CF_VAULT_URL"] = (vault_url or "").strip()
        clean["CF_VAULT_USER"] = (vault_user or "").strip()
        clean["CF_VAULT_PASS"] = str(vault_pass or "")
        _persist_secrets(clean)
        cur_s = load_settings()
        save_upload_keys(
            clean.get("DOODSTREAM_API_KEY", cur_s.get("dood_api_key", "")),
            clean.get("DOOD_MIRROR", cur_s.get("dood_mirror", "https://playmogo.com")),
            clean.get("MP4UPLOAD_API_KEY", cur_s.get("mp4upload_api_key", "")),
            clean.get("UQLOAD_API_KEY", cur_s.get("uqload_api_key", "")),
            clean.get("UQLOAD_DOMAIN", cur_s.get("uqload_domain", "https://uqload.cx")),
            clean.get("STREAMWISH_API_KEY", cur_s.get("streamwish_api_key", "")),
            clean.get("FILEMOON_API_KEY", cur_s.get("filemoon_api_key", "")),
            clean.get("PIXELDRAIN_API_KEY", cur_s.get("pixeldrain_api_key", "")),
            clean.get("GOFILE_API_TOKEN", cur_s.get("gofile_api_token", "")),
            clean.get("DEEPSEEK_API_KEY", cur_s.get("api_key", "")),
            clean.get("UPFILES_API_KEY", cur_s.get("upfiles_api_key", "")),
            clean.get("TELEGRAM_BOT_TOKEN", cur_s.get("telegram_bot_token", "")),
            clean.get("TELEGRAM_CHAT_ID", cur_s.get("telegram_chat_id", "")),
            clean.get("R2_ACCOUNT_ID", cur_s.get("r2_account_id", "")),
            clean.get("R2_ACCESS_KEY_ID", cur_s.get("r2_access_key_id", "")),
            clean.get("R2_SECRET_ACCESS_KEY", cur_s.get("r2_secret_access_key", "")),
            clean.get("R2_BUCKET", cur_s.get("r2_bucket", "")),
            clean.get("R2_PUBLIC_URL", cur_s.get("r2_public_url", "")),
        )
        try:
            _auto_cfg = json.loads(SETTINGS_FILE.read_text(encoding="utf-8")) if SETTINGS_FILE.is_file() else {}
            if not isinstance(_auto_cfg, dict):
                _auto_cfg = {}
            for _rk, _sk in (
                ("WP_SITE_URL", "wp_site_url"),
                ("NYAA_WATCHLIST_JSON", "nyaa_watchlist_json"),
                ("AUTO_OLD_QUEUE_JSON", "auto_old_queue_json"),
            ):
                if clean.get(_rk):
                    _auto_cfg[_sk] = clean[_rk]
            SETTINGS_FILE.write_text(json.dumps(_auto_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        return _recall_tuple(f"☁️✅ تم استدعاء {len(keys)} مفتاح من Cloudflare Worker بنجاح وحفظها على البود!")
    except Exception as exc:
        return _recall_tuple(f"❌ فشل الاستدعاء من Cloudflare: {exc}")


def cf_vault_push(
    vault_url: str, vault_user: str, vault_pass: str,
    dood_k: str, dood_m: str, mp4_k: str, uq_k: str, uq_d: str,
    sw_k: str, fm_k: str, px_k: str, gf_t: str, ds_k: str, uf_k: str = "",
    tg_bt: str = "", tg_cid: str = "",
    r2_acct: str = "", r2_ak: str = "", r2_sk: str = "", r2_bkt: str = "", r2_pub: str = "",
) -> str:
    try:
        save_upload_keys(
            dood_k, dood_m, mp4_k, uq_k, uq_d, sw_k, fm_k, px_k, gf_t, ds_k, uf_k, tg_bt, tg_cid,
            r2_acct, r2_ak, r2_sk, r2_bkt, r2_pub,
        )
        _persist_secrets({"CF_VAULT_URL": vault_url, "CF_VAULT_USER": vault_user, "CF_VAULT_PASS": vault_pass})
        c = load_settings()
        payload_keys = {
            "DEEPSEEK_API_KEY": c.get("api_key", ""),
            "DOODSTREAM_API_KEY": c.get("dood_api_key", ""),
            "DOOD_MIRROR": c.get("dood_mirror", "https://playmogo.com"),
            "MP4UPLOAD_API_KEY": c.get("mp4upload_api_key", ""),
            "UQLOAD_API_KEY": c.get("uqload_api_key", ""),
            "UQLOAD_DOMAIN": c.get("uqload_domain", "https://uqload.cx"),
            "STREAMWISH_API_KEY": c.get("streamwish_api_key", ""),
            "FILEMOON_API_KEY": c.get("filemoon_api_key", ""),
            "PIXELDRAIN_API_KEY": c.get("pixeldrain_api_key", ""),
            "GOFILE_API_TOKEN": c.get("gofile_api_token", ""),
            "UPFILES_API_KEY": c.get("upfiles_api_key", ""),
            "TELEGRAM_BOT_TOKEN": c.get("telegram_bot_token", ""),
            "TELEGRAM_CHAT_ID": c.get("telegram_chat_id", ""),
            "R2_ACCOUNT_ID": c.get("r2_account_id", ""),
            "R2_ACCESS_KEY_ID": c.get("r2_access_key_id", ""),
            "R2_SECRET_ACCESS_KEY": c.get("r2_secret_access_key", ""),
            "R2_BUCKET": c.get("r2_bucket", ""),
            "R2_PUBLIC_URL": c.get("r2_public_url", ""),
            "WP_SITE_URL": c.get("wp_site_url", ""),
            "NYAA_WATCHLIST_JSON": c.get("nyaa_watchlist_json", ""),
            "AUTO_OLD_QUEUE_JSON": c.get("auto_old_queue_json", ""),
        }
        try:
            if SECRETS_FILE.is_file():
                _sec_cur = json.loads(SECRETS_FILE.read_text(encoding="utf-8"))
                if isinstance(_sec_cur, dict):
                    for _ak in ("GEMINI_API_KEY", "WP_INGEST_KEY", "VAST_API_KEY"):
                        if str(_sec_cur.get(_ak) or "").strip():
                            payload_keys[_ak] = str(_sec_cur[_ak]).strip()
        except Exception:
            pass
        payload_keys = {k: str(v).strip() for k, v in payload_keys.items() if str(v or "").strip()}
        res = _cf_vault_call(vault_url, vault_user, vault_pass, "set", keys=payload_keys)
        return f"☁️✅ تم حفظ وتشفير {res.get('saved', len(payload_keys))} مفتاح في Cloudflare Worker KV بنجاح!"
    except Exception as exc:
        return f"❌ فشل الحفظ على Cloudflare: {exc}"


def import_secrets_json(file_obj):
    if not file_obj:
        return _recall_tuple("⚠️ اختار ملف subber_secrets.json الأول.")
    try:
        raw = json.loads(Path(str(file_obj)).read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("ملف غير صالح")
        payload = {str(k).strip(): str(v).strip() for k, v in raw.items() if isinstance(v, str) and v.strip()}
        if payload:
            _persist_secrets(payload)
            cur_s = load_settings()
            save_upload_keys(
                payload.get("DOODSTREAM_API_KEY", cur_s.get("dood_api_key", "")),
                payload.get("DOOD_MIRROR", cur_s.get("dood_mirror", "https://playmogo.com")),
                payload.get("MP4UPLOAD_API_KEY", cur_s.get("mp4upload_api_key", "")),
                payload.get("UQLOAD_API_KEY", cur_s.get("uqload_api_key", "")),
                payload.get("UQLOAD_DOMAIN", cur_s.get("uqload_domain", "https://uqload.cx")),
                payload.get("STREAMWISH_API_KEY", cur_s.get("streamwish_api_key", "")),
                payload.get("FILEMOON_API_KEY", cur_s.get("filemoon_api_key", "")),
                payload.get("PIXELDRAIN_API_KEY", cur_s.get("pixeldrain_api_key", "")),
                payload.get("GOFILE_API_TOKEN", cur_s.get("gofile_api_token", "")),
                payload.get("DEEPSEEK_API_KEY", cur_s.get("api_key", "")),
                payload.get("UPFILES_API_KEY", cur_s.get("upfiles_api_key", "")),
                payload.get("TELEGRAM_BOT_TOKEN", cur_s.get("telegram_bot_token", "")),
                payload.get("TELEGRAM_CHAT_ID", cur_s.get("telegram_chat_id", "")),
                payload.get("R2_ACCOUNT_ID", cur_s.get("r2_account_id", "")),
                payload.get("R2_ACCESS_KEY_ID", cur_s.get("r2_access_key_id", "")),
                payload.get("R2_SECRET_ACCESS_KEY", cur_s.get("r2_secret_access_key", "")),
                payload.get("R2_BUCKET", cur_s.get("r2_bucket", "")),
                payload.get("R2_PUBLIC_URL", cur_s.get("r2_public_url", "")),
            )
        return _recall_tuple("✅ تم استيراد وحفظ كل المفاتيح من الملف بنجاح!")
    except Exception as exc:
        return _recall_tuple(f"❌ فشل استيراد الملف: {exc}")


def export_secrets_package(
    dood_k: str, dood_m: str, mp4_k: str, uq_k: str, uq_d: str,
    sw_k: str, fm_k: str, px_k: str, gf_t: str, ds_k: str, uf_k: str = "",
    tg_bt: str = "", tg_cid: str = "",
    r2_acct: str = "", r2_ak: str = "", r2_sk: str = "", r2_bkt: str = "", r2_pub: str = "",
):
    save_upload_keys(
        dood_k, dood_m, mp4_k, uq_k, uq_d, sw_k, fm_k, px_k, gf_t, ds_k, uf_k, tg_bt, tg_cid,
        r2_acct, r2_ak, r2_sk, r2_bkt, r2_pub,
    )
    c = load_settings()
    env_pairs = [
        ("DEEPSEEK_API_KEY", c.get("api_key", "")),
        ("DOODSTREAM_API_KEY", c.get("dood_api_key", "")),
        ("DOOD_MIRROR", c.get("dood_mirror", "https://playmogo.com")),
        ("MP4UPLOAD_API_KEY", c.get("mp4upload_api_key", "")),
        ("UQLOAD_API_KEY", c.get("uqload_api_key", "")),
        ("UQLOAD_DOMAIN", c.get("uqload_domain", "https://uqload.cx")),
        ("STREAMWISH_API_KEY", c.get("streamwish_api_key", "")),
        ("FILEMOON_API_KEY", c.get("filemoon_api_key", "")),
        ("PIXELDRAIN_API_KEY", c.get("pixeldrain_api_key", "")),
        ("GOFILE_API_TOKEN", c.get("gofile_api_token", "")),
        ("UPFILES_API_KEY", c.get("upfiles_api_key", "")),
        ("TELEGRAM_BOT_TOKEN", c.get("telegram_bot_token", "")),
        ("TELEGRAM_CHAT_ID", c.get("telegram_chat_id", "")),
        ("R2_ACCOUNT_ID", c.get("r2_account_id", "")),
        ("R2_ACCESS_KEY_ID", c.get("r2_access_key_id", "")),
        ("R2_SECRET_ACCESS_KEY", c.get("r2_secret_access_key", "")),
        ("R2_BUCKET", c.get("r2_bucket", "")),
        ("R2_PUBLIC_URL", c.get("r2_public_url", "")),
    ]
    env_txt = "\n".join(f"{k}={v}" for k, v in env_pairs if str(v or "").strip())
    export_path = _SECRETS_FILE if _SECRETS_FILE.is_file() else _LOCAL_SECRETS_FILE
    try:
        data_out = {k: str(v).strip() for k, v in env_pairs if str(v or "").strip()}
        export_path.parent.mkdir(parents=True, exist_ok=True)
        export_path.write_text(json.dumps(data_out, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    return (
        gr.update(value=str(export_path), visible=export_path.is_file()),
        gr.update(value=env_txt, visible=True),
        "📤 تم تجهيز ملف `subber_secrets.json` ومتغيرات RunPod بالأسفل — احفظهم مرة واحدة عشان تستدعيهم في أي بود جديد.",
    )


def save_batch_size_pref(val) -> None:
    try:
        bsz = max(1, min(24, int(val or BATCH_SIZE)))
        cur: Dict[str, Any] = {}
        if SETTINGS_FILE.is_file():
            cur = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        cur["batch_size"] = bsz
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def save_extra_qualities_pref(q720: bool, q480: bool) -> None:
    try:
        cur: Dict[str, Any] = {}
        if SETTINGS_FILE.is_file():
            cur = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        cur["extra_720p"] = bool(q720)
        cur["extra_480p"] = bool(q480)
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def save_disable_api_pref(val: bool) -> None:
    try:
        cur: Dict[str, Any] = {}
        if SETTINGS_FILE.is_file():
            cur = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        cur["disable_api_handoff"] = bool(val)
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def save_cost_prefs(gpu_rate: Any, r2_budget: Any, pod_storage: Any) -> None:
    try:
        cur: Dict[str, Any] = {}
        if SETTINGS_FILE.is_file():
            cur = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        if gpu_rate is not None and str(gpu_rate).strip() != "":
            cur["gpu_hourly_rate"] = max(0.0, float(gpu_rate))
        if r2_budget is not None and str(r2_budget).strip() != "":
            cur["r2_monthly_budget"] = max(0.0, float(r2_budget))
        if pod_storage is not None and str(pod_storage).strip() != "":
            cur["pod_storage_usd_month"] = max(0.0, float(pod_storage))
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def save_speed_prefs(conc_v, preset_v: str) -> None:
    try:
        cur: Dict[str, Any] = {}
        if SETTINGS_FILE.is_file():
            cur = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        cur["concurrency"] = max(1, min(24, int(conc_v or 10)))
        cur["preset"] = str(preset_v or "p5")
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def save_upload_conc_pref(val) -> None:
    try:
        uconc = max(1, min(10, int(val or 5)))
        cur: Dict[str, Any] = {}
        if SETTINGS_FILE.is_file():
            cur = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        cur["upload_concurrency"] = uconc
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def save_hosts_pref(
    d_on: bool, m_on: bool, u_on: bool, s_on: bool, f_on: bool,
    p_on: bool, g_on: bool, uf_on: bool, tg_bot_on: bool,
    r2_on: bool = False,
) -> None:
    try:
        cur: Dict[str, Any] = {}
        if SETTINGS_FILE.is_file():
            cur = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        cur["hosts"] = {
            "r2": bool(r2_on),
            "dood": bool(d_on),
            "mp4upload": bool(m_on),
            "uqload": bool(u_on),
            "streamwish": bool(s_on),
            "filemoon": bool(f_on),
            "pixeldrain": bool(p_on),
            "gofile": bool(g_on),
            "upfiles": bool(uf_on),
            "tg_bot": bool(tg_bot_on),
        }
        if _r2_has_creds(load_settings()):
            cur["r2_defaulted"] = True
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _desktop_6080_status_text(job_state: Optional[Dict] = None) -> str:
    vnc_file = Path("/workspace/.vnc_login")
    pw = ""
    try:
        if vnc_file.is_file():
            pw = vnc_file.read_text(encoding="utf-8").strip()
    except Exception:
        pw = ""
    folder = (job_state or {}).get("folder") or str(STORAGE_ROOT)
    return (
        f"📁 **مسار ملفات الحلقات على البود (للاختيار في متصفح Chrome على بورت 6080):**\n"
        f"`{folder}`\n\n"
        f"🔑 **باسورد بورت 6080 (noVNC):** `{pw or 'شغّل run.sh لتوليده أو افتح /workspace/.vnc_login'}`\n\n"
        "💡 افتح **RunPod ← Connect ← HTTP Service [Port 6080]** وسجّل بالباسورد ده عشان ترفع يدوياً من Chrome على أي موقع!"
    )


def launch_desktop_6080_browser(job_state: Optional[Dict] = None) -> str:
    folder = (job_state or {}).get("folder") or str(STORAGE_ROOT)
    if not Path(folder).is_dir():
        folder = str(STORAGE_ROOT)
    urls = [
        f"file://{folder}",
        "http://localhost:5050",
        "https://playmogo.com",
        "https://www.mp4upload.com",
        "https://uqload.cx",
        "https://byse.sx",
        "https://upfiles.com",
        "https://gofile.io",
        "https://pixeldrain.com",
    ]
    if shutil.which("google-chrome"):
        try:
            env = dict(os.environ, DISPLAY=":99")
            subprocess.Popen(
                [
                    "google-chrome",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--user-data-dir=/workspace/chrome_profile",
                    *urls,
                ],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return "✅ تم فتح مجلد الحلقات + مواقع الرفع جوه Chrome على بورت 6080!\n\n" + _desktop_6080_status_text(job_state)
        except Exception as exc:
            return f"⚠️ تعذر فتح Chrome تلقائياً ({exc}). افتح بورت 6080 يدوياً.\n\n" + _desktop_6080_status_text(job_state)
    return "ℹ️ Google Chrome مش متثبت محلياً — تقدر تفتح بورت 6080 بعد ما تشغيل setup.sh على RunPod.\n\n" + _desktop_6080_status_text(job_state)


def step_save_manual_sub(series_name_val: str, ep_num, file_obj) -> str:
    """يحفظ ملف الترجمة المترجم يدوياً في المكان اللي وضع الموسم بيتراقبه.
    الحلقة اليدوية تلقطه وتكمل لوحدها — حتى لو الأداة شغالة دلوقتي."""
    if not file_obj:
        return "⚠️ اختر ملف الترجمة الأول."
    try:
        gi = int(ep_num)
    except Exception:
        return "⚠️ رقم الحلقة مش واضح."
    if gi < 1:
        return "⚠️ رقم الحلقة لازم يكون 1 أو أكتر."
    src_path = getattr(file_obj, "name", None) or str(file_obj)
    ext = Path(src_path).suffix.lower()
    if ext not in (".srt", ".ass"):
        return "⚠️ الملف لازم يكون SRT أو ASS."
    try:
        series_safe_m = _safe_name((series_name_val or "").strip() or "Anime_Season")
        d = RAW_CACHE_ROOT / "_manual_subs" / series_safe_m
        d.mkdir(parents=True, exist_ok=True)
        dest = d / f"EP{gi}{ext}"
        shutil.copy2(src_path, str(dest))
        return f"✅ ملف الحلقة {gi} محفوظ ({dest.name}) — الأداة هتلقطه وتكمّل لوحدها لو شغالة."
    except Exception as exc:
        return f"❌ تعذر حفظ الملف: {exc}"


def _on_provider_change(prov: str) -> Tuple[Any, Any]:
    if "DeepSeek" in prov:
        return gr.update(value="deepseek-flash"), gr.update(value="https://api.deepseek.com")
    if "Gemini" in prov:
        return gr.update(value="gemini-3.8-flash"), gr.update(value="")
    return gr.update(value="deepseek-flash"), gr.update(value="http://localhost:8000/v1")


def _provider_key(prov_label: str) -> str:
    if "Gemini" in (prov_label or ""):
        return "gemini"
    if "DeepSeek" in (prov_label or ""):
        return "deepseek"
    return "openai"


def _safe_name(name: str) -> str:
    cleaned = re.sub(r"[^\w\-. ]+", "_", (name or "").strip())
    return cleaned or time.strftime("Episode_%Y%m%d_%H%M%S")


def _ms_fmt(ms: int) -> str:
    s_tot = max(0.0, int(ms) / 1000.0)
    m = int(s_tot // 60)
    s = s_tot - m * 60
    return f"{m:02d}:{s:05.2f}"


RUN_LOG_FILE = STORAGE_ROOT / "_logs" / "hunter_log.txt"


def _append_disk_log(line: str) -> None:
    try:
        RUN_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(RUN_LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def list_local_outputs() -> List[str]:
    try:
        if not STORAGE_ROOT.exists():
            return []
        mp4s = sorted(STORAGE_ROOT.rglob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
        return [str(p) for p in mp4s if not p.name.endswith("_preview.mp4")][:50]
    except OSError:
        return []


def list_cached_raw_videos() -> List[str]:
    try:
        _rescue_legacy_tmp_downloads()
        if not RAW_CACHE_ROOT.exists():
            return []
        vids = [
            p for p in RAW_CACHE_ROOT.rglob("*")
            if p.is_file()
            and p.suffix.lower() in VIDEO_EXTENSIONS
            and "_work" not in p.parts
            and "_player" not in p.parts
            and p.stat().st_size > 1024 * 1024
            and not any(p.parent.glob("*.aria2"))
        ]
        vids.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return [str(p) for p in vids[:60]]
    except OSError:
        return []


def _raw_cache_dir_for_source(q_label: str, source_link: Optional[str], torrent_file: Optional[str], ep_name: str) -> Path:
    RAW_CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    if source_link and source_link.strip():
        s = source_link.strip()
        m_hash = re.search(r"btih:([a-zA-Z0-9]+)", s, re.IGNORECASE)
        key = f"magnet_{m_hash.group(1).lower()[:16]}" if m_hash else f"url_{hashlib.sha1(s.encode('utf-8')).hexdigest()[:14]}"
    elif torrent_file and os.path.isfile(torrent_file):
        h = hashlib.sha1(Path(torrent_file).read_bytes()).hexdigest()[:14]
        key = f"tor_{h}"
    else:
        key = _safe_name(ep_name)
    return RAW_CACHE_ROOT / f"{key}_{q_label}"


def step_list_batch_files(batch_links: str):
    """Peek inside the pasted torrent/magnet links and list their video files with sizes,
    so he can tick only the episodes he wants instead of downloading the whole batch.
    Nothing is downloaded here: magnets are resolved with --bt-metadata-only."""
    links = [ln.strip() for ln in (batch_links or "").splitlines() if ln.strip()]
    if not links:
        return (
            gr.update(choices=[], value=[]),
            {},
            "⚠️ الصق رابط تورنت/ماجنت الأول في خانة الروابط، بعدين دوس الزر ده.",
        )
    choices: List[Tuple[str, str]] = []
    mapping: Dict[str, Tuple[int, int]] = {}
    notes: List[str] = []
    multi = len(links) > 1
    for li, lnk in enumerate(links):
        if os.path.isdir(lnk) or (os.path.isfile(lnk) and Path(lnk).suffix.lower() in VIDEO_EXTENSIONS):
            notes.append(f"ℹ️ رابط {li+1}: ملف/مجلد محلي — الاختيار الانتقائي متاح للتورنت فقط.")
            continue
        try:
            files = list_torrent_files(lnk, None)
        except Exception as exc:
            notes.append(f"❌ رابط {li+1}: تعذرت قراءة التورنت ({str(exc)[:140]})")
            continue
        vids = [f for f in files if Path(f[1]).suffix.lower() in VIDEO_EXTENSIONS]
        if not vids:
            notes.append(f"⚠️ رابط {li+1}: لا توجد ملفات فيديو داخله.")
            continue
        for fidx, rel, size_b in vids:
            label = f"{Path(rel).name} ({size_b/1048576:.0f} MB)"
            if multi:
                label += f" — رابط {li+1}"
            val = f"{li}:{fidx}"
            choices.append((label, val))
            mapping[val] = (li, fidx)
        notes.append(f"✅ رابط {li+1}: {len(vids)} ملف فيديو — علّم على الحلقات المطلوبة قبل التحميل.")
    if not choices and not notes:
        notes.append("⚠️ لم يتم العثور على ملفات فيديو في الروابط.")
    return gr.update(choices=choices, value=[]), mapping, "\n".join(notes)



def _verify_wizard_video(path: Path, expected_size: int = 0) -> None:
    if not path.is_file() or Path(str(path) + ".aria2").exists():
        raise ValueError(f"الملف لسه ما اكتملش: {path.name}")
    if expected_size and path.stat().st_size != expected_size:
        raise ValueError(f"حجم الملف غير مكتمل: {path.name}")
    width, height, _, duration = probe_video_info(str(path))
    if not width or not height or not duration or duration <= 0:
        raise ValueError(f"ملف الفيديو غير قابل للقراءة: {path.name}")


def step_download_wizard(
    batch_links,
    picks,
    file_map,
    series_name,
    series_pick,
    progress=gr.Progress(),
    start_ep_offset: int = 0,
    season_label: str = "",
    detected_meta: Optional[Dict[str, Any]] = None,
):
    """Download only. Never translate or burn, and never unlock a partial batch."""
    logs = []
    def log(message):
        logs.append(str(message))
    yield [], {}, gr.update(interactive=False), "جاري التحميل...", gr.update(interactive=False)
    try:
        links = [line.strip() for line in (batch_links or "").splitlines() if line.strip()]
        if not links:
            raise ValueError("حط رابط تورنت أو مسار فيديو الأول.")
        if not picks and any(not Path(link).exists() for link in links):
            raise ValueError("اعرض ملفات التورنت وعلّم على الحلقات المطلوبة الأول.")
        series = _resolve_series_name(series_pick, series_name)
        if not series:
            raise ValueError("اختار الأنمي أو اكتب اسمه الأول.")
        meta_d = detected_meta if isinstance(detected_meta, dict) else {}
        manifest = []
        for li, link in enumerate(links):
            selected = [int(file_map[value][1]) for value in (picks or [])
                        if value in (file_map or {}) and int(file_map[value][0]) == li]
            if Path(link).is_dir():
                files = collect_episode_videos(link)
                expected = [(path, 0, f"local:{path.resolve()}") for path in files]
            elif Path(link).is_file() and Path(link).suffix.lower() in VIDEO_EXTENSIONS:
                path = Path(link)
                expected = [(path, 0, f"local:{path.resolve()}")]
            else:
                if not selected:
                    continue
                listing = {int(i): (rel, size) for i, rel, size in list_torrent_files(link, None)}
                if any(i not in listing for i in selected):
                    raise ValueError("قائمة الملفات اتغيرت. اعرض التورنت واختار الحلقات من جديد.")
                root = _raw_cache_dir_for_source("season", link, None, f"{_safe_name(series)}_{li+1}")
                download_season_batch(link, None, str(root), log_cb=log,
                    progress_cb=lambda pct, metric, detail: progress(pct / 100, desc=str(metric)),
                    select_files=selected)
                source_key = hashlib.sha256(link.encode()).hexdigest()
                expected = [(root / listing[i][0], listing[i][1], f"torrent:{source_key}:{i}") for i in selected]
            for path, size, source_id in expected:
                _verify_wizard_video(path, size)
                resolved = str(path.resolve())
                if not any(item["path"] == resolved for item in manifest):
                    manifest.append({
                        "id": source_id, "path": resolved, "name": path.name,
                        "size": path.stat().st_size, "series": series,
                        "season_label": (season_label or "").strip(),
                        "base_aliases": list(meta_d.get("base_aliases") or []),
                        "season_aliases": list(meta_d.get("season_aliases") or []),
                    })
        if not manifest:
            raise ValueError("مفيش حلقات مختارة أو ملفات فيديو جاهزة.")
        manifest.sort(key=lambda item: episode_sort_key(Path(item["path"])))
        for idx_m, item in enumerate(manifest, 1):
            epn_m = extract_episode_number(Path(item["path"]).name)
            ep_real = int(epn_m) if epn_m is not None else (int(start_ep_offset or 0) + idx_m)
            item["ep_label"] = f"EP{ep_real}"
            item["source_input"] = batch_links
            item["picks"] = sorted(picks or [])
        yield manifest, {}, gr.update(interactive=True), f"✓ اتأكدنا من {len(manifest)} ملف فيديو. اضغط التالي لملفات الترجمة.", gr.update(interactive=True)
    except Exception as exc:
        yield [], {}, gr.update(interactive=False), "❌ " + str(exc) + "\n" + "\n".join(logs[-8:]), gr.update(interactive=True)


def _wizard_next(manifest, links=None, picks=None):
    if not manifest:
        raise gr.Error("حمّل الحلقات واتأكد منها الأول.")
    for item in manifest:
        if links is not None and (item.get("source_input") != links or item.get("picks") != sorted(picks or [])):
            raise gr.Error("الاختيار اتغير. حمّل الاختيار الحالي الأول.")
        _verify_wizard_video(Path(item["path"]), item["size"])
    return gr.update(visible=False), gr.update(visible=True)


def _wizard_subtitle_tracks(path):
    result = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "s",
        "-show_entries", "stream=index,codec_name:stream_tags=language,title:stream_disposition=default,forced",
        "-of", "json", str(path)], capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise ValueError("تعذرت قراءة مسارات الترجمة داخل الحلقة.")
    tracks = json.loads(result.stdout or "{}").get("streams", [])
    for pos, track in enumerate(tracks):
        track["position"] = pos
        track["supported"] = track.get("codec_name") in {"ass", "ssa", "subrip", "srt", "webvtt", "mov_text"}
    return tracks


def _wizard_arabic_track(path):
    tracks = [t for t in _wizard_subtitle_tracks(path) if t["supported"] and t.get("tags", {}).get("language", "").lower() in {"ar", "ara", "arabic"}]
    # Prefer a full track over signs or forced-only tracks, then default.
    return max(tracks, key=lambda t: (not bool(t.get("disposition", {}).get("forced")), "sign" not in t.get("tags", {}).get("title", "").lower(), t.get("disposition", {}).get("default", 0))) if tracks else None


def _wizard_track_choices(tracks):
    choices = [("ارفع ملف SRT / ASS من جهازك", "upload")]
    for track in tracks:
        tags = track.get("tags", {})
        flags = track.get("disposition", {})
        label = f"#{track['index']} · {tags.get('language', 'und')} · {tags.get('title', 'بدون عنوان')} · {track.get('codec_name', '?')}"
        label += f" · default={flags.get('default', 0)} · forced={flags.get('forced', 0)}"
        if not track["supported"]:
            label += " · صورة: يحتاج OCR (غير متاح)"
        choices.append((label, str(track["index"])))
    return choices


def _wizard_export_track(path, track):
    out_dir = RAW_CACHE_ROOT / "_wizard_track_exports" / hashlib.sha256(str(path).encode()).hexdigest() / str(track["index"])
    out_dir.mkdir(parents=True, exist_ok=True)
    # Per-file, per-stream directory avoids overwriting another track.
    extension = ".ass" if track["codec_name"] in ("ass", "ssa") else ".srt"
    cached = out_dir / ("extracted_source" + extension)
    extracted = cached if cached.is_file() and cached.stat().st_size else Path(extract_embedded_subtitle(str(path), track["position"], track["codec_name"], str(out_dir)))
    destination = out_dir / (Path(path).stem + f".track-{track['index']}." + re.sub(r"[^a-zA-Z0-9_-]", "_", track.get("tags", {}).get("language", "und")) + extracted.suffix)
    shutil.copy2(extracted, destination)
    return str(destination)


def _wizard_choice(mode, upload, choices, item):
    updated = dict(choices or {})
    entry = dict(updated.get(item["path"], {}))
    entry["mode"] = mode
    if not upload:
        entry.pop("subtitle", None)
    if upload:
        source = Path(upload if isinstance(upload, str) else upload.name)
        if source.suffix.lower() not in (".srt", ".ass") or not parse_source_subtitles(str(source)):
            raise gr.Error("ارفع ملف SRT أو ASS صالح وفيه ترجمة.")
        dest_dir = RAW_CACHE_ROOT / "_wizard_subs" / hashlib.sha256(item["path"].encode()).hexdigest()
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / ("subtitle" + source.suffix.lower())
        if source.resolve() != dest.resolve():
            shutil.copy2(source, dest)
        if entry.get("subtitle") != str(dest):
            entry.pop("source_kind", None)
        entry["subtitle"] = str(dest)
    updated[item["path"]] = entry
    return updated, gr.update(visible=mode == "ترجمة يدوية")


def step_batch_process(
    batch_links: str,
    series_name: str,
    series_pick: str,
    style_preset: str,
    wrap_mode: str,
    soften_exclaim: bool,
    sub_mode: str,
    whisper_model: str,
    provider: str,
    api_key: str,
    llm_model: str,
    base_url: str,
    codec: str,
    cq: int,
    preset: str,
    x265_preset: str,
    audio_bitrate: str,
    credit_translator: str,
    credit_typesetter: str,
    credit_encoder: str,
    cleanup_temp: bool,
    logo_position: str,
    logo_opacity: float,
    logo_scale: float,
    batch_file_picks_sel: Optional[List[str]] = None,
    batch_file_map_val: Optional[Dict[str, Any]] = None,
    enable_telegram: bool = False,
    concurrency: float = 3,
    queue_layout: str = "grid",
    manual_eps_text: str = "",
    downloaded_manifest=None,
    subtitle_choices=None,
    extra_qualities: Optional[Tuple[int, ...]] = None,
    sub_offset_sec: float = 0.0,
    season_label: str = "",
):
    """Season batch mode: one or more torrent links (each may hold a whole season or more),
    download all episodes, translate + burn + compress each, and collect them into one
    folder split into sub-folders of 35 episodes for long anime. Resume-safe."""
    logs: List[str] = []
    grind_ctx = {"gi": 0, "total": 0}  # سياق شريط تقدم الموسم — كان غير معرّف في هذه الدالة (إصلاح عطل)

    def push(msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        logs.append(line)
        _append_disk_log(line)
        print(line, flush=True)

    push(f"🗂️ نسخة دائمة من هذا السجل تُحفظ تلقائياً في: {RUN_LOG_FILE}")

    def pack(
        hud_html: str,
        preview_val=gr.update(),
        local_dd=gr.update(),
        raw_dd=gr.update(),
        vids_val=gr.update(),
        ass_val=gr.update(),
        state_val=gr.update(),
        g1=gr.update(),
        g2=gr.update(),
        dls=gr.update(),
        lnk=gr.update(),
        arch=gr.update(),
        arch_txt=gr.update(),
        subs=gr.update(),
    ):
        return (hud_html, "\n".join(logs[-150:]), preview_val, local_dd, raw_dd, vids_val, ass_val, state_val, g1, g2, dls, lnk, arch, arch_txt, subs)

    def run_live(fn: Callable, *args, badge: str, title: str, mode: str = "cyan", accepts_progress_cb: bool = True, **kwargs):
        ev_q: "queue.Queue[Tuple[str, object]]" = queue.Queue()
        res_box: Dict[str, object] = {}
        kwargs["log_cb"] = lambda m: ev_q.put(("log", m))
        if accepts_progress_cb:
            kwargs["progress_cb"] = lambda p, met, det: ev_q.put(("prog", (p, met, det)))

        def _worker():
            try:
                res_box["val"] = fn(*args, **kwargs)
            except BaseException as e:
                res_box["err"] = e

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        cur_pct, cur_met, cur_det = 0.0, "جاري البدء...", ""
        dirty = True
        last_yield = 0.0

        while t.is_alive() or not ev_q.empty():
            try:
                items = [ev_q.get(timeout=0.25)]
            except queue.Empty:
                items = []
            while not ev_q.empty():
                try:
                    items.append(ev_q.get_nowait())
                except queue.Empty:
                    break
            for k, p in items:
                dirty = True
                if k == "prog":
                    cur_pct, cur_met, cur_det = p  # type: ignore[misc]
                else:
                    msg_s = str(p)
                    if msg_s.startswith("[whisper_prog]"):
                        parts = msg_s.replace("[whisper_prog]", "").strip().split("|")
                        try:
                            cur_pct = float(parts[0].replace("%", "").strip())
                        except Exception:
                            pass
                        cur_met = "تفريغ صوتي بـ Faster-Whisper ⚡"
                        cur_det = parts[1].strip() if len(parts) > 1 else ""
                    else:
                        push(msg_s)
                        bm = re.search(r"Translated batch\s+(\d+)/(\d+)", msg_s)
                        if bm:
                            bx, by = int(bm.group(1)), int(bm.group(2))
                            cur_pct = (bx / max(1, by)) * 100.0
                            cur_met = f"تمت ترجمة الدفعة {bx} من {by}"
                            cur_det = llm_model

            now_m = time.monotonic()
            if dirty and (now_m - last_yield >= 0.35 or not t.is_alive()):
                last_yield = now_m
                dirty = False
                yield pack(render_progress_hud(cur_pct, badge, title, cur_met, cur_det, mode=mode))

        if "err" in res_box:
            raise res_box["err"]  # type: ignore[misc]
        return res_box.get("val")

    if series_pick and series_pick != SERIES_NEW_OPT:
        series_name = series_pick
    links = [ln.strip() for ln in (batch_links or "").splitlines() if ln.strip()]
    if not links:
        push("⚠️ أدخل رابط تورنت واحد على الأقل (رابط في كل سطر).")
        yield pack(render_progress_hud(0.0, "تنبيه · لا توجد روابط", "أدخل روابط التورنت أولاً", "—", "—", mode="error"), state_val={})
        return

    naming_series = _build_naming_series(series_name, season_label)
    series_safe = _safe_name(naming_series or "Anime_Season")
    series_dot = dotted_core(naming_series or "Anime_Season") or "Anime"
    series_root = STORAGE_ROOT / series_safe
    ass_root = series_root / "_ass_files"
    try:
        series_root.mkdir(parents=True, exist_ok=True)
        ass_root.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        push(f"❌ تعذر تجهيز مجلدات الموسم على السيرفر: {exc}\n{traceback.format_exc()[-800:]}")
        yield pack(
            render_progress_hud(0.0, "ERROR · STORAGE", f"مشكلة في مساحة التخزين: {str(exc)[:110]}", "راجع مساحة /workspace على السيرفر", "—", mode="error"),
            state_val={},
        )
        return

    yield pack(
        render_progress_hud(0.0, "INIT · PREPARING", "تم تجهيز مساحة العمل — بدء طحن الموسم...", "—", "—"),
        g1=gr.update(visible=False),
        lnk=gr.update(visible=False),
        arch=gr.update(visible=False),
    )


    try:
        # ═══ المرحلة 1: تحميل كل الروابط وجمع كل الحلقات ═══
        sel_map: Dict[int, List[int]] = {}
        if batch_file_picks_sel and batch_file_map_val:
            for val in batch_file_picks_sel:
                pair = batch_file_map_val.get(val)
                if pair:
                    sel_map.setdefault(int(pair[0]), []).append(int(pair[1]))
        if sel_map:
            push(f"🎯 وضع الاختيار الانتقائي: {sum(len(v) for v in sel_map.values())} ملفاً مختاراً من {len(sel_map)} رابط.")

        all_eps: List[Path] = []
        if downloaded_manifest is not None:
            if not downloaded_manifest:
                raise ValueError("ارجع للخطوة الأولى وحمّل الحلقات.")
            for item in downloaded_manifest:
                _verify_wizard_video(Path(item["path"]), item["size"])
                if item["series"] != series_name:
                    # series_name below is the resolved anime identity.
                    if item["series"] != (series_pick if series_pick != SERIES_NEW_OPT else series_name):
                        raise ValueError("اسم الأنمي اتغير. ارجع لمرحلة التحميل.")
                choice = (subtitle_choices or {}).get(item["path"], {})
                if choice.get("mode") == "ترجمة يدوية":
                    sub = choice.get("subtitle", "")
                    if not sub or not Path(sub).is_file() or not parse_source_subtitles(sub):
                        raise ValueError(f"ارفع ترجمة {item['name']} قبل التشغيل.")
                all_eps.append(Path(item["path"]))
        else:
            for idx, lnk in enumerate(links, 1):
                if os.path.isdir(lnk):
                    vids = collect_episode_videos(lnk)
                    push(f"📂 مجلد محلي [{idx}]: {lnk} — {len(vids)} ملف فيديو.")
                elif os.path.isfile(lnk) and Path(lnk).suffix.lower() in VIDEO_EXTENSIONS:
                    vids = [Path(lnk)]
                    push(f"📄 ملف محلي [{idx}]: {Path(lnk).name}")
                else:
                    sel = sel_map.get(idx - 1) if sel_map else None
                    if sel_map and not sel:
                        push(f"⏭️ الرابط {idx}: لا توجد حلقات مختارة منه — تم تخطيه.")
                        continue
                    cdir = _raw_cache_dir_for_source("season", lnk, None, f"{series_safe}_{idx}")
                    vids = yield from run_live(
                        download_season_batch,
                        lnk, None, str(cdir),
                        select_files=sel,
                        badge=f"SEASON DOWNLOAD [{idx}/{len(links)}]",
                        title=f"تحميل / فحص الدفعة رقم {idx} من {len(links)} (ممكن تحتوي موسماً كاملاً)",
                        accepts_progress_cb=True,
                    )
                all_eps.extend(vids)
        unique = {str(p.resolve()): p for p in all_eps}
        all_eps = sorted(unique.values(), key=episode_sort_key)
        total = len(all_eps)
        if total == 0:
            raise FileNotFoundError("لم يتم العثور على أي حلقة في الروابط المدخلة.")

        grind_ctx["total"] = total
        push(f"📚 إجمالي الحلقات المكتشفة: {total} حلقة.")
        for pos, vp in enumerate(all_eps, 1):
            epn = extract_episode_number(vp.name)
            push(f"   {pos:03d}. {vp.name}" + (f"  (حلقة {epn})" if epn is not None else ""))

        # ═══ تسمية مخصصة من الواجهة: وضع الحلقة الواحدة برابطي 1080p و720p ═══
        # النسختين بياخدوا نفس ep_label (نفس الحلقة)، ومفتاح النتيجة بيميزهم بالجودة.
        _path_to_label: Dict[str, str] = {}
        _path_to_quality: Dict[str, str] = {}
        if downloaded_manifest is not None:
            for _it in downloaded_manifest:
                try:
                    _rp = str(Path(_it["path"]).resolve())
                except Exception:
                    continue
                if _it.get("ep_label"):
                    _path_to_label[_rp] = str(_it["ep_label"])
                if _it.get("quality"):
                    _path_to_quality[_rp] = str(_it["quality"])

        def _label_of(gi: int) -> str:
            try:
                vp = all_eps[gi - 1]
                resolved = str(vp.resolve())
                if resolved in _path_to_label:
                    return _path_to_label[resolved]
                epn = extract_episode_number(vp.name)
                if epn is not None:
                    return f"EP{int(epn)}"
                return f"EP{gi}"
            except Exception:
                return f"EP{gi}"

        def _label_shared(lbl: str) -> bool:
            return list(_path_to_label.values()).count(lbl) > 1

        req_variants: List[int] = sorted(
            {int(h) for h in (extra_qualities or ()) if int(h) in (720, 480)},
            reverse=True,
        )

        def _render_key(gi: int, vh: int = 0) -> str:
            lbl = _label_of(gi)
            if not _label_shared(lbl) and not req_variants:
                return lbl
            try:
                tok = _path_to_quality.get(str(all_eps[gi - 1].resolve()), "")
            except Exception:
                tok = ""
            if vh and quality_token(vh) in ("480p", "720p", "1080p", "2160p"):
                tok = quality_token(vh)
            elif not tok and vh:
                tok = quality_token(vh)
            elif req_variants and not tok:
                tok = "1080p"
            return f"{lbl} · {tok}" if tok else f"{lbl} · نسخة {gi}"

        def _variant_out_path(gi: int, height: int) -> Path:
            return part_dir_for(gi) / (branded_stem(f"{series_dot}.{_label_of(gi)}", f"{int(height)}p") + ".mp4")

        def _targets_for_height(src_vh: int) -> List[int]:
            base_h = int(src_vh or 1080)
            return [th for th in req_variants if base_h > th + 20]

        def _work_name(gi: int) -> str:
            # فولدرات العمل والفحص لازم تفضل فريدة لما نسختين يشتركوا في نفس الرقم
            lbl = _label_of(gi)
            return f"{lbl}_{gi:03d}" if _label_shared(lbl) else lbl

        def _ep_num_of(gi: int, lbl: str) -> int:
            mnum = re.search(r"(\d+)", lbl or "")
            return int(mnum.group(1)) if mnum else gi

        # ═══ فولدر الموسم بالبراند: One.Piece.EP1-50.1080p.[Animerza] ═══
        _res_set = set()
        for _vp in all_eps:
            try:
                _, _vh, _, _ = probe_video_info(str(_vp))
                if _vh:
                    _res_set.add(quality_token(_vh))
            except Exception:
                pass
        _q_folder = f".{next(iter(_res_set))}" if len(_res_set) == 1 and next(iter(_res_set)) else ""
        _first_n = _ep_num_of(1, _label_of(1))
        _last_n = _ep_num_of(total, _label_of(total))
        _ep_span = f"EP{_first_n}-{_last_n}" if total > 1 else f"EP{_first_n}"
        branded_folder = f"{series_dot}.{_ep_span}{_q_folder}.{BRAND_TAG}"
        if downloaded_manifest is not None:
            identity = [{"flow": (downloaded_manifest[0].get("flow", "batch")), "path": str(path.resolve()), "size": path.stat().st_size,
                         "subtitle": (subtitle_choices or {}).get(str(path.resolve()), {}),
                         "codec": codec, "cq": cq, "burn_quality": 16} for path in all_eps]
            digest = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:12]
            branded_folder += "." + digest
        new_root = STORAGE_ROOT / branded_folder
        if new_root != series_root:
            try:
                if new_root.is_dir():
                    series_root = new_root  # استكمال في فولدر موجود بنفس الاسم
                else:
                    if downloaded_manifest is None and series_root.is_dir() and any(series_root.iterdir()):
                        series_root.rename(new_root)
                    else:
                        new_root.mkdir(parents=True, exist_ok=True)
                    series_root = new_root
                ass_root = series_root / "_ass_files"
                ass_root.mkdir(parents=True, exist_ok=True)
                push(f"📁 فولدر الموسم: {series_root.name}")
            except Exception as exc:
                push(f"⚠️ تعذر تسمية فولدر الموسم بالبراند ({exc}) — هيكمل بالاسم الحالي.")

        # ═══ هيكل الإخراج: فولدر واحد، يتقسم لفولدرات 35 حلقة للأنمي الطويل ═══
        split_parts = total > 35

        def part_dir_for(global_i: int) -> Path:
            if not split_parts:
                return series_root
            part = (global_i - 1) // 35 + 1
            lo = (part - 1) * 35 + 1
            hi = min(part * 35, total)
            d = series_root / f"Part {part:02d} (EP{lo}-{hi})"
            d.mkdir(parents=True, exist_ok=True)
            return d

        if split_parts:
            n_parts = (total + 34) // 35
            push(f"🗂️ أنمي طويل ({total} حلقة): سيتم التقسيم إلى {n_parts} فولدرات × 35 حلقة.")

        credits_dict = {
            "translator": credit_translator,
            "typesetter": credit_typesetter,
            "encoder": credit_encoder,
        }
        has_credits = any(v.strip() for v in credits_dict.values())

        rendered: Dict[str, str] = {}
        failed: List[str] = []
        tg_warned: Dict[str, bool] = {"v": False}  # تحذير «تيليجرام مش جاهز» مرة واحدة بس في الموسم
        glossary_box: Dict[str, Any] = {"val": {}}  # صندوق مشترك: التجهيز المبكر بيحدثه في الخلفية
        last_ass: Optional[str] = None

        push("💾 الترجمة والحرق شغالين مع حفظ الذاكرة والقاموس محلياً على البود.")

        # ذاكرة ترجمة الموسم: الأسطر المكررة (الأوبنينج/الإندينج) تترجم مرة واحدة فقط
        tmem_path = series_root / "_translation_memory.json"
        tmem: Dict[str, str] = {}
        if tmem_path.is_file():
            try:
                tmem = {str(k): str(v) for k, v in json.loads(tmem_path.read_text(encoding="utf-8")).items()}
            except Exception:
                tmem = {}
        if tmem:
            push(f"♻️ ذاكرة ترجمة الموسم محملة: {len(tmem)} سطر جاهز لإعادة الاستخدام.")

        def _tkey(txt: str) -> str:
            return " ".join((txt or "").split())

        # ═══ المرحلة 2: معالجة كل حلقة مع تجهيز مبكر (Pipelining) ═══
        # الفكرة: أثناء حرق/ضغط/رفع الحلقة الحالية، خيط خلفية واحد يجهّز الحلقة
        # اللي بعدها (سحب ترجمة/تفريغ + ترجمة + ملف ASS). التجهيز نفسه ما بيشتغلش
        # أبداً في خيطين في نفس اللحظة، فمفيش تزاحم على ذاكرة الترجمة أو القاموس،
        # والحرق والرفع بيفضلوا بالترتيب زي ما هما بالظبط.

        # الحلقات الجاهزة مسبقاً تتخطى من الأول من غير أي إعادة تجهيز (استكمال بعد ريستارت)
        skip_set: set = set()
        for gi0 in range(1, total + 1):
            d0 = part_dir_for(gi0)
            lbl0 = _label_of(gi0)
            found0 = None
            if d0.is_dir():
                cands = sorted(d0.glob(f"{series_dot}.{lbl0}.*.mp4"))
                cands = [c for c in cands if not any(tag in c.stem for tag in ("_preview", ".burned.", ".burning.", ".compressing.")) and c.stat().st_size > 1024 * 1024]
                if cands and _label_shared(lbl0):
                    tok0 = _path_to_quality.get(str(all_eps[gi0 - 1].resolve()), "")
                    if tok0:
                        cands = [c for c in cands if f".{tok0}." in c.name]
                if cands:
                    found0 = cands[0]
            if found0 is None:
                legacy0 = d0 / f"{series_safe}_EP{gi0:03d}_AR.mp4"
                if legacy0.exists() and legacy0.stat().st_size > 1024 * 1024:
                    found0 = legacy0
            if found0 is not None:
                try:
                    _, _fvh, _, _ = probe_video_info(str(found0))
                except Exception:
                    _fvh = 1080
                _vpaths = [(th, _variant_out_path(gi0, th)) for th in _targets_for_height(_fvh)]
                if all(vp.is_file() and vp.stat().st_size > 1024 * 1024 for _, vp in _vpaths):
                    skip_set.add(gi0)
                    rendered[_render_key(gi0, _fvh)] = str(found0)
                    for th, vp in _vpaths:
                        rendered[_render_key(gi0, th)] = str(vp)
        if skip_set:
            push(f"⏭️ {len(skip_set)} حلقة جاهزة مسبقاً — هتتخطى من غير تجهيز.")

        # ═══ الترجمة اليدوية لحلقات بعينها: أرقامها بتتحدد قبل التشغيل، وملفاتها بتترفع من الواجهة ═══
        manual_set: set = set()
        manual_by_path = {}
        arabic_ready = set()
        if downloaded_manifest is not None:
            for index, path in enumerate(all_eps, 1):
                choice = (subtitle_choices or {}).get(str(path.resolve()), {})
                if choice.get("mode") == "ترجمة يدوية":
                    manual_set.add(index)
                    manual_by_path[str(path.resolve())] = choice["subtitle"]
                else:
                    track = _wizard_arabic_track(path)
                    if track:
                        manual_set.add(index)
                        manual_by_path[str(path.resolve())] = _wizard_export_track(path, track)
                        arabic_ready.add(str(path.resolve()))
                        push(f"✓ {path.name}: ترجمة عربية جاهزة، بدون DeepSeek، الصياغة الأصلية مع ستايلنا البصري.")
        else:
            _mtxt = str(manual_eps_text or "").translate(str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789"))
            # نطاقات زي 3-5 أو 3~5 أو 3 الى 5، وبعدها أي رقم لوحده (3 / 03 / 003 كلهم نفس الحلقة)
            for _a, _b in re.findall(r"(\d+)\s*(?:-|–|—|~|الى|إلى|to)\s*(\d+)", _mtxt):
                _lo, _hi = sorted((int(_a), int(_b)))
                for _g in range(_lo, min(_hi, total) + 1):
                    if _g >= 1:
                        manual_set.add(_g)
            _mtxt_single = re.sub(r"(\d+)\s*(?:-|–|—|~|الى|إلى|to)\s*(\d+)", " ", _mtxt)
            for _tok in re.findall(r"\d+", _mtxt_single):
                _g = int(_tok)
                if 1 <= _g <= total:
                    manual_set.add(_g)
        if manual_set:
            push(f"✍️ ترجمة يدوية للحلقات: {', '.join(f'EP{g}' for g in sorted(manual_set))} — الباقي ترجمة تلقائية. ارفع الملفات من قسم ✍️ الترجمة اليدوية.")

        manual_dir = RAW_CACHE_ROOT / "_manual_subs" / series_safe

        def _wait_manual_ass(gi_m: int, vid_m: Path, log_cb=None) -> Dict[str, Any]:
            """حلقة يدوية: تستنى ملف الترجمة المترجم من الواجهة، تحوّله ASS بنفس الستايل، وترجع prep جاهز.
            بتستنى من غير ما تحجب باقي الحلقات، وبتكتب في اللوج كل دقيقة — مفيش استنى صامت."""
            cb = log_cb if callable(log_cb) else push
            ep_label_m = _label_of(gi_m)
            work_dir_m = RAW_CACHE_ROOT / "_work" / series_safe / _work_name(gi_m)
            work_dir_m.mkdir(parents=True, exist_ok=True)
            manual_dir.mkdir(parents=True, exist_ok=True)
            # لو فيه ترجمة مدمجة: احفظ نسخة إنجليزية للتحميل قبل الاستنى — هو بيترجم منها برا
            src_m = ""
            try:
                probe_m = probe_embedded_subtitles(str(vid_m))
                if probe_m is not None:
                    src_m = extract_embedded_subtitle(str(vid_m), probe_m[0], probe_m[1], str(work_dir_m))
                    en_dir_m = series_root / "_subs_en"
                    en_dir_m.mkdir(parents=True, exist_ok=True)
                    keep_m = en_dir_m / f"{series_dot}.{ep_label_m}.en{Path(src_m).suffix}"
                    shutil.copy2(src_m, str(keep_m))
                    cb(f"💾 {ep_label_m}: الترجمة الإنجليزية محفوظة للتحميل: {keep_m.name} — ترجمها وارفعها من قسم ✍️ الترجمة اليدوية.")
            except Exception as ex_m:
                cb(f"⚠️ {ep_label_m}: تعذر سحب ترجمة مدمجة للترجمة اليدوية ({ex_m}) — ارفع الملف المترجم جاهز.")
            cb(f"⏸️ {ep_label_m}: ترجمة يدوية — مستني ملف الترجمة المترجم. ارفعه من قسم ✍️ الترجمة اليدوية في الواجهة (رقم الحلقة {gi_m}).")
            selected_sub = manual_by_path.get(str(vid_m.resolve()))
            target: Optional[Path] = Path(selected_sub) if selected_sub else None
            last_ping = 0.0
            while target is None:
                for base_n in (ep_label_m, f"EP{gi_m}", f"EP{gi_m:03d}"):
                    for ext in (".srt", ".ass"):
                        cand = manual_dir / f"{base_n}{ext}"
                        if cand.is_file() and cand.stat().st_size > 10:
                            target = cand
                            break
                    if target is not None:
                        break
                if target is None:
                    if time.monotonic() - last_ping >= 60:
                        last_ping = time.monotonic()
                        cb(f"⌛ {ep_label_m}: لسه مستني ملف الترجمة اليدوي ({ep_label_m}.srt أو .ass)...")
                    time.sleep(2)
            cb(f"✓ {ep_label_m}: استلمت ملف الترجمة اليدوي: {target.name}")
            entries_m = parse_source_subtitles(str(target))
            if not entries_m:
                raise ValueError(f"ملف الترجمة اليدوي للحلقة {gi_m} فاضي أو غير مقروء.")
            if str(vid_m.resolve()) not in arabic_ready:
                if src_m:
                    auto_align_subtitle_entries(entries_m, src_m, log_cb=cb)
                else:
                    auto_align_subtitle_to_audio(entries_m, str(vid_m), work_dir=str(work_dir_m), log_cb=cb)
            manual_shift_ms = int(round(float(sub_offset_sec or 0.0) * 1000.0))
            if manual_shift_ms:
                shift_subtitle_entries(entries_m, manual_shift_ms)
                cb(f"⏱️ {ep_label_m}: إزاحة يدوية {manual_shift_ms / 1000.0:+.2f} ثانية.")
            translations_m = {e.index: getattr(e, "plain_text", "") for e in entries_m}
            vw_m, vh_m, _, _ = probe_video_info(str(vid_m))
            ep_ass_m = ass_root / f"{branded_stem(f'{series_dot}.{ep_label_m}', quality_token(vh_m))}.ass"
            _vid_choice_m = (subtitle_choices or {}).get(str(vid_m.resolve()), {})
            _is_mirai_m = _vid_choice_m.get("source_kind") == "mirai"
            _is_emb_ar_m = str(vid_m.resolve()) in arabic_ready
            write_responsive_ass(
                entries=entries_m,
                translations=translations_m,
                out_ass_path=str(ep_ass_m),
                target_w=vw_m,
                target_h=vh_m,
                style_preset=style_preset,
                credits=credits_dict if has_credits else None,
                wrap_mode=wrap_mode,
                soften_exclaim=soften_exclaim,
                preserve_wording=downloaded_manifest is not None,
                source_ref_path=(src_m if (src_m and not _is_mirai_m and not _is_emb_ar_m) else None),
            )
            cb(f"✓ {ep_label_m}: ملف الـ ASS من الترجمة اليدوية جاهز للحرق.")
            return {"ep_label": ep_label_m, "work_dir": work_dir_m, "entries": entries_m, "ep_ass": str(ep_ass_m)}

        def _next_pending(start_gi: int) -> int:
            for gj in range(start_gi, total + 1):
                if gj not in skip_set and gj not in manual_set:
                    return gj
            return 0

        def _prep_episode(gi_p: int, vid_p: Path, log_cb=None) -> Dict[str, Any]:
            """تجهيز حلقة كاملة قبل الحرق: سحب ترجمة/تفريغ ← ترجمة ← قاموس ← ملف ASS.
            بتشتغل إما في الخيط الرئيسي (خطة بديلة) أو في خيط الخلفية الواحد."""
            cb = log_cb if callable(log_cb) else push
            ep_label_p = _label_of(gi_p)
            work_dir_p = RAW_CACHE_ROOT / "_work" / series_safe / _work_name(gi_p)
            work_dir_p.mkdir(parents=True, exist_ok=True)

            source_sub_p = None
            is_raw_whisper_p = False
            if sub_mode.startswith("Auto") or "Embedded" in sub_mode:
                probe = probe_embedded_subtitles(str(vid_p), english_required=("No RAW" in sub_mode))
                if probe is not None:
                    source_sub_p = extract_embedded_subtitle(str(vid_p), probe[0], probe[1], str(work_dir_p))
                    cb(f"✓ {ep_label_p}: تم سحب الترجمة المدمجة ({probe[1]}).")
                    # نسخة دائمة من الترجمة الإنجليزية للتحميل (ترجمة خارجية) — النسخة الأصلية تتمسح مع فولدر العمل
                    try:
                        en_dir_p = series_root / "_subs_en"
                        en_dir_p.mkdir(parents=True, exist_ok=True)
                        keep_p = en_dir_p / f"{series_dot}.{ep_label_p}.en{Path(source_sub_p).suffix}"
                        shutil.copy2(source_sub_p, str(keep_p))
                        cb(f"💾 {ep_label_p}: الترجمة الإنجليزية محفوظة للتحميل: {keep_p.name}")
                    except Exception as keep_exc:
                        cb(f"⚠️ {ep_label_p}: تعذر حفظ نسخة الترجمة الإنجليزية للتحميل: {keep_exc}")
            if source_sub_p is None:
                if "No RAW" in sub_mode:
                    raise RuntimeError(f"🚫 {ep_label_p}: الفيديو خام (RAW) ولا يحتوي على ترجمة إنجليزي مدمجة — تم رفضه.")
                is_raw_whisper_p = True
                _existing_g = glossary_box.get("val")
                if not _existing_g and series_name.strip():
                    _gp = _glossary_dir() / f"{_glossary_slug(series_name)}.json"
                    if _gp.is_file():
                        try:
                            _existing_g = json.loads(_gp.read_text(encoding="utf-8"))
                        except Exception:
                            _existing_g = None
                _w_prompt = whisper_prompt_from_glossary(series_name, _existing_g)
                source_sub_p = transcribe_with_whisper(
                    str(vid_p),
                    str(work_dir_p / "whisper.srt"),
                    model_size=whisper_model,
                    log_cb=cb,
                    initial_prompt=_w_prompt,
                )

            entries_p = parse_source_subtitles(source_sub_p)

            _has_ai_key = bool(api_key.strip() or "Local" in provider or os.environ.get("DEEPSEEK_API_KEY") or _provider_key(provider) == "gemini")
            if _has_ai_key and not glossary_box["val"]:
                try:
                    glossary_box["val"] = load_or_extract_series_glossary(
                        series_name=series_name,
                        entries=entries_p,
                        is_raw_whisper=is_raw_whisper_p,
                        provider=_provider_key(provider),
                        api_key=api_key,
                        model_name=llm_model,
                        base_url=base_url,
                        log_cb=cb,
                    )
                except ValueError:
                    pass

            reused_p: Dict[int, str] = {}
            if tmem:
                for e in entries_p:
                    if getattr(e, "keep_untranslated", False):
                        continue
                    k = _tkey(getattr(e, "plain_text", ""))
                    if k and k in tmem:
                        reused_p[e.index] = tmem[k]
            if reused_p:
                cb(f"♻️ {ep_label_p}: {len(reused_p)} سطر مكرر (أوبنينج/إندينج) أُعيد استخدام ترجمته — المتبقي {len(entries_p) - len(reused_p)} سطر.")

            translations_p = translate_entries(
                entries=[e for e in entries_p if e.index not in reused_p],
                provider=_provider_key(provider),
                api_key=api_key,
                model_name=llm_model,
                base_url=base_url,
                series_name=series_name,
                glossary=glossary_box["val"],
                checkpoint_path=str(work_dir_p / "translation_checkpoint.json"),
                log_cb=cb,
            )
            translations_p.update(reused_p)

            idx2key_p = {
                e.index: _tkey(getattr(e, "plain_text", ""))
                for e in entries_p
                if not getattr(e, "keep_untranslated", False)
            }
            for _idx, _ar in translations_p.items():
                _k = idx2key_p.get(_idx)
                if _k:
                    tmem[_k] = _ar
            try:
                _tmp_tmem = tmem_path.with_suffix(".tmp")
                _tmp_tmem.write_text(json.dumps(tmem, ensure_ascii=False), encoding="utf-8")
                os.replace(str(_tmp_tmem), str(tmem_path))  # كتابة ذرّية: رفع Drive ممكن يشتغل بالتوازي
            except Exception:
                pass

            glossary_box["val"] = learn_glossary_from_translation(
                series_name=series_name,
                entries=entries_p,
                translations=translations_p,
                glossary=glossary_box["val"],
                provider=_provider_key(provider),
                api_key=api_key,
                model_name=llm_model,
                base_url=base_url,
                log_cb=cb,
            )

            manual_shift_p = int(round(float(sub_offset_sec or 0.0) * 1000.0))
            if manual_shift_p:
                shift_subtitle_entries(entries_p, manual_shift_p)
                cb(f"⏱️ {ep_label_p}: إزاحة يدوية {manual_shift_p / 1000.0:+.2f} ثانية.")

            vw_p, vh_p, _, _ = probe_video_info(str(vid_p))
            ep_ass_p = ass_root / f"{branded_stem(f'{series_dot}.{ep_label_p}', quality_token(vh_p))}.ass"
            write_responsive_ass(
                entries=entries_p,
                translations=translations_p,
                out_ass_path=str(ep_ass_p),
                target_w=vw_p,
                target_h=vh_p,
                style_preset=style_preset,
                credits=credits_dict if has_credits else None,
                wrap_mode=wrap_mode,
                soften_exclaim=soften_exclaim,
            )
            return {
                "ep_label": ep_label_p,
                "work_dir": work_dir_p,
                "entries": entries_p,
                "ep_ass": str(ep_ass_p),
            }

        def _bg_log(m) -> None:
            s = str(m)
            if s.startswith("[whisper_prog]"):
                return  # نبضات التفريغ اللحظية بتتخطى في وضع الخلفية
            push(s)

        prep_box: Dict[str, Any] = {}

        def _start_bg_prep(gi_p: int) -> None:
            if gi_p <= 0 or gi_p > total:
                return
            if prep_box.get("thread") is not None:
                return  # فيه تجهيز شغال أصلاً — التجهيز دايماً خيط واحد في نفس اللحظة
            vid_p = all_eps[gi_p - 1]
            prep_box.clear()
            prep_box["gi"] = gi_p

            def _bg() -> None:
                try:
                    prep_box["result"] = _prep_episode(gi_p, vid_p, _bg_log)
                except BaseException as exc_p:
                    prep_box["error"] = exc_p

            t = threading.Thread(target=_bg, daemon=True)
            prep_box["thread"] = t
            push(f"🧵 تجهيز مبكر: الحلقة {gi_p} من {total} بدأت تتجهز في الخلفية (ترجمة/تفريغ) أثناء شغل الحالية.")
            t.start()

        # ═══ وضع التوازي: حتى N حلقات مع بعض (التجهيز/الترجمة/التفريغ خيط واحد دايماً) ═══
        conc_n = max(1, min(24, int(concurrency or 10)))
        pending_gis = [g for g in range(1, total + 1) if g not in skip_set]

        def _grind_parallel():
            nonlocal last_ass
            push(f"🚀 وضع التوازي مفعّل: {conc_n} حلقات مع بعض — الترجمة والتفريغ واحدة ورا التانية عشان الذاكرة والقاموس.")
            free_b = shutil.disk_usage(str(STORAGE_ROOT)).free
            try:
                est_b = sum(all_eps[g - 1].stat().st_size for g in pending_gis[:conc_n] if all_eps[g - 1].exists())
            except Exception:
                est_b = 0
            need_b = est_b + conc_n * 1300 * 1024 * 1024  # خام + ناتج + مساحة عمل لكل حلقة متزامنة
            disk_warn = ""
            if free_b < need_b:
                disk_warn = (
                    f"المساحة الفاضية ({free_b / 1e9:.1f}GB) أقل من المطلوب تقريباً لتشغيل {conc_n} حلقات مع بعض "
                    f"({need_b / 1e9:.1f}GB) — قلّل العدد أو نظّف البود."
                )
                push(f"⚠️ {disk_warn}")

            work_q: "queue.Queue[int]" = queue.Queue()
            for g in pending_gis:
                work_q.put(g)
            cards_box: Dict[int, Dict[str, Any]] = {}
            prep_results: Dict[int, Dict[str, Any]] = {}
            prep_lock = threading.Lock()   # التجهيز (سحب ترجمة/تفريغ/ترجمة) واحد في اللحظة
            tg_lock = threading.Lock()     # رفع تيليجرام واحد في اللحظة مع الفاصل الهادي
            state_lock = threading.Lock()  # رفع ملفات الحالة الصغيرة على Drive واحد في اللحظة

            def _worker() -> None:
                while True:
                    try:
                        gi = work_q.get_nowait()
                    except queue.Empty:
                        return
                    vid = all_eps[gi - 1]
                    ep_label = _label_of(gi)
                    card: Dict[str, Any] = {"ep": ep_label, "name": f"{series_dot}.{ep_label}", "step": "في الطابور", "pct": 0.0, "frame": "", "mode": "cyan"}
                    cards_box[gi] = card
                    try:
                        try:
                            _, _vh0, _, _ = probe_video_info(str(vid))
                        except Exception:
                            _vh0 = 0
                        out_mp4 = part_dir_for(gi) / (branded_stem(f"{series_dot}.{ep_label}", quality_token(_vh0)) + ".mp4")
                        push(f"━━━━━━ {ep_label} ({gi}/{total}): {vid.name} ━━━━━━")
                        prep = None
                        need_burn = not (out_mp4.is_file() and out_mp4.stat().st_size > 1024 * 1024)
                        if need_burn:
                            if gi in manual_set:
                                card["step"] = "مستني ملف الترجمة اليدوي"
                                prep = _wait_manual_ass(gi, vid, _bg_log)  # من غير prep_lock: مفيش ترجمة AI ولا ذاكرة هنا
                            else:
                                card["step"] = "تجهيز الترجمة"
                                with prep_lock:
                                    prep = _prep_episode(gi, vid, _bg_log)
                            prep_results[gi] = prep
                            card["pct"] = 5.0

                            frame_ts = {"t": 0.0}

                            def _burn_prog(p, met, det, _c=card, _vid=vid):
                                _c["pct"] = 5.0 + float(p) * 0.65
                                _c["step"] = str(met)
                                now_m = time.monotonic()
                                if now_m - frame_ts["t"] >= 4.0:
                                    frame_ts["t"] = now_m
                                    f = extract_card_frame(str(_vid), float(p) / 100.0)
                                    if f:
                                        _c["frame"] = f

                            burn_episode(
                                video_path=str(vid),
                                ass_path=str(prep["ep_ass"]),
                                output_path=str(out_mp4),
                                fonts_dir=str(FONTS_DIR),
                                codec=codec,
                                preset=preset,
                                x265_preset=x265_preset,
                                audio_bitrate=audio_bitrate,
                                logo_path=str(LOGO_FILE) if LOGO_FILE.is_file() else "",
                                logo_position=logo_position,
                                logo_opacity=float(logo_opacity),
                                logo_scale=float(logo_scale),
                                cq=int(cq or 18),
                                log_cb=push,
                                progress_cb=_burn_prog,
                            )
                            card["pct"] = 72.0
                            card["step"] = "فحص الجودة"
                            qc_burned_episode(
                                str(vid), str(out_mp4),
                                ass_path=str(prep["ep_ass"]),
                                expected_lines=len(prep["entries"]),
                                qc_dir=str(series_root / "_qc" / _work_name(gi)),
                                log_cb=push,
                                progress_cb=lambda p, m, d: card.update({"pct": 72.0 + float(p) * 0.06}),
                            )
                        else:
                            push(f"⏭️ {ep_label}: النسخة الأساسية جاهزة بالفعل ({out_mp4.name}) — استكمال الجودات الإضافية...")
                        rendered[_render_key(gi, _vh0)] = str(out_mp4)

                        _v_targets = _targets_for_height(_vh0)
                        for _vi, _th in enumerate(_v_targets):
                            _vp = _variant_out_path(gi, _th)
                            if _vp.is_file() and _vp.stat().st_size > 1024 * 1024:
                                push(f"⏭️ {ep_label} ({_th}p): موجودة بالفعل ({_vp.name})")
                                rendered[_render_key(gi, _th)] = str(_vp)
                                continue
                            _span = 16.0 / max(1, len(_v_targets))
                            _base = 78.0 + _vi * _span
                            card["step"] = f"تحويل {_th}p"
                            transcode_burned_variant(
                                str(out_mp4),
                                str(_vp),
                                target_height=_th,
                                codec="h264_nvenc",
                                cq=max(19, int(cq or 18) + 1),
                                preset=preset,
                                x265_preset="slow",
                                audio_bitrate="copy",
                                log_cb=push,
                                progress_cb=lambda p, m, d, _c=card, _b=_base, _s=_span, _q=_th: _c.update({"pct": _b + (float(p) / 100.0) * _s, "step": f"{_q}p · {m}"}),
                            )
                            rendered[_render_key(gi, _th)] = str(_vp)
                            push(f"🎞️ {ep_label}: تم إنشاء نسخة {_th}p ({_vp.name})")

                        if enable_telegram:
                            if not tgchan or not tgchan.is_ready():
                                if not tg_warned["v"]:
                                    tg_warned["v"] = True
                                    push("⚠️ الرفع على تيليجرام متفعّل بس تيليجرام مش جاهز — سجّل الدخول وأنشئ القناة من إعدادات 📡 تيليجرام. هيتم تخطي رفع تيليجرام للموسم ده.")
                            else:
                                try:
                                    card["step"] = "رفع تيليجرام"
                                    with tg_lock:
                                        tgchan.upload_episode(series_name, _ep_num_of(gi, ep_label), str(out_mp4), log_cb=push)
                                        time.sleep(tgchan.UPLOAD_GAP_SECONDS)
                                except Exception as tg_exc:
                                    push(f"⚠️ فشل رفع {ep_label} على تيليجرام: {tg_exc} — الحلقة محفوظة ومكملين.")
                        if prep is not None:
                            shutil.rmtree(str(prep["work_dir"]), ignore_errors=True)
                        if cleanup_temp and vid.resolve().is_relative_to(RAW_CACHE_ROOT.resolve()):
                            try:
                                vid.unlink(missing_ok=True)
                            except OSError:
                                pass
                        card["pct"] = 100.0
                        card["step"] = "خلصت"
                        card["mode"] = "done"
                        push(f"✅ {ep_label} جاهزة: {out_mp4.name}")
                    except Exception as ep_exc:
                        card["mode"] = "error"
                        card["step"] = "فشلت"
                        failed.append(f"{ep_label} ({vid.name}): {ep_exc}")
                        push(f"❌ فشلت {ep_label}: {ep_exc} — متابعة باقي الحلقات...")

            threads = [threading.Thread(target=_worker, daemon=True) for _ in range(min(conc_n, len(pending_gis)))]
            for t in threads:
                t.start()
            while any(t.is_alive() for t in threads):
                live_cards = [cards_box[g] for g in sorted(cards_box)]
                queued_names = [_label_of(g) for g in pending_gis if g not in cards_box][:conc_n]
                yield pack(render_multi_hud(
                    live_cards, queued_names, str(queue_layout),
                    len(rendered) - len(skip_set), len(failed), total - len(skip_set), conc_n, disk_warn,
                ))
                time.sleep(0.6)
            for t in threads:
                t.join()
            if prep_results:
                last_ass = str(prep_results[max(prep_results)]["ep_ass"])
            push(f"🏁 وضع التوازي خلص: {len(rendered) - len(skip_set)} حلقة اتعملت في الجولة دي، {len(failed)} فشلت.")

        parallel_done = False
        if conc_n > 1 and len(pending_gis) > 1:
            yield from _grind_parallel()
            parallel_done = True

        # ابدأ تجهيز أول حلقة ناقصة فوراً
        _first_pending = 0 if parallel_done else _next_pending(1)
        if _first_pending:
            _start_bg_prep(_first_pending)

        # الوضع المتتابع: الحلقات التلقائية الأول بالترتيب، واليدوية تتأجل للآخر عشان مستناش غيرها
        _seq_order = [(g, all_eps[g - 1]) for g in range(1, total + 1) if g not in manual_set] + [
            (g, all_eps[g - 1]) for g in sorted(manual_set)
        ]
        for gi, vid in (_seq_order if not parallel_done else []):
            ep_label = _label_of(gi)
            grind_ctx["gi"] = gi

            if gi in skip_set:
                push(f"⏭️ {ep_label} جاهزة مسبقاً — تخطي ({Path(rendered[_render_key(gi)]).name})")
                continue

            try:
                _, _vh0, _, _ = probe_video_info(str(vid))
            except Exception:
                _vh0 = 0
            out_mp4 = part_dir_for(gi) / (branded_stem(f"{series_dot}.{ep_label}", quality_token(_vh0)) + ".mp4")

            push(f"━━━━━━ {ep_label} ({gi}/{total}): {vid.name} ━━━━━━")

            try:
                prep = None
                need_burn = not (out_mp4.is_file() and out_mp4.stat().st_size > 1024 * 1024)
                if need_burn:
                    # استهلاك التجهيز المبكر للحلقة دي (مع الانتظار لو لسه شغال)
                    if gi in manual_set:
                        prep = yield from run_live(
                            _wait_manual_ass,
                            gi, vid,
                            badge=f"MANUAL SUB [{ep_label} {gi}/{total}]",
                            title=f"الحلقة {gi} من {total}: ترجمة يدوية — مستنية رفع الملف من قسم ✍️ الترجمة اليدوية...",
                            accepts_progress_cb=False,
                        )
                        push(f"✓ {ep_label}: ملف الترجمة اليدوي اتقري وجاهز للحرق.")
                    pt = prep_box.get("thread")
                    if pt is not None:
                        same = prep_box.get("gi") == gi
                        if same and pt.is_alive():
                            push(f"⏳ الشغل الحالي خلص قبل تجهيز {ep_label} — مستنيين الترجمة تكمل...")
                            while pt.is_alive():
                                last_log = logs[-1] if logs else "..."
                                yield pack(render_progress_hud(
                                    0.0,
                                    f"PREP [{ep_label} {gi}/{total}]",
                                    f"تجهيز الحلقة {gi} من {total}: سحب ترجمة/تفريغ + ترجمة بالذكاء الاصطناعي...",
                                    str(last_log)[-110:],
                                    "الخلفية شغالة — أول ما تخلص يبدأ الحرق فوراً",
                                    mode="cyan",
                                    overall_pct=((gi - 1) / total) * 100.0,
                                    grind_label=f"طحن الموسم: {gi - 1} من {total}",
                                ))
                                time.sleep(0.4)
                        pt.join()
                        if same and prep_box.get("error") is None and prep_box.get("result"):
                            prep = prep_box["result"]
                            push(f"⚡ {ep_label}: التجهيز المبكر جاهز — الحرق هيبدأ على طول من غير انتظار.")
                        elif same and prep_box.get("error") is not None:
                            push(f"⚠️ التجهيز المبكر لـ {ep_label} فشل: {prep_box['error']} — هنجهزها دلوقتي بالطريقة العادية.")
                        prep_box.clear()

                    if prep is None:
                        # خطة بديلة: تجهيز مباشر في الخيط الرئيسي (أول مرة أو بعد فشل التجهيز المبكر)
                        prep = yield from run_live(
                            _prep_episode,
                            gi, vid,
                            badge=f"PREP [{ep_label} {gi}/{total}]",
                            title=f"تجهيز الحلقة {gi} من {total}: سحب ترجمة/تفريغ + ترجمة...",
                            accepts_progress_cb=False,
                        )
                        push(f"✓ {ep_label}: الترجمة وملف الـ ASS جاهزين.")

                    last_ass = str(prep["ep_ass"])

                    # ابدأ تجهيز الحلقة اللي بعدها في الخلفية قبل ما الحرق يبدأ
                    _start_bg_prep(_next_pending(gi + 1))

                    burn_vid = str(vid)

                    yield from run_live(
                        burn_episode,
                        video_path=burn_vid,
                        ass_path=str(prep["ep_ass"]),
                        output_path=str(out_mp4),
                        fonts_dir=str(FONTS_DIR),
                        codec=codec,
                        preset=preset,
                        x265_preset=x265_preset,
                        audio_bitrate=audio_bitrate,
                        logo_path=str(LOGO_FILE) if LOGO_FILE.is_file() else "",
                        logo_position=logo_position,
                        logo_opacity=float(logo_opacity),
                        logo_scale=float(logo_scale),
                        cq=int(cq or 18),
                        badge=f"BURN [{ep_label} {gi}/{total}]",
                        title=f"حرق الحلقة {gi} من {total} ({codec})...",
                        accepts_progress_cb=True,
                    )
                    yield from run_live(
                        qc_burned_episode,
                        burn_vid, str(out_mp4),
                        ass_path=str(prep["ep_ass"]),
                        expected_lines=len(prep["entries"]),
                        qc_dir=str(series_root / "_qc" / _work_name(gi)),
                        badge=f"QC [{ep_label} {gi}/{total}]",
                        title=f"فحص جودة حلقة {gi} من {total} بعد الحرق...",
                        accepts_progress_cb=True,
                    )
                else:
                    push(f"⏭️ {ep_label}: النسخة الأساسية جاهزة بالفعل ({out_mp4.name}) — إنشاء الجودات الإضافية فقط...")
                rendered[_render_key(gi, _vh0)] = str(out_mp4)

                for _th in _targets_for_height(_vh0):
                    _vp = _variant_out_path(gi, _th)
                    if _vp.is_file() and _vp.stat().st_size > 1024 * 1024:
                        push(f"⏭️ {ep_label} ({_th}p): موجودة بالفعل ({_vp.name})")
                        rendered[_render_key(gi, _th)] = str(_vp)
                        continue
                    yield from run_live(
                        transcode_burned_variant,
                        str(out_mp4),
                        str(_vp),
                        target_height=_th,
                        codec="h264_nvenc",
                        cq=max(19, int(cq or 18) + 1),
                        preset=preset,
                        x265_preset="slow",
                        audio_bitrate="copy",
                        badge=f"QUALITY · {_th}p [{ep_label} {gi}/{total}]",
                        title=f"إنشاء جودة {_th}p للحلقة {gi} من {total} بعد الحرق ({codec})...",
                        accepts_progress_cb=True,
                    )
                    rendered[_render_key(gi, _th)] = str(_vp)
                    push(f"🎞️ {ep_label}: تم إنشاء نسخة {_th}p ({_vp.name})")

                if enable_telegram:
                    if not tgchan or not tgchan.is_ready():
                        if not tg_warned["v"]:
                            tg_warned["v"] = True
                            push("⚠️ الرفع على تيليجرام متفعّل بس تيليجرام مش جاهز — سجّل الدخول وأنشئ القناة من إعدادات 📡 تيليجرام. هيتم تخطي رفع تيليجرام للموسم ده.")
                    else:
                        try:
                            yield from run_live(
                                tgchan.upload_episode, series_name, _ep_num_of(gi, ep_label), str(out_mp4),
                                badge=f"TELEGRAM [{ep_label} {gi}/{total}]",
                                title=f"رفع حلقة {gi} من {total} على قناة تيليجرام الخاصة...",
                                accepts_progress_cb=True,
                            )
                            time.sleep(tgchan.UPLOAD_GAP_SECONDS)  # فاصل هادي عشان تيليجرام ما يقيّدش الحساب
                        except Exception as tg_exc:
                            push(f"⚠️ فشل رفع {ep_label} على تيليجرام: {tg_exc} — الحلقة محفوظة ومكملين.")
                if prep is not None:
                    shutil.rmtree(str(prep["work_dir"]), ignore_errors=True)
                if cleanup_temp and vid.resolve().is_relative_to(RAW_CACHE_ROOT.resolve()):
                    try:
                        vid.unlink(missing_ok=True)
                    except OSError:
                        pass
            except Exception as ep_exc:
                failed.append(f"{ep_label} ({vid.name}): {ep_exc}")
                push(f"❌ فشلت {ep_label}: {ep_exc} — متابعة باقي الحلقات...")
                continue

        all_local = list_local_outputs()
        # ═══ ملفات الترجمة الإنجليزية للترجمة الخارجية: فردية + أرشيف واحد للكل ═══
        en_files: List[str] = []
        en_dir = series_root / "_subs_en"
        if en_dir.is_dir():
            en_files = sorted(str(p) for p in list(en_dir.glob("*.srt")) + list(en_dir.glob("*.ass")))
            if len(en_files) > 1:
                try:
                    zip_path = shutil.make_archive(str(series_root / "_subs_en_all"), "zip", root_dir=str(en_dir))
                    en_files.append(zip_path)
                    push(f"📦 {len(en_files) - 1} ملف ترجمة إنجليزية جاهزين للتحميل + أرشيف واحد يجمعهم.")
                except Exception as zip_exc:
                    push(f"⚠️ تعذر تجميع ملفات الترجمة الإنجليزية في أرشيف: {zip_exc} — الملفات الفردية متاحة.")
            elif en_files:
                push("📄 ملف الترجمة الإنجليزية جاهز للتحميل من قسم التحميلات.")
        first_video = next(iter(rendered.values()), None)
        preview_file = first_video
        if first_video:
            try:
                preview_file = yield from run_live(
                    make_browser_preview,
                    first_video,
                    str(Path(first_video).with_name(Path(first_video).stem + "_preview.mp4")),
                    badge="PREVIEW · H264",
                    title="تجهيز نسخة معاينة سريعة للمتصفح (H.264 على كرت الشاشة)...",
                    accepts_progress_cb=True,
                )
            except Exception as pv_exc:
                push(f"⚠️ تعذر تجهيز نسخة المعاينة السريعة: {pv_exc} — المعاينة هتستخدم الملف الأصلي.")
                preview_file = first_video
        done_n, fail_n = len(rendered), len(failed)
        done_eps = len({k.split(" · ")[0] for k in rendered})

        if fail_n:
            push(f"⚠️ حلقات فشلت ({fail_n}):")
            for f_ in failed:
                push(f"   • {f_}")

        push(f"✅ اكتمل الموسم! {done_eps}/{total} حلقة ({done_n} ملف MP4) جاهزة في: {series_root}")
        done_hud = render_progress_hud(
            100.0 if not fail_n else 97.0,
            "SEASON COMPLETE" if not fail_n else "SEASON DONE WITH ERRORS",
            f"تم إنتاج {done_eps} من {total} حلقة ({done_n} ملف)" + (f" · {fail_n} فشلت" if fail_n else " بنجاح كامل!"),
            f"الفولدر: {series_root}" + (" · مقسم ×35" if split_parts else ""),
            f"{done_n} MP4",
            mode="done" if not fail_n else "error",
            overall_pct=min(100.0, (done_eps / max(1, total)) * 100.0),
            grind_label=f"طحن الموسم: {done_eps} من {total}",
        )
        # نفس فصل التحديثات: لوحة الإتمام وزرار [S-PORTAL] فوراً بدون انتظار تحويل المعاينة
        yield pack(
            done_hud,
            local_dd=gr.update(choices=all_local),
            raw_dd=gr.update(choices=[""] + list_cached_raw_videos()),
            vids_val=list(rendered.values())[:100],
            ass_val=last_ass,
            state_val={"folder": str(series_root), "files": rendered},
            g2=gr.update(visible=True),
            dls=gr.update(visible=True),
            subs=(en_files if en_files else gr.update()),
            arch=gr.update(visible=(done_n > 1)),
            arch_txt=gr.update(value=f'<div style="color:#eaf6ff;font-size:16px;font-weight:600;padding:2px 0 8px;">الدفعة خلصت ({done_n} حلقة). تجمعهم في أرشيف واحد؟</div>') if done_n > 1 else gr.update(),
        )
        yield pack(
            done_hud,
            preview_val=preview_file,
            local_dd=gr.update(value=first_video),
        )
    except Exception as exc:
        push(f"❌ خطأ عام في وضع الموسم: {exc}\n{traceback.format_exc()[-1500:]}\n🗂️ السجل الكامل محفوظ في: {RUN_LOG_FILE}")
        try:
            err_hud = render_progress_hud(
                0.0,
                "ERROR · SEASON HALTED",
                f"توقف الموسم بسبب خطأ: {str(exc)[:110]}",
                "الحلقات الجاهزة ونقاط الحفظ محفوظة — أعد التشغيل للاستكمال",
                "راجع سجل العمليات",
                mode="error",
            )
        except Exception:
            err_hud = ""
        try:
            raw_choices = [""] + list_cached_raw_videos()
        except Exception:
            raw_choices = [""]
        yield pack(
            err_hud,
            raw_dd=gr.update(choices=raw_choices),
            state_val={},
            g1=gr.update(visible=True),
        )
    except BaseException as exc:
        push(f"🛑 توقف مفاجئ خارج معالجة الأخطاء في وضع الموسم ({type(exc).__name__}): {exc}\n{traceback.format_exc()[-800:]}\n🗂️ السجل الكامل محفوظ في: {RUN_LOG_FILE}")
        raise


def step2_approve_and_upload(
    job_state: Dict,
    enable_dood: bool, dood_api_key: str, dood_mirror: str,
    enable_mp4upload: bool, mp4upload_key: str,
    enable_uqload: bool, uqload_key: str, uqload_domain: str,
    enable_streamwish: bool, streamwish_key: str,
    enable_filemoon: bool, filemoon_key: str,
    enable_pixeldrain: bool, pixeldrain_key: str,
    enable_gofile: bool, gofile_token: str,
    enable_telegram: bool = False, series_name: str = "", series_pick: str = "",
    status_box: Optional[Dict] = None,
    enable_upfiles: bool = False, upfiles_key: str = "",
    upload_concurrency: int = 5,
    send_tg_bot: bool = True, tg_bot_token: str = "", tg_bot_chat_id: str = "",
    enable_r2: bool = False, r2_account_id: str = "", r2_access_key: str = "",
    r2_secret_key: str = "", r2_bucket: str = "", r2_public_url: str = "",
):
    def _set_state(value: str) -> None:
        if status_box is not None:
            status_box["state"] = value

    any_host = any((
        enable_r2, enable_dood, enable_mp4upload, enable_uqload,
        enable_streamwish, enable_filemoon, enable_pixeldrain,
        enable_gofile, enable_upfiles, enable_telegram,
    ))
    _set_state("none" if not any_host else "pending")
    if not job_state or not job_state.get("files"):
        _set_state("failed")
        yield (
            render_progress_hud(0.0, "S-PORTAL · NO FILES", "شغّل المرحلة للمعاينة أولاً قبل الرفع.", "—", "—", mode="error"),
            "⚠️ لا توجد فيديوهات جاهزة للرفع حالياً.",
            "",
            "",
            "",
            "",
        )
        return

    _saved_cfg = load_settings()
    dood_api_key = (dood_api_key or "").strip() or _saved_cfg.get("dood_api_key", "")
    dood_mirror = (dood_mirror or "").strip() or _saved_cfg.get("dood_mirror", "https://playmogo.com")
    mp4upload_key = (mp4upload_key or "").strip() or _saved_cfg.get("mp4upload_api_key", "")
    uqload_key = (uqload_key or "").strip() or _saved_cfg.get("uqload_api_key", "")
    uqload_domain = (uqload_domain or "").strip() or _saved_cfg.get("uqload_domain", "https://uqload.cx")
    streamwish_key = (streamwish_key or "").strip() or _saved_cfg.get("streamwish_api_key", "")
    filemoon_key = (filemoon_key or "").strip() or _saved_cfg.get("filemoon_api_key", "")
    pixeldrain_key = (pixeldrain_key or "").strip() or _saved_cfg.get("pixeldrain_api_key", "")
    gofile_token = (gofile_token or "").strip() or _saved_cfg.get("gofile_api_token", "")
    upfiles_key = (upfiles_key or "").strip() or _saved_cfg.get("upfiles_api_key", "")
    r2_account_id = (r2_account_id or "").strip() or _saved_cfg.get("r2_account_id", "")
    r2_access_key = (r2_access_key or "").strip() or _saved_cfg.get("r2_access_key_id", "")
    r2_secret_key = (r2_secret_key or "").strip() or _saved_cfg.get("r2_secret_access_key", "")
    r2_bucket = (r2_bucket or "").strip() or _saved_cfg.get("r2_bucket", "")
    r2_public_url = (r2_public_url or "").strip() or _saved_cfg.get("r2_public_url", "")
    save_upload_keys(
        dood_api_key, dood_mirror,
        mp4upload_key, uqload_key, uqload_domain,
        streamwish_key, filemoon_key, pixeldrain_key, gofile_token,
        upfiles_key_v=upfiles_key,
        r2_acct_v=r2_account_id, r2_ak_v=r2_access_key, r2_sk_v=r2_secret_key,
        r2_bkt_v=r2_bucket, r2_pub_v=r2_public_url,
    )

    logs: List[str] = []
    links_report: List[str] = [f"📁 مسار الحفظ المحلي على RunPod:\n  {job_state['folder']}\n"]
    watch_box_lines: List[str] = []
    dl_box_lines: List[str] = []
    bulk_watch_lines: List[str] = []
    bulk_dl_lines: List[str] = []

    def _quality_tags(mp4_path: str, label: str) -> Tuple[str, str]:
        txt = f"{label} {Path(mp4_path).name}"
        if "480" in txt or "SD" in txt.upper():
            return "SD", "480p"
        if "720" in txt:
            return "HD", "720p"
        return "FHD", "1080p"

    def push(msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        logs.append(line)
        _append_disk_log(line)
        print(line, flush=True)

    push(f"🗂️ نسخة دائمة من هذا السجل تُحفظ تلقائياً في: {RUN_LOG_FILE}")

    def run_upload_live(fn: Callable, *args, badge: str, title: str, **kwargs):
        ev_q: queue.Queue = queue.Queue()
        res_box: Dict[str, Any] = {}
        last_log_t = {"v": 0.0}

        def _prog(pct: float, metrics: str, detail: str) -> None:
            ev_q.put(("prog", (pct, metrics, detail)))
            now_t = time.monotonic()
            if now_t - last_log_t["v"] >= 5.0:
                last_log_t["v"] = now_t
                ev_q.put(("log", f"[{badge}] {pct:.0f}% | {metrics}"))

        def _runner() -> None:
            try:
                res_box["val"] = fn(*args, log_cb=lambda m: ev_q.put(("log", m)), progress_cb=_prog, **kwargs)
            except Exception as exc:
                res_box["err"] = exc

        t = threading.Thread(target=_runner, daemon=True)
        t.start()
        cur_pct, cur_met, cur_det = 0.0, "بدء الرفع...", ""
        last_y = 0.0
        while t.is_alive() or not ev_q.empty():
            dirty = False
            try:
                items = [ev_q.get(timeout=0.25)]
            except queue.Empty:
                items = []
            while not ev_q.empty():
                try:
                    items.append(ev_q.get_nowait())
                except queue.Empty:
                    break
            for k, p in items:
                dirty = True
                if k == "prog":
                    cur_pct, cur_met, cur_det = p  # type: ignore[misc]
                else:
                    push(str(p))
            now_m = time.monotonic()
            if dirty and (now_m - last_y >= 0.35 or not t.is_alive()):
                last_y = now_m
                dirty = False
                bulk_now = "\n".join(bulk_watch_lines + ([""] if bulk_watch_lines and bulk_dl_lines else []) + bulk_dl_lines)
                yield (
                    render_progress_hud(cur_pct, badge, title, cur_met, cur_det, mode="violet"),
                    "\n".join(logs[-150:]),
                    "\n".join(watch_box_lines),
                    "\n".join(dl_box_lines),
                    "\n".join(links_report),
                    bulk_now,
                )
        if "err" in res_box:
            raise res_box["err"]  # type: ignore[misc]
        return res_box.get("val")

    _r2_raw_prefix = (series_pick if series_pick and series_pick != SERIES_NEW_OPT else series_name) or Path(job_state.get("folder", "")).name
    _r2_slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(_r2_raw_prefix or "")).strip("-") or "episodes"

    host_specs: List[Tuple[str, bool, Callable[..., Dict[str, str]]]] = [
        ("Cloudflare R2", enable_r2, lambda p, log_cb, progress_cb: upload_to_cloudflare_r2(
            p, r2_account_id, r2_access_key, r2_secret_key, r2_bucket, r2_public_url,
            key_prefix=_r2_slug, log_cb=log_cb, progress_cb=progress_cb,
        )),
        ("Dood", enable_dood, lambda p, log_cb, progress_cb: upload_to_xfs_host(
            "dood", p, dood_api_key, domain_override=dood_mirror or "https://playmogo.com",
            log_cb=log_cb, progress_cb=progress_cb,
        )),
        ("Mp4upload", enable_mp4upload, lambda p, log_cb, progress_cb: upload_to_xfs_host(
            "mp4upload", p, mp4upload_key, log_cb=log_cb, progress_cb=progress_cb,
        )),
        ("Uqload", enable_uqload, lambda p, log_cb, progress_cb: upload_to_xfs_host(
            "uqload", p, uqload_key, domain_override=uqload_domain or "https://uqload.cx",
            log_cb=log_cb, progress_cb=progress_cb,
        )),
        ("Streamwish", enable_streamwish, lambda p, log_cb, progress_cb: upload_to_xfs_host(
            "streamwish", p, streamwish_key, log_cb=log_cb, progress_cb=progress_cb,
        )),
        ("Filemoon", enable_filemoon, lambda p, log_cb, progress_cb: upload_to_xfs_host(
            "filemoon", p, filemoon_key, log_cb=log_cb, progress_cb=progress_cb,
        )),
        ("Pixeldrain", enable_pixeldrain, lambda p, log_cb, progress_cb: upload_to_pixeldrain(
            p, pixeldrain_key, log_cb=log_cb, progress_cb=progress_cb,
        )),
        ("GoFile", enable_gofile, lambda p, log_cb, progress_cb: upload_to_gofile(
            p, gofile_token, log_cb=log_cb, progress_cb=progress_cb,
        )),
        ("UpFiles", enable_upfiles, lambda p, log_cb, progress_cb: upload_to_upfiles(
            p, upfiles_key, log_cb=log_cb, progress_cb=progress_cb,
        )),
    ]

    ordered_items: List[Dict[str, Any]] = []
    q_rank = {"1080p": 0, "720p": 1, "480p": 2}
    for idx0, (q_label, mp4_path) in enumerate(job_state["files"].items()):
        try:
            ep_n = int(extract_episode_number(Path(mp4_path).name) or 0)
        except Exception:
            ep_n = 0
        if ep_n <= 0:
            m_gi = re.search(r"ep0*(\d+)", str(q_label), re.I)
            ep_n = int(m_gi.group(1)) if m_gi else 1
        srv_qual, dl_qual = _quality_tags(mp4_path, str(q_label))
        ordered_items.append({
            "idx": idx0,
            "ep_n": ep_n,
            "srv_qual": srv_qual,
            "dl_qual": dl_qual,
            "path": mp4_path,
            "name": Path(mp4_path).name,
        })
    ordered_items.sort(key=lambda it: (it["ep_n"], q_rank.get(it["dl_qual"], 9), it["idx"]))

    # نتائج مرتبة حسب (idx, host_name) عشان الروابط تفضل مرتبة بالحلقات والجودات حتى مع الرفع المتوازي
    host_results: Dict[int, Dict[str, Dict[str, str]]] = {it["idx"]: {} for it in ordered_items}
    tg_results: Dict[int, str] = {}

    def _rebuild_outputs() -> Tuple[str, str, str, str]:
        w_lines: List[str] = []
        d_lines: List[str] = []
        bw_lines: List[str] = []
        bd_lines: List[str] = []
        rep_lines: List[str] = [f"📁 مسار الحفظ المحلي على RunPod:\n  {job_state['folder']}\n"]
        host_order = [name for name, on, _ in host_specs if on]

        # التقرير التفصيلي بالترتيب (حلقة -> جودة -> سيرفرات)
        for it in ordered_items:
            idx0 = it["idx"]
            ep_n = it["ep_n"]
            dl_qual = it["dl_qual"]
            ep_rep: List[str] = []
            res_map = host_results.get(idx0, {})
            for h_name in host_order:
                r = res_map.get(h_name)
                if not r:
                    continue
                if r.get("error"):
                    ep_rep.append(f"  {h_name}: ❌ فشل ({r['error']})")
                    continue
                if r.get("embed_url"):
                    ep_rep.append(f"  {h_name} Embed: {r['embed_url']}")
                if r.get("download_url"):
                    ep_rep.append(f"  {h_name} Download: {r['download_url']}")
            if idx0 in tg_results:
                ep_rep.append(f"  Telegram: {tg_results[idx0]}")
            if ep_rep:
                rep_lines.append(f"=== حلقة {ep_n} [{dl_qual}] ({it['name']}) ===")
                rep_lines.extend(ep_rep)
                rep_lines.append("")

        # روابط المشاهدة والتحميل وكتلة Animerza: مجمّعة بالجودة (1080p كلها تحت بعض -> 720p -> 480p) ومترتبة بالحلقات جوه كل جودة
        qual_order: List[str] = []
        for q_pref in ("2160p", "1080p", "720p", "480p"):
            if any(it["dl_qual"] == q_pref for it in ordered_items):
                qual_order.append(q_pref)
        for it in ordered_items:
            if it["dl_qual"] not in qual_order:
                qual_order.append(it["dl_qual"])

        for q_cur in qual_order:
            q_items = sorted(
                [it for it in ordered_items if it["dl_qual"] == q_cur],
                key=lambda x: (x["ep_n"], x["idx"]),
            )
            q_w_blocks: List[str] = []
            q_d_blocks: List[str] = []
            for it in q_items:
                idx0 = it["idx"]
                ep_n = it["ep_n"]
                srv_qual = it["srv_qual"]
                dl_qual = it["dl_qual"]
                res_map = host_results.get(idx0, {})
                ep_w: List[str] = []
                ep_d: List[str] = []
                for h_name in host_order:
                    r = res_map.get(h_name)
                    if not r or r.get("error"):
                        continue
                    if r.get("embed_url"):
                        ep_w.append(f"  {h_name}: {r['embed_url']}")
                        bw_lines.append(f"{ep_n} | {h_name} | {srv_qual} | {r['embed_url']}")
                    if r.get("download_url"):
                        ep_d.append(f"  {h_name}: {r['download_url']}")
                        bd_lines.append(f"[DL] {ep_n} | {h_name} | {dl_qual} | مترجم | {r['download_url']}")
                if ep_w:
                    q_w_blocks.append(f"الحلقة {ep_n}:\n" + "\n".join(ep_w))
                if ep_d:
                    q_d_blocks.append(f"الحلقة {ep_n}:\n" + "\n".join(ep_d))
            if q_w_blocks:
                w_lines.append(f"═══ 📺 روابط المشاهدة — {q_cur} ═══")
                w_lines.extend(q_w_blocks)
                w_lines.append("")
            if q_d_blocks:
                d_lines.append(f"═══ ⬇️ روابط التحميل — {q_cur} ═══")
                d_lines.extend(q_d_blocks)
                d_lines.append("")

        w_txt = "\n".join(w_lines).strip()
        d_txt = "\n".join(d_lines).strip()
        b_txt = "\n".join(bw_lines + ([""] if bw_lines and bd_lines else []) + bd_lines)
        r_txt = "\n".join(rep_lines)
        return w_txt, d_txt, r_txt, b_txt

    u_conc = max(1, min(10, int(upload_concurrency or 5)))
    success_uploads = 0
    failed_uploads = 0
    upload_t0 = time.monotonic()

    try:
        total_items = len(ordered_items)
        for srv_name, is_on, upload_fn in host_specs:
            if not is_on or not ordered_items:
                continue
            n_workers = min(u_conc, total_items)
            push(f"🚀 بدء رفع جميع الحلقات ({total_items} ملف) على سيرفر {srv_name} بالتوازي ({n_workers}x)...")
            ev_q: queue.Queue = queue.Queue()
            work_q: "queue.Queue[Dict[str, Any]]" = queue.Queue()
            for it in ordered_items:
                work_q.put(it)

            item_pcts: Dict[int, float] = {it["idx"]: 0.0 for it in ordered_items}
            done_host = 0

            def _host_worker() -> None:
                while True:
                    try:
                        it = work_q.get_nowait()
                    except queue.Empty:
                        return
                    idx0 = it["idx"]
                    ep_n = it["ep_n"]
                    dl_qual = it["dl_qual"]
                    mp4_p = it["path"]

                    def _p_cb(pct: float, metrics: str, detail: str, _i=idx0, _e=ep_n, _q=dl_qual) -> None:
                        ev_q.put(("prog", _i, float(pct), f"EP{_e} [{_q}]: {metrics}", str(detail or "")))

                    def _l_cb(msg: str) -> None:
                        ev_q.put(("log", str(msg)))

                    last_exc: Optional[Exception] = None
                    res_u: Optional[Dict[str, str]] = None
                    for attempt_u in (1, 2):
                        try:
                            res_u = upload_fn(mp4_p, log_cb=_l_cb, progress_cb=_p_cb)
                            last_exc = None
                            break
                        except Exception as exc_u:
                            last_exc = exc_u
                            if attempt_u == 1:
                                ev_q.put(("log", f"🔄 إعادة محاولة رفع EP{ep_n} [{dl_qual}] على {srv_name} بعد خطأ مؤقت: {exc_u}"))
                                time.sleep(2)
                    if res_u is not None:
                        ev_q.put(("done", idx0, res_u))
                    else:
                        ev_q.put(("err", idx0, ep_n, dl_qual, str(last_exc or "Unknown error")))

            workers = [threading.Thread(target=_host_worker, daemon=True) for _ in range(n_workers)]
            for w in workers:
                w.start()

            cur_met, cur_det = f"تجهيز {n_workers} عمليات رفع متزامنة...", ""
            last_y = 0.0
            while any(w.is_alive() for w in workers) or not ev_q.empty():
                dirty = False
                while not ev_q.empty():
                    ev = ev_q.get_nowait()
                    dirty = True
                    kind = ev[0]
                    if kind == "prog":
                        _, _i, _p, _m, _d = ev
                        item_pcts[_i] = max(item_pcts.get(_i, 0.0), min(99.0, _p))
                        cur_met, cur_det = _m, _d
                    elif kind == "log":
                        push(ev[1])
                    elif kind == "done":
                        _, _i, _res = ev
                        item_pcts[_i] = 100.0
                        host_results[_i][srv_name] = _res
                        done_host += 1
                        success_uploads += 1
                    elif kind == "err":
                        _, _i, _en, _dq, _es = ev
                        item_pcts[_i] = 100.0
                        host_results[_i][srv_name] = {"error": _es}
                        done_host += 1
                        failed_uploads += 1
                        push(f"⚠️ فشل رفع EP{_en} [{_dq}] على {srv_name}: {_es} — مكملين الباقي.")

                now_m = time.monotonic()
                if dirty and (now_m - last_y >= 0.4 or not any(w.is_alive() for w in workers)):
                    last_y = now_m
                    avg_pct = sum(item_pcts.values()) / max(1, total_items)
                    w_txt, d_txt, r_txt, b_txt = _rebuild_outputs()
                    yield (
                        render_progress_hud(
                            avg_pct,
                            f"UPLOAD · {srv_name.upper()} ({done_host}/{total_items} · {n_workers}x)",
                            f"جاري رفع الكل على {srv_name} بالتوازي ({done_host} من {total_items})...",
                            cur_met,
                            cur_det,
                            mode="violet",
                        ),
                        "\n".join(logs[-150:]),
                        w_txt,
                        d_txt,
                        r_txt,
                        b_txt,
                    )
                time.sleep(0.2)
            for w in workers:
                w.join()
            push(f"✅ انتهى سيرفر {srv_name} بالكامل ({done_host}/{total_items}).")

        if enable_telegram:
            if not tgchan:
                failed_uploads += 1
                push("⚠️ موديول تيليجرام مش متاح (telegram_channel.py) — اتخطى الرفع على تيليجرام.")
            elif not tgchan.is_ready():
                failed_uploads += 1
                push("⚠️ تيليجرام مش جاهز — سجّل الدخول وأنشئ القناة من إعدادات 📡 تيليجرام. اتخطى الرفع على تيليجرام.")
            else:
                for it in ordered_items:
                    idx0 = it["idx"]
                    ep_n = it["ep_n"]
                    dl_qual = it["dl_qual"]
                    mp4_path = it["path"]
                    series_eff = (series_pick or "").strip()
                    if not series_eff or series_eff == SERIES_NEW_OPT:
                        series_eff = (series_name or "").strip()
                    if not series_eff:
                        stem0 = re.sub(r"\.\[Animerza\]$", "", Path(mp4_path).stem)
                        m = re.match(r"(.+?)[_.](?:S\d{1,2}E\d{1,4}|EP?\d{1,4})[_.].*", stem0) or re.match(r"(.+?)_EP\d+", stem0)
                        series_eff = (m.group(1).replace(".", " ").replace("_", " ").strip() if m else "Anime") or "Anime"
                    try:
                        tg_link = yield from run_upload_live(
                            tgchan.upload_episode, series_eff, ep_n, mp4_path,
                            badge=f"UPLOAD · TELEGRAM [EP{ep_n} {dl_qual}]", title=f"رفع الحلقة {ep_n} ({dl_qual}) على قناة تيليجرام...",
                        )
                        tg_results[idx0] = tg_link
                        success_uploads += 1
                        time.sleep(tgchan.UPLOAD_GAP_SECONDS)
                    except Exception as tg_exc:
                        failed_uploads += 1
                        push(f"⚠️ فشل رفع الحلقة {ep_n} على تيليجرام: {tg_exc} — الحلقة محفوظة محلياً ومكملين.")

        watch_text, dl_text, rep_text, bulk_text = _rebuild_outputs()
        out_dir_p = Path(job_state["folder"])
        (out_dir_p / "watch_links.txt").write_text(watch_text, encoding="utf-8")
        (out_dir_p / "download_links.txt").write_text(dl_text, encoding="utf-8")
        (out_dir_p / "links.txt").write_text(rep_text, encoding="utf-8")
        (out_dir_p / "animerza_bulk.txt").write_text(bulk_text, encoding="utf-8")

        if tgchan and send_tg_bot:
            _bt = (tg_bot_token or "").strip()
            _bc = (tg_bot_chat_id or "").strip()
            _bot_ok = bool(_bt and _bc) or tgchan.bot_is_ready()
            if _bot_ok and (watch_text or dl_text):
                try:
                    _ep_nums = sorted({int(it["ep_n"]) for it in ordered_items})
                    _ep_span_t = f"EP{_ep_nums[0]}-EP{_ep_nums[-1]}" if len(_ep_nums) > 1 else (f"EP{_ep_nums[0]}" if _ep_nums else "")
                    _s_label = (series_pick if series_pick and series_pick != SERIES_NEW_OPT else series_name) or out_dir_p.name
                    _msg_parts = [f"🎬 {_s_label} ({_ep_span_t}) — الدفعة خلصت ✅"]
                    if watch_text:
                        _msg_parts.append(watch_text)
                    if dl_text:
                        _msg_parts.append(dl_text)
                    tgchan.bot_send_text("\n\n".join(_msg_parts), token=_bt, chat_id=_bc)
                    if bulk_text.strip():
                        tgchan.bot_send_document(str(out_dir_p / "animerza_bulk.txt"), caption=f"📋 كتلة Animerza — {_s_label} ({_ep_span_t})", token=_bt, chat_id=_bc)
                    push("🤖✅ تم إرسال روابط المشاهدة والتحميل (1080p ← 720p ← 480p) + ملف Bulk إلى بوت تيليجرام!")
                except Exception as bot_exc:
                    push(f"⚠️ تعذر إرسال الروابط إلى بوت تيليجرام: {bot_exc}")
        if success_uploads > 0:
            _set_state("ok")
        elif failed_uploads > 0:
            _set_state("failed")
        try:
            _r2_up_bytes = 0
            for _it_u in ordered_items:
                _hr = host_results.get(_it_u["idx"], {}).get("Cloudflare R2", {})
                if isinstance(_hr, dict) and (_hr.get("embed_url") or _hr.get("download_url")) and not _hr.get("error"):
                    try:
                        _r2_up_bytes += int(Path(_it_u["path"]).stat().st_size)
                    except OSError:
                        pass
            _ep_up_n = len({int(_it_u["ep_n"]) for _it_u in ordered_items}) or len(ordered_items)
            _s_lbl_cost = (series_pick if series_pick and series_pick != SERIES_NEW_OPT else series_name) or out_dir_p.name
            _g_rate_cfg = load_settings().get("gpu_hourly_rate")
            _g_rate_eff = float(_g_rate_cfg) if _g_rate_cfg is not None else cost_tracker.detect_gpu_and_rate()[1]
            cost_tracker.record_batch_run(
                series=_s_lbl_cost,
                episodes_count=_ep_up_n,
                elapsed_sec=time.monotonic() - upload_t0,
                gpu_hourly_rate=_g_rate_eff,
                kind="upload",
                r2_uploaded_bytes=_r2_up_bytes,
            )
            if _r2_up_bytes > 0 and r2_account_id and r2_access_key and r2_secret_key and r2_bucket:
                _u_snap = r2_bucket_usage(r2_account_id, r2_access_key, r2_secret_key, r2_bucket)
                cost_tracker.save_r2_snapshot(_u_snap)
        except Exception:
            pass
        yield (
            render_progress_hud(100.0, "S-PORTAL · UPLOAD COMPLETE", "اكتمل رفع السيرفرات بالتوازي سيرفر ورا التاني!", "100% Cloud Sync", job_state["folder"], mode="done"),
            "\n".join(logs[-150:]),
            gr.update(value=watch_text, visible=True),
            gr.update(value=dl_text, visible=True),
            gr.update(value=rep_text, visible=True),
            gr.update(value=bulk_text, visible=True),
        )
    except Exception as exc:
        _set_state("failed")
        push(f"❌ خطأ أثناء الرفع: {exc}\n{traceback.format_exc()[-1500:]}\n🗂️ السجل الكامل محفوظ في: {RUN_LOG_FILE}")
        try:
            err_hud = render_progress_hud(0.0, "S-PORTAL · ERROR", f"خطأ أثناء الرفع: {str(exc)[:100]}", "راجع السجل", "", mode="error")
        except Exception:
            err_hud = ""
        watch_text, dl_text, rep_text, bulk_text = _rebuild_outputs()
        yield (
            err_hud,
            "\n".join(logs[-150:]),
            watch_text,
            dl_text,
            rep_text,
            bulk_text,
        )
    except BaseException as exc:
        push(f"🛑 توقف مفاجئ أثناء الرفع ({type(exc).__name__}): {exc}\n{traceback.format_exc()[-800:]}\n🗂️ السجل الكامل محفوظ في: {RUN_LOG_FILE}")
        raise

# ═══ أرشفة الحلقات الجاهزة (RAR/7z) ═══

def _build_blocks_kwargs() -> Dict:
    sig = inspect.signature(gr.Blocks.__init__).parameters
    kwargs: Dict = {"title": "سَبّر الأنمي | Anime Subber"}
    if "theme" in sig:
        kwargs["theme"] = gr.themes.Base(primary_hue="sky", secondary_hue="violet", neutral_hue="slate")
    if "css" in sig:
        kwargs["css"] = ""
    if "head" in sig:
        kwargs["head"] = ""
    return kwargs


IPPO_HEAD = """
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Cairo:wght@500;700;800;900&family=Chakra+Petch:wght@600;700&family=JetBrains+Mono:wght@400;600&display=swap" rel="stylesheet">

<script>
(function initIppoRingCanvas() {
    function mountCanvas() {
        if (document.getElementById("ippo-bg-canvas")) return;
        const canvas = document.createElement("canvas");
        canvas.id = "ippo-bg-canvas";
        document.body.prepend(canvas);

        const ctx = canvas.getContext("2d");
        let w, h, t = 0;

        function resize() {
            w = canvas.width = window.innerWidth;
            h = canvas.height = window.innerHeight;
        }
        window.addEventListener("resize", resize);
        resize();

        // جزيئات غبار الطباشير والشرارات الهادية
        const particles = Array.from({ length: 45 }, () => ({
            x: Math.random() * w,
            y: Math.random() * h,
            r: Math.random() * 1.8 + 0.6,
            vx: (Math.random() - 0.5) * 0.25,
            vy: -(Math.random() * 0.35 + 0.1),
            type: Math.random() > 0.78 ? (Math.random() > 0.5 ? "red" : "green") : "chalk",
            alpha: Math.random() * 0.45 + 0.15
        }));

        function draw() {
            t += 0.008;
            ctx.clearRect(0, 0, w, h);

            // 1. أضواء كشافات الحلبة العلوية (حركة ناعمة جداً)
            const spot1X = w * 0.28 + Math.sin(t * 0.7) * 60;
            const spot2X = w * 0.72 + Math.cos(t * 0.6) * 60;

            const g1 = ctx.createRadialGradient(spot1X, -80, 10, spot1X, h * 0.45, Math.max(w, h) * 0.55);
            g1.addColorStop(0, "rgba(220, 38, 38, 0.14)");
            g1.addColorStop(0.5, "rgba(220, 38, 38, 0.04)");
            g1.addColorStop(1, "rgba(0, 0, 0, 0)");
            ctx.fillStyle = g1;
            ctx.fillRect(0, 0, w, h);

            const g2 = ctx.createRadialGradient(spot2X, -80, 10, spot2X, h * 0.45, Math.max(w, h) * 0.55);
            g2.addColorStop(0, "rgba(245, 158, 11, 0.10)");
            g2.addColorStop(0.5, "rgba(34, 197, 94, 0.03)");
            g2.addColorStop(1, "rgba(0, 0, 0, 0)");
            ctx.fillStyle = g2;
            ctx.fillRect(0, 0, w, h);

            // 2. حبال الحلبة الثلاثة في الخلفية
            const ropeY = [h * 0.30, h * 0.52, h * 0.74];
            ropeY.forEach((ry, idx) => {
                ctx.beginPath();
                ctx.moveTo(0, ry);
                ctx.quadraticCurveTo(w / 2, ry + Math.sin(t + idx) * 6, w, ry);
                ctx.strokeStyle = idx === 1 ? "rgba(220, 38, 38, 0.10)" : "rgba(255, 255, 255, 0.04)";
                ctx.lineWidth = idx === 1 ? 2 : 1.2;
                ctx.stroke();
            });

            // 3. موجة Dempsey Roll (شكل 8 انسيابي هادي)
            ctx.save();
            ctx.beginPath();
            const cx = w * 0.5, cy = h * 0.52;
            const scaleX = Math.min(w * 0.32, 340);
            const scaleY = Math.min(h * 0.16, 110);
            for (let a = 0; a <= Math.PI * 2; a += 0.08) {
                const px = cx + Math.sin(a + t) * scaleX;
                const py = cy + Math.sin(2 * (a + t)) * scaleY;
                if (a === 0) ctx.moveTo(px, py);
                else ctx.lineTo(px, py);
            }
            const waveGrad = ctx.createLinearGradient(cx - scaleX, cy, cx + scaleX, cy);
            waveGrad.addColorStop(0, "rgba(220, 38, 38, 0.09)");
            waveGrad.addColorStop(0.5, "rgba(245, 158, 11, 0.06)");
            waveGrad.addColorStop(1, "rgba(34, 197, 94, 0.09)");
            ctx.strokeStyle = waveGrad;
            ctx.lineWidth = 2;
            ctx.stroke();
            ctx.restore();

            // 4. غبار الطباشير والشرارات
            particles.forEach(p => {
                p.x += p.vx;
                p.y += p.vy;
                if (p.y < -10) { p.y = h + 10; p.x = Math.random() * w; }
                if (p.x < -10) p.x = w + 10;
                if (p.x > w + 10) p.x = -10;

                ctx.beginPath();
                ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2);
                if (p.type === "red") ctx.fillStyle = `rgba(239, 68, 68, ${p.alpha})`;
                else if (p.type === "green") ctx.fillStyle = `rgba(34, 197, 94, ${p.alpha * 0.9})`;
                else ctx.fillStyle = `rgba(226, 232, 240, ${p.alpha * 0.55})`;
                ctx.fill();
            });

            requestAnimationFrame(draw);
        }
        draw();
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", mountCanvas);
    } else {
        mountCanvas();
    }
})();
</script>
"""

IPPO_CSS = """
:root {
    --ippo-bg: #07070b;
    --ippo-surface: rgba(14, 14, 20, 0.88);
    --ippo-surface-solid: #0a0a0f;
    --ippo-red: #dc2626;
    --ippo-red-glow: rgba(220, 38, 38, 0.45);
    --ippo-gold: #f59e0b;
    --ippo-gold-glow: rgba(245, 158, 11, 0.35);
    --ippo-spirit: #22c55e;
    --ippo-border: rgba(255, 255, 255, 0.09);
    --ippo-text: #f8fafc;
    --ippo-muted: #94a3b8;
}

/* خلفية الصفحة والـ Canvas */
html, body, .gradio-container {
    background: var(--ippo-bg) !important;
    color: var(--ippo-text) !important;
    font-family: 'Cairo', sans-serif !important;
    direction: rtl !important;
    min-height: 100vh !important;
    overflow-x: hidden !important;
}

#ippo-bg-canvas {
    position: fixed !important;
    inset: 0 !important;
    width: 100vw !important;
    height: 100vh !important;
    z-index: 0 !important;
    pointer-events: none !important;
}

.gradio-container > .main,
.gradio-container .wrap,
.gradio-container .contain {
    position: relative !important;
    z-index: 2 !important;
    background: transparent !important;
    max-width: 860px !important;
    margin: 0 auto !important;
}

/* إخفاء فوتر Gradio */
footer { display: none !important; }

/* ====== لوحة نتائج الجولات (Korakuen Hall LED) ====== */
.ippo-scoreboard {
    background: linear-gradient(180deg, #101018 0%, #09090e 100%);
    border: 1px solid rgba(220, 38, 38, 0.35);
    border-radius: 16px;
    padding: 14px 18px;
    margin-bottom: 14px;
    box-shadow: 0 10px 30px rgba(0, 0, 0, 0.65), inset 0 1px 0 rgba(255, 255, 255, 0.05);
}

.ippo-rounds-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
}

.ippo-round-node {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 8px 14px;
    border-radius: 12px;
    background: #0c0c12;
    border: 1px solid var(--ippo-border);
    color: var(--ippo-muted);
    transition: all 0.3s ease;
    flex: 1;
    justify-content: center;
}

.ippo-round-num {
    font-family: 'Chakra Petch', sans-serif;
    font-weight: 700;
    font-size: 15px;
    width: 28px;
    height: 28px;
    border-radius: 8px;
    display: flex;
    align-items: center;
    justify-content: center;
    background: #161622;
    color: var(--ippo-muted);
}

.ippo-round-node.active {
    border-color: var(--ippo-red);
    background: linear-gradient(135deg, rgba(220, 38, 38, 0.2), rgba(15, 15, 22, 0.95));
    color: #fff;
    box-shadow: 0 0 18px var(--ippo-red-glow);
}

.ippo-round-node.active .ippo-round-num {
    background: var(--ippo-red);
    color: #fff;
    box-shadow: 0 0 10px var(--ippo-red-glow);
}

.ippo-round-node.done {
    border-color: rgba(245, 158, 11, 0.45);
    color: #fde68a;
}

.ippo-round-node.done .ippo-round-num {
    background: var(--ippo-gold);
    color: #07070b;
}

/* ====== شريط Tale of the Tape ====== */
.ippo-tape-bar {
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    justify-content: space-between;
    background: rgba(10, 10, 15, 0.85);
    border: 1px solid rgba(245, 158, 11, 0.25);
    border-right: 4px solid var(--ippo-gold);
    border-radius: 12px;
    padding: 10px 16px;
    margin-bottom: 16px;
    font-size: 13px;
}

.ippo-tape-item span {
    color: var(--ippo-muted);
    margin-left: 6px;
}

.ippo-tape-item strong {
    color: var(--ippo-gold);
    font-family: 'Chakra Petch', 'Cairo', sans-serif;
}

/* ====== بطاقة الخطوة الواحدة (Step Card) ====== */
.ippo-step-card {
    background: var(--ippo-surface) !important;
    backdrop-filter: blur(12px) !important;
    border: 1px solid rgba(220, 38, 38, 0.28) !important;
    border-radius: 18px !important;
    padding: 24px !important;
    box-shadow: 0 18px 45px rgba(0, 0, 0, 0.7), 0 0 0 1px rgba(255, 255, 255, 0.03) inset !important;
    animation: ippoSlideIn 0.35s cubic-bezier(0.22, 1, 0.36, 1) !important;
}

@keyframes ippoSlideIn {
    from { opacity: 0; transform: translateY(14px) scale(0.99); }
    to   { opacity: 1; transform: translateY(0) scale(1); }
}

.ippo-step-title {
    font-size: 20px;
    font-weight: 800;
    color: #fff;
    border-bottom: 1px solid rgba(220, 38, 38, 0.3);
    padding-bottom: 10px;
    margin-bottom: 18px;
    display: flex;
    align-items: center;
    gap: 10px;
}

.ippo-step-badge {
    font-family: 'Chakra Petch', sans-serif;
    font-size: 12px;
    background: var(--ippo-red);
    color: #fff;
    padding: 3px 10px;
    border-radius: 6px;
    letter-spacing: 0.5px;
}

/* ====== حقول الإدخال والبلوكات ====== */
.block, .form {
    background: transparent !important;
    border: none !important;
    box-shadow: none !important;
}

label span, .block label {
    color: #e2e8f0 !important;
    font-weight: 700 !important;
    font-size: 14px !important;
    margin-bottom: 6px !important;
}

input[type="text"],
input[type="number"],
textarea {
    background: #07070c !important;
    color: #ffffff !important;
    border: 1px solid rgba(255, 255, 255, 0.14) !important;
    border-radius: 12px !important;
    padding: 12px 14px !important;
    transition: border-color 0.2s, box-shadow 0.2s !important;
}

input:focus, textarea:focus {
    border-color: var(--ippo-red) !important;
    box-shadow: 0 0 0 3px rgba(220, 38, 38, 0.22) !important;
    outline: none !important;
}

/* ====== القوائم المنسدلة سوداء بالكامل (Gradio 4 & 5) ====== */
.gradio-dropdown,
div[data-testid="dropdown"],
.wrap-inner,
.secondary-wrap {
    background: #07070c !important;
    color: #ffffff !important;
    border-radius: 12px !important;
}

.secondary-wrap {
    border: 1px solid rgba(255, 255, 255, 0.16) !important;
    padding: 4px 8px !important;
    transition: all 0.2s ease !important;
}

.secondary-wrap:hover,
.secondary-wrap:focus-within {
    border-color: var(--ippo-red) !important;
    box-shadow: 0 0 14px rgba(220, 38, 38, 0.28) !important;
}

.secondary-wrap input {
    background: #07070c !important;
    color: #ffffff !important;
    border: none !important;
    box-shadow: none !important;
}

/* القائمة المفتوحة */
ul.options,
.options {
    background: #050508 !important;
    border: 1px solid rgba(220, 38, 38, 0.45) !important;
    border-radius: 12px !important;
    box-shadow: 0 14px 35px rgba(0, 0, 0, 0.9) !important;
    z-index: 9999 !important;
}

ul.options li.item,
.options .item {
    background: #050508 !important;
    color: #f8fafc !important;
    padding: 11px 14px !important;
    font-weight: 600 !important;
    transition: background 0.15s ease !important;
}

ul.options li.item:hover,
ul.options li.item.active,
.options .item:hover,
.options .item.selected {
    background: rgba(220, 38, 38, 0.26) !important;
    color: #ffffff !important;
}

/* ====== الأزرار الكبيرة + توهج + حركة ضغط ====== */
button.primary, .ippo-btn-primary {
    background: linear-gradient(135deg, #dc2626 0%, #991b1b 100%) !important;
    color: #ffffff !important;
    border: 1px solid rgba(245, 158, 11, 0.45) !important;
    border-radius: 14px !important;
    padding: 14px 26px !important;
    font-size: 16px !important;
    font-weight: 800 !important;
    cursor: pointer !important;
    box-shadow: 0 6px 20px rgba(220, 38, 38, 0.35) !important;
    transition: transform 0.15s ease, box-shadow 0.25s ease, filter 0.2s ease !important;
}

button.primary:hover, .ippo-btn-primary:hover {
    box-shadow: 0 0 26px rgba(220, 38, 38, 0.65), 0 0 10px rgba(245, 158, 11, 0.35) !important;
    filter: brightness(1.08) !important;
    transform: translateY(-1px) !important;
}

button.primary:active, .ippo-btn-primary:active {
    transform: scale(0.97) !important;
}

button.secondary, .ippo-btn-secondary {
    background: #111119 !important;
    color: #e2e8f0 !important;
    border: 1px solid rgba(255, 255, 255, 0.16) !important;
    border-radius: 14px !important;
    padding: 14px 22px !important;
    font-size: 15px !important;
    font-weight: 700 !important;
    transition: transform 0.15s ease, border-color 0.2s ease, box-shadow 0.2s ease !important;
}

button.secondary:hover, .ippo-btn-secondary:hover {
    border-color: var(--ippo-gold) !important;
    box-shadow: 0 0 16px var(--ippo-gold-glow) !important;
    color: #ffffff !important;
}

button.secondary:active, .ippo-btn-secondary:active {
    transform: scale(0.97) !important;
}

/* ====== صندوق اللوجات (Terminal) ====== */
.ippo-terminal {
    background: #050508 !important;
    border: 1px solid rgba(255, 255, 255, 0.12) !important;
    border-top: 3px solid var(--ippo-red) !important;
    border-radius: 14px !important;
    padding: 16px !important;
    font-family: 'JetBrains Mono', monospace !important;
    font-size: 13px !important;
    line-height: 1.75 !important;
    max-height: 290px !important;
    overflow-y: auto !important;
    direction: ltr !important;
    text-align: left !important;
    box-shadow: inset 0 0 25px rgba(0, 0, 0, 0.85) !important;
}

.ippo-log-ok   { color: #22c55e; font-weight: 600; }
.ippo-log-err  { color: #ef4444; font-weight: 600; }
.ippo-log-warn { color: #eab308; font-weight: 600; }
.ippo-log-info { color: #94a3b8; }

/* ====== التوافق مع الموبايل ====== */
@media (max-width: 768px) {
    .gradio-container > .main { padding: 10px !important; }
    .ippo-step-card { padding: 16px !important; }
    .ippo-rounds-row { gap: 5px; }
    .ippo-round-node { padding: 8px 6px; font-size: 12px; flex-direction: column; gap: 4px; }
    .ippo-nav-row { flex-direction: column-reverse !important; gap: 10px !important; }
    button.primary, button.secondary { width: 100% !important; }
}
"""


_CLEAR_FLOW_CSS = """
    .clear-flow {direction:rtl; width:100%!important;max-width:860px;margin:auto}
    .gradio-container h1,.gradio-container h2,.gradio-container h3,.gradio-container p,.clear-flow p,.clear-flow strong,.clear-flow span,.clear-flow label {color:#f8fafc!important}
    [role=tab]{color:#94a3b8!important;font-weight:800!important} [role=tab][aria-selected=true]{color:#f59e0b!important;border-color:#dc2626!important}
    .clear-flow input,.clear-flow textarea,.clear-flow select,.clear-flow [role=listbox],.clear-flow [role=option] {background:#07070c!important;color:#f8fafc!important}
    .clear-flow label {background:transparent!important}
    .clear-flow input[type=radio],.clear-flow input[type=checkbox] {accent-color:#dc2626!important;appearance:auto!important;opacity:1!important}
    .clear-flow input[type=radio]:checked+span{color:#f59e0b!important;font-weight:700}
    .episode-picker label {cursor:pointer!important;min-height:44px!important;display:flex!important;align-items:center!important;gap:10px!important;border:1px solid rgba(255,255,255,.09)!important;border-radius:10px!important;background:#0c0c12!important}
    .episode-picker input[type=checkbox] {appearance:none!important;-webkit-appearance:none!important;display:inline-grid!important;place-content:center!important;flex:0 0 22px!important;width:22px!important;height:22px!important;min-width:22px!important;opacity:1!important;border:2px solid #64748b!important;border-radius:5px!important;background:#07070c!important;position:relative!important;pointer-events:auto!important;margin:0!important}
    .episode-picker input[type=checkbox]:checked {background:#dc2626!important;border-color:#f59e0b!important}
    .episode-picker input[type=checkbox]:checked::after {content:"✓";color:white!important;font-size:18px!important;font-weight:900!important;line-height:18px!important}
    .episode-picker label:has(input:checked) {background:rgba(220,38,38,.18)!important;border:1px solid #f59e0b!important}
    .clear-flow .file-preview, .clear-flow .file-preview table, .clear-flow .file-preview tr, .clear-flow .file-preview td {background:#0c0c12!important;color:#f8fafc!important}
    .clear-flow .file-preview a {color:#f59e0b!important}
    .clear-flow input[type=radio]:not(:disabled), .clear-flow label:has(input[type=radio]:not(:disabled)), .clear-flow input[type=checkbox]:not(:disabled) {cursor:pointer!important;pointer-events:auto!important}
    .clear-flow button {font-size:16px!important}
    .clear-flow .prose {line-height:1.8}
    """



_IPPO_GRADIO_CSS = """
    .ippo-s2 .gr-group, .ippo-s2 .gradio-group, .ippo-s2 div.group, .ippo-s2 [class*="group"]:not(.ippo-s2):not(.arena-card):not([class*="gradio-container"]) {background:rgba(255,255,255,.035)!important; border:1px solid rgba(255,255,255,.1)!important; border-radius:14px!important; color:#e5e7eb!important; box-shadow:none!important}
    .ippo-s2 .gr-group *, .ippo-s2 .gradio-group *, .ippo-s2 div.group * {color:inherit}
    .ippo-s2 .prose, .ippo-s2 .prose *, .ippo-s2 label span, .ippo-s2 .md * {color:#e5e7eb!important}
    .ippo-s2 .prose h3 {color:#fff!important; font-weight:800}
    .ippo-s2 .styler, .ippo-s2 .gr-group .styler {background:transparent!important; --block-background-fill:transparent!important; --background-fill-primary:transparent!important; --background-fill-secondary:transparent!important}
    .ippo-s2 .gr-group {--block-background-fill:transparent!important; --body-text-color:#e5e7eb!important; --block-label-text-color:#cbd5e1!important; --block-title-text-color:#e5e7eb!important}
    .gradio-container .main, .gradio-container .contain {max-width:820px!important} .ippo-led, .ippo-led * {direction:rtl} .ippo-led strong {unicode-bidi:isolate} .ippo-led .prose, .ippo-led h1 {margin:0}
    .arena-card {position:relative; background:rgba(13,13,18,.94)!important; border:1px solid rgba(220,38,38,.32)!important; border-radius:18px!important; padding:22px!important; overflow:hidden!important}
    .arena-card::before {content:""; position:absolute; top:0; right:0; left:0; height:22px; pointer-events:none; z-index:20; background:linear-gradient(#ef4444,#ef4444) top right/22px 3px no-repeat, linear-gradient(#ef4444,#ef4444) top right/3px 22px no-repeat, linear-gradient(#f59e0b,#f59e0b) top left/22px 3px no-repeat, linear-gradient(#f59e0b,#f59e0b) top left/3px 22px no-repeat}
    .arena-card::after {content:""; position:absolute; bottom:0; right:0; left:0; height:22px; pointer-events:none; z-index:20; background:linear-gradient(#f59e0b,#f59e0b) bottom right/22px 3px no-repeat, linear-gradient(#f59e0b,#f59e0b) bottom right/3px 22px no-repeat, linear-gradient(#ef4444,#ef4444) bottom left/22px 3px no-repeat, linear-gradient(#ef4444,#ef4444) bottom left/3px 22px no-repeat}
    .ippo-title {display:flex; align-items:center; justify-content:space-between; gap:12px; padding-bottom:12px; margin-bottom:14px; border-bottom:1px solid rgba(255,255,255,.1)}
    .ippo-title .t {display:flex; align-items:center; gap:10px; font-size:22px; font-weight:900; color:#fff}
    .ippo-title .badge {font-family:'Oswald',sans-serif; font-size:12px; letter-spacing:.12em; color:#fbbf24; background:rgba(220,38,38,.14); border:1px solid rgba(220,38,38,.4); padding:4px 10px; border-radius:4px}
    .gradio-container input[type=text], .gradio-container input[type=password], .gradio-container input[type=number], .gradio-container textarea, .gradio-container select, .gradio-container [data-testid=dropdown] input {background:#050507!important; border:1.5px solid rgba(220,38,38,.3)!important; border-radius:12px!important; color:#fff!important}
    .gradio-container input:hover, .gradio-container textarea:hover {border-color:rgba(245,158,11,.68)!important}
    .gradio-container input:focus, .gradio-container textarea:focus {border-color:#ef4444!important; box-shadow:0 0 0 3px rgba(220,38,38,.24)!important}
    .gradio-container .block, .gradio-container .form, .gradio-container .gap {background:transparent!important}
    .gradio-container [data-testid=file-upload], .gradio-container .file-preview-holder, .gradio-container button.center, .gradio-container .upload-container {background:radial-gradient(circle at 50% 0%,rgba(220,38,38,.08),transparent 65%),#050507!important; border:2px dashed rgba(220,38,38,.45)!important; border-radius:14px!important}
    .gradio-container .block.padded, .gradio-container .gr-group, .gradio-container .group {border-radius:14px!important}
    .gradio-container button.primary {background:linear-gradient(135deg,#ef4444 0%,#dc2626 55%,#991b1b 100%)!important; color:#fff!important; border:1.5px solid rgba(251,191,36,.65)!important; border-radius:12px!important; box-shadow:0 6px 22px rgba(220,38,38,.42), inset 0 1px 0 rgba(254,240,138,.38)!important; font-weight:800!important}
    .gradio-container button.secondary {background:#050507!important; color:#e2e8f0!important; border:1.5px solid rgba(220,38,38,.3)!important; border-radius:12px!important}
    .gradio-container button.secondary:hover {border-color:#f59e0b!important}
    .gradio-container .accordion, .gradio-container .label-wrap {background:#09090e!important}
    #ippo-decor ~ * {position:relative}
    .ippo-confirm {background:rgba(220,38,38,.10)!important; border:1.5px solid #ef4444!important; border-radius:14px!important; padding:16px!important; margin:12px 0!important}
    .ippo-confirm > *, .ippo-confirm .block, .ippo-confirm .form, .ippo-confirm .row {background:transparent!important; border:none!important; box-shadow:none!important; padding:0!important}
    .ippo-confirm *, .ippo-confirm p, .ippo-confirm strong {color:#fff!important}
    .ippo-confirm .row {display:flex!important; gap:12px!important; align-items:stretch!important; margin-top:12px}
    .ippo-confirm .row > * {flex:1 1 0!important; min-width:0!important}
    .ippo-confirm button {height:48px!important; min-height:48px!important; width:100%!important; margin:0!important}
    .ippo-confirm button.secondary {background:#050507!important; border:1.5px solid rgba(220,38,38,.3)!important}
    .ippo-wipe, button.ippo-wipe {background:linear-gradient(135deg,#ef4444 0%,#dc2626 55%,#991b1b 100%)!important; color:#fff!important; border:1.5px solid rgba(251,191,36,.65)!important; border-radius:12px!important; box-shadow:0 6px 22px rgba(220,38,38,.42), inset 0 1px 0 rgba(254,240,138,.38)!important; font-weight:800!important; min-height:52px!important; transition:transform .14s ease, box-shadow .22s ease, filter .22s ease}
    .ippo-wipe:hover:not(:disabled) {box-shadow:0 0 26px rgba(239,68,68,.72), 0 0 16px rgba(245,158,11,.48)!important; filter:brightness(1.07)}
    .ippo-wipe:active:not(:disabled) {transform:scale(.97)}
    .ippo-wipe:disabled {opacity:.45!important; filter:grayscale(.4)}
    .sb-prog-card {background:#09090e; border:1px solid rgba(220,38,38,.32); border-radius:14px; padding:16px; color:#f8fafc; box-shadow:inset 0 3px 14px rgba(0,0,0,.9)}
    .sb-prog-top {display:flex; align-items:flex-start; justify-content:space-between; gap:12px; margin-bottom:12px}
    .sb-prog-badge {font-family:'Oswald',sans-serif; font-size:12px; letter-spacing:.14em; color:#fbbf24; text-transform:uppercase}
    .sb-prog-title {font-size:17px; font-weight:800; color:#fff; margin-top:4px}
    .sb-prog-pct {font-family:'JetBrains Mono',monospace; font-size:20px; font-weight:700; color:#fbbf24}
    .sb-prog-track {position:relative; background:#050507; border:1.5px solid rgba(245,158,11,.42); border-radius:10px; height:22px; overflow:hidden; box-shadow:inset 0 3px 10px rgba(0,0,0,.95)}
    .sb-prog-fill {height:100%; background:repeating-linear-gradient(-45deg,rgba(255,255,255,.16) 0,rgba(255,255,255,.16) 8px,transparent 8px,transparent 16px), linear-gradient(90deg,#b91c1c 0%,#ef4444 48%,#f59e0b 86%,#fbbf24 100%); box-shadow:0 0 18px rgba(245,158,11,.72); transition:width .45s cubic-bezier(.22,1,.36,1)}
    .sb-mode-done .sb-prog-fill {background:repeating-linear-gradient(-45deg,rgba(255,255,255,.16) 0,rgba(255,255,255,.16) 8px,transparent 8px,transparent 16px), linear-gradient(90deg,#047857,#10b981); box-shadow:0 0 18px rgba(16,185,129,.6)}
    .sb-mode-error .sb-prog-fill {background:#991b1b; box-shadow:0 0 14px rgba(220,38,38,.6)}
    .sb-prog-meta {display:flex; flex-wrap:wrap; gap:8px 16px; margin-top:12px; font-family:'JetBrains Mono',monospace; font-size:12px; color:#cbd5e1}
    .sb-prog-meta span {color:#cbd5e1}
    .sb-grind {margin-top:14px} .sb-grind-head {display:flex; gap:12px; justify-content:space-between; margin-bottom:6px; font-size:12px; color:#cbd5e1}
    .sb-rank-live {color:#fbbf24; font-family:'Oswald',sans-serif; letter-spacing:.12em}

    .ippo-drop [data-testid=block-label], .ippo-drop label {display:none!important}
    .ippo-drop {background:transparent!important; border:none!important; box-shadow:none!important}
    .ippo-drop .upload-container {position:relative; display:flex!important; flex-direction:column!important; align-items:center!important; justify-content:flex-end!important; min-height:170px!important; height:auto!important; padding:70px 20px 22px!important; text-align:center; cursor:pointer;
      background:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A//www.w3.org/2000/svg%22%20viewBox%3D%220%200%2048%2048%22%20fill%3D%22none%22%3E%3Cpath%20d%3D%22M8%2032C8%2022%2015%2015%2024%2015C33%2015%2040%2022%2040%2032H8Z%22%20fill%3D%22%2318181b%22%20stroke%3D%22%23f59e0b%22%20stroke-width%3D%222%22/%3E%3Crect%20x%3D%226%22%20y%3D%2232%22%20width%3D%2236%22%20height%3D%225%22%20rx%3D%222.5%22%20fill%3D%22%23dc2626%22%20stroke%3D%22%23fbbf24%22%20stroke-width%3D%221.4%22/%3E%3Ccircle%20cx%3D%2224%22%20cy%3D%2211%22%20r%3D%223%22%20fill%3D%22%23fbbf24%22/%3E%3Cpath%20d%3D%22M18%2024H30M21%2020V28M27%2020V28%22%20stroke%3D%22%23ef4444%22%20stroke-width%3D%221.6%22%20stroke-linecap%3D%22round%22/%3E%3C/svg%3E") no-repeat 50% 22px/44px 44px,
        linear-gradient(#ef4444,#ef4444) top 8px right 8px/12px 2px no-repeat, linear-gradient(#ef4444,#ef4444) top 8px right 8px/2px 12px no-repeat,
        linear-gradient(#f59e0b,#f59e0b) top 8px left 8px/12px 2px no-repeat, linear-gradient(#f59e0b,#f59e0b) top 8px left 8px/2px 12px no-repeat,
        linear-gradient(#f59e0b,#f59e0b) bottom 8px right 8px/12px 2px no-repeat, linear-gradient(#f59e0b,#f59e0b) bottom 8px right 8px/2px 12px no-repeat,
        linear-gradient(#ef4444,#ef4444) bottom 8px left 8px/12px 2px no-repeat, linear-gradient(#ef4444,#ef4444) bottom 8px left 8px/2px 12px no-repeat,
        radial-gradient(circle at 50% 0%,rgba(220,38,38,.08),transparent 65%), #050507!important;
      border:2px dashed rgba(220,38,38,.45)!important; border-radius:14px!important; transition:all .24s ease}
    .ippo-drop .upload-container:hover {border-color:#f59e0b!important; box-shadow:0 0 24px rgba(220,38,38,.22), inset 0 0 16px rgba(245,158,11,.08)}
    .ippo-drop .upload-container [data-testid=upload-text] {display:none!important}
    .ippo-drop .upload-container::before {content:"اسحب الملف هنا، أو اضغط للاختيار"; font-weight:800; font-size:16px; color:#fff}
    .ippo-drop .upload-container::after {content:""; font-family:'JetBrains Mono',monospace; font-size:12px; color:#64748b; margin-top:4px}
    .ippo-drop-vid .upload-container::before {content:"اسحب ملف الفيديو أو التورنت هنا، أو اضغط للاختيار"}
    .ippo-drop-vid .upload-container::after {content:"MKV • MP4 • TORRENT"}
    .ippo-drop-tor .upload-container::before {content:"اسحب ملف التورنت هنا، أو اضغط للاختيار"}
    .ippo-drop-tor .upload-container::after {content:"TORRENT"}
    .ippo-drop-sub .upload-container::before {content:"اسحب ملف الترجمة هنا، أو اضغط للاختيار"}
    .ippo-drop-sub .upload-container::after {content:"ASS • SRT"}
"""


def _ippo_title(n, tag, text):
    return ('<div class="ippo-title"><div class="t"><span class="title-slash"></span>' + html.escape(text) +
            '</div><span class="badge">ROUND 0%d • %s</span></div>' % (n, tag))


def build_ui() -> gr.Blocks:
    """Independent tab instances. Only the current step is shown in each tab."""
    cfg = load_settings()

    css = IPPO_CSS + THEME_CSS + _CLEAR_FLOW_CSS + _IPPO_GRADIO_CSS
    kwargs = _build_blocks_kwargs()
    if "css" in kwargs:
        kwargs["css"] = css
    if "head" in kwargs:
        kwargs["head"] = THEME_HEAD
    with gr.Blocks(**kwargs) as demo:
        gr.HTML("<style>" + css + "</style>")
        gr.HTML(HEADER_HTML)
        with gr.Column(elem_classes=["clear-flow"]):
            _build_clear_flow(cfg, demo=demo)
    return demo


def _wizard_source_text(source, uploaded_file):
    """Use one explicit source, never silently prefer links over an upload."""
    source = (source or "").strip()
    if uploaded_file:
        if source:
            raise ValueError("اختار مصدر واحد: امسح الروابط أو احذف الملف المرفوع.")
        path = Path(str(uploaded_file))
        if not path.is_file():
            raise ValueError("الملف المرفوع مش موجود. ارفعه تاني.")
        return str(path)
    return source



def _wipe_episode_files(items, job_state, keep_outputs: bool = False):
    """Delete only what this single-episode run created: its raw download folder and optionally its output folder."""
    removed = []
    roots = [RAW_CACHE_ROOT.resolve(), STORAGE_ROOT.resolve()]
    cands = []
    for item in items or []:
        try:
            p = Path(item["path"]).resolve()
        except Exception:
            continue
        base = (RAW_CACHE_ROOT / "single").resolve()
        # raw download lives in RAW_CACHE_ROOT/single/<hash>/...
        if base in p.parents:
            cands.append(base / p.relative_to(base).parts[0])
        else:
            cands.append(p)  # a file inside the raw cache
    folder = (job_state or {}).get("folder")
    if folder and not keep_outputs:
        cands.append(Path(folder))
    for p in cands:
        try:
            p = p.resolve()
            if p in roots or not any(r in p.parents for r in roots) or not p.exists():
                continue
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink()
            removed.append(str(p))
        except Exception:
            continue
    return removed


def _clamp_batch_size(batch_size=None) -> int:
    try:
        return max(1, min(24, int(batch_size or BATCH_SIZE)))
    except Exception:
        return BATCH_SIZE


def _batch_slice(selected, mapping, pos, batch_size=None):
    """Episodes picked in the batch tool are processed batch_size (up to 24) at a time, in listing order."""
    bsz = _clamp_batch_size(batch_size)
    order = {k: i for i, k in enumerate((mapping or {}).keys())}
    ordered = sorted(selected or [], key=lambda v: order.get(v, 10 ** 9))
    return ordered[pos:pos + bsz], ordered


def _batch_total_text(n, batch_size=None):
    n = int(n or 0)
    if not n:
        return "المختار: ٠ حلقات"
    bsz = _clamp_batch_size(batch_size)
    batches = -(-n // bsz)
    return f"المختار: {n} حلقات · {batches} دفعات (حتى {bsz} حلقة في الدفعة)"


def _mirai_prefetch(items, choices, forced_slug: str = ""):
    """Search MiraiAnime by BASE anime name only, pick the matching season (by number or arc name),
    and extract each episode's Arabic subtitle."""
    updated = dict(choices or {})
    found, missing, notes = [], [], []
    cache = {}
    work = RAW_CACHE_ROOT / "_mirai"
    for item in items or []:
        entry = dict(updated.get(item["path"], {}))
        if entry.get("subtitle") and not forced_slug:
            continue  # he already picked a file for this episode
        ep = extract_episode_number(item["name"])
        if ep is None:
            m_lbl = re.search(r"EP\s*0*(\d+)", str(item.get("ep_label") or ""), re.I)
            if m_lbl:
                ep = int(m_lbl.group(1))
        if ep is None:
            missing.append(item["name"])
            continue
        ep = int(ep)
        res = mirai_subs.fetch_subtitle(
            item.get("series", ""),
            ep,
            work,
            lambda m: notes.append(m),
            cache,
            item.get("name", ""),
            season_hint=item.get("season_label", ""),
            season_aliases=item.get("season_aliases"),
            base_aliases=item.get("base_aliases"),
            forced_slug=forced_slug,
        )
        parsed_mirai = []
        try:
            parsed_mirai = parse_source_subtitles(res["path"]) if res else []
            ok = bool(parsed_mirai)
            if ok and item.get("path") and Path(item["path"]).is_file():
                try:
                    _, _, _, vid_dur = probe_video_info(item["path"])
                    max_sub_s = max((float(e.end_ms) / 1000.0 for e in parsed_mirai), default=0.0)
                    ar_dlg = sum(1 for e in parsed_mirai if re.search(r"[\u0600-\u06FF]", getattr(e, "plain_text", "")))
                    if vid_dur > 60.0 and max_sub_s > (vid_dur + 60.0):
                        ok = False
                        notes.append(f"⚠️ تم رفض ترجمة ميرياي لـ EP{ep}: التوقيت ({max_sub_s:.0f}ث) أطول من مدة الفيديو ({vid_dur:.0f}ث).")
                    elif ar_dlg < 15:
                        ok = False
                        notes.append(f"⚠️ تم رفض ترجمة ميرياي لـ EP{ep}: عدد الأسطر العربية قليل جداً ({ar_dlg}).")
                except Exception:
                    pass
        except Exception:
            ok = False
        if not ok:
            if forced_slug and entry.get("source_kind") == "mirai":
                entry.pop("subtitle", None)
                entry.pop("source_kind", None)
                entry["mode"] = "أوتوماتيك"
                updated[item["path"]] = entry
            missing.append(f"EP{ep}")
            continue
        src = Path(res["path"])
        dest_dir = RAW_CACHE_ROOT / "_wizard_subs" / hashlib.sha256(item["path"].encode()).hexdigest()
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / ("subtitle" + src.suffix.lower())
        shutil.copy2(src, dest)
        ar_cnt = sum(1 for e in parsed_mirai if re.search(r"[\u0600-\u06FF]", getattr(e, "plain_text", "")))
        entry.update({"mode": "ترجمة يدوية", "subtitle": str(dest), "source_kind": "mirai",
                      "translator": res.get("translator", ""), "mirai_file": str(src),
                      "mirai_title": res.get("title", ""), "mirai_matched": res.get("matched_file", "")})
        updated[item["path"]] = entry
        found.append(f"EP{ep} ← {res.get('title', '')} | `{res.get('matched_file', src.name)}` ({ar_cnt} سطر عربي ✓)")
    lines = []
    if found:
        lines.append("✓ ترجمة جاهزة من miraianime:\n- " + "\n- ".join(found) + "\n\nهتتحرق بستايلنا من غير أي API (ولو لقيت الموسم مش مطابق غيّره من القائمة تحت أو اضغط تجاهل miraianime).")
    if missing:
        lines.append("⚠️ مفيش ترجمة جاهزة لـ " + "، ".join(missing) + ". تم تجهيز ملف الإنجليزي والبرومبت بالأسفل لتترجمه عند الذكاء الاصطناعي وترفعه للحرق.")
    if notes:
        lines.extend(notes[-3:])
    if not found and not missing:
        lines.append("مفيش حاجة اتبحث عنها.")
    return updated, "\n\n".join(lines)


def _wizard_english_track(path: str):
    """Pick the best supported non-Arabic subtitle track (preferring full English dialogue)."""
    try:
        tracks = [
            t for t in _wizard_subtitle_tracks(path)
            if t.get("supported")
            and str(t.get("tags", {}).get("language", "")).strip().lower() not in {"ar", "ara", "arabic"}
        ]
    except Exception:
        return None
    if not tracks:
        return None

    def _score(t: Dict[str, Any]):
        tags = t.get("tags", {}) or {}
        flags = t.get("disposition", {}) or {}
        lang = str(tags.get("language", "")).strip().lower()
        title = str(tags.get("title", "")).strip().lower()
        is_en = lang in {"en", "eng", "english"}
        not_signs = ("sign" not in title) and ("song" not in title) and ("karaoke" not in title)
        not_forced = not bool(flags.get("forced"))
        is_def = bool(flags.get("default"))
        return (is_en, not_forced, not_signs, is_def)

    return max(tracks, key=_score)


def _load_glossary_hint_lines(series_name: str, limit: int = 45) -> List[str]:
    slug = _glossary_slug(series_name or "")
    gp = _glossary_dir() / f"{slug}.json"
    data: Optional[Dict[str, Any]] = None
    if gp.is_file():
        try:
            data = json.loads(gp.read_text(encoding="utf-8"))
        except Exception:
            data = None
    if not data and (series_name or "").strip():
        try:
            import vault_cli
            remote_g = vault_cli.pull_glossary(slug)
            if isinstance(remote_g, dict) and any(remote_g.get(s) for s in ("names", "transliterate", "translate")):
                data = remote_g
        except Exception:
            pass
    if not isinstance(data, dict):
        return []

    out: List[str] = []
    names = data.get("names") or data.get("characters") or {}
    if isinstance(names, dict):
        for k, v in names.items():
            ks = str(k).strip()
            if not ks:
                continue
            if isinstance(v, dict):
                ar = str(v.get("ar", "")).strip()
                gd = str(v.get("gender", "")).strip().lower()
                g_lbl = " (مذكر)" if gd == "m" else (" (مؤنث)" if gd == "f" else "")
                if ar:
                    out.append(f"- {ks} => {ar}{g_lbl}")
            elif str(v).strip():
                out.append(f"- {ks} => {str(v).strip()}")
            if len(out) >= limit:
                return out

    for sec_key, sec_lbl in (("transliterate", "نطق"), ("translate", "مصطلح"), ("terms", "")):
        sec = data.get(sec_key) or {}
        if not isinstance(sec, dict):
            continue
        for k, v in sec.items():
            ks, vs = str(k).strip(), str(v).strip()
            if ks and vs:
                tag = f" [{sec_lbl}]" if sec_lbl else ""
                out.append(f"- {ks} => {vs}{tag}")
            if len(out) >= limit:
                return out
    return out


def _prepare_ai_handoff(items: Any, selections: Any, disable_api: bool = True) -> Tuple[List[str], List[str], str, str]:
    """Check which episodes still lack Arabic subtitles, export their English source files,
    and build a ready-to-copy translation prompt for external AI (e.g. Gemini Pro / ChatGPT)."""
    missing_labels: List[str] = []
    no_track_labels: List[str] = []
    en_files: List[str] = []
    export_root = RAW_CACHE_ROOT / "_ai_en_exports"
    export_root.mkdir(parents=True, exist_ok=True)

    series_display = ""
    season_display = ""
    for item in items or []:
        if not series_display:
            series_display = str(item.get("series") or "").strip()
        if not season_display:
            season_display = str(item.get("season_label") or "").strip()
        entry = (selections or {}).get(item["path"], {})
        sub_p = str(entry.get("subtitle") or "").strip()
        has_manual = (entry.get("mode") == "ترجمة يدوية" and bool(sub_p) and Path(sub_p).is_file())
        if has_manual:
            continue
        try:
            if _wizard_arabic_track(item["path"]) is not None:
                continue
        except Exception:
            pass

        ep_lbl = str(item.get("ep_label") or "").strip()
        if not ep_lbl:
            epn = extract_episode_number(item.get("name", ""))
            ep_lbl = f"EP{int(epn)}" if epn is not None else Path(item.get("name", "episode")).stem
        missing_labels.append(ep_lbl)

        trk = _wizard_english_track(item["path"])
        if trk is not None:
            try:
                raw_exp = Path(_wizard_export_track(item["path"], trk))
                s_core = dotted_core(_build_naming_series(series_display, season_display)) or "Anime"
                clean_name = f"{s_core}.{ep_lbl}.en{raw_exp.suffix.lower()}"
                dest = export_root / clean_name
                shutil.copy2(raw_exp, dest)
                en_files.append(str(dest))
            except Exception:
                no_track_labels.append(ep_lbl)
        else:
            no_track_labels.append(ep_lbl)

    if not missing_labels:
        return [], [], "", ""

    full_title = _build_naming_series(series_display or "Anime", season_display)
    files_str = "، ".join(Path(p).name for p in en_files) if en_files else "ملف الترجمة المرفق"
    glossary_lines = _load_glossary_hint_lines(series_display)
    glossary_block = (
        "\n\n### قاموس تثبيت الأسماء والمصطلحات (التزم بهذه الكتابة والجنس بدقة دون تغيير):\n"
        + "\n".join(glossary_lines)
        if glossary_lines
        else "\n\n### تثبيت الأسماء:\n- ثبّت تهجئة كل أسماء الشخصيات والمدن والتقنيات طوال الحلقة، واكتب الأسماء الأجنبية بنطقها الصحيح بالعربية (چ لصوت j وڤ لصوت v إن لزم)."
    )
    idiom_hints = ""
    style_examples = ""
    try:
        prof_h = ensure_style_profile()
        idioms_d = prof_h.get("avoid_literal_idioms") or {}
        if isinstance(idioms_d, dict) and idioms_d:
            sample_id = [f"- {k} ← {v}" for k, v in list(idioms_d.items())[:8]]
            idiom_hints = "\n\n### أمثلة لتجنب الترجمة الحرفية:\n" + "\n".join(sample_id)
        ext_ex = prof_h.get("external_prompt_examples") or []
        if isinstance(ext_ex, list) and ext_ex:
            style_examples = "\n\n### نماذج حية من روح وصياغة المترجم (حاكِ هذا النفس):\n" + "\n".join(f"- {x}" for x in ext_ex[:12])
    except Exception:
        pass

    prompt_txt = (
        f"أنت مترجم أنمي محترف تحاكي بدقة أسلوب وصوت فريق Celestial-Dragons للأنمي: {full_title} ({', '.join(missing_labels)}).\n"
        f"أرفقت لك ملف الترجمة الإنجليزية ({files_str}). المطلوب ترجمة بشرية طبيعية تماماً لا تبدو كذكاء اصطناعي:\n"
        "1. الأسلوب والنفس: عربية فصحى أدبية مكثفة وقصيرة ورشيقة (وسيط 20-30 حرفاً للسطر). ممنوع تماماً حشو الذكاء الاصطناعي (مثل: في الواقع، يبدو أنني، سأقوم بـ، لا بد أن هذا)، وممنوع الترجمة الحرفية.\n"
        "2. انضباط علامات التعجب (!) والاستفهام (؟): ممنوع إضافة (!) من تلقاء نفسك في الجمل الخبرية أو الهادئة أو بعد (يا/آه/أوه). لا تضع (!) إلا عند الصراخ أو الصدمة الشديدة أو الحسم الحاد (~15% من الجمل فقط وممنوع !! نهائياً). نوّع أدوات الاستفهام بأسلوب عربي أصيل (أ...؟، هلّا ...؟، لمَ ...؟، ما الأمر؟) بدل تكرار (هل).\n"
        "3. النبرة والتشكيل والألقاب: استخدم التشكيل الوظيفي الخفيف فقط عند اللزوم (أخيرًا، قليلًا، تبًا، قلتَ/أتيتِ)، واحفظ الألقاب اليابانية متصلة بشرطة (-سان، -كن، -تشان، -سينباي) والتلعثم مثل (مـ-متى).\n"
        "4. التنسيق: اكتب الترقيم العربي القياسي طبيعياً في نهاية الجملة (. أو ! أو ؟ أو ...) وسأقوم أنا بضبط اتجاه العرض عند الحرق. حافظ على كامل بنية الملف (توقيتات .ass/.srt وترويسات و\\N وأقواس {...} دون كسر؛ وترجم Signs باختصار).\n"
        "5. الإخراج: أخرج ملف الترجمة كاملاً للتحميل أو داخل Code Block واحد كامل دون اختصار، وأضف بعده قائمة بأسماء الشخصيات الجديدة بصيغة (English => العربي (مذكر/مؤنث)) لتثبيتها في الحلقات القادمة."
        f"{glossary_block}{idiom_hints}{style_examples}"
    )

    alert_lines = [
        f"🛑 **لم يتم العثور على ترجمة عربية جاهزة للحلقات:** `{'` ، `'.join(missing_labels)}`",
    ]
    if en_files:
        alert_lines.append("1️⃣ حمّل ملف الترجمة الإنجليزية من الصندوق تحت ← 2️⃣ انسخ البرومبت المجهز وضعه مع الملف في **Gemini / ChatGPT** ← 3️⃣ ارفع الملف العربي المترجم هنا للحرق مباشرة (بدون استخدام أي API).")
    if no_track_labels:
        alert_lines.append(f"⚠️ الحلقات ({', '.join(no_track_labels)}) مفيش جواها مسار ترجمة نصي — لو عندك ملف ترجمة خارجي ارفعه مباشرة تحت.")
    return missing_labels, en_files, prompt_txt, "\n\n".join(alert_lines)


def _apply_bulk_arabic_uploads(uploaded_files: Any, items: Any, selections: Any, disable_api: bool = True):
    """Match one or more externally translated (.srt/.ass) files to missing episodes in Step 2."""
    updated = dict(selections or {})
    file_list = []
    for f in (uploaded_files or []):
        fp = str(f.name if hasattr(f, "name") else f).strip()
        if fp and Path(fp).is_file():
            file_list.append(Path(fp))
    if not file_list or not items:
        miss, en_f, pr, al = _prepare_ai_handoff(items, updated, disable_api)
        return updated, gr.update(visible=bool(miss)), al, pr, en_f, None

    missing_items = []
    for it in items:
        ent = updated.get(it["path"], {})
        sp = str(ent.get("subtitle") or "").strip()
        has_m = (ent.get("mode") == "ترجمة يدوية" and bool(sp) and Path(sp).is_file())
        has_ar = False
        if not has_m:
            try:
                has_ar = _wizard_arabic_track(it["path"]) is not None
            except Exception:
                has_ar = False
        if not has_m and not has_ar:
            missing_items.append(it)

    linked: List[str] = []
    errors: List[str] = []

    def _item_ep(it_d: Dict[str, Any]) -> Optional[int]:
        n = extract_episode_number(it_d.get("name", ""))
        if n is None:
            m = re.search(r"EP\s*0*(\d+)", str(it_d.get("ep_label") or ""), re.I)
            if m:
                n = int(m.group(1))
        return int(n) if n is not None else None

    for fp in file_list:
        if fp.suffix.lower() not in (".srt", ".ass") or not parse_source_subtitles(str(fp)):
            errors.append(f"`{fp.name}`: ملف ترجمة غير صالح أو فاضي")
            continue
        target_item = None
        if len(file_list) == 1 and len(missing_items) == 1:
            target_item = missing_items[0]
        elif len(file_list) == 1 and len(items) == 1:
            target_item = items[0]
        else:
            f_ep = extract_episode_number(fp.name)
            if f_ep is None:
                m_d = re.search(r"(?:^|[^0-9])0*(\d{1,4})(?:[^0-9]|$)", fp.stem)
                if m_d:
                    f_ep = int(m_d.group(1))
            if f_ep is not None:
                for cand in (missing_items or items):
                    if _item_ep(cand) == int(f_ep):
                        target_item = cand
                        break
                if target_item is None and missing_items:
                    for cand in items:
                        if _item_ep(cand) == int(f_ep):
                            target_item = cand
                            break
        if target_item is None:
            errors.append(f"`{fp.name}`: ما عرفتش أطابقه برقم حلقة — ارفعه في خانة الحلقة نفسها تحت")
            continue
        updated = _wizard_choice("ترجمة يدوية", str(fp), updated, target_item)[0]
        updated[target_item["path"]].pop("source_kind", None)
        lbl = target_item.get("ep_label") or target_item.get("name")
        linked.append(f"{lbl} ← `{fp.name}`")

    miss, en_f, pr, al = _prepare_ai_handoff(items, updated, disable_api)
    msg_parts = []
    if linked:
        msg_parts.append("✅ **تم ربط ملفات الترجمة العربية المترجمة:** " + " | ".join(linked))
    if errors:
        msg_parts.append("⚠️ " + " | ".join(errors))
    if al:
        msg_parts.append(al)
    elif linked and not miss:
        msg_parts.append("🎉 **كل الحلقات جاهزة الآن!** اضغط **«ابدأ الترجمة والحرق والرفع»** بالأسفل.")
    show_box = bool(miss or errors)
    return updated, gr.update(visible=show_box), "\n\n".join(msg_parts), pr, en_f, None


def _handoff_target_dd(items: Any, selections: Any):
    """Build episode choices for the pasted-subtitle dropdown, defaulting to the first episode missing Arabic."""
    choices_dd: List[Tuple[str, str]] = []
    first_missing = None
    for it in (items or []):
        lbl = f"{it.get('ep_label') or 'EP'} — {it.get('name', '')}"
        p = str(it.get("path") or "")
        if not p:
            continue
        choices_dd.append((lbl, p))
        if first_missing is None:
            ent = (selections or {}).get(p, {})
            sp = str(ent.get("subtitle") or "").strip()
            has_m = (ent.get("mode") == "ترجمة يدوية" and bool(sp) and Path(sp).is_file())
            has_ar = False
            if not has_m:
                try:
                    has_ar = _wizard_arabic_track(p) is not None
                except Exception:
                    has_ar = False
            if not has_m and not has_ar:
                first_missing = p
    val = first_missing or (choices_dd[0][1] if choices_dd else None)
    return gr.update(choices=choices_dd, value=val)


def _apply_pasted_arabic_subtitle(raw_text: str, target_path: Optional[str], items: Any, selections: Any, disable_api: bool = True):
    """Convert raw pasted .ass or .srt subtitle text (even inside a markdown code block) into a file and attach it."""
    updated = dict(selections or {})
    txt = (raw_text or "").strip()
    if not txt:
        miss, en_f, pr, al = _prepare_ai_handoff(items, updated, disable_api)
        return updated, gr.update(visible=bool(miss or True)), "⚠️ الصق نص الترجمة الأول.\n\n" + al, pr, en_f, raw_text

    # Unwrap markdown code fences (```ass ... ``` / ```srt ... ```) if pasted straight from Gemini/Claude
    m_fence = re.search(r"```(?:ass|ssa|srt|plaintext|text)?\s*\n(.*?)```", txt, flags=re.S | re.I)
    if m_fence:
        txt = m_fence.group(1).strip()

    is_ass = bool(re.search(r"(?im)^(?:\[Script Info\]|\[Events\]|Dialogue:)", txt))
    ext = ".ass" if is_ass else ".srt"

    target_item = None
    if target_path:
        for it in (items or []):
            if it.get("path") == target_path:
                target_item = it
                break
    if target_item is None and items:
        for it in items:
            ent = updated.get(it["path"], {})
            sp = str(ent.get("subtitle") or "").strip()
            if not (ent.get("mode") == "ترجمة يدوية" and sp and Path(sp).is_file()):
                target_item = it
                break
        if target_item is None:
            target_item = items[0]

    if target_item is None:
        return updated, gr.skip(), "⚠️ مفيش حلقة محددة لربط الترجمة بيها.", gr.skip(), gr.skip(), raw_text

    paste_dir = RAW_CACHE_ROOT / "_ai_ar_pastes"
    paste_dir.mkdir(parents=True, exist_ok=True)
    ep_lbl = str(target_item.get("ep_label") or "EP").strip()
    h = hashlib.sha256(target_item["path"].encode()).hexdigest()[:10]
    out_file = paste_dir / f"{ep_lbl}_{h}{ext}"
    out_file.write_text(txt, encoding="utf-8")

    if not parse_source_subtitles(str(out_file)):
        miss, en_f, pr, al = _prepare_ai_handoff(items, updated, disable_api)
        err = "❌ النص الملصوق مش بصيغة `.srt` أو `.ass` صالحة (تأكد إنه فيه التوقيتات والسطور كاملة من غير قص)."
        return updated, gr.update(visible=True), err + ("\n\n" + al if al else ""), pr, en_f, raw_text

    updated = _wizard_choice("ترجمة يدوية", str(out_file), updated, target_item)[0]
    updated[target_item["path"]].pop("source_kind", None)

    miss, en_f, pr, al = _prepare_ai_handoff(items, updated, disable_api)
    msg_ok = f"✅ **تم اعتماد النص الملصوق وربطه بـ {ep_lbl}!**"
    if al:
        msg_final = msg_ok + "\n\n" + al
    else:
        msg_final = msg_ok + "\n\n🎉 **كل الحلقات جاهزة الآن!** اضغط **«ابدأ الترجمة والحرق والرفع»** بالأسفل."
    return updated, gr.update(visible=bool(miss)), msg_final, pr, en_f, ""


def _save_external_glossary_notes(
    raw_text: str,
    items: Any,
    selections: Any,
    anime_typed: str,
    series_pick_val: str,
    disable_api: bool = True,
):
    """Parse external character/term lines (e.g. 'Maomao => ماوماو (مؤنث)') and persist to the series glossary + Cloudflare."""
    txt = (raw_text or "").strip()
    if not txt:
        return "⚠️ الصق قائمة الأسماء والمصطلحات الأول.", gr.skip(), ""

    s_name = _resolve_series_name(series_pick_val, anime_typed)
    if not s_name and items:
        s_name = str(items[0].get("series") or "").strip()
    if not s_name:
        return "⚠️ اسم الأنمي غير محدد لحفظ القاموس.", gr.skip(), raw_text

    slug = _glossary_slug(s_name)
    gp = _glossary_dir() / f"{slug}.json"
    merged: Dict[str, Any] = {
        "series": s_name,
        "names": {},
        "transliterate": {},
        "translate": {},
        "keep_honorifics": True,
    }
    if gp.is_file():
        try:
            loaded = json.loads(gp.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                merged.update(loaded)
        except Exception:
            pass
    else:
        try:
            import vault_cli
            remote_g = vault_cli.pull_glossary(slug)
            if isinstance(remote_g, dict):
                merged.update(remote_g)
        except Exception:
            pass

    for sec in ("names", "transliterate", "translate"):
        if not isinstance(merged.get(sec), dict):
            merged[sec] = {}

    added = 0
    for line in txt.splitlines():
        ln = re.sub(r"^\s*[-*•\d.)]+\s*", "", line).strip()
        if not ln:
            continue
        m_kv = re.split(r"\s*(?:=>|->|←|:|=)\s*", ln, maxsplit=1)
        if len(m_kv) != 2:
            continue
        src_k, rhs = m_kv[0].strip(), m_kv[1].strip()
        if not src_k or not rhs:
            continue

        section = "names"
        if "[نطق]" in rhs:
            section = "transliterate"
            rhs = rhs.replace("[نطق]", "").strip()
        elif "[مصطلح]" in rhs:
            section = "translate"
            rhs = rhs.replace("[مصطلح]", "").strip()

        gender = "u"
        m_g = re.search(r"[\(\[](مؤنث|مذكر|f|m)[\)\]]\s*$", rhs, re.I)
        if m_g:
            g_tok = m_g.group(1).lower()
            gender = "f" if g_tok in ("مؤنث", "f") else "m"
            rhs = rhs[: m_g.start()].strip()
        if not rhs:
            continue

        if section == "names":
            merged["names"][src_k] = {"ar": rhs, "gender": gender}
        else:
            merged[section][src_k] = rhs
        added += 1

    if not added:
        return "⚠️ ما عرفتش أقرأ أسماء بصيغة `Name => الاسم` من النص الملصوق.", gr.skip(), raw_text

    save_series_glossary(s_name, merged)
    pr_upd = gr.skip()
    if items and bool(disable_api):
        _miss, _en, pr_new, _al = _prepare_ai_handoff(items, selections, True)
        if pr_new:
            pr_upd = pr_new
    return f"✅ تم تثبيت وحفظ **+{added}** اسم/مصطلح لـ «{s_name}» على البود + Cloudflare (وتحدّث البرومبت تلقائياً!).", pr_upd, ""


def _delete_batch_subs(items, choices):
    """After the batch is burned: delete only this batch's subtitle files (the extracted miraianime files and our copies)."""
    roots = [RAW_CACHE_ROOT.resolve()]
    for item in items or []:
        entry = (choices or {}).get(item["path"], {})
        if entry.get("source_kind") != "mirai":
            continue
        for key in ("subtitle", "mirai_file"):
            try:
                f = Path(entry.get(key, "")).resolve()
                if f.is_file() and any(r in f.parents for r in roots):
                    f.unlink()
            except Exception:
                pass


def _build_clear_flow(cfg, demo=None):
    manifest = gr.State([])
    choices = gr.State({})
    file_map = gr.State({})
    job = gr.State({})
    upload_status = gr.State("")
    batch_pos = gr.State(0)
    batch_go = gr.State("")

    _det_gpu_name, _det_gpu_rate = cost_tracker.detect_gpu_and_rate()
    _init_gpu_rate = float(cfg["gpu_hourly_rate"]) if cfg.get("gpu_hourly_rate") is not None else _det_gpu_rate
    _init_r2_budget = float(cfg.get("r2_monthly_budget") or 10.0)
    _init_pod_storage = float(cfg.get("pod_storage_usd_month") or 0.0)
    _init_sum = cost_tracker.build_cost_summary(_init_gpu_rate, _init_r2_budget, _init_pod_storage)

    cost_strip_html = gr.HTML(cost_tracker.render_cost_strip_html(_init_sum))
    with gr.Accordion("📊 لوحة التكاليف والميزانية (Cost Dashboard — RunPod GPU + Cloudflare R2 + AI)", open=False):
        with gr.Row():
            gpu_rate_ctrl = gr.Number(value=_init_gpu_rate, precision=3, minimum=0, label=f"💵 سعر كرت RunPod ($/ساعة) · المكتشف: {_det_gpu_name}")
            r2_budget_ctrl = gr.Number(value=_init_r2_budget, precision=2, minimum=0, label="☁️ ميزانية Cloudflare R2 الشهرية ($)")
            pod_storage_ctrl = gr.Number(value=_init_pod_storage, precision=2, minimum=0, label="💾 تكلفة مساحة البود ($/شهر - اختياري)")
        with gr.Row():
            cost_refresh_btn = gr.Button("🔄 تحديث الأرقام وفحص Cloudflare R2 الآن", variant="primary", size="sm")
            cost_reset_btn = gr.Button("🗑️ تصفير سجل الدفعات", variant="secondary", size="sm")
        cost_dash_html = gr.HTML(cost_tracker.render_cost_dashboard_html(_init_sum))

    with gr.Accordion("🤖 نظام الأتمتة الكاملة (Vast.ai + RSS الحلقات الجديدة + طابور المواسم القديمة + النشر المباشر لووردبريس)", open=False):
        import auto_queue as _aq_mod
        import vast_orchestrator as _vo_mod
        import wp_publisher as _wp_mod
        _init_secs = json.loads(SECRETS_FILE.read_text(encoding="utf-8")) if SECRETS_FILE.is_file() else {}
        if not isinstance(_init_secs, dict):
            _init_secs = {}
        _init_q = _aq_mod.load_queues()
        _init_wp_u, _init_wp_k = _wp_mod.resolve_wp_credentials(
            site_url=str(cfg.get("wp_site_url") or _init_secs.get("WP_SITE_URL") or ""),
            ingest_key=str(_init_secs.get("WP_INGEST_KEY") or ""),
        )
        gr.Markdown("النظام يراقب **Nyaa RSS** + **طابور المواسم القديمة** كل 20 دقيقة عبر GitHub Actions بتكلفة **$0 خمول**، ويُشغّل كرت **Vast.ai** عند وجود حلقات جديدة فقط، ويترجم بـ **Mirai ← Gemini ← DeepSeek** ويرسل الحلقات **مباشرة لووردبريس** (فيُنشر في تيليجرام والتطبيق تلقائياً).")
        with gr.Row():
            auto_wp_url = gr.Textbox(value=_init_wp_u, label="🌐 رابط موقع ووردبريس (WP_SITE_URL)", placeholder="https://animerza.com")
            auto_wp_key = gr.Textbox(value=_init_wp_k, type="password", label="🔑 مفتاح النشر السري (WP_INGEST_KEY)")
            auto_vast_key = gr.Textbox(value=str(os.environ.get("VAST_API_KEY") or _init_secs.get("VAST_API_KEY") or ""), type="password", label="⚡ مفتاح Vast.ai API (VAST_API_KEY)")
            auto_gemini_key = gr.Textbox(value=str(os.environ.get("GEMINI_API_KEY") or _init_secs.get("GEMINI_API_KEY") or ""), type="password", label="✨ مفتاح Gemini API (احتياطي قبل DeepSeek)")
        with gr.Row():
            wl_title_in = gr.Textbox(label="📺 أنمي جاري (لـ RSS)", placeholder="Kusuriya no Hitorigoto", scale=2)
            wl_season_in = gr.Number(value=1, precision=0, minimum=1, label="الموسم", scale=1)
            wl_query_in = gr.Textbox(label="بحث Nyaa RSS", placeholder="SubsPlease Kusuriya 1080p", scale=2)
            wl_add_btn = gr.Button("➕ إضافة للمتابعة", size="sm")
        auto_wl_json = gr.Textbox(value=json.dumps(_init_q["watchlist"], ensure_ascii=False, indent=2), lines=4, label="📋 قائمة متابعة الحلقات الجديدة (NYAA_WATCHLIST_JSON)")
        with gr.Row():
            oq_title_in = gr.Textbox(label="📦 موسم قديم (اسم الأنمي)", placeholder="Steins;Gate", scale=2)
            oq_season_in = gr.Number(value=1, precision=0, minimum=1, label="الموسم", scale=1)
            oq_link_in = gr.Textbox(label="رابط الماجنت / التورنت للموسم الكامل", placeholder="magnet:?xt=...", scale=3)
            oq_batch_in = gr.Number(value=12, precision=0, minimum=1, maximum=35, label="عدد الحلقات/جلسة", scale=1)
            oq_add_btn = gr.Button("➕ إضافة للطابور", size="sm")
        auto_oq_json = gr.Textbox(value=json.dumps(_init_q["old_queue"], ensure_ascii=False, indent=2), lines=4, label="📋 طابور المواسم القديمة (AUTO_OLD_QUEUE_JSON)")
        with gr.Row():
            auto_save_btn = gr.Button("💾 حفظ مفاتيح وطوابير الأتمتة (محلياً + Cloudflare Vault)", variant="primary", size="sm")
            auto_pull_wp_btn = gr.Button("🔄 سحب الخطة والميزانية من ووردبريس", variant="secondary", size="sm")
            auto_dry_btn = gr.Button("🔍 فحص RSS والطوابير الآن ($0 Dry-Run)", variant="secondary", size="sm")
            auto_run_now_btn = gr.Button("🚀 تشغيل دفعة الأتمتة الآن على هذا السيرفر", variant="secondary", size="sm")
        auto_status_md = gr.Markdown("جاهز للأتمتة الكاملة.")

        def _ui_add_watchlist(cur_json, title_v, seas_v, q_v):
            try:
                arr = json.loads(cur_json or "[]")
                if not isinstance(arr, list):
                    arr = []
            except Exception:
                arr = []
            if (title_v or "").strip():
                arr.append({
                    "title": title_v.strip(),
                    "season": max(1, int(seas_v or 1)),
                    "rss_query": (q_v or title_v).strip(),
                    "status": "airing",
                    "enabled": True,
                    "extra_qualities": [720, 480],
                })
            return json.dumps(arr, ensure_ascii=False, indent=2), "", 1, ""

        def _ui_add_old_queue(cur_json, title_v, seas_v, lnk_v, bsz_v):
            try:
                arr = json.loads(cur_json or "[]")
                if not isinstance(arr, list):
                    arr = []
            except Exception:
                arr = []
            if (title_v or "").strip() and (lnk_v or "").strip():
                arr.append({
                    "id": f"job_{len(arr)+1}_{int(time.time())}",
                    "title": title_v.strip(),
                    "season": max(1, int(seas_v or 1)),
                    "source_link": lnk_v.strip(),
                    "status": "completed",
                    "batch_size": max(1, min(35, int(bsz_v or 12))),
                    "extra_qualities": [720, 480],
                    "state": "pending",
                })
            return json.dumps(arr, ensure_ascii=False, indent=2), "", 1, "", 12

        def _ui_save_auto_cfg(wp_u, wp_k, vast_k, gem_k, wl_raw, oq_raw, v_url, v_user, v_pass):
            try:
                wl_list = json.loads(wl_raw or "[]")
                oq_list = json.loads(oq_raw or "[]")
                if not isinstance(wl_list, list) or not isinstance(oq_list, list):
                    return "❌ صيغة JSON للطوابير لازم تكون List [ ... ]."
            except Exception as exc:
                return f"❌ خطأ في JSON الطوابير: {exc}"
            _persist_secrets({
                "WP_SITE_URL": (wp_u or "").strip(),
                "WP_INGEST_KEY": (wp_k or "").strip(),
                "VAST_API_KEY": (vast_k or "").strip(),
                "GEMINI_API_KEY": (gem_k or "").strip(),
            })
            _cur = json.loads(SETTINGS_FILE.read_text(encoding="utf-8")) if SETTINGS_FILE.is_file() else {}
            if not isinstance(_cur, dict):
                _cur = {}
            _cur["wp_site_url"] = (wp_u or "").strip()
            SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            SETTINGS_FILE.write_text(json.dumps(_cur, ensure_ascii=False, indent=2), encoding="utf-8")
            _aq_mod.save_queues(wl_list, oq_list, push_vault=False)
            msg_s = "✅ تم حفظ مفاتيح وطوابير الأتمتة محلياً."
            if (v_user or "").strip() and (v_pass or ""):
                try:
                    _cf_vault_call(
                        v_url or os.environ.get("CF_VAULT_URL") or "https://animerza.marway831.workers.dev",
                        v_user, v_pass, "set",
                        keys={k: v for k, v in {
                            "WP_SITE_URL": (wp_u or "").strip(),
                            "WP_INGEST_KEY": (wp_k or "").strip(),
                            "VAST_API_KEY": (vast_k or "").strip(),
                            "GEMINI_API_KEY": (gem_k or "").strip(),
                            "NYAA_WATCHLIST_JSON": json.dumps(wl_list, ensure_ascii=False),
                            "AUTO_OLD_QUEUE_JSON": json.dumps(oq_list, ensure_ascii=False),
                        }.items() if v},
                    )
                    msg_s += " ☁️ وتم رفعها وتشفيرها على Cloudflare Vault ليعمل بها Vast.ai + GitHub Actions!"
                except Exception as exc:
                    msg_s += f" (⚠️ تعذر الرفع على Cloudflare: {exc})"
            return msg_s

        def _ui_dry_run_auto(wp_u, wp_k, wl_raw, oq_raw):
            try:
                wl_list = json.loads(wl_raw or "[]")
                oq_list = json.loads(oq_raw or "[]")
                _aq_mod.save_queues(wl_list, oq_list, push_vault=False)
                if (wp_u or "").strip():
                    os.environ["WP_SITE_URL"] = wp_u.strip()
                if (wp_k or "").strip():
                    os.environ["WP_INGEST_KEY"] = wp_k.strip()
            except Exception as exc:
                return f"❌ خطأ في JSON: {exc}"
            lines = []
            _vo_mod.orchestrate_once(dry_run=True, log_cb=lambda m: lines.append(m))
            return "```\n" + "\n".join(lines) + "\n```"

        def _ui_run_auto_now(wl_raw, oq_raw):
            try:
                wl_list = json.loads(wl_raw or "[]")
                oq_list = json.loads(oq_raw or "[]")
                _aq_mod.save_queues(wl_list, oq_list, push_vault=False)
            except Exception as exc:
                yield f"❌ خطأ في JSON: {exc}"
                return
            lines = []
            def _lcb(m):
                lines.append(str(m))
            res = _aq_mod.run_once(max_episodes=12, self_stop=False, log_cb=_lcb)
            lines.append(f"🏁 انتهى التشغيل الآلي: تم معالجة {res.get('processed', 0)} حلقة.")
            yield "```\n" + "\n".join(lines[-80:]) + "\n```"

        def _ui_pull_wp_plan(wp_u, wp_k):
            try:
                pl = _wp_mod.fetch_auto_plan(wp_u or "", wp_k or "")
                if not pl or not pl.get("ok"):
                    return gr.skip(), gr.skip(), "⚠️ تأكد من إدخال رابط الموقع ومفتاح `WP_INGEST_KEY` الأول."
                wl_j = json.dumps(pl.get("watchlist") or [], ensure_ascii=False, indent=2)
                oq_j = json.dumps(pl.get("old_queue") or [], ensure_ascii=False, indent=2)
                _aq_mod.save_queues(pl.get("watchlist") or [], pl.get("old_queue") or [], push_vault=False)
                msg = (
                    f"✅ تم سحب الخطة من ووردبريس (شهر {pl.get('month', '')}): "
                    f"المتبقي **${float(pl.get('remaining_budget_usd', 0)):.2f}** من ميزانية **${float(pl.get('monthly_budget_usd', 0)):.2f}** "
                    f"· حد السعر `${float(pl.get('max_vast_dph', 0.25)):.2f}/hr`"
                )
                return wl_j, oq_j, msg
            except Exception as exc:
                return gr.skip(), gr.skip(), f"❌ فشل سحب الخطة من ووردبريس: {exc}"

        wl_add_btn.click(_ui_add_watchlist, [auto_wl_json, wl_title_in, wl_season_in, wl_query_in], [auto_wl_json, wl_title_in, wl_season_in, wl_query_in], queue=False)
        oq_add_btn.click(_ui_add_old_queue, [auto_oq_json, oq_title_in, oq_season_in, oq_link_in, oq_batch_in], [auto_oq_json, oq_title_in, oq_season_in, oq_link_in, oq_batch_in], queue=False)
        auto_pull_wp_btn.click(_ui_pull_wp_plan, [auto_wp_url, auto_wp_key], [auto_wl_json, auto_oq_json, auto_status_md], queue=False)
        auto_dry_btn.click(_ui_dry_run_auto, [auto_wp_url, auto_wp_key, auto_wl_json, auto_oq_json], [auto_status_md], queue=False)
        auto_run_now_btn.click(_ui_run_auto_now, [auto_wl_json, auto_oq_json], [auto_status_md])
    with gr.Column(elem_classes=["ippo-step-card","arena-card","ippo-s1"]) as source_group:
        gr.HTML(_ippo_title(1,"WEIGH-IN","ارفع التورنت الأول ← الأداة تطلع الأنمي والموسم والحلقة تلقائياً"))
        source = gr.Textbox(label="1️⃣ روابط التورنت / الماجنت (رابط في كل سطر)", lines=2, placeholder="الصق رابط ماجنت أو مسار مجلد...")
        link_1080 = gr.State("")
        link_720 = gr.State("")
        local_file = gr.File(label="أو ارفع ملف .torrent من جهازك (تستخرج الأنمي والموسم فوراً)", type="filepath", file_types=[".torrent"], elem_classes=["ippo-drop","ippo-drop-tor"])
        list_button = gr.Button("🔍 اعرض ملفات التورنت واستخرج الأنمي والموسم", variant="secondary")
        detected_meta = gr.State({})
        series_picker = gr.Dropdown(choices=[(SERIES_NEW_OPT, SERIES_NEW_OPT)] + list_saved_series(), value=SERIES_NEW_OPT, label="2️⃣ اسم الأنمي الأصلي (للبحث في ميرياي والقاموس فقط — موجود أو جديد)", interactive=True)
        refresh_series = gr.Button("حدّث قائمة الأنمي (من الكاش و Cloudflare وموقعك)", size="sm")
        series = gr.Textbox(label="اسم الأنمي الأصلي (مستخرج تلقائياً من التورنت)", placeholder="مثال: Dr. Stone أو Tougen Anki", interactive=True, visible=True)
        season_input = gr.Textbox(label="3️⃣ الموسم أو الاسم الخاص للجزء (يختار الموسم في ميرياي ويدخل في تسمية الملف فقط — اتركه فارغاً للموسم الأول)", placeholder="مثال: S02 أو New World أو Nikko Kegon no Taki-hen", interactive=True)
        series_picker.change(lambda value: gr.update(visible=(not value or value == SERIES_NEW_OPT)), [series_picker], [series], queue=False)
        def _refresh_series_picker(cur_val):
            opts = [(SERIES_NEW_OPT, SERIES_NEW_OPT)] + list_saved_series(force_remote=True)
            valid_vals = {v for _, v in opts}
            keep_v = cur_val if cur_val in valid_vals else SERIES_NEW_OPT
            return gr.update(choices=opts, value=keep_v), gr.update(visible=(keep_v == SERIES_NEW_OPT))
        refresh_series.click(_refresh_series_picker, inputs=[series_picker], outputs=[series_picker, series], queue=False)
        picks = gr.CheckboxGroup(label="4️⃣ الحلقات المستخرجة (علّم على المطلوب)", choices=[], interactive=True, elem_classes=["episode-picker"])
        picked_count = gr.Markdown("المختار: ٠ حلقات")
        naming_preview = gr.Markdown(_preview_naming_md("", "", [], {}))
        batch_size_ctrl = gr.Slider(1, 24, value=_clamp_batch_size(cfg.get("batch_size", BATCH_SIZE)), step=1, label="عدد الحلقات في الدفعة (الرفع يبدأ فور انتهاء الدفعة — الافتراضي 10، وحتى 24)")
        listed_source = gr.State("")
        _saved_hosts = cfg.get("hosts") or {}
        _resolved_hosts, _default_ap_hosts = _resolve_hosts_state(cfg)
        _host_choices = [lbl for lbl, _ in HOST_KEY_PAIRS]
        _host_key_pairs = HOST_KEY_PAIRS
        with gr.Accordion("🤖 خيارات الوضع الآلي الكامل (Auto-Pilot): السيرفرات والبوت وZIP", open=False):
            gr.Markdown("علّم على السيرفرات اللي عايز ترفع عليها أوتوماتيك في كل الدفعات (بتتزامن مع الخطوة 2):")
            ap_hosts = gr.CheckboxGroup(choices=_host_choices, value=_default_ap_hosts, label="سيرفرات الرفع التلقائي")
            with gr.Row():
                ap_send_bot = gr.Checkbox(value=bool(_saved_hosts.get("tg_bot", True)), label="🤖 ابعت الروابط للبوت (1080 ← 720 ← 480) بعد كل دفعة")
                ap_pack_zip = gr.Checkbox(value=True, label="🏁 في نهاية الموسم: اجمع 3 ملفات ZIP وارفعهم")
        with gr.Row():
            download = gr.Button("حمّل وتحقق من الحلقات المختارة (تحكم يدوي)", variant="secondary")
            autopilot_btn = gr.Button("🤖 تشغيل آلي بالكامل للموسم (كل الدفعات ← حرق ← رفع ← بوت)", variant="primary")
        status = gr.Markdown("الترجمة مش هتبدأ في الخطوة دي.")
        next_button = gr.Button("التالي: الترجمة ←", interactive=False)
    with gr.Column(visible=False, elem_classes=["ippo-step-card","arena-card","ippo-s2"]) as subtitle_group:
        gr.HTML(_ippo_title(2,"STYLE","الترجمة والإخراج"))
        gr.Markdown("الحرق أساسي بجودة عالية. الضغط مرحلة منفصلة واختيارية بعده.")
        mirai_note = gr.Markdown("")
        with gr.Row():
            mirai_season_dd = gr.Dropdown(choices=[], value=None, label="🎯 لو ميرياي اختار موسم تاني، اختار الموسم الصح من هنا فوراً", interactive=True, visible=False)
            ignore_mirai_btn = gr.Button("🔄 تجاهل miraianime (استخدام ترجمة خارجية / AI من ملف الفيديو)", size="sm")
        _tb_sig = inspect.signature(gr.Textbox.__init__).parameters
        _copy_kw = {"show_copy_button": True} if "show_copy_button" in _tb_sig else ({"buttons": ["copy"]} if "buttons" in _tb_sig else {})
        with gr.Group(visible=False) as ai_handoff_group:
            ai_handoff_alert = gr.Markdown("")
            ai_prompt_box = gr.Textbox(label="📋 برومبت جاهز للنسخ (الصقه في Gemini / ChatGPT مع ملف الإنجليزي)", lines=8, interactive=True, **_copy_kw)
            ai_en_files = gr.Files(label="📥 1) حمّل ملف/ملفات الترجمة الإنجليزية من هنا", interactive=False)
            ai_ar_bulk_upload = gr.Files(label="📤 2) ارفع هنا ملف/ملفات الترجمة العربية المترجمة (.srt / .ass) — هتتربط بالحلقات تلقائياً", file_types=[".srt", ".ass"], elem_classes=["ippo-drop", "ippo-drop-sub"])
            with gr.Accordion("📋 أو الصق نص الترجمة العربية هنا مباشرة (لو الذكاء الاصطناعي رده جوه Code Block)", open=False):
                ai_ar_paste_target = gr.Dropdown(choices=[], value=None, label="الحلقة المستهدفة للنص الملصوق", interactive=True)
                ai_ar_paste_text = gr.Textbox(label="الصق نص الترجمة (.ass أو .srt كامل)", lines=5, placeholder="[Script Info] ...\nأو\n1\n00:00:01,000 --> 00:00:03,000\nمرحباً")
                ai_ar_paste_btn = gr.Button("📥 اعتمد النص الملصوق للحلقة", variant="secondary")
            with gr.Accordion("📚 تثبيت أسماء الشخصيات والمصطلحات للأنمي (لحفظها للحلقات الجاية)", open=False):
                ai_glossary_paste = gr.Textbox(label="الصق قائمة الأسماء الجديدة هنا (كل سطر: English => العربي)", lines=4, placeholder="Maomao => ماوماو (مؤنث)\nJinshi => جينشي (مذكر)\nRear Palace => القصر الخلفي [مصطلح]")
                ai_glossary_save_btn = gr.Button("💾 احفظ وثبّت الأسماء للأنمي (على البود + Cloudflare)", size="sm")
                ai_glossary_status = gr.Markdown("")
        @gr.render(inputs=[manifest, choices])
        def render_rows(items, selections):
            for item in items or []:
                saved = (selections or {}).get(item["path"], {})
                arabic = None
                with gr.Group():
                    gr.Markdown("### " + html.escape(item["name"]))
                    mode = gr.Radio(["أوتوماتيك", "ترجمة يدوية"], value=saved.get("mode", "أوتوماتيك"), label="الترجمة", interactive=True, key="batch-" + "mode-" + item["id"])
                    if saved.get("mode", "أوتوماتيك") == "أوتوماتيك":
                        try:
                            arabic = _wizard_arabic_track(item["path"])
                            if arabic:
                                gr.Markdown("✓ ترجمة عربية جاهزة: " + html.escape(_wizard_track_choices([arabic])[1][0]) + "<br>هنتخطى DeepSeek. نفس الصياغة والتوقيت، بستايلنا البصري فقط.")
                        except Exception:
                            gr.Markdown("تعذر فحص وجود ترجمة عربية. افحص الملف قبل التشغيل.")
                    if saved.get("mode") == "ترجمة يدوية" and saved.get("source_kind") != "mirai":
                        arabic = _wizard_arabic_track(item["path"])
                        if arabic:
                            gr.Markdown("✓ فيه ترجمة عربية جاهزة في الحلقة: " + html.escape(_wizard_track_choices([arabic])[1][0]))
                            use_arabic = gr.Button("استخدم العربي الموجود للحرق بدون AI", size="sm")
                            def choose_arabic(current, item=item, track=arabic):
                                original = _wizard_export_track(item["path"], track)
                                updated = _wizard_choice("ترجمة يدوية", original, current, item)[0]
                                updated[item["path"]]["source_kind"] = "embedded_arabic"
                                return updated
                        gr.Markdown("ملفك المرفوع SRT / ASS هيتحرق بمقاسات وخطوط وألوان ومكان ستايل Celestial Dragons، مع نفس كلامك وتوقيتك من غير تعديل.")
                        gr.Markdown("نزّل مسار الترجمة، ترجمه برا الأداة، وبعدها ارفع ملفك المترجم تحت. الحرق اليدوي بيستخدم ملفك المرفوع، أو العربي الموجود لو ضغطت زر استخدامه بنفسك.")
                        try:
                            tracks = _wizard_subtitle_tracks(item["path"])
                            if not tracks:
                                gr.Markdown("مفيش مسارات ترجمة داخل الحلقة. ارفع ملفك المترجم تحت.")
                            for track in tracks:
                                label = _wizard_track_choices([track])[1][0]
                                if track["supported"]:
                                    try:
                                        exported = _wizard_export_track(item["path"], track)
                                        gr.File(value=exported, label=label, interactive=False, height=80, key="batch-"+item["id"]+"export-"+str(track["index"]))
                                    except Exception:
                                        gr.Markdown(html.escape(label) + " · تعذر استخراج المسار.")
                                else:
                                    gr.Markdown(html.escape(label))
                        except Exception as exc:
                            gr.Markdown(html.escape(str(exc)))
                    with gr.Accordion("ارفع ترجمة يدوية لنفس الحلقة · SRT / ASS", open=saved.get("mode") == "ترجمة يدوية" and saved.get("source_kind") != "mirai"):
                        upload = gr.File(label="ملف الترجمة اليدوية", type="filepath", file_types=[".srt", ".ass"], interactive=True, elem_classes=["ippo-drop","ippo-drop-sub"], key="batch-" + "sub-" + item["id"])
                    if saved.get("mode") == "ترجمة يدوية" and arabic:
                        use_arabic.click(choose_arabic, [choices], [choices], concurrency_id="subtitle-choices", concurrency_limit=1)
                    if saved.get("subtitle"):
                        if saved.get("source_kind") == "mirai" and saved.get("mode") == "ترجمة يدوية":
                            gr.Markdown("✓ ترجمة جاهزة من miraianime (" + html.escape(saved.get("translator", "")) + "). بدون DeepSeek. اختار أوتوماتيك لو عايز API.")
                        else:
                            gr.Markdown("✓ العربي الموجود متحدد للحرق بدون AI" if saved.get("source_kind") == "embedded_arabic" else "✓ ملف الترجمة محفوظ لنفس الحلقة")
                    def change(mode_value, upload_value, current, item=item):
                        return _wizard_choice(mode_value, upload_value, current, item)
                    def save_choice(mode_value, upload_value, current, item=item):
                        if not upload_value:
                            upload_value = (current or {}).get(item["path"], {}).get("subtitle")
                        updated = _wizard_choice(mode_value, upload_value, current, item)[0]
                        return gr.skip() if updated == current else updated
                    for event in [mode.change, upload.upload]:
                        event(save_choice, [mode, upload, choices], [choices], concurrency_id="subtitle-choices", concurrency_limit=1)
        gr.Markdown("الملف المحروق هو الناتج النهائي: تشفير واحد بحجم تلقائي قريب من الأصل، من غير مرحلة ضغط تانية.")
        with gr.Accordion("إعدادات الترجمة والحرق والضغط", open=False):
            disable_api_handoff = gr.Checkbox(value=bool(cfg.get("disable_api_handoff", True)), label="🛑 وقف استخدام الـ API التلقائي (لو ملقاش ترجمة جاهزة يعرفني ويديني برومبت + ملف الإنجليزي ويستنى)")
            provider = gr.Dropdown(["DeepSeek API (موصى به)", "Gemini API", "OpenAI-Compatible / Local"], value=cfg["provider"], label="محرك الترجمة")
            key = gr.Textbox(value=cfg["api_key"], label="API Key", type="password")
            model = gr.Textbox(value=cfg["llm_model"], label="الموديل")
            base = gr.Textbox(value=cfg["base_url"], label="Base URL")
            def _on_provider_change(prov_v, cur_m, cur_b):
                pv = (prov_v or "").lower()
                cm = (cur_m or "").strip()
                cb = (cur_b or "").strip()
                if "gemini" in pv:
                    new_m = "gemini-4-hydrogen" if (not cm or "deepseek" in cm.lower()) else gr.skip()
                    new_b = "" if ("deepseek.com" in cb.lower() or "localhost" in cb.lower()) else gr.skip()
                    return new_m, new_b
                if "deepseek" in pv:
                    new_m = "deepseek-flash" if (not cm or "gemini" in cm.lower()) else gr.skip()
                    new_b = "https://api.deepseek.com" if (not cb or "localhost" in cb.lower()) else gr.skip()
                    return new_m, new_b
                return (
                    ("qwen2.5:14b" if (not cm or "deepseek" in cm.lower() or "gemini" in cm.lower()) else gr.skip()),
                    ("http://localhost:11434/v1" if (not cb or "deepseek.com" in cb.lower()) else gr.skip()),
                )
            provider.change(_on_provider_change, [provider, model, base], [model, base], queue=False)
            codec = gr.State("h264_nvenc")  # الكوديك ثابت: H.264 بكرت الشاشة
            cq = gr.Dropdown(
                [
                    ("💎 أقصى جودة حادة (CQ 18 — مقترح للأنمي)", 18),
                    ("🔥 فائقة قريبة من الخام (CQ 16 — حجم أكبر)", 16),
                    ("⚖️ متوازن وممتاز (CQ 20)", 20),
                    ("📦 اقتصادي (CQ 22)", 22),
                ],
                value=(int(cfg.get("cq", 18) or 18) if int(cfg.get("cq", 18) or 18) in (16, 18, 20, 22) else 18),
                label="🎯 جودة الحرق الحقيقية (CQ — الأقل رقم = أوضح صورة)",
            )
            logo_position = gr.Dropdown([("أعلى اليمين","top-right"),("أعلى الشمال","top-left"),("أسفل اليمين","bottom-right"),("أسفل الشمال","bottom-left")],value=cfg.get("logo_position","top-right"),label="مكان اللوجو")
        with gr.Row():
            concurrency = gr.Slider(1, 24, value=min(24, max(1, int(cfg.get("concurrency", 10)))), step=1, label="⚡ عدد الحلقات المتزامنة مع بعض (مقترح 10 — وحتى 24)")
            nvenc_preset = gr.Dropdown([("💎 جودة ممتازة وسرعة عالية (p6 - موصى به)", "p6"), ("⚖️ متوازن سريع (p5)", "p5"), ("🚀 سريع جداً (p4)", "p4"), ("🏆 أقصى ضغط ودقة (p7)", "p7")], value=(cfg.get("preset", "p6") if cfg.get("preset") in ("p4","p5","p6","p7") else "p6"), label="سرعة وجودة كرت الشاشة (NVENC)")
            sub_offset_sec = gr.Number(value=0.0, step=0.25, label="⏱️ إزاحة إضافية للترجمة بالثواني (-2 لو متأخرة · 0 = ضبط تلقائي)")
        gr.Markdown("**إخراج جودات إضافية تلقائياً (بعد انتهاء حرق النسخة الـ 1080p):**")
        with gr.Row():
            extra_720p = gr.Checkbox(value=bool(cfg.get("extra_720p", True)), label="🎞️ استخراج جودة 720p بعد الحرق")
            extra_480p = gr.Checkbox(value=bool(cfg.get("extra_480p", True)), label="📱 استخراج جودة 480p بعد الحرق")
        gr.Markdown("**الرفع التلقائي على السيرفرات:** علّم على السيرفرات اللي عايز ترفع عليها وتستخرج روابط التضمين والتحميل تلقائياً بعد الحرق:")
        with gr.Row():
            r2 = gr.Checkbox(value=bool(_resolved_hosts["r2"]), label="☁️ Cloudflare R2 (مشاهدة مباشرة للمشغل)")
            dood = gr.Checkbox(value=bool(_resolved_hosts["dood"]), label="Dood / Playmogo")
            mp4upload = gr.Checkbox(value=bool(_resolved_hosts["mp4upload"]), label="Mp4upload")
            uqload = gr.Checkbox(value=bool(_resolved_hosts["uqload"]), label="Uqload")
            streamwish = gr.Checkbox(value=bool(_resolved_hosts["streamwish"]), label="Streamwish")
        with gr.Row():
            filemoon = gr.Checkbox(value=bool(_resolved_hosts["filemoon"]), label="Filemoon")
            pixeldrain = gr.Checkbox(value=bool(_resolved_hosts["pixeldrain"]), label="Pixeldrain (مباشر)")
            gofile = gr.Checkbox(value=bool(_resolved_hosts["gofile"]), label="GoFile (تحميل)")
            upfiles = gr.Checkbox(value=bool(_resolved_hosts["upfiles"]), label="UpFiles (تحميل + ربح)")
            tg_bot_send = gr.Checkbox(value=bool(_saved_hosts.get("tg_bot", True)), label="🤖 إرسال الروابط للبوت (بدون أكواد)")
            tg_upload = gr.Checkbox(value=bool(tgchan and tgchan.is_ready()), label="تيليجرام فيديو (Telethon)")
        upload_conc = gr.Slider(1, 10, value=min(10, max(1, int(cfg.get("upload_concurrency", 5)))), step=1, label="⚡ عدد الحلقات المرفوعة بالتوازي على نفس السيرفر (يخلّص السيرفر كله قبل ما ينقل للي بعده)")
        with gr.Accordion("🔑 مفاتيح السيرفرات + استدعاء من Cloudflare Worker", open=False):
            gr.Markdown("**استدعاء المفاتيح من Cloudflare Worker (باسم مستخدم وكلمة سر):** أدخل رابط الـ Worker واليوزر والباسورد مرة واحدة لاستدعاء كل مفاتيحك على أي بود جديد.")
            with gr.Row():
                cf_vault_url = gr.Textbox(value=cfg.get("cf_vault_url","https://animerza.marway831.workers.dev"), label="رابط Cloudflare Worker", placeholder="https://animerza.marway831.workers.dev")
                cf_vault_user = gr.Textbox(value=cfg.get("cf_vault_user",""), label="اسم المستخدم (Cloudflare Vault)")
                cf_vault_pass = gr.Textbox(value=cfg.get("cf_vault_pass",""), type="password", label="كلمة السر (Cloudflare Vault)")
            with gr.Row():
                cf_pull_btn = gr.Button("☁️ استدعاء كل المفاتيح من Cloudflare", variant="primary")
                cf_push_btn = gr.Button("⬆️ حفظ ورفع المفاتيح على Cloudflare", variant="secondary")
            auto_save_btn.click(
                _ui_save_auto_cfg,
                [auto_wp_url, auto_wp_key, auto_vast_key, auto_gemini_key, auto_wl_json, auto_oq_json, cf_vault_url, cf_vault_user, cf_vault_pass],
                [auto_status_md],
                queue=False,
            )
            gr.Markdown("---")
            with gr.Row():
                dood_key = gr.Textbox(value=cfg.get("dood_api_key",""), type="password", label="DoodStream API Key")
                dood_mirror = gr.Textbox(value=cfg.get("dood_mirror","https://playmogo.com"), label="دومين Dood البديل (مصر)")
                mp4_key = gr.Textbox(value=cfg.get("mp4upload_api_key",""), type="password", label="Mp4upload API Key")
            with gr.Row():
                uq_key = gr.Textbox(value=cfg.get("uqload_api_key",""), type="password", label="Uqload API Key")
                uq_domain = gr.Textbox(value=cfg.get("uqload_domain","https://uqload.cx"), label="دومين Uqload")
                sw_key = gr.Textbox(value=cfg.get("streamwish_api_key",""), type="password", label="Streamwish API Key")
            with gr.Row():
                fm_key = gr.Textbox(value=cfg.get("filemoon_api_key",""), type="password", label="Filemoon API Key")
                px_key = gr.Textbox(value=cfg.get("pixeldrain_api_key",""), type="password", label="Pixeldrain API Key (اختياري)")
                gf_token = gr.Textbox(value=cfg.get("gofile_api_token",""), type="password", label="GoFile API Token (اختياري)")
                upfiles_key = gr.Textbox(value=cfg.get("upfiles_api_key",""), type="password", label="UpFiles API Key (للربح)")
            gr.Markdown("**☁️ سيرفر Cloudflare R2 (رابط `.mp4` مباشر بدون إعلانات — يشتغل في مشغل موقعك مباشرة):**")
            with gr.Row():
                r2_account_id = gr.Textbox(value=cfg.get("r2_account_id",""), label="R2 Account ID", placeholder="مثال: e4886428c9c3c57db...")
                r2_bucket = gr.Textbox(value=cfg.get("r2_bucket",""), label="R2 Bucket Name", placeholder="مثال: animerza-videos")
                r2_public_url = gr.Textbox(value=cfg.get("r2_public_url",""), label="R2 Public URL (رابط البث العام)", placeholder="https://pub-xxxx.r2.dev أو https://cdn.yoursite.com")
            with gr.Row():
                r2_access_key = gr.Textbox(value=cfg.get("r2_access_key_id",""), type="password", label="R2 Access Key ID")
                r2_secret_key = gr.Textbox(value=cfg.get("r2_secret_access_key",""), type="password", label="R2 Secret Access Key")
            with gr.Row():
                save_keys_btn = gr.Button("💾 حفظ كل المفاتيح والدومينات", variant="primary")
                recall_keys_btn = gr.Button("🔄 استدعاء المفاتيح المحفوظة الآن", variant="secondary")
                export_keys_btn = gr.Button("📤 تصدير ملف + متغيرات RunPod", variant="secondary")
            save_keys_status = gr.Markdown("")
            with gr.Row():
                import_secrets_up = gr.File(label="📥 استيراد ملف subber_secrets.json (لو بود جديد)", type="filepath", file_types=[".json"])
                export_secrets_out = gr.File(label="تحميل subber_secrets.json", visible=False)
            export_env_box = gr.Textbox(label="متغيرات RunPod Environment (انسخها في Template البود عشان أي بود جديد يستدعي المفاتيح لوحده)", lines=4, visible=False)
        with gr.Accordion("🤖 إعداد بوت تيليجرام (لإرسال الروابط والتقارير — بدون أكواد تحقق!)", open=False):
            gr.Markdown("اعمل بوت في 30 ثانية من `@BotFather` ← انسخ **Bot Token** هنا ← ابعت رسالة `/start` للبوت على تيليجرام ← اضغط **«🔍 جيب Chat ID تلقائياً»** ثم **«احفظ وجرّب البوت»**.")
            with gr.Row():
                tg_bot_token = gr.Textbox(value=cfg.get("telegram_bot_token",""), type="password", label="Bot Token (من @BotFather)")
                tg_bot_chat_id = gr.Textbox(value=cfg.get("telegram_chat_id",""), label="Chat ID (يُجلب تلقائياً)")
            with gr.Row():
                tg_bot_detect_btn = gr.Button("🔍 جيب Chat ID تلقائياً", variant="secondary")
                tg_bot_test_btn = gr.Button("📨 احفظ وجرّب البوت الآن", variant="primary")
            tg_bot_status = gr.Markdown("")
            with gr.Accordion("📡 رفع ملفات الفيديو نفسها على قناة تيليجرام (Telethon — اختياري)", open=False):
                _tg0 = tgchan.get_ui_state() if tgchan else {"api_id": "", "api_hash": "", "phone": "", "channel_title": "", "enabled": False, "status_text": "❌ موديول تيليجرام مش متاح (telegram_channel.py أو telethon ناقصة)"}
                gr.Markdown("الرفع على قناة تيليجرام **خاصة بيك أنت بس**. الإعداد مرة واحدة: اكتب البيانات ← ابعت الكود ← سجّل الدخول ← أنشئ القناة. الجلسة بتتحفظ محلياً في `/workspace`. الأرقام بتتجاب من my.telegram.org ← API development tools.")
                with gr.Row():
                    tg_api_id = gr.Textbox(value=_tg0["api_id"], label="API ID (من my.telegram.org)")
                    tg_api_hash = gr.Textbox(value=_tg0["api_hash"], label="API Hash", type="password")
                    tg_phone = gr.Textbox(value=_tg0["phone"], label="رقم تيليجرام بالصيغة الدولية (+20...)")
                with gr.Row():
                    tg_send_code_btn = gr.Button("1️⃣ إرسال كود الدخول", variant="secondary")
                    tg_code = gr.Textbox(label="2️⃣ الكود اللي وصلك على تيليجرام")
                    tg_password = gr.Textbox(label="باسورد التحقق بخطوتين (لو موجود)", type="password")
                    tg_login_btn = gr.Button("3️⃣ تسجيل الدخول", variant="secondary")
                with gr.Row():
                    tg_channel_title = gr.Textbox(value=_tg0["channel_title"], label="اسم القناة الخاصة")
                    tg_setup_btn = gr.Button("📺 إنشاء / فحص القناة", variant="secondary")
                tg_status = gr.Textbox(value=_tg0["status_text"], label="حالة تيليجرام", lines=4, interactive=False)
        start = gr.Button("ابدأ الترجمة والحرق والرفع", variant="primary")
        back = gr.Button("رجوع للمصدر")
    with gr.Column(visible=False, elem_classes=["ippo-step-card","arena-card","ippo-s3"]) as processing_group:
        gr.HTML(_ippo_title(3,"PLAN","الترجمة ← الحرق ← الضغط ← الفحص"))
        progress = gr.HTML()
    with gr.Column(visible=False, elem_classes=["ippo-step-card","arena-card","ippo-s4"]) as result_group:
        gr.HTML(_ippo_title(4,"EVENT","النتائج وروابط السيرفرات"))
        preview = gr.Video(label="معاينة الناتج")
        videos = gr.Files(label="الفيديوهات الجاهزة")
        ass = gr.File(label="ملف الترجمة المنسق")
        en_files = gr.Files(label="ملفات الترجمة الإنجليزية")
        with gr.Accordion("روابط السيرفرات + إعادة الرفع اليدوي", open=True):
            gr.Markdown("الرفع بيحصل **تلقائياً** بعد الحرق. لو حابب تضيف سيرفر زيادة أو تعيد الرفع بعد ما خلص، علّم عليه واضغط الزرار:")
            with gr.Row():
                m_r2 = gr.Checkbox(value=False, label="☁️ Cloudflare R2 (مباشر)")
                m_dood = gr.Checkbox(value=False, label="Dood / Playmogo")
                m_mp4upload = gr.Checkbox(value=False, label="Mp4upload")
                m_uqload = gr.Checkbox(value=False, label="Uqload")
                m_streamwish = gr.Checkbox(value=False, label="Streamwish")
            with gr.Row():
                m_filemoon = gr.Checkbox(value=False, label="Filemoon")
                m_pixeldrain = gr.Checkbox(value=False, label="Pixeldrain")
                m_gofile = gr.Checkbox(value=False, label="GoFile")
                m_upfiles = gr.Checkbox(value=False, label="UpFiles (ربح)")
                m_tg_bot_send = gr.Checkbox(value=bool(_saved_hosts.get("tg_bot", True)), label="🤖 إرسال للبوت")
                m_tg_upload = gr.Checkbox(value=bool(tgchan and tgchan.is_ready()), label="تيليجرام فيديو")
            m_upload_conc = gr.Slider(1, 10, value=min(10, max(1, int(cfg.get("upload_concurrency", 5)))), step=1, label="⚡ عدد الحلقات المرفوعة بالتوازي على نفس السيرفر")
            upload_button = gr.Button("🚀 ارفع على السيرفرات المختارة الآن", variant="primary")
            with gr.Row():
                watch_links_box = gr.Textbox(label="📺 روابط المشاهدة / التضمين تحت بعض", lines=8)
                dl_links_box = gr.Textbox(label="⬇️ روابط التحميل تحت بعض", lines=8)
            animerza_bulk_box = gr.Textbox(label="📋 كتلة الإدخال الجماعي لموقع Animerza (انسخها والصقها في مدير الحلقات ← إدخال جماعي)", lines=7)
            links = gr.Textbox(label="التقرير التفصيلي الكامل", lines=5)
        with gr.Accordion("🖥️ الرفع المحلي من متصفح البود (بورت 6080 — بديل لو الـ API وقف)", open=False):
            desktop_6080_info = gr.Markdown(_desktop_6080_status_text())
            desktop_6080_btn = gr.Button("🌐 افتح مجلد الحلقات + مواقع الرفع في Chrome (بورت 6080)", variant="secondary")
        with gr.Accordion("🏁 إنهاء الموسم: ضغط 3 ملفات ZIP (1080p / 720p / 480p) ورفعهم", open=False):
            gr.Markdown(
                "لما الموسم كله يخلص، اضغط الزرار ده عشان يجمع الحلقات في **3 ملفات ZIP منفصلة** (`1080p` و`720p` و`480p`) ويرفعهم. "
                "*(لو الموسم طويل أكتر من 24 حلقة، علّم على خيار الاحتفاظ بالحلقات تحت قبل ما تضغط الدفعة التالية)*."
            )
            with gr.Row():
                sz_upfiles = gr.Checkbox(value=True, label="💰 UpFiles (رفع الـ 3 ملفات ZIP للربح)")
                sz_gofile = gr.Checkbox(value=True, label="GoFile (رفع الـ 3 ملفات ZIP)")
                sz_pixeldrain = gr.Checkbox(value=False, label="Pixeldrain (رفع الـ 3 ملفات ZIP)")
                sz_wipe_after = gr.Checkbox(value=False, label="🧹 امسح الحلقات بعد إنشاء الـ ZIP (سيب ملفات الـ ZIP)")
            season_finish_btn = gr.Button("🏁 الموسم خلص: اضغط 3 ملفات ZIP (1080p / 720p / 480p) وارفع", variant="primary")
            season_zip_files = gr.Files(label="ملفات الـ ZIP الناتجة للموسم (1080p / 720p / 480p)")
            season_zip_links = gr.Textbox(label="⬇️ روابط الـ 3 ملفات ZIP للموسم", lines=5)
        with gr.Group(visible=False, elem_classes=["ippo-confirm"]) as wipe_confirm:
            wipe_msg = gr.Markdown("")
            with gr.Row():
                wipe_yes = gr.Button("أيوة، امسح نهائياً", variant="stop", elem_classes=["ippo-wipe"])
                wipe_no = gr.Button("إلغاء", variant="secondary")
        keep_for_season_zip = gr.Checkbox(value=False, label="📦 احتفظ بالحلقات الجاهزة مؤقتاً لتجميع الـ 3 ملفات ZIP للموسم (عند الضغط على الدفعة التالية)")
        again = gr.Button("امسح الدفعة وابدأ الدفعة التالية", variant="stop", interactive=False, elem_classes=["ippo-wipe"])
    with gr.Accordion("تفاصيل السجل عند الحاجة", open=False):
        logs = gr.Textbox(label="السجل",lines=10)
    hidden_local = gr.State(None)
    hidden_raw = gr.State(None)
    hidden_archive = gr.State(None)
    hidden_archive_text = gr.State(None)
    def download_source(src, link1080, link720, selected, mapping, anime, file_value, selected_series, pos=0, bsz=BATCH_SIZE, season_val="", d_meta=None):
        anime = _resolve_series_name(selected_series, anime)
        bsz_n = _clamp_batch_size(bsz)
        try:
            resolved = _wizard_source_text(src, file_value)
        except ValueError as exc:
            yield [], {}, gr.update(interactive=False), "❌ " + str(exc), gr.update(interactive=True)
            return
        part, ordered = _batch_slice(selected, mapping, int(pos or 0), bsz_n)
        total_batches = max(1, -(-len(ordered) // bsz_n))
        if ordered and not part:
            yield [], {}, gr.update(interactive=False), "✅ مفيش دفعات تانية. كل الحلقات المختارة خلصت.", gr.update(interactive=True)
            return
        for values in step_download_wizard(
            resolved, part if ordered else selected, mapping, anime, SERIES_NEW_OPT,
            start_ep_offset=int(pos or 0), season_label=season_val, detected_meta=d_meta,
        ):
            values = list(values)
            if ordered and values[0] and isinstance(values[3], str) and values[3].startswith("✓"):
                values[3] = f"✓ الدفعة {int(pos or 0)//bsz_n + 1} من {total_batches}: " + values[3][1:].strip()
            yield tuple(values)
    download.click(download_source,[source,link_1080,link_720,picks,file_map,series,local_file,series_picker,batch_pos,batch_size_ctrl,season_input,detected_meta],[manifest,choices,next_button,status,download])

    def _auto_pick_saved_series(base_anime: str) -> Tuple[Any, Any]:
        opts = [(SERIES_NEW_OPT, SERIES_NEW_OPT)] + list_saved_series(force_remote=False)
        b_low = (base_anime or "").strip().casefold()
        for _, val in opts[1:]:
            if val.strip().casefold() == b_low:
                return gr.update(choices=opts, value=val), gr.update(value=base_anime, visible=False)
        return gr.update(choices=opts, value=SERIES_NEW_OPT), gr.update(value=base_anime, visible=True)

    def _update_preview(sel_sp, typed_s, seas_s, sel_picks, mp):
        b = _resolve_series_name(sel_sp, typed_s)
        return _preview_naming_md(b, seas_s, sel_picks, mp)

    def refresh_listing(src, uploaded, selected, previous_source, bsz, cur_sel_series, cur_typed_series, cur_season):
        try:
            src_res = _wizard_source_text(src, uploaded)
        except ValueError as exc:
            return gr.update(choices=[], value=[]), {}, "❌ " + str(exc), "", "المختار: ٠ حلقات", gr.skip(), gr.skip(), gr.skip(), {}, gr.skip()
        update, mapping, note = step_list_batch_files(src_res)
        valid = {value for _, value in update.get("choices", [])}
        kept = [value for value in (selected or []) if value in valid] if src_res == previous_source else []
        update["value"] = kept
        update["interactive"] = True

        # Extract base anime & season name automatically from torrent filenames (or magnet dn=)
        raw_names = [re.sub(r"\s*\(\d+\s*MB\).*$", "", str(lbl)).strip() for lbl, _ in (update.get("choices") or [])]
        if not raw_names and src_res.lower().startswith("magnet:"):
            dn = magnet_display_name(src_res)
            if dn:
                raw_names = [dn]
        if not raw_names and uploaded:
            raw_names = [Path(str(uploaded)).stem]

        meta = split_anime_season_meta(raw_names, use_anilist=True) if raw_names else {}
        base_a = (meta.get("base_anime") or "").strip()
        seas_a = (meta.get("season_label") or "").strip()

        if base_a:
            sp_upd, s_upd = _auto_pick_saved_series(base_a)
            seas_upd = seas_a
        else:
            sp_upd, s_upd = gr.skip(), gr.skip()
            seas_upd = gr.skip()

        eff_b = base_a or _resolve_series_name(cur_sel_series, cur_typed_series)
        eff_s = seas_a if base_a else cur_season
        prev_md = _preview_naming_md(eff_b, eff_s, kept, mapping)
        if base_a:
            note = (note + f"\n🎯 **المستخرج تلقائياً:** الأنمي الأصلي = `{base_a}`" + (f" | الموسم = `{seas_a}`" if seas_a else " | الموسم = الأول (بدون لاحقة)")).strip()
        return update, mapping, note, src_res, _batch_total_text(len(kept), bsz), sp_upd, s_upd, seas_upd, meta, prev_md

    list_button.click(
        refresh_listing,
        [source, local_file, picks, listed_source, batch_size_ctrl, series_picker, series, season_input],
        [picks, file_map, status, listed_source, picked_count, series_picker, series, season_input, detected_meta, naming_preview],
    )
    def _on_local_torrent_change(src, uploaded, selected, previous_source, bsz, cur_sel_series, cur_typed_series, cur_season):
        if uploaded:
            return refresh_listing(src, uploaded, selected, previous_source, bsz, cur_sel_series, cur_typed_series, cur_season)
        return gr.update(choices=[], value=[]), {}, "", "", "المختار: ٠ حلقات", gr.skip(), gr.skip(), gr.skip(), {}, gr.skip()
    local_file.change(
        _on_local_torrent_change,
        [source, local_file, picks, listed_source, batch_size_ctrl, series_picker, series, season_input],
        [picks, file_map, status, listed_source, picked_count, series_picker, series, season_input, detected_meta, naming_preview],
    )
    picks.change(lambda selected, bsz: _batch_total_text(len(selected or []), bsz),[picks, batch_size_ctrl],[picked_count],queue=False)
    picks.change(_update_preview, [series_picker, series, season_input, picks, file_map], [naming_preview], queue=False)
    series.change(_update_preview, [series_picker, series, season_input, picks, file_map], [naming_preview], queue=False)
    series_picker.change(_update_preview, [series_picker, series, season_input, picks, file_map], [naming_preview], queue=False)
    season_input.change(_update_preview, [series_picker, series, season_input, picks, file_map], [naming_preview], queue=False)
    batch_size_ctrl.change(save_batch_size_pref, [batch_size_ctrl], [], queue=False)
    batch_size_ctrl.change(lambda selected, bsz: _batch_total_text(len(selected or []), bsz), [picks, batch_size_ctrl], [picked_count], queue=False)
    picks.change(lambda: 0,outputs=[batch_pos],queue=False)
    source.change(lambda: 0,outputs=[batch_pos],queue=False)
    def _on_source_change(src_text, sel_sp, typed_s, seas_s, sel_picks, mp):
        s = (src_text or "").strip()
        if s.lower().startswith("magnet:"):
            dn = magnet_display_name(s)
            if dn:
                m0 = split_anime_season_meta([dn], use_anilist=False)
                b0 = (m0.get("base_anime") or "").strip()
                ss0 = (m0.get("season_label") or "").strip()
                if b0:
                    sp_u, s_u = _auto_pick_saved_series(b0)
                    return gr.update(choices=[], value=[]), {}, "", "المختار: ٠ حلقات", sp_u, s_u, ss0, _preview_naming_md(b0, ss0, [], {})
        return gr.update(choices=[], value=[]), {}, "", "المختار: ٠ حلقات", gr.skip(), gr.skip(), gr.skip(), _preview_naming_md(_resolve_series_name(sel_sp, typed_s), seas_s, sel_picks, mp)
    source.change(_on_source_change, [source, series_picker, series, season_input, picks, file_map], [picks, file_map, listed_source, picked_count, series_picker, series, season_input, naming_preview], queue=False)
    def next_step(items):
        return _wizard_next(items)
    def next_step_batch(items):
        return (*_wizard_next(items), gr.update(interactive=False), "جاري البحث عن الأنمي الأصلي على miraianime واختيار الموسم...")
    def _refresh_ai_handoff_ui(items, selections, disable_api):
        if not items or not bool(disable_api):
            return gr.update(visible=False), "", "", []
        miss, en_f, pr, al = _prepare_ai_handoff(items, selections, True)
        return gr.update(visible=bool(miss)), al, pr, en_f

    def mirai_step(items, selections, disable_api):
        updated, note = _mirai_prefetch(items, selections)
        dd_upd = gr.update(choices=[], value=None, visible=False)
        if items:
            first = items[0]
            try:
                cands = mirai_subs.list_season_candidates(first.get("series", ""), first.get("base_aliases"))
                if cands:
                    dd_choices = [(c["title"], c["slug"]) for c in cands]
                    chosen_title = next(((selections or updated).get(first["path"], {}).get("mirai_title") or ""), "")
                    sel_slug = next((c["slug"] for c in cands if c["title"] == chosen_title), None)
                    dd_upd = gr.update(choices=dd_choices, value=sel_slug, visible=True)
            except Exception:
                pass
        grp_u, al_u, pr_u, en_u = _refresh_ai_handoff_ui(items, updated, disable_api)
        return updated, note, gr.update(interactive=True), dd_upd, grp_u, al_u, pr_u, en_u, _handoff_target_dd(items, updated)
    next_button.click(next_step_batch,[manifest],[source_group,subtitle_group,start,mirai_note]).then(
        mirai_step,
        [manifest, choices, disable_api_handoff],
        [choices, mirai_note, start, mirai_season_dd, ai_handoff_group, ai_handoff_alert, ai_prompt_box, ai_en_files, ai_ar_paste_target],
    )
    def _mirai_override_season(slug_val, items, selections, disable_api):
        if not slug_val or not items:
            return selections, gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip()
        updated, note = _mirai_prefetch(items, selections, forced_slug=str(slug_val))
        grp_u, al_u, pr_u, en_u = _refresh_ai_handoff_ui(items, updated, disable_api)
        return updated, note, grp_u, al_u, pr_u, en_u, _handoff_target_dd(items, updated)
    mirai_season_dd.change(
        _mirai_override_season,
        [mirai_season_dd, manifest, choices, disable_api_handoff],
        [choices, mirai_note, ai_handoff_group, ai_handoff_alert, ai_prompt_box, ai_en_files, ai_ar_paste_target],
    )
    ai_ar_bulk_upload.upload(
        _apply_bulk_arabic_uploads,
        [ai_ar_bulk_upload, manifest, choices, disable_api_handoff],
        [choices, ai_handoff_group, ai_handoff_alert, ai_prompt_box, ai_en_files, ai_ar_bulk_upload],
        queue=False,
    )
    choices.change(
        _refresh_ai_handoff_ui,
        [manifest, choices, disable_api_handoff],
        [ai_handoff_group, ai_handoff_alert, ai_prompt_box, ai_en_files],
        queue=False,
    )
    choices.change(_handoff_target_dd, [manifest, choices], [ai_ar_paste_target], queue=False)
    manifest.change(_handoff_target_dd, [manifest, choices], [ai_ar_paste_target], queue=False)
    ai_ar_paste_btn.click(
        _apply_pasted_arabic_subtitle,
        [ai_ar_paste_text, ai_ar_paste_target, manifest, choices, disable_api_handoff],
        [choices, ai_handoff_group, ai_handoff_alert, ai_prompt_box, ai_en_files, ai_ar_paste_text],
        queue=False,
    )
    ai_glossary_save_btn.click(
        _save_external_glossary_notes,
        [ai_glossary_paste, manifest, choices, series, series_picker, disable_api_handoff],
        [ai_glossary_status, ai_prompt_box, ai_glossary_paste],
        queue=False,
    )
    def _on_disable_api_toggle(val, items, selections):
        save_disable_api_pref(bool(val))
        return _refresh_ai_handoff_ui(items, selections, bool(val))
    disable_api_handoff.change(
        _on_disable_api_toggle,
        [disable_api_handoff, manifest, choices],
        [ai_handoff_group, ai_handoff_alert, ai_prompt_box, ai_en_files],
        queue=False,
    )
    back.click(lambda:(gr.update(visible=True),gr.update(visible=False)),outputs=[source_group,subtitle_group])
    def invalidate():
        return [],{},gr.update(interactive=False)
    source.change(invalidate,outputs=[manifest,choices,next_button])
    series_picker.change(invalidate,outputs=[manifest,choices,next_button],queue=False)
    series.change(invalidate,outputs=[manifest,choices,next_button],queue=False)
    season_input.change(invalidate,outputs=[manifest,choices,next_button],queue=False)
    picks.change(invalidate,outputs=[manifest,choices,next_button])
    local_file.change(invalidate,outputs=[manifest,choices,next_button])
    def run(items, selection, anime, provider_v, key_v, model_v, base_v, codec_v, cq_v, count_v, logo_v, selected_series, q720_v, q480_v, preset_v, offset_v, season_val="", disable_api_v=True):
        anime = _resolve_series_name(selected_series, anime)
        if not items:
            raise gr.Error("حمّل الملفات الأول.")
        if bool(disable_api_v):
            miss_r, _, _, _ = _prepare_ai_handoff(items, selection, True)
            if miss_r:
                raise gr.Error(f"⛔ استخدام الـ API متوقف: الحلقات ({', '.join(miss_r)}) لسه ملهاش ترجمة عربية! حمّل ملف الإنجليزي والبرومبت من فوق، خلّي الذكاء الاصطناعي يترجمه، وارفعه هنا الأول.")
        key_v = (key_v or "").strip() or load_settings().get("api_key", "")
        source_paths = "\n".join(item["path"] for item in items)
        ext_quals = tuple(q for q, on in ((720, bool(q720_v)), (480, bool(q480_v))) if on)
        args = [source_paths,anime,SERIES_NEW_OPT,"bleach_style",cfg.get("wrap_mode","sequential"),cfg.get("soften_exclaim",True),
                "Auto (سحب ترجمة MKV إن وجدت، وإلا Whisper)","large-v3",provider_v,key_v,model_v,base_v,
                codec_v,cq_v,(preset_v or cfg.get("preset","p5")),cfg.get("x265_preset","slow"),"copy",
                cfg.get("credit_translator",""),cfg.get("credit_typesetter",""),cfg.get("credit_encoder",""),False,
                logo_v,cfg.get("logo_opacity",0.47),cfg.get("logo_scale",0.115),[],{},False,count_v,"grid","",items,selection,ext_quals,float(offset_v or 0.0),season_val]
        completed = False
        last_job = {}
        run_t0 = time.monotonic()
        for result in step_batch_process(*args):
            result = list(result)
            failed = isinstance(result[8],dict) and result[8].get("visible") is True
            completed = completed or (isinstance(result[9],dict) and result[9].get("visible") is True)
            complete = completed
            if isinstance(result[7], dict) and result[7].get("files"):
                last_job = result[7]
            yield (result[0],result[1],result[2],result[5],result[6],result[7],result[14],
                   gr.update(visible=failed),gr.update(visible=not failed and not complete),gr.update(visible=complete))
        if completed:
            _delete_batch_subs(items, selection)
            try:
                _out_files = (last_job or {}).get("files") or []
                _out_b = sum(Path(f).stat().st_size for f in _out_files if Path(f).is_file())
                _g_r = load_settings().get("gpu_hourly_rate")
                _g_r_eff = float(_g_r) if _g_r is not None else cost_tracker.detect_gpu_and_rate()[1]
                cost_tracker.record_batch_run(
                    series=anime or "Anime",
                    episodes_count=len(items),
                    elapsed_sec=time.monotonic() - run_t0,
                    gpu_hourly_rate=_g_r_eff,
                    output_bytes=_out_b,
                    ai_mode=("manual" if bool(disable_api_v) else str(provider_v)),
                    kind="process",
                )
            except Exception:
                pass
    key_inputs = [
        dood_key, dood_mirror, mp4_key, uq_key, uq_domain, sw_key, fm_key, px_key, gf_token,
        key, upfiles_key, tg_bot_token, tg_bot_chat_id,
        r2_account_id, r2_access_key, r2_secret_key, r2_bucket, r2_public_url,
    ]
    cf_inputs = [cf_vault_url, cf_vault_user, cf_vault_pass]
    recall_outputs = key_inputs + cf_inputs + [save_keys_status, r2, ap_hosts]

    def _ui_save_upload_keys(*args):
        msg = save_upload_keys(*args)
        by_key, ap_list = _resolve_hosts_state(load_settings())
        return msg, gr.update(value=by_key["r2"]), gr.update(value=ap_list)

    def _ui_cf_vault_push(*args):
        msg = cf_vault_push(*args)
        by_key, ap_list = _resolve_hosts_state(load_settings())
        return msg, gr.update(value=by_key["r2"]), gr.update(value=ap_list)

    save_keys_btn.click(_ui_save_upload_keys, key_inputs, [save_keys_status, r2, ap_hosts], queue=False)
    cf_pull_btn.click(cf_vault_pull, cf_inputs, recall_outputs, queue=False)
    cf_push_btn.click(_ui_cf_vault_push, cf_inputs + key_inputs, [save_keys_status, r2, ap_hosts], queue=False)
    recall_keys_btn.click(recall_all_keys, [], recall_outputs, queue=False)
    import_secrets_up.change(import_secrets_json, [import_secrets_up], recall_outputs, queue=False)
    export_keys_btn.click(export_secrets_package, key_inputs, [export_secrets_out, export_env_box, save_keys_status], queue=False)
    if demo is not None:
        demo.load(recall_all_keys, [], recall_outputs, queue=False)

    step2_sync_cbs = [r2, dood, mp4upload, streamwish, filemoon, pixeldrain, gofile, upfiles, uqload]

    def _sync_ap_hosts_to_step2(selected_hosts, tg_bot_val, *cur_flags):
        sel = set(selected_hosts or [])
        target_flags = [lbl in sel for lbl, _ in _host_key_pairs]
        cur_bools = [bool(x) for x in cur_flags]
        if target_flags == cur_bools:
            return (gr.skip(),) * len(_host_key_pairs)
        by_key = {hk: (lbl in sel) for lbl, hk in _host_key_pairs}
        save_hosts_pref(
            by_key["dood"], by_key["mp4upload"], by_key["uqload"],
            by_key["streamwish"], by_key["filemoon"], by_key["pixeldrain"],
            by_key["gofile"], by_key["upfiles"], bool(tg_bot_val),
            r2_on=by_key["r2"],
        )
        return tuple(
            target_flags[i] if target_flags[i] != cur_bools[i] else gr.skip()
            for i in range(len(_host_key_pairs))
        )

    ap_hosts.change(
        _sync_ap_hosts_to_step2,
        [ap_hosts, tg_bot_send] + step2_sync_cbs,
        step2_sync_cbs,
        queue=False,
    )
    host_pref_cbs = [dood, mp4upload, uqload, streamwish, filemoon, pixeldrain, gofile, upfiles, tg_bot_send, r2]

    def _sync_step2_to_ap_hosts(d_on, m_on, u_on, s_on, f_on, p_on, g_on, uf_on, tg_bot_on, r2_on, cur_ap_hosts):
        save_hosts_pref(d_on, m_on, u_on, s_on, f_on, p_on, g_on, uf_on, tg_bot_on, r2_on=r2_on)
        by_key = {
            "r2": bool(r2_on),
            "dood": bool(d_on),
            "mp4upload": bool(m_on),
            "uqload": bool(u_on),
            "streamwish": bool(s_on),
            "filemoon": bool(f_on),
            "pixeldrain": bool(p_on),
            "gofile": bool(g_on),
            "upfiles": bool(uf_on),
        }
        target_ap = [lbl for lbl, hk in _host_key_pairs if by_key[hk]]
        if set(target_ap) == set(cur_ap_hosts or []):
            return gr.skip()
        return gr.update(value=target_ap)

    for _hcb in host_pref_cbs:
        _hcb.change(_sync_step2_to_ap_hosts, host_pref_cbs + [ap_hosts], [ap_hosts], queue=False)

    upload_args = [
        job,
        dood, dood_key, dood_mirror,
        mp4upload, mp4_key,
        uqload, uq_key, uq_domain,
        streamwish, sw_key,
        filemoon, fm_key,
        pixeldrain, px_key,
        gofile, gf_token,
        upfiles, upfiles_key,
        tg_upload, series, series_picker,
        upload_conc,
        tg_bot_send, tg_bot_token, tg_bot_chat_id,
        r2, r2_account_id, r2_access_key, r2_secret_key, r2_bucket, r2_public_url,
    ]
    manual_upload_args = [
        job,
        m_dood, dood_key, dood_mirror,
        m_mp4upload, mp4_key,
        m_uqload, uq_key, uq_domain,
        m_streamwish, sw_key,
        m_filemoon, fm_key,
        m_pixeldrain, px_key,
        m_gofile, gf_token,
        m_upfiles, upfiles_key,
        m_tg_upload, series, series_picker,
        m_upload_conc,
        m_tg_bot_send, tg_bot_token, tg_bot_chat_id,
        m_r2, r2_account_id, r2_access_key, r2_secret_key, r2_bucket, r2_public_url,
    ]
    def auto_upload(
        job_state,
        d_on, d_key, d_mir, m_on, m_key, u_on, u_key, u_dom, s_on, s_key, f_on, f_key, p_on, p_key, g_on, g_tok,
        uf_on, uf_key, tg_v, anime, pick, u_conc_v=5,
        tg_bot_on=True, tg_bt="", tg_cid="",
        r2_on=False, r2_acct="", r2_ak="", r2_sk="", r2_bkt="", r2_pub="",
    ):
        if not job_state or not job_state.get("files"):
            yield gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), "failed"
            return
        if not any((r2_on, d_on, m_on, u_on, s_on, f_on, p_on, g_on, uf_on, tg_v)):
            yield gr.skip(), gr.skip(), "", "", "ℹ️ مفيش وجهة رفع متعلمة — النتائج محفوظة محلياً. تقدر ترفعها يدوياً من قسم «روابط السيرفرات».", "", gr.skip(), "none"
            return
        yield gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.update(visible=True), "pending"
        box = {}
        try:
            for hud, log_txt, watch_txt, dl_txt, links_txt, bulk_txt in step2_approve_and_upload(
                job_state,
                d_on, d_key, d_mir, m_on, m_key, u_on, u_key, u_dom, s_on, s_key, f_on, f_key, p_on, p_key, g_on, g_tok,
                tg_v, anime, pick, status_box=box, enable_upfiles=uf_on, upfiles_key=uf_key, upload_concurrency=u_conc_v,
                send_tg_bot=tg_bot_on, tg_bot_token=tg_bt, tg_bot_chat_id=tg_cid,
                enable_r2=r2_on, r2_account_id=r2_acct, r2_access_key=r2_ak,
                r2_secret_key=r2_sk, r2_bucket=r2_bkt, r2_public_url=r2_pub,
            ):
                yield hud, log_txt, watch_txt, dl_txt, links_txt, bulk_txt, gr.skip(), gr.skip()
        finally:
            pass
        yield gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), box.get("state", "failed") if box.get("state") != "pending" else "failed"
    def manual_upload(
        job_state,
        d_on, d_key, d_mir, m_on, m_key, u_on, u_key, u_dom, s_on, s_key, f_on, f_key, p_on, p_key, g_on, g_tok,
        uf_on, uf_key, tg_v, anime, pick, u_conc_v=5,
        tg_bot_on=True, tg_bt="", tg_cid="",
        r2_on=False, r2_acct="", r2_ak="", r2_sk="", r2_bkt="", r2_pub="",
    ):
        box = {}
        for hud, log_txt, watch_txt, dl_txt, links_txt, bulk_txt in step2_approve_and_upload(
            job_state,
            d_on, d_key, d_mir, m_on, m_key, u_on, u_key, u_dom, s_on, s_key, f_on, f_key, p_on, p_key, g_on, g_tok,
            tg_v, anime, pick, status_box=box, enable_upfiles=uf_on, upfiles_key=uf_key, upload_concurrency=u_conc_v,
            send_tg_bot=tg_bot_on, tg_bot_token=tg_bt, tg_bot_chat_id=tg_cid,
            enable_r2=r2_on, r2_account_id=r2_acct, r2_access_key=r2_ak,
            r2_secret_key=r2_sk, r2_bucket=r2_bkt, r2_public_url=r2_pub,
        ):
            yield hud, log_txt, watch_txt, dl_txt, links_txt, bulk_txt, gr.skip()
        yield gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), box.get("state", "failed") if box.get("state") != "pending" else "failed"
    def _ignore_mirai_all(selections, disable_api):
        out_sel = {}
        for k, v in (selections or {}).items():
            row = dict(v) if isinstance(v, dict) else {}
            if row.get("source_kind") == "mirai":
                row["mode"] = "أوتوماتيك"
                row.pop("subtitle", None)
                row.pop("source_kind", None)
                row.pop("translator", None)
            out_sel[k] = row
        msg = "✓ تم إلغاء miraianime — " + ("تم تجهيز البرومبت وملف الإنجليزي بالأسفل لتترجمه عند الذكاء الاصطناعي." if disable_api else "الحلقات هتترجم من ملف الفيديو نفسه بـ API.")
        return out_sel, msg

    ignore_mirai_btn.click(_ignore_mirai_all, [choices, disable_api_handoff], [choices, mirai_note], queue=False)
    extra_720p.change(save_extra_qualities_pref, [extra_720p, extra_480p], [], queue=False)
    extra_480p.change(save_extra_qualities_pref, [extra_720p, extra_480p], [], queue=False)
    concurrency.change(save_speed_prefs, [concurrency, nvenc_preset], [], queue=False)
    nvenc_preset.change(save_speed_prefs, [concurrency, nvenc_preset], [], queue=False)
    start_event = start.click(run,[manifest,choices,series,provider,key,model,base,codec,cq,concurrency,logo_position,series_picker,extra_720p,extra_480p,nvenc_preset,sub_offset_sec,season_input,disable_api_handoff],
                [progress,logs,preview,videos,ass,job,en_files,subtitle_group,processing_group,result_group])
    upload_event = start_event.then(auto_upload, upload_args, [progress, logs, watch_links_box, dl_links_box, links, animerza_bulk_box, processing_group, upload_status])
    if tgchan:
        def _ui_bot_detect(tok):
            try:
                cid = tgchan.bot_detect_chat_id(tok)
                return cid, f"✅ تم جلب Chat ID تلقائياً: `{cid}` وحفظه! اضغط «احفظ وجرّب البوت الآن» للتأكد."
            except Exception as exc:
                return gr.skip(), f"⚠️ {exc}"

        def _ui_bot_test(tok, cid):
            res = tgchan.bot_test_message(tok, cid)
            new_cid = tgchan.bot_load_config().get("chat_id", cid)
            ok_flag = res.startswith("✅")
            return new_cid, res, (True if ok_flag else gr.skip()), (True if ok_flag else gr.skip())

        tg_bot_detect_btn.click(_ui_bot_detect, [tg_bot_token], [tg_bot_chat_id, tg_bot_status], queue=False)
        tg_bot_test_btn.click(_ui_bot_test, [tg_bot_token, tg_bot_chat_id], [tg_bot_chat_id, tg_bot_status, tg_bot_send, m_tg_bot_send], queue=False)
        tg_send_code_btn.click(fn=tgchan.ui_send_code, inputs=[tg_api_id, tg_api_hash, tg_phone], outputs=[tg_status])
        tg_login_btn.click(fn=tgchan.ui_complete_login, inputs=[tg_code, tg_password], outputs=[tg_status])
        tg_setup_btn.click(fn=tgchan.ui_ensure_channel, inputs=[tg_channel_title], outputs=[tg_status])
        tg_setup_btn.click(fn=lambda: gr.update(value=bool(tgchan.is_ready())), outputs=[tg_upload], queue=False)
    step2_cbs = [r2, dood, mp4upload, uqload, streamwish, filemoon, pixeldrain, gofile, upfiles, tg_bot_send, tg_upload, upload_conc]
    step4_cbs = [m_r2, m_dood, m_mp4upload, m_uqload, m_streamwish, m_filemoon, m_pixeldrain, m_gofile, m_upfiles, m_tg_bot_send, m_tg_upload, m_upload_conc]
    start.click(lambda *vals: tuple(vals), step2_cbs, step4_cbs, queue=False)
    upload_conc.change(save_upload_conc_pref, [upload_conc], [], queue=False)
    m_upload_conc.change(save_upload_conc_pref, [m_upload_conc], [], queue=False)
    job.change(_desktop_6080_status_text, [job], [desktop_6080_info], queue=False)
    desktop_6080_btn.click(launch_desktop_6080_browser, [job], [desktop_6080_info], queue=False)
    keep_for_season_zip.change(
        lambda k: gr.update(value="📦 احفظ الحلقات الجاهزة وامسح الخام فقط ← ابدأ الدفعة التالية" if k else "امسح الدفعة وابدأ الدفعة التالية"),
        [keep_for_season_zip], [again], queue=False,
    )
    upload_button.click(lambda: gr.update(visible=True),outputs=[processing_group],queue=False)
    upload_event2 = upload_button.click(manual_upload, manual_upload_args, [progress, logs, watch_links_box, dl_links_box, links, animerza_bulk_box, upload_status])
    batch_outputs = [manifest, choices, job, upload_status, progress, logs, preview, videos, ass, en_files, watch_links_box, dl_links_box, links, animerza_bulk_box, again,
                     source_group, subtitle_group, processing_group, result_group, wipe_confirm, status, next_button, download,
                     batch_pos, batch_go, mirai_note, start]
    def finish_season_zips(job_state, anime, selected_series, use_uf, use_gf, use_px, uf_k, gf_tok, px_k, wipe_eps, season_val=""):
        anime_eff = _resolve_series_name(selected_series, anime)
        s_dot = dotted_core(_build_naming_series(anime_eff, season_val))
        cur_folder = (job_state or {}).get("folder") or ""
        if not s_dot and cur_folder:
            s_dot = Path(cur_folder).name.split(".EP")[0]
        if not s_dot:
            s_dot = "Anime"
        search_dirs: List[str] = []
        if cur_folder and Path(cur_folder).is_dir():
            search_dirs.append(cur_folder)
        if STORAGE_ROOT.is_dir():
            for child in STORAGE_ROOT.iterdir():
                if child.is_dir() and child.name.startswith(s_dot) and str(child) not in search_dirs:
                    search_dirs.append(str(child))
        if not search_dirs:
            yield render_progress_hud(0.0, "SEASON ZIP · ERROR", "مفيش مجلد حلقات جاهز للضغط.", "—", "—", mode="error"), "", [], "", gr.skip()
            return

        out_dir = str(STORAGE_ROOT / "_season_zips" / _safe_name(s_dot))
        logs_z: List[str] = []

        def _zlog(m: str) -> None:
            line = f"[{time.strftime('%H:%M:%S')}] {m}"
            logs_z.append(line)
            _append_disk_log(line)

        def _run_z_task(fn, *f_args, badge: str, title: str, mode: str, cur_zips, cur_links):
            q_ev: queue.Queue = queue.Queue()
            box_r: Dict[str, Any] = {}

            def _wrk() -> None:
                try:
                    box_r["val"] = fn(
                        *f_args,
                        log_cb=lambda m: q_ev.put(("log", str(m))),
                        progress_cb=lambda p, met, det: q_ev.put(("prog", (p, met, det))),
                    )
                except BaseException as exc:
                    box_r["err"] = exc

            th = threading.Thread(target=_wrk, daemon=True)
            th.start()
            pct_v, met_v, det_v = 1.0, title, ""
            last_t = 0.0
            while th.is_alive() or not q_ev.empty():
                dirty = False
                while not q_ev.empty():
                    k, p = q_ev.get_nowait()
                    dirty = True
                    if k == "prog":
                        pct_v, met_v, det_v = p
                    else:
                        _zlog(str(p))
                now_t = time.monotonic()
                if dirty and (now_t - last_t >= 0.35 or not th.is_alive()):
                    last_t = now_t
                    yield render_progress_hud(pct_v, badge, title, str(met_v), str(det_v), mode=mode), "\n".join(logs_z[-120:]), cur_zips, cur_links, gr.skip()
                time.sleep(0.2)
            th.join()
            if "err" in box_r:
                raise box_r["err"]
            return box_r.get("val")

        yield render_progress_hud(1.0, "SEASON ZIP · PACKING", "جاري تجميع وضغط 3 ملفات ZIP (1080p / 720p / 480p)...", s_dot, "—", mode="cyan"), "\n".join(logs_z[-120:]), [], "", gr.update(visible=True)
        try:
            zips_map: Dict[str, str] = yield from _run_z_task(
                make_season_quality_zips,
                s_dot, search_dirs, out_dir,
                badge="SEASON ZIP · PACKING",
                title="ضغط 3 ملفات ZIP للموسم (1080p / 720p / 480p)...",
                mode="cyan",
                cur_zips=[],
                cur_links="",
            )
        except Exception as exc:
            yield render_progress_hud(0.0, "SEASON ZIP · ERROR", str(exc)[:120], "—", "—", mode="error"), "\n".join(logs_z[-120:]), [], "", gr.skip()
            return

        zip_paths = list((zips_map or {}).values())
        if not zip_paths:
            msg_skip = "ℹ️ حلقة واحدة فقط — تم إلغاء الأرشفة في ZIP (متاحة بدون ضغط)."
            _zlog(msg_skip)
            yield render_progress_hud(100.0, "SEASON ZIP · SKIPPED", msg_skip, s_dot, "بدون ZIP", mode="done"), "\n".join(logs_z[-120:]), [], msg_skip, gr.skip()
            return
        link_lines: List[str] = []

        _cfg = load_settings()
        uf_k_eff = (uf_k or "").strip() or _cfg.get("upfiles_api_key", "")
        gf_t = (gf_tok or "").strip() or _cfg.get("gofile_api_token", "")
        px_k_eff = (px_k or "").strip() or _cfg.get("pixeldrain_api_key", "")

        upload_targets = [
            ("UpFiles", use_uf, upload_to_upfiles, uf_k_eff),
            ("GoFile", use_gf, upload_to_gofile, gf_t),
            ("Pixeldrain", use_px, upload_to_pixeldrain, px_k_eff),
        ]
        for q_tag, zp in zips_map.items():
            link_lines.append(f"=== حزمة الموسم الكامل [{q_tag}] ({Path(zp).name}) ===")
            for h_name, h_on, h_fn, h_tok in upload_targets:
                if not h_on:
                    continue
                try:
                    res_u = yield from _run_z_task(
                        h_fn, zp, h_tok,
                        badge=f"ZIP UPLOAD · {h_name.upper()} [{q_tag}]",
                        title=f"جاري رفع ZIP {q_tag} على {h_name}...",
                        mode="violet",
                        cur_zips=zip_paths,
                        cur_links="\n".join(link_lines),
                    )
                    if isinstance(res_u, dict) and res_u.get("download_url"):
                        link_lines.append(f"{h_name} ({q_tag} ZIP): {res_u['download_url']}")
                except Exception as exc:
                    _zlog(f"⚠️ فشل رفع {q_tag} ZIP على {h_name}: {exc}")
                    link_lines.append(f"{h_name} ({q_tag} ZIP): ❌ فشل ({exc})")
            link_lines.append("")

        zip_links_txt = "\n".join(link_lines).strip()
        if tgchan and tgchan.bot_is_ready() and zip_links_txt:
            try:
                tgchan.bot_send_text(f"🏁 ملفات ZIP للموسم الكامل — {s_dot}\n\n{zip_links_txt}")
                _zlog("🤖✅ تم إرسال روابط الـ ZIP إلى بوت تيليجرام!")
            except Exception as exc_b:
                _zlog(f"⚠️ تعذر إرسال روابط ZIP للبوت: {exc_b}")

        if wipe_eps:
            for d_del in search_dirs:
                try:
                    shutil.rmtree(d_del, ignore_errors=True)
                    _zlog(f"🧹 تم مسح مجلد الحلقات: {d_del}")
                except Exception:
                    pass

        yield render_progress_hud(100.0, "SEASON ZIP · DONE ✓", f"اكتمل تجهيز ورفع {len(zip_paths)} ملف ZIP للموسم!", s_dot, ", ".join(zips_map.keys()), mode="done"), "\n".join(logs_z[-120:]), zip_paths, zip_links_txt, gr.skip()

    season_finish_btn.click(
        finish_season_zips,
        [job, series, series_picker, sz_upfiles, sz_gofile, sz_pixeldrain, upfiles_key, gf_token, px_key, sz_wipe_after, season_input],
        [progress, logs, season_zip_files, season_zip_links, processing_group],
    )

    def _merge_quality_sections(texts: List[str], kind_label: str) -> str:
        buckets: Dict[str, List[str]] = {}
        order_q: List[str] = []
        for raw_t in texts or []:
            if not (raw_t or "").strip():
                continue
            cur_q = ""
            for ln in raw_t.splitlines():
                m_h = re.match(r"^═══ .*? — (\S+) ═══$", ln.strip())
                if m_h:
                    cur_q = m_h.group(1)
                    if cur_q not in buckets:
                        buckets[cur_q] = []
                        order_q.append(cur_q)
                    continue
                if cur_q:
                    buckets[cur_q].append(ln)
        if not order_q:
            return "\n\n".join(t.strip() for t in (texts or []) if (t or "").strip())
        final_q = [q for q in ("2160p", "1080p", "720p", "480p") if q in buckets] + [q for q in order_q if q not in ("2160p", "1080p", "720p", "480p")]
        out_l: List[str] = []
        for q in final_q:
            body_lines = [b for b in buckets[q] if b.strip()]
            if not body_lines:
                continue
            out_l.append(f"═══ {kind_label} — {q} ═══")
            out_l.extend(body_lines)
            out_l.append("")
        return "\n".join(out_l).strip()

    def _merge_bulk_lines(texts: List[str]) -> str:
        bw: Dict[str, List[str]] = {}
        bd: Dict[str, List[str]] = {}
        for raw_t in texts or []:
            for ln in (raw_t or "").splitlines():
                s = ln.strip()
                if not s:
                    continue
                if s.startswith("[DL]"):
                    parts = [p.strip() for p in s.split("|")]
                    q = parts[2] if len(parts) > 2 else "other"
                    bd.setdefault(q, []).append(s)
                else:
                    parts = [p.strip() for p in s.split("|")]
                    q = parts[2] if len(parts) > 2 else "other"
                    bw.setdefault(q, []).append(s)
        q_seq = ("2160p", "1080p", "720p", "480p")
        out_b: List[str] = []
        for q in [x for x in q_seq if x in bw] + [x for x in bw if x not in q_seq]:
            out_b.extend(bw[q])
        if bw and bd:
            out_b.append("")
        for q in [x for x in q_seq if x in bd] + [x for x in bd if x not in q_seq]:
            out_b.extend(bd[q])
        return "\n".join(out_b).strip()

    def run_autopilot(
        src, uploaded, selected, mapping, anime, selected_series, bsz, ap_hosts_sel, ap_bot_on, ap_zip_on,
        provider_v, key_v, model_v, base_v, codec_v, cq_v, conc_v, logo_v, q720_v, q480_v, preset_v, offset_v,
        d_key, d_mir, m_key, u_key, u_dom, s_key, f_key, p_key, g_tok, uf_key, u_conc_v,
        tg_bt, tg_cid, zip_uf_on, zip_gf_on, zip_px_on,
        season_val="", d_meta=None,
        r2_acct="", r2_ak="", r2_sk="", r2_bkt="", r2_pub="",
        disable_api_v=True,
    ):
        _ap_tail = (gr.skip(),) * 7
        anime_eff = _resolve_series_name(selected_series, anime)
        try:
            resolved = _wizard_source_text(src, uploaded)
        except ValueError as exc:
            err_m = "❌ " + str(exc)
            yield (gr.skip(),) * 17 + (err_m, gr.skip()) + _ap_tail
            return
        if not resolved.strip():
            yield (gr.skip(),) * 17 + ("❌ حط رابط تورنت أو ارفع ملف .torrent الأول.", gr.skip()) + _ap_tail
            return

        bsz_n = _clamp_batch_size(bsz)
        _, ordered = _batch_slice(selected, mapping, 0, bsz_n)
        if not ordered:
            src_lines = [ln.strip() for ln in resolved.splitlines() if ln.strip()]
            has_remote = any(not Path(ln).exists() for ln in src_lines)
            if has_remote:
                yield (
                    render_progress_hud(0.5, "AUTO-PILOT · LISTING", "جاري قراءة ملفات التورنت تلقائياً...", anime_eff or "...", "انتظر ثواني...", mode="cyan"),
                    "🔍 جاري قراءة قائمة الحلقات من التورنت تلقائياً...",
                    gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(),
                    gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(),
                    gr.update(visible=False), gr.update(visible=False), gr.update(visible=True), gr.update(visible=False),
                    "🔍 جاري فحص التورنت...", gr.update(interactive=False),
                ) + _ap_tail
                upd_list, auto_map, list_note = step_list_batch_files(resolved)
                auto_picks = [val for _, val in (upd_list.get("choices") or [])]
                if not auto_picks:
                    err_l = f"❌ تعذر استخراج حلقات من التورنت:\n{list_note}"
                    yield (
                        render_progress_hud(0.0, "AUTO-PILOT · ERROR", "فشل قراءة التورنت", anime_eff or "—", "—", mode="error"),
                        err_l,
                        gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(),
                        gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(),
                        gr.update(visible=True), gr.update(visible=False), gr.update(visible=False), gr.update(visible=False),
                        err_l, gr.update(interactive=True),
                    ) + _ap_tail
                    return
                if not (anime_eff or "").strip() or not isinstance(d_meta, dict) or not d_meta:
                    _raw_ap = [re.sub(r"\s*\(\d+\s*MB\).*$", "", str(lbl)).strip() for lbl, _ in (upd_list.get("choices") or [])]
                    _m_ap = split_anime_season_meta(_raw_ap, use_anilist=True)
                    if not (anime_eff or "").strip():
                        anime_eff = (_m_ap.get("base_anime") or "").strip()
                    if not (season_val or "").strip():
                        season_val = (_m_ap.get("season_label") or "").strip()
                    d_meta = _m_ap
                selected = auto_picks
                mapping = auto_map
                _, ordered = _batch_slice(selected, mapping, 0, bsz_n)
            elif not (anime_eff or "").strip() or not isinstance(d_meta, dict) or not d_meta:
                _m_loc = split_anime_season_meta([Path(src_lines[0]).name], use_anilist=True)
                if not (anime_eff or "").strip():
                    anime_eff = (_m_loc.get("base_anime") or "").strip()
                if not (season_val or "").strip():
                    season_val = (_m_loc.get("season_label") or "").strip()
                d_meta = _m_loc

        if not (anime_eff or "").strip():
            yield (gr.skip(),) * 17 + ("❌ تعذر استخراج اسم الأنمي تلقائياً — اكتبه أو اختاره الأول.", gr.skip()) + _ap_tail
            return
        if not ordered:
            # لو ملف محلي واحد من غير checkboxes
            total_batches = 1
            slices: List[Optional[List[str]]] = [None]
        else:
            total_batches = max(1, -(-len(ordered) // bsz_n))
            slices = [ordered[p:p + bsz_n] for p in range(0, len(ordered), bsz_n)]

        sel_h = set(ap_hosts_sel or [])
        r2_on = "Cloudflare R2 (مباشر للمشغل)" in sel_h
        d_on = "Dood / Playmogo" in sel_h
        m_on = "Mp4upload" in sel_h
        sw_on = "Streamwish" in sel_h
        fm_on = "Filemoon" in sel_h
        px_on = "Pixeldrain" in sel_h
        gf_on = "GoFile" in sel_h
        uf_on = "UpFiles" in sel_h
        uq_on = "Uqload" in sel_h

        cur_s = load_settings()
        key_v = (key_v or "").strip() or cur_s.get("api_key", "")
        ext_quals = tuple(q for q, on in ((720, bool(q720_v)), (480, bool(q480_v))) if on)
        s_dot = dotted_core(_build_naming_series(anime_eff, season_val)) or "Anime"

        all_watch: List[str] = []
        all_dl: List[str] = []
        all_bulk: List[str] = []
        all_rep: List[str] = []
        season_dirs: List[str] = []
        last_job: Dict[str, Any] = {}
        last_prev = None
        last_vids = None
        last_ass = None
        last_en = None
        ap_logs: List[str] = []

        def _ap_log(msg: str) -> None:
            ap_logs.append(f"[{time.strftime('%H:%M:%S')}] {msg}")

        _ap_log(f"🤖 بدء الوضع الآلي الكامل لـ {anime_eff}: {len(ordered) or 1} حلقة على {total_batches} دفعة (حجم الدفعة {bsz_n}).")
        yield (
            render_progress_hud(1.0, "AUTO-PILOT · STARTING", f"بدء الوضع الآلي للموسم بالكامل ({total_batches} دفعات)...", anime_eff, "جاري التحضير...", mode="cyan"),
            "\n".join(ap_logs[-120:]),
            None, None, None, {}, None, "", "", "", "", [], "",
            gr.update(visible=False), gr.update(visible=False), gr.update(visible=True), gr.update(visible=False),
            "🤖 الوضع الآلي شغال الآن...", gr.update(interactive=False),
        ) + _ap_tail

        for b_idx, part_slice in enumerate(slices, 1):
            offset_p = (b_idx - 1) * bsz_n
            _ap_log(f"━━━ 🤖 الدفعة {b_idx}/{total_batches}: جاري التحميل... ━━━")
            b_manifest: List[Dict[str, Any]] = []
            dl_err = ""
            for vals in step_download_wizard(resolved, part_slice if part_slice is not None else selected, mapping, anime_eff, SERIES_NEW_OPT, start_ep_offset=offset_p, season_label=season_val, detected_meta=d_meta):
                if vals[0]:
                    b_manifest = vals[0]
                msg_d = str(vals[3] or "")
                if msg_d.startswith("❌"):
                    dl_err = msg_d
                yield (
                    render_progress_hud(5.0, f"AUTO-PILOT · BATCH {b_idx}/{total_batches} · DOWNLOAD", f"الدفعة {b_idx} من {total_batches}: تحميل الحلقات...", msg_d[:90], anime_eff, mode="cyan"),
                    "\n".join((ap_logs + [msg_d])[-120:]),
                    gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(),
                    gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(),
                    gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(),
                ) + _ap_tail
            if not b_manifest:
                err_b = dl_err or f"❌ فشل تحميل الدفعة {b_idx}."
                yield (
                    render_progress_hud(0.0, f"AUTO-PILOT · BATCH {b_idx} ERROR", err_b[:100], anime_eff, "—", mode="error"),
                    "\n".join((ap_logs + [err_b])[-120:]),
                    gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(),
                    gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(),
                    gr.update(visible=True), gr.update(visible=False), gr.update(visible=False), gr.update(visible=False),
                    err_b, gr.update(interactive=True),
                ) + _ap_tail
                return

            _ap_log(f"🔍 الدفعة {b_idx}/{total_batches}: فحص ترجمات miraianime...")
            yield (
                render_progress_hud(10.0, f"AUTO-PILOT · BATCH {b_idx}/{total_batches} · SUBTITLES", "فحص ترجمات miraianime الجاهزة...", f"{len(b_manifest)} حلقات", anime_eff, mode="cyan"),
                "\n".join(ap_logs[-120:]),
                gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(),
                gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(),
                gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(),
            ) + _ap_tail
            b_choices, mirai_msg = _mirai_prefetch(b_manifest, {})
            if mirai_msg:
                _ap_log(mirai_msg.replace("\n\n", " | "))

            if bool(disable_api_v):
                miss_ap, en_ap, prompt_ap, alert_ap = _prepare_ai_handoff(b_manifest, b_choices, True)
                if miss_ap:
                    _ap_log(f"🛑 توقف عند الدفعة {b_idx}: الحلقات ({', '.join(miss_ap)}) ملهاش ترجمة جاهزة — تم تجهيز البرومبت وملف الإنجليزي في الخطوة 2.")
                    yield (
                        render_progress_hud(0.0, "AUTO-PILOT · NEED SUBTITLE", f"مطلوب ترجمة يدوية لـ {', '.join(miss_ap)}", anime_eff, "انتقل إلى الخطوة 2", mode="error"),
                        "\n".join(ap_logs[-120:]),
                        gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(),
                        gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(),
                        gr.update(visible=False), gr.update(visible=True), gr.update(visible=False), gr.update(visible=False),
                        f"🛑 وقفت الدفعة {b_idx} بدون استخدام API: الحلقات ({', '.join(miss_ap)}) ملهاش ترجمة جاهزة — حمّل ملف الإنجليزي والبرومبت في الخطوة 2 وارجع ارفعه للحرق.",
                        gr.update(interactive=True),
                        b_manifest, b_choices, mirai_msg, gr.update(visible=True), alert_ap, prompt_ap, en_ap,
                    )
                    return

            src_paths = "\n".join(it["path"] for it in b_manifest)
            burn_args = [
                src_paths, anime_eff, SERIES_NEW_OPT, "bleach_style", cfg.get("wrap_mode", "sequential"), cfg.get("soften_exclaim", True),
                "Auto (سحب ترجمة MKV إن وجدت، وإلا Whisper)", "large-v3", provider_v, key_v, model_v, base_v,
                codec_v, cq_v, (preset_v or cfg.get("preset", "p5")), cfg.get("x265_preset", "slow"), "copy",
                cfg.get("credit_translator", ""), cfg.get("credit_typesetter", ""), cfg.get("credit_encoder", ""), False,
                logo_v, cfg.get("logo_opacity", 0.47), cfg.get("logo_scale", 0.115), [], {}, False, conc_v, "grid", "",
                b_manifest, b_choices, ext_quals, float(offset_v or 0.0), season_val,
            ]
            b_job: Dict[str, Any] = {}
            ap_burn_t0 = time.monotonic()
            for res_b in step_batch_process(*burn_args):
                if isinstance(res_b[7], dict) and res_b[7].get("files"):
                    b_job = res_b[7]
                    last_job = b_job
                if res_b[2] is not None and not isinstance(res_b[2], dict):
                    last_prev = res_b[2]
                if res_b[5] is not None and not isinstance(res_b[5], dict):
                    last_vids = res_b[5]
                if res_b[6] is not None and not isinstance(res_b[6], dict):
                    last_ass = res_b[6]
                if res_b[14] is not None and not isinstance(res_b[14], dict):
                    last_en = res_b[14]
                yield (
                    res_b[0],
                    res_b[1],
                    gr.skip(), gr.skip(), gr.skip(), b_job or gr.skip(), gr.skip(),
                    gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(),
                    gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(),
                ) + _ap_tail
            _delete_batch_subs(b_manifest, b_choices)
            if b_job and b_job.get("files"):
                try:
                    _ap_b = sum(Path(f).stat().st_size for f in b_job.get("files", []) if Path(f).is_file())
                    _g_ap = load_settings().get("gpu_hourly_rate")
                    _g_ap_eff = float(_g_ap) if _g_ap is not None else cost_tracker.detect_gpu_and_rate()[1]
                    cost_tracker.record_batch_run(
                        series=anime_eff,
                        episodes_count=len(b_manifest),
                        elapsed_sec=time.monotonic() - ap_burn_t0,
                        gpu_hourly_rate=_g_ap_eff,
                        output_bytes=_ap_b,
                        ai_mode=("manual" if bool(disable_api_v) else str(provider_v)),
                        kind="process",
                    )
                except Exception:
                    pass
            if not b_job or not b_job.get("files"):
                _ap_log(f"⚠️ الدفعة {b_idx} لم تنتج ملفات — تخطي.")
                continue
            if b_job.get("folder") and b_job["folder"] not in season_dirs:
                season_dirs.append(b_job["folder"])

            def _unwrap_str(val: Any, prev: str) -> str:
                if isinstance(val, dict):
                    val = val.get("value")
                return str(val) if isinstance(val, str) and val else prev

            if any((r2_on, d_on, m_on, uq_on, sw_on, fm_on, px_on, gf_on, uf_on)):
                b_w, b_d, b_r, b_b = "", "", "", ""
                for hud_u, log_u, w_u, d_u, r_u, b_u in step2_approve_and_upload(
                    b_job,
                    d_on, d_key or cur_s.get("dood_api_key", ""), d_mir or cur_s.get("dood_mirror", "https://playmogo.com"),
                    m_on, m_key or cur_s.get("mp4upload_api_key", ""),
                    uq_on, u_key or cur_s.get("uqload_api_key", ""), u_dom or cur_s.get("uqload_domain", "https://uqload.cx"),
                    sw_on, s_key or cur_s.get("streamwish_api_key", ""),
                    fm_on, f_key or cur_s.get("filemoon_api_key", ""),
                    px_on, p_key or cur_s.get("pixeldrain_api_key", ""),
                    gf_on, g_tok or cur_s.get("gofile_api_token", ""),
                    False, anime_eff, SERIES_NEW_OPT,
                    enable_upfiles=uf_on, upfiles_key=uf_key or cur_s.get("upfiles_api_key", ""),
                    upload_concurrency=u_conc_v,
                    send_tg_bot=bool(ap_bot_on), tg_bot_token=tg_bt, tg_bot_chat_id=tg_cid,
                    enable_r2=r2_on,
                    r2_account_id=r2_acct or cur_s.get("r2_account_id", ""),
                    r2_access_key=r2_ak or cur_s.get("r2_access_key_id", ""),
                    r2_secret_key=r2_sk or cur_s.get("r2_secret_access_key", ""),
                    r2_bucket=r2_bkt or cur_s.get("r2_bucket", ""),
                    r2_public_url=r2_pub or cur_s.get("r2_public_url", ""),
                ):
                    b_w = _unwrap_str(w_u, b_w)
                    b_d = _unwrap_str(d_u, b_d)
                    b_r = _unwrap_str(r_u, b_r)
                    b_b = _unwrap_str(b_u, b_b)
                    yield (
                        hud_u, log_u,
                        gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(),
                        _merge_quality_sections(all_watch + ([b_w] if b_w else []), "📺 روابط المشاهدة"),
                        _merge_quality_sections(all_dl + ([b_d] if b_d else []), "⬇️ روابط التحميل"),
                        "\n".join(all_rep + ([b_r] if b_r else [])),
                        _merge_bulk_lines(all_bulk + ([b_b] if b_b else [])),
                        gr.skip(), gr.skip(),
                        gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(),
                    ) + _ap_tail
                if b_w:
                    all_watch.append(b_w)
                if b_d:
                    all_dl.append(b_d)
                if b_r:
                    all_rep.append(b_r)
                if b_b:
                    all_bulk.append(b_b)

            # مسح الخام تلقائياً بعد كل دفعة لتوفير المساحة (ونحتفظ بالمخرجات لو في أكثر من حلقة والمستخدم عايز ZIP)
            _is_single_run = (total_batches == 1 and len(ordered) <= 1 and len(b_manifest) <= 1)
            _wipe_episode_files(b_manifest, b_job, keep_outputs=(bool(ap_zip_on) and not _is_single_run))
            _ap_log(f"✅ الدفعة {b_idx}/{total_batches} خلصت واتنضف الخام.")

        merged_w = _merge_quality_sections(all_watch, "📺 روابط المشاهدة")
        merged_d = _merge_quality_sections(all_dl, "⬇️ روابط التحميل")
        merged_b = _merge_bulk_lines(all_bulk)
        merged_r = "\n\n".join(all_rep)

        season_summary_dir = STORAGE_ROOT / "_season_links" / _safe_name(s_dot)
        season_summary_dir.mkdir(parents=True, exist_ok=True)
        (season_summary_dir / "watch_links_season.txt").write_text(merged_w, encoding="utf-8")
        (season_summary_dir / "download_links_season.txt").write_text(merged_d, encoding="utf-8")
        (season_summary_dir / "animerza_bulk_season.txt").write_text(merged_b, encoding="utf-8")

        zip_paths: List[str] = []
        zip_links_txt = ""
        is_single_ep = (total_batches == 1 and len(ordered) <= 1)
        if ap_zip_on and season_dirs and is_single_ep:
            zip_links_txt = "ℹ️ حلقة واحدة فقط — تم إلغاء الأرشفة في ZIP (الحلقة مرفوعة مباشرة)."
            _ap_log(zip_links_txt)
        elif ap_zip_on and season_dirs:
            for hud_z, log_z, zp_z, zl_z, _ in finish_season_zips(
                last_job, anime_eff, SERIES_NEW_OPT, zip_uf_on, zip_gf_on, zip_px_on, uf_key, g_tok, p_key, False, season_val
            ):
                if isinstance(zp_z, list):
                    zip_paths = zp_z
                if isinstance(zl_z, str) and zl_z:
                    zip_links_txt = zl_z
                yield (
                    hud_z, log_z,
                    gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(),
                    merged_w, merged_d, merged_r, merged_b, zip_paths, zip_links_txt,
                    gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(),
                ) + _ap_tail

        if tgchan and ap_bot_on:
            _bt = (tg_bt or "").strip()
            _bc = (tg_cid or "").strip()
            if (bool(_bt and _bc) or tgchan.bot_is_ready()):
                try:
                    tgchan.bot_send_text(f"🏁 اكتمل الموسم بالكامل عبر الوضع الآلي (Auto-Pilot): {anime_eff} ✅\nمرفق ملفات الموسم المجمعة (1080p ← 720p ← 480p).", token=_bt, chat_id=_bc)
                    if merged_w:
                        tgchan.bot_send_document(str(season_summary_dir / "watch_links_season.txt"), caption=f"📺 كل روابط المشاهدة — {anime_eff}", token=_bt, chat_id=_bc)
                    if merged_d:
                        tgchan.bot_send_document(str(season_summary_dir / "download_links_season.txt"), caption=f"⬇️ كل روابط التحميل — {anime_eff}", token=_bt, chat_id=_bc)
                    if merged_b:
                        tgchan.bot_send_document(str(season_summary_dir / "animerza_bulk_season.txt"), caption=f"📋 كتلة Animerza للموسم كله — {anime_eff}", token=_bt, chat_id=_bc)
                except Exception as exc_f:
                    _ap_log(f"⚠️ تعذر إرسال ملفات الموسم للبوت: {exc_f}")

        yield (
            render_progress_hud(100.0, "AUTO-PILOT · SEASON COMPLETE ✓", f"تم إنهاء الموسم بالكامل ({total_batches} دفعات) تلقائياً!", anime_eff, "جاهز في الخطوة 4 + بوت تيليجرام", mode="done"),
            "\n".join(ap_logs[-120:]),
            last_prev, last_vids, last_ass, last_job, last_en,
            merged_w, merged_d, merged_r, merged_b, zip_paths, zip_links_txt,
            gr.update(visible=False), gr.update(visible=False), gr.update(visible=True), gr.update(visible=True),
            "✅ الوضع الآلي خلص الموسم بالكامل!", gr.update(interactive=True),
        ) + _ap_tail

    autopilot_inputs = [
        source, local_file, picks, file_map, series, series_picker, batch_size_ctrl, ap_hosts, ap_send_bot, ap_pack_zip,
        provider, key, model, base, codec, cq, concurrency, logo_position, extra_720p, extra_480p, nvenc_preset, sub_offset_sec,
        dood_key, dood_mirror, mp4_key, uq_key, uq_domain, sw_key, fm_key, px_key, gf_token, upfiles_key, upload_conc,
        tg_bot_token, tg_bot_chat_id, sz_upfiles, sz_gofile, sz_pixeldrain,
        season_input, detected_meta,
        r2_account_id, r2_access_key, r2_secret_key, r2_bucket, r2_public_url,
        disable_api_handoff,
    ]
    autopilot_outputs = [
        progress, logs, preview, videos, ass, job, en_files,
        watch_links_box, dl_links_box, links, animerza_bulk_box, season_zip_files, season_zip_links,
        source_group, subtitle_group, processing_group, result_group, status, again,
        manifest, choices, mirai_note, ai_handoff_group, ai_handoff_alert, ai_prompt_box, ai_en_files,
    ]
    def _refresh_cost_ui(g_rate, r2_bgt, pod_st, acct, ak, sk, bkt, probe_r2=False):
        save_cost_prefs(g_rate, r2_bgt, pod_st)
        cur_s = load_settings()
        acct_e = (acct or "").strip() or cur_s.get("r2_account_id", "")
        ak_e = (ak or "").strip() or cur_s.get("r2_access_key_id", "")
        sk_e = (sk or "").strip() or cur_s.get("r2_secret_access_key", "")
        bkt_e = (bkt or "").strip() or cur_s.get("r2_bucket", "")
        live_u = None
        if probe_r2 and acct_e and ak_e and sk_e and bkt_e:
            live_u = r2_bucket_usage(acct_e, ak_e, sk_e, bkt_e)
            if live_u.get("ok"):
                cost_tracker.save_r2_snapshot(live_u)
        summary = cost_tracker.build_cost_summary(
            gpu_hourly_rate=g_rate,
            r2_budget_usd=float(r2_bgt or 0.0),
            pod_storage_usd_month=float(pod_st or 0.0),
            live_r2_usage=live_u,
        )
        return cost_tracker.render_cost_strip_html(summary), cost_tracker.render_cost_dashboard_html(summary)

    def _reset_cost_ui(g_rate, r2_bgt, pod_st):
        cost_tracker.reset_ledger()
        summary = cost_tracker.build_cost_summary(
            gpu_hourly_rate=g_rate,
            r2_budget_usd=float(r2_bgt or 0.0),
            pod_storage_usd_month=float(pod_st or 0.0),
        )
        return cost_tracker.render_cost_strip_html(summary), cost_tracker.render_cost_dashboard_html(summary)

    _cost_inputs = [gpu_rate_ctrl, r2_budget_ctrl, pod_storage_ctrl, r2_account_id, r2_access_key, r2_secret_key, r2_bucket]
    cost_refresh_btn.click(
        lambda g, b, p, a, ak, sk, bk: _refresh_cost_ui(g, b, p, a, ak, sk, bk, probe_r2=True),
        _cost_inputs,
        [cost_strip_html, cost_dash_html],
        queue=False,
    )
    cost_reset_btn.click(_reset_cost_ui, [gpu_rate_ctrl, r2_budget_ctrl, pod_storage_ctrl], [cost_strip_html, cost_dash_html], queue=False)
    for _cc in (gpu_rate_ctrl, r2_budget_ctrl, pod_storage_ctrl):
        _cc.change(
            lambda g, b, p, a, ak, sk, bk: _refresh_cost_ui(g, b, p, a, ak, sk, bk, probe_r2=False),
            _cost_inputs,
            [cost_strip_html, cost_dash_html],
            queue=False,
        )
    if demo is not None:
        demo.load(
            lambda g, b, p, a, ak, sk, bk: _refresh_cost_ui(g, b, p, a, ak, sk, bk, probe_r2=False),
            _cost_inputs,
            [cost_strip_html, cost_dash_html],
            queue=False,
        )

    autopilot_ev = autopilot_btn.click(run_autopilot, autopilot_inputs, autopilot_outputs)
    autopilot_ev.then(
        lambda g, b, p, a, ak, sk, bk: _refresh_cost_ui(g, b, p, a, ak, sk, bk, probe_r2=False),
        _cost_inputs,
        [cost_strip_html, cost_dash_html],
        queue=False,
    )
    def _batch_reset(items, job_state, pos, selected, bsz=BATCH_SIZE, keep_for_zip=False):
        _wipe_episode_files(items, job_state, keep_outputs=bool(keep_for_zip))
        bsz_n = _clamp_batch_size(bsz)
        new_pos = int(pos or 0) + bsz_n
        total = len(selected or [])
        more = new_pos < total
        if more:
            msg = f"جاهز للدفعة {new_pos//bsz_n + 1} من {-(-total // bsz_n)}. بيحمّلها دلوقتي."
        else:
            msg = "✅ كل الدفعات خلصت." + (" الحلقات محفوظة للـ ZIP." if keep_for_zip else " الحلقات اتمسحت من البود.")
            new_pos = 0
        return ([], {}, {}, "", "", "", None, None, None, None, "", "", "", "", gr.update(interactive=False),
                gr.update(visible=True), gr.update(visible=False), gr.update(visible=False), gr.update(visible=False),
                gr.update(visible=False), msg, gr.update(interactive=False), gr.update(interactive=more is False),
                new_pos, "go" if more else "stop", "", gr.update(interactive=True))
    def request_wipe_batch(items, job_state, state, pos, selected, bsz=BATCH_SIZE, keep_for_zip=False):
        if state == "ok" or keep_for_zip:
            return _batch_reset(items, job_state, pos, selected, bsz, keep_for_zip)
        skip = [gr.skip()] * len(batch_outputs)
        skip[batch_outputs.index(wipe_confirm)] = gr.update(visible=True)
        return tuple(skip)
    def chain_download(flag, src, l1, l2, selected, mapping, anime, file_value, selected_series, pos, bsz, seas_v, d_meta):
        if flag != "go":
            yield (gr.skip(),) * 5
            return
        yield from download_source(src, l1, l2, selected, mapping, anime, file_value, selected_series, pos, bsz, seas_v, d_meta)
    chain_inputs = [batch_go, source, link_1080, link_720, picks, file_map, series, local_file, series_picker, batch_pos, batch_size_ctrl, season_input, detected_meta]
    chain_outputs = [manifest, choices, next_button, status, download]
    again.click(request_wipe_batch, [manifest, job, upload_status, batch_pos, picks, batch_size_ctrl, keep_for_season_zip], batch_outputs).then(chain_download, chain_inputs, chain_outputs)
    again.click(lambda s: ("**ما اترفعتش أي حاجة.** الملفات المحلية هي النسخة الوحيدة. لو مسحت دلوقتي هتضيع نهائياً." if s == "none" else "**الرفع فشل أو ما خلصش.** الملفات المحلية ممكن تكون النسخة الوحيدة. لو مسحت دلوقتي هتضيع نهائياً."), [upload_status], [wipe_msg], queue=False)
    wipe_yes.click(_batch_reset, [manifest, job, batch_pos, picks, batch_size_ctrl, keep_for_season_zip], batch_outputs).then(chain_download, chain_inputs, chain_outputs)
    wipe_no.click(lambda: gr.update(visible=False), outputs=[wipe_confirm], queue=False)
    start.click(lambda: (gr.update(interactive=False), gr.update(visible=False)), outputs=[again, wipe_confirm], queue=False)
    upload_event.then(lambda: gr.update(interactive=True), outputs=[again], queue=False).then(
        lambda g, b, p, a, ak, sk, bk: _refresh_cost_ui(g, b, p, a, ak, sk, bk, probe_r2=False),
        _cost_inputs,
        [cost_strip_html, cost_dash_html],
        queue=False,
    )
    upload_event2.then(lambda: gr.update(interactive=True), outputs=[again], queue=False).then(
        lambda g, b, p, a, ak, sk, bk: _refresh_cost_ui(g, b, p, a, ak, sk, bk, probe_r2=False),
        _cost_inputs,
        [cost_strip_html, cost_dash_html],
        queue=False,
    )
if __name__ == "__main__":
    ui = build_ui()
    user, pwd = os.environ.get("UI_USER", "").strip(), os.environ.get("UI_PASS", "").strip()
    if not (user and pwd) and os.environ.get("ALLOW_NO_AUTH") != "1":
        raise SystemExit("لازم UI_USER و UI_PASS (باسورد للواجهة) عشان مفاتيحك متتشافش. شغّل الأداة بـ run.sh وهو بيعمله لوحده.")

    launch_sig = inspect.signature(ui.launch).parameters
    launch_kwargs = {
        "server_name": "0.0.0.0",
        "server_port": int(os.environ.get("PORT", "7860")),
        "share": os.environ.get("GRADIO_SHARE", "false").lower() == "true",
        "auth": (user, pwd) if (user and pwd) else None,
    }
    if "css" in launch_sig:
        launch_kwargs["css"] = IPPO_CSS + THEME_CSS + _CLEAR_FLOW_CSS + _IPPO_GRADIO_CSS
    if "head" in launch_sig:
        launch_kwargs["head"] = THEME_HEAD
    if "allowed_paths" in launch_sig:
        launch_kwargs["allowed_paths"] = [str(STORAGE_ROOT), str(RAW_CACHE_ROOT)]
    if "delete_cache" in launch_sig:
        launch_kwargs["delete_cache"] = (86400, 86400)

    from export_page import start_export_server
    try:
        export_ui = start_export_server(auth=launch_kwargs["auth"])
    except Exception as exc:
        print("Export page did not start: " + str(exc), flush=True)
    ui.queue().launch(**launch_kwargs)

