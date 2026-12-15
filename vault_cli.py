#!/usr/bin/env python3
"""CLI tool to pull (or push) Animerza Batch Subber API keys from a Cloudflare Worker vault."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict

DEFAULT_VAULT_URL = "https://animerza.marway831.workers.dev"

SECRETS_FILE = Path(os.environ.get("RUNPOD_SECRETS_FILE", "/workspace/subber_secrets.json"))
SETTINGS_FILE = Path(os.environ.get("RUNPOD_SETTINGS_FILE", "/workspace/subber_settings.json"))

SECRET_KEYS = (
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
    "GEMINI_API_KEY",
    "WP_INGEST_KEY",
    "VAST_API_KEY",
)

SETTING_MAP = {
    "DOOD_MIRROR": "dood_mirror",
    "UQLOAD_DOMAIN": "uqload_domain",
    "WP_SITE_URL": "wp_site_url",
    "R2_BUCKET": "r2_bucket",
    "R2_PUBLIC_URL": "r2_public_url",
    "NYAA_WATCHLIST_JSON": "nyaa_watchlist_json",
    "AUTO_OLD_QUEUE_JSON": "auto_old_queue_json",
}

GLOSSARY_DIR = Path(os.environ.get("RUNPOD_GLOSSARY_ROOT", "/workspace/glossaries"))


def _read_json(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json_secure(path: Path, data: Dict[str, Any], secret: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    if secret:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def has_saved_api_keys(path: Path = SECRETS_FILE) -> bool:
    data = _read_json(path)
    return any(str(data.get(k) or "").strip() for k in SECRET_KEYS)


def call_worker(
    vault_url: str,
    username: str,
    password: str,
    action: str,
    keys: Dict[str, str] | None = None,
    extra: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    url = (vault_url or DEFAULT_VAULT_URL).strip().rstrip("/")
    payload: Dict[str, Any] = {
        "action": action,
        "username": username,
        "password": password,
    }
    if keys is not None:
        payload["keys"] = keys
    if extra:
        payload.update(extra)

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Animerza-Vault-CLI/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        raw_err = e.read().decode("utf-8", errors="replace") if e.fp else str(e)
        try:
            err_json = json.loads(raw_err)
            msg = err_json.get("error") or raw_err
        except Exception:
            msg = raw_err or f"HTTP {e.code}"
        raise RuntimeError(f"Worker error ({e.code}): {msg}") from e
    except Exception as e:
        raise RuntimeError(f"Connection failed: {e}") from e

    try:
        data = json.loads(raw)
    except Exception as e:
        raise RuntimeError(f"Invalid Worker response: {raw[:200]}") from e

    if not data.get("ok"):
        raise RuntimeError(str(data.get("error") or "Worker rejected request"))
    return data


def save_pulled_keys(
    vault_url: str,
    username: str,
    password: str,
    remote_keys: Dict[str, Any],
) -> tuple[list[str], dict[str, str]]:
    secrets = _read_json(SECRETS_FILE)
    loaded_secrets: list[str] = []

    for k in SECRET_KEYS:
        val = str(remote_keys.get(k) or "").strip()
        if val:
            secrets[k] = val
            loaded_secrets.append(k)

    secrets["CF_VAULT_URL"] = vault_url.strip().rstrip("/")
    secrets["CF_VAULT_USER"] = username
    secrets["CF_VAULT_PASS"] = password
    _write_json_secure(SECRETS_FILE, secrets, secret=True)

    settings = _read_json(SETTINGS_FILE)
    loaded_settings: dict[str, str] = {}
    for remote_k, setting_k in SETTING_MAP.items():
        val = str(remote_keys.get(remote_k) or "").strip()
        if val:
            settings[setting_k] = val
            loaded_settings[remote_k] = val
    if loaded_settings:
        _write_json_secure(SETTINGS_FILE, settings, secret=False)

    return loaded_secrets, loaded_settings


def _saved_vault_creds() -> tuple[str, str, str] | None:
    secrets = _read_json(SECRETS_FILE)
    url = (os.environ.get("CF_VAULT_URL") or str(secrets.get("CF_VAULT_URL") or "") or DEFAULT_VAULT_URL).strip().rstrip("/")
    user = (os.environ.get("CF_VAULT_USER") or str(secrets.get("CF_VAULT_USER") or "")).strip()
    pw = (os.environ.get("CF_VAULT_PASS") or str(secrets.get("CF_VAULT_PASS") or "")).strip()
    if url and user and pw:
        return url, user, pw
    return None


def fetch_remote_series_list() -> list[dict[str, Any]]:
    creds = _saved_vault_creds()
    if not creds:
        return []
    url, user, pw = creds
    try:
        res = call_worker(url, user, pw, "glossaries_list")
        items = res.get("glossaries")
        return items if isinstance(items, list) else []
    except Exception:
        return []


def pull_glossary(slug: str) -> Dict[str, Any] | None:
    creds = _saved_vault_creds()
    if not creds or not slug:
        return None
    url, user, pw = creds
    try:
        res = call_worker(url, user, pw, "glossary_get", extra={"slug": slug})
        g = res.get("glossary")
        return g if isinstance(g, dict) else None
    except Exception:
        return None


def push_glossary(slug: str, glossary: Dict[str, Any]) -> bool:
    creds = _saved_vault_creds()
    if not creds or not slug or not isinstance(glossary, dict):
        return False
    url, user, pw = creds
    try:
        call_worker(url, user, pw, "glossary_set", extra={"slug": slug, "glossary": glossary})
        return True
    except Exception:
        return False


def sync_glossaries_pull(glossary_dir: Path = GLOSSARY_DIR, max_fetch: int = 80) -> int:
    items = fetch_remote_series_list()
    if not items:
        return 0
    glossary_dir.mkdir(parents=True, exist_ok=True)
    pulled = 0
    for item in items[:max_fetch]:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("slug") or "").strip()
        if not slug:
            continue
        target = glossary_dir / f"{slug}.json"
        if target.is_file():
            continue
        g = pull_glossary(slug)
        if g:
            _write_json_secure(target, g, secret=False)
            pulled += 1
    return pulled


def _prompt_credentials(
    user_arg: str | None,
    pass_arg: str | None,
    allow_skip: bool,
) -> tuple[str, str] | None:
    user = (user_arg or os.environ.get("CF_VAULT_USER") or "").strip()
    pw = (pass_arg or os.environ.get("CF_VAULT_PASS") or "").strip()

    if not user:
        if not sys.stdin.isatty():
            return None
        prompt = (
            "Cloudflare Vault Username (Enter للتخطي): "
            if allow_skip
            else "Cloudflare Vault Username: "
        )
        user = input(prompt).strip()
        if not user:
            return None

    if not pw:
        if not sys.stdin.isatty():
            return None
        pw = getpass.getpass("Cloudflare Vault Password: ").strip()
        if not pw:
            return None

    return user, pw


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Pull/push Animerza batch subber keys from Cloudflare Worker."
    )
    parser.add_argument("--pull", action="store_true", help="Pull keys from Cloudflare Worker (default)")
    parser.add_argument("--push", action="store_true", help="Push local saved keys to Cloudflare Worker KV")
    parser.add_argument("--check", action="store_true", help="Exit 0 if saved keys exist locally, 1 otherwise")
    parser.add_argument("--if-missing", action="store_true", help="Skip cleanly if local API keys already exist")
    parser.add_argument("--allow-skip", action="store_true", help="Allow empty Enter to skip prompting")
    parser.add_argument("--url", default=None, help="Cloudflare Worker URL")
    parser.add_argument("--user", default=None, help="Vault username")
    parser.add_argument("--password", default=None, help="Vault password")
    args = parser.parse_args()

    if args.check:
        return 0 if has_saved_api_keys() else 1

    if args.if_missing and has_saved_api_keys():
        print("✅ المفاتيح محفوظة بالفعل محلياً في", SECRETS_FILE)
        return 0

    existing_secrets = _read_json(SECRETS_FILE)
    vault_url = (
        args.url
        or os.environ.get("CF_VAULT_URL")
        or str(existing_secrets.get("CF_VAULT_URL") or "")
        or DEFAULT_VAULT_URL
    ).strip().rstrip("/")

    if args.push:
        creds = _prompt_credentials(args.user, args.password, allow_skip=False)
        if not creds:
            print("❌ لازم تدخل اسم المستخدم وكلمة السر.", file=sys.stderr)
            return 1
        user, pw = creds
        settings = _read_json(SETTINGS_FILE)
        bundle: Dict[str, str] = {}
        for k in SECRET_KEYS:
            v = str(existing_secrets.get(k) or "").strip()
            if v:
                bundle[k] = v
        for remote_k, setting_k in SETTING_MAP.items():
            v = str(settings.get(setting_k) or "").strip()
            if v:
                bundle[remote_k] = v
        if not bundle:
            print("❌ مفيش مفاتيح محلية في", SECRETS_FILE, "لرفعها.", file=sys.stderr)
            return 1
        try:
            call_worker(vault_url, user, pw, "set", keys=bundle)
        except Exception as e:
            print(f"❌ فشل رفع المفاتيح: {e}", file=sys.stderr)
            return 1
        print(f"✅ تم حفظ {len(bundle)} قيمة على Cloudflare KV ({vault_url})")
        return 0

    print(f"🔐 سحب المفاتيح تلقائياً من Cloudflare ({vault_url})")
    max_tries = 3 if (not args.user and sys.stdin.isatty()) else 1
    for attempt in range(1, max_tries + 1):
        creds = _prompt_credentials(args.user, args.password, allow_skip=args.allow_skip)
        if not creds:
            if args.allow_skip:
                print("⏭️ تم تخطي سحب المفاتيح — تقدر تدخلهم لاحقاً أو تشغّل: python3 vault_cli.py --pull")
                return 0
            print("❌ لم يتم إدخال اسم المستخدم أو كلمة السر.", file=sys.stderr)
            return 1

        user, pw = creds
        try:
            resp = call_worker(vault_url, user, pw, "get")
        except Exception as e:
            print(f"❌ {e}", file=sys.stderr)
            if attempt < max_tries and not args.user:
                print(f"جرّب تاني ({attempt}/{max_tries})...")
                continue
            return 1

        remote_keys = resp.get("keys")
        if not isinstance(remote_keys, dict):
            remote_keys = {}
        loaded_secrets, loaded_settings = save_pulled_keys(vault_url, user, pw, remote_keys)
        if not loaded_secrets:
            print("⚠️ تسجيل الدخول نجح، بس مفيش مفاتيح متخزنة لسه على Cloudflare Worker.")
            return 0
        print(f"✅ تم سحب {len(loaded_secrets)} مفتاح بنجاح: {', '.join(loaded_secrets)}")
        if loaded_settings:
            print(f"⚙️ إعدادات إضافية: {', '.join(f'{k}={v}' for k, v in loaded_settings.items())}")
        pulled_gl = sync_glossaries_pull()
        if pulled_gl:
            print(f"📚 تم استعادة {pulled_gl} قاموس أنمي من Cloudflare KV.")
        print(f"💾 اتحفظوا في {SECRETS_FILE}")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
