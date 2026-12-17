#!/usr/bin/env python3
"""Shared UI helpers for standalone `single_ui.py` and `batch_ui.py` (DRY secrets, mirrors, WP & Gradio launch)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import gradio as gr
import wp_publisher


def apply_runtime_keys(
    wp_url: str = "",
    wp_key: str = "",
    mp4_key: str = "",
    sw_key: str = "",
    px_key: str = "",
    tg_token: str = "",
    tg_chat_id: str = "",
    gemini_key: str = "",
    deepseek_key: str = "",
    r2_acct: str = "",
    r2_ak: str = "",
    r2_sk: str = "",
    r2_bkt: str = "",
    r2_pub: str = "",
) -> None:
    """Persist provided keys in memory & /workspace/subber_secrets.json via app._persist_secrets."""
    import app as subber_app

    mapping = {
        "WP_SITE_URL": wp_url,
        "WP_INGEST_KEY": wp_key,
        "MP4UPLOAD_API_KEY": mp4_key,
        "STREAMWISH_API_KEY": sw_key,
        "PIXELDRAIN_API_KEY": px_key,
        "TELEGRAM_BOT_TOKEN": tg_token,
        "TELEGRAM_CHAT_ID": tg_chat_id,
        "GEMINI_API_KEY": gemini_key,
        "DEEPSEEK_API_KEY": deepseek_key,
        "R2_ACCOUNT_ID": r2_acct,
        "R2_ACCESS_KEY_ID": r2_ak,
        "R2_SECRET_ACCESS_KEY": r2_sk,
        "R2_BUCKET": r2_bkt,
        "R2_PUBLIC_URL": r2_pub,
    }
    clean = {k: str(v or "").strip() for k, v in mapping.items() if str(v or "").strip()}
    if clean:
        subber_app._persist_secrets(clean)


def build_common_connections(include_ai: bool = True) -> Dict[str, gr.components.Component]:
    """Build clean WP + Mirrors (+ optional Gemini/DeepSeek) accordion components."""
    wp_u, wp_k = wp_publisher.resolve_wp_credentials()
    out: Dict[str, gr.components.Component] = {}

    if include_ai:
        with gr.Accordion("🤖 مفاتيح الترجمة الذكية (لو مش موجودة على ميراي)", open=False):
            out["provider"] = gr.Radio(
                [("Gemini (الأول — يدعم عدة مفاتيح مفصولة بفاصلة)", "gemini"), ("DeepSeek (احتياطي رخيص)", "deepseek")],
                value="gemini" if os.environ.get("GEMINI_API_KEY") or not os.environ.get("DEEPSEEK_API_KEY") else "deepseek",
                label="المزود الأساسي للترجمة",
            )
            with gr.Row():
                out["gemini_key"] = gr.Textbox(value=os.environ.get("GEMINI_API_KEY", ""), type="password", label="Gemini API Key(s) — افصل بفاصلة لعدة مفاتيح")
                out["deepseek_key"] = gr.Textbox(value=os.environ.get("DEEPSEEK_API_KEY", ""), type="password", label="DeepSeek API Key")

    with gr.Accordion("☁️ سيرفرات الرفع + الربط المباشر مع ووردبريس", open=False):
        with gr.Row():
            out["wp_url"] = gr.Textbox(value=wp_u, label="🌐 رابط موقع ووردبريس (WP_SITE_URL)", placeholder="https://animerza.com")
            out["wp_key"] = gr.Textbox(value=wp_k, type="password", label="🔑 مفتاح النشر (WP_INGEST_KEY)")
        with gr.Row():
            out["mp4_key"] = gr.Textbox(value=os.environ.get("MP4UPLOAD_API_KEY", ""), type="password", label="Mp4upload API Key")
            out["sw_key"] = gr.Textbox(value=os.environ.get("STREAMWISH_API_KEY", ""), type="password", label="Streamwish API Key")
            out["px_key"] = gr.Textbox(value=os.environ.get("PIXELDRAIN_API_KEY", ""), type="password", label="Pixeldrain API Key")
        with gr.Row():
            out["enable_r2"] = gr.Checkbox(value=False, label="☁️ تفعيل الرفع على Cloudflare R2 (المشغل الخاص — اختياري)")
            out["cleanup"] = gr.Checkbox(value=False, label="🧹 مسح الملفات المؤقتة بعد الرفع والنشر")
        with gr.Row():
            out["r2_acct"] = gr.Textbox(value=os.environ.get("R2_ACCOUNT_ID", ""), type="password", label="R2 Account ID")
            out["r2_ak"] = gr.Textbox(value=os.environ.get("R2_ACCESS_KEY_ID", ""), type="password", label="R2 Access Key")
            out["r2_sk"] = gr.Textbox(value=os.environ.get("R2_SECRET_ACCESS_KEY", ""), type="password", label="R2 Secret Key")
            out["r2_bkt"] = gr.Textbox(value=os.environ.get("R2_BUCKET", ""), label="R2 Bucket")
            out["r2_pub"] = gr.Textbox(value=os.environ.get("R2_PUBLIC_URL", ""), label="R2 Public URL")

    return out


def pull_vault_cli_on_boot() -> None:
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


def launch_gradio_app(demo: gr.Blocks, default_port: int = 7860) -> None:
    pull_vault_cli_on_boot()
    user = os.environ.get("UI_USER", "").strip()
    pwd = os.environ.get("UI_PASS", "").strip()
    auth: Optional[Tuple[str, str]] = (user, pwd) if (user and pwd) else None
    demo.queue().launch(
        server_name="0.0.0.0",
        server_port=int(os.environ.get("PORT", str(default_port))),
        share=os.environ.get("GRADIO_SHARE", "false").lower() == "true",
        auth=auth,
    )
