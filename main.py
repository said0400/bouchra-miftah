#!/usr/bin/env python3
"""Best-effort public Facebook video/Reel monitor -> WhatsApp (GREEN-API).
Only publicly accessible content. No login / CAPTCHA / privacy bypass.

Modes:
  python main.py             normal run (needs the GREEN_API_* secrets)
  python main.py --dry-run   real listing/download/render, but NO WhatsApp message and the
                             real processed.json is not touched
  python main.py --test      offline self-test of the whole logic with fake network/sending
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time

import requests
from yt_dlp import YoutubeDL

ROOT = pathlib.Path(__file__).resolve().parent
CFG_FILE = ROOT / "config.json"
STATE_FILE = ROOT / "processed.json"
LOG = logging.getLogger("fbmonitor")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
FB_WATCH = "https://www.facebook.com/watch/?v="
SECRET_ENV = ("GREEN_API_TOKEN", "GREEN_API_ID_INSTANCE", "WHATSAPP_PHONE",
              "GREEN_API_URL", "GREEN_API_MEDIA_URL")
TERMINAL = {"done", "baseline", "skipped", "gave_up"}
DRY = False                      # --dry-run: never call the WhatsApp API
DEADLINE: float | None = None    # absolute time.time() after which no new work may start


# --- CONFIG-SCHEMA-BEGIN (the self-test ignores this block when checking that every key is used)
DEFAULTS = {
    "facebook_page_url": "",
    "listing_method": "auto",
    "listing_urls": [],
    "manual_urls": [],
    "max_scan_items": 40,
    "max_items_per_run": 3,
    "max_item_age_hours": 0,
    "skip_existing_on_first_run": True,
    "state_max_items": 1000,
    "max_attempts": 5,
    "retry_backoff_minutes": 30,
    "ambiguous_send_policy": "skip",
    "checkpoint_push": True,
    "run_deadline_minutes": 30,
    "min_item_seconds": 180,
    "download_timeout_seconds": 600,
    "ffmpeg_timeout": 900,
    "api_timeout": 180,
    "max_source_mb": 300,
    "max_source_seconds": 300,
    "max_download_height": 1080,
    "max_video_mb": 15,
    "foreground_ratio": "4:5",
    "speed": 1.34,
    "x264_preset": "medium",
    "crf_start": 23,
    "audio_bitrate": "64k",
    "caption_panel_height": 570,
    "caption_font_size": 40,
    "caption_line_height": 54,
    "caption_max_lines": 9,
    "max_caption_chars": 1200,
    "font_path": "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "send_post_text": True,
    "video_caption_prefix": "الفيديو المعالج:",
    "text_message_header": "النص الأصلي للمنشور:",
    "max_whatsapp_text_chars": 4000,
}
POSITIVE = ("max_scan_items", "max_items_per_run", "max_attempts", "run_deadline_minutes",
            "download_timeout_seconds", "ffmpeg_timeout", "api_timeout", "max_source_mb",
            "max_source_seconds", "max_video_mb", "speed", "caption_panel_height",
            "caption_font_size", "caption_line_height", "caption_max_lines", "max_caption_chars",
            "max_whatsapp_text_chars", "state_max_items")
NON_NEGATIVE = ("retry_backoff_minutes", "max_item_age_hours", "min_item_seconds")
CHOICES = {
    "listing_method": ("auto", "ytdlp", "scrape"),
    "ambiguous_send_policy": ("skip", "retry"),
    "foreground_ratio": ("4:5", "3:4"),
    "x264_preset": ("ultrafast", "superfast", "veryfast", "faster", "fast",
                    "medium", "slow", "slower", "veryslow"),
}
# --- CONFIG-SCHEMA-END


class TimeBudgetExceeded(RuntimeError):
    """The run's time budget is exhausted: stop cleanly, do NOT count it as a failed attempt."""


class SendError(RuntimeError):
    """definite=True  -> the message was certainly NOT delivered (safe to retry).
       definite=False -> unknown whether WhatsApp received it (retry could duplicate)."""
    def __init__(self, msg, definite):
        super().__init__(msg)
        self.definite = definite


# ---------------------------------------------------------------- config
def validate_cfg(cfg):
    for key, default in DEFAULTS.items():
        v = cfg[key]
        if isinstance(default, bool):
            ok = isinstance(v, bool)
        elif isinstance(default, (int, float)):
            ok = isinstance(v, (int, float)) and not isinstance(v, bool)
        else:
            ok = isinstance(v, type(default))
        if not ok:
            raise RuntimeError(f"config.json: '{key}' must be {type(default).__name__}")
    for key in POSITIVE:
        if cfg[key] <= 0:
            raise RuntimeError(f"config.json: '{key}' must be > 0")
    for key in NON_NEGATIVE:
        if cfg[key] < 0:
            raise RuntimeError(f"config.json: '{key}' must be >= 0")
    for key, allowed in CHOICES.items():
        if cfg[key] not in allowed:
            raise RuntimeError(f"config.json: '{key}' must be one of {', '.join(allowed)}")
    if not 1.0 <= cfg["speed"] <= 2.5:
        raise RuntimeError("config.json: 'speed' must be between 1.0 and 2.5")
    if not 15 <= cfg["crf_start"] <= 35:
        raise RuntimeError("config.json: 'crf_start' must be between 15 and 35")
    if not 240 <= cfg["max_download_height"] <= 2160:
        raise RuntimeError("config.json: 'max_download_height' must be between 240 and 2160")
    if cfg["max_video_mb"] > 100:
        raise RuntimeError("config.json: 'max_video_mb' cannot exceed 100 (GREEN-API limit)")
    if cfg["min_item_seconds"] >= cfg["run_deadline_minutes"] * 60:
        raise RuntimeError("config.json: 'min_item_seconds' must be smaller than run_deadline_minutes")
    if not (cfg["facebook_page_url"] or cfg["listing_urls"] or cfg["manual_urls"]):
        raise RuntimeError("config.json: set facebook_page_url (or listing_urls / manual_urls)")
    if not pathlib.Path(cfg["font_path"]).exists():
        raise RuntimeError("config.json: font_path does not exist: " + cfg["font_path"])


def get_cfg(path=None):
    raw = load_json(path or CFG_FILE, {})
    unknown = sorted(set(raw) - set(DEFAULTS))
    if unknown:
        LOG.warning("config.json: unknown/ignored keys (typo?): %s", ", ".join(unknown))
    cfg = {**DEFAULTS, **{k: v for k, v in raw.items() if k in DEFAULTS}}
    validate_cfg(cfg)
    return cfg


# ---------------------------------------------------------------- helpers
def redact(text) -> str:
    """Remove secrets (token, instance id, phone, hosts) from any message."""
    text = str(text)
    for name in SECRET_ENV:
        value = os.environ.get(name, "").strip()
        if value:
            text = text.replace(value, "***")
            digits = re.sub(r"\D", "", value)
            if name == "WHATSAPP_PHONE" and len(digits) >= 8:
                text = text.replace(digits, "***")
    return re.sub(r"(waInstance\d+/\w+/)[^\s/'\"]+", r"\1***", text)


def load_json(path, default):
    try:
        return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def atomic_write(path, obj):
    path = pathlib.Path(path)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def time_left() -> float:
    return float("inf") if DEADLINE is None else DEADLINE - time.time()


def bounded(seconds, floor=20):
    """A timeout that never exceeds the remaining run budget."""
    left = time_left()
    if left < floor:
        raise TimeBudgetExceeded("run time budget exhausted")
    return min(seconds, left)


def cmd(args, timeout=1200):
    limit = bounded(timeout)
    try:
        p = subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=limit)
    except subprocess.TimeoutExpired:
        if limit < timeout:
            raise TimeBudgetExceeded("time budget ended while running " + str(args[0])) from None
        raise RuntimeError(f"{args[0]} timed out after {int(timeout)}s") from None
    if p.returncode:
        raise RuntimeError(redact(p.stderr[-2000:]))
    return p.stdout.strip()


# ---------------------------------------------------------------- listing
ID_PATTERNS = [re.compile(p) for p in (
    r"/reel/(\d{8,})",
    r"/videos/(?:[\w.\-%]+/)?(\d{8,})",
    r"/watch/?\?v=(\d{8,})",
    r"[?&]v=(\d{8,})",
    r'"video_id":"(\d{8,})"',
)]


def scrape_ids(text: str) -> list[str]:
    """Extract video ids from page HTML / RSS / plain URLs, keeping page order."""
    text = text.replace("\\/", "/").replace("&amp;", "&")
    hits = []
    for rx in ID_PATTERNS:
        hits += [(m.start(), m.group(1)) for m in rx.finditer(text)]
    return list(dict.fromkeys(vid for _, vid in sorted(hits)))


def listing_urls(cfg, for_ytdlp=False) -> list[str]:
    urls = list(cfg["listing_urls"])
    page = cfg["facebook_page_url"].strip().rstrip("/")
    if page:
        if not page.startswith(("https://", "http://")):
            raise ValueError("Use a complete Facebook URL")
        base = re.sub(r"/(videos|reels)/?$", "", page, flags=re.I)
        urls += [base + "/videos", base + "/reels"]
        if not for_ytdlp:
            urls += [base.replace("://www.facebook.com", "://m.facebook.com") + "/videos", base]
    return list(dict.fromkeys(urls))


def dedupe(entries):
    seen, out = set(), []
    for e in entries:
        if e["id"] not in seen:
            seen.add(e["id"])
            out.append(e)
    return out


def list_with_ytdlp(cfg):
    """Method 1: let yt-dlp list the page/feed. Returns (entries, errors)."""
    found, errors = [], []
    for url in listing_urls(cfg, for_ytdlp=True):
        opts = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist",
                "skip_download": True, "playlistend": cfg["max_scan_items"],
                "socket_timeout": 25, "retries": 1}
        try:
            bounded(60)
            with YoutubeDL(opts) as ydl:
                data = ydl.extract_info(url, download=False) or {}
            for e in data.get("entries") or []:
                if not e:
                    continue
                vid = str(e.get("id") or "")
                if not re.fullmatch(r"\d{8,}", vid):
                    ids = scrape_ids(str(e.get("url") or e.get("webpage_url") or ""))
                    vid = ids[0] if ids else ""
                if vid:
                    found.append({"id": vid, "webpage_url": FB_WATCH + vid,
                                  "timestamp": e.get("timestamp")})
        except TimeBudgetExceeded:
            raise
        except Exception as ex:
            errors.append(f"yt-dlp {url}: {redact(str(ex))[:120]}")
    return dedupe(found), errors


def fetch_page(url) -> str:
    r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
                     timeout=bounded(30, 10))
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}")
    return r.text


def list_with_scraper(cfg):
    """Method 2 (fallback): scrape video ids from public HTML / RSS. Returns (entries, errors)."""
    ids, errors = [], []
    for url in listing_urls(cfg):
        try:
            ids += scrape_ids(fetch_page(url))
        except TimeBudgetExceeded:
            raise
        except Exception as ex:
            errors.append(f"scrape {url}: {type(ex).__name__} {str(ex)[:60]}")
    return [{"id": i, "webpage_url": FB_WATCH + i, "timestamp": None} for i in dict.fromkeys(ids)], errors


def candidates(cfg) -> list[dict]:
    """Newest-first candidates: yt-dlp first, HTML scraper as fallback, then manual_urls."""
    method, errors, entries, used = cfg["listing_method"], [], [], ""
    if method in ("auto", "ytdlp"):
        entries, errs = list_with_ytdlp(cfg)
        errors += errs
        used = "yt-dlp"
        if not entries and method == "auto":
            LOG.warning("yt-dlp listing returned nothing; falling back to HTML scraper")
    if not entries and method in ("auto", "scrape"):
        entries, errs = list_with_scraper(cfg)
        errors += errs
        used = "html-scraper"
    manual = [{"id": i, "webpage_url": FB_WATCH + i, "timestamp": None}
              for u in cfg["manual_urls"] for i in scrape_ids(u)]
    entries = dedupe(entries + manual)[: cfg["max_scan_items"]]
    if not entries:
        raise RuntimeError("No videos found (Facebook may show a login wall to this server). "
                           "Details: " + " | ".join(errors or ["no listing urls"]) +
                           ". Use listing_urls (RSS/bridge) or manual_urls in config.json.")
    LOG.info("Listing via %s%s: %d candidates", used, " (+manual)" if manual else "", len(entries))
    return entries


def order_oldest_first(entries):
    """Real timestamps if every entry has one; otherwise reverse the newest-first page order."""
    if entries and all(e.get("timestamp") for e in entries):
        return sorted(entries, key=lambda e: e["timestamp"])
    return list(reversed(entries))


# ---------------------------------------------------------------- yt-dlp
def info_for(url):
    bounded(45)
    opts = {"quiet": True, "no_warnings": True, "skip_download": True,
            "socket_timeout": 25, "retries": 2}
    with YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False) or {}


def download(url, folder, cfg):
    """yt-dlp in a subprocess so the download can be killed when its time budget ends."""
    h = int(cfg["max_download_height"])
    cmd([sys.executable, "-m", "yt_dlp", "--quiet", "--no-warnings", "--no-progress",
         "-f", f"bv*[height<={h}]+ba/b[height<={h}]/b", "--merge-output-format", "mp4",
         "-o", str(folder / "input.%(ext)s"),
         "--max-filesize", f"{int(cfg['max_source_mb'])}M",
         "--socket-timeout", "30", "--retries", "3", "--fragment-retries", "3", url],
        timeout=cfg["download_timeout_seconds"])
    files = [f for f in folder.glob("input.*") if f.suffix not in (".part", ".ytdl") and f.stat().st_size > 0]
    if not files:
        raise RuntimeError("No source file downloaded (maybe larger than max_source_mb, or not public)")
    return files[0]


# ---------------------------------------------------------------- media
def has_audio(src):
    out = cmd(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
               "stream=index", "-of", "csv=p=0", str(src)], timeout=45)
    return bool(out.strip())


def probe_duration(src) -> float:
    return float(cmd(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                      "-of", "default=noprint_wrappers=1:nokey=1", str(src)], timeout=45))


EMOJI_RE = re.compile("[\U00010000-\U0010ffff\u2600-\u27bf\ufe0f]")


def make_caption(text, out, cfg):
    from PIL import Image, ImageDraw, ImageFont
    import arabic_reshaper
    from bidi.algorithm import get_display

    W, H = 1080, int(cfg["caption_panel_height"])
    image = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    text = EMOJI_RE.sub("", text or "").strip()[: int(cfg["max_caption_chars"])]
    if not text:                      # no text -> fully transparent panel
        image.save(out)
        return
    font = ImageFont.truetype(cfg["font_path"], int(cfg["caption_font_size"]))

    def shape(s):
        return get_display(arabic_reshaper.reshape(s))

    def width(s):
        return draw.textbbox((0, 0), shape(s), font=font)[2]

    max_w = W - 120
    lines = []
    for para in text.splitlines() or [text]:
        cur = ""
        for word in para.split():
            while width(word) > max_w and len(word) > 1:      # very long word: hard split
                k = len(word)
                while k > 1 and width(word[:k]) > max_w:
                    k -= 1
                if cur:
                    lines.append(cur)
                    cur = ""
                lines.append(word[:k])
                word = word[k:]
            candidate = (cur + " " + word).strip()
            if width(candidate) > max_w and cur:
                lines.append(cur)
                cur = word
            else:
                cur = candidate
        if cur:
            lines.append(cur)
    max_lines = int(cfg["caption_max_lines"])
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip() + " …"
    lh = int(cfg["caption_line_height"])
    draw.rounded_rectangle((28, 20, W - 28, H - 20), radius=34, fill=(0, 0, 0, 168))
    y = max(35, (H - lh * len(lines)) // 2)
    for line in lines:
        draw.text((W - 60, y), shape(line), font=font, fill="white", anchor="ra",
                  stroke_width=1, stroke_fill=(0, 0, 0, 255))
        y += lh
    image.save(out)


def build_filter(fw, fh, x, y, out_w, out_h, speed):
    fc = (
        # speed-up BEFORE split so background and foreground stay in sync; cap at 30 fps
        f"[0:v]setpts=PTS/{speed},fps=30,split=2[b0][f0];"
        # blurred background made at low resolution (fast + compresses to almost nothing)
        "[b0]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,"
        "boxblur=10:3,eq=brightness=-0.18:saturation=0.75,scale=1080:1920:flags=bicubic[bg];"
        f"[f0]scale={fw}:{fh}:force_original_aspect_ratio=decrease:flags=lanczos,"
        f"pad={fw}:{fh}:(ow-iw)/2:(oh-ih)/2:black[fg];"
        f"[bg][fg]overlay={x}:{y}:shortest=1[base];"
        "[1:v]format=rgba[cap];"
        "[base][cap]overlay=0:25:shortest=1,format=yuv420p"
    )
    if out_w != 1080:
        fc += f",scale={out_w}:{out_h}:flags=lanczos"
    return fc + "[v]"


def parse_bitrate(value) -> int:
    s = str(value).strip().lower()
    return int(re.sub(r"\D", "", s) or 64) * (1000 if s.endswith("k") else 1)


def encode(src, caption, out, cfg, audio, crf, out_w, vkbps, fw, fh, x, y):
    speed = cfg["speed"]
    out_h = out_w * 16 // 9
    args = ["ffmpeg", "-y", "-i", str(src), "-loop", "1", "-i", str(caption),
            "-filter_complex", build_filter(fw, fh, x, y, out_w, out_h, speed), "-map", "[v]"]
    if audio:
        args += ["-map", "0:a:0", "-filter:a", f"atempo={speed}"]
    else:
        args += ["-an"]
    args += ["-c:v", "libx264", "-preset", cfg["x264_preset"],
             "-crf", str(crf), "-maxrate", f"{vkbps}k", "-bufsize", f"{vkbps * 2}k",
             "-profile:v", "high", "-pix_fmt", "yuv420p"]
    if audio:
        args += ["-c:a", "aac", "-b:a", str(cfg["audio_bitrate"])]
    args += ["-movflags", "+faststart", "-shortest", str(out)]
    cmd(args, timeout=cfg["ffmpeg_timeout"])


def quality_ladder(cfg):
    c = int(cfg["crf_start"])
    return [(1080, c + 2 * i) for i in range(5)] + [(720, c + 4), (720, c + 7), (720, c + 10)]


def render(src, text, out, cfg):
    """Render once from the ORIGINAL source (no generation loss). Highest quality that fits the
    size limit: CRF crf_start capped by a bitrate computed from the duration; only if the file is
    still too big, CRF is raised step by step and finally the size drops to 720x1280."""
    fw, fh = (864, 1080) if cfg["foreground_ratio"] == "4:5" else (810, 1080)
    x, y = (1080 - fw) // 2, 760
    caption = out.with_suffix(".png")
    make_caption(text, caption, cfg)
    try:
        audio = has_audio(src)
        out_dur = max(probe_duration(src) / cfg["speed"], 0.5)
        limit = int(float(cfg["max_video_mb"]) * 1024 * 1024)
        abr = parse_bitrate(cfg["audio_bitrate"]) if audio else 0
        vk = max(int((limit * 0.95 * 8 / out_dur - abr) * 0.97 / 1000), 100)
        for out_w, crf in quality_ladder(cfg):
            out.unlink(missing_ok=True)
            encode(src, caption, out, cfg, audio, crf, out_w, vk, fw, fh, x, y)
            size = out.stat().st_size if out.exists() else 0
            LOG.info("render %dp crf=%d -> %.2f MB (limit %.1f MB)", out_w * 16 // 9, crf,
                     size / 1048576, limit / 1048576)
            if 0 < size <= limit:
                return out
            if size > limit:        # encoder overshot the cap: tighten the bitrate for the next rung
                vk = max(int(vk * limit / size * 0.92), 100)
        raise RuntimeError(f"Could not fit video under {cfg['max_video_mb']} MB")
    finally:
        caption.unlink(missing_ok=True)


# ---------------------------------------------------------------- GREEN-API
def normalize_chat(phone):
    digits = re.sub(r"\D", "", phone)
    if len(digits) < 8:
        raise ValueError("WhatsApp phone number needs country code")
    return digits + "@c.us"


def api_call(method, payload, cfg, upload=None):
    host = os.environ["GREEN_API_URL"].strip().rstrip("/")
    if upload:
        host = (os.environ.get("GREEN_API_MEDIA_URL") or host).strip().rstrip("/")
    endpoint = (f"{host}/waInstance{os.environ['GREEN_API_ID_INSTANCE'].strip()}"
                f"/{method}/{os.environ['GREEN_API_TOKEN'].strip()}")
    read_timeout = bounded(cfg["api_timeout"], 30)       # raises BEFORE sending if no time left
    try:
        if upload:
            with open(upload, "rb") as f:
                resp = requests.post(endpoint, data=payload, timeout=(10, read_timeout),
                                     files={"file": (pathlib.Path(upload).name, f, "video/mp4")})
        else:
            resp = requests.post(endpoint, json=payload, timeout=(10, read_timeout))
    except requests.ConnectTimeout:
        raise SendError("GREEN-API connect timeout", True) from None      # never connected
    except requests.RequestException as ex:
        raise SendError("GREEN-API request failed: " + type(ex).__name__, False) from None
    if resp.status_code >= 400:     # never include the URL (it contains the token)
        raise SendError(f"GREEN-API HTTP {resp.status_code}: {redact(resp.text[:300])}",
                        resp.status_code < 500)
    try:
        data = resp.json()
    except ValueError:
        raise SendError("GREEN-API returned non-JSON response", False) from None
    if not data.get("idMessage"):
        raise SendError("GREEN-API did not return idMessage: " + redact(json.dumps(data)[:300]), False)
    return data["idMessage"]


def send_video(file, cfg, url):
    caption = (cfg["video_caption_prefix"] + " " + url).strip()[:1024]
    if DRY:
        LOG.info("[dry-run] would send video %s (%.2f MB)", pathlib.Path(file).name,
                 pathlib.Path(file).stat().st_size / 1048576)
        return "dry-run"
    return api_call("sendFileByUpload",
                    {"chatId": normalize_chat(os.environ["WHATSAPP_PHONE"]), "caption": caption},
                    cfg, upload=file)


def send_text(text, cfg):
    if DRY:
        LOG.info("[dry-run] would send text (%d chars)", len(text))
        return "dry-run"
    return api_call("sendMessage",
                    {"chatId": normalize_chat(os.environ["WHATSAPP_PHONE"]),
                     "message": text[: cfg["max_whatsapp_text_chars"]]}, cfg)


# ---------------------------------------------------------------- state
def persist(state):
    atomic_write(STATE_FILE, state)


def load_state():
    state = load_json(STATE_FILE, {})
    state.setdefault("items", {})
    state.setdefault("next_seq", 0)
    return state


def new_item(url):
    return {"url": url, "video_sent": False, "text_sent": False, "status": "queued", "attempts": 0}


def checkpoint(cfg, why):
    """Push processed.json right after a successful send so a later crash cannot cause a resend."""
    if DRY or not cfg["checkpoint_push"] or os.environ.get("GITHUB_ACTIONS") != "true":
        return
    def git(*a):
        return subprocess.run(["git", *a], cwd=ROOT, text=True, capture_output=True, timeout=90)
    try:
        git("add", STATE_FILE.name)
        if git("diff", "--cached", "--quiet").returncode == 0:
            return
        git("commit", "-m", "Checkpoint: " + why)
        for _ in range(2):
            if git("pull", "--rebase", "--autostash").returncode == 0 and git("push").returncode == 0:
                return
        LOG.warning("checkpoint push failed (the final save step will retry)")
    except Exception as ex:
        LOG.warning("checkpoint skipped: %s", type(ex).__name__)


def prune_state(state, cfg, current_ids):
    """Keep processed.json small: drop the oldest finished items that are no longer in the listing."""
    items = state["items"]
    excess = len(items) - cfg["state_max_items"]
    if excess <= 0:
        return 0
    old = sorted((it.get("seq", -1), k) for k, it in items.items()
                 if it["status"] in TERMINAL and k not in current_ids)
    for _, k in old[:excess]:
        del items[k]
    return min(excess, len(old))


def plan_queue(state, entries, cfg, now=None):
    """Register new videos as 'queued' (oldest first, so order is kept even when more videos
    arrive than max_items_per_run) and return the keys to process now, in chronological order.
    Failed items wait for an exponential backoff instead of blocking the videos behind them."""
    now = now or time.time()
    items = state["items"]
    for e in order_oldest_first([e for e in entries if e["id"] not in items]):
        it = new_item(e["webpage_url"])
        it.update(discovered_at=int(now), seq=state["next_seq"])
        if e.get("timestamp"):
            it["published_at"] = int(e["timestamp"])
        state["next_seq"] += 1
        items[e["id"]] = it
    due = []
    for key, it in items.items():
        if it["status"] in TERMINAL:
            continue
        n = int(it.get("attempts", 0))
        if n >= cfg["max_attempts"]:
            it["status"] = "gave_up"
            continue
        if n and now < it.get("last_attempt", 0) + cfg["retry_backoff_minutes"] * 60 * 2 ** (n - 1):
            continue
        due.append((it.get("seq", 0), key))
    return [k for _, k in sorted(due)][: cfg["max_items_per_run"]]


# ---------------------------------------------------------------- processing
def resolve_ambiguous(item, cfg):
    """A send whose outcome is unknown (timeout / crash while 'pending'): apply the policy."""
    for part, pending in (("video", "video_send_pending"), ("text", "text_send_pending")):
        if (item.get("send_unknown") == part or item.get("status") == pending) and not item.get(part + "_sent"):
            if cfg["ambiguous_send_policy"] == "skip":
                item[part + "_sent"] = True
                item[part + "_assumed"] = True
                LOG.warning("previous %s send outcome unknown -> assuming delivered (no duplicate)", part)
            else:
                LOG.warning("previous %s send outcome unknown -> sending again", part)
    item.pop("send_unknown", None)


def skip(item, state, reason):
    item["status"] = "skipped"
    item["last_error"] = reason
    persist(state)
    LOG.info("skipped: %s", reason)


def process_one(key, url, state, cfg):
    item = state["items"].setdefault(key, new_item(url))
    resolve_ambiguous(item, cfg)
    persist(state)
    want_text = cfg["send_post_text"]
    if item.get("video_sent") and (item.get("text_sent") or not want_text):
        item["status"] = "done"
        persist(state)
        return
    info = info_for(url)
    if not item.get("video_sent"):
        if info.get("duration") and info["duration"] > cfg["max_source_seconds"]:
            return skip(item, state, f"duration {int(info['duration'])}s > max_source_seconds")
        ts = info.get("timestamp") or item.get("published_at")
        if cfg["max_item_age_hours"] and ts and time.time() - ts > cfg["max_item_age_hours"] * 3600:
            return skip(item, state, "older than max_item_age_hours")
    text = (info.get("description") or info.get("title") or "").strip()

    if not item.get("video_sent"):          # video already sent -> never download/render/send again
        with tempfile.TemporaryDirectory(prefix="fbmonitor-") as td:
            folder = pathlib.Path(td)
            item["status"] = "download_pending"; persist(state)
            src = download(url, folder, cfg)
            item["status"] = "render_pending"; persist(state)
            out = render(src, text, folder / "reel.mp4", cfg)
            item["status"] = "video_send_pending"; persist(state)
            try:
                msgid = send_video(out, cfg, url)
            except SendError as ex:
                if not ex.definite:
                    item["send_unknown"] = "video"
                raise
            item.update(video_sent=True, video_message_id=msgid, status="video_sent")
            persist(state)
            checkpoint(cfg, "video sent " + key)

    if want_text and text and not item.get("text_sent"):
        item["status"] = "text_send_pending"; persist(state)
        try:
            msgid = send_text(f"{cfg['text_message_header']}\n\n{text}\n\n{url}", cfg)
        except SendError as ex:
            if not ex.definite:
                item["send_unknown"] = "text"
            raise
        item.update(text_sent=True, text_message_id=msgid, status="text_sent")
        persist(state)
        checkpoint(cfg, "text sent " + key)
    item["status"] = "done"
    item["completed_at"] = int(time.time())
    item.pop("last_error", None)
    persist(state)


def execute(state, cfg, keys):
    failures = 0
    for key in keys:
        if time_left() < cfg["min_item_seconds"]:
            LOG.warning("not enough run time left for another item; the rest waits for the next run")
            break
        item = state["items"][key]
        try:
            process_one(key, item["url"], state, cfg)
            LOG.info("Processed %s (%s)", key, state["items"][key]["status"])
        except TimeBudgetExceeded as ex:       # not a failure: resume next run, no attempt counted
            item["status"] = "video_sent" if item.get("video_sent") else "queued"
            persist(state)
            LOG.warning("Time budget ended during %s: %s", key, ex)
            break
        except Exception as ex:
            failures += 1
            item["attempts"] = int(item.get("attempts", 0)) + 1
            item["status"] = "gave_up" if item["attempts"] >= cfg["max_attempts"] else "failed"
            item["last_error"] = redact(ex)[:600]
            item["last_attempt"] = int(time.time())
            persist(state)
            LOG.error("Failed %s (attempt %d): %s", key, item["attempts"], item["last_error"])
    return failures


def bootstrap(state, entries, cfg):
    """First run: remember what already exists instead of flooding WhatsApp with old videos.
    Returns True when the run should stop here (baseline recorded, nothing to send)."""
    if state.get("initialized"):
        return False
    state["initialized"] = True
    if not cfg["skip_existing_on_first_run"]:
        return False
    for e in order_oldest_first(entries):
        it = new_item(e["webpage_url"])
        it.update(status="baseline", seq=state["next_seq"])
        state["next_seq"] += 1
        state["items"].setdefault(e["id"], it)
    persist(state)
    LOG.info("First run: %d existing videos recorded as baseline, nothing sent", len(entries))
    return True


def main():
    global DRY, DEADLINE, STATE_FILE
    parser = argparse.ArgumentParser()
    parser.add_argument("--test", action="store_true", help="offline self-test, sends nothing")
    parser.add_argument("--dry-run", action="store_true",
                        help="real listing/download/render, but sends nothing and keeps processed.json untouched")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.test:
        self_test()
        return
    DEADLINE = time.time() + 1.0e9    # replaced right after the config is loaded
    cfg = get_cfg()
    DEADLINE = time.time() + cfg["run_deadline_minutes"] * 60
    if "YOUR_PAGE" in cfg["facebook_page_url"]:
        raise RuntimeError("config.json: replace YOUR_PAGE in facebook_page_url")
    if args.dry_run:
        DRY = True
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="fbmonitor-dry-")) / "processed.json"
        if STATE_FILE.exists():
            shutil.copy(STATE_FILE, tmp)
        STATE_FILE = tmp
        LOG.info("DRY RUN: nothing will be sent; state copy at %s", tmp)
    else:
        for env in ("GREEN_API_URL", "GREEN_API_ID_INSTANCE", "GREEN_API_TOKEN", "WHATSAPP_PHONE"):
            if not os.environ.get(env):
                raise RuntimeError("Missing secret/env: " + env)

    state = load_state()
    entries = candidates(cfg)                       # newest first
    if bootstrap(state, entries, cfg):
        return
    pruned = prune_state(state, cfg, {e["id"] for e in entries})
    keys = plan_queue(state, entries, cfg)
    persist(state)
    LOG.info("Queue this run: %d item(s)%s", len(keys), f"; pruned {pruned} old state items" if pruned else "")
    failures = execute(state, cfg, keys)
    if failures:
        LOG.warning("%d item(s) failed; retried later with backoff (max %d attempts)", failures, cfg["max_attempts"])


# ---------------------------------------------------------------- self-test (offline, sends nothing)
def self_test():
    global STATE_FILE, DRY, DEADLINE
    g = globals()
    saved = {n: g[n] for n in ("STATE_FILE", "DRY", "DEADLINE", "info_for", "download", "render",
                               "send_video", "send_text", "checkpoint", "api_call",
                               "list_with_ytdlp", "fetch_page", "time_left")}
    ok = []

    def check(name, cond):
        if not cond:
            raise AssertionError("FAILED: " + name)
        ok.append(name)

    try:
        cfg = get_cfg()
    except RuntimeError as ex:
        if "facebook_page_url" in str(ex):          # template config still has no source set
            cfg = {**DEFAULTS, "facebook_page_url": "https://www.facebook.com/x"}
        else:
            raise
    cfg = {**cfg, "x264_preset": "veryfast", "facebook_page_url": "https://www.facebook.com/x",
           "listing_urls": [], "manual_urls": [], "min_item_seconds": 1}
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="fbmonitor-test-"))
    try:
        # --- 1. config: validation + no dead settings
        validate_cfg({**DEFAULTS, "facebook_page_url": "https://www.facebook.com/x"})
        for bad in ({"speed": 9}, {"max_video_mb": 0}, {"listing_method": "x"}, {"max_attempts": "5"},
                    {"min_item_seconds": 99999}, {"ambiguous_send_policy": "maybe"}):
            try:
                validate_cfg({**DEFAULTS, "facebook_page_url": "https://www.facebook.com/x", **bad})
                check("invalid config rejected " + str(bad), False)
            except RuntimeError:
                pass
        src_text = pathlib.Path(__file__).read_text(encoding="utf-8")
        code = re.sub(r"# --- CONFIG-SCHEMA-BEGIN.*?# --- CONFIG-SCHEMA-END", "", src_text, flags=re.S)
        dead = [k for k in DEFAULTS if not re.search(r'cfg\[["\']%s["\']\]' % k, code)]
        check("every config key is used by the code (dead: %s)" % dead, not dead)
        check("config.json has no unknown keys",
              not (set(load_json(CFG_FILE, {})) - set(DEFAULTS)))

        # --- 2. helpers
        check("scrape_ids", scrape_ids('\\/reel\\/1234567890123 /videos/pg/9876543210123 watch/?v=1111111111')
              == ["1234567890123", "9876543210123", "1111111111"])
        os.environ["GREEN_API_TOKEN"] = "SECRETTOKEN123"
        check("redact", "SECRETTOKEN123" not in redact("https://x/waInstance55/sendMessage/SECRETTOKEN123"))
        os.environ.pop("GREEN_API_TOKEN")

        # --- 3. listing: yt-dlp first, scraper fallback, manual urls
        calls = []
        g["list_with_ytdlp"] = lambda c: ([{"id": "111111111", "webpage_url": FB_WATCH + "111111111", "timestamp": None}], [])
        g["fetch_page"] = lambda u: calls.append(u) or "/reel/222222222"
        check("yt-dlp result used, scraper not called", [e["id"] for e in candidates(cfg)] == ["111111111"] and not calls)
        g["list_with_ytdlp"] = lambda c: ([], ["boom"])
        check("scraper fallback", [e["id"] for e in candidates(cfg)] == ["222222222"] and calls)
        check("manual urls appended", [e["id"] for e in candidates({**cfg, "manual_urls": ["https://facebook.com/reel/333333333"]})]
              == ["222222222", "333333333"])
        g["fetch_page"] = lambda u: ""
        try:
            candidates(cfg)
            check("empty listing raises", False)
        except RuntimeError:
            pass
        calls.clear()
        g["fetch_page"] = lambda u: calls.append(u) or "/reel/444444444"
        try:
            candidates({**cfg, "listing_method": "ytdlp"})
            check("listing_method=ytdlp has no scraper fallback", False)
        except RuntimeError:
            check("listing_method=ytdlp has no scraper fallback", not calls)
        check("listing_method=scrape skips yt-dlp",
              [e["id"] for e in candidates({**cfg, "listing_method": "scrape"})] == ["444444444"])
        st0 = {"items": {}, "next_seq": 0}
        STATE_FILE = tmp / "boot.json"
        ents = [{"id": "55555555" + str(i), "webpage_url": "u", "timestamp": None} for i in (3, 2, 1)]
        check("first run: baseline, nothing queued", bootstrap(st0, ents, cfg) and
              all(v["status"] == "baseline" for v in st0["items"].values()) and not plan_queue(st0, ents, cfg))
        check("second run: only new video queued",
              plan_queue(st0, [{"id": "555555559", "webpage_url": "u", "timestamp": None}] + ents, cfg) == ["555555559"])

        # --- 4. queue: baseline, order, cap, backoff, gave_up, prune
        entries = [{"id": str(i) * 9, "webpage_url": FB_WATCH + str(i) * 9, "timestamp": None} for i in (5, 4, 3, 2, 1)]
        st = {"items": {}, "next_seq": 0}
        keys = plan_queue(st, entries, {**cfg, "max_items_per_run": 2})
        check("oldest first + per-run cap", keys == ["1" * 9, "2" * 9])
        check("excess stays queued (not lost)", st["items"]["5" * 9]["status"] == "queued")
        st["items"]["1" * 9].update(status="failed", attempts=1, last_attempt=1000)
        keys = plan_queue(st, entries, {**cfg, "max_items_per_run": 2}, now=1000 + 60)
        check("failed item waits for backoff, others proceed", keys == ["2" * 9, "3" * 9])
        keys = plan_queue(st, entries, {**cfg, "max_items_per_run": 2}, now=1000 + 31 * 60)
        check("failed item retried after backoff", keys[0] == "1" * 9)
        st["items"]["1" * 9]["attempts"] = cfg["max_attempts"]
        plan_queue(st, entries, cfg, now=10 ** 9)
        check("max_attempts -> gave_up", st["items"]["1" * 9]["status"] == "gave_up")
        ts_entries = [{"id": "a" * 0 + "11111111" + str(i), "webpage_url": "u", "timestamp": t} for i, t in ((1, 300), (2, 100), (3, 200))]
        check("timestamps order", [e["timestamp"] for e in order_oldest_first(ts_entries)] == [100, 200, 300])
        big = {"items": {str(i): {"status": "done", "seq": i} for i in range(10)}, "next_seq": 10}
        check("prune keeps newest", prune_state(big, {**cfg, "state_max_items": 6}, set()) == 4 and "9" in big["items"] and "0" not in big["items"])

        # --- 5. process_one with fake network / media / sending
        STATE_FILE = tmp / "processed.json"
        DRY = False
        DEADLINE = None
        counters = {"dl": 0, "vid": 0, "txt": 0}
        mode = {"info": {"description": "نص تجريبي", "duration": 30, "timestamp": time.time()},
                "vid_err": None, "txt_err": None}
        fake_file = tmp / "x.mp4"
        fake_file.write_bytes(b"0" * 100)
        g["info_for"] = lambda u: dict(mode["info"])
        g["download"] = lambda u, f, c: counters.__setitem__("dl", counters["dl"] + 1) or fake_file
        g["render"] = lambda s, t, o, c: fake_file
        g["checkpoint"] = lambda c, w: None

        def fake_video(f, c, u):
            if mode["vid_err"]:
                raise mode["vid_err"]
            counters["vid"] += 1
            return "v%d" % counters["vid"]

        def fake_text(t, c):
            if mode["txt_err"]:
                raise mode["txt_err"]
            counters["txt"] += 1
            return "t%d" % counters["txt"]
        g["send_video"], g["send_text"] = fake_video, fake_text

        def fresh(key="k1"):
            s = {"items": {key: new_item("u")}, "next_seq": 1}
            return s, s["items"][key]

        s, it = fresh()
        process_one("k1", "u", s, cfg)
        check("normal flow done, 1 video + 1 text", it["status"] == "done" and counters["vid"] == 1 and counters["txt"] == 1)
        process_one("k1", "u", s, cfg)
        check("done item never resent", counters["vid"] == 1 and counters["txt"] == 1 and counters["dl"] == 1)

        counters.update(dl=0, vid=0, txt=0)
        s, it = fresh()
        mode["txt_err"] = SendError("HTTP 400", True)
        execute(s, cfg, ["k1"])
        check("text failed after video: video flagged sent", it["video_sent"] and not it["text_sent"] and it["status"] == "failed")
        mode["txt_err"] = None
        it["last_attempt"] = 0
        execute(s, cfg, ["k1"])
        check("retry sends ONLY the text (no re-download, no resend)", counters == {"dl": 1, "vid": 1, "txt": 1} and it["status"] == "done")

        counters.update(dl=0, vid=0, txt=0)
        s, it = fresh()
        mode["vid_err"] = SendError("timeout", False)            # outcome unknown
        execute(s, cfg, ["k1"])
        check("ambiguous video send recorded", it.get("send_unknown") == "video" and counters["vid"] == 0)
        mode["vid_err"] = None
        execute(s, cfg, ["k1"])
        check("policy skip: no duplicate video", counters["vid"] == 0 and it["video_sent"] and it.get("video_assumed") and it["status"] == "done")
        s, it = fresh()
        mode["vid_err"] = SendError("timeout", False)
        execute(s, cfg, ["k1"])
        mode["vid_err"] = None
        execute(s, {**cfg, "ambiguous_send_policy": "retry"}, ["k1"])
        check("policy retry: video resent", counters["vid"] == 1 and it["status"] == "done")

        counters.update(dl=0, vid=0, txt=0)
        s, it = fresh()
        it["status"] = "video_send_pending"                       # simulated crash mid-send
        execute(s, cfg, ["k1"])
        check("crash while pending treated as ambiguous", counters["vid"] == 0 and it["status"] == "done")

        s, it = fresh()
        mode["vid_err"] = SendError("HTTP 400", True)
        execute(s, cfg, ["k1"])
        check("definite failure: attempt counted, retried safely later", it["attempts"] == 1 and "send_unknown" not in it)
        mode["vid_err"] = None

        s, it = fresh()
        g["render"] = lambda s_, t, o, c: (_ for _ in ()).throw(TimeBudgetExceeded("x"))
        execute(s, cfg, ["k1"])
        check("time budget: item stays queued, attempt NOT counted", it["status"] == "queued" and it["attempts"] == 0)
        g["render"] = lambda s_, t, o, c: fake_file

        s, it = fresh()
        mode["info"] = {"description": "x", "duration": 9999}
        execute(s, cfg, ["k1"])
        check("too-long video skipped", it["status"] == "skipped")
        s, it = fresh()
        mode["info"] = {"description": "x", "duration": 10, "timestamp": time.time() - 10 * 3600}
        execute(s, {**cfg, "max_item_age_hours": 2}, ["k1"])
        check("stale video skipped (max_item_age_hours)", it["status"] == "skipped")
        mode["info"] = {"description": "x", "duration": 10}

        s, it = fresh()
        DEADLINE = time.time() + 0.5
        execute(s, {**cfg, "min_item_seconds": 5}, ["k1"])
        check("no new item starts when budget < min_item_seconds", it["status"] == "queued")
        DEADLINE = None

        # --- 6. dry-run: real send functions, API must never be called
        g["send_video"], g["send_text"] = saved["send_video"], saved["send_text"]
        g["api_call"] = lambda *a, **k: (_ for _ in ()).throw(AssertionError("API called in dry-run"))
        DRY = True
        s, it = fresh()
        process_one("k1", "u", s, cfg)
        check("dry-run sends nothing", it["status"] == "done")
        DRY = False
        g["api_call"] = saved["api_call"]

        # --- 7. real media pipeline (ffmpeg) incl. no-audio, empty text, size ladder
        for name in ("render", "download", "info_for", "checkpoint"):
            g[name] = saved[name]
        def synth(path, audio=True, secs=4, noisy=False):
            vf = "testsrc2=size=640x360:rate=24" + (",noise=alls=60:allf=t" if noisy else "")
            a = ["-f", "lavfi", "-i", f"sine=frequency=440:duration={secs}"] if audio else []
            cmd(["ffmpeg", "-y", "-f", "lavfi", "-i", vf, *a, "-t", str(secs), "-c:v", "libx264",
                 *(["-c:a", "aac"] if audio else []), "-shortest", str(path)], timeout=120)

        def probe(path):
            v = cmd(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                     "-of", "csv=p=0", str(path)])
            return v, has_audio(path), probe_duration(path)
        a1 = tmp / "a1.mp4"; synth(a1)
        o1 = render(a1, "اختبار عربي — Arabic test 😀", tmp / "o1.mp4", cfg)
        (wh, aud, dur) = probe(o1)
        check("render: 1080x1920, audio kept, sped up", wh == "1080,1920" and aud and 2.9 < dur < 3.5)
        a2 = tmp / "a2.mp4"; synth(a2, audio=False)
        o2 = render(a2, "", tmp / "o2.mp4", cfg)
        (wh, aud, dur) = probe(o2)
        check("render: no-audio source + empty text", wh == "1080,1920" and not aud)
        a3 = tmp / "a3.mp4"; synth(a3, secs=3, noisy=True)
        o3 = render(a3, "size test", tmp / "o3.mp4", {**cfg, "max_video_mb": 0.12, "crf_start": 28,
                                                      "x264_preset": "ultrafast"})
        check("size ladder fits tiny limit", o3.stat().st_size <= 0.12 * 1048576)

        # --- 8. real download command line is accepted by yt-dlp (no network needed to parse flags)
        try:
            download("https://invalid.invalid/none", tmp, {**cfg, "download_timeout_seconds": 30})
        except RuntimeError as ex:
            check("yt-dlp CLI flags valid", "unrecognized arguments" not in str(ex) and "usage:" not in str(ex).lower())
    finally:
        g.update(saved)
        shutil.rmtree(tmp, ignore_errors=True)
    LOG.info("Self-test passed: %d checks", len(ok))


if __name__ == "__main__":
    main()
