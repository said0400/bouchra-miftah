"""Offline tests (no network, no WhatsApp). Run:  python -m unittest discover -s tests -v"""
import array
import copy
import json
import math
import os
import pathlib
import random
import re
import subprocess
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
        self.old = (m.STATE_FILE, m.DRY, m.DEADLINE, m.RNG)
        m.STATE_FILE, m.DRY, m.DEADLINE, m.RNG = self.tmp / "processed.json", False, None, random.Random(1234)
        self.cfg = copy.deepcopy(CFG)
        self.cfg["output_dir"] = str(self.tmp / "out")
        self.cfg["assets_dir"] = str(self.tmp / "assets")             # empty unless a test fills it

    def tearDown(self):
        m.STATE_FILE, m.DRY, m.DEADLINE, m.RNG = self.old


class TestConfig(Base):
    def test_shipped_config_valid_and_no_unknown_keys(self):
        cfg = m.get_cfg()
        self.assertEqual(set(m.load_json(m.CFG_FILE, {})) - set(m.DEFAULTS), set())
        self.assertTrue(cfg["facebook_page_url"].startswith("https://"))

    def test_invalid_values_rejected(self):
        for bad in ({"caption_font_min": 200}, {"accent_color": "yellow"}, {"box_width": 1200}, {"api_connect_timeout": 0}, {"upload_fallback_link_mb": -1}, {"api_timeout": -1}, {"send_source_link": "yes"}, {"top_upscale": 1}, {"title_box_height": 40}, {"frame_color": "red"}, {"default_titles": []}, {"stack_top_y": 1500}, {"music_volume": 9}, {"cover_seconds": 5}, {"square_tolerance": 2}, {"main_box_size": 1000}, {"max_video_mb": 0}, {"large_video_action": "email"}, {"release_tag": "bad tag"}, {"x264_preset_long": "fastest"}, {"max_attempts": "5"}, {"min_item_seconds": 99999},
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
        self.n = {"dl": 0, "vid": 0, "txt": 0, "note": [], "links": []}
        self.mode = {"vid": None, "txt": None, "dur": 30.0}
        p = [mock.patch.object(m, "download", lambda it, fo, c: self.n.__setitem__("dl", self.n["dl"] + 1) or self.f),
             mock.patch.object(m, "probe_duration", lambda s: self.mode["dur"]),
             mock.patch.object(m, "render", self.fake_render),
             mock.patch.object(m, "checkpoint", lambda c, w: None),
             mock.patch.object(m, "send_video", self.fake_video),
             mock.patch.object(m, "send_text", self.fake_text)]
        for x in p:
            x.start(); self.addCleanup(x.stop)

    def fake_render(self, s, t, o, c, **k):
        self.n.setdefault("renders", []).append(k.get("allow_oversize", False))
        self.n.setdefault("render_calls", []).append({"text": t, **k})
        return self.f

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
        if "https://cdn.example/" in t:
            self.n["links"].append(t); return "l"
        self.n["txt"] += 1
        self.n.setdefault("texts", []).append(t)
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
        self.assertEqual(m.DEFAULTS["ambiguous_send_policy"], "retry")            # a lost video is worse than a duplicate
        skip = {**self.cfg, "ambiguous_send_policy": "skip"}
        s, it = self.fresh()
        self.mode["vid"] = m.SendError("timeout", False)
        m.execute(s, skip, ["k1"])
        self.assertEqual(it["send_unknown"], "video")
        self.mode["vid"] = None
        m.execute(s, skip, ["k1"])
        self.assertTrue(self.n["vid"] == 0 and it["video_assumed"] and it["status"] == "done")     # skip: no duplicate
        s, it = self.fresh()
        self.mode["vid"] = m.SendError("timeout", False)
        m.execute(s, self.cfg, ["k1"])
        self.mode["vid"] = None
        m.execute(s, self.cfg, ["k1"])                                                             # default: sent again
        self.assertEqual((self.n["vid"], it["status"], it.get("video_assumed")), (1, "done", None))

    def test_crash_while_pending_is_ambiguous(self):
        s, it = self.fresh()
        it["status"] = "video_send_pending"
        m.execute(s, {**self.cfg, "ambiguous_send_policy": "skip"}, ["k1"])
        self.assertEqual((self.n["vid"], it["status"]), (0, "done"))
        s, it = self.fresh()
        it["status"] = "video_send_pending"
        m.execute(s, self.cfg, ["k1"])                                                             # default: send it again
        self.assertEqual((self.n["vid"], it["status"]), (1, "done"))

    def test_only_the_title_is_sent_as_text_no_link_no_header(self):
        s, it = self.fresh("Bonjour tout le monde")
        m.process_one("k1", s, self.cfg)
        self.assertEqual(self.n["texts"], ["Bonjour tout le monde"])
        self.assertEqual(self.n["vid"], 1)

    def test_source_link_and_header_only_when_asked(self):
        s, it = self.fresh("Salut")
        m.process_one("k1", s, {**self.cfg, "send_source_link": True, "text_message_header": "Titre :"})
        self.assertEqual(self.n["texts"], ["Titre :\n\nSalut\n\nhttps://f/1"])

    def test_time_budget_is_not_a_failure(self):
        s, it = self.fresh()
        with mock.patch.object(m, "render", lambda *a, **k: (_ for _ in ()).throw(m.TimeBudgetExceeded("x"))):
            m.execute(s, self.cfg, ["k1"])
        self.assertEqual((it["status"], it["attempts"]), ("queued", 0))
        s, it = self.fresh()
        m.DEADLINE = time.time() + 0.5
        m.execute(s, {**self.cfg, "min_item_seconds": 5}, ["k1"])
        self.assertEqual(it["status"], "queued")

    def test_video_copy_and_text_are_saved_for_download(self):
        s, it = self.fresh("Bonjour \u0645\u0631\u062d\u0628\u0627")
        m.process_one("k1", s, self.cfg)
        out = self.tmp / "out"
        self.assertEqual(it["saved_as"], "k1.mp4")
        self.assertEqual((out / "k1.mp4").read_bytes(), self.f.read_bytes())
        txt = (out / "k1.txt").read_text(encoding="utf-8")
        self.assertIn("https://f/1", txt); self.assertIn("Bonjour \u0645\u0631\u062d\u0628\u0627", txt)

    def test_copy_is_saved_even_when_sending_fails_and_failures_never_break_the_run(self):
        s, it = self.fresh()
        self.mode["vid"] = m.SendError("HTTP 400", True)
        m.execute(s, self.cfg, ["k1"])
        self.assertTrue((self.tmp / "out" / "k1.mp4").exists())              # available to download anyway
        s, it = self.fresh()
        self.mode["vid"] = None
        with mock.patch.object(m.shutil, "copy2", side_effect=OSError("disk full")):
            m.process_one("k1", s, self.cfg)
        self.assertEqual(it["status"], "done"); self.assertNotIn("saved_as", it)

    def test_output_dir_empty_disables_saving(self):
        s, it = self.fresh()
        m.process_one("k1", s, {**self.cfg, "output_dir": ""})
        self.assertFalse((self.tmp / "out").exists())

    BIG = {"max_video_mb": 0.00005}            # 50 bytes -> the 100-byte test video counts as "too big"

    def test_oversized_video_is_uploaded_and_only_a_link_is_sent(self):
        s, it = self.fresh()
        up = []
        with mock.patch.object(m, "release_upload", lambda p, name, c: up.append(name) or "https://cdn.example/k1.mp4"):
            m.process_one("k1", s, {**self.cfg, **self.BIG})
        self.assertEqual(self.n["vid"], 0)                                   # no file sent to WhatsApp
        self.assertEqual(up, ["k1.mp4"])
        self.assertEqual(len(self.n["links"]), 1); self.assertIn("https://cdn.example/k1.mp4", self.n["links"][0])
        self.assertEqual((it["status"], it["video_sent"], self.n["txt"]), ("done", True, 1))   # + the post text
        self.assertEqual(self.n["renders"], [True])
        self.assertFalse((self.tmp / "out" / "k1.mp4").exists())             # the release is the download

    def test_link_send_retry_does_not_download_or_upload_again(self):
        s, it = self.fresh()
        up = []
        self.mode["txt"] = m.SendError("HTTP 400", True)
        with mock.patch.object(m, "release_upload", lambda p, name, c: up.append(name) or "https://cdn.example/k1.mp4"):
            m.execute(s, {**self.cfg, **self.BIG}, ["k1"])
            self.assertEqual((it["status"], it["video_url"]), ("failed", "https://cdn.example/k1.mp4"))
            self.mode["txt"] = None
            m.execute(s, {**self.cfg, **self.BIG}, ["k1"])
        self.assertEqual((self.n["dl"], len(up), len(self.n["links"]), it["status"]), (1, 1, 1, "done"))

    def test_upload_failure_falls_back_to_compressing(self):
        s, it = self.fresh()
        with mock.patch.object(m, "release_upload", side_effect=RuntimeError("no token")):
            m.process_one("k1", s, {**self.cfg, **self.BIG})
        self.assertEqual(self.n["renders"], [True, False])                   # second render must fit the limit
        self.assertEqual((self.n["vid"], it["status"]), (1, "done"))

    def test_compress_mode_never_uploads(self):
        s, it = self.fresh()
        with mock.patch.object(m, "release_upload", side_effect=AssertionError("uploaded")):
            m.process_one("k1", s, {**self.cfg, "large_video_action": "compress", **self.BIG})
        self.assertEqual((self.n["renders"], self.n["vid"]), ([False], 1))

    def test_small_video_is_sent_as_a_file(self):
        s, it = self.fresh()
        with mock.patch.object(m, "release_upload", side_effect=AssertionError("uploaded")):
            m.process_one("k1", s, self.cfg)
        self.assertEqual((self.n["vid"], self.n["links"]), (1, []))

    def test_ten_minute_videos_are_accepted_but_longer_ones_skipped(self):
        self.assertEqual(self.cfg["max_source_seconds"], 600)
        s, it = self.fresh(); self.mode["dur"] = 599
        m.process_one("k1", s, self.cfg); self.assertEqual(it["status"], "done")
        s, it = self.fresh(); self.mode["dur"] = 601
        m.execute(s, self.cfg, ["k1"]); self.assertEqual(it["status"], "skipped")

    def make_assets_dir(self):
        root = pathlib.Path(self.cfg["assets_dir"])
        names = {"top": ["top_01.mp4", "top_02.mp4"], "outro": ["outro_01.mp4"], "music": ["music_01.mp3"],
                 "cover": ["cover.jpg"]}
        for kind, files in names.items():
            (root / kind).mkdir(parents=True, exist_ok=True)
            for n in files:
                (root / kind / n).write_bytes(b"x")

    def test_assets_and_text_go_to_render(self):
        self.make_assets_dir()
        s, it = self.fresh("Bonjour")
        m.process_one("k1", s, self.cfg)
        call = self.n["render_calls"][0]
        a = call["assets"]
        self.assertEqual(call["text"], "Bonjour")
        self.assertIn(a["top"].name, ("top_01.mp4", "top_02.mp4"))
        self.assertEqual((a["outro"].name, a["music"].name, a["cover"].name), ("outro_01.mp4", "music_01.mp3", "cover.jpg"))
        self.assertTrue(0 <= a["music_frac"] < 1)
        self.assertIsNone(it["picks"]["title"])

    def test_no_text_uses_a_default_title_but_sends_no_text_message(self):
        s, it = self.fresh("")
        m.process_one("k1", s, self.cfg)
        self.assertIn(self.n["render_calls"][0]["text"], self.cfg["default_titles"])
        self.assertEqual((self.n["txt"], it["status"]), (0, "done"))

    def test_picks_are_kept_for_retries_and_dropped_when_render_fails(self):
        self.make_assets_dir()
        s, it = self.fresh()
        self.mode["vid"] = m.SendError("HTTP 400", True)
        m.execute(s, self.cfg, ["k1"])
        bags = copy.deepcopy(s["bags"])
        self.mode["vid"] = None
        m.execute(s, self.cfg, ["k1"])
        c = self.n["render_calls"]
        self.assertEqual(c[0]["assets"], c[1]["assets"])                     # a retry renders the same thing
        self.assertEqual(s["bags"], bags)                                    # ...and does not consume the rotation
        s2, it2 = self.fresh()
        with mock.patch.object(m, "render", side_effect=RuntimeError("bad asset")):
            m.execute(s2, self.cfg, ["k1"])
        self.assertNotIn("picks", it2)                                       # next attempt picks again

    def test_default_titles_rotate_without_immediate_repeat(self):
        state = {"items": {}, "next_seq": 0}
        titles = []
        for i in range(9):
            m.register(state, [{"id": f"k{i}", "url": f"https://f/{i}", "download_url": f"https://f/{i}",
                                "text": "", "ts": None, "direct_urls": []}], 1)
            m.process_one(f"k{i}", state, self.cfg)
            titles.append(self.n["render_calls"][-1]["text"])
        self.assertTrue(all(x != y for x, y in zip(titles, titles[1:])), titles)
        self.assertEqual(set(titles), set(self.cfg["default_titles"]))
        self.assertEqual(sorted(titles[:3]), sorted(self.cfg["default_titles"]))   # a full cycle uses each once

    SMALL_LIMIT = {"upload_fallback_link_mb": 0.00005}     # 50 bytes: the 100-byte test file counts as "big"

    def test_failed_upload_of_a_big_file_falls_back_to_a_download_link(self):
        s, it = self.fresh()
        self.mode["vid"] = m.SendError("GREEN-API request failed after 61 s while sending 93.5 MB: ConnectionError", False)
        with mock.patch.object(m, "release_upload", lambda p, name, c: "https://cdn.example/k1.mp4"):
            m.process_one("k1", s, {**self.cfg, **self.SMALL_LIMIT})
        self.assertEqual((self.n["vid"], len(self.n["links"]), it["status"], it["video_sent"]), (0, 1, "done", True))
        self.assertNotIn("send_unknown", it)
        self.assertEqual(self.n["renders"], [True])                                    # the video was NOT rendered again
        self.assertIn("https://cdn.example/k1.mp4", self.n["links"][0])

    def test_no_fallback_when_it_cannot_help_or_is_switched_off(self):
        err = m.SendError("GREEN-API request failed after 61 s: ConnectionError", False)
        for name, cfg in (("small file", self.cfg), ("disabled", {**self.cfg, "upload_fallback_link_mb": 0}),
                          ("compress mode", {**self.cfg, **self.SMALL_LIMIT, "large_video_action": "compress"})):
            s, it = self.fresh()
            self.mode["vid"] = err
            with mock.patch.object(m, "release_upload", side_effect=AssertionError("uploaded")):
                m.execute(s, cfg, ["k1"])
            self.assertEqual((it["status"], it.get("send_unknown"), self.n["links"]), ("failed", "video", []), name)

    def test_if_the_link_fails_too_the_original_error_is_kept_and_the_video_is_retried(self):
        s, it = self.fresh()
        self.mode["vid"] = m.SendError("GREEN-API request failed: ConnectionError", False)
        cfg = {**self.cfg, **self.SMALL_LIMIT}
        with mock.patch.object(m, "release_upload", side_effect=RuntimeError("no token")):
            m.execute(s, cfg, ["k1"])
        self.assertEqual((it["status"], it["send_unknown"], it.get("video_url")), ("failed", "video", None))
        self.assertIn("ConnectionError", it["last_error"])
        self.mode["vid"] = None
        m.execute(s, cfg, ["k1"])                                                      # default policy: sent again
        self.assertEqual((it["status"], self.n["vid"]), ("done", 1))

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


class TestRelease(Base):
    def setUp(self):
        super().setUp()
        self.f = self.tmp / "v.mp4"; self.f.write_bytes(b"0" * 1000)
        self.env = mock.patch.dict(os.environ, {"GITHUB_TOKEN": "ghs_secret123", "GITHUB_REPOSITORY": "me/repo"})
        self.env.start()
        self.calls = []
        self.release_exists = False
        old = "2020-01-01T00:00:00Z"
        new = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.assets = [{"id": 1, "name": "k1.mp4", "created_at": new}, {"id": 2, "name": "old.mp4", "created_at": old},
                       {"id": 3, "name": "fresh.mp4", "created_at": new}]

        def request(method, url, **kw):
            self.calls.append((method, url, kw))
            if method == "GET" and url.endswith("/releases/tags/videos"):
                return FakeResp(200 if self.release_exists else 404, {"id": 9}, "nf")
            if method == "POST" and url.endswith("/repos/me/repo/releases"):
                return FakeResp(201, {"id": 9})
            if method == "GET" and url.endswith("/releases/9/assets"):
                return FakeResp(200, list(self.assets))
            if method == "DELETE":
                self.assets = [a for a in self.assets if f"/assets/{a['id']}" not in url]
                return FakeResp(204, None)
            if method == "POST" and "uploads.github.com" in url:
                return FakeResp(201, {"browser_download_url": f"https://github.com/me/repo/releases/download/videos/{kw['params']['name']}"})
            return FakeResp(500, None, "unexpected " + method + url)
        p = mock.patch.object(m.requests, "request", request); p.start()
        self.addCleanup(p.stop); self.addCleanup(self.env.stop)

    def test_upload_creates_release_replaces_same_name_and_cleans_old_assets(self):
        url = m.release_upload(self.f, "k1.mp4", self.cfg)
        self.assertEqual(url, "https://github.com/me/repo/releases/download/videos/k1.mp4")
        methods = [(c[0], c[1].split("repos/me/repo")[-1]) for c in self.calls]
        self.assertIn(("POST", "/releases"), methods)                         # created because it was missing
        self.assertIn(("DELETE", "/releases/assets/1"), methods)             # same name replaced
        self.assertIn(("DELETE", "/releases/assets/2"), methods)             # older than release_keep_days
        self.assertNotIn(("DELETE", "/releases/assets/3"), methods)          # recent asset kept
        up = [c for c in self.calls if c[0] == "POST" and "uploads.github.com" in c[1]][0]
        self.assertEqual(up[2]["headers"]["Content-Type"], "video/mp4")
        self.assertEqual(up[2]["headers"]["Authorization"], "Bearer ghs_secret123")

    def test_existing_release_is_reused(self):
        self.release_exists = True
        m.release_upload(self.f, "x.mp4", self.cfg)
        self.assertFalse(any(c[0] == "POST" and c[1].endswith("/releases") for c in self.calls))

    def test_missing_token_and_api_errors(self):
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": ""}), self.assertRaises(RuntimeError):
            m.release_upload(self.f, "x.mp4", self.cfg)
        with mock.patch.object(m.requests, "request", lambda *a, **k: FakeResp(403, None, "rate limited ghs_secret123")), \
                self.assertRaises(RuntimeError) as cm:
            m.release_upload(self.f, "x.mp4", self.cfg)
        self.assertIn("403", str(cm.exception))

    def test_cleanup_can_be_disabled(self):
        m.release_upload(self.f, "x.mp4", {**self.cfg, "release_keep_days": 0})
        self.assertFalse(any(c[0] == "DELETE" and c[1].endswith("/assets/2") for c in self.calls))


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
              mock.patch.object(m, "render", lambda s, t, o, c, **k: f),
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
    def draw(self, text, **over):
        from PIL import Image
        out = self.tmp / "c.png"
        h = m.make_caption(text, out, {**self.cfg, **over})
        return (h, Image.open(out).convert("RGBA")) if h else (0, None)

    @staticmethod
    def pixels(img):
        px = img.load()
        return [px[x, y] for y in range(img.height) for x in range(img.width)]

    @staticmethod
    def yellow(p, tol=12):
        return p[3] > 200 and abs(p[0] - 255) <= tol and abs(p[1] - 212) <= tol and p[2] <= tol

    def row_box(self, img, row):
        px = img.load()
        xs = [x for x in range(img.width) if px[x, row][3] > 200]
        return min(xs), max(xs)

    def test_no_text_no_file(self):
        self.assertEqual(self.draw("  https://x.com  ")[0], 0)

    def test_up_to_seven_words_one_line_more_than_seven_two_lines(self):
        five = m.plan_caption("تفرج تاللخر غيهرب ليك 😂😂", self.cfg)                    # 4 words + emoji = 5
        seven = m.plan_caption("شي نهار غيهرب ليا مع هادو 😂😂", self.cfg)               # 6 words + emoji = 7
        eight = m.plan_caption("شي نهار غيهرب ليا مع هادو اليوم 😂😂", self.cfg)         # 8 with the emoji
        real = m.plan_caption("صابيري عرض على أمين مول طون يفطرو بأشهر أكلة كاينة فمدينة مراكش 🇲🇦😅", self.cfg)
        self.assertEqual((len(five["lines"]), len(seven["lines"])), (1, 1))
        self.assertEqual((len(eight["lines"]), len(real["lines"])), (2, 2))
        self.assertGreater(five["size"], real["size"])                              # one line = bigger font

    def test_font_follows_length_and_long_text_is_cut(self):
        sizes = [m.plan_caption(" ".join(["كلمة"] * n), self.cfg)["size"] for n in (2, 8, 14, 22)]
        self.assertEqual(sizes, sorted(sizes, reverse=True))
        self.assertGreater(sizes[0], sizes[-1])
        long = m.plan_caption("كلمة " * 80, self.cfg)
        self.assertEqual((long["size"], len(long["lines"])), (self.cfg["caption_font_min"], 2))
        self.assertTrue(long["lines"][-1].endswith("\u2026"))

    def test_everything_fits_inside_the_title_box(self):
        texts = ["Hello", "Nouveau single de la semaine disponible partout maintenant !",
                 "كلمة " * 40, "مرحبا بكم 🎵🔥 " * 6, "Supercalifragilisticexpialidocious" * 3,
                 "صابيري عرض على أمين مول طون يفطرو بأشهر أكلة كاينة فمدينة مراكش 🇲🇦😅"]
        for text in texts:
            pl = m.plan_caption(text, self.cfg)
            lh = m.line_height(pl["font"], pl["size"])
            self.assertLessEqual(lh * len(pl["lines"]), self.cfg["title_box_height"], text[:20])
            for line in pl["lines"]:
                w = m.line_width(line, pl["rtl"], pl["size"], pl["font"], pl["bitmaps"]) + 2 * m.pad_x(pl["size"])
                self.assertLessEqual(w, self.cfg["box_width"] + 1, text[:20])
            h, img = self.draw(text)
            self.assertEqual((img.width, h), (1080, lh * len(pl["lines"])))

    def test_lines_are_balanced(self):
        pl = m.plan_caption("aa bb cc dd ee ff gg hh", self.cfg)
        self.assertEqual(pl["lines"], ["aa bb cc dd", "ee ff gg hh"])

    def test_max_words_option(self):
        pl = m.plan_caption("one two three four five six", {**self.cfg, "caption_max_words": 4})
        self.assertEqual(" ".join(pl["lines"]), "one two three four\u2026")

    def test_punctuation_never_orphaned(self):
        pl = m.plan_caption("D\u00e9couvrez la nouvelle chanson \u00ab \u00c9t\u00e9 \u00bb d\u00e9j\u00e0 disponible partout", self.cfg)
        self.assertEqual(len(pl["lines"]), 2)
        self.assertFalse(pl["lines"][0].endswith("\u00ab")); self.assertFalse(pl["lines"][1].startswith("\u00bb"))
        self.assertEqual(m.glue_punctuation("a ! b ( c".split()), ["a !", "b", "( c"])

    def test_boxes_hug_each_line_and_are_opaque_yellow(self):
        text = "Brand new track out now on all platforms today"                         # 9 words -> two lines
        h, img = self.draw(text)
        pl = m.plan_caption(text, self.cfg)
        self.assertEqual(len(pl["lines"]), 2)
        line_h = h // 2
        px = img.load()
        widths = []
        for i, line in enumerate(pl["lines"]):
            row = i * line_h + line_h // 2
            left, right = self.row_box(img, row)
            expect = m.line_width(line, pl["rtl"], pl["size"], pl["font"], pl["bitmaps"]) + 2 * m.pad_x(pl["size"])
            self.assertAlmostEqual(right - left + 1, expect, delta=3)              # no extra yellow
            self.assertTrue(self.yellow(px[left + 2, row]))
            self.assertEqual(px[max(left - 3, 0), row][3], 0)                     # nothing outside the box
            widths.append(right - left)
        self.assertNotEqual(widths[0], widths[1])
        self.assertEqual(px[0, 0][3], 0); self.assertEqual(px[1079, h - 1][3], 0)
        ink = sum(1 for p in self.pixels(img) if p[3] > 200 and p[0] < 60 and p[1] < 60 and p[2] < 60)
        self.assertGreater(ink, 300)

    def test_emoji_rendered_in_colour_and_flags_are_real_flags(self):
        pl = m.plan_caption("\U0001F3A7", self.cfg)
        self.assertIsNotNone(pl["bitmaps"][0], "Noto Color Emoji font missing")
        h, img = self.draw("\U0001F3A7")
        self.assertGreater(sum(1 for p in self.pixels(img) if p[3] > 200 and not self.yellow(p, 25)), 300)
        flag = m.emoji_bitmap("\U0001F1F2\U0001F1E6", self.cfg["emoji_font_path"])        # Moroccan flag
        two_letters = m.emoji_bitmap("\U0001F1F2", self.cfg["emoji_font_path"])
        self.assertIsNotNone(flag)
        self.assertGreater(flag.width, 0.8 * flag.height)                             # a flag, not two letters side by side
        self.assertLess(flag.width, 1.6 * two_letters.width)

    def test_text_without_emoji_font_still_works(self):
        h, img = self.draw("Salut \U0001F3B5 \u00e0 tous", emoji_font_path="/nonexistent.ttf")
        self.assertGreater(h, 0)

    def test_pillow_uses_basic_layout_so_arabic_is_not_reversed_twice(self):
        from PIL import ImageFont
        seen = {}
        real = ImageFont.truetype
        def spy(path, *a, **k):
            seen[str(path)] = k.get("layout_engine")
            return real(path, *a, **k)
        with mock.patch.object(ImageFont, "truetype", spy):
            m.plan_caption("\u0645\u0631\u062d\u0628\u0627 \u0628\u0643\u0645", self.cfg)
        self.assertEqual(seen[self.cfg["font_path"]], ImageFont.Layout.BASIC)

    def test_every_default_title_renders(self):
        for t in self.cfg["default_titles"]:
            h, img = self.draw(t)
            self.assertGreater(h, 0, t)

    def test_cleaning_and_emoji_extraction(self):
        text = m.clean_caption("Salut \U0001F600\U0001F3B5 https://a.b/c  \u200f\u0639\u0627\u0644\u0645\n\nfin", 100)
        self.assertEqual(text, "Salut \U0001F600\U0001F3B5 \u0639\u0627\u0644\u0645 fin")
        flat, found = m.extract_emoji("Salut \U0001F600\U0001F3B5 \u0639\u0627\u0644\u0645 \u2764\ufe0f")
        self.assertEqual(found, ["\U0001F600", "\U0001F3B5", "\u2764\ufe0f"])
        self.assertEqual(flat[:6], "Salut "); self.assertNotIn("\ufe0f", flat)
        self.assertTrue(m.is_rtl("\u0645\u0631\u062d\u0628\u0627 hello")); self.assertFalse(m.is_rtl("Hello \u0645\u0631\u062d\u0628\u0627 world"))


class TestAssets(Base):
    def fill(self, kind, names):
        d = pathlib.Path(self.cfg["assets_dir"]) / kind
        d.mkdir(parents=True, exist_ok=True)
        for n in names:
            (d / n).write_bytes(b"x")

    def test_listing_sorted_and_ignores_junk(self):
        self.fill("top", ["top_10.mp4", "top_02.MP4", "top_01.mp4", ".hidden.mp4", "notes.txt", "x.mp3", ".gitkeep"])
        self.assertEqual([f.name for f in m.list_assets(self.cfg, "top")], ["top_01.mp4", "top_02.MP4", "top_10.mp4"])
        self.assertEqual(m.list_assets(self.cfg, "music"), [])                    # missing folder is fine

    def test_every_file_is_used_once_before_any_repeats(self):
        names = [f"top_{i:02d}.mp4" for i in range(1, 11)]
        state, rng = {}, random.Random(7)
        picks = [m.pick_from_bag(state, "top", names, rng) for _ in range(50)]
        for cycle in range(5):
            self.assertEqual(sorted(picks[cycle * 10:(cycle + 1) * 10]), names)            # full cycle, no repeats
        self.assertTrue(all(a != b for a, b in zip(picks, picks[1:])))                     # never twice in a row
        self.assertNotEqual(picks[:10], picks[10:20])                                      # order is random

    def test_bag_survives_in_state_and_removed_files_are_forgotten(self):
        state, rng = {}, random.Random(3)
        first = m.pick_from_bag(state, "music", ["a", "b", "c", "d"], rng)
        reloaded = json.loads(json.dumps(state))                                           # state file round trip
        rest = {m.pick_from_bag(reloaded, "music", ["a", "b", "d"], rng) for _ in range(3)}
        self.assertNotIn("c", rest)
        self.assertEqual(m.pick_from_bag({}, "x", ["only"], rng), "only")

    def test_choose_picks_and_resolve(self):
        self.fill("top", ["top_01.mp4"]); self.fill("outro", ["outro_01.mp4"]); self.fill("music", ["m1.mp3", "m2.mp3"])
        self.fill("cover", ["zzz.png", "cover.jpg"])
        state = {}
        p = m.choose_picks(state, self.cfg, has_text=True, rng=random.Random(1))
        self.assertEqual((p["top"], p["outro"], p["title"]), ("top_01.mp4", "outro_01.mp4", None))
        self.assertIn(p["music"], ("m1.mp3", "m2.mp3")); self.assertTrue(0 <= p["music_frac"] < 1)
        a = m.resolve_assets(self.cfg, p)
        self.assertEqual(a["cover"].name, "cover.jpg")                                    # the file called "cover" wins
        self.assertEqual(a["music_frac"], p["music_frac"])
        no_title = m.choose_picks(state, self.cfg, has_text=False, rng=random.Random(2))
        self.assertIn(no_title["title"], self.cfg["default_titles"])
        fixed = m.choose_picks({}, {**self.cfg, "music_random_start": False}, True, random.Random(1))
        self.assertEqual(fixed["music_frac"], 0.0)

    def test_nothing_in_assets_is_fine_and_a_missing_file_is_skipped(self):
        p = m.choose_picks({}, self.cfg, True, random.Random(1))
        self.assertEqual((p["top"], p["outro"], p["music"]), (None, None, None))
        a = m.resolve_assets(self.cfg, {"top": "gone.mp4", "music_frac": 0.5})
        self.assertEqual((a["top"], a["cover"]), (None, None))

    def test_warning_for_each_empty_folder(self):
        with self.assertLogs("fbbot", "WARNING") as cm:
            m.warn_missing_assets(self.cfg)
        self.assertEqual(len(cm.output), 4)


class TestLayout(Base):
    def test_stack_geometry(self):
        g = m.layout(120, self.cfg)                                                       # no clip: the whole area
        b = self.cfg["frame_px"]
        self.assertEqual(g["ow"], self.cfg["box_width"] // 2 * 2)
        self.assertLess(g["top_y"] + g["top_oh"], g["title_y"]); self.assertLess(g["title_y"] + g["title_h"], g["main_y"])
        self.assertLessEqual(g["main_y"] + g["main_o"], 1920 - 100)
        self.assertEqual((g["top_iw"], g["top_ih"], g["main_i"]), (g["ow"] - 2 * b, g["top_oh"] - 2 * b, g["main_o"] - 2 * b))
        self.assertEqual(g["main_o"], self.cfg["main_box_size"])                         # the main video box is a square
        self.assertGreaterEqual(g["cap_y"], g["title_y"]); self.assertLessEqual(g["cap_y"] + 120, g["title_y"] + g["title_h"])
        for k in ("x", "top_x", "top_y", "main_x", "main_y", "ow", "top_ow", "top_oh", "cap_y", "title_y"):
            self.assertEqual(g[k] % 2, 0, k)
        self.assertLessEqual(abs(g["x"] * 2 + g["ow"] - 1080), 2)

    def test_top_clip_is_as_large_as_possible_but_never_cropped_or_stretched(self):
        cfg, b = self.cfg, self.cfg["frame_px"]
        area_w, area_h = cfg["box_width"] - 2 * b, cfg["top_box_height"] - 2 * b
        for w, h in ((640, 360), (1920, 1080), (270, 480), (1080, 1080), (1900, 300), (320, 180), (100, 100), (400, 300)):
            g = m.layout(100, cfg, top_size=(w, h))
            self.assertLessEqual(g["top_iw"], area_w, (w, h)); self.assertLessEqual(g["top_ih"], area_h, (w, h))   # fits its area
            self.assertAlmostEqual(g["top_iw"] / g["top_ih"], w / h, delta=0.03 * w / h + 0.03)                    # same shape
            self.assertTrue(g["top_iw"] >= area_w - 2 or g["top_ih"] >= area_h - 2, (w, h))                       # as large as it can be
            self.assertEqual(g["top_y"] + g["top_oh"], g["title_y"] - cfg["box_gap"])                              # right above the title
            self.assertLessEqual(abs(g["top_x"] * 2 + g["top_ow"] - 1080), 2)
            self.assertGreaterEqual(g["top_y"], 20)                                                                # inside the screen
        wide = m.layout(100, cfg, top_size=(1280, 720))
        self.assertEqual(wide["top_ow"], wide["ow"])                       # a 16:9 clip reaches the full width of the main video
        self.assertEqual(wide["top_x"], wide["x"])
        a_, c_ = m.layout(100, cfg, (640, 360)), m.layout(100, cfg, (270, 480))
        self.assertEqual((a_["title_y"], a_["main_y"]), (c_["title_y"], c_["main_y"]))                           # nothing else moves

    def test_without_upscale_a_small_clip_keeps_its_own_size(self):
        cfg = {**self.cfg, "top_upscale": False}
        g = m.layout(100, cfg, (320, 180))
        self.assertEqual((g["top_iw"], g["top_ih"]), (320, 180))
        g = m.layout(100, cfg, (1920, 1080))                               # a big one is still shrunk to fit
        self.assertLessEqual(g["top_iw"], cfg["box_width"] - 2 * cfg["frame_px"])

    def test_default_config_matches_the_wireframe_proportions(self):
        g = m.layout(100, m.get_cfg())
        self.assertTrue(20 <= g["top_y"] <= 450)
        self.assertGreater(g["main_y"] + g["main_o"], 1650)
        self.assertLess(g["top_oh"], g["main_o"])


class TestGreenApi(Base):
    """Real send_video / send_text / api_call; only requests.post is faked."""
    def setUp(self):
        super().setUp()
        env = {"GREEN_API_URL": "https://api.x", "GREEN_API_MEDIA_URL": "https://media.x", "GREEN_API_ID_INSTANCE": "7103",
               "GREEN_API_TOKEN": "tok123456", "WHATSAPP_PHONE": "212612345678"}
        p = mock.patch.dict(os.environ, env); p.start(); self.addCleanup(p.stop)
        s = mock.patch.object(m.time, "sleep", lambda x: None); s.start(); self.addCleanup(s.stop)
        self.f = self.tmp / "v.mp4"; self.f.write_bytes(b"0" * 1000)
        self.calls, self.script = [], []

    def post(self, *outcomes):
        self.script = list(outcomes)
        def fake(url, **kw):
            self.calls.append((url, kw))
            o = self.script.pop(0)
            if isinstance(o, Exception):
                raise o
            return o
        return mock.patch.object(m.requests, "post", fake)

    OK = staticmethod(lambda: FakeResp(200, {"idMessage": "ID1"}))

    def test_the_video_is_sent_alone_without_the_facebook_link(self):
        with self.post(self.OK()):
            self.assertEqual(m.send_video(self.f, self.cfg, "https://www.facebook.com/reel/1/"), "ID1")
        url, kw = self.calls[0]
        self.assertEqual(url, "https://media.x/waInstance7103/sendFileByUpload/tok123456")
        self.assertEqual(kw["data"], {"chatId": "212612345678@c.us"})                  # no caption at all
        self.assertNotIn("facebook", json.dumps(kw["data"]))

    def test_caption_and_link_only_when_configured(self):
        with self.post(self.OK(), self.OK()):
            m.send_video(self.f, {**self.cfg, "send_source_link": True}, "https://fb/1")
            m.send_video(self.f, {**self.cfg, "send_source_link": True, "video_caption_prefix": "P"}, "https://fb/1")
        self.assertEqual(self.calls[0][1]["data"]["caption"], "https://fb/1")
        self.assertEqual(self.calls[1][1]["data"]["caption"], "P https://fb/1")

    def test_text_message_is_exactly_the_title(self):
        with self.post(self.OK()):
            m.send_text("Bonjour", self.cfg)
        url, kw = self.calls[0]
        self.assertEqual(url, "https://api.x/waInstance7103/sendMessage/tok123456")
        self.assertEqual(kw["json"], {"chatId": "212612345678@c.us", "message": "Bonjour"})

    def test_long_timeouts_for_slow_uploads(self):
        self.assertGreaterEqual(m.DEFAULTS["api_connect_timeout"], 60); self.assertGreaterEqual(m.DEFAULTS["api_timeout"], 900)
        with self.post(self.OK(), self.OK()):
            m.send_video(self.f, self.cfg, ""); m.send_text("x", self.cfg)
        for _, kw in self.calls:
            self.assertEqual(kw["timeout"], (60, 900))

    def test_timeouts_never_exceed_the_remaining_run_time(self):
        m.DEADLINE = time.time() + 200
        with self.post(self.OK()):
            m.send_text("x", self.cfg)
        self.assertLessEqual(self.calls[0][1]["timeout"][1], 200)
        m.DEADLINE = time.time() + 5
        with self.post(self.OK()), self.assertRaises(m.TimeBudgetExceeded):             # refuses to START a send it cannot finish
            m.send_text("x", self.cfg)
        self.assertEqual(self.calls, self.calls[:1])

    def test_connection_failures_are_retried_automatically(self):
        with self.post(m.requests.ConnectTimeout(), m.requests.ConnectTimeout(), self.OK()):
            self.assertEqual(m.send_text("x", self.cfg), "ID1")
        self.assertEqual(len(self.calls), 3)
        self.calls.clear()
        with self.post(*[m.requests.ConnectTimeout()] * 3), self.assertRaises(m.SendError) as cm:
            m.send_text("x", self.cfg)
        self.assertTrue(cm.exception.definite); self.assertEqual(len(self.calls), 3)      # never connected: safe to retry later
        self.calls.clear()
        with self.post(m.requests.ConnectTimeout()), self.assertRaises(m.SendError):
            m.send_text("x", {**self.cfg, "api_connect_retries": 1})
        self.assertEqual(len(self.calls), 1)

    def test_failure_message_says_what_happened_without_leaking_secrets(self):
        err = m.requests.ConnectionError("('Connection aborted.', BrokenPipeError(32, 'Broken pipe')) "
                                         "/waInstance7103/sendFileByUpload/tok123456")
        with self.post(err), self.assertRaises(m.SendError) as cm:
            m.send_video(self.f, self.cfg, "")
        msg = str(cm.exception)
        for needle in ("ConnectionError", "BrokenPipeError", "MB", " s "):
            self.assertIn(needle, msg)
        self.assertNotIn("tok123456", msg); self.assertNotIn("7103/sendFile", msg.replace("waInstance7103/sendFileByUpload/***", ""))
        self.assertFalse(cm.exception.definite)

    def test_media_host_warnings(self):
        def warnings(env):
            with mock.patch.dict(os.environ, env), self.assertLogs("fbbot", "WARNING") as cm:
                m.LOG.warning("marker"); m.warn_media_host()
            return [r for r in cm.output if "marker" not in r]
        self.assertEqual(warnings({"GREEN_API_MEDIA_URL": "https://7103.media.greenapi.com", "GREEN_API_URL": "https://7103.api.greenapi.com"}), [])
        self.assertEqual(len(warnings({"GREEN_API_MEDIA_URL": ""})), 1)
        self.assertEqual(len(warnings({"GREEN_API_MEDIA_URL": "https://api.x", "GREEN_API_URL": "https://api.x"})), 1)
        self.assertEqual(len(warnings({"GREEN_API_MEDIA_URL": "https://7103.api.greenapi.com", "GREEN_API_URL": "https://other.x"})), 1)

    def test_what_may_have_been_delivered_is_marked_unknown(self):
        cases = ((m.requests.ReadTimeout(), False), (m.requests.ConnectionError(), False), (FakeResp(500, None, "boom"), False),
                 (FakeResp(400, None, "bad"), True), (FakeResp(200, {"nope": 1}), False))
        for outcome, definite in cases:
            with self.post(outcome), self.assertRaises(m.SendError) as cm:
                m.send_text("x", self.cfg)
            self.assertEqual(cm.exception.definite, definite, repr(outcome))
            self.assertEqual(len(self.calls), 1); self.calls.clear()


# ---------------------------------------------------------------- real ffmpeg: the whole design
ORANGE, TEAL, MAIN_BLUE, YELLOW = (255, 128, 0), (0, 192, 128), (48, 96, 192), (255, 212, 0)


def run_ff(*args):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *map(str, args)], check=True)


def near(p, rgb, tol=22):
    return all(abs(a - b) <= tol for a, b in zip(p[:3], rgb))


class DesignBase(Base):
    def setUp(self):
        super().setUp()
        self.cfg.update(x264_preset="ultrafast", x264_preset_long="ultrafast")
        for kind in ("top", "outro", "music", "cover"):
            (pathlib.Path(self.cfg["assets_dir"]) / kind).mkdir(parents=True, exist_ok=True)
        self._raw = {}

    # ---- builders
    def clip(self, path, size="320x180", secs=2.0, color=None, tone=None, volume=1.0, halves=None, edges=False):
        if edges:                                     # magenta picture, 12 px edges: red top, green bottom, white left, black right
            e = "t=fill"
            vin = ["-f", "lavfi", "-i", f"color=c=magenta:s={size}:r=30:d={secs},"
                   f"drawbox=x=0:y=0:w=iw:h=12:color=red:{e},drawbox=x=0:y=ih-12:w=iw:h=12:color=lime:{e},"
                   f"drawbox=x=0:y=0:w=12:h=ih:color=white:{e},drawbox=x=iw-12:y=0:w=12:h=ih:color=black:{e}"]
        elif halves:                                    # two colours, half of the time each (loop / cut tests)
            c1, c2 = halves
            src = (f"color=c={c1}:s={size}:r=30:d={secs / 2}[a];color=c={c2}:s={size}:r=30:d={secs / 2}[b];"
                   "[a][b]concat=n=2:v=1:a=0")
            vin = ["-f", "lavfi", "-i", src]
        else:
            vin = ["-f", "lavfi", "-i", f"color=c={color or 'gray'}:s={size}:r=30:d={secs}"]
        ain = ["-f", "lavfi", "-i", f"sine=frequency={tone}:duration={secs}"] if tone else []
        af = ["-af", f"volume={volume}", "-c:a", "aac", "-b:a", "192k"] if tone else []
        run_ff(*vin, *ain, "-t", secs, "-c:v", "libx264", "-pix_fmt", "yuv420p", *af, path)
        return pathlib.Path(path)

    def tones(self, path, freqs, each=1.0, volume=1.0):
        """Audio file: one tone after the other (to see WHERE in the file the music starts)."""
        ins, labels = [], ""
        for i, f in enumerate(freqs):
            ins += ["-f", "lavfi", "-i", f"sine=frequency={f}:duration={each}"]
            labels += f"[{i}]"
        run_ff(*ins, "-filter_complex", f"{labels}concat=n={len(freqs)}:v=0:a=1,volume={volume}", "-c:a", "libmp3lame",
               "-b:a", "256k", path)
        return pathlib.Path(path)

    def cover_png(self, color=ORANGE):
        from PIL import Image
        p = pathlib.Path(self.cfg["assets_dir"]) / "cover" / "cover.png"
        Image.new("RGB", (1080, 1920), color).save(p)
        return p

    def assets(self, **kw):
        a = {"top": None, "outro": None, "music": None, "cover": None, "music_frac": 0.0}
        a.update(kw)
        return a

    def render(self, src, text="Bonjour tout le monde", name="out.mp4", cfg=None, **assets):
        return m.render(pathlib.Path(src), text, self.tmp / name, {**self.cfg, **(cfg or {})}, assets=self.assets(**assets))

    # ---- measuring
    def frame(self, video, t):
        from PIL import Image
        png = self.tmp / f"fr_{abs(hash((str(video), t)))}.png"
        run_ff("-ss", t, "-i", video, "-map", "0:v:0", "-frames:v", 1, png)
        return Image.open(png).convert("RGB")

    def pcm(self, path):
        key = str(path)
        if key not in self._raw:
            ch = int(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=channels",
                                     "-of", "csv=p=0", key], capture_output=True, text=True, check=True).stdout.strip())
            af = "pan=mono|c0=0.5*c0+0.5*c1" if ch == 2 else "anull"                      # per-ear level, no hidden -3 dB
            raw = subprocess.run(["ffmpeg", "-v", "error", "-i", key, "-vn", "-af", af, "-ar", "48000", "-f", "s16le", "-"],
                                 capture_output=True, check=True).stdout
            a = array.array("h"); a.frombytes(raw)
            self._raw[key] = a
        return self._raw[key]

    def amp(self, path, freq, t0, dur=0.2):
        sr, a = 48000, self.pcm(path)
        seg = a[int(t0 * sr): int((t0 + dur) * sr)]
        n, w, re_, im = len(seg), 2 * math.pi * freq / sr, 0.0, 0.0
        for i, x in enumerate(seg):
            c = x / 32768 * (0.5 - 0.5 * math.cos(2 * math.pi * i / n))
            re_ += c * math.cos(w * i); im -= c * math.sin(w * i)
        return 2 * math.hypot(re_, im) / (0.5 * n)

    def dominant(self, path, t0, freqs):
        return max(freqs, key=lambda f: self.amp(path, f, t0))

    def info(self, path):
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                              "format=duration:stream=codec_type,width,height:stream_disposition=attached_pic",
                              "-of", "json", str(path)], capture_output=True, text=True, check=True).stdout
        d = json.loads(out)
        return float(d["format"]["duration"]), d["streams"]


class TestDesign(DesignBase):
    """The picture: [your clip] / [title] / [main video in a square] on a blurred background, outro, cover."""
    def setUp(self):
        super().setUp()
        self.main = self.clip(self.tmp / "main.mp4", size="540x540", secs=3, color="0x3060C0", tone=440)
        self.top = self.clip(self.tmp / "top.mp4", size="640x360", secs=1, halves=("red", "magenta"), tone=660)
        self.outro = self.clip(self.tmp / "outro.mp4", size="270x480", secs=1.5, color="0x00C080", tone=880)
        self.text = "صابيري عرض على أمين مول طون يفطرو بأشهر أكلة كاينة فمدينة مراكش 🇲🇦😅"
        self.cap_h = m.make_caption(self.text, self.tmp / "c.png", self.cfg)
        self.g = m.layout(self.cap_h, self.cfg, top_size=(640, 360))

    def test_full_timeline_and_every_zone(self):
        out = self.render(self.main, self.text, top=self.top, outro=self.outro, cover=self.cover_png())
        dur, streams = self.info(out)
        g, b = self.g, self.cfg["frame_px"]
        self.assertAlmostEqual(dur, 3 + 1.5, delta=0.1)                          # main + outro, nothing sped up
        v = next(s for s in streams if s["codec_type"] == "video" and not s["disposition"]["attached_pic"])
        self.assertEqual((v["width"], v["height"]), (1080, 1920))
        fr = self.frame(out, 0.25).load()
        # frames: yellow frame around your clip and around the main video, which is a square
        self.assertTrue(near(fr[g["top_x"] + g["top_ow"] // 2, g["top_y"] + b // 2], YELLOW), "top frame")
        self.assertTrue(near(fr[g["main_x"] + g["main_o"] // 2, g["main_y"] + b // 2], YELLOW), "main frame, top edge")
        self.assertTrue(near(fr[g["main_x"] + b // 2, g["main_y"] + g["main_o"] // 2], YELLOW), "main frame, left edge")
        self.assertTrue(near(fr[g["main_x"] + g["main_o"] - b // 2 - 1, g["main_y"] + g["main_o"] // 2], YELLOW), "right")
        self.assertTrue(near(fr[g["main_x"] + g["main_o"] // 2, g["main_y"] + g["main_o"] - b // 2 - 1], YELLOW), "bottom")
        # contents
        self.assertTrue(near(fr[g["top_x"] + g["top_ow"] // 2, g["top_y"] + g["top_oh"] // 2], (255, 0, 0)), "your clip (red phase)")
        self.assertTrue(near(fr[g["main_x"] + g["main_o"] // 2, g["main_y"] + g["main_o"] // 2], MAIN_BLUE), "main video")
        self.assertTrue(near(fr[g["main_x"] + b + 4, g["main_y"] + b + 4], MAIN_BLUE), "square: the picture fills the corners")
        # title: yellow boxes sit in the title zone, not above it and not below it
        rows = [y for y in range(1920) if sum(near(fr[x, y], YELLOW, 14) for x in range(0, 1080, 6)) > 8]
        title_rows = [y for y in rows if g["title_y"] - 2 <= y < g["title_y"] + g["title_h"] + 2]
        self.assertGreaterEqual(len(title_rows), self.cap_h - 6)
        self.assertFalse([y for y in rows if g["top_y"] + g["top_oh"] + 2 < y < g["title_y"] - 2])
        # blurred background around the boxes: blue-ish like the main video, never yellow
        for pt in ((20, 20), (1060, 1900), (30, 1000)):
            self.assertTrue(fr[pt][2] > 100 and fr[pt][2] > fr[pt][0] + 40, (pt, fr[pt]))     # bluish blur, never yellow
        # outro: full screen, no design left
        fo = self.frame(out, 3.6).load()
        for pt in ((540, 960), (5, 5), (1070, 1910), (540, g["title_y"] + 30)):
            self.assertTrue(near(fo[pt], TEAL), pt)

    def test_your_clip_is_shown_whole_and_as_large_as_possible(self):
        b = self.cfg["frame_px"]
        cap_h = m.make_caption("Hi", self.tmp / "c2.png", self.cfg)
        for w, h in ((640, 360), (320, 180), (270, 480), (500, 500)):
            top = self.clip(self.tmp / f"e{w}x{h}.mp4", size=f"{w}x{h}", secs=1.5, edges=True)
            out = self.render(self.main, "Hi", name=f"e{w}x{h}_out.mp4", top=top)
            g = m.layout(cap_h, self.cfg, top_size=(w, h))
            fr = self.frame(out, 0.25).load()
            cx, cy = g["top_x"] + g["top_ow"] // 2, g["top_y"] + g["top_oh"] // 2
            ix0, iy0 = g["top_x"] + b, g["top_y"] + b
            self.assertTrue(near(fr[cx, iy0 + 3], (255, 0, 0)), f"{w}x{h}: top edge of the clip is visible (not cropped)")
            self.assertTrue(near(fr[cx, iy0 + g["top_ih"] - 4], (0, 255, 0)), f"{w}x{h}: bottom edge visible")
            self.assertTrue(near(fr[ix0 + 3, cy], (255, 255, 255)), f"{w}x{h}: left edge visible")
            self.assertTrue(near(fr[ix0 + g["top_iw"] - 4, cy], (0, 0, 0), 30), f"{w}x{h}: right edge visible")
            self.assertTrue(near(fr[cx, cy], (255, 0, 255)))
            # the yellow frame hugs the clip: right at its border, and nothing yellow just outside
            self.assertTrue(near(fr[g["top_x"] + b // 2, cy], YELLOW), "frame, left")
            self.assertTrue(near(fr[g["top_x"] + g["top_ow"] - b // 2 - 1, cy], YELLOW), "frame, right")
            self.assertTrue(near(fr[cx, g["top_y"] + b // 2], YELLOW), "frame, top")
            self.assertTrue(near(fr[cx, g["top_y"] + g["top_oh"] - b // 2 - 1], YELLOW), "frame, bottom")
            self.assertFalse(near(fr[cx, g["top_y"] - 8], YELLOW, 40), "no yellow above the frame")
            if g["top_x"] > 20:
                self.assertFalse(near(fr[g["top_x"] - 8, cy], YELLOW, 40), "no yellow beside the frame")
        # a 16:9 clip is as wide as the main video's frame, whatever its own size is
        g = m.layout(cap_h, self.cfg, top_size=(320, 180))
        self.assertEqual((g["top_ow"], g["top_x"]), (g["ow"], g["x"]))
        # ... and with top_upscale off a small clip keeps its own size
        small = m.layout(cap_h, {**self.cfg, "top_upscale": False}, top_size=(320, 180))
        self.assertEqual((small["top_iw"], small["top_ih"]), (320, 180))

    def test_your_clip_loops_when_shorter_and_is_cut_when_longer(self):
        out = self.render(self.main, "Hi", top=self.top)                         # 1 s clip over a 3 s video
        g = self.g
        pt = (g["top_x"] + g["top_ow"] // 2, g["top_y"] + g["top_oh"] // 2)
        for t, color in ((0.25, (255, 0, 0)), (0.75, (255, 0, 255)), (1.25, (255, 0, 0)), (1.75, (255, 0, 255)),
                         (2.25, (255, 0, 0)), (2.75, (255, 0, 255))):
            self.assertTrue(near(self.frame(out, t).load()[pt], color), t)
        long_top = self.clip(self.tmp / "long.mp4", size="640x360", secs=10, halves=("red", "magenta"), tone=660)
        out2 = self.render(self.main, "Hi", name="o2.mp4", top=long_top)
        self.assertAlmostEqual(self.info(out2)[0], 3.0, delta=0.1)               # cut at the end of the main video
        self.assertTrue(near(self.frame(out2, 2.5).load()[pt], (255, 0, 0)))     # still the first (red) half of the 10 s clip

    def test_main_video_is_a_square_cover_for_squarish_and_fit_for_other_shapes(self):
        g, b = self.g, self.cfg["frame_px"]
        wide = self.clip(self.tmp / "wide.mp4", size="640x360", secs=1.5, color="0x3060C0")
        tall = self.clip(self.tmp / "tall.mp4", size="270x480", secs=1.5, color="0x3060C0")
        near_sq = self.clip(self.tmp / "nsq.mp4", size="600x640", secs=1.5, color="0x3060C0")
        self.assertEqual(m.make_plan(wide, 0, None, self.cfg, self.assets())["mode"], "fit")
        self.assertEqual(m.make_plan(tall, 0, None, self.cfg, self.assets())["mode"], "fit")
        self.assertEqual(m.make_plan(near_sq, 0, None, self.cfg, self.assets())["mode"], "cover")
        self.assertEqual(m.make_plan(self.main, 0, None, self.cfg, self.assets())["mode"], "cover")
        corner = (g["main_x"] + b + 4, g["main_y"] + b + 4)
        fr = self.frame(self.render(wide, "Hi", name="w.mp4"), 0.5).load()
        self.assertTrue(near(fr[corner], (0, 0, 0), 12), "whole picture is shown: black bars inside the square")
        self.assertTrue(near(fr[g["main_x"] + g["main_o"] // 2, g["main_y"] + g["main_o"] // 2], MAIN_BLUE))
        fr = self.frame(self.render(near_sq, "Hi", name="n.mp4"), 0.5).load()
        self.assertTrue(near(fr[corner], MAIN_BLUE), "nearly square: it fills the square (tiny crop)")

    def test_black_bars_baked_into_the_file_are_removed(self):
        run_ff("-f", "lavfi", "-i", "color=c=0xC04030:s=360x360:r=30:d=6", "-vf", "pad=360:640:0:140:black", "-t", 6,
               "-c:v", "libx264", "-pix_fmt", "yuv420p", self.tmp / "bars.mp4")
        bars = self.tmp / "bars.mp4"
        crop = m.detect_black_bars(bars, 6.0, 360, 640)
        self.assertEqual(crop[:2], (360, 360)); self.assertAlmostEqual(crop[3], 140, delta=4)
        plan = m.make_plan(bars, 0, None, self.cfg, self.assets())
        self.assertEqual((plan["mode"], plan["crop"][:2]), ("cover", (360, 360)))
        corner = (self.g["main_x"] + self.cfg["frame_px"] + 4, self.g["main_y"] + self.cfg["frame_px"] + 4)
        with_det = self.frame(self.render(bars, "Hi", name="a.mp4"), 0.5).load()[corner]
        without = self.frame(self.render(bars, "Hi", name="b.mp4", cfg={"detect_black_bars": False}), 0.5).load()[corner]
        self.assertTrue(near(with_det, (192, 64, 48)), with_det)
        self.assertTrue(near(without, (0, 0, 0), 12), without)

    def test_normal_dark_and_partly_dark_videos_are_never_cropped(self):
        self.assertIsNone(m.detect_black_bars(self.main, 3.0, 540, 540))
        run_ff("-f", "lavfi", "-i", "color=c=black:s=320x180:r=30:d=6", "-t", 6, "-c:v", "libx264", self.tmp / "dark.mp4")
        self.assertIsNone(m.detect_black_bars(self.tmp / "dark.mp4", 6.0, 320, 180))
        # 3 s of black, then picture with bars: the first sample sees nothing -> no crop at all
        run_ff("-f", "lavfi", "-i", "color=c=black:s=320x320:r=30:d=3[a];color=c=gray:s=320x180:r=30:d=3,"
               "pad=320:320:0:70:black[b];[a][b]concat=n=2:v=1:a=0", "-c:v", "libx264", self.tmp / "mixed.mp4")
        self.assertIsNone(m.detect_black_bars(self.tmp / "mixed.mp4", 6.0, 320, 320))
        # the bars change in the middle of the video (16:9 content, then 4:3 content): samples disagree -> no crop
        run_ff("-f", "lavfi", "-i", "color=c=gray:s=320x180:r=30:d=3,pad=320:320:0:70:black[a];"
               "color=c=gray:s=320x240:r=30:d=3,pad=320:320:0:40:black[b];[a][b]concat=n=2:v=1:a=0",
               "-c:v", "libx264", self.tmp / "changing.mp4")
        self.assertIsNone(m.detect_black_bars(self.tmp / "changing.mp4", 6.0, 320, 320))

    def test_cover_image_is_the_first_frames_and_embedded_as_cover_art(self):
        cover = self.cover_png()
        out = self.render(self.main, "Hi", cover=cover)
        for t in (0.0, 0.02):                                                             # frame 0 and frame 1
            self.assertTrue(near(self.frame(out, t).load()[(540, 960)], ORANGE), t)
            self.assertTrue(near(self.frame(out, t).load()[(3, 3)], ORANGE), t)
        self.assertFalse(near(self.frame(out, 0.05).load()[(3, 3)], ORANGE, 40))          # 0.07 s = 2 frames at 30 fps
        _, streams = self.info(out)
        pics = [s for s in streams if s["codec_type"] == "video" and s["disposition"]["attached_pic"]]
        self.assertEqual(len(pics), 1)                                                    # cover art tag inside the mp4
        out2 = self.render(self.main, "Hi", name="o2.mp4", cover=cover, cfg={"cover_seconds": 0.2, "embed_cover_tag": False})
        self.assertTrue(near(self.frame(out2, 0.15).load()[(540, 960)], ORANGE))          # 6 frames (0.2 s)
        self.assertFalse(near(self.frame(out2, 0.25).load()[(3, 3)], ORANGE, 40))
        self.assertFalse([s for s in self.info(out2)[1] if s["disposition"]["attached_pic"]])
        out3 = self.render(self.main, "Hi", name="o3.mp4", cover=cover, cfg={"cover_seconds": 0})
        self.assertFalse(near(self.frame(out3, 0.0).load()[(3, 3)], ORANGE, 40))          # 0 = no cover frames

    def test_no_assets_at_all_still_renders_and_keeps_the_main_sound(self):
        out = self.render(self.main, "")
        dur, streams = self.info(out)
        self.assertAlmostEqual(dur, 3.0, delta=0.1)
        self.assertEqual([s["codec_type"] for s in streams], ["video", "audio"])
        silent = self.clip(self.tmp / "silent.mp4", size="540x540", secs=1.5, color="gray")
        out2 = self.render(silent, "Hi", name="s.mp4")
        self.assertEqual([s["codec_type"] for s in self.info(out2)[1]], ["video"])        # no audio anywhere -> none


class TestAudio(DesignBase):
    """Every source keeps its ORIGINAL level; music starts at a random point, loops and is cut."""
    def setUp(self):
        super().setUp()
        self.vol = 2.0                                                                    # sine is 0.125 -> 0.25 peak
        self.main = self.clip(self.tmp / "main.mp4", size="540x540", secs=3, color="gray", tone=440, volume=self.vol)
        self.top = self.clip(self.tmp / "top.mp4", size="320x180", secs=1, color="red", tone=660, volume=self.vol)
        self.outro = self.clip(self.tmp / "outro.mp4", size="270x480", secs=1.5, color="blue", tone=880, volume=self.vol)
        self.music = self.tones(self.tmp / "music.mp3", [1000], each=5, volume=self.vol)

    def test_no_source_is_made_quieter_or_louder(self):
        out = self.render(self.main, "Hi", top=self.top, outro=self.outro, music=self.music, music_frac=0.2)
        for freq, src, t_src, t_out in ((440, self.main, 0.5, 0.5), (660, self.top, 0.2, 0.5), (1000, self.music, 0.5, 0.5),
                                        (880, self.outro, 0.3, 3.4), (1000, self.music, 0.5, 3.6)):
            ratio = self.amp(out, freq, t_out) / self.amp(src, freq, t_src)
            self.assertAlmostEqual(ratio, 1.0, delta=0.06, msg=f"{freq} Hz ratio {ratio:.3f}")
        self.assertLess(self.amp(out, 440, 3.6), 0.01)                        # the main video's sound ended with it
        self.assertLess(self.amp(out, 660, 3.6), 0.01)                        # ...and so did your clip's sound
        self.assertLess(self.amp(out, 880, 1.0), 0.01)                        # the outro sound only plays in the outro

    def test_mono_sources_are_not_made_quieter_by_the_stereo_conversion(self):
        run_ff("-f", "lavfi", "-i", "color=c=gray:s=540x540:r=30:d=2", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
               "-af", f"volume={self.vol},pan=stereo|c0=c0|c1=c0", "-t", 2, "-c:v", "libx264", "-c:a", "aac", self.tmp / "st.mp4")
        mono = self.main                                                              # mono, 440 Hz
        stereo = self.tmp / "st.mp4"
        self.assertEqual(m.probe_info(mono)["channels"], 1); self.assertEqual(m.probe_info(stereo)["channels"], 2)
        a = self.render(mono, "Hi", name="a.mp4"); b = self.render(stereo, "Hi", name="b.mp4")
        self.assertAlmostEqual(self.amp(a, 440, 0.5) / self.amp(mono, 440, 0.5), 1.0, delta=0.05)
        self.assertAlmostEqual(self.amp(b, 440, 0.5) / self.amp(stereo, 440, 0.5), 1.0, delta=0.05)

    def test_music_volume_knob_still_works(self):
        loud = self.render(self.main, "Hi", music=self.music)
        half = self.render(self.main, "Hi", name="h.mp4", music=self.music, cfg={"music_volume": 0.5})
        self.assertAlmostEqual(self.amp(half, 1000, 0.5) / self.amp(loud, 1000, 0.5), 0.5, delta=0.04)
        self.assertAlmostEqual(self.amp(half, 440, 0.5) / self.amp(loud, 440, 0.5), 1.0, delta=0.04)

    def test_only_a_peak_limiter_protects_against_clipping(self):
        big = self.vol * 3
        main = self.clip(self.tmp / "bm.mp4", size="540x540", secs=2, color="gray", tone=440, volume=big)
        top = self.clip(self.tmp / "bt.mp4", size="320x180", secs=2, color="red", tone=660, volume=big)
        music = self.tones(self.tmp / "bmusic.mp3", [1000], each=3, volume=big)
        out = self.render(main, "Hi", top=top, music=music)
        peak = max(abs(x) for x in self.pcm(out)) / 32768
        self.assertLess(peak, 1.0); self.assertGreater(peak, 0.8)             # ~1.9 summed peaks limited, not wrapped
        self.assertGreater(self.amp(out, 440, 0.5), 0.12)                     # still clearly audible

    def test_music_starts_at_a_random_point_loops_and_is_cut(self):
        music = self.tones(self.tmp / "seq.mp3", [300, 500, 700, 900], each=1.0, volume=self.vol)
        freqs = [300, 500, 700, 900]
        a = self.render(self.main, "Hi", name="a.mp4", outro=self.outro, music=music, music_frac=0.25)   # starts at 1.0 s
        self.assertEqual([self.dominant(a, t, freqs) for t in (0.3, 1.3, 2.3, 3.3, 4.2)], [500, 700, 900, 300, 500])
        b = self.render(self.main, "Hi", name="b.mp4", outro=self.outro, music=music, music_frac=0.5)    # starts at 2.0 s
        self.assertEqual([self.dominant(b, t, freqs) for t in (0.3, 1.3, 2.3, 3.3)], [700, 900, 300, 500])
        z = self.render(self.main, "Hi", name="z.mp4", music=music, music_frac=0.0)
        self.assertEqual(self.dominant(z, 0.3, freqs), 300)                                 # frac 0 = from the beginning
        self.assertAlmostEqual(self.info(a)[0], 4.5, delta=0.1)                              # shorter music loops to the end
        self.assertAlmostEqual(self.info(z)[0], 3.0, delta=0.1)                              # longer music (4 s) is cut at 3 s
        dur = m.probe_info(music)["duration"]
        start = m.make_plan(self.main, 0, None, self.cfg, self.assets(music=music, music_frac=0.5325))["music"]["start"]
        self.assertEqual(start, round(0.5325 * dur, 2))                                      # a point like 2.13 s, not whole seconds
        self.assertNotEqual(start, round(start))

    def test_music_keeps_playing_through_the_outro(self):
        out = self.render(self.main, "Hi", outro=self.outro, music=self.music, music_frac=0.1)
        self.assertGreater(self.amp(out, 1000, 4.2), 0.9 * self.amp(self.music, 1000, 0.5))


class TestRenderLadder(DesignBase):
    def setUp(self):
        super().setUp()
        self.noisy = self.tmp / "noisy.mp4"
        run_ff("-f", "lavfi", "-i", "testsrc2=size=540x540:rate=30,noise=alls=60:allf=t", "-t", 3, "-c:v", "libx264", self.noisy)

    def test_first_attempt_is_plain_crf_without_bitrate_cap(self):
        calls = []
        real = m.encode
        def spy(*a, **k):
            calls.append((a[3], a[4], a[5], a[6]))
            return real(*a, **k)
        with mock.patch.object(m, "encode", spy):
            self.render(self.main_clip(), "x")
        self.assertEqual(calls, [(self.cfg["crf_start"], 1080, None, "ultrafast")])          # one pass, no cap

    def main_clip(self):
        return self.clip(self.tmp / "m.mp4", size="540x540", secs=2, color="gray", tone=440)

    def test_cap_only_appears_when_file_exceeds_limit_and_the_size_is_respected(self):
        calls = []
        real = m.encode
        def spy(*a, **k):
            calls.append(a[5])
            return real(*a, **k)
        with mock.patch.object(m, "encode", spy):
            o = self.render(self.noisy, "x", cfg={"max_video_mb": 0.4})
        self.assertIsNone(calls[0]); self.assertTrue(len(calls) > 1 and all(calls[1:]))
        self.assertLessEqual(o.stat().st_size, 0.4 * 1e6)

    def test_oversize_is_returned_untouched_when_a_link_will_be_sent(self):
        calls = []
        real = m.encode
        def spy(*a, **k):
            calls.append(a[5])
            return real(*a, **k)
        with mock.patch.object(m, "encode", spy):
            o = m.render(self.noisy, "x", self.tmp / "o.mp4", {**self.cfg, "max_video_mb": 0.4},
                         assets=self.assets(), allow_oversize=True)
        self.assertEqual(calls, [None]); self.assertGreater(o.stat().st_size, 0.4 * 1e6)

    def test_long_videos_use_the_faster_preset_including_the_outro(self):
        outro = self.clip(self.tmp / "outro.mp4", size="270x480", secs=1.5, color="blue")
        seen = []
        real = m.encode
        def spy(*a, **k):
            seen.append(a[6])
            return real(*a, **k)
        main = self.main_clip()
        with mock.patch.object(m, "encode", spy):
            self.render(main, "x", cfg={"long_video_seconds": 100, "x264_preset": "ultrafast", "x264_preset_long": "superfast"})
            self.render(main, "x", name="o2.mp4", cfg={"long_video_seconds": 3, "x264_preset": "ultrafast",
                                                       "x264_preset_long": "superfast"}, outro=outro)   # 2 + 1.5 > 3
        self.assertEqual(seen, ["ultrafast", "superfast"])

    def test_rotation_flag_swaps_size(self):
        self.assertEqual(m.effective_size({"width": 1920, "height": 1080, "side_data_list": [{"rotation": -90}]}), (1080, 1920))
        self.assertEqual(m.effective_size({"width": 1920, "height": 1080, "tags": {"rotate": "90"}}), (1080, 1920))
        self.assertEqual(m.effective_size({"width": 720, "height": 1280}), (720, 1280))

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


# ---------------------------------------------------------------- manual links
class TestManual(Base):
    def setUp(self):
        super().setUp()
        self.sent = {"vid": [], "txt": []}
        self.desc = {"n": 0}
        self._orig_fetch = m.fetch_description
        f = self.tmp / "x.mp4"; f.write_bytes(b"0" * 10)
        self.downloaded = []
        ps = [mock.patch.object(m, "apify_fetch_rows", side_effect=AssertionError("Apify must not be called")),
              mock.patch.object(m, "download", lambda it, fo, c: self.downloaded.append(it["url"]) or f),
              mock.patch.object(m, "probe_duration", lambda s: 20.0),
              mock.patch.object(m, "render", lambda s, t, o, c, **k: f),
              mock.patch.object(m, "checkpoint", lambda c, w: None),
              mock.patch.object(m, "fetch_description", self.fake_description),
              mock.patch.object(m, "send_video", lambda fl, c, link: self.sent["vid"].append(link) or "v"),
              mock.patch.object(m, "send_text", lambda t, c: self.sent["txt"].append(t) or "t")]
        for p in ps:
            p.start(); self.addCleanup(p.stop)

    def fake_description(self, url):
        self.desc["n"] += 1
        return "Texte du post " + url[-4:]

    def test_parsing_links(self):
        raw = "https://www.facebook.com/reel/111111111/  https://fb.watch/abc/,\nhttps://www.facebook.com/reel/111111111/ ; https://x.io/v"
        self.assertEqual(m.parse_manual_urls(raw, 5), ["https://www.facebook.com/reel/111111111/", "https://fb.watch/abc/", "https://x.io/v"])
        self.assertEqual(m.parse_manual_urls("", 5), []); self.assertEqual(m.parse_manual_urls("   \n ", 5), [])
        self.assertEqual(len(m.parse_manual_urls(" ".join(f"https://a.b/{i}" for i in range(9)), 5)), 5)
        for bad in ("hello", "ftp://a.b/c", "javascript:alert(1)", "https://a.b/ok notalink"):
            with self.assertRaises(RuntimeError, msg=bad):
                m.parse_manual_urls(bad, 5)

    def test_link_to_id_and_download_url(self):
        v = m.video_from_url("https://www.facebook.com/reel/123456789012/?s=yt&fs=e")
        self.assertEqual((v["id"], v["download_url"]), ("123456789012", "https://www.facebook.com/reel/123456789012/"))
        v = m.video_from_url("https://www.facebook.com/watch/?v=987654321&t=3")
        self.assertEqual((v["id"], v["download_url"]), ("987654321", m.FB_WATCH + "987654321"))
        v = m.video_from_url("https://www.facebook.com/Page/videos/some-title/555555555/")
        self.assertEqual(v["id"], "555555555")
        v = m.video_from_url("https://fb.watch/abcDEF/")
        self.assertEqual((len(v["id"]), v["download_url"]), (16, "https://fb.watch/abcDEF/"))

    def test_manual_run_processes_only_the_links_and_never_calls_apify(self):
        url = "https://www.facebook.com/reel/123456789012/"
        self.assertEqual(m.run_manual(self.cfg, url, text="Mon texte"), 0)
        self.assertEqual(self.sent["vid"], [url])
        self.assertTrue(any("Mon texte" in t for t in self.sent["txt"]))
        self.assertEqual(self.desc["n"], 0)                                            # given text: no yt-dlp lookup
        st = m.load_state()
        self.assertEqual((st["items"]["123456789012"]["source"], st["items"]["123456789012"]["status"]), ("manual", "done"))
        self.assertNotIn("last_success", st)                                           # Apify's time window untouched

    def test_without_text_the_post_text_is_read_from_the_link(self):
        m.run_manual(self.cfg, "https://www.facebook.com/reel/222222222222/")
        self.assertEqual(self.desc["n"], 1)
        self.assertTrue(any("Texte du post" in t for t in self.sent["txt"]))
        m.run_manual({**self.cfg}, "https://www.facebook.com/reel/333333333333/ https://www.facebook.com/reel/444444444444/",
                     text="ignored for several links")
        self.assertEqual(self.desc["n"], 3)                                            # one text can't fit two videos

    def test_already_processed_links_are_skipped_unless_forced(self):
        url = "https://www.facebook.com/reel/555555555555/"
        m.run_manual(self.cfg, url, text="a")
        m.run_manual(self.cfg, url, text="a")
        self.assertEqual(len(self.sent["vid"]), 1)                                     # no duplicate
        m.run_manual(self.cfg, url, text="a", force=True)
        self.assertEqual(len(self.sent["vid"]), 2)                                     # forced: processed again
        self.assertEqual(m.load_state()["items"]["555555555555"]["status"], "done")

    def test_an_unfinished_item_is_processed_now_even_inside_its_backoff(self):
        state = {"items": {}, "next_seq": 0}
        v = m.video_from_url("https://www.facebook.com/reel/666666666666/")
        v.update(text="t", ts=None, direct_urls=[])
        m.register(state, [v], 1)
        state["items"]["666666666666"].update(status="failed", attempts=2, last_attempt=int(time.time()))
        m.persist(state)
        m.run_manual({**self.cfg, "retry_backoff_minutes": 600}, v["url"])
        self.assertEqual((self.sent["vid"], m.load_state()["items"]["666666666666"]["status"]), ([v["url"]], "done"))

    def test_failing_manual_run_exits_with_error(self):
        with mock.patch.object(m, "download", side_effect=RuntimeError("blocked")):
            self.assertEqual(m.run_manual(self.cfg, "https://www.facebook.com/reel/777777777777/", text="x"), 1)
        self.assertEqual(m.load_state()["items"]["777777777777"]["status"], "failed")

    def test_fetch_description(self):
        with mock.patch.object(m, "cmd", lambda *a, **k: "NA\n"):
            self.assertEqual(self.real_description(), "")
        with mock.patch.object(m, "cmd", lambda *a, **k: "Salut tout le monde\n"):
            self.assertEqual(self.real_description(), "Salut tout le monde")
        with mock.patch.object(m, "cmd", side_effect=RuntimeError("boom")):
            self.assertEqual(self.real_description(), "")
        with mock.patch.object(m, "cmd", side_effect=m.TimeBudgetExceeded("t")), self.assertRaises(m.TimeBudgetExceeded):
            self.real_description()

    def real_description(self):
        # setUp replaced m.fetch_description by a fake: call the original implementation
        return self._orig_fetch("https://www.facebook.com/reel/1/")

    def test_main_reads_the_workflow_inputs_from_the_environment(self):
        captured = {}
        def fake_run_manual(cfg, urls, text="", force=False, now=None):
            captured.update(urls=urls, text=text, force=force); return 0
        env = {"MANUAL_URLS": "https://www.facebook.com/reel/888888888888/", "MANUAL_TEXT": "Titre", "MANUAL_FORCE": "true",
               "GREEN_API_URL": "https://x", "GREEN_API_ID_INSTANCE": "1", "GREEN_API_TOKEN": "t", "WHATSAPP_PHONE": "212600000000"}
        with mock.patch.dict(os.environ, env), mock.patch.object(m, "run_manual", fake_run_manual), \
                mock.patch.dict(os.environ, {"APIFY_TOKEN": ""}):
            self.assertEqual(m.main([]), 0)                                             # no Apify token needed for manual runs
        self.assertEqual(captured, {"urls": env["MANUAL_URLS"], "text": "Titre", "force": True})
        with mock.patch.dict(os.environ, {"MANUAL_URLS": "", "APIFY_TOKEN": ""}), self.assertRaises(RuntimeError):
            m.main([])                                                                  # a normal run still needs it

    def test_workflow_exposes_the_manual_inputs_safely(self):
        wf = (pathlib.Path(m.__file__).parent / ".github" / "workflows" / "monitor.yml").read_text(encoding="utf-8")
        for needle in ("video_urls:", "post_text:", "force:", "run_tests:", "MANUAL_URLS: ${{ inputs.video_urls }}",
                       "MANUAL_TEXT: ${{ inputs.post_text }}", "MANUAL_FORCE: ${{ inputs.force }}",
                       "cron: \"0 */2 * * *\"", "upload-artifact", "fonts-noto-color-emoji", "fonts-dejavu-extra"):
            self.assertIn(needle, wf)
        for line in wf.splitlines():                                                    # inputs only via env/if, never in shell text
            if "inputs." in line:
                self.assertTrue(line.strip().startswith(("MANUAL_", "if:")), line)


class TestEndToEnd(DesignBase):
    """Real render + real asset rotation; only the network (download / WhatsApp) is faked."""
    def test_three_manual_links_get_different_assets_and_complete_videos(self):
        root = pathlib.Path(self.cfg["assets_dir"])
        for i, c in enumerate(("red", "green", "blue"), 1):
            self.clip(root / "top" / f"top_{i:02d}.mp4", size="320x180", secs=1, color=c, tone=300 + i * 100)
        for i in (1, 2):
            self.clip(root / "outro" / f"outro_{i:02d}.mp4", size="270x480", secs=1, color="0x00C080", tone=800 + i * 50)
        for i in (1, 2):
            self.tones(root / "music" / f"music_{i:02d}.mp3", [400 * i], each=6)
        self.cover_png()
        mains = []
        for i in range(3):
            mains.append(self.clip(self.tmp / f"src{i}.mp4", size="540x540", secs=2, color="gray", tone=440))
        sent, urls = [], [f"https://www.facebook.com/reel/10000000000{i}/" for i in range(3)]
        keep = self.tmp / "kept"; keep.mkdir()

        def fake_send(path, cfg, link):
            import shutil
            shutil.copy(path, keep / (link.rstrip("/").split("/")[-1] + ".mp4")); sent.append(link); return "id"
        order = iter(mains)
        with mock.patch.object(m, "download", lambda it, fo, c: next(order)), \
                mock.patch.object(m, "fetch_description", lambda u: ""), \
                mock.patch.object(m, "checkpoint", lambda c, w: None), \
                mock.patch.object(m, "send_video", fake_send), mock.patch.object(m, "send_text", lambda t, c: "t"):
            self.assertEqual(m.run_manual(self.cfg, " ".join(urls)), 0)
        st = m.load_state()
        picks = [st["items"][u.rstrip("/").split("/")[-1]]["picks"] for u in urls]
        self.assertEqual(sorted(p["top"] for p in picks), ["top_01.mp4", "top_02.mp4", "top_03.mp4"])   # all used before repeats
        self.assertEqual(len({p["outro"] for p in picks[:2]}), 2)
        self.assertTrue(all(p["title"] in self.cfg["default_titles"] for p in picks))                  # no text -> default title
        self.assertEqual(len(sent), 3)
        for u in urls:
            vid = keep / (u.rstrip("/").split("/")[-1] + ".mp4")
            dur, streams = self.info(vid)
            self.assertAlmostEqual(dur, 3.0, delta=0.15)                                               # 2 s + 1 s outro
            self.assertEqual(sorted({s["codec_type"] for s in streams}), ["audio", "video"])


if __name__ == "__main__":
    unittest.main()
