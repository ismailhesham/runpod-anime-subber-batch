"""Multi-host cloud uploaders (XFileSharing hosts + Cloudflare R2 + Pixeldrain + GoFile) with live progress."""
import datetime
import hashlib
import hmac
import json
import mimetypes
import os
import re
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

ProgressCallback = Callable[[float, str, str], None]

XFS_HOSTS: Dict[str, Dict[str, Any]] = {
    "dood": {
        "label": "Dood / Playmogo",
        "server_endpoints": (
            "https://doodapi.co/api/upload/server",
            "https://doodapi.com/api/upload/server",
            "https://doodstream.com/api/upload/server",
        ),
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
    last_bad_data: Dict[str, Any] = {}
    last_err: Optional[Exception] = None
    for ep in endpoints:
        try:
            cand = _http_get_json(f"{ep}?key={urllib.parse.quote(key)}")
            if isinstance(cand, dict) and cand.get("status") == 200 and cand.get("result"):
                server_data = cand
                break
            if isinstance(cand, dict) and cand:
                last_bad_data = cand
        except Exception as exc:
            last_err = exc
    if server_data.get("status") != 200 or not server_data.get("result"):
        raise RuntimeError(f"{label} server error: {last_bad_data or last_err}")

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


def _clean_r2_account_id(raw: str) -> str:
    s = (raw or "").strip().rstrip("/")
    m = re.search(r"([0-9a-f]{20,})\.r2\.cloudflarestorage\.com", s, re.I)
    if m:
        return m.group(1)
    s = re.sub(r"^https?://", "", s, flags=re.I)
    return s.split(".", 1)[0].split("/", 1)[0].strip()


def _sigv4_sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _r2_s3_request(
    method: str,
    account_id: str,
    access_key: str,
    secret_key: str,
    canonical_uri: str,
    query_params: Optional[List[Tuple[str, str]]] = None,
    body: bytes = b"",
    content_type: str = "",
    timeout: int = 120,
) -> Tuple[int, Dict[str, str], bytes]:
    host = f"{account_id}.r2.cloudflarestorage.com"
    now = datetime.datetime.now(datetime.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    region = "auto"
    service = "s3"

    payload_hash = hashlib.sha256(body).hexdigest()
    q_pairs = sorted(query_params or [], key=lambda kv: (kv[0], kv[1]))
    canonical_qs = "&".join(
        f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
        for k, v in q_pairs
    )

    sign_headers: List[Tuple[str, str]] = [
        ("host", host),
        ("x-amz-content-sha256", payload_hash),
        ("x-amz-date", amz_date),
    ]
    if content_type:
        sign_headers.append(("content-type", content_type))
    sign_headers.sort(key=lambda kv: kv[0])

    canonical_headers = "".join(f"{k}:{v}\n" for k, v in sign_headers)
    signed_headers_str = ";".join(k for k, _ in sign_headers)

    canonical_request = "\n".join([
        method.upper(),
        canonical_uri,
        canonical_qs,
        canonical_headers,
        signed_headers_str,
        payload_hash,
    ])
    cred_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256",
        amz_date,
        cred_scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])

    k_date = _sigv4_sign(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _sigv4_sign(k_date, region)
    k_service = _sigv4_sign(k_region, service)
    k_signing = _sigv4_sign(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    auth_header = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{cred_scope}, "
        f"SignedHeaders={signed_headers_str}, Signature={signature}"
    )

    url = f"https://{host}{canonical_uri}"
    if canonical_qs:
        url = f"{url}?{canonical_qs}"

    req_headers: Dict[str, str] = {
        "Host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
        "Authorization": auth_header,
        "User-Agent": "Animerza-R2-Uploader/1.0",
    }
    if content_type:
        req_headers["Content-Type"] = content_type

    req = urllib.request.Request(url, data=(body if method.upper() in ("POST", "PUT") else None), headers=req_headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, resp.read()
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Cloudflare R2 HTTP {exc.code}: {err_body[:320]}") from exc


def upload_to_cloudflare_r2(
    local_file: str,
    account_id: str,
    access_key_id: str,
    secret_access_key: str,
    bucket: str,
    public_url: str,
    key_prefix: str = "episodes",
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[ProgressCallback] = None,
) -> Dict[str, str]:
    """Upload a video directly to Cloudflare R2 (pure-Python AWS SigV4 + S3 Multipart) and return direct stream URLs."""
    acct = _clean_r2_account_id(account_id)
    ak = (access_key_id or "").strip()
    sk = (secret_access_key or "").strip()
    bkt = (bucket or "").strip().strip("/")
    pub = (public_url or "").strip().rstrip("/")
    if pub and not pub.startswith(("http://", "https://")):
        pub = "https://" + pub

    if not (acct and ak and sk and bkt and pub):
        raise ValueError(
            "بيانات Cloudflare R2 ناقصة: أدخل Account ID و Access Key ID و Secret Access Key و Bucket و Public URL."
        )

    fpath = Path(local_file)
    fname = fpath.name
    size = fpath.stat().st_size
    if size <= 0:
        raise ValueError(f"الملف فاضي: {fname}")

    prefix_clean = (key_prefix or "").strip("/")
    obj_key = f"{prefix_clean}/{fname}" if prefix_clean else fname
    bkt_enc = urllib.parse.quote(bkt, safe="-_.~")
    key_enc = urllib.parse.quote(obj_key, safe="/-_.~")
    canonical_uri = f"/{bkt_enc}/{key_enc}"
    ctype = mimetypes.guess_type(fname)[0] or ("video/mp4" if fname.lower().endswith(".mp4") else "application/octet-stream")

    if log_cb:
        log_cb(f"[Cloudflare R2] جاري رفع {fname} ({size / 1048576:.1f} MB) إلى {bkt}/{obj_key}...")
    if progress_cb:
        progress_cb(1.0, "بدء الرفع على Cloudflare R2...", fname)

    chunk_size = 32 * 1024 * 1024  # 32 MB parts (keeps RAM low & supports retry per part)
    if size <= chunk_size:
        data = fpath.read_bytes()
        _r2_s3_request(
            "PUT", acct, ak, sk, canonical_uri,
            body=data, content_type=ctype, timeout=300,
        )
        if progress_cb:
            progress_cb(100.0, "اكتمل الرفع على Cloudflare R2 ✓", fname)
    else:
        _, _, init_xml = _r2_s3_request(
            "POST", acct, ak, sk, canonical_uri,
            query_params=[("uploads", "")],
            content_type=ctype, timeout=60,
        )
        m_uid = re.search(r"<UploadId>([^<]+)</UploadId>", init_xml.decode("utf-8", errors="replace"))
        if not m_uid:
            raise RuntimeError(f"Cloudflare R2 CreateMultipartUpload failed: {init_xml[:200]!r}")
        upload_id = m_uid.group(1).strip()

        parts_meta: List[Tuple[int, str]] = []
        uploaded_bytes = 0
        try:
            with fpath.open("rb") as fh:
                part_no = 1
                while True:
                    buf = fh.read(chunk_size)
                    if not buf:
                        break
                    last_err: Optional[Exception] = None
                    etag = ""
                    for _attempt in range(3):
                        try:
                            _, hdrs, _ = _r2_s3_request(
                                "PUT", acct, ak, sk, canonical_uri,
                                query_params=[("partNumber", str(part_no)), ("uploadId", upload_id)],
                                body=buf, timeout=300,
                            )
                            etag = (hdrs.get("etag") or "").strip()
                            last_err = None
                            break
                        except Exception as exc:
                            last_err = exc
                    if last_err is not None:
                        raise last_err
                    if not etag:
                        raise RuntimeError(f"Cloudflare R2 part {part_no} missing ETag")
                    parts_meta.append((part_no, etag))
                    uploaded_bytes += len(buf)
                    part_no += 1
                    if progress_cb:
                        pct = min(98.0, (uploaded_bytes / size) * 100.0)
                        progress_cb(pct, f"رفع على Cloudflare R2 ({uploaded_bytes / 1048576:.0f}/{size / 1048576:.0f} MB)", fname)

            root_el = ET.Element("CompleteMultipartUpload")
            for p_num, p_etag in parts_meta:
                part_el = ET.SubElement(root_el, "Part")
                ET.SubElement(part_el, "PartNumber").text = str(p_num)
                ET.SubElement(part_el, "ETag").text = p_etag
            complete_body = ET.tostring(root_el, encoding="utf-8")
            _r2_s3_request(
                "POST", acct, ak, sk, canonical_uri,
                query_params=[("uploadId", upload_id)],
                body=complete_body, content_type="application/xml", timeout=120,
            )
        except Exception:
            try:
                _r2_s3_request(
                    "DELETE", acct, ak, sk, canonical_uri,
                    query_params=[("uploadId", upload_id)], timeout=30,
                )
            except Exception:
                pass
            raise
        if progress_cb:
            progress_cb(100.0, "اكتمل الرفع على Cloudflare R2 ✓", fname)

    direct_url = f"{pub}/{key_enc}"
    return {
        "filecode": obj_key,
        "embed_url": direct_url,
        "download_url": direct_url,
    }


def r2_bucket_usage(
    account_id: str,
    access_key_id: str,
    secret_access_key: str,
    bucket: str,
    max_pages: int = 10,
) -> Dict[str, Any]:
    """List objects in Cloudflare R2 bucket via S3 ListObjectsV2 to measure exact storage & per-series size."""
    acct = _clean_r2_account_id(account_id)
    ak = (access_key_id or "").strip()
    sk = (secret_access_key or "").strip()
    bkt = (bucket or "").strip()
    if not (acct and ak and sk and bkt):
        return {"ok": False, "error": "بيانات Cloudflare R2 غير مكتملة", "total_bytes": 0, "object_count": 0, "by_series": {}}

    bkt_enc = urllib.parse.quote(bkt, safe="-_.~")
    canonical_uri = f"/{bkt_enc}"
    total_bytes = 0
    object_count = 0
    by_series: Dict[str, int] = {}
    token = ""

    try:
        for _ in range(max_pages):
            qp: List[Tuple[str, str]] = [("list-type", "2"), ("max-keys", "1000")]
            if token:
                qp.append(("continuation-token", token))
            _, _, xml_bytes = _r2_s3_request("GET", acct, ak, sk, canonical_uri, query_params=qp, timeout=20)
            root = ET.fromstring(xml_bytes.decode("utf-8", errors="replace"))
            # Strip XML namespace if present
            for elem in root.iter():
                if "}" in elem.tag:
                    elem.tag = elem.tag.split("}", 1)[1]
            for obj in root.findall("Contents"):
                k_txt = (obj.findtext("Key") or "").strip()
                sz = int(obj.findtext("Size") or "0")
                total_bytes += sz
                object_count += 1
                prefix = k_txt.split("/", 1)[0] if "/" in k_txt else "(ملفات مباشرة)"
                by_series[prefix] = by_series.get(prefix, 0) + sz
            is_trunc = (root.findtext("IsTruncated") or "").strip().lower() == "true"
            token = (root.findtext("NextContinuationToken") or "").strip()
            if not (is_trunc and token):
                break
        return {
            "ok": True,
            "error": "",
            "total_bytes": total_bytes,
            "object_count": object_count,
            "by_series": by_series,
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": str(exc),
            "total_bytes": total_bytes,
            "object_count": object_count,
            "by_series": by_series,
        }
