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
        # Generic (unsupported-site) URLs are refused unless enabled.
        self.assertIsNone(recorderd.streamer_from_input("https://example.com/alice/"))
        orig = recorderd.ALLOW_GENERIC_URLS
        recorderd.ALLOW_GENERIC_URLS = True
        try:
            self.assertTrue(recorderd.streamer_from_input(
                "https://example.com/alice/").startswith("generic:"))
        finally:
            recorderd.ALLOW_GENERIC_URLS = orig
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
    def _fake_proc(self, root, pid, args, start_ticks=1000, uid=None,
                   status=True):
        if uid is None:
            uid = os.getuid()
        d = os.path.join(root, str(pid))
        os.makedirs(d)
        with open(os.path.join(d, "cmdline"), "wb") as f:
            f.write(b"\0".join(a.encode() for a in args) + b"\0")
        # stat: pid (comm) state ppid pgrp ... starttime は第22フィールド
        fields = ["S", "1", str(pid)] + ["0"] * 16 + [str(start_ticks)]
        with open(os.path.join(d, "stat"), "w") as f:
            f.write("%d (bash) %s\n" % (pid, " ".join(fields)))
        if status:
            with open(os.path.join(d, "status"), "w") as f:
                f.write("Uid:\t%d\t%d\t%d\t%d\n" % (uid, uid, uid, uid))

    def test_scan_ignores_other_users_and_unreadable_uid(self):
        root = tempfile.mkdtemp(dir=_TMP, prefix="proc-uid-")
        with open(os.path.join(root, "stat"), "w") as f:
            f.write("btime 1700000000\n")
        me = os.getuid()
        self._fake_proc(root, 201, ["bash", "/opt/stealeam/record.sh",
                                    "https://chaturbate.com/mine/"])
        self._fake_proc(root, 202, ["bash", "/opt/stealeam/record.sh",
                                    "https://chaturbate.com/theirs/"],
                        uid=me + 1)
        self._fake_proc(root, 203, ["bash", "/opt/stealeam/record.sh",
                                    "https://chaturbate.com/nostatus/"],
                        status=False)
        found = recorderd.scan_record_processes(proc_root=root)
        self.assertEqual([p["streamer"] for p in found], ["chaturbate:mine"])
        self.assertEqual(found[0]["uid"], me)
        # An explicit uid selects that user's processes only.
        other = recorderd.scan_record_processes(proc_root=root, uid=me + 1)
        self.assertEqual([p["streamer"] for p in other], ["chaturbate:theirs"])

    def test_scan_still_identifies_generic_recordings(self):
        # Detection (concurrency count / listing) must see SSH-started
        # generic recordings even while generic starts are disabled.
        root = tempfile.mkdtemp(dir=_TMP, prefix="proc-gen-")
        self._fake_proc(root, 301, ["bash", "/opt/stealeam/record.sh",
                                    "https://example.com/live/x"])
        self.assertFalse(recorderd.ALLOW_GENERIC_URLS)
        found = recorderd.scan_record_processes(proc_root=root)
        self.assertEqual(len(found), 1)
        self.assertTrue(found[0]["streamer"].startswith("generic:"))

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
        self.assertIn("ALLOW_GENERIC_URLS", page)


class TestSecurityHardening(unittest.TestCase):
    """Regression tests for the 2026-12-25 security audit fixes."""

    def setUp(self):
        for path in (recorderd.WATCHLIST_FILE, recorderd.WATCH_DISABLED_FILE,
                     recorderd.AUTO_WATCH_FILE, recorderd.STOPPED_RECORDINGS_FILE):
            if os.path.exists(path):
                os.remove(path)
        self.m = recorderd.Manager()

    def tearDown(self):
        for name in list(self.m.active):
            self.m.stop_recording(name)
        wait_until(lambda: not self.m.active)

    # --- M1: generic provider disabled by default -------------------------
    def test_generic_start_refused_by_default(self):
        self.assertFalse(recorderd.ALLOW_GENERIC_URLS)
        key = recorderd.providers.parse_channel_input(
            "https://example.com/live/x", allow_generic=True).key
        ok, msg = self.m.start_recording(
            key, "manual", url="https://example.com/live/x")
        self.assertFalse(ok)
        self.assertIn("ALLOW_GENERIC_URLS", msg)
        # Resume of a stored generic entry (no URL argument) is refused too.
        ok, _ = self.m.start_recording(key, "resume")
        self.assertFalse(ok)
        self.assertEqual(self.m.active, {})

    def test_known_key_with_foreign_url_refused(self):
        ok, _ = self.m.start_recording(
            "chaturbate:alice", "manual", url="https://evil.example/stream")
        self.assertFalse(ok)
        ok, _ = self.m.start_recording(
            "chaturbate:alice", "manual",
            url="https://www.twitch.tv/alice")
        self.assertFalse(ok)
        ok, _ = self.m.start_recording(
            "chaturbate:alice", "manual", url="https://chaturbate.com/alice/")
        self.assertTrue(ok)

    def test_generic_start_allowed_when_enabled(self):
        orig = recorderd.ALLOW_GENERIC_URLS
        recorderd.ALLOW_GENERIC_URLS = True
        try:
            url = "https://example.com/live/enabled"
            key = recorderd.streamer_from_input(url)
            self.assertTrue(key.startswith("generic:"))
            ok, msg = self.m.start_recording(key, "manual", url=url)
            self.assertTrue(ok, msg)
        finally:
            recorderd.ALLOW_GENERIC_URLS = orig

    def test_record_sh_refuses_generic_url(self):
        script = os.path.join(os.path.dirname(__file__), "..",
                              "scripts", "record.sh")
        tmp = tempfile.mkdtemp(dir=_TMP, prefix="recsh-")
        conf = os.path.join(tmp, "stealeam.conf")
        with open(conf, "w") as f:
            f.write("BASE_DIR=%s\n" % os.path.join(tmp, "rec"))
        env = dict(os.environ, RECORDER_CONF=conf)
        env.pop("ALLOW_GENERIC_URLS", None)
        for args in (["https://example.com/live/x"],
                     ["--channel-key", "chaturbate:alice",
                      "https://example.com/live/x"]):
            out = subprocess.run(["bash", script] + args, env=env,
                                 stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, timeout=60)
            self.assertEqual(out.returncode, 2, out.stdout.decode())
        # Refused before any recording directory is created.
        self.assertFalse(os.path.exists(os.path.join(tmp, "rec")))
        out = subprocess.run(["bash", script, "https://example.com/live/x"],
                             env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, timeout=60)
        self.assertIn("ALLOW_GENERIC_URLS", out.stdout.decode())

    # --- L6: password not in the environment ------------------------------
    def test_password_removed_from_environment(self):
        self.assertEqual(recorderd.WEB_PASSWORD, "test-password")
        self.assertNotIn("WEB_PASSWORD", os.environ)

    def test_child_env_never_carries_password(self):
        os.environ["WEB_PASSWORD"] = "leak-check"  # e.g. re-added by a library
        try:
            env = recorderd.child_env()
        finally:
            os.environ.pop("WEB_PASSWORD", None)
        self.assertNotIn("WEB_PASSWORD", env)
        self.assertEqual(env["RECORDER_CONF"], recorderd.CONF_PATH)

    def test_spawned_recorder_has_no_password(self):
        dump = os.path.join(_TMP, "child-env.txt")
        if os.path.exists(dump):
            os.remove(dump)
        script = os.path.join(_TMP, "env-dump-record.sh")
        with open(script, "w") as f:
            f.write('#!/usr/bin/env bash\nenv > "%s"\n' % dump)
        os.chmod(script, 0o755)
        orig = recorderd.RECORD_SCRIPT
        recorderd.RECORD_SCRIPT = script
        try:
            ok, msg = self.m.start_recording("chaturbate:envcheck", "manual")
            self.assertTrue(ok, msg)
            self.assertTrue(wait_until(
                lambda: os.path.exists(dump) and os.path.getsize(dump) > 0))
            wait_until(lambda: not self.m.active)
        finally:
            recorderd.RECORD_SCRIPT = orig
        with open(dump) as f:
            content = f.read()
        self.assertNotIn("WEB_PASSWORD", content)
        self.assertNotIn("test-password", content)

    # --- M4: bind policy --------------------------------------------------
    def test_bind_policy(self):
        policy = recorderd.check_bind_policy
        for host in ("127.0.0.1", "127.0.0.2", "::1", "localhost"):
            self.assertEqual(policy(host, "", "", False), (False, None), host)
        for host in ("0.0.0.0", "", "::", "192.168.1.5", "100.64.0.1"):
            use_tls, err = policy(host, "", "", False)
            self.assertFalse(use_tls)
            self.assertIsNotNone(err, host)
            self.assertEqual(policy(host, "", "", True), (False, None), host)
            self.assertEqual(policy(host, "/c.pem", "/k.pem", False),
                             (True, None), host)
        # Half a TLS config is always an error, even on loopback.
        self.assertIsNotNone(policy("127.0.0.1", "/c.pem", "", False)[1])
        self.assertIsNotNone(policy("0.0.0.0", "", "/k.pem", True)[1])

    def _with_web(self, **overrides):
        names = ("WEB_HOST", "WEB_TLS_CERT", "WEB_TLS_KEY",
                 "WEB_ALLOW_PLAINTEXT", "WEB_PORT")
        saved = {n: getattr(recorderd, n) for n in names}
        for n, v in overrides.items():
            setattr(recorderd, n, v)
        return saved

    def _restore_web(self, saved):
        for n, v in saved.items():
            setattr(recorderd, n, v)

    def test_main_refuses_plaintext_non_loopback(self):
        cases = [
            dict(WEB_HOST="0.0.0.0", WEB_TLS_CERT="", WEB_TLS_KEY="",
                 WEB_ALLOW_PLAINTEXT=False),
            dict(WEB_HOST="127.0.0.1", WEB_TLS_CERT="/x.pem", WEB_TLS_KEY="",
                 WEB_ALLOW_PLAINTEXT=False),
            dict(WEB_HOST="0.0.0.0",
                 WEB_TLS_CERT=os.path.join(_TMP, "missing-cert.pem"),
                 WEB_TLS_KEY=os.path.join(_TMP, "missing-key.pem"),
                 WEB_ALLOW_PLAINTEXT=False),
        ]
        for case in cases:
            saved = self._with_web(**case)
            try:
                # Returns before binding a socket or starting threads.
                self.assertEqual(recorderd.main(), recorderd.EXIT_CONFIG, case)
            finally:
                self._restore_web(saved)

    # --- M3: header timeout / connection limit ----------------------------
    def _serve(self, **kwargs):
        import threading
        server = recorderd.LimitedHTTPServer(
            ("127.0.0.1", 0), recorderd.Handler, **kwargs)
        thread = threading.Thread(target=server.serve_forever,
                                  kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def test_idle_connection_closed_by_header_timeout(self):
        import socket
        orig = recorderd.Handler.timeout
        recorderd.Handler.timeout = 1
        try:
            server = self._serve(max_connections=4)
            s = socket.create_connection(server.server_address, timeout=10)
            started = time.time()
            data = s.recv(1024)  # send nothing; server must give up
            elapsed = time.time() - started
            s.close()
        finally:
            recorderd.Handler.timeout = orig
        self.assertEqual(data, b"")
        self.assertLess(elapsed, 8)

    def test_connection_limit_rejects_extra_connections(self):
        import socket
        server = self._serve(max_connections=1)
        first = socket.create_connection(server.server_address, timeout=10)
        time.sleep(0.3)  # let the first connection take the only slot
        second = socket.create_connection(server.server_address, timeout=10)
        try:
            data = second.recv(1024)
        except ConnectionResetError:
            data = b""
        second.close()
        self.assertEqual(data, b"")
        # The first connection is still served normally (401, no auth).
        first.sendall(b"GET / HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
        reply = first.recv(1024)
        first.close()
        self.assertTrue(reply.startswith(b"HTTP/1.0 401"), reply[:40])
        # The slot is released afterwards.
        self.assertTrue(wait_until(lambda: server._conn_sem.acquire(blocking=False)))
        server._conn_sem.release()

    def test_tls_server(self):
        import shutil
        import socket
        import ssl
        openssl = shutil.which("openssl")
        if not openssl:
            self.skipTest("openssl CLI not available to make a test certificate")
        tmp = tempfile.mkdtemp(dir=_TMP, prefix="tls-")
        cert = os.path.join(tmp, "cert.pem")
        key = os.path.join(tmp, "key.pem")
        out = subprocess.run(
            [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
             "-keyout", key, "-out", cert, "-days", "1",
             "-subj", "/CN=localhost"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
        if out.returncode != 0:
            self.skipTest("openssl could not create a certificate")
        server = self._serve(max_connections=4,
                             ssl_context=recorderd.make_tls_context(cert, key),
                             handshake_timeout=5)
        client_ctx = ssl.create_default_context()
        client_ctx.check_hostname = False
        client_ctx.verify_mode = ssl.CERT_NONE
        raw = socket.create_connection(server.server_address, timeout=10)
        with client_ctx.wrap_socket(raw, server_hostname="localhost") as s:
            s.sendall(b"GET / HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
            reply = s.recv(1024)
        self.assertTrue(reply.startswith(b"HTTP/1.0 401"), reply[:40])
        # A plain-HTTP client gets no HTTP response from the TLS port.
        raw = socket.create_connection(server.server_address, timeout=10)
        raw.sendall(b"GET / HTTP/1.0\r\n\r\n")
        try:
            reply = raw.recv(1024)
        except ConnectionResetError:
            reply = b""
        raw.close()
        self.assertFalse(reply.startswith(b"HTTP/"))


def _basic_auth_header():
    import base64
    token = base64.b64encode(
        ("%s:%s" % (recorderd.WEB_USER, recorderd.WEB_PASSWORD)).encode())
    return "Basic " + token.decode()


class TestHttpDeadlines(unittest.TestCase):
    """M3: the header timeout is a TOTAL receive deadline (slowloris), while
    authenticated response bodies (/media Range, /live) are not cut by it."""

    HEADER_TIMEOUT = 1

    def setUp(self):
        self._orig_timeout = recorderd.Handler.timeout
        recorderd.Handler.timeout = self.HEADER_TIMEOUT
        self.addCleanup(setattr, recorderd.Handler, "timeout",
                        self._orig_timeout)

    def _serve(self, **kwargs):
        import threading
        kwargs.setdefault("max_connections", 8)
        server = recorderd.LimitedHTTPServer(
            ("127.0.0.1", 0), recorderd.Handler, **kwargs)
        thread = threading.Thread(target=server.serve_forever,
                                  kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def _trickle_until_closed(self, sock, first, limit=8.0):
        """Send `first`, then one byte every 0.2s.  Returns (elapsed, data
        received before the server closed)."""
        import socket
        sock.sendall(first)
        sock.settimeout(0.2)
        started = time.time()
        received = b""
        while time.time() - started < limit:
            try:
                sock.sendall(b"a")
            except (BrokenPipeError, ConnectionResetError):
                break
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                continue
            except ConnectionResetError:
                break
            if not chunk:
                break
            received += chunk
        return time.time() - started, received

    def test_trickled_headers_hit_total_deadline(self):
        import socket
        server = self._serve()
        s = socket.create_connection(server.server_address, timeout=10)
        self.addCleanup(s.close)
        # Each byte arrives well within the per-recv timeout (1s), so only
        # a total deadline can end this.
        elapsed, received = self._trickle_until_closed(
            s, b"GET / HTTP/1.1\r\nHost: x\r\nAuthorization: "
               + _basic_auth_header().encode() + b"\r\nX-Slow: ")
        self.assertLess(elapsed, 5, "slowloris connection was not closed")
        # Partial headers must not be processed (no response at all).
        self.assertEqual(received, b"")

    def test_trickled_post_body_hits_total_deadline(self):
        import socket
        server = self._serve()
        s = socket.create_connection(server.server_address, timeout=10)
        self.addCleanup(s.close)
        elapsed, received = self._trickle_until_closed(
            s, b"POST /progress HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: "
               + _basic_auth_header().encode()
               + b"\r\nContent-Length: 4000\r\n\r\n")
        self.assertLess(elapsed, 5, "slow POST body was not cut off")
        self.assertEqual(received, b"")

    def test_negative_content_length_rejected(self):
        import http.client
        server = self._serve()
        conn = http.client.HTTPConnection(*server.server_address, timeout=10)
        self.addCleanup(conn.close)
        conn.putrequest("POST", "/progress")
        conn.putheader("Authorization", _basic_auth_header())
        conn.putheader("Content-Length", "-1")
        conn.endheaders()
        resp = conn.getresponse()
        self.assertEqual(resp.status, 400)

    def test_expire_deadlines_shuts_down_socket(self):
        import socket

        class Stub:
            deadline_expired = False

        server = self._serve()
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        stub = Stub()
        server.arm_deadline(a, 30, stub)
        self.assertEqual(server.expire_deadlines(now=time.monotonic()), 0)
        server.disarm_deadline(a)
        self.assertEqual(server.expire_deadlines(now=time.monotonic() + 60), 0)
        server.arm_deadline(a, 30, stub)
        self.assertEqual(server.expire_deadlines(now=time.monotonic() + 60), 1)
        self.assertTrue(stub.deadline_expired)
        b.settimeout(2)
        self.assertEqual(b.recv(10), b"")

    def test_media_range_stream_survives_pause_beyond_header_timeout(self):
        import http.client
        directory = os.path.join(recorderd.BASE_DIR, "chaturbate__streamcheck")
        os.makedirs(directory, exist_ok=True)
        name = "2026-12-25_0000_streamcheck.mp4"
        size = 24 * 1024 * 1024  # larger than loopback socket buffers
        with open(os.path.join(directory, name), "wb") as f:
            f.write(os.urandom(1024) * (size // 1024))
        server = self._serve()
        conn = http.client.HTTPConnection(*server.server_address, timeout=30)
        self.addCleanup(conn.close)
        conn.request("GET", "/media/chaturbate__streamcheck/" + name,
                     headers={"Authorization": _basic_auth_header(),
                              "Range": "bytes=0-"})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 206)
        first = resp.read(64 * 1024)
        # Like a paused <video>: stop reading for well over the header
        # timeout (and the deadline watchdog interval).
        time.sleep(self.HEADER_TIMEOUT * 2.5)
        rest = resp.read()
        self.assertEqual(len(first) + len(rest), size)
        # A follow-up request is served normally (the server speaks
        # HTTP/1.0, so http.client transparently reconnects).
        conn.request("GET", "/media/chaturbate__streamcheck/" + name,
                     headers={"Authorization": _basic_auth_header(),
                              "Range": "bytes=0-99"})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 206)
        self.assertEqual(len(resp.read()), 100)

    def test_connection_released_after_response(self):
        import socket
        server = self._serve()
        s = socket.create_connection(server.server_address, timeout=10)
        self.addCleanup(s.close)
        s.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        reply = b""
        while b"\r\n\r\n" not in reply:
            reply += s.recv(4096)
        self.assertIn(b" 401 ", reply.split(b"\r\n", 1)[0])
        started = time.time()
        while s.recv(4096):  # drain the 401 body, then wait for the close
            pass
        self.assertLess(time.time() - started, 5)

    def test_live_stream_not_cut_by_header_timeout(self):
        import http.client
        import threading
        path = os.path.join(_TMP, "live-deadline.ts")
        with open(path, "wb") as f:
            f.write(b"x" * 1000)
        streamer = "chaturbate:livedeadline"
        recorderd.MANAGER.active_all = lambda: [
            {"streamer": streamer, "path": path}]
        self.addCleanup(delattr, recorderd.MANAGER, "active_all")
        orig_open = recorderd.open_live_stream
        gap = self.HEADER_TIMEOUT * 2.5

        def fake_open_live_stream(p, from_start=False, still_recording=None):
            # Output with a gap longer than the header timeout, like a
            # live encoder waiting for the next fragment.
            proc = subprocess.Popen(
                ["sh", "-c", "printf AAAA; sleep %s; printf BBBB" % gap],
                stdout=subprocess.PIPE)
            return proc, threading.Event(), None

        recorderd.open_live_stream = fake_open_live_stream
        self.addCleanup(setattr, recorderd, "open_live_stream", orig_open)
        server = self._serve()
        conn = http.client.HTTPConnection(*server.server_address, timeout=30)
        self.addCleanup(conn.close)
        conn.request("GET", "/live/" + streamer,
                     headers={"Authorization": _basic_auth_header()})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.read(), b"AAAABBBB")


_FAKE_DF = r'''#!/usr/bin/env bash
# Test stand-in for "df -P -B1 -- DIR" (arguments ignored).
total=$FAKE_DF_TOTAL
if [ -n "${FAKE_DF_STATIC_USED:-}" ]; then
  used=$FAKE_DF_STATIC_USED
else
  used=$(( ${FAKE_DF_OTHER:-0} + $(du -sb "$FAKE_DF_DIR" | cut -f1) ))
fi
avail=$(( total - used ))
pct=$(( (used * 100 + total - 1) / total ))
echo "Filesystem 1-blocks Used Available Capacity Mounted on"
echo "fake $total $used $avail ${pct}% /fake"
'''


class TestCleanupSafety(unittest.TestCase):
    """M2: cleanup.sh data-loss guards (disk usage measured by a fake df)."""

    MB = 1000 * 1000

    def setUp(self):
        self.root = tempfile.mkdtemp(dir=_TMP, prefix="cleanup-safety-")
        self.base = os.path.join(self.root, "rec")
        self.state = os.path.join(self.root, "state")
        os.makedirs(self.base)
        os.makedirs(self.state)
        self.favorites = os.path.join(self.state, "favorites.txt")
        with open(self.favorites, "w") as f:
            f.write("# favorites\n")
        self.bin = os.path.join(self.root, "bin")
        os.makedirs(self.bin)
        fake_df = os.path.join(self.bin, "df")
        with open(fake_df, "w") as f:
            f.write(_FAKE_DF)
        os.chmod(fake_df, 0o755)
        self.held = []
        self.addCleanup(lambda: [f.close() for f in self.held])

    def _file(self, rel, age_days, size=None):
        path = os.path.join(self.base, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"x" * (size or self.MB))
        t = time.time() - age_days * 86400
        os.utime(path, (t, t))
        return path

    def _run(self, max_pct, total, extra_env=None, **conf):
        conf_path = os.path.join(self.root, "stealeam.conf")
        values = dict(BASE_DIR=self.base, STATE_DIR=self.state,
                      FAVORITES_FILE=self.favorites, RETENTION_DAYS=30,
                      MAX_DISK_PCT=max_pct)
        values.update(conf)
        with open(conf_path, "w") as f:
            for k, v in values.items():
                f.write("%s=%s\n" % (k, v))
        env = dict(os.environ, RECORDER_CONF=conf_path,
                   PATH=self.bin + os.pathsep + os.environ["PATH"],
                   FAKE_DF_TOTAL=str(total), FAKE_DF_DIR=self.base)
        env.update(extra_env or {})
        script = os.path.join(os.path.dirname(__file__), "..",
                              "scripts", "cleanup.sh")
        out = subprocess.run(["bash", script], env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             timeout=60)
        return out.returncode, out.stdout.decode("utf-8", "replace")

    def _hold_session_lock(self, directory, age_days):
        import fcntl
        lock = os.path.join(self.base, directory, ".record.lock")
        os.makedirs(os.path.dirname(lock), exist_ok=True)
        f = open(lock, "a")
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        self.held.append(f)
        t = time.time() - age_days * 86400
        os.utime(lock, (t, t))
        return lock

    def _scenario(self):
        files = {
            "open": self._file("chaturbate__d/open.mp4", 40),
            "ancient": self._file("chaturbate__a/ancient.mp4", 40),
            "old1": self._file("chaturbate__a/old1.mp4", 5),
            "fav": self._file("chaturbate__a/fav.mp4", 4),
            "older": self._file("chaturbate__b/older.mp4", 3.5),
            "old3": self._file("chaturbate__a/old3.mp4", 3),
            "seg1": self._file("chaturbate__b/seg1.mp4", 2),
            "recent": self._file("chaturbate__c/recent.mp4", 0),
        }
        with open(self.favorites, "a") as f:
            f.write("chaturbate__a/fav.mp4\n")
        self.held.append(open(files["open"], "rb"))  # e.g. being played
        self._hold_session_lock("chaturbate__b", 2.5)  # recording since 2.5d
        return files

    def test_disk_cleanup_respects_guards(self):
        files = self._scenario()
        # After retention: 7 MB of recordings on a 10 MB disk (70%).  Under
        # 55% needs two deletions; eligible oldest-first are old1, older.
        rc, out = self._run(55, 10 * self.MB)
        self.assertEqual(rc, 0, out)
        gone = {k for k, p in files.items() if not os.path.exists(p)}
        self.assertEqual(gone, {"ancient", "old1", "older"}, out)
        self.assertIn("keep open (retention)", out)
        self.assertIn("keep favorite (disk)", out)
        self.assertIn("keep current recording session (disk)", out)

    def test_session_lock_detected_without_proc_visibility(self):
        # Docker: the cleanup container cannot see the recorder's /proc,
        # but the flock on .record.lock is still visible.
        files = self._scenario()
        empty_proc = os.path.join(self.root, "empty-proc")
        os.makedirs(empty_proc)
        rc, out = self._run(55, 10 * self.MB,
                            extra_env={"STEALEAM_TEST_PROC_ROOT": empty_proc})
        self.assertEqual(rc, 0, out)
        self.assertTrue(os.path.exists(files["seg1"]), out)
        self.assertIn("keep current recording session (disk)", out)

    def test_refuses_when_pressure_is_not_from_recordings(self):
        files = [self._file("chaturbate__a/f%d.mp4" % i, 5 - i)
                 for i in range(5)]
        # 90 MB of something else + 5 MB of recordings on 100 MB: even
        # deleting every recording cannot get under 85%.
        rc, out = self._run(85, 100 * self.MB,
                            extra_env={"FAKE_DF_OTHER": str(90 * self.MB)})
        self.assertEqual(rc, 0, out)
        self.assertTrue(all(os.path.exists(p) for p in files), out)
        self.assertIn("Refusing to delete", out)

    def test_stops_when_usage_does_not_drop(self):
        files = [self._file("chaturbate__a/f%d.mp4" % i, 6 - i)
                 for i in range(6)]
        rc, out = self._run(85, 10 * self.MB,
                            extra_env={"FAKE_DF_STATIC_USED": str(9 * self.MB)})
        self.assertEqual(rc, 0, out)
        self.assertEqual(sum(os.path.exists(p) for p in files), 3, out)
        self.assertIn("did not decrease", out)

    def test_per_run_deletion_cap(self):
        files = [self._file("chaturbate__a/f%d.mp4" % i, 6 - i)
                 for i in range(6)]
        rc, out = self._run(30, 10 * self.MB, CLEANUP_MAX_DELETE=1)
        self.assertEqual(rc, 0, out)
        self.assertEqual(sum(os.path.exists(p) for p in files), 5, out)
        self.assertIn("deletion cap reached", out)
        rc, out = self._run(30, 10 * self.MB, CLEANUP_MAX_DELETE=0)
        self.assertEqual(sum(os.path.exists(p) for p in files), 5, out)
        self.assertIn("disabled", out)

    def test_scan_failure_deletes_nothing(self):
        old = self._file("chaturbate__a/ancient.mp4", 40)
        rc, out = self._run(0, 10 * self.MB, extra_env={
            "STEALEAM_TEST_PROC_ROOT": os.path.join(self.root, "missing")})
        self.assertNotEqual(rc, 0, out)
        self.assertTrue(os.path.exists(old), out)
        self.assertIn("refusing to delete anything", out)

    def test_unreadable_favorites_deletes_nothing(self):
        if os.getuid() == 0:
            self.skipTest("root can read any file")
        old = self._file("chaturbate__a/ancient.mp4", 40)
        os.chmod(self.favorites, 0)
        self.addCleanup(os.chmod, self.favorites, 0o600)
        rc, out = self._run(0, 10 * self.MB)
        self.assertNotEqual(rc, 0, out)
        self.assertTrue(os.path.exists(old), out)


class TestRecordShEnvironment(unittest.TestCase):
    """L6 + M1: record.sh drops WEB_PASSWORD before spawning yt-dlp, and
    generic URLs still work when explicitly enabled."""

    def test_password_not_passed_to_ytdlp_and_generic_opt_in_works(self):
        tmp = tempfile.mkdtemp(dir=_TMP, prefix="recsh-env-")
        dump = os.path.join(tmp, "ytdlp-env.txt")
        fake_ytdlp = os.path.join(tmp, "yt-dlp")
        with open(fake_ytdlp, "w") as f:
            f.write('#!/usr/bin/env bash\nenv > "%s"\nexit 1\n' % dump)
        os.chmod(fake_ytdlp, 0o755)
        conf = os.path.join(tmp, "stealeam.conf")
        with open(conf, "w") as f:
            f.write("BASE_DIR=%s\nYTDLP=%s\nRECONNECT_MAX=0\n"
                    "ALLOW_GENERIC_URLS=1\n"
                    % (os.path.join(tmp, "rec"), fake_ytdlp))
        env = dict(os.environ, RECORDER_CONF=conf,
                   WEB_PASSWORD="must-not-leak")
        script = os.path.join(os.path.dirname(__file__), "..",
                              "scripts", "record.sh")
        # Literal public IP: passes the URL boundary check without DNS.
        out = subprocess.run(["bash", script, "https://1.1.1.1/live/x"],
                             env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, timeout=60)
        self.assertTrue(os.path.exists(dump), out.stdout.decode())
        with open(dump) as f:
            content = f.read()
        self.assertNotIn("WEB_PASSWORD", content)
        self.assertNotIn("must-not-leak", content)


# --- 2026-12-25 audit, Low items ---------------------------------------------
class _ServerMixin:
    def _serve(self, **kwargs):
        import threading
        kwargs.setdefault("max_connections", 8)
        server = recorderd.LimitedHTTPServer(
            ("127.0.0.1", 0), recorderd.Handler, **kwargs)
        thread = threading.Thread(target=server.serve_forever,
                                  kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def _request(self, server, method, path, host=None, auth=None,
                 body=None):
        """auth: None=正しい資格情報、False=付けない、文字列=その値。"""
        import http.client
        conn = http.client.HTTPConnection(*server.server_address, timeout=15)
        self.addCleanup(conn.close)
        conn.putrequest(method, path, skip_host=host is not None,
                        skip_accept_encoding=True)
        if host is not None:
            conn.putheader("Host", host)
        if auth is None:
            conn.putheader("Authorization", _basic_auth_header())
        elif auth:
            conn.putheader("Authorization", auth)
        if body is not None:
            data = body.encode()
            conn.putheader("Content-Type", "application/x-www-form-urlencoded")
            conn.putheader("Content-Length", str(len(data)))
            conn.endheaders(data)
        else:
            conn.endheaders()
        resp = conn.getresponse()
        return resp, resp.read()

    def _fresh_limiter(self, max_failures=10, window=300):
        orig = recorderd.AUTH_LIMITER
        recorderd.AUTH_LIMITER = recorderd.AuthRateLimiter(max_failures, window)
        self.addCleanup(setattr, recorderd, "AUTH_LIMITER", orig)
        return recorderd.AUTH_LIMITER


def _bad_auth(password="wrong-password"):
    import base64
    return "Basic " + base64.b64encode(
        ("%s:%s" % (recorderd.WEB_USER, password)).encode()).decode()


class TestSecurityHeaders(_ServerMixin, unittest.TestCase):
    """L3: security headers and a nonce-based CSP on every response."""

    def setUp(self):
        self._fresh_limiter()

    def test_page_has_nonce_csp_matching_scripts(self):
        import re
        server = self._serve()
        resp, body = self._request(server, "GET", "/")
        self.assertEqual(resp.status, 200)
        csp = resp.getheader("Content-Security-Policy")
        self.assertIsNotNone(csp)
        nonce = re.search(r"'nonce-([A-Za-z0-9_-]+)'", csp).group(1)
        page = body.decode("utf-8")
        self.assertEqual(page.count('<script nonce="%s">' % nonce), 2)
        self.assertNotIn("<script>", page)
        script_src = re.search(r"script-src ([^;]*)", csp).group(1)
        self.assertNotIn("unsafe-inline", script_src)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("base-uri 'none'", csp)
        self.assertIn("form-action 'self'", csp)
        # Inline event handlers would be blocked by this CSP.
        self.assertNotIn("onsubmit=", page)
        self.assertNotIn("onclick=", page)
        self.assertEqual(resp.getheader("X-Frame-Options"), "DENY")
        self.assertEqual(resp.getheader("X-Content-Type-Options"), "nosniff")
        self.assertEqual(resp.getheader("Referrer-Policy"), "no-referrer")
        self.assertEqual(resp.getheader("Cache-Control"), "no-store")
        self.assertEqual(resp.getheader("Cross-Origin-Resource-Policy"),
                         "same-origin")
        # One CSP header only (the default one is not added on top).
        self.assertEqual(len(resp.msg.get_all("Content-Security-Policy")), 1)
        self.assertNotIn("Python", resp.getheader("Server") or "")
        # A new nonce for every response.
        resp2, _ = self._request(server, "GET", "/")
        self.assertNotEqual(csp, resp2.getheader("Content-Security-Policy"))

    def test_error_and_api_responses_get_deny_all_csp(self):
        server = self._serve()
        for path, auth, status in (("/", False, 401),
                                   ("/nope", None, 404),
                                   ("/api/status", None, 200)):
            resp, _ = self._request(server, "GET", path, auth=auth)
            self.assertEqual(resp.status, status, path)
            csp = resp.getheader("Content-Security-Policy") or ""
            self.assertIn("default-src 'none'", csp, path)
            self.assertIn("frame-ancestors 'none'", csp, path)
            self.assertEqual(resp.getheader("X-Frame-Options"), "DENY", path)
            self.assertEqual(resp.getheader("X-Content-Type-Options"),
                             "nosniff", path)
            self.assertEqual(resp.getheader("Cache-Control"), "no-store", path)

    def test_media_responses_keep_viewer_and_cache_working(self):
        directory = os.path.join(recorderd.BASE_DIR, "chaturbate__hdrcheck")
        os.makedirs(directory, exist_ok=True)
        name = "2026-12-25_0100_hdrcheck.mp4"
        with open(os.path.join(directory, name), "wb") as f:
            f.write(b"x" * 1000)
        server = self._serve()
        resp, body = self._request(
            server, "GET", "/media/chaturbate__hdrcheck/" + name)
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(body), 1000)
        self.assertIsNone(resp.getheader("Content-Security-Policy"))
        self.assertIsNone(resp.getheader("Cache-Control"))
        self.assertEqual(resp.getheader("X-Content-Type-Options"), "nosniff")
        self.assertEqual(resp.getheader("Cross-Origin-Resource-Policy"),
                         "same-origin")


class TestHostValidation(_ServerMixin, unittest.TestCase):
    """L3: Host header allow-list (DNS rebinding)."""

    def setUp(self):
        self._fresh_limiter()

    def test_host_allowed_rules(self):
        allowed = recorderd.host_allowed
        none = set()
        for host in (None, "127.0.0.1", "127.0.0.1:8787", "[::1]:8787",
                     "192.168.1.5:8787", "localhost", "LOCALHOST:8787",
                     "app.localhost", "localhost."):
            self.assertTrue(allowed(host, "", none), host)
        for host in ("evil.example", "evil.example:8787",
                     "localhost.evil.example", "a b", "x@y", "[::1", "",
                     "evil.example:99999999"):
            self.assertFalse(allowed(host, "", none), host)
        # This machine's own names (computed once) are accepted.
        self.assertTrue(allowed("myvm:8787", "", {"myvm"}))
        self.assertFalse(allowed("myvm.attacker.example", "", {"myvm"}))
        setting = "recorder.example.test, .tail1234.ts.net"
        self.assertTrue(allowed("recorder.example.test:443", setting, none))
        self.assertTrue(allowed("Recorder.Example.TEST.", setting, none))
        self.assertTrue(allowed("myvm.tail1234.ts.net", setting, none))
        self.assertFalse(allowed("tail1234.ts.net", setting, none))
        self.assertFalse(allowed("evil.example", setting, none))
        self.assertTrue(allowed("anything.example", "*", none))

    def test_default_hostnames_include_this_machine(self):
        import socket
        names = recorderd.default_allowed_hostnames()
        self.assertIn(socket.gethostname().lower().rstrip("."), names)
        # Cached: the same object is returned (no DNS lookup per request).
        self.assertIs(names, recorderd.default_allowed_hostnames())

    def test_foreign_host_refused_before_auth(self):
        limiter = self._fresh_limiter(max_failures=2, window=60)
        server = self._serve()
        for auth in (None, False, _bad_auth(), _bad_auth(), _bad_auth()):
            resp, body = self._request(server, "GET", "/",
                                       host="evil.example:8787", auth=auth)
            self.assertEqual(resp.status, 421)
            self.assertIn(b"WEB_ALLOWED_HOSTS", body)
        # Refused before the password was looked at: nothing counted.
        self.assertEqual(limiter._failures, {})
        self.assertEqual(limiter._locked_until, {})
        # (Empty body: the refused request is not read, and unread data at
        # close would make the kernel answer with a reset.)
        resp, _ = self._request(server, "POST", "/watch/add",
                                host="evil.example", body="")
        self.assertEqual(resp.status, 421)
        resp, _ = self._request(server, "GET", "/")
        self.assertEqual(resp.status, 200)

    def test_configured_host_accepted(self):
        orig = recorderd.WEB_ALLOWED_HOSTS
        recorderd.WEB_ALLOWED_HOSTS = "recorder.example.test"
        self.addCleanup(setattr, recorderd, "WEB_ALLOWED_HOSTS", orig)
        server = self._serve()
        resp, _ = self._request(server, "GET", "/api/status",
                                host="recorder.example.test:8787")
        self.assertEqual(resp.status, 200)
        resp, _ = self._request(server, "GET", "/api/status",
                                host="other.example.test")
        self.assertEqual(resp.status, 421)


class TestAuthRateLimit(_ServerMixin, unittest.TestCase):
    """L9: basic-auth brute-force limiter and password strength."""

    def test_limiter_window_lockout_and_reset(self):
        lim = recorderd.AuthRateLimiter(3, 100)
        key = "198.51.100.7"
        self.assertFalse(lim.record_failure(key, now=0))
        self.assertFalse(lim.record_failure(key, now=1))
        self.assertEqual(lim.blocked_for(key, now=1), 0)
        self.assertTrue(lim.record_failure(key, now=2))
        self.assertGreater(lim.blocked_for(key, now=3), 0)
        self.assertGreater(lim.blocked_for(key, now=101), 0)
        self.assertEqual(lim.blocked_for(key, now=103), 0)
        self.assertFalse(lim.record_failure(key, now=104))  # fresh count
        # Failures outside the window do not add up.
        lim2 = recorderd.AuthRateLimiter(3, 100)
        for t in (0, 1, 150):
            self.assertFalse(lim2.record_failure(key, now=t))
        # A success clears the count.
        lim3 = recorderd.AuthRateLimiter(3, 100)
        lim3.record_failure(key, now=0)
        lim3.record_failure(key, now=1)
        lim3.record_success(key)
        self.assertFalse(lim3.record_failure(key, now=2))
        # Disabled.
        lim4 = recorderd.AuthRateLimiter(0, 100)
        for t in range(20):
            self.assertFalse(lim4.record_failure(key, now=t))
        self.assertEqual(lim4.blocked_for(key, now=20), 0)

    def test_limiter_keys_and_bounded_memory(self):
        key = recorderd.AuthRateLimiter.client_key
        self.assertEqual(key("2001:db8::1"), key("2001:db8::ffff"))
        self.assertNotEqual(key("2001:db8::1"), key("2001:db8:0:1::1"))
        self.assertEqual(key("::ffff:198.51.100.7"), "198.51.100.7")
        self.assertEqual(key("198.51.100.7"), "198.51.100.7")
        lim = recorderd.AuthRateLimiter(3, 100)
        lim.MAX_TRACKED = 10
        for i in range(50):
            lim.record_failure("10.0.%d.%d" % (i // 256, i % 256), now=i)
        self.assertLessEqual(len(lim._failures) + len(lim._locked_until), 10)

    def test_http_lockout_after_failures(self):
        self._fresh_limiter(max_failures=3, window=60)
        server = self._serve()
        # Requests without credentials (browser's first try) never count.
        for _ in range(5):
            resp, _ = self._request(server, "GET", "/api/status", auth=False)
            self.assertEqual(resp.status, 401)
        resp, _ = self._request(server, "GET", "/api/status")
        self.assertEqual(resp.status, 200)
        for _ in range(3):
            resp, _ = self._request(server, "GET", "/api/status",
                                    auth=_bad_auth())
            self.assertEqual(resp.status, 401)
        # Locked out: even the right password is not checked.
        resp, body = self._request(server, "GET", "/api/status")
        self.assertEqual(resp.status, 429)
        self.assertGreater(int(resp.getheader("Retry-After")), 0)
        self.assertIn(b"retry after", body)
        resp, _ = self._request(server, "POST", "/progress", body="")
        self.assertEqual(resp.status, 429)

    def test_password_weakness(self):
        weak = recorderd.password_weakness
        for password, user in (("short", "admin"), ("", "admin"),
                               ("password1234", "admin"),
                               ("PASSWORD1234", "admin"),
                               ("stealeamuser", "stealeamuser"),
                               ("admin1111111", "admin"),
                               ("aaaabbbbaaaabbbb", "admin")):
            self.assertIsNotNone(weak(password, user), password)
        for password in ("test-password", "Xk3-pq9!Lm2#zR",
                         "f2a9c1d0e7b6a5c4", "correct horse battery"):
            self.assertIsNone(weak(password, "admin"), password)

    def test_password_policy_and_main_refusal(self):
        policy = recorderd.check_password_policy
        self.assertIsNone(policy("", "admin", False))   # 503 fail-closed path
        self.assertIsNone(policy("test-password", "admin", False))
        self.assertIsNotNone(policy("short", "admin", False))
        self.assertIsNone(policy("short", "admin", True))
        names = ("WEB_PASSWORD", "WEB_ALLOW_WEAK_PASSWORD", "WEB_HOST",
                 "WEB_TLS_CERT", "WEB_TLS_KEY", "WEB_ALLOW_PLAINTEXT")
        saved = {n: getattr(recorderd, n) for n in names}
        for n in names:
            self.addCleanup(setattr, recorderd, n, saved[n])
        recorderd.WEB_PASSWORD = "short"
        recorderd.WEB_ALLOW_WEAK_PASSWORD = False
        recorderd.WEB_HOST = "127.0.0.1"
        recorderd.WEB_TLS_CERT = recorderd.WEB_TLS_KEY = ""
        recorderd.WEB_ALLOW_PLAINTEXT = False
        # Refused before binding a socket or starting threads.
        self.assertEqual(recorderd.main(), recorderd.EXIT_CONFIG)


class TestPostFeedback(_ServerMixin, unittest.TestCase):
    """UI: POST results carry success/error to the page; safe redirects."""

    def setUp(self):
        self._fresh_limiter()
        for path in (recorderd.WATCHLIST_FILE, recorderd.WATCH_DISABLED_FILE,
                     recorderd.AUTO_WATCH_FILE):
            if os.path.exists(path):
                os.remove(path)
        self.m = recorderd.Manager()
        orig = recorderd.MANAGER
        recorderd.MANAGER = self.m
        self.addCleanup(setattr, recorderd, "MANAGER", orig)

    def _post(self, server, path, **form):
        import urllib.parse
        form.setdefault("csrf", recorderd.CSRF_TOKEN)
        return self._request(server, "POST", path,
                             body=urllib.parse.urlencode(form))

    def test_kind_in_redirect(self):
        server = self._serve()
        resp, _ = self._post(server, "/watch/add", streamer="",
                             next="/?tab=watch")
        self.assertEqual(resp.status, 303)
        loc = resp.getheader("Location")
        self.assertTrue(loc.startswith("/?tab=watch&msg="), loc)
        self.assertTrue(loc.endswith("&kind=error"), loc)
        resp, _ = self._post(server, "/watch/add",
                             streamer="chaturbate:kindcheck", next="/?tab=watch")
        self.assertTrue(resp.getheader("Location").endswith("&kind=ok"))
        resp, _ = self._post(server, "/watch/add",
                             streamer="chaturbate:kindcheck", next="/?tab=watch")
        self.assertTrue(resp.getheader("Location").endswith("&kind=info"))
        # Backslash tricks do not leave the origin.
        resp, _ = self._post(server, "/watch/add", streamer="",
                             next="/\\evil.example/")
        self.assertTrue(resp.getheader("Location").startswith("/?msg="))

    def test_bad_csrf_explains_what_to_do(self):
        server = self._serve()
        resp, body = self._post(server, "/watch/add", csrf="stale",
                                streamer="chaturbate:x")
        self.assertEqual(resp.status, 403)
        self.assertIn("再読み込み", body.decode("utf-8"))
        self.assertEqual(self.m.watchlist, [])

    def test_safe_next_path(self):
        safe = recorderd.safe_next_path
        self.assertEqual(safe("/?tab=watch"), "/?tab=watch")
        for bad in ("", "//evil.example", "/\\evil.example", "https://evil",
                    "/a\r\nX: y", "/a\\b", "/\x00", None):
            self.assertEqual(safe(bad), "/", repr(bad))


class TestUiAccessibility(unittest.TestCase):
    """UI polish per docs/ui-design.md: labels, aria, empty states, msgs."""

    def setUp(self):
        for path in (recorderd.WATCHLIST_FILE, recorderd.WATCH_DISABLED_FILE,
                     recorderd.AUTO_WATCH_FILE, recorderd.FAVORITES_FILE,
                     recorderd.PROGRESS_FILE,
                     recorderd.STOPPED_RECORDINGS_FILE):
            if os.path.exists(path):
                os.remove(path)
        self.m = recorderd.Manager()
        orig = recorderd.MANAGER
        recorderd.MANAGER = self.m
        self.addCleanup(setattr, recorderd, "MANAGER", orig)
        orig_probe = recorderd.probe_duration
        recorderd.probe_duration = lambda p, s, m: 600.0
        self.addCleanup(setattr, recorderd, "probe_duration", orig_probe)

    def test_nonce_is_used_and_validated(self):
        nonce = "abcDEF1234567890xyz_-"
        page = recorderd.render_page("", {"tab": "active"}, nonce=nonce)
        self.assertEqual(page.count('<script nonce="%s">' % nonce), 2)
        # A malformed nonce is replaced, never echoed into the page.
        page = recorderd.render_page("", {"tab": "active"},
                                     nonce='x"><script>alert(1)</script>')
        self.assertNotIn("alert(1)", page)
        self.assertEqual(page.count("<script nonce="), 2)

    def test_message_kinds(self):
        page = recorderd.render_page("失敗した", {"kind": "error"})
        self.assertIn('class="msg error" role="alert"', page)
        self.assertIn('<span class="kind">エラー</span>失敗した', page)
        page = recorderd.render_page("できた", {})
        self.assertIn('class="msg ok" role="status"', page)
        page = recorderd.render_page("既にある", {"kind": "info"})
        self.assertIn('class="msg info" role="status"', page)
        page = recorderd.render_page("x", {"kind": "<script>"})
        self.assertIn('class="msg ok"', page)
        self.assertIn(".msg.error{border-left-color:var(--danger)}", page)

    def test_message_not_repeated_by_auto_reload(self):
        # The 30 s auto-reload reloads location.href; msg/kind must be
        # dropped from the URL first or the same alert/status message is
        # shown (and announced) again on every reload.
        page = recorderd.render_page("失敗した", {"kind": "error"})
        head = page.split("</head>", 1)[0]
        strip = head.index("history.replaceState(")
        self.assertIn("q.delete('msg')", head)
        self.assertIn("q.delete('kind')", head)
        self.assertLess(strip, head.index("location.reload()"))

    def test_skip_link_labels_and_tables(self):
        pages = {key: recorderd.render_page("", {"tab": key})
                 for key, _ in recorderd.TABS}
        for key, page in pages.items():
            self.assertIn('<a class="skip-link" href="#panel-%s">' % key, page)
            self.assertIn('id="panel-%s" aria-labelledby="tab-%s" tabindex="-1"'
                          % (key, key), page)
            self.assertIn(".vh{", page)
        active = pages["active"]
        self.assertIn('id="record-url" name="url"', active)
        self.assertIn('required aria-describedby="record-url-hint"', active)
        self.assertIn('id="record-url-hint"', active)
        library = pages["library"]
        for field in ("lib-q", "lib-streamer", "lib-sort"):
            self.assertIn('<label class="vh" for="%s">' % field, library)
            self.assertIn('id="%s"' % field, library)
        self.m.watch_add("chaturbate:a11yalice")
        watch = recorderd.render_page("", {"tab": "watch"})
        self.assertIn('<caption class="vh">待機リスト</caption>', watch)
        self.assertIn('<th scope="col"><span class="vh">操作</span></th>', watch)
        self.assertIn('aria-pressed="true" aria-label="chaturbate:a11yalice の待機"',
                      watch)
        self.assertIn('aria-label="削除（chaturbate:a11yalice を待機リストから）"',
                      watch)
        self.assertIn('required aria-describedby="watch-target-hint"', watch)

    def test_empty_states_guide_next_step(self):
        active = recorderd.render_page("", {"tab": "active"})
        self.assertIn('<div class="empty"><p><strong>録画中のものはない。', active)
        self.assertIn('href="/?tab=watch"', active)
        watch = recorderd.render_page("", {"tab": "watch"})
        self.assertIn('<div class="empty"><p><strong>待機リストは空。', watch)
        library = recorderd.render_page(
            "", {"tab": "library", "q": "no-such-recording-zzz"})
        self.assertTrue("条件に合う録画済み動画はない" in library
                        or "録画済みの動画はない" in library)
        self.assertIn('class="empty"', library)

    def test_library_card_controls_are_named_and_confirmed(self):
        directory = os.path.join(recorderd.BASE_DIR, "chaturbate__a11ybob")
        os.makedirs(directory, exist_ok=True)
        name = "2026-01-02_1200_a11ybob.mp4"
        relpath = "chaturbate__a11ybob/" + name
        with open(os.path.join(directory, name), "wb") as f:
            f.write(b"x" * 100)
        self.m.set_progress(relpath, 120, 600)
        page = recorderd.render_page(
            "", {"tab": "library", "streamer": "chaturbate:a11ybob"})
        self.assertIn('<article class="card" aria-label="chaturbate:a11ybob',
                      page)
        # Visible text first in the accessible name (voice control).
        self.assertIn('aria-label="お気に入り（chaturbate:a11ybob', page)
        self.assertIn('aria-label="ダウンロード（chaturbate:a11ybob', page)
        self.assertIn('aria-label="削除（chaturbate:a11ybob', page)
        self.assertIn('data-confirm="%s を削除する？元に戻せない"' % name, page)
        self.assertIn("form[data-confirm]", page)
        # Decorative bars are hidden; the same information is in text.
        self.assertIn('<div class="resume-bar" aria-hidden="true">', page)
        self.assertIn("続きから", page)

    def test_history_result_text(self):
        self.m.history = [
            {"streamer": "chaturbate:histok", "started": time.time() - 60,
             "ended": time.time(), "rc": 0},
            {"streamer": "chaturbate:histng", "started": time.time() - 60,
             "ended": time.time(), "rc": 2}]
        page = recorderd.render_page("", {"tab": "active"})
        self.assertIn("正常終了（rc=0）", page)
        self.assertIn("エラー終了（rc=2・ログは", page)


class TestFfmpegProtocolWhitelist(unittest.TestCase):
    """L8: every ffmpeg/ffprobe run on recordings restricts input protocols."""

    def _capture_run(self, returncode=1):
        calls = []

        class Result:
            stdout = b""

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            r = Result()
            r.returncode = returncode
            return r

        orig = recorderd.subprocess.run
        recorderd.subprocess.run = fake_run
        self.addCleanup(setattr, recorderd.subprocess, "run", orig)
        return calls

    def _assert_whitelisted(self, argv, proto, target):
        self.assertIn("-protocol_whitelist", argv, argv)
        w = argv.index("-protocol_whitelist")
        self.assertEqual(argv[w + 1], proto, argv)
        self.assertIn(target, argv)
        self.assertLess(w, argv.index(target), argv)

    def test_probe_and_thumbnail(self):
        directory = os.path.join(recorderd.BASE_DIR, "chaturbate__wlthumb")
        os.makedirs(directory, exist_ok=True)
        name = "2026-01-03_1200_wlthumb.mp4"
        path = os.path.join(directory, name)
        with open(path, "wb") as f:
            f.write(os.urandom(64))
        calls = self._capture_run()
        recorderd.probe_duration(path, 64, time.time())
        self.assertEqual(len(calls), 1)
        self._assert_whitelisted(calls[0], "file", path)
        del calls[:]
        self.assertIsNone(
            recorderd.thumbnail_path("chaturbate__wlthumb/" + name))
        self.assertEqual(len(calls), 3)  # 0s, 2s, 5s attempts
        for argv in calls:
            self._assert_whitelisted(argv, "file", os.path.realpath(path))
            self.assertLess(argv.index("-protocol_whitelist"),
                            argv.index("-i"))

    def test_legacy_convert(self):
        directory = os.path.join(recorderd.BASE_DIR, "chaturbate__wlconv")
        os.makedirs(directory, exist_ok=True)
        src = os.path.join(directory, "2026-01-04_1200_wlconv.mkv")
        with open(src, "wb") as f:
            f.write(os.urandom(64))
        old = time.time() - 3600
        os.utime(src, (old, old))
        calls = self._capture_run()
        recorderd.Manager().convert_legacy_once()
        mine = [a for a in calls if src in a]
        self.assertEqual(len(mine), 1)
        self._assert_whitelisted(mine[0], "file", src)
        self.assertLess(mine[0].index("-protocol_whitelist"),
                        mine[0].index("-i"))
        self.assertTrue(os.path.exists(src))  # failed convert keeps source

    def test_live_stream_uses_pipe_only(self):
        import io
        path = os.path.join(_TMP, "wl-live.ts")
        with open(path, "wb") as f:
            f.write(b"\x47" * 188)
        captured = {}

        class FakePopen:
            def __init__(self, argv, **kwargs):
                captured["argv"] = list(argv)
                self.stdin = io.BytesIO()
                self.stdout = io.BytesIO()

        orig = recorderd.subprocess.Popen
        recorderd.subprocess.Popen = FakePopen
        try:
            _proc, stop_event, feeder = recorderd.open_live_stream(
                path, still_recording=lambda: False)
        finally:
            recorderd.subprocess.Popen = orig
        stop_event.set()
        feeder.join(5)
        self._assert_whitelisted(captured["argv"], "pipe", "pipe:0")

    def _real_tools(self):
        import shutil
        ffmpeg = shutil.which(recorderd.FFMPEG)
        ffprobe = shutil.which(recorderd.FFPROBE)
        if not (ffmpeg and ffprobe):
            self.skipTest("ffmpeg/ffprobe not installed")
        return ffmpeg, ffprobe

    def test_real_ffmpeg_accepts_whitelist(self):
        ffmpeg, _ = self._real_tools()
        directory = os.path.join(recorderd.BASE_DIR, "chaturbate__wlreal")
        os.makedirs(directory, exist_ok=True)
        name = "2026-01-05_1200_wlreal.mp4"
        path = os.path.join(directory, name)
        out = subprocess.run(
            [ffmpeg, "-nostdin", "-v", "error", "-y", "-f", "lavfi",
             "-i", "testsrc=duration=1:size=160x120:rate=10",
             "-c:v", "mpeg4", path],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
        if out.returncode != 0 or not os.path.exists(path):
            self.skipTest("could not generate a test video: %r"
                          % out.stdout[-300:])
        st = os.stat(path)
        duration = recorderd.probe_duration(path, st.st_size, st.st_mtime)
        self.assertIsNotNone(duration)
        self.assertAlmostEqual(duration, 1.0, delta=0.5)
        thumb = recorderd.thumbnail_path("chaturbate__wlreal/" + name)
        self.assertIsNotNone(thumb)
        self.assertGreater(os.path.getsize(thumb), 0)

    def test_real_ffprobe_does_not_fetch_playlist_urls(self):
        import socket
        import threading
        _, ffprobe = self._real_tools()
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        srv.settimeout(0.2)
        self.addCleanup(srv.close)
        hits = []
        stop = threading.Event()
        self.addCleanup(stop.set)

        def accept_loop():
            while not stop.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    return
                hits.append(1)
                conn.close()

        threading.Thread(target=accept_loop, daemon=True).start()
        playlist = os.path.join(_TMP, "wl-evil.m3u8")
        with open(playlist, "w") as f:
            f.write("#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\n"
                    "http://127.0.0.1:%d/seg.ts\n#EXT-X-ENDLIST\n"
                    % srv.getsockname()[1])

        def probe(*extra):
            subprocess.run([ffprobe, "-v", "error"] + list(extra) + [playlist],
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=60)
            time.sleep(0.5)

        probe()  # control: without the whitelist ffprobe does connect
        if not hits:
            self.skipTest("this ffprobe does not fetch HLS segments from a "
                          "local playlist; nothing to compare against")
        del hits[:]
        probe("-protocol_whitelist", "file")
        self.assertEqual(hits, [], "ffprobe connected despite the whitelist")
