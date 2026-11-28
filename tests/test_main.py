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
        self.cfg["output_dir"] = str(self.tmp / "out")

    def tearDown(self):
        m.STATE_FILE, m.DRY, m.DEADLINE = self.old


class TestConfig(Base):
    def test_shipped_config_valid_and_no_unknown_keys(self):
        cfg = m.get_cfg()
        self.assertEqual(set(m.load_json(m.CFG_FILE, {})) - set(m.DEFAULTS), set())
        self.assertTrue(cfg["facebook_page_url"].startswith("https://"))

    def test_invalid_values_rejected(self):
        for bad in ({"caption_font_min": 200}, {"accent_color": "yellow"}, {"video_max_width": 1075}, {"max_video_mb": 0}, {"large_video_action": "email"}, {"release_tag": "bad tag"}, {"x264_preset_long": "fastest"}, {"max_attempts": "5"}, {"min_item_seconds": 99999},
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

    def test_always_two_lines_and_size_follows_length(self):
        short = m.plan_caption("Nouveau single disponible", self.cfg)
        mid = m.plan_caption("Nouveau single de la semaine " * 3, self.cfg)
        long = m.plan_caption("كلمة " * 80, self.cfg)
        for pl in (short, mid, long):
            self.assertEqual(len(pl["lines"]), 2)
        self.assertEqual(short["size"], self.cfg["caption_font_max"])
        self.assertLess(mid["size"], short["size"])
        self.assertEqual(long["size"], self.cfg["caption_font_min"])
        self.assertTrue(long["lines"][-1].endswith("\u2026"))
        self.assertEqual(len(m.plan_caption("Hello", self.cfg)["lines"]), 1)      # one word cannot be split

    def test_lines_are_balanced(self):
        pl = m.plan_caption("aa bb cc dd ee ff gg hh", self.cfg)
        self.assertEqual(pl["lines"], ["aa bb cc dd", "ee ff gg hh"])

    def test_max_words_option(self):
        pl = m.plan_caption("one two three four five six", {**self.cfg, "caption_max_words": 4})
        self.assertEqual(" ".join(pl["lines"]), "one two three four\u2026")

    def test_punctuation_never_orphaned(self):
        pl = m.plan_caption("D\u00e9couvrez la nouvelle chanson \u00ab \u00c9t\u00e9 \u00bb d\u00e9j\u00e0 disponible partout", self.cfg)
        self.assertFalse(pl["lines"][0].endswith("\u00ab")); self.assertFalse(pl["lines"][1].startswith("\u00bb"))
        self.assertEqual(m.glue_punctuation("a ! b ( c".split()), ["a !", "b", "( c"])

    def test_boxes_hug_each_line_and_are_opaque_yellow(self):
        text = "Brand new track out now"
        h, img = self.draw(text)
        pl = m.plan_caption(text, self.cfg)
        line_h = h // 2
        self.assertEqual(h, line_h * 2)
        px = img.load()
        widths = []
        for i, line in enumerate(pl["lines"]):
            row = i * line_h + line_h // 2
            left, right = self.row_box(img, row)
            expect = m.line_width(line, pl["rtl"], pl["size"], pl["font"], pl["bitmaps"]) + 2 * m.pad_x(pl["size"])
            self.assertAlmostEqual(right - left + 1, expect, delta=3)              # no extra yellow
            self.assertTrue(self.yellow(px[left + 2, row]))                       # opaque accent colour
            self.assertEqual(px[max(left - 3, 0), row][3], 0)                     # nothing outside the box
            widths.append(right - left)
        self.assertNotEqual(widths[0], widths[1])                                 # each line has its own width
        self.assertEqual(px[0, 0][3], 0); self.assertEqual(px[1079, h - 1][3], 0)
        ink = sum(1 for p in self.pixels(img) if p[3] > 200 and p[0] < 60 and p[1] < 60 and p[2] < 60)
        self.assertGreater(ink, 300)                                              # black text exists

    def test_emoji_rendered_in_colour(self):
        pl = m.plan_caption("\U0001F3A7", self.cfg)
        self.assertIsNotNone(pl["bitmaps"][0], "Noto Color Emoji font missing")
        h, img = self.draw("\U0001F3A7")
        other = sum(1 for p in self.pixels(img) if p[3] > 200 and not self.yellow(p, 25))
        self.assertGreater(other, 300)

    def test_text_without_emoji_font_still_works(self):
        h, img = self.draw("Salut \U0001F3B5 \u00e0 tous", emoji_font_path="/nonexistent.ttf")
        self.assertGreater(h, 0)

    def test_two_arabic_words_match_the_same_words_drawn_alone(self):
        h2, both = self.draw("\u0633\u0644\u0627\u0645 \u0639\u0644\u064a\u0643\u0645")
        h1, a = self.draw("\u0633\u0644\u0627\u0645")
        _, b = self.draw("\u0639\u0644\u064a\u0643\u0645")
        self.assertEqual(h2, 2 * h1)

        def ink_box(img):
            dark = img.convert("RGBA").point(lambda v: 255 if v < 60 else 0).getchannel("R")
            alpha = img.getchannel("A").point(lambda v: 255 if v > 200 else 0)
            from PIL import ImageChops
            return ImageChops.multiply(dark, alpha).getbbox()
        top, bottom = both.crop((0, 0, 1080, h1)), both.crop((0, h1, 1080, h2))
        self.assertEqual(ink_box(top), ink_box(a)); self.assertEqual(ink_box(bottom), ink_box(b))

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

    def test_cleaning_and_emoji_extraction(self):
        text = m.clean_caption("Salut \U0001F600\U0001F3B5 https://a.b/c  \u200f\u0639\u0627\u0644\u0645\n\nfin", 100)
        self.assertEqual(text, "Salut \U0001F600\U0001F3B5 \u0639\u0627\u0644\u0645 fin")
        flat, found = m.extract_emoji("Salut \U0001F600\U0001F3B5 \u0639\u0627\u0644\u0645 \u2764\ufe0f")
        self.assertEqual(found, ["\U0001F600", "\U0001F3B5", "\u2764\ufe0f"])
        self.assertEqual(flat[:6], "Salut " ); self.assertNotIn("\ufe0f", flat)
        self.assertTrue(m.is_rtl("\u0645\u0631\u062d\u0628\u0627 hello")); self.assertFalse(m.is_rtl("Hello \u0645\u0631\u062d\u0628\u0627 world"))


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

    def frame(self, video, t=1):
        from PIL import Image
        png = self.tmp / "frame.png"
        m.cmd(["ffmpeg", "-y", "-loglevel", "error", "-ss", str(t), "-i", str(video), "-frames:v", "1", str(png)])
        return Image.open(png).convert("RGB")

    @staticmethod
    def is_yellow(p, tol=45):
        return abs(p[0] - 255) <= tol and abs(p[1] - 212) <= tol and p[2] <= tol + 15

    def test_render_design_geometry_and_no_speedup(self):
        a1 = self.tmp / "a1.mp4"; self.synth(a1)
        text = "\u0627\u062e\u062a\u0628\u0627\u0631 \u0639\u0631\u0628\u064a \u2014 Test fran\u00e7ais : \u00e9t\u00e9 \u2014 English \U0001F3B5"
        o1 = m.render(a1, text, self.tmp / "o1.mp4", self.cfg)
        wh, aud, dur = self.probe(o1)
        self.assertEqual(wh, "1080,1920"); self.assertTrue(aud)
        self.assertTrue(3.7 < dur < 4.4, dur)                                      # NOT sped up
        cap_h = m.make_caption(text, self.tmp / "cap.png", self.cfg)
        g = m.layout(640, 360, cap_h, self.cfg)
        fr = self.frame(o1); px = fr.load(); tw = g["fw"] + 2 * g["b"]
        self.assertTrue(self.is_yellow(px[g["x"] + tw // 2, g["y"] + g["b"] // 2]), "top border")
        self.assertTrue(self.is_yellow(px[g["x"] + g["b"] // 2, g["y"] + g["fh"] // 2]), "left border")
        self.assertTrue(self.is_yellow(px[g["x"] + tw - g["b"] // 2 - 1, g["y"] + g["fh"] // 2]), "right border")
        row = g["cap_y"] + cap_h - 3                                               # bottom of the caption boxes
        self.assertGreater(sum(self.is_yellow(px[x, row]) for x in range(1080)), 150)
        self.assertLess(g["cap_y"] + cap_h, g["y"])                                # caption sits above the video

    def test_layout_stays_on_canvas_for_any_video_shape(self):
        for src in [(1080, 1920), (1920, 1080), (1080, 1080), (300, 300), (720, 1280), (240, 426)]:
            for cap_h in (0, 120, 240):
                g = m.layout(*src, cap_h, self.cfg)
                tw = g["fw"] + 2 * g["b"]
                self.assertGreaterEqual(g["x"], 0); self.assertLessEqual(g["x"] + tw, 1080)
                self.assertLessEqual(g["y"] + g["fh"] + 2 * g["b"], 1900)
                if cap_h:
                    self.assertGreaterEqual(g["cap_y"], 20)
                    self.assertLessEqual(g["cap_y"] + cap_h + self.cfg["caption_gap_px"], g["y"])
                self.assertTrue(all(v % 2 == 0 for v in g.values()))
        g = m.layout(1080, 1920, 200, self.cfg)
        self.assertEqual((g["fh"], g["fw"]), (1240, 696))

    def test_rotation_flag_swaps_size(self):
        self.assertEqual(m.effective_size({"width": 1920, "height": 1080, "side_data_list": [{"rotation": -90}]}), (1080, 1920))
        self.assertEqual(m.effective_size({"width": 1920, "height": 1080, "tags": {"rotate": "90"}}), (1080, 1920))
        self.assertEqual(m.effective_size({"width": 720, "height": 1280}), (720, 1280))

    def test_first_attempt_is_plain_crf_without_bitrate_cap(self):
        a = self.tmp / "a.mp4"; self.synth(a)
        calls = []
        real = m.encode
        def spy(src, caption, out, cfg, audio, crf, out_w, vkbps, g, **kw):
            calls.append((crf, out_w, vkbps))
            return real(src, caption, out, cfg, audio, crf, out_w, vkbps, g, **kw)
        with mock.patch.object(m, "encode", spy):
            m.render(a, "test", self.tmp / "o.mp4", self.cfg)
        self.assertEqual(calls, [(self.cfg["crf_start"], 1080, None)])         # one pass, no cap

    def test_cap_only_appears_when_file_exceeds_limit(self):
        a = self.tmp / "a.mp4"; self.synth(a, secs=3, noisy=True)
        calls = []
        real = m.encode
        def spy(src, caption, out, cfg, audio, crf, out_w, vkbps, g, **kw):
            calls.append(vkbps)
            return real(src, caption, out, cfg, audio, crf, out_w, vkbps, g, **kw)
        with mock.patch.object(m, "encode", spy):
            o = m.render(a, "x", self.tmp / "o.mp4", {**self.cfg, "max_video_mb": 0.15})
        self.assertIsNone(calls[0]); self.assertTrue(all(c for c in calls[1:]) and len(calls) > 1)
        self.assertLessEqual(o.stat().st_size, 0.15 * 1048576)

    def test_oversize_is_returned_untouched_when_a_link_will_be_sent(self):
        a = self.tmp / "a.mp4"; self.synth(a, secs=3, noisy=True)
        calls = []
        real = m.encode
        def spy(*args, **kw):
            calls.append(args[7])
            return real(*args, **kw)
        with mock.patch.object(m, "encode", spy):
            o = m.render(a, "x", self.tmp / "o.mp4", {**self.cfg, "max_video_mb": 0.1}, allow_oversize=True)
        self.assertEqual(calls, [None])                                      # one pure-CRF pass, not shrunk
        self.assertGreater(o.stat().st_size, 0.1 * 1e6)

    def test_long_videos_use_the_faster_preset(self):
        a = self.tmp / "a.mp4"; self.synth(a, secs=3)
        seen = []
        real = m.encode
        def spy(*args, **kw):
            seen.append(kw.get("preset"))
            return real(*args, **kw)
        with mock.patch.object(m, "encode", spy):
            m.render(a, "x", self.tmp / "o1.mp4", {**self.cfg, "long_video_seconds": 100, "x264_preset": "ultrafast"})
            m.render(a, "x", self.tmp / "o2.mp4", {**self.cfg, "long_video_seconds": 1, "x264_preset": "ultrafast",
                                                    "x264_preset_long": "superfast"})
        self.assertEqual(seen, ["ultrafast", "superfast"])

    def test_render_without_text_or_audio_and_size_cap(self):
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
