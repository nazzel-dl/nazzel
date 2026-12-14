#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
نزّل — موقع تنزيل فيديو
=========================
ملف واحد فيه السيرفر والواجهة. بيستخدم yt-dlp كمكتبة، وبيحفظ الملفات في
مجلد مؤقت بس (tempfile) وبيمسحها بعد ما تتبعت للمستخدم.

تشغيل محلي:
    pip install -r requirements.txt
    python app.py            →  http://127.0.0.1:8765

على استضافة (Render / Railway / Fly.io / أي Docker):
    بيقرأ البورت من متغير البيئة PORT وبيسمع على 0.0.0.0 تلقائيًا.
    فحص الصحة:  /healthz
"""

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

# ----------------------------------------------------------------------------
# إعدادات
# ----------------------------------------------------------------------------
APP_NAME = "نزّل"
VERSION = "1.0"
DEFAULT_PORT = int(os.environ.get("PORT") or 8765)
JOB_TTL = 15 * 60          # نشيل الملفات المؤقتة بعد 15 دقيقة
MAX_ACTIVE_JOBS = 1        # سيرفر مجاني 512 ميجا: تنزيل واحد بس في نفس الوقت
MAX_JOB_BYTES = 220 * 1024 * 1024   # أقصى حجم للفيديو الواحد
MAX_JOB_SECONDS = 20 * 60           # أقصى مدة للفيديو الواحد
MEM_LIMIT_MB = 400                  # لو ذاكرة الحاوية (السيرفر + ffmpeg) عدّت كده بنقطع الشغل
LOGGING_CUTOFF = 1797260400   # 2026-12-14 15:00 UTC — وقت ثابت: التسجيل بيقف لوحده، ومش بيتأجل مع أي restart
def logging_on(now=None):
    """بنقرّر عند كل طلب، مش عند التشغيل: بعد الوقت الثابت التسجيل بيقف لوحده من غير restart."""
    if os.environ.get("NAZZEL_VERBOSE"):
        return True
    return (time.time() if now is None else now) < LOGGING_CUTOFF
CHUNK = 256 * 1024

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

try:
    import yt_dlp
except Exception:                                          # pragma: no cover
    yt_dlp = None

HAS_FFMPEG = shutil.which("ffmpeg") is not None
FFPROBE = shutil.which("ffprobe")
HAS_FFPROBE = FFPROBE is not None

# الصيغة اللي أي تلفون بيفتحها من غير مشاكل
GOOD_VCODECS = ("h264",)
GOOD_ACODECS = ("aac",)

JOBS = {}
JOBS_LOCK = threading.Lock()

YT_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com", "music.youtube.com")

INFO_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "no_color": True,
    "noplaylist": True,
    "skip_download": True,
    "socket_timeout": 25,
    "nocheckcertificate": True,
    "cachedir": False,
}


# ----------------------------------------------------------------------------
# أدوات صغيرة
# ----------------------------------------------------------------------------
def human_size(n):
    if not n:
        return ""
    n = float(n)
    for unit in ("بايت", "كيلو", "ميجا", "جيجا"):
        if n < 1024 or unit == "جيجا":
            if unit == "بايت":
                return "%d بايت" % int(n)
            return ("%.0f %s" % (n, unit)) if n >= 10 else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return ""


def mmss(sec):
    try:
        sec = int(round(float(sec)))
    except Exception:
        return ""
    if sec <= 0:
        return ""
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return "%d:%02d:%02d" % (h, m, s)
    return "%d:%02d" % (m, s)


def is_youtube(url):
    host = (urlparse(url).netloc or "").lower()
    return any(host.endswith(h) for h in YT_HOSTS)


def friendly_error(raw, url=""):
    """نحوّل رسالة yt-dlp الإنجليزي لرسالة عربية مفهومة."""
    m = (raw or "").lower()
    if is_youtube(url):
        return ("يوتيوب بيمنع أي برنامج ينزّل منه من غير حساب، وده مش عيب في برنامجك. "
                "المنصات التانية زي تيك توك وإكس وإنستجرام بتشتغل عادي.")
    if "private" in m or "login" in m or "log in" in m or "sign in" in m or "members-only" in m \
            or "cookies" in m or "age" in m and "confirm" in m:
        return "الفيديو ده خاص أو محتاج تسجيل دخول، فمش هينفع يتنزل من غير حساب."
    if "not available" in m or "unavailable" in m or "removed" in m or "deleted" in m \
            or "404" in m or "does not exist" in m:
        return "الفيديو مش موجود، أو اتحذف، أو مش متاح في بلدك."
    if "unsupported url" in m or "no video" in m or "is not a valid url" in m or "no suitable" in m:
        return ("اللينك ده مش فيديو أعرفه. جرّب لينك فيديو من تيك توك أو إكس أو إنستجرام، "
                "أو لينك ملف mp4 مباشر.")
    if "unexpected response" in m or "blocked" in m or "403" in m or "429" in m:
        return ("الموقع رفض الطلب ده. ده بيحصل لما الموقع يحس إنه برنامج مش متصفح. "
                "جرّب تاني بعد شوية، ولو كررت حدّث المكتبة بالأمر: pip install -U yt-dlp")
    if "timed out" in m or "timeout" in m or "getaddrinfo" in m or "connection" in m \
            or "network" in m or "temporary failure" in m or "ssl" in m:
        return "النت فصل أو الموقع مش راضي يرد. اتأكد من الإنترنت وجرّب تاني."
    if "too_heavy" in m:
        return ("الفيديو ده تقيل على السيرفر المجاني، فمقدرتش أجهّزه. جرّب فيديو أقصر أو جودة أقل.")
    if "too_big" in m:
        return ("الفيديو ده كبير أوي على السيرفر المجاني (أقصى حد حوالي ٢٠ دقيقة أو ٢٢٠ ميجا). "
                "جرّب فيديو أقصر.")
    if "ffmpeg" in m:
        return ("محتاج ffmpeg عشان يدمج الصورة مع الصوت. على الموبايل: pkg install ffmpeg "
                "وعلى الكمبيوتر نزّله من ffmpeg.org، وبعدها جرّب تاني.")
    if "playable_fail" in m:
        return ("الملف اللي نزل مش سليم — ناقص صورة أو صوت، أو بصيغة التلفون مش بيعرضها. "
                "جرّب جودة تانية أو لينك تاني.")
    if "geo" in m and "restrict" in m:
        return "الفيديو محجوب في بلدك."
    return "حصلت مشكلة وأنا بجيب الفيديو. جرّب لينك تاني، ولو نفس الحكاية ابعتلي الرسالة دي: " + (raw or "")[:300]


def clean_filename(name):
    base, ext = os.path.splitext(name)
    base = re.sub(r"\s+", " ", base).strip(" .-_")
    if len(base) > 110:
        base = base[:110].strip(" .-_")
    return (base or "video") + (ext or ".mp4")


def content_disposition(name):
    ascii_name = re.sub(r"[^A-Za-z0-9._ -]", "_", name) or "video.mp4"
    return "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (ascii_name, quote(name, safe=""))


# ----------------------------------------------------------------------------
# yt-dlp
# ----------------------------------------------------------------------------
def rss_mb():
    """ذاكرة العملية الحالية بالميجا (من /proc)."""
    try:
        with open("/proc/self/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 0


def _read_int(path):
    try:
        with open(path) as fh:
            return int(fh.read().strip())
    except Exception:
        return 0


def total_mem_mb():
    """ذاكرة الحاوية الفعلية (anon) = السيرفر + ffmpeg. الكاش مش محسوب."""
    v = _read_int("/sys/fs/cgroup/memory.current")
    if v > 0:
        try:
            with open("/sys/fs/cgroup/memory.stat") as fh:
                for line in fh:
                    if line.startswith("anon "):
                        return int(line.split()[1]) // (1024 * 1024)
        except Exception:
            pass
        return v // (1024 * 1024)
    v = _read_int("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    if v > 0:
        return v // (1024 * 1024)
    # fallback: احنا + أولادنا
    total = rss_mb()
    me = str(os.getpid())
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open("/proc/%s/stat" % pid) as fh:
                    parts = fh.read().split()
                if len(parts) > 3 and parts[3] == me:
                    total += _read_int("/proc/%s/statm" % pid) * 4 // 1024
            except Exception:
                pass
    except Exception:
        pass
    return total


def watch_memory(job, holder):
    """حارس ذاكرة: لو الشغل عدّى الحد، بنقطع التحويل/التنزيل وبنفشل الجوب بدل ما السيرفر يقع."""
    while job.get("status") in ("starting", "downloading", "merging"):
        time.sleep(2)
        used = total_mem_mb() or rss_mb()
        if used > MEM_LIMIT_MB:
            job["oom"] = True
            proc = holder.get("proc")
            if proc is not None:
                try:
                    proc.kill()
                except Exception:
                    pass
            return


def build_format(quality):
    """بنختار أعلى دقة متاحة، وبنفضّل h264/aac لو موجودين بنفس الدقة.

    مش بننزّل دقة أقل عشان الكوديك: لو أحسن حاجة مش h264 بنحوّلها بعد التنزيل
    (ensure_playable) بنفس الدقة، بدل ما ننزّل حاجة أوطى من غير ما نبلّغ.
    """
    q = (quality or "best").strip()
    if q == "audio":
        return "bestaudio/best"
    if not HAS_FFMPEG:
        if q in ("best", ""):
            return "best[ext=mp4]/best"
        return "best[height<=%s][ext=mp4]/best[height<=%s]/best" % (q, q)
    if q in ("best", ""):
        return "bv*+ba/b"
    return "bv*[height<=%s]+ba/b[height<=%s]" % (q, q)


def probe_media(path):
    """بنسأل ffprobe عن المسارات والكوديك، وبيرجع None لو مش متاح."""
    if not HAS_FFPROBE or not path or not os.path.exists(path):
        return None
    try:
        raw = subprocess.check_output(
            [FFPROBE, "-v", "error", "-show_entries",
             "stream=index,codec_type,codec_name,height,width",
             "-of", "json", path],
            stderr=subprocess.DEVNULL, timeout=120)
        data = json.loads(raw.decode("utf-8", "replace") or "{}")
    except Exception:
        return None
    streams = data.get("streams") or []
    video = [s for s in streams if s.get("codec_type") == "video"]
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    return {
        "video": video,
        "audio": audio,
        "vcodec": (video[0].get("codec_name") or "") if video else "",
        "acodec": (audio[0].get("codec_name") or "") if audio else "",
        "height": (video[0].get("height") or 0) if video else 0,
        "width": (video[0].get("width") or 0) if video else 0,
    }


def playable(info):
    """هل الملف هيتفتح على أي تلفون؟ لازم صورة h264 وصوت aac."""
    if not info:
        return False
    return bool(info["video"] and info["audio"]
                and info["vcodec"] in GOOD_VCODECS
                and info["acodec"] in GOOD_ACODECS)


def media_text(info):
    """وصف قصير للي المستخدم بياخده فعلًا: الأبعاد والكوديك."""
    if not info or not info["video"]:
        return ""
    parts = []
    w, h = info.get("width") or 0, info.get("height") or 0
    if w and h:
        parts.append("%d×%d" % (w, h))
    elif h:
        parts.append("%dp" % h)
    parts.append(info["vcodec"] or "video")
    if info["acodec"]:
        parts.append(info["acodec"])
    return " • ".join(parts)


def transcode_playable(src, dst, holder=None):
    """بيحوّل لـ h264 + aac بنفس الدقة، عشان جاليري الأندرويد يعرض الصورة."""
    # سقف ١٩٢٠ على الضلع الأطول: تحويل 4K لوحده كان بياخد ٦٨٠ ميجا والسيرفر ٥١٢
    SCALE = ("scale='if(gte(iw,ih),min(1920,iw),-2)':"
             "'if(gte(iw,ih),-2,min(1920,ih))'")
    cmd = [shutil.which("ffmpeg") or "ffmpeg", "-y", "-threads", "1", "-i", src,
           "-map", "0:v:0", "-map", "0:a:0?", "-vf", SCALE,
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
           "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "160k", "-ac", "2",
           "-movflags", "+faststart", dst]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if holder is not None:
        holder["proc"] = proc
    try:
        _out, err = proc.communicate(timeout=1800)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise RuntimeError("too_heavy: التحويل طال أوي")
    finally:
        if holder is not None:
            holder["proc"] = None
    if proc.returncode != 0:
        raise RuntimeError((err or b"").decode("utf-8", "replace")[-400:] or "ffmpeg failed")
    return dst


def ensure_playable(job, path):
    """بوابة الفحص: لو الملف مش h264+aac بنحوّله مرة واحدة، وإلا بنفشل بوضوح.

    بترجع (path, info) للملف اللي هيتسلّم للمستخدم.
    """
    info = probe_media(path)
    if info is None:
        return path, None            # ffprobe مش متاح: منقدرش نتحقق
    if playable(info):
        return path, info

    job["status"] = "merging"        # الواجهة بتقول "بنجهّز الملف…"
    base = os.path.splitext(os.path.basename(path))[0]
    fixed = os.path.join(job["dir"], base + ".fix.mp4")
    try:
        transcode_playable(path, fixed, job.get("_holder"))
    except Exception:
        if job.get("oom"):
            raise RuntimeError("too_heavy: الذاكرة عدّت الحد")
        fixed = None
    info2 = probe_media(fixed) if fixed else None
    if playable(info2):
        try:
            os.remove(path)
        except OSError:
            pass
        final = os.path.join(job["dir"], base + ".mp4")
        try:
            os.replace(fixed, final)
            return final, info2
        except OSError:
            return fixed, info2
    if fixed and os.path.exists(fixed):
        try:
            os.remove(fixed)
        except OSError:
            pass
    raise RuntimeError("PLAYABLE_FAIL")


def quality_list(info):
    formats = [f for f in (info.get("formats") or []) if f]
    audio_size = 0
    heights = {}
    widths = {}
    for f in formats:
        size = f.get("filesize") or f.get("filesize_approx") or 0
        h = f.get("height")
        audio_ext = f.get("audio_ext")
        video_ext = f.get("video_ext")
        is_audio = bool(audio_ext and audio_ext != "none") and not h
        is_video = bool(h) or (bool(video_ext and video_ext != "none")
                              and f.get("resolution") != "audio only")
        if is_audio:
            audio_size = max(audio_size, size)
        elif is_video and h:
            if h not in heights:
                heights[h] = size
                widths[h] = f.get("width") or 0
            elif size > heights[h]:
                heights[h] = size
                if f.get("width"):
                    widths[h] = f.get("width")
    if not heights and info.get("height"):
        heights[info["height"]] = info.get("filesize") or info.get("filesize_approx") or 0
        widths[info["height"]] = info.get("width") or 0

    out = []
    top = max(heights) if heights else (info.get("height") or 0)
    best_size = 0
    if heights:
        best_size = heights[top] + (audio_size if HAS_FFMPEG else 0)
    elif info.get("filesize") or info.get("filesize_approx"):
        best_size = info.get("filesize") or info.get("filesize_approx")
    out.append({
        "quality": "best",
        "label": "أعلى جودة متاحة",
        "badge": (("%d×%d" % (widths[top], top)) if widths.get(top) and widths[top] != top
                  else (("%dp" % top) if top else "")),
        "size": best_size,
        "size_text": human_size(best_size),
    })

    notes = {2160: "4K", 1440: "2K", 1080: "Full HD", 720: "HD", 480: "SD", 360: "SD", 240: "SD"}
    shown = [h for h in sorted(heights, reverse=True) if h >= 144] or sorted(heights, reverse=True)
    for h in shown[:8]:
        size = heights[h] + (audio_size if HAS_FFMPEG else 0)
        out.append({
            "quality": str(h),
            "label": (("%d×%d" % (widths[h], h)) if widths.get(h) and widths[h] != h
                      else ("%dp" % h)),
            "badge": notes.get(h, ""),
            "size": size,
            "size_text": human_size(size),
        })

    if audio_size or any((f.get("audio_ext") not in (None, "none")) for f in formats):
        out.append({
            "quality": "audio",
            "label": "صوت فقط",
            "badge": "mp3" if HAS_FFMPEG else "",
            "size": audio_size,
            "size_text": human_size(audio_size),
        })
    return out


def api_info(url):
    url = (url or "").strip()
    if not url:
        return {"ok": False, "error": "الصق لينك الفيديو الأول."}
    if not re.match(r"^https?://", url, re.I):
        return {"ok": False, "error": "اللينك لازم يبدأ بـ http:// أو https://"}
    if yt_dlp is None:
        return {"ok": False, "error": "مكتبة yt-dlp مش متسطبة. اكتب في الترمنال: pip install yt-dlp"}
    try:
        with yt_dlp.YoutubeDL(INFO_OPTS) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        return {"ok": False, "error": friendly_error(str(exc), url)}

    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if entries:
            info = entries[0]
    if not info:
        return {"ok": False, "error": "مقدرتش ألاقي فيديو في اللينك ده."}

    thumb = info.get("thumbnail")
    if not thumb:
        thumbs = [t for t in (info.get("thumbnails") or []) if t and t.get("url")]
        if thumbs:
            thumb = thumbs[-1]["url"]

    return {
        "ok": True,
        "title": info.get("title") or "فيديو",
        "duration": info.get("duration") or 0,
        "duration_text": mmss(info.get("duration")),
        "thumbnail": thumb or "",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "source": info.get("extractor_key") or "",
        "page_url": info.get("webpage_url") or url,
        "qualities": quality_list(info),
        "ffmpeg": HAS_FFMPEG,
    }


# ----------------------------------------------------------------------------
# التنزيل
# ----------------------------------------------------------------------------
def new_job(url, quality):
    job = {
        "id": uuid.uuid4().hex[:12],
        "url": url,
        "quality": quality or "best",
        "status": "starting",
        "percent": 0.0,
        "speed": None,
        "eta": None,
        "error": None,
        "path": None,
        "filename": None,
        "size": 0,
        "created": time.time(),
        "dir": tempfile.mkdtemp(prefix="nazzel_"),
    }
    with JOBS_LOCK:
        JOBS[job["id"]] = job
    return job


def run_job(job):
    fmt = build_format(job["quality"])
    job["_holder"] = {}
    threading.Thread(target=watch_memory, args=(job, job["_holder"]), daemon=True).start()

    # فحص المدة والحجم قبل التنزيل: السيرفر المجاني ٥١٢ ميجا، وفيديو كبير بيوقّعه
    probe_opts = {"quiet": True, "no_warnings": True, "no_color": True,
                  "noplaylist": True, "skip_download": True, "socket_timeout": 25,
                  "nocheckcertificate": True, "cachedir": False}
    try:
        with yt_dlp.YoutubeDL(probe_opts) as ydp:
            meta = ydp.extract_info(job["url"], download=False) or {}
        dur = float(meta.get("duration") or 0)
        est = meta.get("filesize") or meta.get("filesize_approx") or 0
        if dur and dur > MAX_JOB_SECONDS:
            raise RuntimeError("too_big: مدة الفيديو %d دقيقة" % int(dur // 60))
        if est and est > MAX_JOB_BYTES:
            raise RuntimeError("too_big: حجم الفيديو %d ميجا" % int(est // (1024 * 1024)))
    except RuntimeError:
        raise
    except Exception:
        pass          # لو الفحص نفسه فشل، منكمّلش نمنع التنزيل

    def hook(d):
        st = d.get("status")
        if st == "downloading":
            job["status"] = "downloading"
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            got = d.get("downloaded_bytes") or 0
            # حاجز صلب: لو الحجم مش معروف قبل التنزيل، بنوقف أول ما نعدّي الحد
            if total and total > MAX_JOB_BYTES:
                raise RuntimeError("too_big: الحجم %d ميجا" % int(total // (1024 * 1024)))
            if got > MAX_JOB_BYTES:
                raise RuntimeError("too_big: عدّينا %d ميجا" % int(got // (1024 * 1024)))
            if job.get("oom"):
                raise RuntimeError("too_heavy: الذاكرة عدّت الحد")
            if total:
                job["percent"] = round(min(100.0, got * 100.0 / total), 1)
            job["speed"] = d.get("speed")
            job["eta"] = d.get("eta")
        elif st == "finished":
            job["status"] = "merging"
            job["percent"] = 100.0

    opts = {
        "format": fmt,
        "outtmpl": os.path.join(job["dir"], "%(title).100B.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "no_color": True,
        "noprogress": True,
        "progress_hooks": [hook],
        "retries": 3,
        "fragment_retries": 5,
        "socket_timeout": 25,
        "nocheckcertificate": True,
        "cachedir": False,
        "concurrent_fragment_downloads": 1,   # ٤ كانوا بياكلوا الذاكرة
        "buffersize": 1024 * 1024,
        "http_chunk_size": 1024 * 1024,
        "max_filesize": MAX_JOB_BYTES,
        "windowsfilenames": True,
    }
    if HAS_FFMPEG:
        opts["merge_output_format"] = "mp4"
        # نفس الدقة الأول، وبعدين h264/aac عشان أقل تحويل ممكن
        opts["format_sort"] = ["res", "vcodec:h264", "acodec:aac", "ext:mp4"]
        if job["quality"] == "audio":
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.extract_info(job["url"], download=True)
        files = []
        for name in os.listdir(job["dir"]):
            p = os.path.join(job["dir"], name)
            if os.path.isfile(p) and not name.endswith((".part", ".ytdl", ".temp")):
                files.append(p)
        if not files:
            raise RuntimeError("مفيش ملف اتنزل")
        files.sort(key=lambda p: os.path.getsize(p), reverse=True)
        path = files[0]
        if os.path.getsize(path) > MAX_JOB_BYTES:
            raise RuntimeError("too_big: الملف %d ميجا" % int(os.path.getsize(path) // (1024 * 1024)))

        # بوابة الفحص قبل التسليم: صورة h264 + صوت aac، وإلا تحويل مرة واحدة
        if job["quality"] != "audio":
            path, info = ensure_playable(job, path)
            job["media_text"] = media_text(info)

        pretty = clean_filename(os.path.basename(path))
        if pretty != os.path.basename(path):
            target = os.path.join(job["dir"], pretty)
            try:
                os.replace(path, target)
                path = target
            except OSError:
                pass
        job["path"] = path
        job["filename"] = os.path.basename(path)
        job["size"] = os.path.getsize(path)
        job["status"] = "done"
    except Exception as exc:
        job["status"] = "error"
        job["error"] = friendly_error(str(exc), job["url"])


def cleanup_loop():
    while True:
        time.sleep(300)
        now = time.time()
        with JOBS_LOCK:
            dead = [j for j in JOBS.values() if now - j["created"] > JOB_TTL]
            for j in dead:
                JOBS.pop(j["id"], None)
        for j in dead:
            shutil.rmtree(j.get("dir") or "", ignore_errors=True)


# ----------------------------------------------------------------------------
# الصفحة
# ----------------------------------------------------------------------------
# ----------------------------------------------------------------------------
# أيقونات الموقع + manifest (PWA) — مضمّنة جوه الملف، مفيش ملفات خارجية
# ----------------------------------------------------------------------------
ICON_B64 = {
    "icon-192.png": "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",
    "icon-512.png": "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",
    "apple-touch-icon.png": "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",
}
ICON_BYTES = {k: base64.b64decode(v) for k, v in ICON_B64.items()}
ICON_ROUTES = {
    "/icon-192.png": "icon-192.png",
    "/icon-512.png": "icon-512.png",
    "/apple-touch-icon.png": "apple-touch-icon.png",
    "/apple-touch-icon-precomposed.png": "apple-touch-icon.png",
}
MANIFEST = json.dumps({
    "name": "نزّل",
    "short_name": "نزّل",
    "description": "الصق لينك الفيديو وهننزّله لك بأعلى جودة",
    "lang": "ar",
    "dir": "rtl",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "orientation": "portrait",
    "background_color": "#0a0f14",
    "theme_color": "#0a0f14",
    "icons": [
        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
}, ensure_ascii=False)

PAGE = r"""<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0a0f14">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="نزّل">
<meta name="application-name" content="نزّل">
<link rel="manifest" href="/manifest.json">
<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png">
<link rel="icon" type="image/png" sizes="192x192" href="/icon-192.png">
<link rel="icon" type="image/png" sizes="512x512" href="/icon-512.png">
<title>نزّل — تنزيل فيديو</title>
<style>
  *{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
  :root{
    --bg:#0a0f14; --card:#121a23; --card2:#0e151d; --line:#1f2b38;
    --txt:#e8eef5; --dim:#8b9aab; --green:#22c55e; --green2:#16a34a;
  }
  html,body{margin:0;padding:0;background:var(--bg);color:var(--txt)}
  body{
    font-family:"Segoe UI","Noto Sans Arabic","Noto Kufi Arabic",Tahoma,Arial,sans-serif;
    min-height:100vh;
    background:
      radial-gradient(900px 420px at 50% -140px, rgba(34,197,94,.16), transparent 70%),
      var(--bg);
    padding:18px 14px 40px;
  }
  .wrap{max-width:620px;margin:0 auto}
  header{text-align:center;padding:14px 0 18px}
  .logo{
    width:56px;height:56px;margin:0 auto 10px;border-radius:16px;
    background:linear-gradient(180deg,var(--green),var(--green2));
    display:flex;align-items:center;justify-content:center;
    box-shadow:0 10px 26px rgba(34,197,94,.28);
  }
  .logo svg{width:28px;height:28px;stroke:#04170b;stroke-width:2.4;fill:none;
    stroke-linecap:round;stroke-linejoin:round}
  h1{margin:0;font-size:30px;letter-spacing:.5px;font-weight:800}
  h1 span{color:var(--green)}
  .sub{margin:8px 0 0;color:var(--dim);font-size:14px;line-height:1.7}
  .field{position:relative;display:flex;gap:8px;align-items:stretch}
  input[type=url]{
    flex:1;min-width:0;height:52px;padding:0 14px;border-radius:14px;
    background:var(--card2);border:1px solid var(--line);color:var(--txt);
    font-size:15px;direction:ltr;text-align:left;outline:none;
  }
  input[type=url]:focus{border-color:rgba(34,197,94,.6);box-shadow:0 0 0 3px rgba(34,197,94,.12)}
  input::placeholder{color:#5c6b7c}
  .paste{
    height:52px;padding:0 16px;border-radius:14px;border:1px solid var(--line);
    background:var(--card);color:var(--txt);font-size:15px;font-weight:600;
    font-family:inherit;cursor:pointer;flex:0 0 auto;
  }
  .paste:active{background:#1a2530}
  .go{
    display:flex;align-items:center;justify-content:center;gap:8px;width:100%;
    margin-top:12px;height:56px;border:0;border-radius:16px;
    background:linear-gradient(180deg,var(--green),var(--green2));
    color:#04170b;font-size:18px;font-weight:800;font-family:inherit;
    cursor:pointer;text-decoration:none;
    box-shadow:0 10px 24px rgba(34,197,94,.22);
  }
  .go:active{transform:translateY(1px)}
  .go[disabled]{opacity:.6;cursor:default}
  .msg{margin-top:14px;padding:13px 15px;border-radius:14px;font-size:14px;
    line-height:1.8;border:1px solid rgba(239,68,68,.35);background:rgba(239,68,68,.09);
    color:#fca5a5}
  .msg.ok{border-color:rgba(34,197,94,.35);background:rgba(34,197,94,.09);color:#86efac}
  .card{margin-top:16px;background:var(--card);border:1px solid var(--line);
    border-radius:18px;padding:14px;overflow:hidden}
  .thumb{border-radius:12px;overflow:hidden;background:#000;aspect-ratio:16/9;
    display:flex;align-items:center;justify-content:center}
  .thumb img{width:100%;height:100%;object-fit:cover;display:block}
  .card h2{margin:12px 0 6px;font-size:16px;line-height:1.7;font-weight:700;
    display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
  .meta{color:var(--dim);font-size:13px;display:flex;gap:10px;flex-wrap:wrap}
  .quals{display:flex;flex-direction:column;gap:8px;margin-top:14px}
  .q{
    display:flex;align-items:center;justify-content:space-between;gap:10px;
    padding:13px 14px;border-radius:13px;background:var(--card2);
    border:1px solid var(--line);cursor:pointer;font-family:inherit;
    color:var(--txt);font-size:15px;text-align:right;width:100%;
  }
  .q:active,.q.sel{border-color:rgba(34,197,94,.65);background:rgba(34,197,94,.1)}
  .q .r{display:flex;align-items:center;gap:8px}
  .q b{font-weight:700;font-size:15px}
  .q .b{font-size:11px;color:#04170b;background:var(--green);border-radius:6px;
    padding:2px 6px;font-weight:800}
  .q .s{color:var(--dim);font-size:12.5px}
  .q .arrow{color:var(--green);font-size:18px;line-height:1}
  .hint{margin-top:12px;padding:11px 13px;border-radius:12px;font-size:12.5px;line-height:1.8;
    background:rgba(234,179,8,.10);border:1px solid rgba(234,179,8,.35);color:#facc15}
  .ioshelp{margin-top:12px;padding:12px 14px;border-radius:12px;font-size:12.5px;line-height:1.9;
    background:rgba(56,189,248,.09);border:1px solid rgba(56,189,248,.32);color:#bae6fd}
  .ioshelp b{color:#e0f2fe}
  .prog{margin-top:14px}
  .bar{height:10px;border-radius:99px;background:#0a1219;overflow:hidden;border:1px solid var(--line)}
  .bar i{display:block;height:100%;width:0%;background:linear-gradient(90deg,var(--green2),var(--green));
    transition:width .3s ease}
  .pstat{margin-top:8px;color:var(--dim);font-size:13px;display:flex;justify-content:space-between}
  .platforms{margin-top:22px;background:var(--card);border:1px solid var(--line);
    border-radius:18px;padding:14px}
  .platforms h3{margin:0 0 10px;font-size:14px;color:var(--dim);font-weight:700}
  .pl{display:flex;align-items:center;justify-content:space-between;gap:10px;
    padding:9px 0;border-bottom:1px solid rgba(31,43,56,.6);font-size:14.5px}
  .pl:last-child{border-bottom:0}
  .pill{font-size:11.5px;padding:3px 9px;border-radius:99px;font-weight:700;white-space:nowrap}
  .pill.y{background:rgba(34,197,94,.14);color:#4ade80}
  .pill.n{background:rgba(239,68,68,.12);color:#f87171}
  .pill.m{background:rgba(234,179,8,.13);color:#facc15}
  footer{margin-top:22px;text-align:center;color:#5c6b7c;font-size:12px;line-height:1.9}
  .hidden{display:none!important}
  .spinner{width:16px;height:16px;border-radius:50%;border:2px solid rgba(4,23,11,.25);
    border-top-color:#04170b;animation:sp .8s linear infinite;display:inline-block}
  @keyframes sp{to{transform:rotate(360deg)}}
  @media (max-width:420px){
    body{padding:12px 10px 34px}
    h1{font-size:26px}
    .sub{font-size:13px}
    input[type=url],.paste{height:50px;font-size:14px}
    .paste{padding:0 13px}
    .go{height:54px;font-size:17px}
  }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="logo">
      <svg viewBox="0 0 24 24"><path d="M12 3v12"/><path d="M7 11l5 5 5-5"/><path d="M4 20h16"/></svg>
    </div>
    <h1>نزّل<span>.</span></h1>
    <p class="sub">الصق لينك الفيديو وهننزّله لك بأعلى جودة</p>
  </header>

  <form id="form" autocomplete="off">
    <div class="field">
      <input id="url" type="url" inputmode="url" placeholder="https://..." dir="ltr" spellcheck="false" autocapitalize="off">
      <button type="button" class="paste" id="paste">الصق</button>
    </div>
    <button type="submit" class="go" id="go">هات الفيديو</button>
  </form>

  <div id="msg" class="msg hidden"></div>

  <section class="card hidden" id="card">
    <div class="thumb"><img id="thumb" alt=""></div>
    <h2 id="title"></h2>
    <div class="meta" id="meta"></div>
    <div class="hint hidden" id="hint"></div>
    <div class="quals" id="quals"></div>
    <div class="prog hidden" id="prog">
      <div class="bar"><i id="fill"></i></div>
      <div class="pstat"><span id="pstate">جاري التنزيل…</span><span id="pnum"></span></div>
    </div>
    <button type="button" class="go hidden" id="shareios">احفظ الفيديو في الصور</button>
    <a class="go hidden" id="save" href="#" download>احفظ الفيديو في تلفونك</a>
    <div class="ioshelp hidden" id="ioshelp">
      <b>لو الفيديو مبانش في الصور:</b><br>
      افتح تطبيق «الملفات» ← مجلد Downloads ← اضغط على الفيديو مطوّل ← مشاركة ← احفظ الفيديو.<br>
      الآيفون أحيانًا بيمنع المتصفح من فتح شاشة المشاركة، والطريقة دي بتشتغل دايمًا.
    </div>
  </section>

  <section class="platforms">
    <h3>المنصات</h3>
    <div class="pl"><span>تيك توك</span><span class="pill y">شغال</span></div>
    <div class="pl"><span>إكس (تويتر)</span><span class="pill y">شغال</span></div>
    <div class="pl"><span>إنستجرام / فيسبوك / ريديت</span><span class="pill y">شغال</span></div>
    <div class="pl"><span>لينك ملف فيديو مباشر (mp4)</span><span class="pill y">شغال</span></div>
    <div class="pl"><span>يوتيوب</span><span class="pill m">شغال — وأحيانًا بيحجب</span></div>
  </section>

  <footer>
    بيشتغل من أي تلفون أو كمبيوتر من غير ما تسطّب حاجة.<br>
    لو السيرفر كان نايم، أول فتح بياخد حوالي دقيقة.
  </footer>
</div>

<script>
(function () {
  var $ = function (id) { return document.getElementById(id); };
  var form = $('form'), urlIn = $('url'), goBtn = $('go'), msg = $('msg');
  var card = $('card'), thumb = $('thumb'), titleEl = $('title'), metaEl = $('meta');
  var qualsEl = $('quals'), prog = $('prog'), fill = $('fill'), pstate = $('pstate'), hint = $('hint');
  var pnum = $('pnum'), save = $('save');
  var shareBtn = $('shareios'), iosHelp = $('ioshelp');
  var current = null, pollTimer = null, busy = false;

  // آيفون/آيباد: شاشة المشاركة هي الطريق الوحيد لحفظ الفيديو في تطبيق الصور.
  var isIOS = /iPad|iPhone|iPod/.test(navigator.userAgent) ||
              (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  var IOS_SHARE_MAX = 100 * 1024 * 1024;   // فوق 100 ميجا الملف ممكن يقع على الآيفون
  var SHARE_LABEL = 'احفظ الفيديو في الصور';

  function resetSaveArea() {
    shareBtn.classList.add('hidden');
    shareBtn.disabled = false;
    shareBtn.textContent = SHARE_LABEL;
    iosHelp.classList.add('hidden');
  }

  function showIosHelp() { iosHelp.classList.remove('hidden'); }

  // canShare موجودة مش معناها إنها بتقبل الملفات، فبنسألها بنفس النوع اللي هنبعته.
  function canShareFiles() {
    if (!navigator.canShare) return false;
    try {
      return navigator.canShare({ files: [new File([new Blob([])], 'v.mp4', { type: 'video/mp4' })] });
    } catch (e) {
      return false;
    }
  }

  shareBtn.addEventListener('click', function () {
    var href = save.getAttribute('href');
    if (!href) { showIosHelp(); return; }
    var name = save.getAttribute('download') || 'video.mp4';
    shareBtn.disabled = true;
    shareBtn.textContent = 'بنجهّز الملف…';
    fetch(href).then(function (r) {
      if (!r.ok) throw new Error('http ' + r.status);
      return r.blob();
    }).then(function (blob) {
      var file = new File([blob], name, { type: blob.type || 'video/mp4' });
      if (!navigator.canShare || !navigator.canShare({ files: [file] })) {
        throw new Error('canshare');
      }
      return navigator.share({ files: [file] });
    }).then(function () {
      shareBtn.disabled = false;
      shareBtn.textContent = SHARE_LABEL;
    }).catch(function (err) {
      shareBtn.disabled = false;
      shareBtn.textContent = SHARE_LABEL;
      if (err && err.name === 'AbortError') return;   // المستخدم قفل شاشة المشاركة بنفسه
      showIosHelp();
      save.classList.remove('hidden');
    });
  });

  function showMsg(text, ok) {
    msg.textContent = text;
    msg.className = 'msg' + (ok ? ' ok' : '');
  }
  function hideMsg() { msg.className = 'msg hidden'; }

  function setBusy(b, label) {
    busy = b;
    goBtn.disabled = b;
    goBtn.innerHTML = b ? '<span class="spinner"></span>' + (label || 'بجيب الفيديو…') : 'هات الفيديو';
  }

  $('paste').addEventListener('click', async function () {
    try {
      var t = await navigator.clipboard.readText();
      if (t) { urlIn.value = t.trim(); hideMsg(); urlIn.focus(); }
    } catch (e) {
      urlIn.focus();
      showMsg('مقدرتش أقرا الحافظة. اضغط مطوّل على خانة اللينك واختار لصق.', false);
    }
  });

  form.addEventListener('submit', function (ev) {
    ev.preventDefault();
    if (busy) return;
    var url = urlIn.value.trim();
    if (!url) { showMsg('الصق لينك الفيديو الأول.', false); return; }
    hideMsg();
    card.classList.add('hidden');
    save.classList.add('hidden');
    resetSaveArea();
    prog.classList.add('hidden');
    qualsEl.innerHTML = '';
    setBusy(true, 'بجيب الفيديو…');

    fetch('/api/info', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url: url })
    }).then(function (r) { return r.json(); }).then(function (d) {
      setBusy(false);
      if (!d.ok) { showMsg(d.error || 'حصلت مشكلة.', false); return; }
      current = d;
      render(d);
    }).catch(function () {
      setBusy(false);
      showMsg('مش عارف أوصل للبرنامج. اتأكد إن شاشة الترمنال لسه شغالة.', false);
    });
  });

  function render(d) {
    titleEl.textContent = d.title || 'فيديو';
    thumb.src = d.thumbnail || '';
    thumb.parentNode.style.display = d.thumbnail ? 'flex' : 'none';
    var bits = [];
    if (d.duration_text) bits.push('المدة ' + d.duration_text);
    if (d.uploader) bits.push(d.uploader);
    if (d.source) bits.push(d.source);
    metaEl.innerHTML = '';
    bits.forEach(function (b) {
      var s = document.createElement('span');
      s.textContent = b;
      metaEl.appendChild(s);
    });

    if (d.ffmpeg === false) {
      hint.textContent = 'ffmpeg مش متسطّب على الجهاز، فممكن الفيديو ينزل من غير صوت في بعض المواقع. على الموبايل اكتب: pkg install ffmpeg — وعلى الكمبيوتر نزّله من ffmpeg.org';
      hint.classList.remove('hidden');
    } else {
      hint.classList.add('hidden');
    }

    qualsEl.innerHTML = '';
    (d.qualities || []).forEach(function (q) {
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'q';
      var right = document.createElement('span');
      right.className = 'r';
      var strong = document.createElement('b');
      strong.textContent = q.label;
      right.appendChild(strong);
      if (q.badge) {
        var badge = document.createElement('span');
        badge.className = 'b';
        badge.textContent = q.badge;
        right.appendChild(badge);
      }
      var left = document.createElement('span');
      left.className = 'r';
      if (q.size_text) {
        var size = document.createElement('span');
        size.className = 's';
        size.textContent = q.size_text;
        left.appendChild(size);
      }
      var arrow = document.createElement('span');
      arrow.className = 'arrow';
      arrow.textContent = '↓';
      left.appendChild(arrow);
      b.appendChild(right);
      b.appendChild(left);
      b.addEventListener('click', function () { startDownload(q); });
      qualsEl.appendChild(b);
    });

    card.classList.remove('hidden');
    card.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  function startDownload(q) {
    if (busy || !current) return;
    Array.prototype.forEach.call(qualsEl.children, function (c) { c.classList.remove('sel'); });
    var idx = (current.qualities || []).indexOf(q);
    if (idx >= 0 && qualsEl.children[idx]) qualsEl.children[idx].classList.add('sel');

    save.classList.add('hidden');
    resetSaveArea();
    prog.classList.remove('hidden');
    fill.style.width = '0%';
    pstate.textContent = 'جاري التنزيل…';
    pnum.textContent = '';
    setBusy(true, 'بنزّل…');

    fetch('/api/download', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url: current.page_url || urlIn.value.trim(), quality: q.quality })
    }).then(function (r) { return r.json(); }).then(function (d) {
      if (!d.ok) {
        setBusy(false);
        prog.classList.add('hidden');
        showMsg(d.error || 'مش عارف أبدأ التنزيل.', false);
        return;
      }
      poll(d.job);
    }).catch(function () {
      setBusy(false);
      showMsg('التنزيل وقف. جرّب تاني.', false);
    });
  }

  function poll(jobId) {
    clearInterval(pollTimer);
    pollTimer = setInterval(function () {
      fetch('/api/progress?job=' + encodeURIComponent(jobId))
        .then(function (r) { return r.json(); })
        .then(function (d) {
          if (d.status === 'downloading') {
            var pct = d.percent || 0;
            fill.style.width = pct + '%';
            pstate.textContent = 'جاري التنزيل…';
            var bits = [Math.round(pct) + '%'];
            if (d.speed_text) bits.push(d.speed_text);
            if (d.eta_text) bits.push('باقي ' + d.eta_text);
            pnum.textContent = bits.join(' • ');
          } else if (d.status === 'merging') {
            fill.style.width = '100%';
            pstate.textContent = 'بنجهّز الملف…';
            pnum.textContent = '';
          } else if (d.status === 'done') {
            clearInterval(pollTimer);
            fill.style.width = '100%';
            pstate.textContent = 'خلص';
            pnum.textContent = [d.size_text, d.media_text].filter(Boolean).join(' • ');
            save.href = '/api/file?job=' + encodeURIComponent(jobId);
            save.setAttribute('download', d.filename || 'video.mp4');
            save.classList.remove('hidden');
            save.textContent = 'احفظ الفيديو في تلفونك' + (d.size_text ? ' (' + d.size_text + ')' : '');
            if (isIOS) {
              var bytes = d.size || 0;
              if (canShareFiles() && (!bytes || bytes <= IOS_SHARE_MAX)) {
                shareBtn.classList.remove('hidden');
              } else {
                showIosHelp();
              }
            }
            save.scrollIntoView({ behavior: 'smooth', block: 'center' });
            setBusy(false);
          } else if (d.status === 'error') {
            clearInterval(pollTimer);
            setBusy(false);
            prog.classList.add('hidden');
            showMsg(d.error || 'التنزيل فشل.', false);
          }
        })
        .catch(function () { /* نجرب تاني في اللفة الجاية */ });
    }, 700);
  }
})();
</script>
</body>
</html>
"""


# ----------------------------------------------------------------------------
# السيرفر
# ----------------------------------------------------------------------------
ROUTE_NAMES = {
    "/": "page",
    "/index.html": "page",
    "/healthz": "health",
    "/favicon.ico": "icon",
    "/apple-touch-icon.png": "icon",
    "/apple-touch-icon-precomposed.png": "icon",
    "/icon-192.png": "icon",
    "/icon-512.png": "icon",
    "/manifest.webmanifest": "manifest",
    "/manifest.json": "manifest",
    "/api/info": "info",
    "/api/download": "download",
    "/api/progress": "progress",
    "/api/file": "file",
}


def size_bucket(n):
    try:
        n = int(n)
    except Exception:
        return "-"
    if n <= 0:
        return "0"
    if n < 10 * 1024:
        return "<10k"
    if n < 1024 * 1024:
        return "<1m"
    if n < 50 * 1024 * 1024:
        return "<50m"
    return "50m+"


def error_class(code):
    try:
        c = int(code)
    except Exception:
        return "-"
    if c < 400:
        return "-"
    return "client" if c < 500 else "server"


def job_tag(job_id):
    """بصمة قصيرة للجوب: تربط السطور ببعضها من غير ما تكون مفتاح تنزيل."""
    return hashlib.sha256((job_id or "").encode()).hexdigest()[:8]


def log_line(method, raw_path, host, code, size, ms):
    """سطر لوج من غير أي مسار أو query string أو توكن — اسم المسار وبس."""
    parsed = urlparse(raw_path or "/")
    route = ROUTE_NAMES.get(parsed.path, "other")
    job = ""
    try:
        job = (parse_qs(parsed.query).get("job") or [""])[0]
    except Exception:
        job = ""
    job = job_tag(job) if re.match(r"^[a-f0-9]{8,16}$", job or "") else "-"
    host = (host or "").split(":")[0]
    host = host if re.match(r"^[A-Za-z0-9.-]{3,80}$", host) else "-"
    return "route=%s job=%s host=%s status=%s size=%s ms=%s err=%s mem=%sm" % (
        route, job, host, code, size_bucket(size), ms, error_class(code),
        total_mem_mb() or rss_mb())


class Handler(BaseHTTPRequestHandler):
    server_version = "Nazzel/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # بنسجّل بس اللي في log_request: مفيش مسار ولا query string ولا توكن
        return

    def log_request(self, code="-", size="-"):
        if not logging_on():
            return
        try:
            ms = int((time.time() - getattr(self, "_t0", time.time())) * 1000)
            host = (self.headers.get("Host") if self.headers else "") or ""
            line = log_line(self.command or "-", self.path, host, code,
                            getattr(self, "_size", size), ms)
            sys.stderr.write("%s %s %s\n" % (time.strftime("%H:%M:%S"), self.command or "-", line))
        except Exception:
            pass

    # -- أدوات -------------------------------------------------------------
    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self._size = len(body)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        raw = self.rfile.read(n) if n else b""
        try:
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return {}

    # -- المسارات ----------------------------------------------------------
    def do_GET(self):
        self._t0 = time.time()
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/healthz":
            self._send(200, b"ok", "text/plain; charset=utf-8")
        elif path in ("/", "/index.html"):
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif path == "/favicon.ico":
            self._send(200, ICON_BYTES["icon-192.png"], "image/png")
        elif path in ("/manifest.json", "/manifest.webmanifest"):
            self._send(200, MANIFEST.encode("utf-8"),
                       "application/manifest+json; charset=utf-8")
        elif path in ICON_ROUTES:
            self._send(200, ICON_BYTES[ICON_ROUTES[path]], "image/png")
        elif path == "/api/progress":
            qs = parse_qs(parsed.query)
            job = self._get_job((qs.get("job") or [""])[0])
            if not job:
                self._json({"status": "error", "error": "الجلسة دي انتهت. جرّب من الأول."}, 404)
                return
            self._json({
                "status": job["status"],
                "percent": job["percent"],
                "speed_text": (human_size(job["speed"]) + "/ث") if job.get("speed") else "",
                "eta_text": mmss(job.get("eta")),
                "filename": job.get("filename") or "",
                "size": job.get("size") or 0,
                "size_text": human_size(job.get("size")),
                "media_text": job.get("media_text") or "",
                "error": job.get("error"),
            })
        elif path == "/api/file":
            qs = parse_qs(parsed.query)
            self._serve_file((qs.get("job") or [""])[0])
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        self._t0 = time.time()
        path = urlparse(self.path).path
        data = self._body()
        if path == "/api/info":
            self._json(api_info(data.get("url")))
        elif path == "/api/download":
            url = (data.get("url") or "").strip()
            if not re.match(r"^https?://", url, re.I):
                self._json({"ok": False, "error": "اللينك مش صح."})
                return
            if yt_dlp is None:
                self._json({"ok": False, "error": "مكتبة yt-dlp مش متسطبة. اكتب: pip install yt-dlp"})
                return
            try:
                if shutil.disk_usage(tempfile.gettempdir()).free < 400 * 1024 * 1024:
                    self._json({"ok": False, "error": "مساحة السيرفر اتملّت مؤقتًا. استنى دقيقة وجرّب تاني."})
                    return
            except Exception:
                pass
            with JOBS_LOCK:
                active = sum(1 for j in JOBS.values()
                             if j.get("status") in ("starting", "downloading", "merging"))
            if active >= MAX_ACTIVE_JOBS:
                self._json({"ok": False, "error": "الموقع مشغول دلوقتي بتنزيلات تانية. استنى دقيقة وجرّب تاني."})
                return
            job = new_job(url, data.get("quality") or "best")
            threading.Thread(target=run_job, args=(job,), daemon=True).start()
            self._json({"ok": True, "job": job["id"]})
        else:
            self._json({"error": "not found"}, 404)

    # -- helpers -----------------------------------------------------------
    def _get_job(self, job_id):
        with JOBS_LOCK:
            return JOBS.get(job_id)

    def _serve_file(self, job_id):
        job = self._get_job(job_id)
        if not job or not job.get("path") or not os.path.isfile(job["path"]):
            self._json({"error": "الملف مش جاهز."}, 404)
            return
        path = job["path"]
        name = job.get("filename") or "video.mp4"
        size = os.path.getsize(path)
        self._size = size
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", content_disposition(name))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            with open(path, "rb") as fh:
                while True:
                    chunk = fh.read(CHUNK)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            # نمسح الملف بعد ما يتبعت للمتصفح (المتصفح بيحفظ نسخة عنده)
            def _later():
                time.sleep(3)
                shutil.rmtree(job.get("dir") or "", ignore_errors=True)
                with JOBS_LOCK:
                    JOBS.pop(job_id, None)
            threading.Thread(target=_later, daemon=True).start()


# ----------------------------------------------------------------------------
# التشغيل
# ----------------------------------------------------------------------------
def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def pick_port(host, port, tries=12):
    for p in range(port, port + tries):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((host, p))
            s.close()
            return p
        except OSError:
            continue
    return port


def open_browser(url):
    try:
        opener = shutil.which("termux-open-url")
        if opener:
            import subprocess
            subprocess.Popen([opener, url])
            return
        webbrowser.open(url)
    except Exception:
        pass


def main():
    ap = argparse.ArgumentParser(description="نزّل — موقع تنزيل فيديو")
    ap.add_argument("--host", default=os.environ.get("HOST", ""),
                    help="عنوان الاستماع (على الاستضافة: 0.0.0.0)")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--no-open", action="store_true", help="ميفتحش المتصفح لوحده")
    args = ap.parse_args()

    if yt_dlp is None:
        print("!")
        print("!  مكتبة yt-dlp مش متسطبة.")
        print("!  اكتب: pip install -r requirements.txt")
        print("!")
        return 1

    on_server = bool(os.environ.get("PORT"))
    host = args.host or ("0.0.0.0" if on_server else "127.0.0.1")
    port = args.port if on_server else pick_port(host, args.port)

    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    threading.Thread(target=cleanup_loop, daemon=True).start()

    line = "=" * 52
    print(line)
    print("  %s  شغال على %s:%d" % (APP_NAME, host, port))
    print(line)
    if not on_server:
        print("  افتح في المتصفح:  http://127.0.0.1:%d" % port)
        if host == "0.0.0.0":
            print("  ومن أي جهاز على نفس الشبكة:  http://%s:%d" % (lan_ip(), port))
    print("  ffmpeg: %s" % ("موجود ✓ (دمج الصوت مع الصورة)" if HAS_FFMPEG
                            else "مش موجود — هينزّل أفضل ملف جاهز بس"))
    print("  الملفات المؤقتة بتتمسح لوحدها بعد ما تتبعت.")
    print(line)

    if not on_server and not args.no_open:
        threading.Thread(target=open_browser, args=("http://127.0.0.1:%d" % port,), daemon=True).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nتمام، قفلت.")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
