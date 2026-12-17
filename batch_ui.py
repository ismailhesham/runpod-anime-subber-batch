#!/usr/bin/env python3
"""Animerza Batch-Seasons App (أداة المواسم المجمّعة فقط):
- مصدر الموسم: رابط ماجنت/تورنت موسم كامل (بدون تخمين بحث Nyaa)
- الترجمة: ميراي فقط ($0 API) افتراضياً — يتخطى الحلقات غير المتاحة على ميراي بدل صرف رصيد API
- الجودة: NVENC CQ 18 + High profile + Lanczos + جودات إضافية + نشر مباشر لووردبريس
"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import List

import gradio as gr
import auto_queue
import media_ops
import ui_shared
import wp_publisher


def _run_batch_ui(
    anime_title: str,
    season_num: int,
    torrent_link: str,
    batch_limit: int,
    mirai_only: bool,
    cq_val: int,
    extra_720: bool,
    extra_480: bool,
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
    src = (torrent_link or "").strip()
    if not title_s or not src:
        yield "❌ اكتب اسم الأنمي ورابط التورنت/الماجنت للموسم أولاً.", "", []
        return

    ui_shared.apply_runtime_keys(
        wp_url=wp_url, wp_key=wp_key, mp4_key=mp4_key, sw_key=sw_key, px_key=px_key,
        r2_acct=r2_acct, r2_ak=r2_ak, r2_sk=r2_sk, r2_bkt=r2_bkt, r2_pub=r2_pub,
    )

    quals: List[int] = []
    if extra_720:
        quals.append(720)
    if extra_480:
        quals.append(480)

    cdir = Path(os.environ.get("RUNPOD_RAW_ROOT", "/workspace/raw_cache")) / "_batch_ui" / re.sub(r"[^A-Za-z0-9._-]+", "_", title_s)
    cdir.mkdir(parents=True, exist_ok=True)

    log(f"📦 بدء أداة المواسم المجمّعة: {title_s} (الموسم {int(season_num)} · حد الدفعة {int(batch_limit)} حلقة · وضع {'ميراي فقط $0 API' if mirai_only else 'ميراي + بديل'})...")
    yield "\n".join(logs), "", []

    try:
        published_set = set()
        if wp_url.strip() and wp_key.strip():
            try:
                st = wp_publisher.check_wp_status(wp_url.strip(), wp_key.strip(), anime_title=title_s, season_number=max(1, int(season_num)))
                for p_ep in st.get("published_episodes") or []:
                    published_set.add(int(p_ep))
                if published_set:
                    log(f"⏭️ تم رصد {len(published_set)} حلقة منشورة بالفعل على ووردبريس وسيتم تخطيها.")
            except Exception:
                pass

        raw_files = media_ops.list_torrent_files(src)
        t_files = [
            (int(idx), str(rel), int(sz))
            for idx, rel, sz in raw_files
            if Path(str(rel)).suffix.lower() in media_ops.VIDEO_EXTENSIONS
        ]
        t_files.sort(key=lambda t: media_ops.episode_sort_key(Path(t[1])))
        sel_indices: List[int] = []
        for idx_t, rel_t, _sz in t_files:
            ep_n = media_ops.extract_episode_number(Path(rel_t).name)
            if ep_n is not None and int(ep_n) in published_set:
                continue
            sel_indices.append(idx_t)
            if len(sel_indices) >= max(1, int(batch_limit)):
                break

        log(f"⬇️ تحميل {len(sel_indices) or len(t_files)} حلقة غير منشورة من تورنت الموسم...")
        yield "\n".join(logs), "", []

        vids = media_ops.download_season_batch(src, None, str(cdir), select_files=sel_indices or None, log_cb=log)
        res = auto_queue._process_video_files(
            vids=vids,
            anime_title=title_s,
            season_number=max(1, int(season_num)),
            status_slug="completed",
            extra_qualities=tuple(quals),
            anilist_id="",
            poster_url="",
            log_cb=log,
            cleanup_after=bool(cleanup_after),
            allow_r2=bool(enable_r2),
            mirai_only=bool(mirai_only),
            cq=int(cq_val or 18),
            preset="p6",
        )
        log(f"✅ انتهت دفعة {title_s} بنجاح ({res.get('episodes_done', 0)} حلقة)!")
        yield "\n".join(logs), str(res.get("bulk_text") or ""), list(res.get("files") or [])
    except Exception as exc:
        log(f"❌ تعذر إتمام الدفعة: {exc}")
        yield "\n".join(logs), "", []
    finally:
        if cleanup_after:
            shutil.rmtree(cdir, ignore_errors=True)


def build_batch_ui() -> gr.Blocks:
    with gr.Blocks(title="Animerza Season Batch Subber (Mirai-Only)", theme=gr.themes.Soft()) as demo:
        gr.Markdown("# 📦 أداة المواسم المجمّعة — Animerza Batch\n**مخصصة للمواسم الكاملة فقط:** تعتمد على **ميراي فقط (`$0 API`)** وتنشر الحلقات غير الموجودة في موقعك دفعة واحدة بجودة `CQ 18`.")
        with gr.Row():
            anime_title = gr.Textbox(label="📺 اسم الأنمي الرسمي", placeholder="Death Note", scale=3)
            season_num = gr.Number(value=1, precision=0, minimum=1, label="الموسم", scale=1)
            batch_limit = gr.Slider(1, 35, value=12, step=1, label="عدد الحلقات في الجلسة", scale=2)
        torrent_link = gr.Textbox(label="🧲 رابط ماجنت / تورنت الموسم الكامل (لا يبحث في Nyaa)", placeholder="magnet:?xt=urn:btih:...")
        with gr.Row():
            mirai_only = gr.Checkbox(value=True, label="🕊️ ميراي فقط ($0 API — يرفض أي حلقة غير متوفرة على ميراي)")
            cq_val = gr.Dropdown([("💎 فائقة حادة (CQ 18 - موصى به)", 18), ("🔥 قريبة من الخام (CQ 16)", 16), ("⚖️ متوازن (CQ 20)", 20)], value=18, label="🎯 جودة الفيديو (CQ)")
            extra_720 = gr.Checkbox(value=True, label="🎞️ إخراج 720p")
            extra_480 = gr.Checkbox(value=True, label="📱 إخراج 480p")

        conn = ui_shared.build_common_connections(include_ai=False)
        run_btn = gr.Button("🚀 سحب ترجمات ميراي وحرق ونشر الدفعة الآن", variant="primary")
        logs_out = gr.Textbox(label="📋 سجل تنفيذ الدفعة", lines=10, interactive=False)
        bulk_out = gr.Textbox(label="🔗 روابط المشاهدة والتحميل للدفعة", lines=6)
        files_out = gr.Files(label="📁 الفيديوهات المحروقة")

        run_btn.click(
            _run_batch_ui,
            inputs=[
                anime_title, season_num, torrent_link, batch_limit, mirai_only,
                cq_val, extra_720, extra_480,
                conn["wp_url"], conn["wp_key"], conn["mp4_key"], conn["sw_key"], conn["px_key"],
                conn["enable_r2"], conn["cleanup"],
                conn["r2_acct"], conn["r2_ak"], conn["r2_sk"], conn["r2_bkt"], conn["r2_pub"],
            ],
            outputs=[logs_out, bulk_out, files_out],
        )
    return demo


if __name__ == "__main__":
    ui_shared.launch_gradio_app(build_batch_ui(), default_port=7862)
