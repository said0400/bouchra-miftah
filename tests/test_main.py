"""Offline tests (no network, no WhatsApp). Run:  python -m unittest discover -s tests -v"""
import copy
import json
import os
import pathlib
import re
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import main as m  # noqa: E402

CFG = {**m.DEFAULTS, "facebook_page_url": "https://www.facebook.com/Page/reels/",
       "x264_preset": "ultrafast", "min_item_seconds": 1, "retry_backoff_minutes": 0}


def row(n, ts, text="نص", video=True, **extra):
    r = {"postId": str(n), "url": f"https://www.facebook.com/reel/{n}/" if video else f"https://www.facebook.com/Page/posts/{n}",
         "time": "2026-11-28T10:00:00.000Z", "timestamp": ts, "text": text, "isVideo": video,
         "media": [{"__typename": "Video" if video else "Photo", "id": str(n), "url": f"https://www.facebook.com/reel/{n}/"}]}
    r.update(extra)
    return r


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="fbbot-test-"))
        self.old = (m.STATE_FILE, m.DRY, m.DEADLINE)
        m.STATE_FILE, m.DRY, m.DEADLINE = self.tmp / "processed.json", False, None
        self.cfg = copy.deepcopy(CFG)

    def tearDown(self):
        m.STATE_FILE, m.DRY, m.DEADLINE = self.old


class TestConfig(Base):
    def test_shipped_config_valid_and_no_unknown_keys(self):
        cfg = m.get_cfg()
        self.assertEqual(set(m.load_json(m.CFG_FILE, {})) - set(m.DEFAULTS), set())
        self.assertTrue(cfg["facebook_page_url"].startswith("https://"))

    def test_invalid_values_rejected(self):
        for bad in ({"speed": 9}, {"max_video_mb": 0}, {"max_attempts": "5"}, {"min_item_seconds": 99999},
                    {"ambiguous_send_policy": "maybe"}, {"apify_actor": "noslash"}, {"apify_results_limit": 500},
                    {"facebook_page_url": ""}, {"apify_extra_input": []}):
            with self.assertRaises(RuntimeError, msg=str(bad)):
                m.validate_cfg({**self.cfg, **bad})

    def test_no_dead_config_keys(self):
        src = pathlib.Path(m.__file__).read_text(encoding="utf-8")
        code = re.sub(r"# --- CONFIG-SCHEMA-BEGIN.*?# --- CONFIG-SCHEMA-END", "", src, flags=re.S)
        dead = [k for k in m.DEFAULTS if not re.search(r'cfg\[[\"\']%s[\"\']\]' % k, code)]
        self.assertEqual(dead, [])

    def test_corrupt_state_is_never_reset(self):
        m.STATE_FILE.write_text("{broken", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            m.load_state()

    def test_redact(self):
        with mock.patch.dict(os.environ, {"APIFY_TOKEN": "apify_api_SECRET", "YTDLP_PROXY": "http://u:pw123@h:1"}):
            out = m.redact("x apify_api_SECRET http://u:pw123@h:1 https://h/waInstance55/sendMessage/TOK")
        self.assertNotIn("SECRET", out); self.assertNotIn("pw123", out); self.assertNotIn("TOK", out)


class TestParsing(Base):
    def test_only_reels_and_videos_newest_first(self):
        rows = [row(1, 100), row(2, 300, video=False), row(3, 200), row(4, 400, error="x"),
                {"postId": "5", "url": "https://www.facebook.com/Page/videos/title-slug/555555555", "timestamp": 250, "text": "v"}]
        rows[3] = {"error": "PAGE_UNAVAILABLE"}
        vids = m.extract_videos(rows)
        self.assertEqual([v["id"] for v in vids], ["555555555", "3", "1"])
        self.assertEqual(vids[0]["download_url"], m.FB_WATCH + "555555555")
        self.assertEqual(vids[1]["download_url"], "https://www.facebook.com/reel/3/")

    def test_text_variants_and_dedupe(self):
        vids = m.extract_videos([row(1, 1, text=None), row(1, 1), row(2, 2, text="  Bonjour  ")])
        self.assertEqual([v["text"] for v in vids], ["Bonjour", ""])

    def test_video_detected_from_media_only(self):
        r = {"postId": "9", "url": "https://www.facebook.com/Page/posts/pfbid0abc", "timestamp": 5, "text": "t",
             "media": [{"__typename": "Video", "id": "777777777"}]}
        v = m.extract_videos([r])[0]
        self.assertEqual((v["id"], v["download_url"]), ("777777777", m.FB_WATCH + "777777777"))

    def test_timestamp_forms(self):
        self.assertEqual(m.row_ts({"timestamp": 1_700_000_000_000}), 1_700_000_000.0)
        self.assertEqual(m.row_ts({"time": "2026-01-01T00:00:00.000Z"}), 1767225600.0)
        self.assertIsNone(m.row_ts({}))

    def test_direct_urls_found_and_ordered(self):
        r = row(1, 1, media=[{"__typename": "Video", "id": "1", "playable_url": "https://cdn/x.mp4?a=1",
                              "playable_url_quality_hd": "https://cdn/hd.mp4", "thumbnail": "https://cdn/t.jpg"}])
        v = m.extract_videos([r])[0]
        self.assertEqual(v["direct_urls"], ["https://cdn/hd.mp4", "https://cdn/x.mp4?a=1"])

    def test_page_root(self):
        for u in ("https://www.facebook.com/P/reels/", "https://www.facebook.com/P/videos", "https://www.facebook.com/P?x=1"):
            self.assertEqual(m.page_root(u), "https://www.facebook.com/P/")


class FakeResp:
    def __init__(self, code=200, data=None, text=""):
        self.status_code, self._d, self.text = code, data, text
    def json(self):
        return self._d


class TestApify(Base):
    def setUp(self):
        super().setUp()
        self.env = mock.patch.dict(os.environ, {"APIFY_TOKEN": "tok_12345"}); self.env.start()

    def tearDown(self):
        self.env.stop(); super().tearDown()

    def _patch(self, statuses, items, start_code=201):
        calls = {"post": [], "get": []}
        run = {"id": "R1", "defaultDatasetId": "D1", "status": "RUNNING"}
        seq = iter(statuses)

        def post(url, **kw):
            calls["post"].append((url, kw))
            return FakeResp(start_code, {"data": run}, "boom")

        def get(url, **kw):
            calls["get"].append((url, kw))
            if "/datasets/" in url:
                return FakeResp(200, items)
            return FakeResp(200, {"data": {**run, "status": next(seq)}})
        return mock.patch.object(m.requests, "post", post), mock.patch.object(m.requests, "get", get), calls

    def test_success_flow_and_cost_cap(self):
        p, g, calls = self._patch(["RUNNING", "SUCCEEDED"], [row(1, 5)])
        with p, g:
            rows = m.apify_fetch_rows(self.cfg, {"startUrls": []})
        self.assertEqual(len(rows), 1)
        url, kw = calls["post"][0]
        self.assertIn("lordfloofington~facebook-posts-scraper", url)
        self.assertEqual(kw["params"]["maxTotalChargeUsd"], 0.25)
        self.assertEqual(kw["headers"]["Authorization"], "Bearer tok_12345")
        self.assertNotIn("tok_12345", url)

    def test_failed_run_raises(self):
        p, g, _ = self._patch(["FAILED"], [])
        with p, g, self.assertRaises(RuntimeError) as cm:
            m.apify_fetch_rows(self.cfg, {})
        self.assertIn("FAILED", str(cm.exception))

    def test_start_http_error(self):
        p, g, _ = self._patch([], [], start_code=402)
        with p, g, self.assertRaises(RuntimeError) as cm:
            m.apify_fetch_rows(self.cfg, {})
        self.assertIn("402", str(cm.exception))

    def test_timeout_aborts_run(self):
        p, g, calls = self._patch(["RUNNING"] * 50, [])
        aborted = []
        with p, g, mock.patch.object(m, "apify_abort", lambda rid, h: aborted.append(rid)), \
                self.assertRaises(RuntimeError) as cm:
            m.apify_fetch_rows({**self.cfg, "apify_timeout_seconds": 1}, {})
        self.assertIn("timed out", str(cm.exception)); self.assertEqual(aborted, ["R1"])

    def test_input_window_logic(self):
        now = 1_000_000
        first = m.build_apify_input(self.cfg, {}, now)
        self.assertNotIn("onlyPostsNewerThan", first)               # first run: latest posts, no window
        self.assertEqual(first["resultsLimit"], 12)
        self.assertEqual(first["startUrls"], [{"url": "https://www.facebook.com/Page/"}])
        later = m.build_apify_input(self.cfg, {"last_success": now - 2 * 3600}, now)
        self.assertEqual(later["onlyPostsNewerThan"], "6 hours")
        outage = m.build_apify_input(self.cfg, {"last_success": now - 30 * 3600}, now)
        self.assertEqual(outage["onlyPostsNewerThan"], "31 hours")  # widened after an outage
        off = m.build_apify_input({**self.cfg, "apify_newer_than_hours": 0}, {"last_success": now}, now)
        self.assertNotIn("onlyPostsNewerThan", off)
        extra = m.build_apify_input({**self.cfg, "apify_extra_input": {"countryCode": "FR"}}, {}, now)
        self.assertEqual(extra["countryCode"], "FR")

    def test_fetch_latest_limits_to_three_and_detects_bad_runs(self):
        rows = [row(i, i * 10) for i in range(1, 8)] + [row(99, 999, video=False)]
        with mock.patch.object(m, "apify_fetch_rows", lambda c, i: rows):
            vids = m.fetch_latest(self.cfg, {}, time.time())
        self.assertEqual([v["id"] for v in vids], ["7", "6", "5"])
        with mock.patch.object(m, "apify_fetch_rows", lambda c, i: [{"error": "login_wall"}]), \
                self.assertRaises(RuntimeError):
            m.fetch_latest(self.cfg, {}, time.time())
        with mock.patch.object(m, "apify_fetch_rows", lambda c, i: []), self.assertRaises(RuntimeError):
            m.fetch_latest(self.cfg, {}, time.time())                       # first run, nothing at all
        with mock.patch.object(m, "apify_fetch_rows", lambda c, i: []):     # windowed run, nothing new: OK
            self.assertEqual(m.fetch_latest(self.cfg, {"last_success": 1}, time.time()), [])


class TestQueue(Base):
    def vids(self, ids):
        return [{"id": str(i), "url": f"https://f/{i}", "download_url": f"https://f/{i}", "text": "t",
                 "ts": None, "direct_urls": ["https://cdn/x.mp4"]} for i in ids]

    def test_oldest_first_cap_and_dedupe(self):
        st = {"items": {}, "next_seq": 0}
        self.assertEqual(m.register(st, self.vids([5, 4, 3]), 1), 3)
        self.assertEqual(m.due_keys(st, {**self.cfg, "max_items_per_run": 2}), ["3", "4"])
        self.assertEqual(m.register(st, self.vids([6, 5, 4, 3]), 2), 1)      # only the new one
        self.assertEqual(m.due_keys(st, self.cfg), ["3", "4", "5"])

    def test_backoff_and_gave_up(self):
        st = {"items": {}, "next_seq": 0}
        m.register(st, self.vids([2, 1]), 1)
        st["items"]["1"].update(status="failed", attempts=1, last_attempt=1000)
        cfg = {**self.cfg, "retry_backoff_minutes": 30}
        self.assertEqual(m.due_keys(st, cfg, now=1000 + 60), ["2"])
        self.assertEqual(m.due_keys(st, cfg, now=1000 + 31 * 60)[0], "1")
        st["items"]["1"]["attempts"] = cfg["max_attempts"]
        m.due_keys(st, cfg, now=10 ** 9)
        self.assertEqual(st["items"]["1"]["status"], "gave_up")
        self.assertNotIn("direct_urls", st["items"]["1"])

    def test_prune_keeps_newest(self):
        big = {"items": {str(i): {"status": "done", "seq": i} for i in range(10)}, "next_seq": 10}
        self.assertEqual(m.prune_state(big, {**self.cfg, "state_max_items": 6}, set()), 4)
        self.assertIn("9", big["items"]); self.assertNotIn("0", big["items"])


class TestProcessing(Base):
    def setUp(self):
        super().setUp()
        self.f = self.tmp / "x.mp4"; self.f.write_bytes(b"0" * 100)
        self.n = {"dl": 0, "vid": 0, "txt": 0, "note": []}
        self.mode = {"vid": None, "txt": None, "dur": 30.0}
        p = [mock.patch.object(m, "download", lambda it, fo, c: self.n.__setitem__("dl", self.n["dl"] + 1) or self.f),
             mock.patch.object(m, "probe_duration", lambda s: self.mode["dur"]),
             mock.patch.object(m, "render", lambda s, t, o, c: self.f),
             mock.patch.object(m, "checkpoint", lambda c, w: None),
             mock.patch.object(m, "send_video", self.fake_video),
             mock.patch.object(m, "send_text", self.fake_text)]
        for x in p:
            x.start(); self.addCleanup(x.stop)

    def fake_video(self, f, c, link):
        if self.mode["vid"]:
            raise self.mode["vid"]
        self.n["vid"] += 1
        return "v"

    def fake_text(self, t, c):
        if self.mode["txt"]:
            raise self.mode["txt"]
        if t.startswith(("⚠️", "✅")):
            self.n["note"].append(t); return "n"
        self.n["txt"] += 1
        return "t"

    def fresh(self, text="Bonjour — مرحبا"):
        v = {"id": "k1", "url": "https://f/1", "download_url": "https://f/1", "text": text, "ts": 5, "direct_urls": []}
        st = {"items": {}, "next_seq": 0}
        m.register(st, [v], 1)
        return st, st["items"]["k1"]

    def test_normal_flow_and_never_resent(self):
        s, it = self.fresh()
        m.process_one("k1", s, self.cfg)
        self.assertEqual((it["status"], self.n["vid"], self.n["txt"]), ("done", 1, 1))
        m.process_one("k1", s, self.cfg)
        self.assertEqual((self.n["vid"], self.n["txt"], self.n["dl"]), (1, 1, 1))

    def test_no_text_means_video_only(self):
        s, it = self.fresh(text="")
        m.process_one("k1", s, self.cfg)
        self.assertEqual((it["status"], self.n["vid"], self.n["txt"]), ("done", 1, 0))

    def test_text_fails_after_video_retry_sends_only_text(self):
        s, it = self.fresh()
        self.mode["txt"] = m.SendError("HTTP 400", True)
        m.execute(s, self.cfg, ["k1"])
        self.assertTrue(it["video_sent"] and not it["text_sent"] and it["status"] == "failed")
        self.mode["txt"] = None
        m.execute(s, self.cfg, ["k1"])
        self.assertEqual((self.n["dl"], self.n["vid"], self.n["txt"], it["status"]), (1, 1, 1, "done"))

    def test_ambiguous_policies(self):
        s, it = self.fresh()
        self.mode["vid"] = m.SendError("timeout", False)
        m.execute(s, self.cfg, ["k1"])
        self.assertEqual(it["send_unknown"], "video")
        self.mode["vid"] = None
        m.execute(s, self.cfg, ["k1"])
        self.assertTrue(self.n["vid"] == 0 and it["video_assumed"] and it["status"] == "done")
        s, it = self.fresh()
        self.mode["vid"] = m.SendError("timeout", False)
        m.execute(s, self.cfg, ["k1"])
        self.mode["vid"] = None
        m.execute(s, {**self.cfg, "ambiguous_send_policy": "retry"}, ["k1"])
        self.assertEqual((self.n["vid"], it["status"]), (1, "done"))

    def test_crash_while_pending_is_ambiguous(self):
        s, it = self.fresh()
        it["status"] = "video_send_pending"
        m.execute(s, self.cfg, ["k1"])
        self.assertEqual((self.n["vid"], it["status"]), (0, "done"))

    def test_time_budget_is_not_a_failure(self):
        s, it = self.fresh()
        with mock.patch.object(m, "render", lambda *a: (_ for _ in ()).throw(m.TimeBudgetExceeded("x"))):
            m.execute(s, self.cfg, ["k1"])
        self.assertEqual((it["status"], it["attempts"]), ("queued", 0))
        s, it = self.fresh()
        m.DEADLINE = time.time() + 0.5
        m.execute(s, {**self.cfg, "min_item_seconds": 5}, ["k1"])
        self.assertEqual(it["status"], "queued")

    def test_too_long_video_skipped(self):
        s, it = self.fresh()
        self.mode["dur"] = 9999
        self.assertEqual(m.execute(s, self.cfg, ["k1"]), 0)
        self.assertEqual(it["status"], "skipped")

    def test_gave_up_sends_one_notice(self):
        s, it = self.fresh()
        self.mode["vid"] = m.SendError("HTTP 400", True)
        cfg = {**self.cfg, "max_attempts": 2}
        m.execute(s, cfg, ["k1"]); self.assertEqual(self.n["note"], [])
        m.execute(s, cfg, ["k1"])
        self.assertEqual((it["status"], len(self.n["note"])), ("gave_up", 1))


class TestDry(Base):
    def test_dry_run_never_calls_api(self):
        m.DRY = True
        f = self.tmp / 'v.mp4'; f.write_bytes(b'0' * 10)
        with mock.patch.object(m, 'api_call', side_effect=AssertionError('API called in dry-run')):
            self.assertEqual(m.send_text('x', self.cfg), 'dry-run')
            self.assertEqual(m.send_video(f, self.cfg, 'https://f/1'), 'dry-run')


class TestHealth(Base):
    def test_alert_once_then_recovery(self):
        sent = []
        with mock.patch.object(m, "send_text", lambda t, c: sent.append(t) or "id"):
            st = {"items": {}}
            fires = [m.record_result(st, self.cfg, False, "boom") for _ in range(5)]
            self.assertEqual(fires, [False, False, True, False, False])
            self.assertEqual(len(sent), 1)
            m.record_result(st, self.cfg, True)
        self.assertEqual(len(sent), 2); self.assertEqual(st["health"]["failures"], 0)


class TestRun(Base):
    """End-to-end run(): fake Apify + fake media/sending."""
    def setUp(self):
        super().setUp()
        self.sent = {"vid": [], "txt": []}
        self.rows = []
        f = self.tmp / "x.mp4"; f.write_bytes(b"0" * 10)
        ps = [mock.patch.object(m, "apify_fetch_rows", lambda c, i: self.rows),
              mock.patch.object(m, "download", lambda it, fo, c: f),
              mock.patch.object(m, "probe_duration", lambda s: 20.0),
              mock.patch.object(m, "render", lambda s, t, o, c: f),
              mock.patch.object(m, "checkpoint", lambda c, w: None),
              mock.patch.object(m, "send_video", lambda fl, c, link: self.sent["vid"].append(link) or "v"),
              mock.patch.object(m, "send_text", lambda t, c: self.sent["txt"].append(t) or "t")]
        for p in ps:
            p.start(); self.addCleanup(p.stop)

    def test_three_then_one_then_nothing(self):
        self.rows = [row(i, i) for i in range(1, 8)]
        self.assertEqual(m.run(self.cfg, now=1000), 0)
        self.assertEqual(len(self.sent["vid"]), 3)                           # newest 3
        self.assertEqual([re.search(r"/reel/(\d+)", l).group(1) for l in self.sent["vid"]], ["5", "6", "7"])
        self.assertEqual(len(self.sent["txt"]), 3)
        self.rows = [row(8, 8)] + self.rows
        m.run(self.cfg, now=1000 + 7200)
        self.assertEqual(len(self.sent["vid"]), 4)                           # only the new one
        m.run(self.cfg, now=1000 + 14400)
        self.assertEqual(len(self.sent["vid"]), 4)                           # nothing new -> nothing sent
        st = m.load_state()
        self.assertEqual(st["health"]["failures"], 0); self.assertIn("heartbeat", st)

    def test_one_video_and_photos_ignored(self):
        self.rows = [row(1, 1, video=False), row(2, 2), row(3, 3, video=False)]
        m.run(self.cfg, now=1000)
        self.assertEqual(len(self.sent["vid"]), 1)

    def test_apify_failure_is_counted_and_alerts_once(self):
        with mock.patch.object(m, "apify_fetch_rows", side_effect=RuntimeError("Apify run X ended with status FAILED")):
            codes = [m.run(self.cfg, now=1000 + i) for i in range(4)]
        self.assertEqual(codes, [0, 0, 1, 0])
        self.assertEqual(sum("⚠️" in t for t in self.sent["txt"]), 1)


class TestCaption(Base):
    def render_png(self, text, **over):
        out = self.tmp / "c.png"
        m.make_caption(text, out, {**self.cfg, **over})
        from PIL import Image
        img = Image.open(out)
        return img, img.getchannel("A")

    def white_bbox(self, img):
        px = img.convert("RGBA").load()
        xs, ys = [], []
        for y in range(img.height):
            for x in range(img.width):
                r, g, b, a = px[x, y]
                if r > 230 and g > 230 and b > 230 and a > 200:
                    xs.append(x); ys.append(y)
        return (min(xs), max(xs), min(ys), max(ys)) if xs else None

    def test_empty_text_transparent(self):
        _, a = self.render_png("   😀 https://x.com ")
        self.assertEqual(a.getextrema(), (0, 0))

    def test_three_languages_render_with_correct_alignment(self):
        ar = self.white_bbox(self.render_png("مرحبا بكم في قناتنا الجديدة")[0])
        fr = self.white_bbox(self.render_png("Découvrez la nouvelle chanson « Été » — déjà disponible !")[0])
        en = self.white_bbox(self.render_png("Brand new track out now, listen on all platforms")[0])
        for bb in (ar, fr, en):
            self.assertIsNotNone(bb)
        self.assertGreater(ar[1], 1000 - 20)          # Arabic hugs the right edge
        self.assertLess(fr[0], 80); self.assertLess(en[0], 80)   # French/English start on the left

    def test_mixed_and_long_text_fits_panel(self):
        long = ("هذا نص طويل جدا " * 60) + " Texte français très long " * 40
        img, a = self.render_png(long)
        bb = self.white_bbox(img)
        self.assertLessEqual(bb[3], self.cfg["caption_panel_height"] - 20)
        self.assertGreater(bb[0], 28); self.assertLess(bb[1], 1080 - 28)

    def test_pillow_uses_basic_layout_so_arabic_is_not_reversed_twice(self):
        from PIL import ImageFont
        seen = {}
        real = ImageFont.truetype
        def spy(*a, **k):
            seen.update(k)
            return real(*a, **k)
        with mock.patch.object(ImageFont, "truetype", spy):
            self.render_png("مرحبا")
        self.assertEqual(seen.get("layout_engine"), ImageFont.Layout.BASIC)

    def test_arabic_glyph_order_matches_reference(self):
        """Pixel-level guard: the first Arabic word must sit at the RIGHT end of the line."""
        from PIL import Image, ImageDraw, ImageFont
        import arabic_reshaper
        from bidi.algorithm import get_display
        img, _ = self.render_png("سلام عليكم ورحمة الله")
        font = ImageFont.truetype(self.cfg["font_path"], self.cfg["caption_font_size"], layout_engine=ImageFont.Layout.BASIC)
        ref = Image.new("L", (1080, 200), 0)
        ImageDraw.Draw(ref).text((1020, 20), get_display(arabic_reshaper.reshape("سلام عليكم ورحمة الله"), base_dir="R"),
                                 font=font, fill=255, anchor="ra", stroke_width=1)
        ref_box = ref.point(lambda v: 255 if v > 200 else 0).getbbox()
        got = self.white_bbox(img)
        self.assertAlmostEqual(got[1], ref_box[2] - 1, delta=3)     # same right edge
        self.assertAlmostEqual(got[1] - got[0], ref_box[2] - ref_box[0] - 1, delta=4)  # same width

    def test_cleaning(self):
        self.assertEqual(m.clean_caption("Salut 😀🎵 https://a.b/c  \u200fعالم", 100), "Salut عالم")
        self.assertTrue(m.is_rtl("مرحبا hello")); self.assertFalse(m.is_rtl("Hello مرحبا world")); self.assertFalse(m.is_rtl("Été"))


class TestMedia(Base):
    def synth(self, path, audio=True, secs=4, noisy=False):
        vf = "testsrc2=size=640x360:rate=24" + (",noise=alls=60:allf=t" if noisy else "")
        a = ["-f", "lavfi", "-i", f"sine=frequency=440:duration={secs}"] if audio else []
        m.cmd(["ffmpeg", "-y", "-f", "lavfi", "-i", vf, *a, "-t", str(secs), "-c:v", "libx264",
               *(["-c:a", "aac"] if audio else []), "-shortest", str(path)], timeout=120)

    def probe(self, path):
        v = m.cmd(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                   "-of", "csv=p=0", str(path)])
        return v, m.has_audio(path), m.probe_duration(path)

    def test_render_all_cases(self):
        a1 = self.tmp / "a1.mp4"; self.synth(a1)
        o1 = m.render(a1, "اختبار عربي — Test français : été — English 😀", self.tmp / "o1.mp4", self.cfg)
        wh, aud, dur = self.probe(o1)
        self.assertEqual(wh, "1080,1920"); self.assertTrue(aud); self.assertTrue(2.9 < dur < 3.5)
        a2 = self.tmp / "a2.mp4"; self.synth(a2, audio=False)
        wh, aud, _ = self.probe(m.render(a2, "", self.tmp / "o2.mp4", self.cfg))
        self.assertEqual(wh, "1080,1920"); self.assertFalse(aud)
        a3 = self.tmp / "a3.mp4"; self.synth(a3, secs=3, noisy=True)
        o3 = m.render(a3, "size", self.tmp / "o3.mp4", {**self.cfg, "max_video_mb": 0.12, "crf_start": 28})
        self.assertLessEqual(o3.stat().st_size, 0.12 * 1048576)

    def test_ytdlp_cli_flags_are_valid(self):
        with self.assertRaises((RuntimeError, m.SkipItem)) as cm:
            m.download_ytdlp("https://invalid.invalid/none", self.tmp, {**self.cfg, "download_timeout_seconds": 60})
        msg = str(cm.exception).lower()
        self.assertNotIn("unrecognized arguments", msg); self.assertNotIn("usage:", msg)

    def test_direct_download_rejects_non_video(self):
        class R:
            status_code, headers = 200, {}
            def __enter__(s): return s
            def __exit__(s, *a): return False
            def iter_content(s, n): yield b"<html>not a video</html>"
        with mock.patch.object(m.requests, "get", lambda *a, **k: R()), self.assertRaises(RuntimeError):
            m.download_direct("https://cdn/x.mp4", self.tmp, self.cfg)


if __name__ == "__main__":
    unittest.main()
