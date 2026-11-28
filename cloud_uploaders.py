"""Multi-host cloud uploaders (XFileSharing hosts + Pixeldrain + GoFile) with live curl progress."""
import json
import os
import re
import subprocess
import threading
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

ProgressCallback = Callable[[float, str, str], None]

XFS_HOSTS: Dict[str, Dict[str, Any]] = {
    "dood": {
        "label": "Dood / Playmogo",
        "server_endpoints": ("https://doodapi.co/api/upload/server",),
        "default_domain": "https://playmogo.com",
        "auth_field": "api_key",
        "query_key": True,
        "embed_fmt": "{domain}/e/{code}",
        "download_fmt": "{domain}/d/{code}",
    },
    "mp4upload": {
        "label": "Mp4upload",
        "server_endpoints": ("https://www.mp4upload.com/api/upload/server",),
        "default_domain": "https://www.mp4upload.com",
        "auth_field": "sess_id",
        "query_key": False,
        "embed_fmt": "{domain}/embed-{code}.html",
        "download_fmt": "{domain}/{code}",
    },
    "uqload": {
        "label": "Uqload",
        "server_endpoints": ("https://uqload.cx/api/upload/server", "https://uqload.to/api/upload/server"),
        "default_domain": "https://uqload.cx",
        "auth_field": "sess_id_or_key",
        "query_key": False,
        "embed_fmt": "{domain}/embed-{code}.html",
        "download_fmt": "{domain}/{code}.html",
    },
    "streamwish": {
        "label": "Streamwish",
        "server_endpoints": ("https://api.streamwish.com/api/upload/server", "https://streamwish.com/api/upload/server"),
        "default_domain": "https://streamwish.to",
        "auth_field": "key",
        "query_key": False,
        "embed_fmt": "{domain}/e/{code}",
        "download_fmt": "{domain}/{code}",
    },
    "filemoon": {
        "label": "Filemoon",
        "server_endpoints": ("https://filemoonapi.com/api/upload/server", "https://api.byse.sx/upload/server"),
        "default_domain": "https://filemoon.sx",
        "auth_field": "key",
        "query_key": False,
        "embed_fmt": "{domain}/e/{code}",
        "download_fmt": "{domain}/d/{code}",
    },
}


def _http_get_json(url: str, timeout: int = 30) -> Dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace") or "{}")


def _curl_upload(
    cmd: List[str],
    fname: str,
    label: str,
    progress_cb: Optional[ProgressCallback] = None,
) -> str:
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out_chunks: List[bytes] = []

    def _collect_stdout() -> None:
        assert proc.stdout is not None
        while True:
            b = proc.stdout.read(4096)
            if not b:
                break
            out_chunks.append(b)

    t_out = threading.Thread(target=_collect_stdout, daemon=True)
    t_out.start()

    assert proc.stderr is not None
    buf = ""
    last_pct = -1.0
    while True:
        chunk = proc.stderr.read(128)
        if not chunk:
            break
        buf += chunk.decode("utf-8", errors="ignore")
        parts = re.split(r"[\r\n]+", buf)
        buf = parts[-1]
        for seg in parts[:-1]:
            m = re.search(r"(\d+(?:\.\d+)?)%", seg)
            if m:
                pct = float(m.group(1))
                if pct - last_pct >= 0.5 or pct >= 100.0:
                    last_pct = pct
                    if progress_cb:
                        progress_cb(pct, f"رفع مباشر إلى {label}", fname)

    t_out.join()
    if proc.wait() != 0:
        raise RuntimeError(f"{label} curl error: {buf[-300:]}")
    return b"".join(out_chunks).decode("utf-8", errors="replace")


def _extract_filecode(data: Any) -> Tuple[str, Dict[str, Any]]:
    if isinstance(data, dict):
        for bucket_key in ("files", "result"):
            bucket = data.get(bucket_key)
            if isinstance(bucket, list) and bucket and isinstance(bucket[0], dict):
                item = bucket[0]
                code = item.get("filecode") or item.get("file_code") or item.get("id") or ""
                if code:
                    return str(code), item
            elif isinstance(bucket, dict):
                code = bucket.get("filecode") or bucket.get("file_code") or bucket.get("id") or ""
                if code:
                    return str(code), bucket
    if isinstance(data, list) and data and isinstance(data[0], dict):
        item = data[0]
        code = item.get("filecode") or item.get("file_code") or ""
        return str(code), item
    return "", {}


def upload_to_xfs_host(
    host_id: str,
    local_file: str,
    api_key: str,
    domain_override: str = "",
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[ProgressCallback] = None,
) -> Dict[str, str]:
    spec = XFS_HOSTS[host_id]
    label = spec["label"]
    key = (api_key or "").strip()
    if not key:
        raise ValueError(f"يرجى إدخال {label} API Key.")

    endpoints = list(spec["server_endpoints"])
    domain = (domain_override or "").strip().rstrip("/") or spec["default_domain"]
    if not domain.startswith(("http://", "https://")):
        domain = "https://" + domain

    if host_id == "uqload" and domain_override.strip():
        endpoints.insert(0, f"{domain}/api/upload/server")

    server_data: Dict[str, Any] = {}
    last_err: Optional[Exception] = None
    for ep in endpoints:
        try:
            server_data = _http_get_json(f"{ep}?key={urllib.parse.quote(key)}")
            if server_data.get("status") == 200 and server_data.get("result"):
                break
        except Exception as exc:
            last_err = exc
    if server_data.get("status") != 200 or not server_data.get("result"):
        raise RuntimeError(f"{label} server error: {server_data or last_err}")

    upload_url = str(server_data["result"]).strip()
    if spec["query_key"] and "?" not in upload_url:
        upload_url = f"{upload_url}?{urllib.parse.quote(key)}"

    fname = os.path.basename(local_file)
    if log_cb:
        log_cb(f"[{label}] جاري رفع {fname}...")
    if progress_cb:
        progress_cb(1.0, f"جاري الرفع على سيرفر {label}...", fname)

    cmd = ["curl", "--no-buffer", "-#", "-X", "POST"]
    sess_id = str(server_data.get("sess_id") or "").strip()
    auth_mode = spec["auth_field"]
    if auth_mode == "api_key":
        cmd += ["-F", f"api_key={key}"]
    elif auth_mode == "sess_id":
        cmd += ["-F", f"sess_id={sess_id}" if sess_id else f"api_key={key}"]
    elif auth_mode == "sess_id_or_key":
        if sess_id:
            cmd += ["-F", f"sess_id={sess_id}"]
        else:
            cmd += ["-F", f"key={key}"]
    else:
        cmd += ["-F", f"key={key}"]
    cmd += ["-F", f"file=@{local_file}", upload_url]

    raw_resp = _curl_upload(cmd, fname, label, progress_cb=progress_cb)
    try:
        data = json.loads(raw_resp or "{}")
    except Exception:
        m = re.search(r"name=['\"]fn['\"][^>]*>([^<]+)<", raw_resp, re.I)
        if not m:
            raise RuntimeError(f"{label} unexpected response: {raw_resp[:250]}")
        data = {"status": 200, "files": [{"filecode": m.group(1).strip()}]}

    code, _item = _extract_filecode(data)
    if not code:
        raise RuntimeError(f"{label} API error: {data}")

    if progress_cb:
        progress_cb(100.0, f"اكتمل الرفع على {label} ✓", fname)

    return {
        "filecode": code,
        "embed_url": spec["embed_fmt"].format(domain=domain, code=code),
        "download_url": spec["download_fmt"].format(domain=domain, code=code),
    }


def upload_to_pixeldrain(
    local_file: str,
    api_key: str = "",
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[ProgressCallback] = None,
) -> Dict[str, str]:
    fname = os.path.basename(local_file)
    if log_cb:
        log_cb(f"[Pixeldrain] جاري رفع {fname}...")
    if progress_cb:
        progress_cb(1.0, "جاري الرفع على سيرفر Pixeldrain...", fname)

    cmd = ["curl", "--no-buffer", "-#", "-X", "POST"]
    key = (api_key or "").strip()
    if key:
        cmd += ["-u", f":{key}"]
    cmd += ["-F", f"file=@{local_file}", "https://pixeldrain.com/api/file"]

    raw_resp = _curl_upload(cmd, fname, "Pixeldrain", progress_cb=progress_cb)
    data = json.loads(raw_resp or "{}")
    fid = data.get("id")
    if not fid:
        raise RuntimeError(f"Pixeldrain API error: {data}")

    if progress_cb:
        progress_cb(100.0, "اكتمل الرفع على Pixeldrain ✓", fname)

    return {
        "filecode": str(fid),
        "embed_url": f"https://pixeldrain.com/u/{fid}?embed",
        "download_url": f"https://pixeldrain.com/api/file/{fid}?download",
    }


def upload_to_gofile(
    local_file: str,
    api_token: str = "",
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[ProgressCallback] = None,
) -> Dict[str, str]:
    fname = os.path.basename(local_file)
    if log_cb:
        log_cb(f"[GoFile] جاري رفع {fname}...")
    if progress_cb:
        progress_cb(1.0, "جاري الرفع على سيرفر GoFile...", fname)

    cmd = ["curl", "--no-buffer", "-#", "-X", "POST"]
    tok = (api_token or "").strip()
    if tok:
        cmd += ["-H", f"Authorization: Bearer {tok}"]
    cmd += ["-F", f"file=@{local_file}", "https://upload.gofile.io/uploadfile"]

    raw_resp = _curl_upload(cmd, fname, "GoFile", progress_cb=progress_cb)
    data = json.loads(raw_resp or "{}")
    if data.get("status") != "ok" or not isinstance(data.get("data"), dict):
        raise RuntimeError(f"GoFile API error: {data}")

    info = data["data"]
    dl_page = info.get("downloadPage") or ""
    if progress_cb:
        progress_cb(100.0, "اكتمل الرفع على GoFile ✓", fname)

    return {
        "filecode": str(info.get("code") or info.get("id") or ""),
        "embed_url": "",
        "download_url": dl_page,
    }


def _find_upfiles_url(obj: Any) -> str:
    if isinstance(obj, dict):
        for k in ("url", "download_url", "download_link", "short_url", "link", "file_url"):
            val = str(obj.get(k) or "").strip()
            if val.startswith(("http://", "https://")):
                return val
        for sub_k in ("data", "result", "file"):
            if sub_k in obj:
                found = _find_upfiles_url(obj[sub_k])
                if found:
                    return found
    return ""


def upload_to_upfiles(
    local_file: str,
    api_token: str,
    folder_alias: str = "",
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[ProgressCallback] = None,
) -> Dict[str, str]:
    tok = (api_token or "").strip()
    if not tok:
        raise ValueError("يرجى إدخال UpFiles API Key (UPFILES_API_KEY).")
    fname = os.path.basename(local_file)
    if log_cb:
        log_cb(f"[UpFiles] جاري رفع {fname}...")
    if progress_cb:
        progress_cb(1.0, "جاري الرفع على سيرفر UpFiles...", fname)

    cmd = ["curl", "--no-buffer", "-#", "-X", "POST", "-F", f"token={tok}"]
    if (folder_alias or "").strip():
        cmd += ["-F", f"folder_alias={folder_alias.strip()}"]
    cmd += ["-F", f"file=@{local_file}", "https://api.upfiles.com/upload"]

    raw_resp = _curl_upload(cmd, fname, "UpFiles", progress_cb=progress_cb)
    try:
        data = json.loads(raw_resp or "{}")
    except Exception:
        data = {}

    dl_url = _find_upfiles_url(data)
    if not dl_url:
        m_url = re.search(r"https?://[^\s\"'<>]+", raw_resp or "")
        if m_url and "upfiles." in m_url.group(0):
            dl_url = m_url.group(0)
    if not dl_url:
        err_msg = (data.get("message") or data.get("error") or raw_resp[:250]) if isinstance(data, dict) else raw_resp[:250]
        raise RuntimeError(f"UpFiles API error: {err_msg}")

    if progress_cb:
        progress_cb(100.0, "اكتمل الرفع على UpFiles ✓", fname)

    fcode = str((data.get("alias") or data.get("code") or "") if isinstance(data, dict) else "")
    if not fcode:
        fcode = dl_url.rstrip("/").split("/")[-1]

    return {
        "filecode": fcode,
        "embed_url": "",
        "download_url": dl_url,
    }
