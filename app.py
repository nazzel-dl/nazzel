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
import json
import os
import re
import shutil
import socket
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
MAX_ACTIVE_JOBS = 3        # سيرفر مجاني = موارد قليلة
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
    if "ffmpeg" in m:
        return ("محتاج ffmpeg عشان يدمج الصورة مع الصوت. على الموبايل: pkg install ffmpeg "
                "وعلى الكمبيوتر نزّله من ffmpeg.org، وبعدها جرّب تاني.")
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
def build_format(quality):
    q = (quality or "best").strip()
    if q == "audio":
        return "bestaudio/best"
    if not HAS_FFMPEG:
        if q in ("best", ""):
            return "best[ext=mp4]/best"
        return "best[height<=%s][ext=mp4]/best[height<=%s]/best" % (q, q)
    if q in ("best", ""):
        return "bestvideo*+bestaudio/best"
    return ("bestvideo*[height<=%s]+bestaudio/best[height<=%s]/best" % (q, q))


def quality_list(info):
    formats = [f for f in (info.get("formats") or []) if f]
    audio_size = 0
    heights = {}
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
            if size > heights.get(h, 0):
                heights[h] = size
    if not heights and info.get("height"):
        heights[info["height"]] = info.get("filesize") or info.get("filesize_approx") or 0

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
        "badge": ("%dp" % top) if top else "",
        "size": best_size,
        "size_text": human_size(best_size),
    })

    notes = {2160: "4K", 1440: "2K", 1080: "Full HD", 720: "HD", 480: "SD", 360: "SD", 240: "SD"}
    shown = [h for h in sorted(heights, reverse=True) if h >= 144] or sorted(heights, reverse=True)
    for h in shown[:8]:
        size = heights[h] + (audio_size if HAS_FFMPEG else 0)
        out.append({
            "quality": str(h),
            "label": "%dp" % h,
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

    def hook(d):
        st = d.get("status")
        if st == "downloading":
            job["status"] = "downloading"
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            got = d.get("downloaded_bytes") or 0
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
        "concurrent_fragment_downloads": 4,
        "windowsfilenames": True,
    }
    if HAS_FFMPEG:
        opts["merge_output_format"] = "mp4"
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
PAGE = r"""<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0a0f14">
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
            pnum.textContent = d.size_text || '';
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
class Handler(BaseHTTPRequestHandler):
    server_version = "Nazzel/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if os.environ.get("NAZZEL_VERBOSE"):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # -- أدوات -------------------------------------------------------------
    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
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
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/healthz":
            self._send(200, b"ok", "text/plain; charset=utf-8")
        elif path in ("/", "/index.html"):
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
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
                "error": job.get("error"),
            })
        elif path == "/api/file":
            qs = parse_qs(parsed.query)
            self._serve_file((qs.get("job") or [""])[0])
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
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
