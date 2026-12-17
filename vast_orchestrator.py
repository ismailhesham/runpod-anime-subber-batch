#!/usr/bin/env python3
"""External Zero-Idle Vast.ai Watchdog & Auto-Launcher for Animerza.

Runs externally (e.g. GitHub Actions cron every 20 min, Windows Task Scheduler, or $0 micro VM):
1. Pulls Watchlist + Old Seasons Queue + secrets from Cloudflare Vault KV (or env).
2. Checks Nyaa RSS + WordPress `/animerza/v1/ingest-status` + pending Old Seasons queue.
3. If ZERO work is pending -> exits immediately ($0 GPU spend).
4. If work exists & no `animerza-auto` Vast instance is active -> rents the cheapest verified
   NVENC-capable Vast.ai GPU offer (`<= max_dph`), runs `auto_queue.py --once --self-stop`,
   which burns subs, uploads to Cloudflare R2/mirrors, publishes to WordPress, and destroys the GPU.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional

import auto_queue
import wp_publisher


VAST_API_BASE = "https://console.vast.ai/api/v0"
DEFAULT_REPO_URL = "https://github.com/ismailhesham/runpod-anime-subber-batch.git"
DEFAULT_DOCKER_IMAGE = "pytorch/pytorch:2.4.0-cuda12.4-cudnn9-runtime"
INSTANCE_LABEL = "animerza-auto"


def _vast_request(
    vast_api_key: str,
    endpoint: str,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 30.0,
) -> Dict[str, Any]:
    url = f"{VAST_API_BASE}/{endpoint.lstrip('/')}"
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {vast_api_key.strip()}",
        "User-Agent": "AnimerzaVastWatchdog/1.0",
    }
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            return parsed if isinstance(parsed, dict) else {"raw": parsed}
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        raise RuntimeError(f"Vast.ai HTTP {exc.code}: {body[:300] or exc.reason}") from exc


def list_instances(vast_api_key: str) -> List[Dict[str, Any]]:
    res = _vast_request(vast_api_key, "instances?owner=me", method="GET")
    inst = res.get("instances")
    return inst if isinstance(inst, list) else []


def find_active_worker_instance(instances: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    for row in instances:
        label = str(row.get("label") or "").strip()
        status = str(row.get("actual_status") or row.get("cur_state") or "").lower()
        if label == INSTANCE_LABEL and status in ("running", "loading", "creating", "starting"):
            return row
    return None


def search_cheapest_gpu_offer(
    vast_api_key: str,
    max_dph: float = 0.25,
    min_disk_gb: int = 45,
) -> Optional[Dict[str, Any]]:
    query = {
        "verified": {"eq": True},
        "rentable": {"eq": True},
        "num_gpus": {"eq": 1},
        "disk_space": {"gte": int(min_disk_gb)},
        "dph_total": {"lte": float(max_dph)},
        "cuda_max_good": {"gte": 12.0},
        "inet_down": {"gte": 200},
        "inet_up": {"gte": 100},
        "order": [["dph_total", "asc"]],
        "type": "on-demand",
        "limit": 25,
    }
    res = _vast_request(vast_api_key, "bundles/", method="POST", payload=query)
    offers = res.get("offers")
    if not isinstance(offers, list) or not offers:
        return None
    # Prefer modern NVENC cards cleanly sorted by hourly price
    preferred = [
        o for o in offers
        if any(g in str(o.get("gpu_name") or "").upper() for g in ("RTX 30", "RTX 40", "RTX A", "L4"))
    ]
    pool = preferred or offers
    pool.sort(key=lambda o: float(o.get("dph_total") or 999.0))
    return pool[0]


def build_onstart_script(
    repo_url: str = DEFAULT_REPO_URL,
    max_episodes: int = 12,
    mode: str = "both",
) -> str:
    eff_mode = (mode or "both").strip().lower()
    if eff_mode == "single":
        worker_cmd = f"python3 single_worker.py --once --max-episodes {int(max_episodes)} --self-stop"
    elif eff_mode == "batch":
        worker_cmd = f"python3 batch_worker.py --once --max-episodes {int(max_episodes)} --self-stop"
    else:
        worker_cmd = f"python3 auto_queue.py --once --max-episodes {int(max_episodes)} --self-stop --mode both"
    return (
        "#!/bin/bash\n"
        "set -e\n"
        "export PYTHONUNBUFFERED=1\n"
        "mkdir -p /workspace && cd /workspace\n"
        f"if [ ! -d /workspace/subber ]; then git clone {repo_url} /workspace/subber; fi\n"
        "cd /workspace/subber && git pull --ff-only || true\n"
        "if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v aria2c >/dev/null 2>&1; then bash setup.sh || true; fi\n"
        "pip install -q -r requirements.txt || true\n"
        "python3 vault_cli.py --pull --allow-skip || true\n"
        f"{worker_cmd}\n"
    )


def create_worker_instance(
    vast_api_key: str,
    offer_id: int,
    disk_gb: int = 50,
    max_episodes: int = 12,
    repo_url: str = DEFAULT_REPO_URL,
    docker_image: str = DEFAULT_DOCKER_IMAGE,
    mode: str = "both",
) -> Dict[str, Any]:
    env_map: Dict[str, str] = {
        "ANIMERZA_AUTO_HEADLESS": "1",
    }
    for k in ("CF_VAULT_URL", "CF_VAULT_USER", "CF_VAULT_PASS", "WP_SITE_URL", "WP_INGEST_KEY", "VAST_API_KEY"):
        val = (os.environ.get(k) or "").strip()
        if val:
            env_map[k] = val

    payload = {
        "client_id": "me",
        "image": docker_image,
        "disk": int(disk_gb),
        "label": INSTANCE_LABEL,
        "onstart": build_onstart_script(repo_url=repo_url, max_episodes=max_episodes, mode=mode),
        "env": env_map,
        "runtype": "args",
    }
    return _vast_request(vast_api_key, f"asks/{int(offer_id)}/", method="PUT", payload=payload)


def stop_or_destroy_instance(
    vast_api_key: str,
    instance_id: int,
    destroy: bool = True,
) -> Dict[str, Any]:
    if destroy:
        return _vast_request(vast_api_key, f"instances/{int(instance_id)}/", method="DELETE")
    return _vast_request(
        vast_api_key,
        f"instances/{int(instance_id)}/",
        method="PUT",
        payload={"state": "stopped"},
    )


def pull_vault_if_configured(log_cb: Optional[Callable[[str], None]] = None) -> None:
    user = (os.environ.get("CF_VAULT_USER") or "").strip()
    pw = (os.environ.get("CF_VAULT_PASS") or "").strip()
    url = (os.environ.get("CF_VAULT_URL") or "").strip()
    if not (user and pw):
        return
    try:
        import vault_cli
        v_url = url or vault_cli.DEFAULT_VAULT_URL
        resp = vault_cli.call_worker(v_url, user, pw, "get")
        if isinstance(resp.get("keys"), dict):
            vault_cli.save_pulled_keys(v_url, user, pw, resp["keys"])
            if log_cb:
                log_cb(f"🔐 تم تحديث المفاتيح والطوابير من Cloudflare Vault ({len(resp['keys'])} مفتاح).")
    except Exception as exc:
        if log_cb:
            log_cb(f"⚠️ تعذر سحب الخزنة: {exc}")


def check_pending_work(log_cb: Optional[Callable[[str], None]] = None, mode: str = "both") -> Dict[str, Any]:
    """Inspect WP Monthly Plan + Nyaa RSS (Single) + Old Seasons queue (Batch) with ZERO GPU cost."""
    eff_mode = (mode or "both").strip().lower()
    plan = auto_queue.load_live_plan(log_cb=log_cb)
    watchlist = list(plan.get("watchlist") or [])
    old_queue = list(plan.get("old_queue") or [])
    movie_queue = list(plan.get("movie_queue") or [])
    site_url, ingest_key = wp_publisher.resolve_wp_credentials()

    single_on = bool(plan.get("single_enabled", True)) and eff_mode in ("single", "both")
    batch_on = bool(plan.get("batch_enabled", True)) and eff_mode in ("batch", "both")

    ongoing = auto_queue.find_pending_ongoing_releases(watchlist, site_url, ingest_key, log_cb=log_cb) if single_on else []
    old_pending = (
        [j for j in old_queue if auto_queue._is_old_job_due_today(j)]
        if batch_on
        else []
    )
    can_mv, rem_mv = auto_queue._is_movie_week_headroom(plan)
    movie_pending = (
        [
            m for m in movie_queue
            if str(m.get("state") or "pending") in ("pending", "in_progress")
            and str(m.get("source_link") or "").strip()
        ][:rem_mv]
        if (batch_on and can_mv)
        else []
    )
    return {
        "plan": plan,
        "mode": eff_mode,
        "ongoing_count": len(ongoing),
        "old_count": len(old_pending),
        "movie_count": len(movie_pending),
        "total_pending": len(ongoing) + len(old_pending) + len(movie_pending),
        "ongoing": ongoing,
        "old_pending": old_pending,
        "movie_pending": movie_pending,
    }


def orchestrate_once(
    max_dph: float = 0.25,
    max_episodes: int = 60,
    dry_run: bool = False,
    log_cb: Optional[Callable[[str], None]] = None,
    mode: str = "both",
) -> Dict[str, Any]:
    log = log_cb or (lambda m: print(m, flush=True))
    pull_vault_if_configured(log_cb=log)

    summary = check_pending_work(log_cb=log, mode=mode)
    plan = summary["plan"]
    if not plan.get("auto_enabled", True):
        log("⏸️ الأتمتة متوقفة حالياً من لوحة تحكم الموقع (auto_enabled=false).")
        return {"action": "disabled", "summary": summary}

    budget_cap = float(plan.get("monthly_budget_usd") or 0.0)
    remaining_budget = float(plan.get("remaining_budget_usd") or 0.0)
    if budget_cap > 0.0 and remaining_budget <= 0.05:
        log(
            f"🛑 تم بلوغ سقف الميزانية الشهرية (${plan.get('spent_this_month_usd', 0):.2f} / "
            f"${budget_cap:.2f}) — لن يتم تشغيل أي جهاز Vast.ai."
        )
        return {"action": "budget_exhausted", "summary": summary}

    eff_dph = min(float(max_dph), float(plan.get("max_vast_dph") or max_dph))
    eff_eps = min(int(max_episodes), max(1, int(plan.get("max_episodes_per_run") or max_episodes)))

    log(
        f"📊 فحص الخطة ($0 GPU · المتبقي من الميزانية ${remaining_budget:.2f}): "
        f"{summary['ongoing_count']} حلقة أسبوعية جديدة + {summary['old_count']} موسم قديم قيد الانتظار."
    )
    if summary["total_pending"] <= 0:
        log("😴 لا يوجد أي عمل جديد الآن — جهاز Vast.ai سيظل مغلقاً ($0.00).")
        return {"action": "idle", "summary": summary}

    vast_key = (os.environ.get("VAST_API_KEY") or "").strip()
    if not vast_key:
        secs, _ = auto_queue._resolve_runtime_secrets_and_settings()
        vast_key = str(secs.get("VAST_API_KEY") or "").strip()

    if not vast_key:
        log("⚠️ يوجد عمل معلق ولكن VAST_API_KEY غير موجود (ضبطه يفعّل الإقلاع التلقائي).")
        return {"action": "missing_vast_key", "summary": summary}

    if dry_run:
        log(f"🧪 [DRY-RUN] العمل جاهز (الحد ${eff_dph:.2f}/hr · حتى {eff_eps} حلقة).")
        return {"action": "dry_run_would_launch", "summary": summary}

    instances = list_instances(vast_key)
    active = find_active_worker_instance(instances)
    if active:
        log(
            f"♻️ يوجد جهاز Vast.ai شغال بالفعل ({active.get('id')} · {active.get('gpu_name')} · "
            f"{active.get('actual_status')}) — لن نفتح جهازاً ثانياً."
        )
        return {"action": "already_running", "instance": active, "summary": summary}

    offer = search_cheapest_gpu_offer(vast_key, max_dph=eff_dph)
    if not offer:
        raise RuntimeError(f"لا توجد عروض Vast.ai متاحة بسعر <= ${eff_dph:.2f}/ساعة حالياً.")

    log(
        f"🚀 تشغيل Vast.ai تلقائياً: {offer.get('gpu_name')} "
        f"(${float(offer.get('dph_total') or 0):.3f}/hr · Offer {offer.get('id')})..."
    )
    created = create_worker_instance(vast_key, int(offer["id"]), max_episodes=eff_eps, mode=summary.get("mode", "both"))
    try:
        wp_publisher.report_auto_plan(
            event_log=f"إقلاع Vast.ai ({offer.get('gpu_name')} · ${float(offer.get('dph_total') or 0):.3f}/hr) لمعالجة {summary['total_pending']} مهمة."
        )
    except Exception:
        pass
    log(f"✅ تم إطلاق Vast.ai بنجاح: {created}")
    return {"action": "launched", "offer": offer, "created": created, "summary": summary}


def main() -> int:
    parser = argparse.ArgumentParser(description="External Zero-Idle Vast.ai Watchdog for Animerza")
    parser.add_argument("--once", action="store_true", help="Check work once and launch Vast.ai if needed")
    parser.add_argument("--max-dph", type=float, default=0.25, help="Max $/hr for Vast.ai GPU offer")
    parser.add_argument("--max-episodes", type=int, default=60, help="Max episodes per GPU wake session")
    parser.add_argument("--dry-run", action="store_true", help="Inspect queues/RSS without renting GPU")
    parser.add_argument("--mode", choices=("single", "batch", "both"), default="both", help="Scope: single, batch, or both")
    args = parser.parse_args()

    orchestrate_once(max_dph=args.max_dph, max_episodes=args.max_episodes, dry_run=args.dry_run, mode=args.mode)
    return 0


if __name__ == "__main__":
    sys.exit(main())
