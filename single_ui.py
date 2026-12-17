#!/usr/bin/env python3
"""Animerza Single-Episode App (أداة الحلقات المفردة فقط):
- مصدر الحلقة: بحث Nyaa (إنجليزي فقط بدون RAW + مطابقة الموسم)، أو رابط ماجنت/تورنت، أو رفع ملف حلقة
- الترجمة: ميراي أولاً ← ثم Gemini (مفاتيح متعددة) ← DeepSeek بالستايل المطور
- الجودة: NVENC CQ 18 + High profile + Lanczos + جودات إضافية 720p/480p + نشر مباشر لووردبريس
"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import Any, List, Tuple

import gradio as gr
import auto_queue
import media_ops
import ui_shared


def _run_single_ui(
    src_mode: str,
    anime_title: str,
    season_num: int,
    episode_num: int,
    nyaa_query: str,
    torrent_link: str,
    local_video: str,
    cq_val: int,
    extra_720: bool,
    extra_480: bool,
    provider: str,
    gemini_key: str,
    deepseek_key: str,
    wp_url: str,
    wp_key: str,
    mp4_key: str,
    sw_key: str,
    px_key: str,
    enable_r2: bool,
    cleanup_after: bool,
    r2_acct: str,
    r2_ak: str,
    r2_sk: str,
    r2_bkt: str,
    r2_pub: str,
):
    logs: List[str] = []

    def log(msg: str) -> None:
        logs.append(str(msg))

    title_s = (anime_title or "").strip()
    if not title_s:
        yield "❌ اكتب اسم الأنمي أولاً.", "", []
        return

    ui_shared.apply_runtime_keys(
        wp_url=wp_url, wp_key=wp_key, mp4_key=mp4_key, sw_key=sw_key, px_key=px_key,
        gemini_key=gemini_key, deepseek_key=deepseek_key,
        r2_acct=r2_acct, r2_ak=r2_ak, r2_sk=r2_sk, r2_bkt=r2_bkt, r2_pub=r2_pub,
    )

    quals: List[int] = []
    if extra_720:
        quals.append(720)
    if extra_480:
        quals.append(480)

    cdir = Path(os.environ.get("RUNPOD_RAW_ROOT", "/workspace/raw_cache")) / "_single_ui" / re.sub(r"[^A-Za-z0-9._-]+", "_", title_s)
    cdir.mkdir(parents=True, exist_ok=True)

    log(f"🎬 بدء أداة الحلقات المفردة: {title_s} (الموسم {int(season_num)} · الحلقة {int(episode_num)})...")
    yield "\n".join(logs), "", []

    vids: List[Path] = []
    if "Nyaa" in src_mode:
        q_eff = (nyaa_query or "").strip() or title_s
        cands = auto_queue.fetch_nyaa_candidates({"title": title_s, "season": int(season_num), "rss_query": q_eff, "quality": "1080p"})
        picked = [c for c in cands if int(c["episode"]) == int(episode_num)]
        if not picked and cands:
            picked = [cands[-1]]
        if not picked:
            yield "\n".join(logs + [f"🚫 لم يُعثر على حلقة إنجليزي غير-RAW لـ {title_s} S{int(season_num)} EP{int(episode_num)} في Nyaa."]), "", []
            return
        log(f"🔎 تم اختيار إصدار Nyaa: {picked[0]['title']}")
        yield "\n".join(logs), "", []
        vids = media_ops.download_season_batch(picked[0]["download_source"], None, str(cdir), log_cb=log)
    elif "تورنت" in src_mode:
        lnk = (torrent_link or "").strip()
        if not lnk:
            yield "❌ ضع رابط الماجنت أو التورنت أولاً.", "", []
            return
        vids = media_ops.download_season_batch(lnk, None, str(cdir), log_cb=log)
    else:
        if not local_video or not os.path.isfile(local_video):
            yield "❌ ارفع ملف الحلقة أولاً.", "", []
            return
        dst = cdir / Path(local_video).name
        if str(Path(local_video).resolve()) != str(dst.resolve()):
            shutil.copy2(local_video, dst)
        vids = [dst]

    if not vids:
        yield "\n".join(logs + ["❌ لم يتم تحميل أي ملف فيديو للحلقة."]), "", []
        return

    try:
        res = auto_queue._process_video_files(
            vids=vids[:1],
            anime_title=title_s,
            season_number=max(1, int(season_num)),
            status_slug="airing",
            extra_qualities=tuple(quals),
            anilist_id="",
            poster_url="",
            log_cb=log,
            cleanup_after=bool(cleanup_after),
            allow_r2=bool(enable_r2),
            mirai_only=False,
            cq=int(cq_val or 18),
            preset="p6",
            provider_override=provider,
            api_key_override=(deepseek_key if provider == "deepseek" else gemini_key),
        )
        log("✅ تمت المعالجة والرفع والنشر بنجاح!")
        yield "\n".join(logs), str(res.get("bulk_text") or ""), list(res.get("files") or [])
    except Exception as exc:
        log(f"❌ تعذر الإكمال: {exc}")
        yield "\n".join(logs), "", []
    finally:
        if cleanup_after:
            shutil.rmtree(cdir, ignore_errors=True)


def build_single_ui() -> gr.Blocks:
    with gr.Blocks(title="Animerza Single Episode Subber", theme=gr.themes.Soft()) as demo:
        gr.Markdown("# 🎬 أداة الحلقات المفردة — Animerza Single\n**مخصصة للحلقات الأسبوعية فقط:** ميراي أولاً ← ثم ترجمة AI ذكية (من غير RAW) ← حرق جودة CQ 18 ← نشر على موقعك وتليجرام.")
        with gr.Row():
            anime_title = gr.Textbox(label="📺 اسم الأنمي (كما يظهر في موقعك)", placeholder="Black Clover 2nd Season", scale=3)
            season_num = gr.Number(value=1, precision=0, minimum=1, label="الموسم", scale=1)
            episode_num = gr.Number(value=1, precision=0, minimum=1, label="رقم الحلقة", scale=1)
        src_mode = gr.Radio(
            ["بحث Nyaa تلقائي (إنجليزي فقط بدون RAW)", "رابط ماجنت / تورنت مباشر", "رفع ملف فيديو من الجهاز/البود"],
            value="بحث Nyaa تلقائي (إنجليزي فقط بدون RAW)",
            label="مصدر الحلقة",
        )
        with gr.Row():
            nyaa_query = gr.Textbox(label="🔍 كلمة بحث Nyaa (اختياري — يتوافق مع S2/2nd Season تلقائياً)", placeholder="Black Clover 2nd Season")
            torrent_link = gr.Textbox(label="🧲 رابط ماجنت / تورنت (لو اخترت رابط مباشر)", placeholder="magnet:?xt=...")
            local_video = gr.File(label="📁 ملف فيديو الحلقة (لو اخترت رفع ملف)", type="filepath")
        with gr.Row():
            cq_val = gr.Dropdown([("💎 فائقة حادة (CQ 18 - موصى به)", 18), ("🔥 قريبة من الخام (CQ 16)", 16), ("⚖️ متوازن (CQ 20)", 20)], value=18, label="🎯 جودة الفيديو (CQ)")
            extra_720 = gr.Checkbox(value=True, label="🎞️ إخراج 720p")
            extra_480 = gr.Checkbox(value=True, label="📱 إخراج 480p")

        conn = ui_shared.build_common_connections(include_ai=True)
        run_btn = gr.Button("🚀 ترجمة وحرق ونشر الحلقة المفردة الآن", variant="primary")
        logs_out = gr.Textbox(label="📋 سجل التنفيذ الفوري", lines=10, interactive=False)
        bulk_out = gr.Textbox(label="🔗 روابط المشاهدة والتحميل الناتجة", lines=5)
        files_out = gr.Files(label="📁 الفيديوهات المحروقة")

        run_btn.click(
            _run_single_ui,
            inputs=[
                src_mode, anime_title, season_num, episode_num, nyaa_query, torrent_link, local_video,
                cq_val, extra_720, extra_480,
                conn["provider"], conn["gemini_key"], conn["deepseek_key"],
                conn["wp_url"], conn["wp_key"], conn["mp4_key"], conn["sw_key"], conn["px_key"],
                conn["enable_r2"], conn["cleanup"],
                conn["r2_acct"], conn["r2_ak"], conn["r2_sk"], conn["r2_bkt"], conn["r2_pub"],
            ],
            outputs=[logs_out, bulk_out, files_out],
        )
    return demo


if __name__ == "__main__":
    ui_shared.launch_gradio_app(build_single_ui(), default_port=7861)
