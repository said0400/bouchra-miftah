#!/usr/bin/env python3
"""Facebook Reels/Videos -> WhatsApp bot.

Apify (listing) -> download (direct URL or yt-dlp) -> ffmpeg (9:16 + caption) -> GREEN-API.
Runs every 2 hours on GitHub Actions, sends only NEW reels/videos (max `latest_count`), and
exits quietly when there is nothing new.

Modes:
  python main.py             normal run
  python main.py --list      call Apify only and print the videos it found (no download/send)
  python main.py --dry-run   full pipeline but nothing is sent and the real state is untouched
Tests: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import math
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time

import requests

ROOT = pathlib.Path(__file__).resolve().parent
CFG_FILE = ROOT / "config.json"
STATE_FILE = pathlib.Path(os.environ.get("STATE_FILE") or ROOT / "processed.json")
LOG = logging.getLogger("fbbot")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
FB_WATCH = "https://www.facebook.com/watch/?v="
APIFY_API = "https://api.apify.com/v2"
RUN_DONE = {"SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"}
SECRET_ENV = ("APIFY_TOKEN", "GREEN_API_TOKEN", "GREEN_API_ID_INSTANCE", "WHATSAPP_PHONE",
              "GREEN_API_URL", "GREEN_API_MEDIA_URL", "YTDLP_PROXY")
TERMINAL = {"done", "skipped", "gave_up"}
DRY = False                      # --dry-run: never call the WhatsApp API
DEADLINE: float | None = None    # absolute time.time() after which no new work may start


# --- CONFIG-SCHEMA-BEGIN (the tests ignore this block when checking that every key is used)
DEFAULTS = {
    "facebook_page_url": "",
    "apify_actor": "lordfloofington/facebook-posts-scraper",
    "apify_results_limit": 12,
    "apify_newer_than_hours": 6,
    "apify_max_charge_usd": 0.25,
    "apify_timeout_seconds": 300,
    "apify_extra_input": {},
    "latest_count": 3,
    "max_items_per_run": 3,
    "state_max_items": 500,
    "max_attempts": 5,
    "retry_backoff_minutes": 60,
    "ambiguous_send_policy": "skip",
    "checkpoint_push": True,
    "alert_after_failures": 3,
    "run_deadline_minutes": 40,
    "min_item_seconds": 240,
    "download_timeout_seconds": 600,
    "ffmpeg_timeout": 1200,
    "api_timeout": 180,
    "max_source_mb": 300,
    "max_source_seconds": 300,
    "max_download_height": 1080,
    "max_video_mb": 15,
    "foreground_ratio": "4:5",
    "speed": 1.34,
    "x264_preset": "veryfast",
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
POSITIVE = ("apify_results_limit", "apify_timeout_seconds", "latest_count", "max_items_per_run",
            "state_max_items", "max_attempts", "alert_after_failures", "run_deadline_minutes",
            "download_timeout_seconds", "ffmpeg_timeout", "api_timeout", "max_source_mb",
            "max_source_seconds", "max_video_mb", "speed", "caption_panel_height",
            "caption_font_size", "caption_line_height", "caption_max_lines", "max_caption_chars",
            "max_whatsapp_text_chars")
NON_NEGATIVE = ("apify_newer_than_hours", "apify_max_charge_usd", "retry_backoff_minutes",
                "min_item_seconds")
CHOICES = {
    "ambiguous_send_policy": ("skip", "retry"),
    "foreground_ratio": ("4:5", "3:4"),
    "x264_preset": ("ultrafast", "superfast", "veryfast", "faster", "fast",
                    "medium", "slow", "slower", "veryslow"),
}
# --- CONFIG-SCHEMA-END


class TimeBudgetExceeded(RuntimeError):
    """The run's time budget is exhausted: stop cleanly, do NOT count it as a failed attempt."""


class SkipItem(Exception):
    """This video can never be processed (too long / too big): mark it skipped, no retry."""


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
    if cfg["apify_results_limit"] > 100:
        raise RuntimeError("config.json: 'apify_results_limit' cannot exceed 100 (cost safety)")
    if cfg["min_item_seconds"] >= cfg["run_deadline_minutes"] * 60:
        raise RuntimeError("config.json: 'min_item_seconds' must be smaller than run_deadline_minutes")
    if not cfg["facebook_page_url"].startswith(("https://", "http://")):
        raise RuntimeError("config.json: set facebook_page_url to a full Facebook URL")
    if "/" not in cfg["apify_actor"]:
        raise RuntimeError("config.json: 'apify_actor' must look like 'username/actor-name'")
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
    """Remove secrets (tokens, instance id, phone, hosts, proxy) from any message."""
    text = str(text)
    for name in SECRET_ENV:
        value = os.environ.get(name, "").strip()
        if len(value) >= 4:
            text = text.replace(value, "***")
            digits = re.sub(r"\D", "", value)
            if name == "WHATSAPP_PHONE" and len(digits) >= 8:
                text = text.replace(digits, "***")
    return re.sub(r"(waInstance\d+/\w+/)[^\s/'\"]+", r"\1***", text)


def load_json(path, default):
    try:
        raw = pathlib.Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    if not raw.strip():
        return default
    try:
        return json.loads(raw)
    except ValueError as ex:       # never silently reset a corrupt state: that would resend everything
        raise RuntimeError(f"{pathlib.Path(path).name} is not valid JSON: {ex}") from None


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


def cmd(args, timeout=1200, merge=False):
    limit = bounded(timeout)
    try:
        p = subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=limit)
    except subprocess.TimeoutExpired:
        if limit < timeout:
            raise TimeBudgetExceeded("time budget ended while running " + str(args[0])) from None
        raise RuntimeError(f"{args[0]} timed out after {int(timeout)}s") from None
    if p.returncode:
        raise RuntimeError(redact(p.stderr[-2000:]))
    return (p.stdout + "\n" + p.stderr).strip() if merge else p.stdout.strip()


# ---------------------------------------------------------------- Apify listing
ID_PATTERNS = [re.compile(p) for p in (
    r"/reel/(\d{6,})",
    r"/videos/(?:[\w.\-%]+/)?(\d{6,})",
    r"/watch/?\?v=(\d{6,})",
    r"[?&]v=(\d{6,})",
)]
VIDEO_URL_RE = re.compile(r"/(?:reel|reels|videos|watch)\b|[?&]v=\d")
DIRECT_KEYS = ("playable_url_quality_hd", "browser_native_hd_url", "hdsrc", "hd_src", "playable_url",
               "browser_native_sd_url", "sdsrc", "sd_src", "videourl", "video_url", "playableurl",
               "source", "src", "mp4")


def page_root(url: str) -> str:
    """https://www.facebook.com/Page/reels/ -> https://www.facebook.com/Page/"""
    url = url.strip().split("?")[0].rstrip("/")
    url = re.sub(r"/(videos|reels|posts)$", "", url, flags=re.I)
    return url + "/"


def _is_video_media(m) -> bool:
    if not isinstance(m, dict):
        return False
    kind = str(m.get("__typename") or m.get("type") or m.get("mediaType") or "").lower()
    return "video" in kind or "reel" in kind or m.get("isVideo") is True


def row_ts(row):
    for k in ("timestamp", "time", "createdAt", "date"):
        v = row.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return v / 1000.0 if v > 1e12 else float(v)
        if isinstance(v, str) and v:
            try:
                return dt.datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
    return None


def _collect_direct(obj, depth=0) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    if depth > 4:
        return found
    if isinstance(obj, dict):
        for key, val in obj.items():
            lk = str(key).lower()
            if isinstance(val, str) and val.startswith("http"):
                if lk in DIRECT_KEYS and "facebook.com/" not in val:
                    found.append((DIRECT_KEYS.index(lk), val))
                elif re.search(r"\.mp4(\?|$)", val):
                    found.append((len(DIRECT_KEYS), val))
            elif isinstance(val, (dict, list)):
                found += _collect_direct(val, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            found += _collect_direct(v, depth + 1)
    return found


def find_direct_urls(obj) -> list[str]:
    """Direct media URLs (mp4/playable) found anywhere in an Apify row, best quality first."""
    ordered = [u for _, u in sorted(_collect_direct(obj), key=lambda t: t[0])]
    return list(dict.fromkeys(ordered))[:4]


def to_video(row):
    """One Apify post row -> video dict, or None when it is not a Reel/Video."""
    if not isinstance(row, dict) or row.get("error"):
        return None
    url = str(row.get("url") or row.get("postUrl") or row.get("topLevelUrl") or "").strip()
    media = row.get("media") if isinstance(row.get("media"), list) else []
    video_media = [m for m in media if _is_video_media(m)]
    if not (row.get("isVideo") is True or video_media or VIDEO_URL_RE.search(url)):
        return None
    vid = ""
    for rx in ID_PATTERNS:
        m = rx.search(url)
        if m:
            vid = m.group(1)
            break
    if not vid:
        for m in video_media:
            if re.fullmatch(r"\d{6,}", str(m.get("id") or "")):
                vid = str(m["id"])
                break
    if vid:
        key = vid
        download_url = f"https://www.facebook.com/reel/{vid}/" if "/reel/" in url else FB_WATCH + vid
    else:
        link = url or str((video_media[0] if video_media else {}).get("url") or "")
        if not link:
            return None
        key = str(row.get("postId") or hashlib.sha1(link.encode()).hexdigest()[:16])
        download_url = link
    raw_text = row.get("text") or row.get("postText") or row.get("message") or ""
    text = raw_text.strip() if isinstance(raw_text, str) else ""
    return {"id": key, "url": url or download_url, "download_url": download_url,
            "text": text[:8000], "ts": row_ts(row), "direct_urls": find_direct_urls(row)}


def extract_videos(rows) -> list[dict]:
    """Rows -> unique videos, newest first (stable for rows without a timestamp)."""
    seen, out = set(), []
    for row in rows or []:
        v = to_video(row)
        if v and v["id"] not in seen:
            seen.add(v["id"])
            out.append(v)
    out.sort(key=lambda v: -(v["ts"] or 0))
    return out


def window_hours(cfg, state, now) -> int:
    """Date window for Apify (cheap after the first run); widens automatically after an outage."""
    base = cfg["apify_newer_than_hours"]
    last = state.get("last_success")
    if not base or not last:
        return 0
    gap = math.ceil((now - last) / 3600) + 1
    return int(min(max(base, gap), 24 * 30))


def build_apify_input(cfg, state, now) -> dict:
    inp = {"startUrls": [{"url": page_root(cfg["facebook_page_url"])}],
           "resultsLimit": cfg["apify_results_limit"]}
    hours = window_hours(cfg, state, now)
    if hours:
        inp["onlyPostsNewerThan"] = f"{hours} hours"
    inp.update(cfg["apify_extra_input"])
    return inp


def apify_abort(run_id, headers):
    try:
        requests.post(f"{APIFY_API}/actor-runs/{run_id}/abort", headers=headers, timeout=20)
    except requests.RequestException:
        pass


def apify_fetch_rows(cfg, run_input) -> list:
    """Start the actor, wait for it (long-poll) and return its dataset rows."""
    token = os.environ["APIFY_TOKEN"].strip()
    headers = {"Authorization": "Bearer " + token}
    actor = cfg["apify_actor"].strip().replace("/", "~")
    params = {}
    if cfg["apify_max_charge_usd"] > 0:
        params["maxTotalChargeUsd"] = cfg["apify_max_charge_usd"]    # hard cost cap (pay-per-event)
    try:
        r = requests.post(f"{APIFY_API}/acts/{actor}/runs", params=params, json=run_input,
                          headers=headers, timeout=bounded(60, 15))
    except requests.RequestException as ex:
        raise RuntimeError("Apify start failed: " + type(ex).__name__) from None
    if r.status_code not in (200, 201):
        raise RuntimeError(f"Apify start failed: HTTP {r.status_code} {redact(r.text[:300])}")
    run = r.json()["data"]
    run_id, dataset_id = run["id"], run["defaultDatasetId"]
    end = time.time() + cfg["apify_timeout_seconds"]
    while run.get("status") not in RUN_DONE:
        left = min(end - time.time(), time_left() - 15)
        if left < 5:
            apify_abort(run_id, headers)
            if end - time.time() >= 5:
                raise TimeBudgetExceeded("run time budget ended while waiting for Apify")
            raise RuntimeError(f"Apify run {run_id} timed out after {cfg['apify_timeout_seconds']}s")
        wait = int(min(60, left))
        try:
            g = requests.get(f"{APIFY_API}/actor-runs/{run_id}", params={"waitForFinish": wait},
                             headers=headers, timeout=(10, wait + 20))
        except requests.RequestException as ex:
            raise RuntimeError("Apify status check failed: " + type(ex).__name__) from None
        if g.status_code >= 400:
            raise RuntimeError(f"Apify status check failed: HTTP {g.status_code}")
        run = g.json()["data"]
    if run["status"] != "SUCCEEDED":
        raise RuntimeError(f"Apify run {run_id} ended with status {run['status']}")
    try:
        d = requests.get(f"{APIFY_API}/datasets/{dataset_id}/items",
                         params={"format": "json", "clean": "true", "limit": 200},
                         headers=headers, timeout=bounded(60, 15))
    except requests.RequestException as ex:
        raise RuntimeError("Apify dataset download failed: " + type(ex).__name__) from None
    if d.status_code >= 400:
        raise RuntimeError(f"Apify dataset download failed: HTTP {d.status_code}")
    rows = d.json()
    if not isinstance(rows, list):
        raise RuntimeError("Apify returned an unexpected dataset format")
    return rows


def fetch_latest(cfg, state, now) -> list[dict]:
    """Newest `latest_count` reels/videos of the page (newest first)."""
    run_input = build_apify_input(cfg, state, now)
    LOG.info("Apify input: %s", json.dumps(run_input, ensure_ascii=False))
    rows = apify_fetch_rows(cfg, run_input)
    videos = extract_videos(rows)
    ok_rows = [r for r in rows if isinstance(r, dict) and not r.get("error")]
    if rows and not ok_rows:
        raise RuntimeError("Apify returned only error rows: " + redact(str(rows[0])[:200]))
    if not rows and "onlyPostsNewerThan" not in run_input:
        raise RuntimeError("Apify returned no posts at all (page unavailable / actor blocked?)")
    LOG.info("Apify: %d post(s), %d reel/video(s)", len(ok_rows), len(videos))
    return videos[: cfg["latest_count"]]


# ---------------------------------------------------------------- download
def probe_duration(src) -> float:
    return float(cmd(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                      "-of", "default=noprint_wrappers=1:nokey=1", str(src)], timeout=45))


def has_audio(src):
    out = cmd(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
               "stream=index", "-of", "csv=p=0", str(src)], timeout=45)
    return bool(out.strip())


def download_direct(url, folder, cfg):
    """Plain HTTP download of a direct media URL (size/time capped)."""
    limit = int(cfg["max_source_mb"]) * 1024 * 1024
    end = time.time() + bounded(cfg["download_timeout_seconds"])
    path = folder / "input.mp4"
    with requests.get(url, headers={"User-Agent": UA}, stream=True, timeout=(10, 30)) as r:
        if r.status_code >= 400:
            raise RuntimeError(f"direct download HTTP {r.status_code}")
        if int(r.headers.get("Content-Length") or 0) > limit:
            raise RuntimeError("direct file larger than max_source_mb")
        size = 0
        with open(path, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                size += len(chunk)
                if size > limit or time.time() > end:
                    raise RuntimeError("direct download too big / too slow")
                f.write(chunk)
    try:
        probe_duration(path)                      # make sure it is really a video
    except TimeBudgetExceeded:
        raise
    except Exception:
        path.unlink(missing_ok=True)
        raise RuntimeError("direct download is not a playable video") from None
    return path


def download_ytdlp(url, folder, cfg):
    """yt-dlp in a subprocess so the download can be killed when its time budget ends."""
    h = int(cfg["max_download_height"])
    args = [sys.executable, "-m", "yt_dlp", "--no-warnings", "--no-progress", "--no-playlist",
            "-f", f"bv*[height<={h}]+ba/b[height<={h}]/b", "--merge-output-format", "mp4",
            "-o", str(folder / "input.%(ext)s"),
            "--max-filesize", f"{int(cfg['max_source_mb'])}M",
            "--socket-timeout", "30", "--retries", "3", "--fragment-retries", "3"]
    proxy = os.environ.get("YTDLP_PROXY", "").strip()
    if proxy:
        args += ["--proxy", proxy]
    out = cmd(args + [url], timeout=cfg["download_timeout_seconds"], merge=True)
    files = [f for f in folder.glob("input.*") if f.suffix not in (".part", ".ytdl") and f.stat().st_size > 0]
    if not files:
        if "larger than max-filesize" in out:
            raise SkipItem("video larger than max_source_mb")
        raise RuntimeError("No source file downloaded (blocked / not public?)")
    return files[0]


def download(item, folder, cfg):
    """Direct URL from Apify first (if any), then yt-dlp."""
    for u in item.get("direct_urls") or []:
        try:
            return download_direct(u, folder, cfg)
        except TimeBudgetExceeded:
            raise
        except Exception as ex:
            LOG.warning("direct download failed, trying yt-dlp: %s", redact(str(ex))[:150])
    return download_ytdlp(item["url"], folder, cfg)


# ---------------------------------------------------------------- caption (Arabic / French / English)
EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\U000E0020-\U000E007F\u2600-\u27bf\u2b00-\u2bff"
                      "\u231a-\u23ff\u20e3\ufe0e\ufe0f\u200d]")
CONTROL_RE = re.compile("[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff\u00ad]")
URL_RE = re.compile(r"(?:https?://|www\.)\S+")
AR_RE = re.compile("[\u0600-\u06ff\u0750-\u077f\u08a0-\u08ff\ufb50-\ufdff\ufe70-\ufeff]")
LATIN_RE = re.compile("[A-Za-z\u00c0-\u024f]")


def clean_caption(text, limit) -> str:
    text = URL_RE.sub("", text or "")
    text = EMOJI_RE.sub("", CONTROL_RE.sub("", text))
    text = re.sub(r"[ \t\u00a0\u202f]+", " ", text)
    return text.strip()[: int(limit)]


def is_rtl(par: str) -> bool:
    ar, lat = len(AR_RE.findall(par)), len(LATIN_RE.findall(par))
    return ar > 0 and ar >= lat


def make_caption(text, out, cfg):
    from PIL import Image, ImageDraw, ImageFont
    import arabic_reshaper
    from bidi.algorithm import get_display

    W, H = 1080, int(cfg["caption_panel_height"])
    image = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    text = clean_caption(text, cfg["max_caption_chars"])
    if not text:                      # no text -> fully transparent panel
        image.save(out)
        return
    # BASIC layout: Pillow must NOT run its own bidi/shaping (raqm), because arabic_reshaper + python-bidi
    # already produced the final visual order. With raqm present the text would be reversed twice.
    font = ImageFont.truetype(cfg["font_path"], int(cfg["caption_font_size"]),
                              layout_engine=ImageFont.Layout.BASIC)

    def shape(s, rtl):
        return get_display(arabic_reshaper.reshape(s), base_dir="R" if rtl else "L")

    def width(s, rtl):
        return draw.textbbox((0, 0), shape(s, rtl), font=font)[2]

    max_w = W - 120
    lines: list[tuple[str, bool]] = []
    for para in [p for p in text.splitlines() if p.strip()] or [text]:
        rtl = is_rtl(para)
        cur = ""
        for word in para.split():
            while width(word, rtl) > max_w and len(word) > 1:      # very long word: hard split
                k = len(word)
                while k > 1 and width(word[:k], rtl) > max_w:
                    k -= 1
                if cur:
                    lines.append((cur, rtl))
                    cur = ""
                lines.append((word[:k], rtl))
                word = word[k:]
            candidate = (cur + " " + word).strip()
            if width(candidate, rtl) > max_w and cur:
                lines.append((cur, rtl))
                cur = word
            else:
                cur = candidate
        if cur:
            lines.append((cur, rtl))
    max_lines = int(cfg["caption_max_lines"])
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        last, rtl = lines[-1]
        lines[-1] = (last.rstrip() + " …", rtl)
    lh = int(cfg["caption_line_height"])
    draw.rounded_rectangle((28, 20, W - 28, H - 20), radius=34, fill=(0, 0, 0, 168))
    y = max(35, (H - lh * len(lines)) // 2)
    for line, rtl in lines:
        x, anchor = (W - 60, "ra") if rtl else (60, "la")
        draw.text((x, y), shape(line, rtl), font=font, fill="white", anchor=anchor,
                  stroke_width=1, stroke_fill=(0, 0, 0, 255))
        y += lh
    image.save(out)


# ---------------------------------------------------------------- render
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


def send_video(file, cfg, link):
    caption = (cfg["video_caption_prefix"] + " " + link).strip()[:1024]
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
    limit = cfg["max_whatsapp_text_chars"]
    if len(text) > limit:
        text = text[: limit - 2].rstrip() + " …"
    return api_call("sendMessage",
                    {"chatId": normalize_chat(os.environ["WHATSAPP_PHONE"]), "message": text}, cfg)


def notify(cfg, text) -> bool:
    """Best-effort status message to the same WhatsApp chat. Never raises."""
    try:
        send_text(text, cfg)
        return True
    except Exception as ex:
        LOG.warning("notification not sent: %s", redact(str(ex))[:150])
        return False


# ---------------------------------------------------------------- state
def persist(state):
    atomic_write(STATE_FILE, state)


def load_state():
    state = load_json(STATE_FILE, {})
    if not isinstance(state, dict):
        raise RuntimeError("state file has an unexpected format")
    state.setdefault("items", {})
    state.setdefault("next_seq", 0)
    state.setdefault("health", {"failures": 0, "alerted": False})
    return state


def new_item(v, now, seq):
    return {"url": v["download_url"], "link": v.get("url") or v["download_url"],
            "text": (v.get("text") or "")[:4000], "direct_urls": v.get("direct_urls") or [],
            "video_sent": False, "text_sent": False, "status": "queued", "attempts": 0,
            "discovered_at": int(now), "seq": seq,
            **({"published_at": int(v["ts"])} if v.get("ts") else {})}


def finish(item, status):
    item["status"] = status
    item.pop("direct_urls", None)         # CDN links are long and expire: do not keep them


def checkpoint(cfg, why):
    """Push the state branch right after a successful send so a later crash cannot cause a resend."""
    if DRY or not cfg["checkpoint_push"] or os.environ.get("GITHUB_ACTIONS") != "true":
        return
    folder = STATE_FILE.parent
    if not (folder / ".git").exists():
        return

    def git(*a):
        return subprocess.run(["git", *a], cwd=folder, text=True, capture_output=True, timeout=90)
    try:
        git("add", STATE_FILE.name)
        if git("diff", "--cached", "--quiet").returncode == 0:
            return
        git("commit", "-m", "Checkpoint: " + why)
        for _ in range(2):
            if git("push", "origin", "HEAD:state").returncode == 0:
                return
            git("pull", "--rebase", "--autostash", "origin", "state")
        LOG.warning("checkpoint push failed (the final save step will retry)")
    except Exception as ex:
        LOG.warning("checkpoint skipped: %s", type(ex).__name__)


def prune_state(state, cfg, current_ids):
    """Keep the state file small: drop the oldest finished items that are not in the latest listing."""
    items = state["items"]
    excess = len(items) - cfg["state_max_items"]
    if excess <= 0:
        return 0
    old = sorted((it.get("seq", -1), k) for k, it in items.items()
                 if it["status"] in TERMINAL and k not in current_ids)
    for _, k in old[:excess]:
        del items[k]
    return min(excess, len(old))


def order_oldest_first(videos):
    if videos and all(v.get("ts") for v in videos):
        return sorted(videos, key=lambda v: v["ts"])
    return list(reversed(videos))


def register(state, videos, now) -> int:
    """New videos become 'queued' (oldest first, so the chronological order is kept)."""
    new = [v for v in videos if v["id"] not in state["items"]]
    for v in order_oldest_first(new):
        state["items"][v["id"]] = new_item(v, now, state["next_seq"])
        state["next_seq"] += 1
    return len(new)


def due_keys(state, cfg, now=None):
    """Unfinished items (new ones and earlier failures whose backoff has passed), oldest first."""
    now = now or time.time()
    due = []
    for key, it in state["items"].items():
        if it["status"] in TERMINAL:
            continue
        n = int(it.get("attempts", 0))
        if n >= cfg["max_attempts"]:
            finish(it, "gave_up")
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


def process_one(key, state, cfg):
    item = state["items"][key]
    resolve_ambiguous(item, cfg)
    persist(state)
    text = (item.get("text") or "").strip()
    want_text = cfg["send_post_text"] and bool(text)
    link = item.get("link") or item["url"]
    if item.get("video_sent") and (item.get("text_sent") or not want_text):
        finish(item, "done")
        persist(state)
        return

    if not item.get("video_sent"):          # video already sent -> never download/render/send again
        with tempfile.TemporaryDirectory(prefix="fbbot-") as td:
            folder = pathlib.Path(td)
            item["status"] = "download_pending"; persist(state)
            src = download(item, folder, cfg)
            if probe_duration(src) > cfg["max_source_seconds"]:
                raise SkipItem(f"video longer than max_source_seconds ({cfg['max_source_seconds']}s)")
            item["status"] = "render_pending"; persist(state)
            out = render(src, text, folder / "reel.mp4", cfg)
            item["status"] = "video_send_pending"; persist(state)
            try:
                msgid = send_video(out, cfg, link)
            except SendError as ex:
                if not ex.definite:
                    item["send_unknown"] = "video"
                raise
            item.update(video_sent=True, video_message_id=msgid, status="video_sent")
            persist(state)
            checkpoint(cfg, "video sent " + key)

    if want_text and not item.get("text_sent"):
        item["status"] = "text_send_pending"; persist(state)
        try:
            msgid = send_text(f"{cfg['text_message_header']}\n\n{text}\n\n{link}", cfg)
        except SendError as ex:
            if not ex.definite:
                item["send_unknown"] = "text"
            raise
        item.update(text_sent=True, text_message_id=msgid, status="text_sent")
        persist(state)
        checkpoint(cfg, "text sent " + key)
    finish(item, "done")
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
            process_one(key, state, cfg)
            LOG.info("Processed %s (%s)", key, item["status"])
        except TimeBudgetExceeded as ex:       # not a failure: resume next run, no attempt counted
            item["status"] = "video_sent" if item.get("video_sent") else "queued"
            persist(state)
            LOG.warning("Time budget ended during %s: %s", key, ex)
            break
        except SkipItem as ex:
            finish(item, "skipped")
            item["last_error"] = str(ex)
            persist(state)
            LOG.info("skipped %s: %s", key, ex)
        except Exception as ex:
            failures += 1
            item["attempts"] = int(item.get("attempts", 0)) + 1
            gave_up = item["attempts"] >= cfg["max_attempts"]
            if gave_up:
                finish(item, "gave_up")
            else:
                item["status"] = "failed"
            item["last_error"] = redact(ex)[:600]
            item["last_attempt"] = int(time.time())
            persist(state)
            LOG.error("Failed %s (attempt %d): %s", key, item["attempts"], item["last_error"])
            if gave_up:
                notify(cfg, f"⚠️ تعذّرت معالجة هذا الفيديو بعد {item['attempts']} محاولات وتم تجاهله:\n"
                            f"{item.get('link') or item['url']}\n{item['last_error'][:200]}")
    return failures


# ---------------------------------------------------------------- health / alerts
def record_result(state, cfg, ok, why="") -> bool:
    """Count consecutive failed runs; send ONE WhatsApp alert at the threshold. True if alert fired."""
    h = state.setdefault("health", {"failures": 0, "alerted": False})
    if ok:
        was_alerted = h.get("alerted")
        h.update(failures=0, alerted=False)
        h.pop("last_error", None)
        if was_alerted:
            notify(cfg, "✅ عاد البوت للعمل بشكل طبيعي.")
        return False
    h["failures"] = int(h.get("failures", 0)) + 1
    h["last_error"] = why[:300]
    if h["failures"] >= cfg["alert_after_failures"] and not h.get("alerted"):
        sent = notify(cfg, f"⚠️ البوت فشل {h['failures']} مرات متتالية.\nآخر خطأ: {why[:300]}")
        h["alerted"] = True if sent or DRY else False
        return True
    return False


def heartbeat(state):
    """Touch the state once a week so the repository stays 'active' and GitHub never disables the cron."""
    y, w, _ = dt.date.today().isocalendar()
    state["heartbeat"] = f"{y}-W{w:02d}"


def run(cfg, now=None) -> int:
    now = now or time.time()
    state = load_state()
    try:
        videos = fetch_latest(cfg, state, now)
    except TimeBudgetExceeded as ex:
        LOG.warning("%s", ex)
        return 0
    except Exception as ex:
        msg = redact(ex)[:300]
        LOG.error("Apify step failed: %s", msg)
        fired = record_result(state, cfg, False, msg)
        heartbeat(state)
        persist(state)
        return 1 if fired else 0

    state["last_success"] = int(now)
    added = register(state, videos, now)
    pruned = prune_state(state, cfg, {v["id"] for v in videos})
    keys = due_keys(state, cfg, now)
    persist(state)
    LOG.info("New videos: %d | queue this run: %d%s", added, len(keys),
             f" | pruned {pruned}" if pruned else "")
    if not keys:
        LOG.info("Nothing new - stopping until the next scheduled run.")
        record_result(state, cfg, True)
        heartbeat(state)
        persist(state)
        return 0

    failures = execute(state, cfg, keys)
    last_err = next((state["items"][k].get("last_error", "") for k in reversed(keys)
                     if state["items"][k]["status"] in ("failed", "gave_up")), "")
    fired = record_result(state, cfg, failures < len(keys), last_err)
    heartbeat(state)
    persist(state)
    if failures:
        LOG.warning("%d item(s) failed; they are retried later (max %d attempts)", failures, cfg["max_attempts"])
    return 1 if fired else 0


def main(argv=None) -> int:
    global DRY, DEADLINE, STATE_FILE
    parser = argparse.ArgumentParser()
    parser.add_argument("--list", action="store_true", help="call Apify only and print the videos found")
    parser.add_argument("--dry-run", action="store_true",
                        help="full pipeline, sends nothing, real state untouched")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = get_cfg()
    DEADLINE = time.time() + cfg["run_deadline_minutes"] * 60
    needed = ["APIFY_TOKEN"]
    if not (args.list or args.dry_run):
        needed += ["GREEN_API_URL", "GREEN_API_ID_INSTANCE", "GREEN_API_TOKEN", "WHATSAPP_PHONE"]
    for env in needed:
        if not os.environ.get(env, "").strip():
            raise RuntimeError("Missing secret/env: " + env)
    if args.list:
        for v in fetch_latest(cfg, {}, time.time()):
            when = dt.datetime.fromtimestamp(v["ts"], dt.timezone.utc).isoformat() if v["ts"] else "?"
            print(f"{v['id']} | {when} | direct={len(v['direct_urls'])} | {v['url']}\n    {v['text'][:90]!r}")
        return 0
    if args.dry_run:
        DRY = True
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="fbbot-dry-")) / "processed.json"
        if STATE_FILE.exists():
            shutil.copy(STATE_FILE, tmp)
        STATE_FILE = tmp
        LOG.info("DRY RUN: nothing will be sent; state copy at %s", tmp)
    return run(cfg)


if __name__ == "__main__":
    sys.exit(main())
