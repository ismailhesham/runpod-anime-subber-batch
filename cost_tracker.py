"""Persistent Cost & Budget Telemetry Dashboard for runpod-anime-subber."""

from __future__ import annotations

import html
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SESSION_START_TS = time.time()
_LEDGER_LOCK = threading.Lock()
_GPU_CACHE: Optional[Tuple[str, float]] = None

R2_FREE_GB = 10.0
R2_USD_PER_GB_MONTH = 0.015

# Default RunPod hourly reference prices (USD/hr)
GPU_RATE_HINTS: List[Tuple[str, float]] = [
    ("RTX 4090", 0.34),
    ("RTX 3090", 0.22),
    ("RTX 4080", 0.28),
    ("L40S", 0.79),
    ("L40", 0.69),
    ("L4", 0.39),
    ("A40", 0.39),
    ("A100", 1.19),
    ("H100", 1.99),
    ("RTX A6000", 0.49),
    ("RTX A5000", 0.27),
    ("RTX A4000", 0.20),
    ("T4", 0.16),
]


def _ledger_path() -> Path:
    env_p = os.environ.get("RUNPOD_COST_FILE", "").strip()
    if env_p:
        return Path(env_p)
    ws = Path("/workspace")
    if ws.is_dir():
        return ws / "cost_ledger.json"
    return Path(__file__).resolve().parent / "cost_ledger.json"


def detect_gpu_and_rate() -> Tuple[str, float]:
    """Detect GPU model via nvidia-smi and match RunPod default hourly rate."""
    global _GPU_CACHE
    if _GPU_CACHE is not None:
        return _GPU_CACHE
    gpu_name = "Local / Unknown GPU"
    rate = 0.34
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            stderr=subprocess.DEVNULL,
            timeout=3,
            text=True,
        ).strip()
        if out:
            gpu_name = out.splitlines()[0].strip()
            low = gpu_name.lower()
            for pat, r_val in GPU_RATE_HINTS:
                if pat.lower() in low:
                    rate = r_val
                    break
    except Exception:
        pass
    _GPU_CACHE = (gpu_name, rate)
    return _GPU_CACHE


def _empty_ledger() -> Dict[str, Any]:
    return {
        "runs": [],
        "r2_snapshot": None,
        "ai_tokens_in": 0,
        "ai_tokens_out": 0,
        "ai_cost_usd": 0.0,
    }


def load_ledger() -> Dict[str, Any]:
    p = _ledger_path()
    with _LEDGER_LOCK:
        if not p.is_file():
            return _empty_ledger()
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                base = _empty_ledger()
                base.update(data)
                if not isinstance(base.get("runs"), list):
                    base["runs"] = []
                return base
        except Exception:
            pass
        return _empty_ledger()


def _save_ledger(data: Dict[str, Any]) -> None:
    p = _ledger_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def reset_ledger() -> Dict[str, Any]:
    data = _empty_ledger()
    with _LEDGER_LOCK:
        _save_ledger(data)
    return data


def record_batch_run(
    series: str,
    episodes_count: int,
    elapsed_sec: float,
    gpu_hourly_rate: float,
    output_bytes: int = 0,
    ai_mode: str = "manual",
    ai_cost_usd: float = 0.0,
    kind: str = "process",
    r2_uploaded_bytes: int = 0,
) -> Dict[str, Any]:
    """Append a completed processing or upload batch entry to cost_ledger.json."""
    ep_n = max(0, int(episodes_count))
    sec = max(0.0, float(elapsed_sec))
    rate = max(0.0, float(gpu_hourly_rate))
    gpu_cost = (sec / 3600.0) * rate
    entry = {
        "ts": time.strftime("%Y-%m-%d %H:%M"),
        "kind": kind,
        "series": (series or "Anime").strip()[:60],
        "episodes": ep_n,
        "elapsed_sec": round(sec, 1),
        "gpu_rate": round(rate, 4),
        "gpu_cost_usd": round(gpu_cost, 5),
        "ai_mode": ai_mode,
        "ai_cost_usd": round(max(0.0, float(ai_cost_usd)), 5),
        "output_bytes": max(0, int(output_bytes)),
        "r2_uploaded_bytes": max(0, int(r2_uploaded_bytes)),
    }
    with _LEDGER_LOCK:
        data = _empty_ledger()
        p = _ledger_path()
        if p.is_file():
            try:
                loaded = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data.update(loaded)
                    if not isinstance(data.get("runs"), list):
                        data["runs"] = []
            except Exception:
                pass
        data["runs"].append(entry)
        data["runs"] = data["runs"][-120:]
        data["ai_cost_usd"] = round(float(data.get("ai_cost_usd", 0.0) or 0.0) + entry["ai_cost_usd"], 5)
        _save_ledger(data)
    return entry


def save_r2_snapshot(usage: Dict[str, Any]) -> None:
    if not isinstance(usage, dict) or not usage.get("ok"):
        return
    snap = {
        "ts": time.strftime("%Y-%m-%d %H:%M"),
        "total_bytes": int(usage.get("total_bytes", 0)),
        "object_count": int(usage.get("object_count", 0)),
        "by_series": dict(usage.get("by_series") or {}),
    }
    with _LEDGER_LOCK:
        p = _ledger_path()
        data = _empty_ledger()
        if p.is_file():
            try:
                loaded = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data.update(loaded)
            except Exception:
                pass
        data["r2_snapshot"] = snap
        _save_ledger(data)


def compute_r2_metrics(total_bytes: int, monthly_budget_usd: float = 10.0) -> Dict[str, Any]:
    used_gb = max(0.0, float(total_bytes) / (1024.0 ** 3))
    billable_gb = max(0.0, used_gb - R2_FREE_GB)
    monthly_cost = billable_gb * R2_USD_PER_GB_MONTH
    budget = max(0.0, float(monthly_budget_usd))
    max_budget_gb = R2_FREE_GB + (budget / R2_USD_PER_GB_MONTH)
    remaining_gb = max(0.0, max_budget_gb - used_gb)
    free_pct = min(100.0, (used_gb / R2_FREE_GB) * 100.0)
    return {
        "used_gb": used_gb,
        "billable_gb": billable_gb,
        "monthly_cost_usd": monthly_cost,
        "budget_usd": budget,
        "max_budget_gb": max_budget_gb,
        "remaining_gb": remaining_gb,
        "free_pct": free_pct,
    }


def _fmt_duration(sec: float) -> str:
    s = max(0, int(sec))
    h, rem = divmod(s, 3600)
    m, ss = divmod(rem, 60)
    if h > 0:
        return f"{h}س {m}د"
    if m > 0:
        return f"{m}د {ss}ث"
    return f"{ss}ث"


def _fmt_size(n_bytes: int) -> str:
    gb = n_bytes / (1024.0 ** 3)
    if gb >= 1.0:
        return f"{gb:.2f} GB"
    mb = n_bytes / (1024.0 ** 2)
    return f"{mb:.1f} MB"


def build_cost_summary(
    gpu_hourly_rate: Optional[float] = None,
    r2_budget_usd: float = 10.0,
    pod_storage_usd_month: float = 0.0,
    live_r2_usage: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    gpu_name, detected_rate = detect_gpu_and_rate()
    rate = float(gpu_hourly_rate) if (gpu_hourly_rate is not None and float(gpu_hourly_rate) >= 0) else detected_rate
    uptime_sec = max(0.0, time.time() - SESSION_START_TS)
    session_gpu_cost = (uptime_sec / 3600.0) * rate

    ledger = load_ledger()
    runs: List[Dict[str, Any]] = list(ledger.get("runs") or [])

    proc_runs = [r for r in runs if r.get("kind") == "process"]
    total_eps = sum(int(r.get("episodes", 0) or 0) for r in proc_runs)
    total_proc_sec = sum(float(r.get("elapsed_sec", 0.0) or 0.0) for r in proc_runs)
    total_gpu_recorded = sum(float(r.get("gpu_cost_usd", 0.0) or 0.0) for r in runs)
    total_ai_cost = sum(float(r.get("ai_cost_usd", 0.0) or 0.0) for r in runs)
    total_burned_bytes = sum(int(r.get("output_bytes", 0) or 0) for r in proc_runs)

    # Prefer live R2 bucket check, then saved snapshot, then tracked uploads fallback
    r2_err = ""
    snap = ledger.get("r2_snapshot")
    if isinstance(live_r2_usage, dict):
        if live_r2_usage.get("ok"):
            r2_bytes = int(live_r2_usage.get("total_bytes", 0))
            r2_objs = int(live_r2_usage.get("object_count", 0))
            r2_by_series = dict(live_r2_usage.get("by_series") or {})
            r2_source = "حي الآن من Bucket"
            r2_ts = time.strftime("%H:%M")
        else:
            r2_err = str(live_r2_usage.get("error") or "")
            if isinstance(snap, dict):
                r2_bytes = int(snap.get("total_bytes", 0))
                r2_objs = int(snap.get("object_count", 0))
                r2_by_series = dict(snap.get("by_series") or {})
                r2_source = f"آخر فحص ({snap.get('ts', '')})"
                r2_ts = snap.get("ts", "")
            else:
                r2_bytes = sum(int(r.get("r2_uploaded_bytes", 0) or 0) for r in runs)
                r2_objs = 0
                r2_by_series = {}
                r2_source = "مسجل محلياً"
                r2_ts = ""
    elif isinstance(snap, dict):
        r2_bytes = int(snap.get("total_bytes", 0))
        r2_objs = int(snap.get("object_count", 0))
        r2_by_series = dict(snap.get("by_series") or {})
        r2_source = f"آخر فحص ({snap.get('ts', '')})"
        r2_ts = snap.get("ts", "")
    else:
        r2_bytes = sum(int(r.get("r2_uploaded_bytes", 0) or 0) for r in runs)
        r2_objs = 0
        r2_by_series = {}
        r2_source = "تقديري من السجل"
        r2_ts = ""

    r2_m = compute_r2_metrics(r2_bytes, r2_budget_usd)
    avg_cost_per_ep = (total_gpu_recorded + total_ai_cost) / total_eps if total_eps > 0 else 0.0
    avg_sec_per_ep = total_proc_sec / total_eps if total_eps > 0 else 0.0
    monthly_fixed_est = r2_m["monthly_cost_usd"] + max(0.0, float(pod_storage_usd_month))

    return {
        "gpu_name": gpu_name,
        "gpu_rate": rate,
        "uptime_sec": uptime_sec,
        "session_gpu_cost": session_gpu_cost,
        "total_eps": total_eps,
        "total_proc_sec": total_proc_sec,
        "total_gpu_recorded": total_gpu_recorded,
        "total_ai_cost": total_ai_cost,
        "total_burned_bytes": total_burned_bytes,
        "avg_cost_per_ep": avg_cost_per_ep,
        "avg_sec_per_ep": avg_sec_per_ep,
        "r2_bytes": r2_bytes,
        "r2_objs": r2_objs,
        "r2_by_series": r2_by_series,
        "r2_source": r2_source,
        "r2_err": r2_err,
        "r2_m": r2_m,
        "pod_storage_usd_month": max(0.0, float(pod_storage_usd_month)),
        "monthly_fixed_est": monthly_fixed_est,
        "recent_runs": list(reversed(runs[-10:])),
    }


def render_cost_strip_html(summary: Dict[str, Any]) -> str:
    """Compact 1-line cost ticker always visible at top of the tool."""
    gpu_name = html.escape(str(summary["gpu_name"]))
    rate = summary["gpu_rate"]
    live_cost = summary["session_gpu_cost"]
    up_txt = _fmt_duration(summary["uptime_sec"])
    r2_m = summary["r2_m"]
    ep_cost = summary["avg_cost_per_ep"]
    warn = " · ⚠️ البود شغال فوق ساعتين!" if summary["uptime_sec"] > 7200 else ""
    return (
        "<div style='direction:rtl;display:flex;flex-wrap:wrap;gap:10px;align-items:center;"
        "justify-content:space-between;background:linear-gradient(90deg,#111625,#171c2e);"
        "border:1px solid rgba(245,184,46,0.28);border-radius:12px;padding:9px 14px;"
        "font-size:12.5px;color:#e5e7eb;margin-bottom:8px;'>"
        f"<span>🖥️ <b>{gpu_name}</b> (<span style='color:#fbbf24'>${rate:.2f}/س</span>) · ⏱️ {up_txt} = <b style='color:#34d399'>${live_cost:.3f}</b>{warn}</span>"
        f"<span>🎬 متوسط الحلقة: <b style='color:#38bdf8'>${ep_cost:.4f}</b> ({summary['total_eps']} حلقة)</span>"
        f"<span>☁️ R2: <b style='color:#f5b82e'>{r2_m['used_gb']:.2f} GB</b> (<b style='color:#34d399'>${r2_m['monthly_cost_usd']:.2f}/شهر</b>)</span>"
        "</div>"
    )


def render_cost_dashboard_html(summary: Dict[str, Any]) -> str:
    """Full RTL Cost Dashboard HTML matching the dark-gold Animerza theme."""
    gpu_name = html.escape(str(summary["gpu_name"]))
    r2_m = summary["r2_m"]
    free_pct = r2_m["free_pct"]
    bar_color = "#34d399" if free_pct < 85 else ("#f5b82e" if free_pct < 100 else "#fb7185")

    top_folders = sorted(
        (summary.get("r2_by_series") or {}).items(),
        key=lambda kv: kv[1],
        reverse=True,
    )[:6]
    folders_html = ""
    if top_folders:
        rows = "".join(
            f"<div style='display:flex;justify-content:space-between;padding:4px 0;border-bottom:1px solid rgba(255,255,255,0.06);font-size:12px;'>"
            f"<span style='color:#cbd5e1'>{html.escape(str(k))}</span>"
            f"<span style='color:#38bdf8;font-weight:700'>{_fmt_size(int(v))}</span>"
            f"</div>"
            for k, v in top_folders
        )
        folders_html = f"<div style='margin-top:8px'>{rows}</div>"
    elif summary.get("r2_err"):
        folders_html = f"<div style='margin-top:6px;color:#fbbf24;font-size:11.5px'>⚠️ R2: {html.escape(str(summary['r2_err'])[:120])}</div>"
    else:
        folders_html = "<div style='margin-top:6px;color:#94a3b8;font-size:11.5px'>اضغط «تحديث وفحص R2» لجلب تفاصيل المجلدات من Cloudflare R2.</div>"

    recent_rows = ""
    for r in summary.get("recent_runs") or []:
        kind_lbl = "🎬 حرق" if r.get("kind") == "process" else "☁️ رفع"
        eps = int(r.get("episodes", 0) or 0)
        tot_run_cost = float(r.get("gpu_cost_usd", 0.0) or 0.0) + float(r.get("ai_cost_usd", 0.0) or 0.0)
        per_ep = (tot_run_cost / eps) if eps > 0 else 0.0
        sz = int(r.get("output_bytes", 0) or r.get("r2_uploaded_bytes", 0) or 0)
        recent_rows += (
            "<tr style='border-bottom:1px solid rgba(255,255,255,0.06)'>"
            f"<td style='padding:6px 8px;color:#94a3b8'>{html.escape(str(r.get('ts', '')))}</td>"
            f"<td style='padding:6px 8px'>{kind_lbl}</td>"
            f"<td style='padding:6px 8px;font-weight:700;color:#f8fafc'>{html.escape(str(r.get('series', '')))}</td>"
            f"<td style='padding:6px 8px;text-align:center'>{eps}</td>"
            f"<td style='padding:6px 8px'>{_fmt_duration(float(r.get('elapsed_sec', 0)))}</td>"
            f"<td style='padding:6px 8px;color:#34d399;font-weight:700'>${tot_run_cost:.4f}</td>"
            f"<td style='padding:6px 8px;color:#38bdf8'>${per_ep:.4f}</td>"
            f"<td style='padding:6px 8px;color:#cbd5e1'>{_fmt_size(sz) if sz > 0 else '—'}</td>"
            "</tr>"
        )
    if not recent_rows:
        recent_rows = "<tr><td colspan='8' style='padding:12px;text-align:center;color:#94a3b8'>لسه مفيش دفعات مسجلة — أول ما تشغل دفعة أو رفع هتتحسب التكلفة هنا تلقائياً.</td></tr>"

    card_css = (
        "background:#0d111b;border:1px solid rgba(255,255,255,0.09);border-radius:14px;"
        "padding:14px;display:flex;flex-direction:column;gap:5px;"
    )

    return f"""
    <div style='direction:rtl;font-family:inherit;color:#f1f5f9;'>
      <div style='display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;margin-bottom:14px;'>
        <div style='{card_css}'>
          <div style='font-size:12px;color:#94a3b8'>🖥️ RunPod GPU (الجلسة الحالية)</div>
          <div style='font-size:22px;font-weight:800;color:#fbbf24'>${summary['session_gpu_cost']:.4f}</div>
          <div style='font-size:12px;color:#cbd5e1'>الكرت: <b>{gpu_name}</b> (${summary['gpu_rate']:.2f}/ساعة)</div>
          <div style='font-size:11.5px;color:#94a3b8'>مدة تشغيل الواجهة: {_fmt_duration(summary['uptime_sec'])}</div>
        </div>

        <div style='{card_css}'>
          <div style='font-size:12px;color:#94a3b8'>🎬 كفاءة الحرق وتكلفة الحلقة</div>
          <div style='font-size:22px;font-weight:800;color:#38bdf8'>${summary['avg_cost_per_ep']:.4f} <span style='font-size:12px;font-weight:600;color:#94a3b8'>/ حلقة</span></div>
          <div style='font-size:12px;color:#cbd5e1'>إجمالي الحلقات: <b>{summary['total_eps']}</b> (متوسط {_fmt_duration(summary['avg_sec_per_ep'])}/حلقة)</div>
          <div style='font-size:11.5px;color:#34d399'>تكلفة الذكاء الاصطناعي: ${summary['total_ai_cost']:.4f} {'(Mirai/خارجي مجاني ✓)' if summary['total_ai_cost'] == 0 else ''}</div>
        </div>

        <div style='{card_css}'>
          <div style='font-size:12px;color:#94a3b8'>☁️ Cloudflare R2 ({html.escape(str(summary['r2_source']))})</div>
          <div style='font-size:22px;font-weight:800;color:#34d399'>${r2_m['monthly_cost_usd']:.3f} <span style='font-size:12px;font-weight:600;color:#94a3b8'>/ شهر</span></div>
          <div style='font-size:12px;color:#cbd5e1'>المستخدم: <b>{r2_m['used_gb']:.2f} GB</b> من 10 GB مجاني ({summary['r2_objs']} ملف)</div>
          <div style='height:7px;background:#1e293b;border-radius:99px;overflow:hidden;margin:3px 0'>
            <div style='width:{free_pct:.1f}%;height:100%;background:{bar_color}'></div>
          </div>
          <div style='font-size:11.5px;color:#94a3b8'>باقي من ميزانية ${r2_m['budget_usd']:.0f}: <b>{r2_m['remaining_gb']:.1f} GB</b> متاحة (السحب مجاني $0)</div>
        </div>

        <div style='{card_css}'>
          <div style='font-size:12px;color:#94a3b8'>💰 إجمالي المصروف المسجل</div>
          <div style='font-size:22px;font-weight:800;color:#f8fafc'>${(summary['total_gpu_recorded'] + summary['total_ai_cost']):.4f}</div>
          <div style='font-size:12px;color:#cbd5e1'>تشغيل GPU مسجّل: <b>${summary['total_gpu_recorded']:.4f}</b></div>
          <div style='font-size:11.5px;color:#94a3b8'>ثابت شهري (R2 + تخزين البود): <b>${summary['monthly_fixed_est']:.2f}/شهر</b></div>
        </div>
      </div>

      <div style='display:grid;grid-template-columns:1fr 2fr;gap:12px;'>
        <div style='{card_css}'>
          <div style='font-size:13px;font-weight:700;color:#f5b82e'>📦 أكبر الأنميات مساحة في R2</div>
          {folders_html}
        </div>

        <div style='{card_css};overflow-x:auto;'>
          <div style='font-size:13px;font-weight:700;color:#f5b82e;margin-bottom:4px'>📜 سجل آخر الدفعات والعمليات</div>
          <table style='width:100%;border-collapse:collapse;font-size:12px;text-align:right'>
            <thead>
              <tr style='color:#94a3b8;border-bottom:1px solid rgba(255,255,255,0.12)'>
                <th style='padding:5px 8px'>الوقت</th>
                <th style='padding:5px 8px'>النوع</th>
                <th style='padding:5px 8px'>الأنمي</th>
                <th style='padding:5px 8px;text-align:center'>حلقات</th>
                <th style='padding:5px 8px'>المدة</th>
                <th style='padding:5px 8px'>التكلفة</th>
                <th style='padding:5px 8px'>للحلقة</th>
                <th style='padding:5px 8px'>الحجم</th>
              </tr>
            </thead>
            <tbody>{recent_rows}</tbody>
          </table>
        </div>
      </div>
    </div>
    """
