import base64
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple


VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".mov", ".webm", ".m4v", ".ts"}

REQUIRED_FONT_FILES = [
    "AFSANEH_v2 KHWF.otf",
    "Bahij Nassim Bold.ttf",
    "Bahij_Mitra-Regular.ttf",
    "BKR Shahd Extra Bold.ttf",
    "Hayah.otf",
    "Loving Stay.otf",
    "Sovba_Regular.otf",
    # ستايل Celestial الجديد (Ao Ashi S2)
    "Apercu Arabic Pro Medium.otf",
    "Bahij Tanseek Pro Bold.ttf",
    "Bahij TheSansArabic-Bold.ttf",
    "Bahij Yekan Bold.TTF",
    "Bahij_Greta_Arabic-Regular.ttf",
    "Mikadan.ttf",
    "arialbd.ttf",
]


ProgressCallback = Callable[[float, str, str], None]



def verify_required_fonts(fonts_dir: str) -> None:
    """Strictly verify all 7 custom fonts exist in fonts/ so libass never substitutes random fonts."""
    fdir = Path(fonts_dir)
    missing = [f for f in REQUIRED_FONT_FILES if not (fdir / f).is_file()]
    if missing:
        raise FileNotFoundError(
            f"Missing required font file(s) in {fdir}: {missing}. "
            "Make sure the fonts/ folder was uploaded to GitHub and cloned completely."
        )


def probe_video_info(video_path: str) -> Tuple[int, int, float, float]:
    """Return (width, height, fps, duration_seconds) via ffprobe."""
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate:format=duration",
        "-of", "json",
        video_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
    data = json.loads(res.stdout or "{}")
    streams = data.get("streams") or [{}]
    st = streams[0]
    w = int(st.get("width") or 1920)
    h = int(st.get("height") or 1080)
    fps_raw = str(st.get("r_frame_rate") or "24000/1001")
    try:
        if "/" in fps_raw:
            num, den = fps_raw.split("/", 1)
            fps = float(num) / max(1.0, float(den))
        else:
            fps = float(fps_raw)
    except Exception:
        fps = 23.976
    dur = 0.0
    try:
        dur = float((data.get("format") or {}).get("duration") or 0.0)
    except Exception:
        pass
    return w, h, max(1.0, fps), max(0.0, dur)


_EP_NUM_PATTERNS = [
    re.compile(r"[Ss](\d{1,2})\s*[Ee](\d{1,4})"),
    re.compile(r"(?:^|[\s_\-\[\(.])(?:ep|episode|e)[\s_.\-]*0*(\d{1,4})(?:v\d+)?(?:[\s_\-\]\)\.\[\(]|$)", re.IGNORECASE),
    re.compile(r"الحلقة\s*0*(\d{1,4})"),
    re.compile(r"(?:^|\s)-\s*0*(\d{1,4})(?:v\d+)?(?:\s|[\[\(\.\-]|$)"),
    re.compile(r"^0*(\d{1,4})(?:v\d+)?(?:\s*[-._]|$)"),
    re.compile(r"(?:^|[\s_\-\[\(])0*(\d{1,4})(?:v\d+)?(?:[\s_\-\]\)\.\[]|$)"),
]

_RESOLUTION_NUMBERS = {360, 480, 540, 576, 720, 900, 1080, 1440, 2160}


def extract_episode_number(name: str) -> Optional[int]:
    """Best-effort episode number from a fansub filename (S01E05, 'Name - 05 (1080p)', 'Ep 05'...)."""
    stem = Path(name).stem
    # Strip tech tags (CRC, resolution, codecs, bit-depth, fps, years, Sxx) before fallback scans
    cleaned = re.sub(r"\[[0-9A-Fa-f]{8}\]", " ", stem)
    cleaned = re.sub(r"\b\d{3,4}x\d{3,4}\b|\b(?:x|h)\.?26[45]\b|\b(?:10bit|8bit|hi10p?|hevc|avc|\d+fps)\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(?:19\d\d|20[0-3]\d)\b", " ", cleaned)

    m = _EP_NUM_PATTERNS[0].search(cleaned)
    if m:
        return int(m.group(2))
    for idx, pat in enumerate(_EP_NUM_PATTERNS[1:], start=1):
        # For the loosest last pattern, avoid picking S02 or bare numbers inside square/round tech brackets
        target = re.sub(r"\bS\d{1,2}\b|\[[^\]]*\]|\([^)]*\)", " ", cleaned, flags=re.IGNORECASE) if idx == len(_EP_NUM_PATTERNS) - 1 else cleaned
        for mm in pat.finditer(target):
            num = int(mm.group(1))
            if num in _RESOLUTION_NUMBERS:
                continue
            return num
    return None


def episode_sort_key(path) -> Tuple[int, str]:
    p = Path(path)
    num = extract_episode_number(p.name)
    return (num if num is not None else 99999, p.name.lower())


def collect_episode_videos(folder) -> List[Path]:
    """All fully downloaded videos inside a season folder, sorted in episode order."""
    folder = Path(folder)
    if not folder.exists():
        return []
    if any(folder.rglob("*.aria2")):
        return []
    vids = [
        p for p in folder.rglob("*")
        if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS and p.stat().st_size > 1024 * 1024
    ]
    vids.sort(key=episode_sort_key)
    return vids


def find_completed_video(folder: Path) -> Optional[Path]:
    """Return completed video file (>1MB and no active .aria2 control file) if already downloaded."""
    if not folder.exists():
        return None
    if any(folder.rglob("*.aria2")):
        return None
    videos = sorted(
        [
            p for p in folder.rglob("*")
            if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS and p.stat().st_size > 1024 * 1024
        ],
        key=lambda p: p.stat().st_size,
        reverse=True,
    )
    return videos[0] if videos else None


def download_torrent_or_url(
    source_link: Optional[str],
    torrent_file: Optional[str],
    output_dir: str,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[ProgressCallback] = None,
) -> Path:
    """Download or resume via aria2c into persistent storage, skipping immediately if already cached."""
    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    if torrent_file and os.path.isfile(torrent_file) and Path(torrent_file).suffix.lower() in VIDEO_EXTENSIONS:
        vp = Path(torrent_file)
        mb = vp.stat().st_size / (1024 * 1024)
        if log_cb:
            log_cb(f"⚡ استخدام ملف الفيديو المحفوظ مباشرة ({mb:.1f} MB): {vp.name}")
        if progress_cb:
            progress_cb(100.0, "جاهز محلياً بدون تحميل ⚡", f"{mb:.1f} MB · {vp.name}")
        return vp

    cached = find_completed_video(out_path)
    if cached is not None:
        mb = cached.stat().st_size / (1024 * 1024)
        if log_cb:
            log_cb(f"⚡ الحلقة محفوظة مسبقاً بالكامل ({mb:.1f} MB): {cached.name} — تم تخطي التحميل!")
        if progress_cb:
            progress_cb(100.0, "محفوظة مسبقاً على السيرفر ⚡", f"{mb:.1f} MB · {cached.name}")
        return cached

    target = None
    if torrent_file and os.path.isfile(torrent_file):
        target = torrent_file
    elif source_link and source_link.strip():
        target = source_link.strip()

    if not target:
        raise ValueError("لم يتم إدخال رابط أو اختيار حلقة محفوظة.")

    _run_aria2(target, output_dir, log_cb=log_cb, progress_cb=progress_cb)

    videos = sorted(
        [p for p in out_path.rglob("*") if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS],
        key=lambda p: p.stat().st_size,
        reverse=True,
    )
    if not videos:
        raise FileNotFoundError(f"لم يتم العثور على ملف فيديو داخل {output_dir}")

    mb = videos[0].stat().st_size / (1024 * 1024)
    if progress_cb:
        progress_cb(100.0, "اكتمل التحميل 100% وحُفظ دائماً ✓", f"{mb:.1f} MB · {videos[0].name}")
    return videos[0]


def _load_bt_trackers(log_cb: Optional[Callable[[str], None]] = None) -> str:
    """Best-effort public tracker list for magnet/torrent swarms.

    Order: fresh pod cache (/workspace/trackers.txt, 7 days) -> live fetch from
    ngosang/trackerslist -> list shipped in the repo (trackers.txt). Returns a
    comma-joined tracker string for aria2's --bt-tracker, or "" on total failure.
    """
    cache = Path("/workspace/trackers.txt")
    try:
        if cache.is_file() and (time.time() - cache.stat().st_mtime) < 7 * 86400:
            txt = cache.read_text(encoding="utf-8").strip()
            if txt:
                return ",".join(txt.split())
    except OSError:
        pass
    try:
        import urllib.request
        req = urllib.request.Request(
            "https://raw.githubusercontent.com/ngosang/trackerslist/master/trackers_best.txt",
            headers={"User-Agent": "runpod-anime-subber"},
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            txt = resp.read().decode("utf-8", "replace").strip()
        if txt:
            try:
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_text(txt, encoding="utf-8")
            except OSError:
                pass
            if log_cb:
                log_cb(f"🧲 تم تحديث قائمة الـ trackers ({len(txt.split())} متتبعاً).")
            return ",".join(txt.split())
    except Exception as exc:
        if log_cb:
            log_cb(f"ℹ️ تعذر تحديث قائمة الـ trackers ({exc}) — استخدام النسخة المرفقة.")
    repo_list = Path(__file__).resolve().parent / "trackers.txt"
    try:
        if repo_list.is_file():
            txt = repo_list.read_text(encoding="utf-8").strip()
            if txt:
                return ",".join(txt.split())
    except OSError:
        pass
    return ""


def list_torrent_files(
    source_link: Optional[str],
    torrent_file: Optional[str] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    timeout: int = 180,
) -> List[Tuple[int, str, int]]:
    """List files inside a magnet / .torrent (path or URL) WITHOUT downloading content.

    Returns [(1-based index, relative path, size bytes)] in the torrent's own order.
    For magnets, aria2c first fetches metadata only (--bt-metadata-only) into a temp dir.
    """
    tmpdir: Optional[str] = None
    try:
        target_path: Optional[str] = None
        if torrent_file and os.path.isfile(torrent_file) and Path(torrent_file).suffix.lower() == ".torrent":
            target_path = torrent_file
        else:
            link = (source_link or "").strip()
            if not link:
                raise ValueError("لم يتم إدخال رابط تورنت.")
            if os.path.isfile(link) and Path(link).suffix.lower() == ".torrent":
                target_path = link
            elif link.lower().startswith("magnet:"):
                tmpdir = tempfile.mkdtemp(prefix="torr_meta_")
                cmd = [
                    "aria2c", "--dir", tmpdir,
                    "--bt-metadata-only=true", "--bt-save-metadata=true",
                    "--seed-time=0", "--bt-stop-timeout=90",
                    "--max-connection-per-server=8", "--summary-interval=0",
                    "--console-log-level=warn",
                    link,
                ]
                bt_trackers = _load_bt_trackers()
                if bt_trackers:
                    cmd[2:2] = [
                        f"--bt-tracker={bt_trackers}",
                        "--bt-tracker-connect-timeout=10",
                        "--bt-tracker-timeout=10",
                    ]
                if log_cb:
                    log_cb("🧲 جاري سحب بيانات التورنت (metadata) لعرض الملفات بدون تحميل...")
                subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
                torr = sorted(Path(tmpdir).glob("*.torrent"))
                if not torr:
                    raise RuntimeError("تعذر سحب بيانات التورنت خلال المهلة — الرابط قد يكون ميتاً أو بدون سيدرز كافيين.")
                target_path = str(torr[0])
            elif link.lower().split("?")[0].endswith(".torrent"):
                tmpdir = tempfile.mkdtemp(prefix="torr_meta_")
                req = urllib.request.Request(link, headers={"User-Agent": "runpod-anime-subber"})
                with urllib.request.urlopen(req, timeout=30) as resp:
                    data = resp.read()
                target_path = str(Path(tmpdir) / "link.torrent")
                Path(target_path).write_bytes(data)
            else:
                raise ValueError("عرض الملفات متاح لروابط التورنت/الماجنت فقط.")

        res = subprocess.run(
            ["aria2c", "--show-files=true", target_path],
            capture_output=True, text=True, timeout=60,
        )
        files: List[Tuple[int, str, int]] = []
        cur_idx: Optional[int] = None
        cur_path = ""
        for line in (res.stdout or "").splitlines():
            m = re.match(r"^\s*(\d+)\|(.*)$", line)
            if m:
                cur_idx = int(m.group(1))
                cur_path = m.group(2).strip()
                if cur_path.startswith("./"):
                    cur_path = cur_path[2:]
                continue
            m2 = re.match(r"^\s+\|[^|]*\(([\d,]+)\)", line)
            if m2 and cur_idx is not None:
                files.append((cur_idx, cur_path, int(m2.group(1).replace(",", ""))))
                cur_idx = None
        if not files:
            raise RuntimeError("لم يتم التعرف على ملفات داخل هذا التورنت.")
        return files
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)


def _run_aria2(
    target: str,
    output_dir: str,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[ProgressCallback] = None,
    select_files: Optional[List[int]] = None,
) -> None:
    """Run aria2c (torrent/magnet/URL) into output_dir with resume support and live progress."""
    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    has_partial = any(out_path.rglob("*.aria2"))
    overwrite_flag = "--allow-overwrite=false" if has_partial else "--allow-overwrite=true"

    cmd = [
        "aria2c",
        "--dir", output_dir,
        "--continue=true",
        overwrite_flag,
        "--auto-file-renaming=false",
        "--seed-time=0",
        "--bt-stop-timeout=300",
        "--max-connection-per-server=8",
        "--split=8",
        "--file-allocation=none",
        "--summary-interval=1",
        target,
    ]
    if select_files:
        cmd[-1:-1] = [
            f"--select-file={','.join(str(i) for i in select_files)}",
        ]
    bt_trackers = _load_bt_trackers(log_cb=log_cb)
    if bt_trackers:
        cmd[-1:-1] = [
            f"--bt-tracker={bt_trackers}",
            "--bt-tracker-connect-timeout=10",
            "--bt-tracker-timeout=10",
        ]
    if log_cb:
        mode_txt = "استكمال التحميل السابق" if has_partial else "بدء التحميل وحفظه دائماً"
        if select_files:
            mode_txt += f" — تحميل انتقائي ({len(select_files)} ملفاً فقط من التورنت)"
        log_cb(f"[aria2c] {mode_txt} في: {output_dir}")
    if progress_cb:
        progress_cb(1.0, "جاري الاتصال بالمصدر وجلب البيانات...", output_dir)

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    assert proc.stdout is not None

    last_log_t = 0.0
    for line in proc.stdout:
        clean = line.strip()
        if not clean:
            continue
        pct_m = re.search(r"\((\d+(?:\.\d+)?)%\)", clean)
        if pct_m:
            pct = float(pct_m.group(1))
            dl_m = re.search(r"DL:([^\s\]]+)", clean)
            eta_m = re.search(r"ETA:([^\s\]]+)", clean)
            sz_m = re.search(r"([\d.]+\w*B/[\d.]+\w*B)", clean)
            dl_spd = dl_m.group(1) if dl_m else "—"
            eta_str = eta_m.group(1) if eta_m else "—"
            sz_str = sz_m.group(1) if sz_m else ""
            if progress_cb:
                progress_cb(pct, f"السرعة: {dl_spd}/s · المتبقي: {eta_str}", sz_str or "جاري التحميل...")
            now_t = time.monotonic()
            if log_cb and (now_t - last_log_t >= 6.0):
                last_log_t = now_t
                log_cb(f"[aria2c] {pct:.0f}% | السرعة: {dl_spd}/s | الحجم: {sz_str} | المتبقي: {eta_str}")
        elif "METADATA" in clean.upper() and progress_cb:
            progress_cb(2.0, "جاري سحب بيانات التورنت (Metadata)...", "الاتصال بالـ Seeders")
        elif log_cb and any(k in clean for k in ("Download complete", "ERROR")):
            log_cb(f"[aria2c] {clean}")

    if proc.wait() != 0:
        raise RuntimeError("فشل تحميل aria2c — تأكد من صحة رابط التورنت أو الرابط المباشر.")


def _download_selected_files(
    source_link: Optional[str],
    torrent_file: Optional[str],
    out_path: Path,
    wanted: List[int],
    log_cb: Optional[Callable[[str], None]],
    progress_cb: Optional[ProgressCallback],
) -> List[Path]:
    """Download only the chosen torrent file indices (1-based, same as --show-files / --select-file).

    Files already fully downloaded are kept and skipped, so he can come back later and
    pick more episodes from the same torrent without re-downloading anything.
    """
    listing = list_torrent_files(source_link, torrent_file, log_cb=log_cb)
    by_idx = {i: (p, s) for i, p, s in listing}
    missing_meta = [i for i in wanted if i not in by_idx]
    if missing_meta:
        raise ValueError(f"أرقام ملفات غير موجودة داخل التورنت: {missing_meta}")

    present: List[Path] = []
    to_fetch: List[int] = []
    for i in wanted:
        rel, _size = by_idx[i]
        fp = out_path / rel
        ctrl = Path(str(fp) + ".aria2")
        if fp.is_file() and fp.stat().st_size > 1024 * 1024 and not ctrl.exists():
            present.append(fp)
        else:
            to_fetch.append(i)

    if log_cb:
        log_cb(f"🎯 تحميل انتقائي: اخترت {len(wanted)} ملفاً — {len(present)} محفوظ مسبقاً، {len(to_fetch)} سيُحمَّل الآن.")
        for i in to_fetch:
            mb = by_idx[i][1] / (1024 * 1024)
            log_cb(f"   ⬇ {by_idx[i][0]} ({mb:.0f} MB)")

    if to_fetch:
        target = None
        if torrent_file and os.path.isfile(torrent_file):
            target = torrent_file
        elif source_link and source_link.strip():
            target = source_link.strip()
        if not target:
            raise ValueError("لم يتم إدخال رابط تورنت للموسم.")
        _run_aria2(target, str(out_path), log_cb=log_cb, progress_cb=progress_cb, select_files=to_fetch)
        for i in to_fetch:
            rel, _size = by_idx[i]
            fp = out_path / rel
            ctrl = Path(str(fp) + ".aria2")
            if fp.is_file() and fp.stat().st_size > 1024 * 1024 and not ctrl.exists():
                present.append(fp)

    if not present:
        raise FileNotFoundError("لم يكتمل تحميل أي من الملفات المنتقاة — راجع السجل.")
    missing = [i for i in wanted if not any((out_path / by_idx[i][0]) == p for p in present)]
    if missing and log_cb:
        names = ", ".join(Path(by_idx[i][0]).name for i in missing)
        log_cb(f"⚠️ ملفات لم تكتمل بعد (قد تحتاج إعادة تشغيل لاستكمالها): {names}")
    present.sort(key=episode_sort_key)
    return present


def download_season_batch(
    source_link: Optional[str],
    torrent_file: Optional[str],
    output_dir: str,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[ProgressCallback] = None,
    select_files: Optional[List[int]] = None,
) -> List[Path]:
    """Download a whole season/batch torrent and return every episode video in episode order.

    A link may contain one episode or several seasons; all videos found are returned,
    sorted by the episode number extracted from each filename. Reuses the completed
    download on later runs (resume-safe). Pass select_files (1-based torrent indices)
    to download only those episodes; everything else in the torrent is left untouched.
    """
    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    if select_files:
        return _download_selected_files(
            source_link, torrent_file, out_path, sorted(set(select_files)), log_cb, progress_cb
        )

    cached = collect_episode_videos(out_path)
    if cached:
        total_mb = sum(p.stat().st_size for p in cached) / (1024 * 1024)
        if log_cb:
            log_cb(f"⚡ الموسم محفوظ مسبقاً بالكامل ({len(cached)} ملف فيديو، {total_mb:.0f} MB) — تم تخطي التحميل!")
        if progress_cb:
            progress_cb(100.0, "محفوظ مسبقاً على السيرفر ⚡", f"{len(cached)} حلقة · {total_mb:.0f} MB")
        return cached

    target = None
    if torrent_file and os.path.isfile(torrent_file):
        target = torrent_file
    elif source_link and source_link.strip():
        target = source_link.strip()
    if not target:
        raise ValueError("لم يتم إدخال رابط تورنت للموسم.")

    _run_aria2(target, output_dir, log_cb=log_cb, progress_cb=progress_cb)

    vids = collect_episode_videos(out_path)
    if not vids:
        raise FileNotFoundError(f"لم يتم العثور على ملفات فيديو داخل {output_dir}")
    if log_cb:
        log_cb(f"✓ اكتمل تحميل الدفعة: {len(vids)} حلقة بالترتيب:")
        for v in vids:
            ep = extract_episode_number(v.name)
            log_cb(f"   • حلقة {ep if ep is not None else '?'} ← {v.name}")
    if progress_cb:
        progress_cb(100.0, "اكتمل تحميل الدفعة 100% ✓", f"{len(vids)} حلقة")
    return vids


def _escape_ffmpeg_path(path: str) -> str:
    return path.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


_NVENC_CAPS: Dict[str, set] = {}


def _has_nvenc(codec: str) -> bool:
    res = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True)
    return codec in (res.stdout or "")


def _nvenc_opts(codec: str) -> set:
    """Return the set of AVOptions this ffmpeg build's NVENC encoder supports (for safe flag gating)."""
    if codec not in _NVENC_CAPS:
        res = subprocess.run(
            ["ffmpeg", "-hide_banner", "-h", f"encoder={codec}"],
            capture_output=True, text=True,
        )
        _NVENC_CAPS[codec] = set((res.stdout or "").split())
    return _NVENC_CAPS[codec]


def _parse_hms(val: str) -> float:
    try:
        parts = val.strip().split(":")
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    except Exception:
        pass
    return 0.0


def probe_audio_codec(video_path: str) -> str:
    """اسم كوديك أول تراك صوتي ('' لو مفيش صوت أو فشل الفحص)."""
    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=codec_name", "-of", "csv=p=0", video_path],
            capture_output=True, text=True, timeout=30,
        )
        out = (res.stdout or "").strip()
        return out.splitlines()[0].strip().lower() if out else ""
    except Exception:
        return ""


def extract_card_frame(video_path: str, frac: float = 0.5, width: int = 480) -> str:
    """إطار JPEG واحد (base64) من الفيديو عند نسبة frac من مدته — لصور كروت التقدم.
    بيرجع '' لو الفشل لأي سبب (مفيش فشل صامت في اللوج هنا لأن الاستدعاء متكرر)."""
    try:
        _, _, _, dur = probe_video_info(video_path)
        t = max(0.5, float(dur or 0.0) * max(0.02, min(0.98, float(frac))))
        res = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", video_path,
             "-frames:v", "1", "-vf", f"scale={width}:-2", "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
            capture_output=True, timeout=30,
        )
        if res.returncode == 0 and res.stdout:
            return base64.b64encode(res.stdout).decode("ascii")
    except Exception:
        pass
    return ""


def compute_auto_target_kbps(size_bytes: int, duration_s: float, width: int, height: int) -> int:
    """معدل الفيديو المستهدف (kbps) بجودة عالية وحادة قريبة من الأصل (بدون تضخم مبالغ فيه).

    الفيديو ≈ 92% من معدل الأصلي الإجمالي (مع ترك هامش للصوت والـ container)،
    وبحد أقصى 3600k للـ 1080p عشان ملفات الأنمي السريعة تطلع حادة جداً (~550–680MB).
    """
    if duration_s <= 0 or size_bytes <= 0:
        return 0
    total_bps = size_bytes * 8 / duration_s
    video_bps = total_bps * 0.92
    pixels = max(1, (width or 1920) * (height or 1080))
    scale = pixels / (1920 * 1080)
    floor_kbps = max(500, int(1350 * scale))
    ceil_kbps = max(1050, int(3600 * scale))
    return min(ceil_kbps, max(floor_kbps, int(video_bps // 1000)))


def burn_and_compress_native(
    video_path: str,
    ass_path: str,
    output_path: str,
    fonts_dir: str,
    codec: str = "h264_nvenc",
    cq: int = 23,
    preset: str = "p6",
    x265_preset: str = "slow",
    audio_bitrate: str = "160k",
    target_kbps: int = 0,
    logo_path: str = "",
    logo_position: str = "top-right",
    logo_opacity: float = 0.47,
    logo_scale: float = 0.115,
    scale_height: int = 0,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[ProgressCallback] = None,
) -> str:
    """Single-pass NVENC burn: responsive ASS subtitles burned + compressed to MP4.
    When logo_path exists, the logo is overlaid (scaled, opacity-adjusted) in the chosen
    corner, subtitles burned on top. Optional scale_height downscales after burning."""
    if ass_path:
        verify_required_fonts(fonts_dir)
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    ass_filter = (
        f"ass='{_escape_ffmpeg_path(os.path.abspath(ass_path))}':fontsdir='{_escape_ffmpeg_path(os.path.abspath(fonts_dir))}'"
        if ass_path
        else ""
    )
    vf_parts: List[str] = []
    if ass_filter:
        vf_parts.append(ass_filter)
    if scale_height and int(scale_height) > 0:
        vf_parts.append(f"scale=-2:{int(scale_height)}")

    requested = codec
    if requested == "libx265" and log_cb:
        log_cb("وضع أصغر حجم: x265 على المعالج (preset slow) — أبطأ بكثير من كرت الشاشة.")
    if requested == "hevc_nvenc" and log_cb:
        log_cb("🎞️ وضع HEVC 10-bit (Main10): أعلى جودة في أقل حجم — بيشتغل على أي جهاز بيفك HEVC.")

    # الصوت: نسخ كما هو (بدون إعادة ضغط) لو متوافق مع MP4، وإلا AAC مع سطر في اللوج
    MP4_SAFE_AUDIO = {"aac", "mp3", "mp2", "ac3", "eac3", "opus", "flac", "alac"}
    if (audio_bitrate or "").strip().lower() == "copy":
        src_audio = probe_audio_codec(video_path)
        if src_audio and src_audio not in MP4_SAFE_AUDIO:
            if log_cb:
                log_cb(f"⚠️ الصوت الأصلي ({src_audio}) مش مضمون داخل MP4 — هيتم تحويله AAC 160k بدل النسخ.")
            a_args = ["-c:a", "aac", "-b:a", "160k"]
        else:
            a_args = ["-c:a", "copy"]
            if log_cb:
                log_cb(f"🎵 الصوت هيتنسخ زي ما هو بدون إعادة ضغط{f' ({src_audio})' if src_audio else ''}.")
    else:
        a_args = ["-c:a", "aac", "-b:a", audio_bitrate]

    def _build_v_args(eng: str) -> List[str]:
        if eng.endswith("_nvenc"):
            hevc10 = eng == "hevc_nvenc"
            slow_two_pass = str(preset or "p5").strip().lower() in ("p5", "p6", "p7")
            if target_kbps:
                # سقف مرن +18% في مشاهد الأكشن مع حد qmax=32 للحفاظ على حدة الخطوط والتفاصيل
                v = [
                    "-c:v", eng, "-preset", preset, "-rc", "vbr",
                    "-b:v", f"{target_kbps}k",
                    "-maxrate", f"{int(target_kbps * 1.18)}k",
                    "-bufsize", f"{int(target_kbps * 1.6)}k",
                    "-qmin", "16", "-qmax", "32",
                    "-spatial-aq", "1", "-temporal-aq", "1",
                    "-pix_fmt", "p010le" if hevc10 else "yuv420p",
                ]
            else:
                v = [
                    "-c:v", eng, "-preset", preset, "-rc", "vbr",
                    "-cq", str(cq), "-b:v", "0",
                    "-spatial-aq", "1", "-temporal-aq", "1",
                    "-pix_fmt", "p010le" if hevc10 else "yuv420p",
                ]
            caps = _nvenc_opts(eng)
            if slow_two_pass and "-multipass" in caps:
                v += ["-multipass", "fullres"]
            if "-bf" in caps:
                v += ["-bf", "3"]
            if slow_two_pass and "-rc-lookahead" in caps:
                v += ["-rc-lookahead", "20"]
            if "-tune" in caps:
                v += ["-tune", "hq"]
            if eng == "hevc_nvenc":
                v += ["-profile:v", "main10", "-tag:v", "hvc1"]
            return v
        if eng == "libx265":
            # بلا أي كاب على الأنظمة: x265 بيبني pool بكل أنوية المعالج تلقائياً
            base = ["-c:v", "libx265", "-preset", x265_preset, "-pix_fmt", "yuv420p"]
            if target_kbps:
                base += ["-b:v", f"{target_kbps}k",
                         "-maxrate", f"{int(target_kbps * 1.15)}k",
                         "-bufsize", f"{int(target_kbps * 1.5)}k"]
            else:
                base += ["-crf", str(cq)]
            return base + ["-x265-params", "aq-mode=3", "-tag:v", "hvc1"]
        if target_kbps:
            return ["-c:v", "libx264", "-preset", "veryfast",
                    "-b:v", f"{target_kbps}k",
                    "-maxrate", f"{int(target_kbps * 1.15)}k",
                    "-bufsize", f"{int(target_kbps * 1.5)}k",
                    "-pix_fmt", "yuv420p"]
        return ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(cq), "-pix_fmt", "yuv420p"]

    # سلسلة البدائل: فك تشفير كرت الشاشة أولاً ثم بدون hwaccel ثم المعالج.
    if requested.endswith("_nvenc"):
        chain = [requested]
        if requested != "h264_nvenc":
            chain.append("h264_nvenc")
        chain.append("libx265" if ("hevc" in requested or "x265" in requested) else "libx264")
    else:
        chain = [requested]
    attempts: List[Tuple[str, bool]] = []
    for eng in chain:
        if eng.endswith("_nvenc"):
            if not _has_nvenc(eng):
                if log_cb:
                    log_cb(f"⚠️ نسخة ffmpeg على الجهاز ده من غير {eng} — هتخطاه وأجرب البديل.")
                continue
            attempts.append((eng, True))
            attempts.append((eng, False))
        else:
            attempts.append((eng, False))
    if not attempts:
        attempts = [("libx264", False)]

    vw_, vh_, _, total_dur = probe_video_info(video_path)

    use_logo = bool(logo_path and os.path.isfile(logo_path))
    if use_logo:
        op = min(1.0, max(0.05, float(logo_opacity)))
        sc = min(0.5, max(0.03, float(logo_scale)))
        logo_w = max(16, round(vw_ * sc)) if vw_ > 0 else 160
        x_margin = max(8, round(vw_ * 0.0125)) if vw_ > 0 else 24
        y_margin = max(8, round(vh_ * 0.061)) if vh_ > 0 else 66
        pos = (logo_position or "top-right").strip().lower()
        x_expr = str(x_margin) if "left" in pos else f"W-w-{x_margin}"
        y_expr = str(y_margin) if "top" in pos else f"H-h-{y_margin}"
        scale_tail = f",scale=-2:{int(scale_height)}" if (scale_height and int(scale_height) > 0) else ""
        fc = (
            f"[1:v]format=rgba,scale={logo_w}:-1,colorchannelmixer=aa={op:.2f}[logo];"
            f"[0:v][logo]overlay={x_expr}:{y_expr}"
            + (f"[vt];[vt]{ass_filter}{scale_tail}[vout]" if ass_filter else f"{scale_tail}[vout]")
        )
        if log_cb:
            log_cb(
                f"[logo] حرق اللوجو ({Path(logo_path).name}): الركن {pos}"
                f" · شفافية {int(op * 100)}% · عرض {logo_w}px"
            )

    PROGRESS_KEYS = (
        "frame=", "fps=", "stream_", "bitrate=", "total_size=",
        "out_time", "dup_frames=", "drop_frames=", "speed=", "progress=",
    )
    last_tail: List[str] = []
    ok = False
    for attempt_i, (eng, use_hwdec) in enumerate(attempts):
        v_args = _build_v_args(eng)
        if (eng != requested or attempt_i > 0) and log_cb and not (eng == requested and not use_hwdec):
            log_cb(f"🔄 المحرك المطلوب ({requested}) مش متاح أو فشل — هكمل بـ {eng}.")
        in_flags = ["-hwaccel", "cuda"] if use_hwdec else []
        if use_logo:
            cmd = [
                "ffmpeg", "-y", *in_flags, "-i", video_path, "-i", logo_path,
                "-filter_complex", fc,
                "-map", "[vout]", "-map", "0:a?", *v_args,
                *a_args,
                "-movflags", "+faststart",
                "-progress", "pipe:1",
                output_path,
            ]
        else:
            cmd = [
                "ffmpeg", "-y", *in_flags, "-i", video_path,
                *(["-vf", ",".join(vf_parts)] if vf_parts else []), *v_args,
                *a_args,
                "-movflags", "+faststart",
                "-progress", "pipe:1",
                output_path,
            ]

        if log_cb:
            log_cb(f"[ffmpeg] بدء الترميز لـ {Path(output_path).name} ({v_args[1]})...")
        if progress_cb:
            progress_cb(0.5, f"تشغيل محرك {v_args[1]}...", Path(output_path).name)

        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        assert proc.stdout is not None

        tail: List[str] = []
        pstate: Dict[str, str] = {}
        last_log_t = 0.0

        for line in proc.stdout:
            clean = line.strip()
            if not clean:
                continue
            if clean.startswith(PROGRESS_KEYS) and "=" in clean:
                k, v = clean.split("=", 1)
                pstate[k.strip()] = v.strip()
                if k.strip() == "progress":
                    cur_sec = _parse_hms(pstate.get("out_time", "00:00:00"))
                    fps_v = pstate.get("fps", "0")
                    spd_v = pstate.get("speed", "—")
                    sz_mb = int(pstate.get("total_size", "0") or "0") / (1024 * 1024)
                    pct = min(99.8, (cur_sec / total_dur) * 100.0) if total_dur > 0 else 50.0
                    spd_num = 0.0
                    try:
                        spd_num = float(spd_v.replace("x", "").strip())
                    except Exception:
                        pass
                    eta_txt = "—"
                    if total_dur > 0 and spd_num > 0.05:
                        rem = max(0, int((total_dur - cur_sec) / spd_num))
                        eta_txt = f"{rem // 60:02d}:{rem % 60:02d}"
                    cm, cs = divmod(int(cur_sec), 60)
                    tm, ts = divmod(int(total_dur), 60)
                    if progress_cb:
                        progress_cb(
                            pct,
                            f"السرعة: {spd_v} · {fps_v} fps · المتبقي: {eta_txt}",
                            f"{cm:02d}:{cs:02d} / {tm:02d}:{ts:02d} · {sz_mb:.1f} MB",
                        )
                    now_t = time.monotonic()
                    if log_cb and (now_t - last_log_t >= 8.0):
                        last_log_t = now_t
                        log_cb(f"[ffmpeg] {pct:.1f}% | السرعة: {spd_v} | الحجم: {sz_mb:.1f} MB | المتبقي: {eta_txt}")
            else:
                tail.append(clean)
                if len(tail) > 25:
                    tail.pop(0)

        if proc.wait() == 0:
            ok = True
            break
        last_tail = tail
        if log_cb:
            log_cb(f"⚠️ محاولة {eng} فشلت (كود {proc.returncode}). آخر سطور ffmpeg:")
            for tl in tail[-6:]:
                log_cb(f"    {tl}")
        if os.path.exists(output_path):
            try:
                os.remove(output_path)
            except OSError:
                pass

    if not ok:
        raise RuntimeError("FFmpeg failed:\n" + "\n".join(last_tail[-10:]))

    orig_mb = os.path.getsize(video_path) / (1024 * 1024)
    new_mb = os.path.getsize(output_path) / (1024 * 1024)
    if progress_cb:
        progress_cb(100.0, "اكتمل الترميز 100% ✓", f"{orig_mb:.1f} MB → {new_mb:.1f} MB")
    if log_cb:
        log_cb(f"[ffmpeg] اكتمل بنجاح: {orig_mb:.1f} MB -> {new_mb:.1f} MB ({output_path})")
    return output_path



def burn_episode(
    video_path: str, ass_path: str, output_path: str, fonts_dir: str,
    codec: str = "h264_nvenc", preset: str = "p6",
    x265_preset: str = "slow", audio_bitrate: str = "160k",
    logo_path: str = "", logo_position: str = "top-right",
    logo_opacity: float = 0.47, logo_scale: float = 0.115,
    log_cb=None, progress_cb=None,
) -> str:
    """حرق الترجمة واللوجو بحجم تلقائي قريب من الأصلي — الملف المحروق هو الناتج النهائي (مفيش مرحلة ضغط منفصلة)."""
    if not ass_path or not Path(ass_path).is_file():
        raise ValueError("ملف الترجمة مطلوب لمرحلة الحرق الأساسية.")
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    token = str(time.time_ns())
    burn = out.with_name(out.stem + ".burned." + token + ".mp4")
    burn_tmp = out.with_name(out.stem + ".burning." + token + ".mp4")
    def log(message):
        if log_cb:
            log_cb(message)
    def progress(stage, start, scale):
        def emit(pct, metric, detail):
            if progress_cb:
                progress_cb(start + pct * scale, stage + " · " + metric, detail)
        return emit
    free = shutil.disk_usage(out.parent).free
    if free < 256 * 1024 * 1024:
        raise OSError("المساحة أقل من 256MB. فضّي مساحة قبل الحرق.")
    if free < Path(video_path).stat().st_size * 4:
        log("⚠️ مساحة العمل قليلة بالنسبة لحجم المصدر. الحرق عالي الجودة ممكن يكبر الحجم؛ التقدير مش ضمان.")
    target_kbps = 0
    src_size = 0
    try:
        src_size = Path(video_path).stat().st_size
        vw, vh, _, src_dur = probe_video_info(video_path)
        target_kbps = compute_auto_target_kbps(src_size, src_dur, vw, vh)
    except Exception:
        target_kbps = 0
    if target_kbps:
        log(f"🔥 BURN · حرق الترجمة واللوجو بحجم متوازن (<= الأصلي): فيديو ~{target_kbps}k بت/ث ({codec}/{preset}).")
    else:
        log("🔥 BURN · حرق الترجمة واللوجو بجودة 23 (تعذر حساب معدل المصدر).")
    try:
        burn_and_compress_native(video_path, ass_path, str(burn_tmp), fonts_dir,
            codec=codec, cq=23, preset=preset, x265_preset=x265_preset,
            audio_bitrate="copy", target_kbps=target_kbps, logo_path=logo_path, logo_position=logo_position,
            logo_opacity=logo_opacity, logo_scale=logo_scale, log_cb=log_cb,
            progress_cb=progress("BURN · الحرق", 0, 0.95))
        report = qc_burned_episode(video_path, str(burn_tmp), log_cb=log_cb)
        if not report.get("ok"):
            raise RuntimeError("فحص الملف المحروق فشل؛ الملف المؤقت محفوظ: " + str(burn_tmp))
        os.replace(burn_tmp, burn)
        os.replace(burn, out)
        try:
            if src_size > 0 and out.stat().st_size > src_size * 1.30:
                log(f"⚠️ الملف الناتج ({out.stat().st_size // (1024*1024)}MB) عدّى 130% من حجم الأصل ({src_size // (1024*1024)}MB). لو ده اتكرر بلّغ المطور.")
        except Exception:
            pass
        if progress_cb:
            progress_cb(100, "اكتمل الحرق", out.name)
        return str(out)
    except BaseException:
        if burn.exists():
            log("⚠️ الملف المحروق السليم محفوظ للاسترجاع: " + str(burn))
        raise


def transcode_burned_variant(
    burned_video_path: str,
    output_path: str,
    target_height: int,
    codec: str = "hevc_nvenc",
    cq: int = 25,
    preset: str = "p6",
    x265_preset: str = "slow",
    audio_bitrate: str = "copy",
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[ProgressCallback] = None,
) -> str:
    """Create a lower-resolution copy (e.g. 720p or 480p) directly from the burned 1080p MP4."""
    src = Path(burned_video_path)
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    _, src_h, _, src_dur = probe_video_info(str(src))
    if src_h and int(target_height) >= int(src_h) - 20:
        raise ValueError(f"المصدر ({src_h}p) مش أعلى من الجودة المطلوبة ({target_height}p).")

    tmp_out = out.with_name(f"{out.stem}.transcoding.{time.time_ns()}.mp4")
    fast_codec = "h264_nvenc" if str(codec).endswith("_nvenc") and _has_nvenc("h264_nvenc") else codec
    fast_preset = "p5" if str(fast_codec).endswith("_nvenc") else preset
    try:
        base_kbps = int((src.stat().st_size * 8 / max(1.0, src_dur)) * 0.92 // 1000) if src_dur > 0 else 2800
    except Exception:
        base_kbps = 2800
    if int(target_height) <= 480:
        v_target = max(500, min(900, int(base_kbps * 0.34)))
        v_audio = "112k"
    else:
        v_target = max(950, min(1700, int(base_kbps * 0.56)))
        v_audio = "128k"
    if log_cb:
        log_cb(f"🎞️ إنشاء نسخة {target_height}p ({v_target}k · {fast_codec}/{fast_preset}) من {src.name}...")
    try:
        burn_and_compress_native(
            video_path=str(src),
            ass_path="",
            output_path=str(tmp_out),
            fonts_dir="",
            codec=fast_codec,
            cq=int(cq),
            preset=fast_preset,
            x265_preset=x265_preset,
            audio_bitrate=v_audio,
            target_kbps=v_target,
            logo_path="",
            scale_height=int(target_height),
            log_cb=log_cb,
            progress_cb=progress_cb,
        )
        _, new_h, _, new_dur = probe_video_info(str(tmp_out))
        if new_h <= 0 or (src_dur > 5 and new_dur < src_dur * 0.85):
            raise RuntimeError(f"فشل التحقق من ملف {target_height}p الناتج (المدة {new_dur:.1f}s من {src_dur:.1f}s).")
        os.replace(tmp_out, out)
        return str(out)
    except BaseException:
        if tmp_out.exists():
            try:
                tmp_out.unlink()
            except OSError:
                pass
        raise


def make_browser_preview(
    video_path: str,
    output_path: str,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[ProgressCallback] = None,
) -> str:
    """Fast browser-playable copy (H.264/AAC mp4) of a finished episode for the
    Gradio preview player, so the player never triggers Gradio's own slow CPU
    re-encode of the HEVC master. Tries h264_nvenc (GPU) first and falls back to
    libx264 veryfast on CPU. Returns output_path; raises only if both attempts fail."""
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    _, _, _, total_dur = probe_video_info(video_path)

    attempts: List[Tuple[str, List[str]]] = []
    if _has_nvenc("h264_nvenc"):
        attempts.append(("h264_nvenc", [
            "-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "28", "-b:v", "0",
            "-pix_fmt", "yuv420p",
        ]))
    attempts.append(("libx264", [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p",
    ]))

    PROGRESS_KEYS = (
        "frame=", "fps=", "stream_", "bitrate=", "total_size=",
        "out_time", "dup_frames=", "drop_frames=", "speed=", "progress=",
    )
    last_err = ""
    for engine, v_args in attempts:
        cmd = [
            "ffmpeg", "-y", "-i", video_path,
            "-map", "0:v:0", "-map", "0:a:0?",
            *v_args,
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            "-progress", "pipe:1",
            output_path,
        ]
        if log_cb:
            log_cb(f"[preview] تجهيز نسخة معاينة سريعة للمتصفح بمحرك {engine}...")
        if progress_cb:
            progress_cb(0.5, f"تشغيل محرك {engine} للمعاينة...", Path(output_path).name)

        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        assert proc.stdout is not None
        tail: List[str] = []
        pstate: Dict[str, str] = {}
        last_log_t = 0.0
        for line in proc.stdout:
            clean = line.strip()
            if not clean:
                continue
            if clean.startswith(PROGRESS_KEYS) and "=" in clean:
                k, v = clean.split("=", 1)
                pstate[k.strip()] = v.strip()
                if k.strip() == "progress":
                    cur_sec = _parse_hms(pstate.get("out_time", "00:00:00"))
                    spd_v = pstate.get("speed", "—")
                    pct = min(99.8, (cur_sec / total_dur) * 100.0) if total_dur > 0 else 50.0
                    if progress_cb:
                        progress_cb(pct, f"معاينة {engine} · السرعة: {spd_v}", Path(output_path).name)
                    now_t = time.monotonic()
                    if log_cb and (now_t - last_log_t >= 8.0):
                        last_log_t = now_t
                        log_cb(f"[preview] {pct:.1f}% | السرعة: {spd_v}")
            else:
                tail.append(clean)
                if len(tail) > 25:
                    tail.pop(0)
        if proc.wait() == 0 and os.path.isfile(output_path) and os.path.getsize(output_path) > 0:
            src_mb = os.path.getsize(video_path) / (1024 * 1024)
            pv_mb = os.path.getsize(output_path) / (1024 * 1024)
            if progress_cb:
                progress_cb(100.0, "نسخة المعاينة جاهزة ✓", f"{pv_mb:.0f} MB · {engine}")
            if log_cb:
                log_cb(f"[preview] نسخة المعاينة جاهزة: {src_mb:.1f} MB -> {pv_mb:.1f} MB ({engine})")
            return output_path
        last_err = "\n".join(tail[-8:])
        if log_cb:
            log_cb(f"[preview] محرك {engine} لم ينجح — تجربة بديل أبطأ...")
    raise RuntimeError("تعذر تجهيز نسخة المعاينة:\n" + last_err)


def upload_to_rclone(
    local_file: str,
    remote_name: str,
    folder_path: str = "Runpod_Anime",
    generate_link: bool = True,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[ProgressCallback] = None,
) -> str:
    fname = os.path.basename(local_file)
    dest_dir = f"{remote_name.strip().rstrip(':')}:{folder_path.strip().strip('/')}"
    dest_file = f"{dest_dir}/{fname}"
    if progress_cb:
        progress_cb(1.0, f"بدء الرفع إلى {remote_name}...", fname)

    proc = subprocess.Popen(
        ["rclone", "copy", local_file, dest_dir, "--stats=1s", "--stats-one-line", "-v"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
    )
    assert proc.stdout is not None
    tail: List[str] = []
    last_log_t = 0.0
    for line in proc.stdout:
        clean = line.strip()
        if not clean:
            continue
        tail.append(clean)
        if len(tail) > 15:
            tail.pop(0)
        pct_m = re.search(r"(\d+(?:\.\d+)?)%", clean)
        if pct_m:
            pct = float(pct_m.group(1))
            spd_m = re.search(r"([\d.]+\s*\w+B/s)", clean)
            eta_m = re.search(r"ETA\s*([^\s,]+)", clean)
            spd = spd_m.group(1) if spd_m else "—"
            eta = eta_m.group(1) if eta_m else "—"
            if progress_cb:
                progress_cb(pct, f"السرعة: {spd} · المتبقي: {eta}", fname)
            now_t = time.monotonic()
            if log_cb and (now_t - last_log_t >= 6.0):
                last_log_t = now_t
                log_cb(f"[rclone:{remote_name}] {pct:.0f}% | {spd} | ETA {eta}")

    if proc.wait() != 0:
        raise RuntimeError(f"Rclone upload to {remote_name} failed:\n" + "\n".join(tail[-6:]))

    if progress_cb:
        progress_cb(100.0, f"اكتمل الرفع على {remote_name} ✓", fname)

    if generate_link:
        link_res = subprocess.run(["rclone", "link", dest_file], capture_output=True, text=True)
        if link_res.returncode == 0 and link_res.stdout.strip():
            return link_res.stdout.strip()
    return dest_file


def upload_to_doodstream(
    local_file: str,
    api_key: str,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[ProgressCallback] = None,
) -> Dict[str, str]:
    key = api_key.strip()
    if not key:
        raise ValueError("يرجى إدخال مفتاح DoodStream API Key.")

    req = urllib.request.Request(f"https://doodapi.co/api/upload/server?key={key}", headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        server_data = json.loads(resp.read().decode("utf-8"))
    if server_data.get("status") != 200 or not server_data.get("result"):
        raise RuntimeError(f"DoodStream server error: {server_data}")

    upload_url = f"{server_data['result']}?{key}"
    fname = os.path.basename(local_file)
    if log_cb:
        log_cb(f"[DoodStream] جاري رفع {fname}...")
    if progress_cb:
        progress_cb(1.0, "جاري الرفع على سيرفر DoodStream...", fname)

    proc = subprocess.Popen(
        ["curl", "--no-buffer", "-#", "-X", "POST", "-F", f"api_key={key}", "-F", f"file=@{local_file}", upload_url],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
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
                        progress_cb(pct, "رفع مباشر إلى DoodStream", fname)

    t_out.join()
    if proc.wait() != 0:
        raise RuntimeError(f"DoodStream curl error: {buf[-300:]}")

    raw_json = b"".join(out_chunks).decode("utf-8", errors="replace")
    data = json.loads(raw_json or "{}")
    if data.get("status") != 200 or not data.get("result"):
        raise RuntimeError(f"DoodStream API error: {data}")

    if progress_cb:
        progress_cb(100.0, "اكتمل الرفع على DoodStream ✓", fname)

    item = data["result"][0] if isinstance(data["result"], list) else data["result"]
    code = item.get("filecode", "")
    return {
        "filecode": code,
        "watch_url": item.get("download_url") or f"https://doodstream.com/d/{code}",
        "embed_url": item.get("protected_embed") or f"https://doodstream.com/e/{code}",
    }



def rclone_remote_configured(remote_name: str) -> bool:
    """True when `rclone listremotes` shows the named remote (e.g. gdrive:)."""
    try:
        res = subprocess.run(
            ["rclone", "listremotes"], capture_output=True, text=True, timeout=20
        )
        want = remote_name.strip().rstrip(":") + ":"
        return want in res.stdout.split()
    except Exception:
        return False


def drive_download_file(
    remote_name: str,
    folder_path: str,
    fname: str,
    local_path: str,
    log_cb: Optional[Callable[[str], None]] = None,
) -> bool:
    """Best-effort restore of one file from Drive. Never raises; False when absent.

    Uses --ignore-existing so a newer local file (same pod) is never overwritten.
    """
    src = f"{remote_name.strip().rstrip(':')}:{folder_path.strip().strip('/')}/{fname}"
    try:
        Path(local_path).parent.mkdir(parents=True, exist_ok=True)
        res = subprocess.run(
            ["rclone", "copyto", src, local_path, "--ignore-existing"],
            capture_output=True, text=True, timeout=300,
        )
        ok = res.returncode == 0 and Path(local_path).is_file()
        if ok and log_cb:
            log_cb(f"☁️ تم استرجاع {fname} من Google Drive.")
        return ok
    except Exception as exc:
        if log_cb:
            log_cb(f"⚠️ تعذر استرجاع {fname} من Drive ({exc})")
        return False

def qc_burned_episode(
    source_path: str,
    output_path: str,
    ass_path: str = "",
    expected_lines: int = 0,
    qc_dir: str = "",
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[ProgressCallback] = None,
) -> Dict[str, object]:
    """Post-burn QC: output exists and is sizable, duration matches source,
    3 sample frames extracted for review, ASS dialogue count vs translation count."""
    def log(m: str) -> None:
        if log_cb:
            log_cb(m)

    def prog(pct: float, stage: str, detail: str = "") -> None:
        if progress_cb:
            try:
                progress_cb(pct, stage, detail)
            except Exception:
                pass

    report: Dict[str, object] = {"ok": True, "issues": []}

    def issue(msg: str) -> None:
        report["ok"] = False
        report["issues"].append(msg)  # type: ignore[attr-defined]
        log(f"⚠️ QC: {msg}")

    out = Path(output_path)
    name = out.name
    prog(8.0, "فحص الملف الناتج...", name)
    if not out.is_file() or out.stat().st_size < 256 * 1024:
        issue(f"الملف الناتج مفقود أو صغير بشكل غير طبيعي: {name}")

    size_mb = out.stat().st_size / (1024 * 1024) if out.is_file() else 0.0
    prog(30.0, "مطابقة المدة مع الأصل...", name)
    src_dur = out_dur = 0.0
    try:
        _, _, _, src_dur = probe_video_info(source_path)
        _, _, _, out_dur = probe_video_info(output_path)
        report["src_dur"] = src_dur
        report["out_dur"] = out_dur
        if src_dur > 0 and out_dur > 0 and abs(src_dur - out_dur) > max(2.0, src_dur * 0.01):
            issue(f"مدة الناتج ({out_dur:.1f}s) مختلفة عن الأصل ({src_dur:.1f}s)")
    except Exception as exc:
        log(f"⚠️ QC: تعذر فحص المدة ({exc})")

    prog(55.0, "استخراج لقطات المعاينة...", name)
    frames_ok = 0
    if qc_dir and out_dur > 0:
        try:
            Path(qc_dir).mkdir(parents=True, exist_ok=True)
            for i, frac in enumerate((0.1, 0.5, 0.9), 1):
                jpg = Path(qc_dir) / f"{out.stem}_qc{i}.jpg"
                subprocess.run(
                    ["ffmpeg", "-y", "-v", "error", "-ss", f"{out_dur * frac:.1f}",
                     "-i", str(out), "-frames:v", "1", "-q:v", "4", str(jpg)],
                    capture_output=True, timeout=90,
                )
                if jpg.is_file() and jpg.stat().st_size > 4096:
                    frames_ok += 1
                prog(55.0 + i * 10.0, f"لقطة معاينة {i}/3...", name)
            if frames_ok < 3:
                issue(f"تم استخراج {frames_ok}/3 لقطات معاينة فقط")
        except Exception as exc:
            log(f"⚠️ QC: تعذر استخراج لقطات المعاينة ({exc})")

    prog(88.0, "عد أسطر الحوار...", name)
    n_dlg = 0
    if ass_path and os.path.isfile(ass_path) and expected_lines:
        try:
            with open(ass_path, encoding="utf-8", errors="ignore") as fh:
                n_dlg = sum(1 for ln in fh if ln.startswith("Dialogue:"))
            report["ass_lines"] = n_dlg
            report["expected_lines"] = expected_lines
            # أحداث Dialogue أكثر من الترجمات أمر طبيعي مع التقسيم التتابعي للأسطر الطويلة؛
            # العيب الحقيقي هو أسطر ناقصة فقط
            if n_dlg < expected_lines - max(2, int(expected_lines * 0.02)):
                issue(f"أسطر الحوار في ASS ({n_dlg}) أقل من الأسطر المترجمة ({expected_lines}) — في أسطر ناقصة")
        except Exception as exc:
            log(f"⚠️ QC: تعذر عد أسطر ASS ({exc})")

    report["size_mb"] = round(size_mb, 1)
    report["frames"] = frames_ok
    if report["ok"]:
        log(
            f"✅ QC سليم لـ {name}: المدة {out_dur:.0f}s"
            + (f" (الأصل {src_dur:.0f}s)" if src_dur else "")
            + f" · الحجم {size_mb:.0f}MB"
            + (f" · الأسطر {n_dlg}/{expected_lines}" if expected_lines else "")
            + (f" · {frames_ok} لقطات معاينة" if frames_ok else "")
        )
    else:
        log(f"⚠️ QC لـ {name}: {len(report['issues'])} ملاحظة — راجع السجل")
    prog(
        100.0,
        "اكتمل الفحص ✓" if report["ok"] else "اكتمل الفحص مع ملاحظات ⚠️",
        f"{size_mb:.0f}MB · {name}",
    )
    return report



def make_season_quality_zips(
    series_dot: str,
    search_dirs: List[str],
    out_dir: str,
    qualities: Tuple[str, ...] = ("1080p", "720p", "480p"),
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[float, str, str], None]] = None,
) -> Dict[str, str]:
    """Pack finished season episodes into up to 3 separate .zip files (1080p, 720p, 480p)."""
    q_buckets: Dict[str, Dict[str, Path]] = {q: {} for q in qualities}
    skip_tags = ("_preview", ".burned.", ".burning.", ".compressing.", ".transcoding.")

    for d_str in search_dirs:
        d = Path(d_str)
        if not d.is_dir():
            continue
        for p in d.rglob("*.mp4"):
            if not p.is_file() or p.stat().st_size <= 1024 * 1024:
                continue
            if any(t in p.name for t in skip_tags):
                continue
            nl = p.name.lower()
            matched_q = ""
            if ".480p." in nl or "_480p" in nl:
                matched_q = "480p"
            elif ".720p." in nl or "_720p" in nl:
                matched_q = "720p"
            elif ".1080p." in nl or "_1080p" in nl:
                matched_q = "1080p"
            else:
                try:
                    _, vh, _, _ = probe_video_info(str(p))
                    matched_q = quality_token(vh)
                except Exception:
                    matched_q = ""
            if matched_q in q_buckets:
                prev = q_buckets[matched_q].get(p.name)
                if prev is None or p.stat().st_size >= prev.stat().st_size:
                    q_buckets[matched_q][p.name] = p

    non_empty = {
        q: sorted(files.values(), key=episode_sort_key)
        for q, files in q_buckets.items()
        if files
    }
    if not non_empty:
        raise FileNotFoundError("لا توجد حلقات MP4 (1080p/720p/480p) جاهزة لضغطها في ملفات ZIP.")

    # Never archive a single standalone episode inside a .zip
    if all(len(eps) <= 1 for eps in non_empty.values()):
        if log_cb:
            log_cb("ℹ️ حلقة واحدة فقط — تم إلغاء الضغط في ZIP (متاحة مباشرة بدون أرشفة).")
        if progress_cb:
            progress_cb(100.0, "حلقة واحدة — بدون ZIP ✓", series_dot or "Anime")
        return {}

    out_root = Path(out_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    safe_core = dotted_core(series_dot or "Anime") or "Anime"

    total_files = sum(len(v) for v in non_empty.values())
    done_files = 0
    results: Dict[str, str] = {}

    for q in qualities:
        eps = non_empty.get(q)
        if not eps:
            continue
        zip_name = f"{safe_core}.Complete.{q}.{BRAND_TAG}.zip"
        final_zip = out_root / zip_name
        tmp_zip = out_root / f".{zip_name}.{time.time_ns()}.tmp"
        size_gb = sum(f.stat().st_size for f in eps) / (1024 ** 3)
        if log_cb:
            log_cb(f"📦 إنشاء ZIP جودة {q}: {len(eps)} حلقة ({size_gb:.2f} GB) → {zip_name}")
        try:
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
                for idx, mp4 in enumerate(eps, 1):
                    zf.write(mp4, arcname=mp4.name)
                    done_files += 1
                    pct = min(99.5, (done_files / max(1, total_files)) * 100.0)
                    if progress_cb:
                        progress_cb(pct, f"ضغط {q} ({idx}/{len(eps)})", mp4.name)
            os.replace(tmp_zip, final_zip)
            results[q] = str(final_zip)
            if log_cb:
                final_mb = final_zip.stat().st_size / (1024 * 1024)
                log_cb(f"✅ اكتمل {zip_name} ({final_mb:.0f} MB)")
        except BaseException:
            if tmp_zip.exists():
                try:
                    tmp_zip.unlink()
                except OSError:
                    pass
            raise

    if progress_cb:
        progress_cb(100.0, f"تم إنشاء {len(results)} ملف ZIP للموسم ✓", safe_core)
    return results


# ═══ أرشفة الحلقات (RAR/7z) ═══

def find_archive_tool() -> Optional[str]:
    """rar لو موجود (أرشيف rar حقيقي)، وإلا 7z (WinRAR بيفتحه برضه)."""
    return shutil.which("rar") or shutil.which("7z") or shutil.which("7za")


def make_rar_archive(
    files: List[str],
    out_path: str,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[float, str, str], None]] = None,
) -> str:
    """يجمع ملفات في أرشيف واحد بوضع التخزين (بدون إعادة ضغط = سرعة النسخ).
    بيرجع مسار الأرشيف الفعلي (.rar مع rar أو .7z مع 7z)."""
    def log(m: str) -> None:
        if callable(log_cb):
            try:
                log_cb(m)
            except Exception:
                pass

    def prog(p: float, met: str, det: str = "") -> None:
        if callable(progress_cb):
            try:
                progress_cb(p, met, det)
            except Exception:
                pass

    tool = find_archive_tool()
    if not tool:
        raise RuntimeError("مفيش أداة أرشفة على البود — نفّذ: apt-get install -y rar p7zip-full")
    files = [f for f in files if os.path.isfile(f)]
    if not files:
        raise RuntimeError("مفيش ملفات للأرشفة.")

    out = Path(out_path)
    is_7z = os.path.basename(tool).startswith("7z")
    if is_7z:
        out = out.with_suffix(".7z")
    total = len(files)
    total_bytes = sum(os.path.getsize(f) for f in files)
    work_dir = os.path.dirname(os.path.abspath(files[0]))
    names = [os.path.basename(f) for f in files]

    if is_7z:
        cmd = [tool, "a", "-mx=0", "-y", str(out)] + names
    else:
        cmd = [tool, "a", "-m0", "-o+", str(out)] + names

    log(f"📦 بدء الأرشفة ({os.path.basename(tool)}) · {total} ملف · {total_bytes / 1048576:.0f} ميجا ← {out.name}")
    prog(1.0, f"0/{total} ملف", "أرشفة بدون إعادة ضغط")
    proc = subprocess.Popen(
        cmd, cwd=work_dir,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, errors="replace",
    )
    done = 0
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip()
        if not line:
            continue
        matched = next((n for n in names if n in line), None)
        if matched:
            done += 1
            log(f"   ➕ {matched}")
            prog(min(99.0, done * 100.0 / total), f"{done}/{total} ملف", "أرشفة بدون إعادة ضغط")
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"أداة الأرشفة فشلت (كود {rc}) — راجع السجل.")
    if not out.is_file() or out.stat().st_size == 0:
        raise RuntimeError("الأرشيف ما اتعملش — راجع السجل.")
    size_mb = out.stat().st_size / 1048576
    log(f"✅ الأرشيف جاهز: {out.name} ({size_mb:.0f} ميجا، {total} ملف)")
    prog(100.0, "اكتمل الأرشيف ✓", f"{out.name} · {size_mb:.0f}MB")
    return str(out)


# ═══ تسمية الإخراج ببراند الأداة ═══

BRAND_TAG = "[Animerza]"

_NAME_JUNK_RE = re.compile(
    r"(?i)\b(1080p|720p|480p|2160p|4k|x264|x265|h\.?264|h\.?265|hevc|av1|avc|aac[0-9.]*|flac|opus|mp3|"
    r"10bit|8bit|web[- ]?dl|webrip|bdrip|blu[- ]?ray|hdtv|dvd|dual[- ]?audio|multi[- ]?subs?|"
    r"multiple subtitle|proper|repack|subbed|dubbed|raw|batch|ddp[0-9.]*|dd\+|dts|truehd|atmos|5\.1|2\.0)\b"
)
_SE_TOKEN_RE = re.compile(r"(?i)S(\d{1,2})\s*E(\d{1,4})")
_SEASON_WORD_RE = re.compile(r"(?i)\bseason\s*(\d{1,2})\b")
_EPISODE_WORD_RE = re.compile(r"(?i)\b(?:episode|ep)\s*(\d{1,4})\b")


def magnet_display_name(link: str) -> str:
    """اسم العرض dn= من رابط ماجنت (فوري، بدون شبكة)."""
    m = re.search(r"[?&]dn=([^&]+)", link or "")
    if not m:
        return ""
    try:
        import urllib.parse as _up
        return _up.unquote_plus(m.group(1)).strip()
    except Exception:
        return m.group(1).strip()


def dotted_core(name: str) -> str:
    """يفضّل الفواصل بنقط: 'Black Clover S02E09' ← 'Black.Clover.S02E09'."""
    s = re.sub(r"[\s_]+", ".", (name or "").strip())
    s = re.sub(r"[^\w.\-\[\]]+", "", s)
    s = re.sub(r"\.{2,}", ".", s).strip(".")
    return s


def branded_stem(core: str, quality: str = "") -> str:
    """الاسم النهائي بدون امتداد: Core.1080p.[Animerza]"""
    c = dotted_core(core)
    if quality:
        c = f"{c}.{quality}"
    return f"{c}.{BRAND_TAG}"


def quality_token(height: int) -> str:
    if not height:
        return ""
    if height >= 2000:
        return "2160p"
    if height >= 1000:
        return "1080p"
    if height >= 700:
        return "720p"
    if height >= 400:
        return "480p"
    return f"{int(height)}p"


def clean_torrent_title(raw: str) -> Dict[str, Any]:
    """ينضّف اسم تورنت/ملف فانساب ← {series, season, episode, core} بنقط.
    مثال: '[SubsPlease] Black Clover S02 - 09 (1080p) [ABC123].mkv' ← Black.Clover.S02E09"""
    stem = Path((raw or "").strip()).stem
    s = re.sub(r"\[[^\]]*\]", " ", stem)
    s = re.sub(r"\([^)]*\)", " ", s)
    s = s.replace("_", " ")
    season: Optional[int] = None
    episode: Optional[int] = None
    m = _SE_TOKEN_RE.search(s)
    if m:
        season, episode = int(m.group(1)), int(m.group(2))
        series_part = s[: m.start()]
    else:
        ms, me = _SEASON_WORD_RE.search(s), _EPISODE_WORD_RE.search(s)
        series_part = s
        if ms and me:
            season, episode = int(ms.group(1)), int(me.group(1))
            series_part = s[: min(ms.start(), me.start())]
        elif me:
            episode = int(me.group(1))
            series_part = s[: me.start()]
        elif ms:
            season = int(ms.group(1))
            series_part = s[: ms.start()]
        else:
            mdash = re.search(r"(?i)\bS(\d{1,2})\s*[-–—]\s*(\d{1,4})\b", s)
            if mdash and int(mdash.group(2)) not in _RESOLUTION_NUMBERS:
                season, episode = int(mdash.group(1)), int(mdash.group(2))
                series_part = s[: mdash.start()]
            else:
                mnum = re.search(r"[-–—]\s*(\d{1,4})\s*$", s)
                if mnum and int(mnum.group(1)) not in _RESOLUTION_NUMBERS:
                    episode = int(mnum.group(1))
                    series_part = s[: mnum.start()]
                else:
                    epn = extract_episode_number(stem)
                    if epn is not None:
                        episode = epn
                        mtok = re.search(rf"(?<!\d){epn}(?!\d)", s)
                        series_part = s[: mtok.start()] if mtok else s
    series = _NAME_JUNK_RE.sub(" ", series_part)
    series = re.sub(r"\s+", " ", series).strip(" .-–—")
    core = dotted_core(series)
    if season is not None and episode is not None:
        tail = f"S{season:02d}E{episode:02d}"
    elif episode is not None:
        tail = f"EP{episode}"
    elif season is not None:
        tail = f"S{season:02d}"
    else:
        tail = ""
    if tail:
        core = f"{core}.{tail}" if core else tail
    if not core:
        core = dotted_core(stem)
    return {"series": series, "season": season, "episode": episode, "core": core}


def torrent_episode_name(
    source_link: Optional[str] = None,
    torrent_file: Optional[str] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> str:
    """اسم حلقة نضيف (بنقط) من ماجنت/.torrent — '' لو مش متاح."""
    link = (source_link or "").strip()
    if link.lower().startswith("magnet:"):
        dn = magnet_display_name(link)
        if dn:
            return clean_torrent_title(dn)["core"]
    try:
        files = list_torrent_files(source_link, torrent_file, log_cb=log_cb)
    except Exception:
        return ""
    vids = [f for f in files if Path(f[1]).suffix.lower() in VIDEO_EXTENSIONS]
    if not vids:
        return ""
    biggest = max(vids, key=lambda f: f[2])
    return clean_torrent_title(Path(biggest[1]).name)["core"]


_ANILIST_META_CACHE: Dict[str, Dict[str, Any]] = {}
_ROMAN_SEASON_MAP = {"II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7}


def _anilist_resolve_root(query_title: str) -> Dict[str, Any]:
    """Query AniList GraphQL to resolve base franchise title + season aliases (cached, 4s timeout)."""
    q = (query_title or "").strip()
    if not q or len(q) < 3:
        return {}
    key = q.casefold()
    if key in _ANILIST_META_CACHE:
        return _ANILIST_META_CACHE[key]

    gql = """
    query ($search: String) {
      Media(search: $search, type: ANIME) {
        id
        format
        seasonYear
        title { romaji english native }
        synonyms
        relations {
          edges {
            relationType
            node {
              id
              type
              format
              seasonYear
              title { romaji english }
            }
          }
        }
      }
    }
    """
    try:
        import json as _json
        import urllib.request as _ureq

        body = _json.dumps({"query": gql, "variables": {"search": q}}).encode("utf-8")
        req = _ureq.Request(
            "https://graphql.anilist.co",
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": "Animerza-Batch-Subber/1.0"},
            method="POST",
        )
        with _ureq.urlopen(req, timeout=4.5) as resp:
            data = _json.loads(resp.read().decode("utf-8", errors="replace"))
        media = ((data or {}).get("data") or {}).get("Media")
        if not isinstance(media, dict):
            _ANILIST_META_CACHE[key] = {}
            return {}

        cur = media
        earliest_tv = cur if cur.get("format") in ("TV", "TV_SHORT", "ONA") else None
        visited = {cur.get("id")}
        # Walk up to 7 PREQUEL/PARENT hops (bridging TV specials like Dr. STONE: Ryuusui) to reach true root
        for _ in range(7):
            edges = (cur.get("relations") or {}).get("edges") or []
            preq = None
            # Prefer TV/TV_SHORT/ONA prequel first; bridge through SPECIAL/OVA only if no direct TV prequel exists
            for allowed_fmts in (("TV", "TV_SHORT", "ONA"), ("SPECIAL", "OVA")):
                for ed in edges:
                    node = ed.get("node") or {}
                    if (
                        ed.get("relationType") in ("PREQUEL", "PARENT")
                        and node.get("type") == "ANIME"
                        and node.get("format") in allowed_fmts
                        and node.get("id") not in visited
                    ):
                        preq = node
                        break
                if preq:
                    break
            if not preq:
                break
            visited.add(preq.get("id"))
            body2 = _json.dumps({"query": gql, "variables": {"search": (preq.get("title") or {}).get("romaji") or (preq.get("title") or {}).get("english") or ""}}).encode("utf-8")
            req2 = _ureq.Request(
                "https://graphql.anilist.co",
                data=body2,
                headers={"Content-Type": "application/json", "User-Agent": "Animerza-Batch-Subber/1.0"},
                method="POST",
            )
            with _ureq.urlopen(req2, timeout=3.5) as resp2:
                d2 = _json.loads(resp2.read().decode("utf-8", errors="replace"))
            m2 = ((d2 or {}).get("data") or {}).get("Media")
            if isinstance(m2, dict):
                cur = m2
                visited.add(m2.get("id"))
            else:
                cur = preq
            if cur.get("format") in ("TV", "TV_SHORT", "ONA"):
                earliest_tv = cur
        if earliest_tv is not None:
            cur = earliest_tv

        root_t = cur.get("title") or {}
        med_t = media.get("title") or {}
        base_aliases = [x.strip() for x in (root_t.get("romaji"), root_t.get("english")) if x and x.strip()]
        season_aliases = [x.strip() for x in (med_t.get("romaji"), med_t.get("english"), *(media.get("synonyms") or [])) if isinstance(x, str) and x.strip()]
        out = {
            "base_romaji": (root_t.get("romaji") or "").strip(),
            "base_english": (root_t.get("english") or "").strip(),
            "season_romaji": (med_t.get("romaji") or "").strip(),
            "season_english": (med_t.get("english") or "").strip(),
            "base_aliases": list(dict.fromkeys(base_aliases)),
            "season_aliases": list(dict.fromkeys(season_aliases))[:12],
        }
        _ANILIST_META_CACHE[key] = out
        return out
    except Exception:
        _ANILIST_META_CACHE[key] = {}
        return {}


def split_anime_season_meta(raw_names: List[str], use_anilist: bool = True) -> Dict[str, Any]:
    """Extract base anime name (for Mirai/glossary), season label/number (for Mirai selection & naming),
    and sample episode number from torrent filenames or magnet display name."""
    candidates = [str(n or "").strip() for n in (raw_names or []) if str(n or "").strip()]
    if not candidates:
        return {"base_anime": "", "season_label": "", "season_num": None, "base_aliases": [], "season_aliases": [], "sample_ep": None}

    parsed = clean_torrent_title(candidates[0])
    raw_series = (parsed.get("series") or "").strip()
    season_num = parsed.get("season")
    sample_ep = parsed.get("episode")
    season_label = f"S{int(season_num):02d}" if season_num else ""

    # Clean trailing Roman numerals like 'Mob Psycho 100 III' or 'Overlord IV'
    if not season_num and raw_series:
        m_rom = re.search(r"\s+(II|III|IV|V|VI|VII)$", raw_series)
        if m_rom and m_rom.group(1) in _ROMAN_SEASON_MAP:
            season_num = _ROMAN_SEASON_MAP[m_rom.group(1)]
            season_label = f"S{season_num:02d}"
            raw_series = raw_series[: m_rom.start()].strip()

    # Check ordinals like '2nd Season', 'Cour 2', 'Part 2' inside raw_series
    if raw_series:
        m_ord = re.search(r"(?i)\s+(\d{1,2})(?:st|nd|rd|th)\s+Season(?:\s*(?:Part|Cour)\s*(\d+))?$", raw_series)
        if m_ord:
            season_num = season_num or int(m_ord.group(1))
            part = m_ord.group(2)
            season_label = f"S{season_num:02d}" + (f".Part{part}" if part else "")
            raw_series = raw_series[: m_ord.start()].strip(" :-")
        else:
            m_pt = re.search(r"(?i)\s+(?:Part|Cour)\s*(\d{1,2})$", raw_series)
            if m_pt:
                pt_lbl = m_pt.group(0).strip()
                season_label = f"{season_label} {pt_lbl}".strip() if season_label else pt_lbl
                raw_series = raw_series[: m_pt.start()].strip(" :-")

    # Split named arc / subtitle via ':' or ' - ' (e.g. 'Dr. Stone: New World' or 'Tougen Anki - Nikko Kegon no Taki-hen')
    base_anime = raw_series
    named_arc = ""
    if ":" in raw_series:
        left, right = raw_series.split(":", 1)
        if len(left.strip()) >= 3 and len(right.strip()) >= 2:
            base_anime = left.strip()
            named_arc = right.strip()
    elif " - " in raw_series:
        left, right = raw_series.split(" - ", 1)
        if len(left.strip()) >= 3 and len(right.strip()) >= 3:
            base_anime = left.strip()
            named_arc = right.strip()

    if named_arc:
        season_label = f"S{int(season_num):02d}.{named_arc}" if (season_num and f"S{int(season_num):02d}".lower() not in named_arc.lower()) else named_arc

    base_aliases: List[str] = []
    season_aliases: List[str] = []
    if named_arc:
        season_aliases.append(named_arc)

    if use_anilist and raw_series:
        al = _anilist_resolve_root(raw_series)
        if al:
            base_aliases = al.get("base_aliases") or []
            season_aliases = list(dict.fromkeys(season_aliases + (al.get("season_aliases") or [])))
            al_base = al.get("base_romaji") or al.get("base_english") or ""
            al_seas = al.get("season_romaji") or al.get("season_english") or ""
            # If torrent had a concatenated named arc without ':' (e.g., 'Kimetsu no Yaiba Hashira Geiko-hen'),
            # AniList's PREQUEL root accurately identifies the true base anime ('Kimetsu no Yaiba')!
            if al_base and al_seas and al_base.casefold() != al_seas.casefold():
                split_prefix = ""
                if not named_arc and len(al_base) < len(raw_series) and raw_series.casefold().startswith(al_base.casefold()):
                    split_prefix = al_base
                elif not named_arc and ":" in al_seas:
                    cand_pref = al_seas.split(":", 1)[0].strip()
                    if len(cand_pref) >= 3 and len(cand_pref) < len(raw_series) and raw_series.casefold().startswith(cand_pref.casefold()):
                        split_prefix = cand_pref

                if split_prefix:
                    arc_tail = raw_series[len(split_prefix) :].strip(" :-_")
                    base_anime = raw_series[: len(split_prefix)].strip()
                    if arc_tail:
                        season_label = f"S{int(season_num):02d}.{arc_tail}" if season_num else arc_tail
                        if arc_tail not in season_aliases:
                            season_aliases.insert(0, arc_tail)
                elif (
                    not named_arc
                    and not season_label
                    and al_base.casefold() not in raw_series.casefold()
                    and ":" not in al_base
                    and len(al_base) <= len(raw_series)
                ):
                    # Root series has a distinct prequel title; keep base_aliases for Mirai search and tag season cleanly
                    season_label = raw_series
                    base_anime = al_base

    return {
        "base_anime": (base_anime or raw_series).strip(),
        "season_label": season_label.strip(),
        "season_num": season_num,
        "base_aliases": base_aliases,
        "season_aliases": season_aliases,
        "sample_ep": sample_ep,
    }

