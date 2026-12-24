#!/usr/bin/env python3
# recorderd unit tests.  No real streaming site is contacted
# (status checks are stubbed; the record script is a sleeping fake).
# 実行: python3 -m unittest discover -s tests -v
import os
import subprocess
import sys
import tempfile
import time
import unittest

_TMP = tempfile.mkdtemp(prefix="recorderd-test-")
os.environ["RECORDER_CONF"] = os.path.join(_TMP, "nonexistent.conf")
os.environ["STATE_DIR"] = os.path.join(_TMP, "state")
os.environ["BASE_DIR"] = os.path.join(_TMP, "recordings")
os.environ["WEB_PASSWORD"] = "test-password"
os.environ["MAX_CONCURRENT"] = "2"
os.environ["POLL_INTERVAL_SEC"] = "180"

_FAKE_RECORD = os.path.join(_TMP, "fake-record.sh")
with open(_FAKE_RECORD, "w") as f:
    f.write("#!/usr/bin/env bash\ntrap 'exit 0' TERM INT\n"
            "while :; do sleep 1; done\n")
os.chmod(_FAKE_RECORD, 0o755)
os.environ["RECORD_SCRIPT"] = _FAKE_RECORD

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import recorderd  # noqa: E402

# テストでは初回起動時の推定引き継ぎを切る（専用テストでのみ有効化する）
recorderd.STOPPED_BOOTSTRAP_WINDOW = 0
# URL safety (DNS resolution) is tested separately with a fake resolver;
# here it would make every start_recording depend on real DNS.
recorderd.validate_stream_url = lambda url: url


def wait_until(pred, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


class TestStreamerParsing(unittest.TestCase):
    def test_name_and_url(self):
        self.assertEqual(recorderd.streamer_from_input("chaturbate:alice_1"), "chaturbate:alice_1")
        self.assertEqual(
            recorderd.streamer_from_input("https://chaturbate.com/alice_1/"),
            "chaturbate:alice_1")
        self.assertEqual(
            recorderd.streamer_from_input("https://www.chaturbate.com/bob/?x=1"),
            "chaturbate:bob")
        self.assertTrue(recorderd.streamer_from_input("https://example.com/alice/").startswith("generic:"))
        self.assertIsNone(recorderd.streamer_from_input("alice"))  # bare name needs DEFAULT_PROVIDER
        self.assertIsNone(recorderd.streamer_from_input("../etc/passwd"))
        self.assertIsNone(recorderd.streamer_from_input(""))


class TestManager(unittest.TestCase):
    def setUp(self):
        for path in (recorderd.WATCHLIST_FILE, recorderd.WATCH_DISABLED_FILE,
                     recorderd.AUTO_WATCH_FILE,
                     recorderd.FAVORITES_FILE, recorderd.PROGRESS_FILE,
                     recorderd.STOPPED_RECORDINGS_FILE):
            if os.path.exists(path):
                os.remove(path)
        self.m = recorderd.Manager()
        self.statuses = {}
        self._orig = recorderd.check_channel_status
        recorderd.check_channel_status = lambda name: (self.statuses.get(name, "offline"), None)

    def tearDown(self):
        recorderd.check_channel_status = self._orig
        for name in list(self.m.active):
            self.m.stop_recording(name)
        wait_until(lambda: not self.m.active)

    def test_watchlist_persistence(self):
        self.assertTrue(self.m.watch_add("chaturbate:alice"))
        self.assertFalse(self.m.watch_add("chaturbate:alice"))
        m2 = recorderd.Manager()
        self.assertIn("chaturbate:alice", m2.watchlist)
        self.assertTrue(self.m.watch_remove("chaturbate:alice"))
        self.assertFalse(self.m.watch_remove("chaturbate:alice"))

    def _make_recording(self, streamer):
        directory = os.path.join(
            recorderd.BASE_DIR, recorderd.storage_dir_for(streamer))
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(
                directory, "2026-01-01_1200_%s.mp4" % streamer.split(":",1)[1]), "wb") as f:
            f.write(b"x" * 100)

    def test_auto_watch_off_by_default(self):
        self.assertFalse(self.m.auto_watch_enabled)
        ok, _ = self.m.start_recording("chaturbate:offalice", "manual")
        self.assertTrue(ok)
        self.assertNotIn("chaturbate:offalice", self.m.watchlist)

    def test_auto_watch_toggle_manual_start_and_persistence(self):
        added = self.m.set_auto_watch(True, include_existing=False)
        self.assertEqual(added, [])
        ok, msg = self.m.start_recording("chaturbate:autoalice", "manual")
        self.assertTrue(ok)
        self.assertIn("待機リストにも追加", msg)
        self.assertIn("chaturbate:autoalice", self.m.watchlist)
        # 再起動相当: 新しい Manager でもトグルと待機リストが保持される
        m2 = recorderd.Manager()
        self.assertTrue(m2.auto_watch_enabled)
        self.assertIn("chaturbate:autoalice", m2.watchlist)
        # OFFも永続化される
        self.m.set_auto_watch(False)
        self.assertFalse(recorderd.Manager().auto_watch_enabled)

    def test_auto_watch_import_existing_and_exclusion(self):
        self._make_recording("chaturbate:impbob")
        self._make_recording("chaturbate:impcarol")
        # 空ディレクトリだけの人は録画済みに数えない
        os.makedirs(os.path.join(recorderd.BASE_DIR, "chaturbate__impempty"),
                    exist_ok=True)
        added = self.m.set_auto_watch(True, include_existing=True)
        self.assertIn("chaturbate:impbob", added)
        self.assertIn("chaturbate:impcarol", added)
        self.assertNotIn("chaturbate:impempty", self.m.watchlist)
        # 削除した人は除外され、再取り込みでも戻らない
        self.assertTrue(self.m.watch_remove("chaturbate:impbob"))
        self.assertIn("chaturbate:impbob", self.m.auto_watch_excluded)
        self.assertNotIn("chaturbate:impbob", self.m.import_recorded())
        self.assertNotIn("chaturbate:impbob", self.m.watchlist)
        # 除外も永続化される
        m2 = recorderd.Manager()
        self.assertIn("chaturbate:impbob", m2.auto_watch_excluded)
        self.assertTrue(m2.auto_watch_enabled)
        # 除外解除だけでは待機リストには入らないが、取り込みで入る
        self.assertTrue(self.m.clear_auto_watch_exclusion("chaturbate:impbob"))
        self.assertNotIn("chaturbate:impbob", self.m.watchlist)
        self.assertIn("chaturbate:impbob", self.m.import_recorded())
        # 手動で追加し直すと除外も解除される
        self.assertTrue(self.m.watch_remove("chaturbate:impbob"))
        self.assertTrue(self.m.watch_add("chaturbate:impbob"))
        self.assertNotIn("chaturbate:impbob", self.m.auto_watch_excluded)

    def test_auto_watch_ssh_recording_detected_but_excluded_not_restored(self):
        self.m.set_auto_watch(True)
        orig_scan = recorderd.scan_record_processes
        recorderd.scan_record_processes = lambda proc_root="/proc": [{
            "pid": 4242, "pgid": 4242, "uid": 1001,
            "streamer": "chaturbate:sshdave", "url": recorderd.url_for("chaturbate:sshdave"),
            "started": time.time(),
        }]
        try:
            self.m.poll_once()
            self.assertIn("chaturbate:sshdave", self.m.watchlist)
            # 録画が続いている間に削除しても、ポーリングで勝手に戻らない
            self.assertTrue(self.m.watch_remove("chaturbate:sshdave"))
            self.m.poll_once()
            self.assertNotIn("chaturbate:sshdave", self.m.watchlist)
        finally:
            recorderd.scan_record_processes = orig_scan

    def test_auto_start_on_live_only(self):
        self.m.watch_add("chaturbate:alice")
        self.m.watch_add("chaturbate:bob")
        self.statuses = {"chaturbate:alice": "live", "chaturbate:bob": "restricted"}
        self.m.poll_once()
        self.assertIn("chaturbate:alice", self.m.active)
        self.assertNotIn("chaturbate:bob", self.m.active)  # restricted では録画しない

    def test_max_concurrent_and_duplicate(self):
        ok, _ = self.m.start_recording("chaturbate:a1", "manual")
        self.assertTrue(ok)
        ok, _ = self.m.start_recording("chaturbate:a1", "manual")
        self.assertFalse(ok)  # 二重開始は拒否
        ok, _ = self.m.start_recording("chaturbate:a2", "manual")
        self.assertTrue(ok)
        ok, msg = self.m.start_recording("chaturbate:a3", "manual")
        self.assertFalse(ok)  # 上限2
        self.assertIn("上限", msg)

    def test_manual_stop_suppresses_until_offline(self):
        self.m.watch_add("chaturbate:alice")
        self.statuses = {"chaturbate:alice": "live"}
        self.m.poll_once()
        self.assertIn("chaturbate:alice", self.m.active)
        ok, _ = self.m.stop_recording("chaturbate:alice")
        self.assertTrue(ok)
        self.assertTrue(wait_until(lambda: "chaturbate:alice" not in self.m.active))
        # まだ live の間は自動再開しない
        self.m.poll_once()
        self.assertNotIn("chaturbate:alice", self.m.active)
        # offline を確認したら抑制解除。次に live になれば再開する
        self.statuses = {"chaturbate:alice": "offline"}
        self.m.poll_once()
        self.statuses = {"chaturbate:alice": "live"}
        self.m.poll_once()
        self.assertIn("chaturbate:alice", self.m.active)

    def test_quick_failure_cooldown(self):
        # すぐ失敗する録画スクリプトに差し替える
        fail_script = os.path.join(_TMP, "fail-record.sh")
        with open(fail_script, "w") as f:
            f.write("#!/usr/bin/env bash\nexit 1\n")
        os.chmod(fail_script, 0o755)
        orig = recorderd.RECORD_SCRIPT
        recorderd.RECORD_SCRIPT = fail_script
        try:
            self.m.watch_add("chaturbate:alice")
            self.statuses = {"chaturbate:alice": "live"}
            self.m.poll_once()
            self.assertTrue(wait_until(lambda: "chaturbate:alice" not in self.m.active))
            self.assertEqual(self.m.fail_count.get("chaturbate:alice"), 1)
            self.assertGreater(self.m.cooldown_until.get("chaturbate:alice", 0), time.time())
            # クールダウン中は再開しない
            self.m.poll_once()
            self.assertNotIn("chaturbate:alice", self.m.active)
        finally:
            recorderd.RECORD_SCRIPT = orig


class TestWatchToggleAndFastPoll(unittest.TestCase):
    def setUp(self):
        for path in (recorderd.WATCHLIST_FILE, recorderd.WATCH_DISABLED_FILE,
                     recorderd.AUTO_WATCH_FILE,
                     recorderd.STOPPED_RECORDINGS_FILE):
            if os.path.exists(path):
                os.remove(path)
        self.m = recorderd.Manager()
        self.statuses = {}
        self.calls = []
        self._orig = recorderd.check_channel_status

        def fake_status(name):
            self.calls.append(name)
            return self.statuses.get(name, "offline"), None
        recorderd.check_channel_status = fake_status

    def tearDown(self):
        recorderd.check_channel_status = self._orig
        for name in list(self.m.active):
            self.m.stop_recording(name)
        wait_until(lambda: not self.m.active)

    def test_toggle_off_skips_poll_persists_and_on_resumes(self):
        self.m.watch_add("chaturbate:togalice")
        self.m.watch_add("chaturbate:togbob")
        ok, _, enabled = self.m.watch_set_enabled("chaturbate:togalice")
        self.assertTrue(ok)
        self.assertFalse(enabled)
        # OFFでもリストには残る。削除とは別物
        self.assertIn("chaturbate:togalice", self.m.watchlist)
        # 永続化される
        m2 = recorderd.Manager()
        self.assertIn("chaturbate:togalice", m2.watch_disabled)
        self.assertFalse(m2.watch_enabled("chaturbate:togalice"))
        self.assertTrue(m2.watch_enabled("chaturbate:togbob"))
        # OFFの人はポーリング対象から外れる（APIも叩かない）
        self.statuses = {"chaturbate:togalice": "live", "chaturbate:togbob": "live"}
        self.m.poll_once()
        self.assertNotIn("chaturbate:togalice", self.calls)
        self.assertNotIn("chaturbate:togalice", self.m.active)
        self.assertIn("chaturbate:togbob", self.m.active)
        # ONに戻すとすぐ確認対象になる
        ok, _, enabled = self.m.watch_set_enabled("chaturbate:togalice", True)
        self.assertTrue(ok)
        self.assertTrue(enabled)
        self.assertNotIn("chaturbate:togalice", recorderd.Manager().watch_disabled)
        self.m.poll_due()
        self.assertIn("chaturbate:togalice", self.m.active)
        # リスト外の人は切り替えられない
        ok, _, _ = self.m.watch_set_enabled("nobody")
        self.assertFalse(ok)
        # 削除したらOFF記録も消える
        self.m.watch_set_enabled("chaturbate:togbob", False)
        self.assertTrue(self.m.watch_remove("chaturbate:togbob"))
        self.assertNotIn("chaturbate:togbob", self.m.watch_disabled)
        self.assertNotIn("chaturbate:togbob", recorderd.Manager().watch_disabled)

    def test_fast_poll_after_stream_end_and_back_to_normal(self):
        orig_window = recorderd.POLL_FAST_WINDOW
        recorderd.POLL_FAST_WINDOW = 90  # テスト用に短縮（既定は1800秒=30分）
        try:
            self.m.watch_add("chaturbate:fastcarol")
            # liveだが抑制中で録画は始まらない状態から、終了を観測する
            self.m.suppressed.add("chaturbate:fastcarol")
            self.statuses = {"chaturbate:fastcarol": "live"}
            t0 = time.time()
            self.m.poll_once(now=t0)
            self.assertNotIn("chaturbate:fastcarol", self.m.active)
            self.assertNotIn("chaturbate:fastcarol", self.m.fast_poll_until)
            # 終了（live -> offline）で高速確認が始まる
            self.statuses = {"chaturbate:fastcarol": "offline"}
            ended = t0 + recorderd.POLL_INTERVAL
            self.m.poll_once(now=ended)
            self.assertAlmostEqual(
                self.m.fast_poll_until["chaturbate:fastcarol"], ended + 90, places=3)
            # 次回確認は通常180秒ではなく高速30秒後
            self.assertAlmostEqual(
                self.m.next_poll_at["chaturbate:fastcarol"],
                ended + recorderd.POLL_FAST_INTERVAL, places=3)
            # 期限前はAPIを叩かない
            self.calls = []
            self.m.poll_due(now=ended + 10)
            self.assertEqual(self.calls, [])
            # 高速確認中は30秒ごとに確認する
            self.m.poll_due(now=ended + 30)
            self.assertEqual(self.calls, ["chaturbate:fastcarol"])
            self.assertAlmostEqual(
                self.m.next_poll_at["chaturbate:fastcarol"], ended + 60, places=3)
            self.m.poll_due(now=ended + 60)
            self.assertAlmostEqual(
                self.m.next_poll_at["chaturbate:fastcarol"], ended + 90, places=3)
            # 期限（終了+90秒）を過ぎたら通常間隔へ戻る
            self.m.poll_due(now=ended + 90)
            self.assertAlmostEqual(
                self.m.next_poll_at["chaturbate:fastcarol"],
                ended + 90 + recorderd.POLL_INTERVAL, places=3)
            # 期限時点では間隔判定も通常へ戻っている
            self.assertEqual(
                self.m._poll_interval_for_locked("chaturbate:fastcarol", ended + 90),
                recorderd.POLL_INTERVAL)
            snap = {w["streamer"]: w for w in self.m.snapshot()["watchlist"]}
            self.assertTrue(snap["chaturbate:fastcarol"]["enabled"])
        finally:
            recorderd.POLL_FAST_WINDOW = orig_window

    def test_fast_poll_restart_captured_and_manual_stop_not_triggered(self):
        # 手動停止では高速確認は発火しない
        self.m.watch_add("chaturbate:stopdave")
        ok, _ = self.m.start_recording("chaturbate:stopdave", "manual")
        self.assertTrue(ok)
        self.m.stop_recording("chaturbate:stopdave")
        self.assertTrue(wait_until(lambda: "chaturbate:stopdave" not in self.m.active))
        self.assertNotIn("chaturbate:stopdave", self.m.fast_poll_until)
        # 録画が自然に終わったら高速確認が始まる
        self.m.watch_add("chaturbate:enderin")
        self.statuses = {"chaturbate:enderin": "live", "chaturbate:stopdave": "offline"}
        self.m.poll_once()
        self.assertIn("chaturbate:enderin", self.m.active)
        # 手動停止ではなくプロセス終了で終わらせる（配信終了相当）
        self.m.active["chaturbate:enderin"]["proc"].terminate()
        self.assertTrue(wait_until(
            lambda: "chaturbate:enderin" in self.m.fast_poll_until))
        self.assertGreater(self.m.fast_poll_until["chaturbate:enderin"], time.time())
        # 高速確認中に再開したら録画が始まり、高速確認は終わる
        # （短時間失敗のクールダウンだけ解除して再開を観測する）
        self.m.cooldown_until["chaturbate:enderin"] = 0
        self.m.poll_once()
        self.assertIn("chaturbate:enderin", self.m.active)
        self.assertNotIn("chaturbate:enderin", self.m.fast_poll_until)

    def test_fast_poll_config_clamped(self):
        # サイト負荷対策の下限・上限が効いている
        self.assertGreaterEqual(recorderd.POLL_FAST_INTERVAL, 15)
        self.assertLessEqual(recorderd.POLL_FAST_INTERVAL,
                             recorderd.POLL_INTERVAL)
        self.assertEqual(recorderd.POLL_FAST_WINDOW, 1800)

    def test_render_page_watch_toggle(self):
        self.m.watch_add("chaturbate:togfrank")
        orig_manager = recorderd.MANAGER
        recorderd.MANAGER = self.m
        try:
            page = recorderd.render_page("", {"tab": "watch"})
            self.assertIn("/watch/toggle", page)
            self.assertIn('class="toggle on"', page)
            self.assertIn("配信終了後30分間は30秒ごと", page)
            self.m.watch_set_enabled("chaturbate:togfrank", False)
            page = recorderd.render_page("", {"tab": "watch"})
            self.assertIn('class="toggle"', page)
            self.assertIn("OFF・確認停止中", page)
            # 削除ボタンは従来通り別にある
            self.assertIn("/watch/remove", page)
        finally:
            recorderd.MANAGER = orig_manager


class TestProcessScan(unittest.TestCase):
    def _fake_proc(self, root, pid, args, start_ticks=1000):
        d = os.path.join(root, str(pid))
        os.makedirs(d)
        with open(os.path.join(d, "cmdline"), "wb") as f:
            f.write(b"\0".join(a.encode() for a in args) + b"\0")
        # stat: pid (comm) state ppid pgrp ... starttime は第22フィールド
        fields = ["S", "1", str(pid)] + ["0"] * 16 + [str(start_ticks)]
        with open(os.path.join(d, "stat"), "w") as f:
            f.write("%d (bash) %s\n" % (pid, " ".join(fields)))
        with open(os.path.join(d, "status"), "w") as f:
            f.write("Uid:\t1001\t1001\t1001\t1001\n")

    def test_scan_finds_ssh_recording_and_skips_sudo_parent(self):
        root = os.path.join(_TMP, "proc")
        os.makedirs(root, exist_ok=True)
        with open(os.path.join(root, "stat"), "w") as f:
            f.write("btime 1700000000\n")
        self._fake_proc(root, 111, ["bash", "/opt/recorder/record.sh",
                                    "https://chaturbate.com/alice/"])
        self._fake_proc(root, 110, ["sudo", "-u", "recorder",
                                    "/opt/recorder/record.sh",
                                    "https://chaturbate.com/alice/"])
        self._fake_proc(root, 112, ["bash", "/opt/recorder/other.sh",
                                    "https://chaturbate.com/bob/"])
        found = recorderd.scan_record_processes(proc_root=root)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["streamer"], "chaturbate:alice")
        self.assertEqual(found[0]["pid"], 111)
        self.assertGreater(found[0]["started"], 1700000000)


class TestMediaHelpers(unittest.TestCase):
    def test_parse_range(self):
        self.assertIsNone(recorderd.parse_range(None, 100))
        self.assertEqual(recorderd.parse_range("bytes=0-9", 100), (0, 9))
        self.assertEqual(recorderd.parse_range("bytes=90-", 100), (90, 99))
        self.assertEqual(recorderd.parse_range("bytes=-10", 100), (90, 99))
        self.assertEqual(recorderd.parse_range("bytes=0-999", 100), (0, 99))
        with self.assertRaises(ValueError):
            recorderd.parse_range("bytes=100-", 100)
        with self.assertRaises(ValueError):
            recorderd.parse_range("bytes=abc", 100)

    def test_safe_media_path(self):
        good = recorderd.safe_media_path(
            "chaturbate__alice/2026-01-01_1414_alice.mp4")
        self.assertTrue(good.endswith("chaturbate__alice/2026-01-01_1414_alice.mp4"))
        self.assertIsNone(recorderd.safe_media_path("../etc/passwd"))
        self.assertIsNone(recorderd.safe_media_path("chaturbate__alice/../../etc/passwd"))
        self.assertIsNone(recorderd.safe_media_path("chaturbate__alice/evil.sh"))
        self.assertIsNone(recorderd.safe_media_path("logs/x.mp4/x.mp4"))

    def test_list_recordings_excludes_active(self):
        directory = os.path.join(recorderd.BASE_DIR, "chaturbate__carol")
        os.makedirs(directory, exist_ok=True)
        done = os.path.join(directory, "2026-01-01_1200_carol.mp4")
        active = os.path.join(directory, "2026-01-01_1300_carol.mkv")
        for path in (done, active):
            with open(path, "wb") as f:
                f.write(b"x" * 100)
        orig = recorderd.probe_duration
        recorderd.probe_duration = lambda p, s, m: 61.0
        try:
            items = recorderd.list_recordings(exclude_paths=[active])
        finally:
            recorderd.probe_duration = orig
        names = [i["filename"] for i in items if i["streamer"] == "chaturbate:carol"]
        self.assertEqual(names, ["2026-01-01_1200_carol.mp4"])
        self.assertEqual(items[0]["duration_sec"], 61.0)



    def test_thumbnail_path_generation_failure_is_none(self):
        # Regression: thumbnail_path used an undefined _THUMB_LOCK and
        # crashed the /thumb handler on first generation.
        directory = os.path.join(recorderd.BASE_DIR, "chaturbate__thumbtest")
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, "2026-01-01_1200_thumbtest.mp4")
        with open(path, "wb") as f:
            f.write(b"not a video")
        orig = recorderd.FFMPEG
        recorderd.FFMPEG = "/bin/false"
        try:
            self.assertIsNone(recorderd.thumbnail_path(
                "chaturbate__thumbtest/2026-01-01_1200_thumbtest.mp4"))
        finally:
            recorderd.FFMPEG = orig


class TestLibraryFeatures(unittest.TestCase):
    def setUp(self):
        for path in (recorderd.FAVORITES_FILE, recorderd.PROGRESS_FILE,
                     recorderd.STOPPED_RECORDINGS_FILE):
            if os.path.exists(path):
                os.remove(path)
        self.m = recorderd.Manager()

    def _make(self, streamer, stamp, size=100):
        directory = os.path.join(
            recorderd.BASE_DIR, recorderd.storage_dir_for(streamer))
        os.makedirs(directory, exist_ok=True)
        name = "%s_%s.mp4" % (stamp, streamer.split(":",1)[1])
        path = os.path.join(directory, name)
        with open(path, "wb") as f:
            f.write(b"x" * size)
        return "%s/%s" % (recorderd.storage_dir_for(streamer), name), path

    def test_favorite_toggle_and_persistence(self):
        relpath, _ = self._make("chaturbate:favalice", "2026-01-01_1200")
        ok, _, fav = self.m.set_favorite(relpath)
        self.assertTrue(ok)
        self.assertTrue(fav)
        # cleanup.sh が読めるプレーンテキスト形式で永続化される
        with open(recorderd.FAVORITES_FILE, encoding="utf-8") as f:
            self.assertIn(relpath, f.read())
        self.assertIn(relpath, recorderd.Manager().favorites)
        ok, _, fav = self.m.set_favorite(relpath)
        self.assertTrue(ok)
        self.assertFalse(fav)
        self.assertNotIn(relpath, recorderd.Manager().favorites)
        ok, _, _ = self.m.set_favorite("chaturbate__favalice/nope.mp4")
        self.assertFalse(ok)
        ok, _, _ = self.m.set_favorite("../etc/passwd")
        self.assertFalse(ok)

    def test_progress_save_resume_and_finish_clears(self):
        relpath, _ = self._make("chaturbate:progbob", "2026-01-01_1200")
        self.assertEqual(self.m.set_progress(relpath, 120, 600), 120)
        self.assertEqual(
            recorderd.Manager().progress[relpath]["position"], 120)
        # 最後まで見たら続き位置は消える
        self.assertEqual(self.m.set_progress(relpath, 595, 600), 0)
        self.assertNotIn(relpath, recorderd.Manager().progress)
        # 冒頭5秒未満は保存しない
        self.assertEqual(self.m.set_progress(relpath, 2, 600), 0)
        self.assertNotIn(relpath, self.m.progress)
        self.assertIsNone(self.m.set_progress("progbob/nope.mp4", 10, 60))

    def test_delete_recording_removes_thumb_favorite_progress(self):
        relpath, path = self._make("chaturbate:delcarol", "2026-01-01_1200")
        self.m.set_favorite(relpath, True)
        self.m.set_progress(relpath, 60, 600)
        st = os.stat(path)
        thumb = recorderd.thumbnail_cache_path(relpath, st.st_size, st.st_mtime)
        os.makedirs(os.path.dirname(thumb), exist_ok=True)
        with open(thumb, "wb") as f:
            f.write(b"jpg")
        # 録画中ファイルは削除できない
        ok, msg = self.m.delete_recording(relpath, active_paths=[path])
        self.assertFalse(ok)
        self.assertTrue(os.path.exists(path))
        ok, _ = self.m.delete_recording(relpath)
        self.assertTrue(ok)
        self.assertFalse(os.path.exists(path))
        self.assertFalse(os.path.exists(thumb))
        self.assertNotIn(relpath, recorderd.Manager().favorites)
        self.assertNotIn(relpath, recorderd.Manager().progress)
        ok, _ = self.m.delete_recording(relpath)
        self.assertFalse(ok)

    def test_filter_search_sort_favorites_only(self):
        items = [
            {"streamer": "chaturbate:alice", "filename": "2026-01-01_1200_alice.mp4",
             "relpath": "chaturbate__alice/2026-01-01_1200_alice.mp4",
             "started": 1766557200, "mtime": 1766557200,
             "size_bytes": 300, "duration_sec": 60},
            {"streamer": "chaturbate:bob", "filename": "2025-12-31_1200_bob.mp4",
             "relpath": "bob/2025-12-31_1200_bob.mp4",
             "started": 1766470800, "mtime": 1766470800,
             "size_bytes": 100, "duration_sec": 600},
            {"streamer": "chaturbate:alice", "filename": "2025-12-30_1200_alice.mp4",
             "relpath": "chaturbate__alice/2025-12-30_1200_alice.mp4",
             "started": 1766384400, "mtime": 1766384400,
             "size_bytes": 200, "duration_sec": 120},
        ]
        favs = {"bob/2025-12-31_1200_bob.mp4"}
        by_new = recorderd.filter_recordings(items, favorites=favs)
        self.assertEqual([i["streamer"] for i in by_new],
                         ["chaturbate:alice", "chaturbate:bob", "chaturbate:alice"])
        self.assertTrue(by_new[1]["favorite"])
        by_old = recorderd.filter_recordings(items, sort="old")
        self.assertEqual(by_old[0]["filename"], "2025-12-30_1200_alice.mp4")
        by_size = recorderd.filter_recordings(items, sort="size")
        self.assertEqual(by_size[0]["size_bytes"], 300)
        by_dur = recorderd.filter_recordings(items, sort="duration")
        self.assertEqual(by_dur[0]["duration_sec"], 600)
        by_streamer = recorderd.filter_recordings(items, sort="streamer")
        self.assertEqual([i["streamer"] for i in by_streamer],
                         ["chaturbate:alice", "chaturbate:alice", "chaturbate:bob"])
        only_alice = recorderd.filter_recordings(items, streamer="chaturbate:alice")
        self.assertEqual(len(only_alice), 2)
        fav_only = recorderd.filter_recordings(
            items, favorites_only=True, favorites=favs)
        self.assertEqual([i["streamer"] for i in fav_only], ["chaturbate:bob"])
        # 日付検索（YYYY-MM-DD / MM-DD）
        self.assertEqual(len(recorderd.filter_recordings(
            items, query="2026-01-01")), 1)
        self.assertEqual(len(recorderd.filter_recordings(
            items, query="12-23")), 1)
        self.assertEqual(len(recorderd.filter_recordings(
            items, query="ALICE")), 2)

    def test_disk_usage_info(self):
        info = recorderd.disk_usage_info(recorderd.BASE_DIR)
        self.assertIsNotNone(info)
        self.assertGreater(info["total_bytes"], 0)
        self.assertGreaterEqual(info["used_pct"], 0)
        self.assertLessEqual(info["used_pct"], 100)

    def test_cleanup_keeps_favorites(self):
        base = os.path.join(_TMP, "cleanup-base")
        state = os.path.join(_TMP, "cleanup-state")
        for streamer in ("chaturbate:keepme", "chaturbate:dropme"):
            directory = os.path.join(base, streamer.replace(":", "__", 1))
            os.makedirs(directory, exist_ok=True)
            path = os.path.join(directory, "2026-11-01_1200_%s.mp4" % streamer.split(":",1)[1])
            with open(path, "wb") as f:
                f.write(b"x" * 100)
            old = time.time() - 40 * 24 * 3600
            os.utime(path, (old, old))
        os.makedirs(state, exist_ok=True)
        favorites = os.path.join(state, "favorites.txt")
        with open(favorites, "w") as f:
            f.write("chaturbate__keepme/2026-11-01_1200_keepme.mp4\n")
        conf = os.path.join(_TMP, "cleanup.conf")
        with open(conf, "w") as f:
            # MAX_DISK_PCT=0 でディスク圧迫削除も強制発火させる
            f.write("BASE_DIR=%s\nSTATE_DIR=%s\nFAVORITES_FILE=%s\n"
                    "RETENTION_DAYS=30\nMAX_DISK_PCT=0\n"
                    % (base, state, favorites))
        script = os.path.join(os.path.dirname(__file__), "..",
                              "scripts", "cleanup.sh")
        env = dict(os.environ, RECORDER_CONF=conf)
        out = subprocess.run(["bash", script], env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             timeout=30)
        self.assertEqual(out.returncode, 0, out.stdout.decode())
        self.assertTrue(os.path.exists(os.path.join(
            base, "chaturbate__keepme", "2026-11-01_1200_keepme.mp4")))
        self.assertFalse(os.path.exists(os.path.join(
            base, "chaturbate__dropme", "2026-11-01_1200_dropme.mp4")))

    def test_render_page_library_ui(self):
        relpath, _ = self._make("chaturbate:renderdave", "2026-01-01_1200")
        orig_manager = recorderd.MANAGER
        recorderd.MANAGER = self.m
        orig_probe = recorderd.probe_duration
        recorderd.probe_duration = lambda p, s, m: 600.0
        try:
            self.m.set_favorite(relpath, True)
            self.m.set_progress(relpath, 120, 600)
            page = recorderd.render_page(
                "", {"tab": "library", "fav": "1", "sort": "size"})
            self.assertIn("chaturbate:renderdave", page)
            self.assertIn("お気に入り解除", page)
            self.assertIn("/download/chaturbate__renderdave/", page)
            self.assertIn("続きから", page)
            self.assertIn("ディスク:", page)
            self.assertIn("confirm(", page)  # 削除の確認ダイアログ
            # お気に入りのみ表示で対象外は出ない
            self._make("chaturbate:rendererin", "2026-01-01_1300")
            page = recorderd.render_page("", {"tab": "library", "fav": "1"})
            # 絞り込みドロップダウンには出るが、カードとしては出ない
            self.assertNotIn("<strong>rendererin</strong>", page)
        finally:
            recorderd.MANAGER = orig_manager
            recorderd.probe_duration = orig_probe


if __name__ == "__main__":
    unittest.main()


class TestLegacyFaststart(unittest.TestCase):
    def _mp4(self, order):
        import struct
        path = os.path.join(_TMP, "atom-%s.mp4" % "-".join(order))
        with open(path, "wb") as f:
            for typ in order:
                payload = b"\0" * 16
                f.write(struct.pack(">I4s", 8 + len(payload),
                                    typ.encode()) + payload)
        return path

    def test_is_faststart_mp4(self):
        self.assertTrue(recorderd.is_faststart_mp4(
            self._mp4(["ftyp", "moov", "mdat"])))
        self.assertFalse(recorderd.is_faststart_mp4(
            self._mp4(["ftyp", "mdat", "moov"])))
        # MPEG-TS（旧 .ts.mp4 の中身）は mp4 ではない
        ts = os.path.join(_TMP, "legacy.ts.mp4")
        with open(ts, "wb") as f:
            f.write(b"\x47\x40\x11\x10" + b"\0" * 184)
        self.assertFalse(recorderd.is_faststart_mp4(ts))

    def test_legacy_target_name(self):
        self.assertEqual(
            recorderd.legacy_target_name("2026-01-01_1416_alice.ts.mp4"),
            "2026-01-01_1416_alice.mp4")
        self.assertEqual(recorderd.legacy_target_name("a.mkv"), "a.mp4")
        self.assertEqual(recorderd.legacy_target_name("a.ts"), "a.mp4")
        self.assertIsNone(recorderd.legacy_target_name("a.mp4"))


class TestLiveStreaming(unittest.TestCase):
    def test_live_start_offset(self):
        tail = recorderd.LIVE_TAIL_BYTES
        # 小さいファイルと from_start は先頭から
        self.assertEqual(recorderd.live_start_offset(1000), 0)
        self.assertEqual(recorderd.live_start_offset(tail * 3, True), 0)
        # 大きいファイルは末尾 tail バイト分遡り、188境界に整列する
        size = tail * 3 + 12345
        offset = recorderd.live_start_offset(size)
        self.assertEqual(offset % 188, 0)
        self.assertLessEqual(size - offset, tail + 188)
        self.assertGreater(size - offset, tail - 188)

    def test_render_page_active_link_and_live_player(self):
        m = recorderd.Manager()
        fake_active = [{
            "streamer": "chaturbate:livealice", "source": "manual",
            "started": time.time() - 600, "elapsed_sec": 600,
            "url": "https://chaturbate.com/livealice/", "pid": 4242,
            "page_url": "https://chaturbate.com/livealice/",
            "live_url": "/live/livealice",
            "size_bytes": 12345678, "path": None,
        }]
        orig_manager = recorderd.MANAGER
        orig_snapshot = m.snapshot
        m.snapshot = lambda: {
            "active": fake_active, "watchlist": [], "history": [],
            "max_concurrent": 3, "poll_interval_sec": 180,
            "poll_fast_interval_sec": 30, "poll_fast_window_sec": 1800,
            "auto_watch_enabled": False, "auto_watch_excluded": [],
            "favorites": [], "progress": {}, "disk": None,
        }
        recorderd.MANAGER = m
        try:
            page = recorderd.render_page("")
        finally:
            recorderd.MANAGER = orig_manager
            m.snapshot = orig_snapshot
        # 配信ページへのリンク（新しいタブ）
        self.assertIn('href="https://chaturbate.com/livealice/"', page)
        self.assertIn('target="_blank"', page)
        self.assertIn("配信ページ↗", page)
        # 追っかけ再生プレイヤー
        self.assertIn('data-live="chaturbate:livealice"', page)
        self.assertIn('src="/live/livealice"', page)
        self.assertIn("録画中を再生", page)
        self.assertIn("最初から再生", page)

    def test_feed_growing_file_follows_growth(self):
        import threading
        path = os.path.join(_TMP, "growing.bin")
        with open(path, "wb") as f:
            f.write(b"A" * 1000)

        class Sink:
            def __init__(self):
                self.data = b""
            def write(self, chunk):
                self.data += chunk
            def flush(self):
                pass
            def close(self):
                pass
        out = Sink()
        stop = threading.Event()
        state = {"recording": True}
        feeder = threading.Thread(
            target=recorderd.feed_growing_file,
            args=(path, out, stop),
            kwargs={"still_recording": lambda: state["recording"],
                    "from_start": True},
            daemon=True)
        feeder.start()
        time.sleep(0.5)
        with open(path, "ab") as f:
            f.write(b"B" * 1000)
        time.sleep(0.5)
        state["recording"] = False
        feeder.join(timeout=5)
        self.assertFalse(feeder.is_alive())
        self.assertEqual(out.data, b"A" * 1000 + b"B" * 1000)

    def test_open_live_stream_transmuxes_growing_ts(self):
        # 実ffmpegで、書き込み中TS→断片化MP4変換が成立するか確認する
        import shutil
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            self.skipTest("ffmpeg not available")
        recorderd.FFMPEG = ffmpeg
        path = os.path.join(_TMP, "live-test.ts")
        gen = subprocess.run(
            [ffmpeg, "-nostdin", "-v", "error", "-y",
             "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30",
             "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
             "-t", "3", "-c:v", "libx264", "-preset", "ultrafast",
             "-g", "30", "-c:a", "aac", "-f", "mpegts", path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if gen.returncode != 0 or not os.path.isfile(path):
            self.skipTest("could not generate test TS (libx264?)")
        proc, stop_event, feeder = recorderd.open_live_stream(
            path, from_start=True, still_recording=lambda: False)
        try:
            out = proc.stdout.read()
            proc.wait(timeout=10)
        finally:
            stop_event.set()
            if proc.poll() is None:
                proc.terminate()
            feeder.join(timeout=2)
        self.assertIn(b"ftyp", out[:64])
        self.assertIn(b"moov", out)
        self.assertIn(b"moof", out)  # 断片化MP4として流れている


class TestStoppedResume(unittest.TestCase):
    def setUp(self):
        for path in (recorderd.WATCHLIST_FILE, recorderd.WATCH_DISABLED_FILE,
                     recorderd.AUTO_WATCH_FILE,
                     recorderd.STOPPED_RECORDINGS_FILE):
            if os.path.exists(path):
                os.remove(path)
        self.m = recorderd.Manager()
        self.statuses = {}
        self._orig = recorderd.check_channel_status
        recorderd.check_channel_status = lambda name: (
            self.statuses.get(name, "offline"), None)

    def tearDown(self):
        recorderd.check_channel_status = self._orig
        for name in list(self.m.active):
            self.m.stop_recording(name)
        wait_until(lambda: not self.m.active)

    def _seed_stopped(self, names):
        with self.m.lock:
            self.m.stopped_recordings = [
                {"streamer": name, "source": "manual",
                 "stopped_at": time.time() - 60 + i, "reason": "manual"}
                for i, name in enumerate(names)]
            self.m._save_stopped_recordings_locked()

    def test_manual_stop_remembered_persists_suppresses_and_resume(self):
        self.m.watch_add("chaturbate:resumealice")
        ok, _ = self.m.start_recording("chaturbate:resumealice", "manual")
        self.assertTrue(ok)
        ok, _ = self.m.stop_recording("chaturbate:resumealice")
        self.assertTrue(ok)
        self.assertTrue(wait_until(lambda: "chaturbate:resumealice" not in self.m.active))
        # 停止が記録され、再起動相当（新しいManager）でも保持される
        entries = recorderd.Manager().stopped_recordings
        self.assertEqual([e["streamer"] for e in entries], ["chaturbate:resumealice"])
        self.assertEqual(entries[0]["reason"], "manual")
        # 待機ONでも、手動停止した分はliveの間は自動再開しない
        self.statuses = {"chaturbate:resumealice": "live"}
        self.m.poll_once()
        self.assertNotIn("chaturbate:resumealice", self.m.active)
        # 再開ボタン相当: liveなので再開し、記録は消える
        ok, msg, details = self.m.resume_stopped_recordings()
        self.assertTrue(ok)
        self.assertEqual(details["resumed"], ["chaturbate:resumealice"])
        self.assertIn("chaturbate:resumealice", self.m.active)
        self.assertEqual(self.m.stopped_recordings, [])
        self.assertEqual(recorderd.Manager().stopped_recordings, [])

    def test_resume_skips_offline_restricted_and_clears(self):
        self._seed_stopped(["chaturbate:resumebob", "chaturbate:resumecarol", "chaturbate:resumedave"])
        self.statuses = {"chaturbate:resumebob": "live", "chaturbate:resumecarol": "offline",
                         "chaturbate:resumedave": "restricted"}
        ok, msg, details = self.m.resume_stopped_recordings()
        self.assertTrue(ok)
        self.assertEqual(details["resumed"], ["chaturbate:resumebob"])
        self.assertEqual(details["skipped"],
                         [("chaturbate:resumecarol", "offline"),
                          ("chaturbate:resumedave", "restricted")])
        self.assertIn("chaturbate:resumebob", self.m.active)
        self.assertNotIn("chaturbate:resumecarol", self.m.active)
        self.assertNotIn("chaturbate:resumedave", self.m.active)
        # スキップ分も含めて記録はクリアされる
        self.assertEqual(self.m.stopped_recordings, [])
        self.assertIn("スキップ", msg)
        # 空のときは再開できない
        ok, _, _ = self.m.resume_stopped_recordings()
        self.assertFalse(ok)

    def test_resume_keeps_limit_and_status_error(self):
        # 同時録画上限（テスト設定は2）を埋める
        self.assertTrue(self.m.start_recording("chaturbate:fill1", "manual")[0])
        self.assertTrue(self.m.start_recording("chaturbate:fill2", "manual")[0])
        self._seed_stopped(["chaturbate:fill1", "chaturbate:resumelimit", "chaturbate:resumeerr"])
        self.statuses = {"chaturbate:resumelimit": "live"}

        def fake_status(name):
            if name == "chaturbate:resumeerr":
                return None, "HTTP 500"
            return self.statuses.get(name, "offline"), None
        recorderd.check_channel_status = fake_status
        ok, msg, details = self.m.resume_stopped_recordings()
        self.assertEqual(details["already"], ["chaturbate:fill1"])
        self.assertEqual(details["resumed"], [])
        self.assertEqual([n for n, _ in details["kept"]],
                         ["chaturbate:resumelimit", "chaturbate:resumeerr"])
        # 上限・確認エラーの分だけ記録に残る（既に録画中は消える）
        remaining = [e["streamer"]
                     for e in recorderd.Manager().stopped_recordings]
        self.assertEqual(remaining, ["chaturbate:resumelimit", "chaturbate:resumeerr"])
        # 記録だけ消すこともできる
        self.assertEqual(self.m.clear_stopped_recordings(), 2)
        self.assertEqual(recorderd.Manager().stopped_recordings, [])

    def test_service_restart_remembered_without_suppression(self):
        self.m.watch_add("chaturbate:restartalice")
        ok, _ = self.m.start_recording("chaturbate:restartalice", "auto")
        self.assertTrue(ok)
        # サービス停止時: 止める前に記録し、理由付きで停止する
        remembered = self.m.remember_active_for_shutdown()
        self.assertEqual(remembered, ["chaturbate:restartalice"])
        ok, _ = self.m.stop_recording("chaturbate:restartalice",
                                      reason="service_restart")
        self.assertTrue(ok)
        self.assertTrue(wait_until(
            lambda: "chaturbate:restartalice" not in self.m.active))
        entries = recorderd.Manager().stopped_recordings
        self.assertEqual([e["streamer"] for e in entries], ["chaturbate:restartalice"])
        self.assertEqual(entries[0]["reason"], "service_restart")
        # 再起動による停止は自動再開を抑制しない
        self.assertNotIn("chaturbate:restartalice", self.m.suppressed)
        snap = self.m.snapshot()
        self.assertEqual(
            [e["streamer"] for e in snap["stopped_recordings"]],
            ["chaturbate:restartalice"])

    def test_external_stop_remembered(self):
        from unittest import mock
        self.m.watch_add("chaturbate:sshjudy")
        orig_scan = recorderd.scan_record_processes
        recorderd.scan_record_processes = lambda proc_root="/proc": [{
            "pid": 4243, "pgid": 4243, "uid": 1001,
            "streamer": "chaturbate:sshjudy", "url": recorderd.url_for("chaturbate:sshjudy"),
            "started": time.time(),
        }]
        try:
            with mock.patch.object(recorderd.os, "killpg") as killpg:
                ok, _ = self.m.stop_external("chaturbate:sshjudy", 4243)
            self.assertTrue(ok)
            killpg.assert_called_once()
        finally:
            recorderd.scan_record_processes = orig_scan
        entries = recorderd.Manager().stopped_recordings
        self.assertEqual([e["streamer"] for e in entries], ["chaturbate:sshjudy"])
        self.assertEqual(entries[0]["source"], "ssh")
        self.assertIn("chaturbate:sshjudy", self.m.suppressed)

    def test_bootstrap_from_recent_recordings_only_first_time(self):
        base = os.path.join(_TMP, "bootstrap-recordings")
        now = time.time()
        for streamer, age in (("chaturbate:bootgrace", 300), ("bootheidi", 7200),
                              ("chaturbate:bootivan", 300)):
            directory = os.path.join(base, streamer.replace(":", "__", 1))
            os.makedirs(directory, exist_ok=True)
            path = os.path.join(
                directory, "2026-01-01_1500_%s.mp4" % streamer)
            with open(path, "wb") as f:
                f.write(b"x" * 100)
            os.utime(path, (now - age, now - age))
        orig_base = recorderd.BASE_DIR
        orig_window = recorderd.STOPPED_BOOTSTRAP_WINDOW
        orig_scan = recorderd.scan_record_processes
        recorderd.BASE_DIR = base
        recorderd.STOPPED_BOOTSTRAP_WINDOW = 1200
        # 録画中の人は推定に含めない
        recorderd.scan_record_processes = lambda proc_root="/proc": [{
            "pid": 4244, "pgid": 4244, "uid": 1001,
            "streamer": "chaturbate:bootivan", "url": recorderd.url_for("chaturbate:bootivan"),
            "started": now - 600,
        }]
        try:
            if os.path.exists(recorderd.STOPPED_RECORDINGS_FILE):
                os.remove(recorderd.STOPPED_RECORDINGS_FILE)
            m = recorderd.Manager()
            self.assertEqual(
                [e["streamer"] for e in m.stopped_recordings],
                ["chaturbate:bootgrace"])
            self.assertEqual(m.stopped_recordings[0]["reason"],
                             "before_update")
            # 記録を消したら、次回起動で推定を繰り返さない
            self.assertEqual(m.clear_stopped_recordings(), 1)
            self.assertEqual(recorderd.Manager().stopped_recordings, [])
        finally:
            recorderd.BASE_DIR = orig_base
            recorderd.STOPPED_BOOTSTRAP_WINDOW = orig_window
            recorderd.scan_record_processes = orig_scan

    def test_render_page_resume_button_only_when_recorded(self):
        orig_manager = recorderd.MANAGER
        recorderd.MANAGER = self.m
        try:
            page = recorderd.render_page("")
            self.assertNotIn("停止した録画を再開", page)
            self._seed_stopped(["chaturbate:renderjudy"])
            page = recorderd.render_page("")
            self.assertIn("停止した録画を再開（1件）", page)
            self.assertIn("chaturbate:renderjudy", page)
            self.assertIn("/resume-stopped", page)
            self.assertIn("記録を消す", page)
            self.assertIn("記録から外す", page)
            # 1人だけ外すこともできる
            self.assertTrue(self.m.remove_stopped_recording("chaturbate:renderjudy"))
            self.assertFalse(self.m.remove_stopped_recording("chaturbate:renderjudy"))
            self.assertEqual(recorderd.Manager().stopped_recordings, [])
        finally:
            recorderd.MANAGER = orig_manager


class TestTabsMobileSettings(unittest.TestCase):
    """タブ分割・モバイル用マークアップ・設定タブ（秘密を出さない）。"""

    def setUp(self):
        for path in (recorderd.WATCHLIST_FILE, recorderd.WATCH_DISABLED_FILE,
                     recorderd.AUTO_WATCH_FILE, recorderd.FAVORITES_FILE,
                     recorderd.PROGRESS_FILE,
                     recorderd.STOPPED_RECORDINGS_FILE):
            if os.path.exists(path):
                os.remove(path)
        self.m = recorderd.Manager()
        self._orig_manager = recorderd.MANAGER
        recorderd.MANAGER = self.m
        self._orig_probe = recorderd.probe_duration
        recorderd.probe_duration = lambda p, s, m: 600.0

    def tearDown(self):
        recorderd.MANAGER = self._orig_manager
        recorderd.probe_duration = self._orig_probe

    def _make_recording(self, streamer):
        directory = os.path.join(
            recorderd.BASE_DIR, recorderd.storage_dir_for(streamer))
        os.makedirs(directory, exist_ok=True)
        name = "2026-01-01_1200_%s.mp4" % streamer.split(":", 1)[1]
        with open(os.path.join(directory, name), "wb") as f:
            f.write(b"x" * 100)
        return "%s/%s" % (recorderd.storage_dir_for(streamer), name)

    def test_tab_nav_and_only_selected_panel(self):
        self.m.watch_add("chaturbate:tabalice")
        self._make_recording("chaturbate:tabbob")
        pages = {key: recorderd.render_page("", {"tab": key})
                 for key, _ in recorderd.TABS}
        for key, page in pages.items():
            self.assertIn('role="tablist"', page)
            self.assertEqual(page.count('role="tab" id="tab-'), 4)
            self.assertEqual(page.count('aria-selected="true"'), 1)
            self.assertIn('id="tab-%s" href="/?tab=%s" aria-selected="true"'
                          % (key, key), page)
            self.assertIn('role="tabpanel" id="panel-%s"' % key, page)
            # 30秒自動更新と再生中・入力中ガードは全タブで維持
            self.assertIn("location.reload()", page)
            self.assertIn("data-live", page)
        # 日常操作（URL指定録画）は録画中タブ上部、他タブには出ない
        self.assertIn("URLを指定して録画", pages["active"])
        self.assertIn('action="/start"', pages["active"])
        for key in ("library", "watch", "settings"):
            self.assertNotIn('action="/start"', pages[key])
        # ライブラリの検索・待機追加・設定表示は各タブだけ
        self.assertIn('name="q"', pages["library"])
        self.assertNotIn('name="q"', pages["active"])
        self.assertIn('action="/watch/add"', pages["watch"])
        self.assertIn("自動追加を", pages["watch"])
        self.assertNotIn('action="/watch/add"', pages["settings"])
        self.assertIn('<dl class="settings">', pages["settings"])
        self.assertNotIn('<dl class="settings">', pages["active"])
        # 既定・不正なタブは録画中、絞り込みだけの旧URLはライブラリ
        self.assertIn('id="panel-active"', recorderd.render_page(""))
        self.assertIn('id="panel-active"',
                      recorderd.render_page("", {"tab": "bogus"}))
        self.assertIn('id="panel-library"',
                      recorderd.render_page("", {"fav": "1"}))

    def test_tab_preserved_in_form_returns_and_search(self):
        self.m.watch_add("chaturbate:tabcarol")
        relpath = self._make_recording("chaturbate:tabdave")
        self.m.set_favorite(relpath, True)
        with self.m.lock:
            self.m.stopped_recordings = [{
                "streamer": "chaturbate:tabeve", "source": "manual",
                "stopped_at": time.time(), "reason": "manual"}]
        active = recorderd.render_page("", {"tab": "active"})
        # 開始・再開系フォームは録画中タブへ戻る。停止記録は他タブの
        # タブ表示からも気づける
        self.assertIn('name="next" value="/?tab=active"', active)
        self.assertIn("停止記録1件", active)
        watch = recorderd.render_page("", {"tab": "watch"})
        self.assertIn('name="next" value="/?tab=watch"', watch)
        self.assertNotIn('name="next" value="/?tab=active"', watch)
        library = recorderd.render_page(
            "", {"tab": "library", "fav": "1", "sort": "size"})
        # 検索フォームは tab=library を送り、リセットもライブラリに留まる
        self.assertIn('<input type="hidden" name="tab" value="library">',
                      library)
        self.assertIn('<a href="/?tab=library">リセット</a>', library)
        # お気に入り・削除の戻り先はタブと絞り込み条件を保つ
        self.assertIn("tab=library", library)
        self.assertIn("fav=1", library)
        self.assertIn("sort=size", library)
        self.assertIn(relpath.split("/")[1], library)

    def test_mobile_card_markup(self):
        self.m.watch_add("chaturbate:mobfrank")
        self.m.history = [{"streamer": "chaturbate:mobgrace",
                           "started": time.time() - 600,
                           "ended": time.time(), "rc": 0}]
        with self.m.lock:
            self.m.stopped_recordings = [{
                "streamer": "chaturbate:mobheidi", "source": "manual",
                "stopped_at": time.time(), "reason": "manual"}]
        active = recorderd.render_page("", {"tab": "active"})
        watch = recorderd.render_page("", {"tab": "watch"})
        for page in (active, watch):
            self.assertIn("@media (max-width:640px)", page)
            self.assertIn("table.responsive", page)
            self.assertIn("attr(data-label)", page)
            self.assertIn("minmax(min(270px,100%),1fr)", page)
            self.assertIn("min-height:44px", page)
        # 停止記録・最近終わった録画（録画中タブ）・待機リストの各セルに
        # モバイル用ラベルが付く
        self.assertIn('data-label="理由"', active)
        self.assertIn("最近終わった録画", active)
        self.assertIn('data-label="結果"', active)
        self.assertIn('data-label="待機"', watch)
        self.assertIn('data-label="状態"', watch)
        self.assertIn('data-label="最終確認"', watch)
        # 最近終わった録画はライブラリには出ない
        library = recorderd.render_page("", {"tab": "library"})
        self.assertNotIn("最近終わった録画", library)
        # stealeam ヘッダー（ワードマーク・RECランプ・状態サマリ）と
        # 入力ラベル。量産型の青配色に戻っていないことも見る
        self.assertIn("<title>stealeam</title>", active)
        self.assertIn('class="wordmark">stealeam', active)
        self.assertIn("● REC", active)
        self.assertIn('<label for="record-url">', active)
        self.assertIn('<label for="watch-target">', watch)
        self.assertNotIn("#2b5ea7", active)
        self.assertNotIn("linear-gradient", active)

    def test_settings_tab_shows_values_without_secrets(self):
        secret = "dummy-secret-value-must-not-appear"
        orig_password = recorderd.WEB_PASSWORD
        orig_conf = dict(recorderd.CONF)
        recorderd.WEB_PASSWORD = secret
        recorderd.CONF.update({
            "WEB_PASSWORD": secret,
            "COOKIES": "/secret/path/cookies-" + secret + ".txt",
            "RETENTION_DAYS": "45",
            "MAX_DISK_PCT": "90",
        })
        try:
            page = recorderd.render_page("", {"tab": "settings"})
        finally:
            recorderd.WEB_PASSWORD = orig_password
            recorderd.CONF.clear()
            recorderd.CONF.update(orig_conf)
        self.assertNotIn(secret, page)
        self.assertNotIn("WEB_PASSWORD", page)
        self.assertNotIn("cookies-", page)
        # 読み取り専用表示と変更方法の案内
        self.assertIn("設定（読み取り専用）", page)
        self.assertIn(recorderd.CONF_PATH, page)
        self.assertIn(recorderd.BASE_DIR, page)
        self.assertIn("同時録画上限", page)
        self.assertIn("%d件" % recorderd.MAX_CONCURRENT, page)
        self.assertIn("45日", page)       # 設定ファイルの保持日数
        self.assertIn("90%", page)        # 設定ファイルのディスク上限
        self.assertIn("%d秒ごと" % recorderd.POLL_INTERVAL, page)
        self.assertIn("ディスク使用量", page)
        self.assertIn("再起動", page)
        self.assertIn("秘密の設定はここに表示しない", page)
