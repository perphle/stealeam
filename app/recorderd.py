#!/usr/bin/env python3
# recorderd: WebUI + watchlist auto-record daemon for stealeam.
# Standard library only (runs on AlmaLinux 9's Python 3.9).
#
# Channels are identified as provider:channel (see providers.py); a bare
# display name is never an identity.  Only providers with a verified
# status source are polled for auto-record; other providers and generic
# yt-dlp URLs are manual-record only and unverified (see README).
# The WebUI requires basic auth and refuses everything when WEB_PASSWORD
# is unset (fail-closed).  It binds 127.0.0.1 by default; a non-loopback
# bind requires TLS (WEB_TLS_CERT/WEB_TLS_KEY) or an explicit
# WEB_ALLOW_PLAINTEXT=1.  Generic (unverified-site) URLs are refused
# unless ALLOW_GENERIC_URLS=1.
import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import ipaddress
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import providers  # noqa: E402
from providers import Channel, channel_from_key, channel_from_storage_dir  # noqa: E402
from url_safety import UnsafeUrl, validate_stream_url  # noqa: E402

CONF_PATH = os.environ.get("RECORDER_CONF", "/etc/stealeam/stealeam.conf")
STREAMER_RE = re.compile(r"^[a-z][a-z0-9_-]*:[A-Za-z0-9][A-Za-z0-9_.-]*$")  # provider:channel key
STORAGE_DIR_RE = re.compile(r"^[a-z][a-z0-9_-]*__[A-Za-z0-9][A-Za-z0-9_.-]*$")
USER_AGENT = providers.USER_AGENT


def log(msg):
    print("[%s] %s" % (time.strftime("%F %T"), msg), flush=True)


def parse_conf(path):
    conf = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                    val = val[1:-1]
                conf[key.strip()] = val
    except FileNotFoundError:
        log("config not found: %s (defaults used)" % path)
    return conf


CONF = parse_conf(CONF_PATH)


def cfg(key, default=""):
    # 環境変数 > 設定ファイル > 既定値（試作時に環境変数で上書きできる）
    return os.environ.get(key, CONF.get(key, default))


BASE_DIR = cfg("BASE_DIR", "/srv/recordings")
STATE_DIR = cfg("STATE_DIR", "/var/lib/stealeam")
WATCHLIST_FILE = cfg("WATCHLIST_FILE", os.path.join(STATE_DIR, "watchlist.txt"))
# 待機リストのON/OFFトグルでOFFにした配信者（1行1人）。
# OFFの人は待機リストには残るがポーリング対象から外れる。
WATCH_DISABLED_FILE = cfg("WATCH_DISABLED_FILE",
                          os.path.join(STATE_DIR, "watch-disabled.txt"))
# 自動待機追加のトグル状態と除外リスト。WebUIで切り替え、ここに永続化する。
# ファイルが無い間は AUTO_WATCH_RECORDED（既定0=OFF）が初期値になる。
AUTO_WATCH_FILE = cfg("AUTO_WATCH_FILE",
                      os.path.join(STATE_DIR, "auto-watch.json"))
AUTO_WATCH_DEFAULT = cfg("AUTO_WATCH_RECORDED", "0") == "1"
# お気に入り（1行1件、<streamer>/<filename>）。cleanup.sh も同じファイルを読むため
# JSONではなくプレーンテキストにする。お気に入りは自動削除の対象外。
FAVORITES_FILE = cfg("FAVORITES_FILE", os.path.join(STATE_DIR, "favorites.txt"))
# 再生位置（続きから再生）。relpath -> {position, duration, updated}
PROGRESS_FILE = cfg("PROGRESS_FILE",
                    os.path.join(STATE_DIR, "playback-progress.json"))
# 停止した録画（再開ボタン用）。[{streamer, source, stopped_at, reason}]。
# 手動停止とサービス再起動時の停止を記録し、再起動後も保持する。
STOPPED_RECORDINGS_FILE = cfg(
    "STOPPED_RECORDINGS_FILE",
    os.path.join(STATE_DIR, "stopped-recordings.json"))
# この機能の導入前（記録ファイルがまだ無い初回起動）に止めた分を拾うため、
# 直近この秒数以内に終わった録画を「停止した録画」として推定で引き継ぐ。
# 一覧に名前が出るだけで自動では再開しない。0 で無効。
STOPPED_BOOTSTRAP_WINDOW = max(
    0, int(cfg("STOPPED_BOOTSTRAP_WINDOW_SEC", "1200")))
RECORD_SCRIPT = cfg("RECORD_SCRIPT", "/opt/stealeam/record.sh")
WEB_HOST = cfg("WEB_HOST", "127.0.0.1")
WEB_PORT = int(cfg("WEB_PORT", "8787"))
WEB_USER = cfg("WEB_USER", "admin")
WEB_PASSWORD = cfg("WEB_PASSWORD", "")
# The password must not leak to children (record.sh, yt-dlp, ffmpeg) or
# be readable later via /proc/<pid>/environ of anything we spawn.  Keep
# it only in this module variable.
os.environ.pop("WEB_PASSWORD", None)
# TLS for the WebUI (stdlib ssl).  Both must be set to enable HTTPS.
WEB_TLS_CERT = cfg("WEB_TLS_CERT", "")
WEB_TLS_KEY = cfg("WEB_TLS_KEY", "")
# A non-loopback WEB_HOST without TLS is refused unless the operator
# explicitly accepts plain HTTP (e.g. behind an HTTPS reverse proxy on
# the same host, or the Docker container whose port is published on the
# host loopback only).
WEB_ALLOW_PLAINTEXT = cfg("WEB_ALLOW_PLAINTEXT", "0").strip() == "1"
# Per-socket-operation timeout while receiving the request line/headers
# (and the small POST body).  Streaming responses (/media, /live, ...)
# lift it after authentication so long pauses do not cut playback.
WEB_HEADER_TIMEOUT = max(5, min(300, int(cfg("WEB_HEADER_TIMEOUT_SEC", "30"))))
# Per-write timeout while streaming a body to an authenticated client.
# Long enough for a paused <video> (the browser stops reading), short
# enough that a vanished client eventually frees its thread.
WEB_STREAM_TIMEOUT = 600
# Concurrent connections (one thread each).  Extra connections are
# closed immediately instead of spawning unbounded threads.
WEB_MAX_CONNECTIONS = max(4, min(256, int(cfg("WEB_MAX_CONNECTIONS", "32"))))


def _cfg_int(key, default, lo, hi):
    """Integer setting clamped to [lo, hi]; unparsable values fall back to
    the default instead of crashing at import."""
    try:
        value = int(str(cfg(key, str(default))).strip())
    except ValueError:
        log("%s is not a number; using %d" % (key, default))
        value = default
    return max(lo, min(hi, value))


# Host header allow-list (DNS rebinding defence).  Requests whose Host is
# a DNS name not on this list get 421 before authentication, so a hostile
# web page that rebinds its own name to this server cannot talk to it
# (not even to guess passwords).  IP-literal hosts and localhost are
# always accepted (a rebinding attack needs a name the attacker controls).
# Comma/space separated; ".example.com" matches subdomains; "*" disables
# the check.  This machine's hostname/FQDN are added automatically.
WEB_ALLOWED_HOSTS = cfg("WEB_ALLOWED_HOSTS", "")
# Basic-auth brute-force limiter: after this many wrong passwords from one
# client (IPv4 address / IPv6 /64) within WEB_AUTH_LOCKOUT_SEC, that client
# gets 429 for WEB_AUTH_LOCKOUT_SEC without the password being checked.
# 0 disables.  Requests without credentials (the browser's first try) do
# not count.
WEB_AUTH_MAX_FAILURES = _cfg_int("WEB_AUTH_MAX_FAILURES", 10, 0, 1000)
WEB_AUTH_LOCKOUT_SEC = _cfg_int("WEB_AUTH_LOCKOUT_SEC", 300, 10, 86400)
# Startup refuses a weak WEB_PASSWORD (see password_weakness) unless the
# operator explicitly accepts it with the exact value 1.
WEB_ALLOW_WEAK_PASSWORD = cfg("WEB_ALLOW_WEAK_PASSWORD", "0").strip() == "1"
WEB_PASSWORD_MIN_LENGTH = 12
# Generic (unverified, any https site) URLs are refused unless enabled.
ALLOW_GENERIC_URLS = providers.generic_allowed(cfg("ALLOW_GENERIC_URLS", "0"))
POLL_INTERVAL = int(cfg("POLL_INTERVAL_SEC", "180"))
# 配信終了直後の高速ポーリング。終了を検知してから POLL_FAST_WINDOW_SEC の間、
# その配信者だけ POLL_FAST_INTERVAL_SEC ごとに確認する（すぐ再開する配信対策）。
# WINDOW=0 で無効。INTERVAL はサイト負荷を考えて下限15秒・通常間隔以下に丸める。
POLL_FAST_INTERVAL = int(cfg("POLL_FAST_INTERVAL_SEC", "30"))
POLL_FAST_WINDOW = int(cfg("POLL_FAST_WINDOW_SEC", "1800"))
MAX_CONCURRENT = int(cfg("MAX_CONCURRENT", "3"))
DEFAULT_PROVIDER = cfg("DEFAULT_PROVIDER", "")  # bare names only when set
FFMPEG = cfg("FFMPEG", "/usr/bin/ffmpeg")
FFPROBE = cfg("FFPROBE", os.path.join(os.path.dirname(FFMPEG) or ".", "ffprobe"))
# Recordings are remote, attacker-influenced content.  Every ffmpeg /
# ffprobe run by recorderd reads a local file (or our own pipe), so the
# input may only use that protocol: a file that probes as a playlist or
# reference container cannot make ffmpeg fetch URLs (SSRF) or other
# protocols.  (yt-dlp's own network-side ffmpeg runs are not covered.)
FFMPEG_FILE_PROTOCOLS = "file"
FFMPEG_PIPE_PROTOCOLS = "pipe"
THUMB_DIR = cfg("THUMB_DIR", os.path.join(STATE_DIR, "thumbnails"))
RECORDINGS_LIMIT = max(1, int(cfg("RECORDINGS_LIMIT", "60")))
# 録画中の追っかけ再生（/live/<streamer>）で、既定で遡るバイト数。
# 720p（約3Mbps）で12MB≒30秒分。?from=start のときは先頭から流す。
LIVE_TAIL_BYTES = max(1024 * 1024,
                      min(64 * 1024 * 1024,
                          int(cfg("LIVE_TAIL_BYTES", str(12 * 1024 * 1024)))))
LIVE_MAX_STREAMS = max(1, int(cfg("LIVE_MAX_STREAMS", "4")))
MEDIA_EXTS = (".mp4", ".mkv", ".ts")
FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*\.(?:mp4|mkv|ts)$")
STAMP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_(\d{4}(?:\d{2})?)_")

# ポーリング間隔はサイト負荷を考えて 60〜300 秒に丸める
if POLL_INTERVAL < 60 or POLL_INTERVAL > 300:
    clamped = max(60, min(300, POLL_INTERVAL))
    log("POLL_INTERVAL_SEC=%d は範囲外のため %d 秒に丸める" % (POLL_INTERVAL, clamped))
    POLL_INTERVAL = clamped
_clamped_fast = max(15, min(POLL_INTERVAL, POLL_FAST_INTERVAL))
if _clamped_fast != POLL_FAST_INTERVAL:
    log("POLL_FAST_INTERVAL_SEC=%d は範囲外のため %d 秒に丸める"
        % (POLL_FAST_INTERVAL, _clamped_fast))
    POLL_FAST_INTERVAL = _clamped_fast
POLL_FAST_WINDOW = max(0, min(3600, POLL_FAST_WINDOW))
MAX_CONCURRENT = max(1, MAX_CONCURRENT)

CSRF_TOKEN = secrets.token_urlsafe(24)


def channel_from_input(text):
    """Resolve URL / provider:channel / (configured) bare name to a Channel.
    Generic URLs only when ALLOW_GENERIC_URLS=1."""
    return providers.parse_channel_input(text, DEFAULT_PROVIDER,
                                         allow_generic=ALLOW_GENERIC_URLS)


def child_env():
    """Environment for spawned recorders: ours minus secrets."""
    env = dict(os.environ)
    env.pop("WEB_PASSWORD", None)
    env["RECORDER_CONF"] = CONF_PATH
    return env


def streamer_from_input(text):
    """Stored channel key (provider:channel) for user input, or None."""
    channel = channel_from_input(text)
    return channel.key if channel else None


def url_for(streamer, fallback=None):
    """Canonical page URL for a channel key, when the provider knows it."""
    channel = channel_from_key(streamer)
    if channel is not None and channel.canonical_url:
        return channel.canonical_url
    return fallback


def storage_dir_for(streamer):
    channel = channel_from_key(streamer)
    return channel.storage_dir if channel else None


def display_label(streamer):
    channel = channel_from_key(streamer)
    return channel.label if channel else str(streamer)


# --- 録画中プロセス検出（SSH手動起動分も拾う） ------------------------------
def _is_record_process(args):
    """cmdline の引数列が record.sh 本体かどうか。
    shebang 実行では [bash, /opt/stealeam/record.sh, URL] の形になる。
    sudo 経由の親プロセス（[sudo, -u, stealeam, /opt/stealeam/record.sh, ...]）は
    本体ではないので除外する（本体は別プロセスとして存在する）。"""
    if len(args) < 2:
        return False
    if os.path.basename(args[0]) in ("bash", "sh"):
        return os.path.basename(args[1]) == "record.sh"
    return os.path.basename(args[0]) == "record.sh"


def _boot_time(proc_root="/proc"):
    try:
        with open(os.path.join(proc_root, "stat"), encoding="utf-8") as f:
            for line in f:
                if line.startswith("btime "):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def _proc_real_uid(base):
    """/proc/<pid>/status の実UID。読めなければ None。"""
    try:
        with open(os.path.join(base, "status"), encoding="utf-8") as f:
            for line in f:
                if line.startswith("Uid:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def scan_record_processes(proc_root="/proc", uid=None):
    """record.sh プロセスを /proc から列挙する。
    自分と同じ実UID（既定 os.getuid()）のプロセスだけを対象にする。
    別ユーザーが record.sh という名前のプロセスを立てても、録画中一覧・
    同時録画数・停止操作（killpg）の対象に混ざらないようにするため。
    UID が読めないプロセスも除外する（fail-closed）。
    戻り値: [{pid, pgid, uid, streamer, url, started}]"""
    if uid is None:
        uid = os.getuid()
    results = []
    btime = _boot_time(proc_root)
    try:
        clk_tck = os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError, AttributeError):
        clk_tck = 100
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return results
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == os.getpid():
            continue
        base = os.path.join(proc_root, entry)
        proc_uid = _proc_real_uid(base)
        if proc_uid is None or proc_uid != uid:
            continue
        try:
            with open(os.path.join(base, "cmdline"), "rb") as f:
                raw = f.read()
        except OSError:
            continue
        args = [a.decode("utf-8", "replace")
                for a in raw.split(b"\0") if a]
        if not _is_record_process(args):
            continue
        url = next((a for a in args if a.startswith("http")), "")
        streamer = None
        for i, a in enumerate(args[:-1]):
            if a == "--channel-key":
                streamer = args[i + 1] if STREAMER_RE.match(args[i + 1]) else None
        if not streamer and url:
            # 検出（数え上げ）目的なので generic も識別する。録画の許可判断
            # は start_recording / record.sh 側で行う。
            channel = providers.parse_channel_input(
                url, DEFAULT_PROVIDER, allow_generic=True)
            streamer = channel.key if channel else None
        if not streamer:
            continue
        started = None
        pgid = pid
        try:
            with open(os.path.join(base, "stat"), encoding="utf-8") as f:
                stat = f.read()
            rest = stat.rsplit(")", 1)[1].split()
            # rest[0]=state(第3フィールド)。pgrp=第5、starttime=第22
            pgid = int(rest[2])
            if btime is not None:
                started = btime + int(rest[19]) / clk_tck
        except (OSError, ValueError, IndexError):
            pass
        results.append({
            "pid": pid, "pgid": pgid, "uid": proc_uid,
            "streamer": streamer, "url": url, "started": started,
        })
    return results


def _active_file_for(streamer, started=None):
    """録画中ファイル（.mkv/.ts/.ts.mp4 等）を配信者ディレクトリから探す。
    戻り値: (path or None, size_bytes)"""
    directory = os.path.join(BASE_DIR, storage_dir_for(streamer) or "")
    candidates = []
    try:
        names = os.listdir(directory)
    except OSError:
        return None, 0
    for name in names:
        if name.startswith("."):
            continue
        if not (name.endswith(MEDIA_EXTS) or name.endswith(".ts.mp4")):
            continue
        path = os.path.join(directory, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        if not os.path.isfile(path):
            continue
        # 開始時刻より十分古いファイルは過去の録画とみなす
        if started and st.st_mtime < started - 300:
            continue
        candidates.append((st.st_mtime, path, st.st_size))
    if not candidates:
        return None, 0
    candidates.sort(reverse=True)
    return candidates[0][1], candidates[0][2]


# --- 録画済みファイル一覧・サムネイル・再生 --------------------------------
def safe_media_path(relpath):
    """<streamer>/<filename> 形式だけを許可し、BASE_DIR 配下の実パスを返す。
    不正なら None（パストラバーサル防止）。"""
    parts = (relpath or "").split("/")
    if len(parts) != 2:
        return None
    streamer, filename = parts
    if streamer == "logs" or not STORAGE_DIR_RE.match(streamer) \
            or channel_from_storage_dir(streamer) is None \
            or not FILENAME_RE.match(filename):
        return None
    if ".." in filename:
        return None
    path = os.path.join(BASE_DIR, streamer, filename)
    real_base = os.path.realpath(BASE_DIR)
    real_path = os.path.realpath(path)
    if os.path.commonpath([real_base, real_path]) != real_base:
        return None
    return real_path


def parse_stamp(filename):
    m = STAMP_RE.match(filename)
    if not m:
        return None
    date_part, time_part = m.group(1), m.group(2)
    fmt = "%Y-%m-%d %H%M%S" if len(time_part) == 6 else "%Y-%m-%d %H%M"
    try:
        return time.mktime(time.strptime(date_part + " " + time_part, fmt))
    except ValueError:
        return None


_DURATION_CACHE = None
_DURATION_LOCK = threading.Lock()


def _duration_cache_path():
    return os.path.join(STATE_DIR, "media-cache.json")


def _load_duration_cache():
    global _DURATION_CACHE
    if _DURATION_CACHE is None:
        try:
            with open(_duration_cache_path(), encoding="utf-8") as f:
                _DURATION_CACHE = json.load(f)
                if not isinstance(_DURATION_CACHE, dict):
                    _DURATION_CACHE = {}
        except (OSError, ValueError):
            _DURATION_CACHE = {}
    return _DURATION_CACHE


def probe_duration(path, size, mtime):
    """ffprobe で長さ（秒）を取る。結果は STATE_DIR にキャッシュする。"""
    key = "%s|%d|%d" % (path, size, int(mtime))
    with _DURATION_LOCK:
        cache = _load_duration_cache()
        if key in cache:
            return cache[key]
    duration = None
    try:
        out = subprocess.run(
            [FFPROBE, "-v", "error",
             "-protocol_whitelist", FFMPEG_FILE_PROTOCOLS,
             "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
        duration = float(out.stdout.decode("utf-8", "replace").strip())
    except Exception:
        duration = None
    with _DURATION_LOCK:
        cache = _load_duration_cache()
        cache[key] = duration
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            tmp = _duration_cache_path() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cache, f)
            os.replace(tmp, _duration_cache_path())
        except OSError:
            pass
    return duration


def list_recordings(exclude_paths=(), limit=None, probe=True):
    """録画済み動画の一覧（新しい順）。録画中ファイルは exclude_paths で除く。
    limit=None は既定上限、limit<=0 は無制限。probe=False なら長さ取得を
    後回しにする（絞り込み・並び替え後に表示分だけ取得するため）。"""
    excluded = {os.path.realpath(p) for p in exclude_paths if p}
    items = []
    try:
        streamers = os.listdir(BASE_DIR)
    except OSError:
        return items
    for streamer in streamers:
        if streamer in ("logs",) or streamer.startswith("."):
            continue
        channel = channel_from_storage_dir(streamer)
        if channel is None:
            continue
        directory = os.path.join(BASE_DIR, streamer)
        if not os.path.isdir(directory):
            continue
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        for name in names:
            if name.startswith(".") or not FILENAME_RE.match(name):
                continue
            path = os.path.join(directory, name)
            if os.path.realpath(path) in excluded:
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_size == 0:
                continue
            started = parse_stamp(name) or st.st_mtime
            items.append({
                "streamer": channel.key, "provider": channel.provider_id,
                "channel": channel.channel_id, "filename": name,
                "relpath": "%s/%s" % (streamer, name),
                "path": path, "size_bytes": st.st_size,
                "mtime": st.st_mtime, "started": started,
                "ext": os.path.splitext(name)[1].lower(),
            })
    items.sort(key=lambda x: (x["started"], x["mtime"]), reverse=True)
    if limit is None:
        limit = RECORDINGS_LIMIT
    if limit and limit > 0:
        items = items[:limit]
    for item in items:
        item["duration_sec"] = (probe_duration(
            item["path"], item["size_bytes"], item["mtime"]) if probe else None)
    return items


SORT_KEYS = ("new", "old", "duration", "size", "streamer")


def filter_recordings(items, query="", streamer="", favorites_only=False,
                      favorites=(), sort="new"):
    """録画済み一覧の検索・絞り込み・並び替え。
    query は配信者名・ファイル名・日付（YYYY-MM-DD / MM-DD）への部分一致。"""
    favorites = set(favorites)
    query = (query or "").strip().lower()
    result = []
    for item in items:
        item = dict(item)
        item["favorite"] = item["relpath"] in favorites
        if streamer and item["streamer"] != streamer:
            continue
        if favorites_only and not item["favorite"]:
            continue
        if query:
            date_text = time.strftime("%Y-%m-%d", time.localtime(item["started"]))
            haystack = "%s %s %s %s" % (item["streamer"], item.get("channel", ""), item["filename"], date_text)
            if query not in haystack.lower():
                continue
        result.append(item)
    if sort == "old":
        result.sort(key=lambda x: (x["started"], x["mtime"]))
    elif sort == "duration":
        result.sort(key=lambda x: (x.get("duration_sec") or 0,
                                   x["started"]), reverse=True)
    elif sort == "size":
        result.sort(key=lambda x: (x["size_bytes"], x["started"]), reverse=True)
    elif sort == "streamer":
        result.sort(key=lambda x: (x["streamer"].lower(),
                                   -x["started"], -x["mtime"]))
    else:  # new（既定）
        result.sort(key=lambda x: (x["started"], x["mtime"]), reverse=True)
    return result


def disk_usage_info(path=None):
    """録画保存先のディスク使用量。取得できなければ None。"""
    target = path or BASE_DIR
    while target and not os.path.exists(target):
        parent = os.path.dirname(target)
        if parent == target:
            break
        target = parent
    try:
        usage = shutil.disk_usage(target or "/")
    except OSError:
        return None
    pct = (100.0 * usage.used / usage.total) if usage.total else 0.0
    return {"total_bytes": usage.total, "used_bytes": usage.used,
            "free_bytes": usage.free, "used_pct": pct}


def recorded_streamers():
    """Channel keys that have at least one non-empty recording."""
    names = []
    try:
        entries = os.listdir(BASE_DIR)
    except OSError:
        return names
    for entry in sorted(entries):
        channel = channel_from_storage_dir(entry)
        if channel is None:
            continue
        directory = os.path.join(BASE_DIR, entry)
        if not os.path.isdir(directory):
            continue
        try:
            files = os.listdir(directory)
        except OSError:
            continue
        for name in files:
            if name.startswith(".") or not (
                    name.endswith(MEDIA_EXTS) or name.endswith(".ts.mp4")):
                continue
            try:
                if os.path.getsize(os.path.join(directory, name)) > 0:
                    names.append(channel.key)
                    break
            except OSError:
                continue
    return names


_THUMB_LOCK = threading.Lock()


def thumbnail_cache_path(relpath, size, mtime):
    """サムネイルキャッシュのパス（生成はしない）。削除時にも使う。"""
    digest = hashlib.sha256(
        ("%s|%d|%d" % (relpath, size, int(mtime))).encode()
    ).hexdigest()[:24]
    return os.path.join(THUMB_DIR, digest + ".jpg")


def thumbnail_path(relpath):
    """録画先頭のサムネイル（JPEG）をキャッシュ生成してパスを返す。失敗時 None。"""
    source = safe_media_path(relpath)
    if not source or not os.path.isfile(source):
        return None
    try:
        st = os.stat(source)
    except OSError:
        return None
    thumb = thumbnail_cache_path(relpath, st.st_size, st.st_mtime)
    if os.path.isfile(thumb) and os.path.getsize(thumb) > 0:
        return thumb
    with _THUMB_LOCK:
        if os.path.isfile(thumb) and os.path.getsize(thumb) > 0:
            return thumb
        try:
            os.makedirs(THUMB_DIR, exist_ok=True)
        except OSError:
            return None
        tmp = thumb + ".tmp.jpg"
        # 先頭（0秒）で取れなければ少し進めた位置で再試行する
        for seek in ("0", "2", "5"):
            try:
                rc = subprocess.run(
                    [FFMPEG, "-nostdin", "-v", "error", "-y",
                     "-protocol_whitelist", FFMPEG_FILE_PROTOCOLS,
                     "-ss", seek, "-i", source, "-frames:v", "1",
                     "-vf", "scale=320:-2", tmp],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=30).returncode
            except Exception:
                rc = 1
            if rc == 0 and os.path.isfile(tmp) and os.path.getsize(tmp) > 0:
                os.replace(tmp, thumb)
                return thumb
        try:
            os.remove(tmp)
        except OSError:
            pass
        return None


def parse_range(header, size):
    """Range ヘッダを (start, end) 両端含む形に変換する。
    ヘッダ無しは None、不正・範囲外は ValueError。"""
    if not header:
        return None
    m = re.match(r"^bytes=(\d*)-(\d*)$", header.strip())
    if not m or (m.group(1) == "" and m.group(2) == ""):
        raise ValueError("bad range")
    if m.group(1) == "":
        suffix = int(m.group(2))
        if suffix == 0:
            raise ValueError("bad range")
        return max(0, size - suffix), size - 1
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) else size - 1
    if start >= size or end < start:
        raise ValueError("range not satisfiable")
    return start, min(end, size - 1)


def is_faststart_mp4(path):
    """mp4 の moov が mdat より前にあるか（ストリーミング再生可能か）。
    旧方式の .ts.mp4（中身は MPEG-TS）や moov 後置は False。"""
    import struct
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            off = 0
            seen_mdat = False
            while off + 8 <= size:
                f.seek(off)
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                sz, typ = struct.unpack(">I4s", hdr)
                if sz == 1:
                    sz = struct.unpack(">Q", f.read(8))[0]
                elif sz == 0:
                    sz = size - off
                if sz <= 0:
                    break
                if typ == b"moov":
                    return not seen_mdat
                if typ == b"mdat":
                    seen_mdat = True
                off += sz
    except (OSError, struct.error):
        pass
    return False


def legacy_target_name(filename):
    """変換が必要な旧形式なら変換先ファイル名、不要なら None。
    .ts.mp4/.mkv/.ts は .mp4 へ。素の .mp4 は moov 位置で別途判定する。"""
    for suffix in (".ts.mp4", ".mkv", ".ts"):
        if filename.endswith(suffix):
            return filename[: -len(suffix)] + ".mp4"
    return None


# --- 録画中の追っかけ再生 ---------------------------------------------------
# 録画中ファイルは拡張子 .mkv でも中身は MPEG-TS（yt-dlp が ffmpeg の
# mpegts 出力で書き続けている）。ブラウザは TS を
# <video> で直接再生できないため、ffmpeg で断片化MP4（fMP4）へ
# コピー変換（再エンコードなし）しながら配信する。AAC は ADTS 形式のため
# aac_adtstoasc が必須（無いと muxer がエラーで止まる）。
_LIVE_LOCK = threading.Lock()
_LIVE_COUNT = 0


def live_start_offset(size, from_start=False):
    """追っかけ再生の供給開始位置。既定は末尾 LIVE_TAIL_BYTES 分だけ遡る
    （ほぼライブ端から）。TSパケット境界（188バイト）に整列させる。
    途中から供給しても ffmpeg が PAT/PMT とキーフレームで再同期する。"""
    if from_start or size <= LIVE_TAIL_BYTES:
        return 0
    offset = size - LIVE_TAIL_BYTES
    return offset - (offset % 188)


def feed_growing_file(path, out_pipe, stop_event, still_recording=None,
                      from_start=False, idle_limit=180):
    """書き込み中ファイルを追いかけて out_pipe（ffmpeg の stdin）へ流す。
    EOF に達しても、録画が続いている間は新規データを待って流し続ける。
    録画終了（still_recording が False）を検知したら、残りを流し切って
    パイプを閉じる。セグメント切替（_p2 等）で別ファイルになった場合も
    ここでは追わずに終了する（再生し直せば新しいセグメントから流れる）。"""
    last_data_at = time.time()
    last_check_at = 0.0
    try:
        with open(path, "rb") as f:
            try:
                size = os.fstat(f.fileno()).st_size
            except OSError:
                size = 0
            f.seek(live_start_offset(size, from_start))
            while not stop_event.is_set():
                chunk = f.read(256 * 1024)
                if chunk:
                    out_pipe.write(chunk)
                    out_pipe.flush()
                    last_data_at = time.time()
                    continue
                now = time.time()
                if now - last_data_at > idle_limit:
                    log("live feed idle timeout: %s" % path)
                    break
                if still_recording is not None \
                        and now - last_check_at >= 2:
                    last_check_at = now
                    if not still_recording():
                        # 終了直後の書き残しを流し切ってから終わる
                        chunk = f.read()
                        if chunk:
                            out_pipe.write(chunk)
                            out_pipe.flush()
                        break
                stop_event.wait(0.25)
    except (BrokenPipeError, OSError):
        pass
    finally:
        try:
            out_pipe.close()
        except (BrokenPipeError, OSError):
            pass


def open_live_stream(path, from_start=False, still_recording=None):
    """録画中ファイルを断片化MP4へ変換する ffmpeg を起動する。
    戻り値: (proc, stop_event, feeder_thread)。proc.stdout が再生用
    ストリーム。呼び出し側は読み終わったら stop_event を立てて
    proc を terminate すること。"""
    proc = subprocess.Popen(
        [FFMPEG, "-nostdin", "-v", "error",
         "-protocol_whitelist", FFMPEG_PIPE_PROTOCOLS,
         "-fflags", "+genpts", "-i", "pipe:0",
         "-map", "0:v:0", "-map", "0:a?", "-c", "copy",
         "-bsf:a", "aac_adtstoasc",
         "-avoid_negative_ts", "make_zero",
         "-movflags", "frag_keyframe+empty_moov+default_base_moof",
         "-frag_duration", "1000000",
         "-f", "mp4", "pipe:1"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL)
    stop_event = threading.Event()
    feeder = threading.Thread(
        target=feed_growing_file,
        args=(path, proc.stdin, stop_event),
        kwargs={"still_recording": still_recording,
                "from_start": from_start},
        daemon=True)
    feeder.start()
    return proc, stop_event, feeder


def check_channel_status(streamer):
    """Live status via the provider layer.
    Returns (status, error); status is one of providers.STATUS_* or None
    on error.  Providers without a status source return unknown."""
    return providers.check_status(streamer)


# Backwards-compatible alias (internal name only).
check_room_status = check_channel_status


class Manager:
    def __init__(self):
        self.lock = threading.RLock()
        self.active = {}       # streamer -> dict(proc, source, started, url)
        self.history = []      # 終了した録画（新しい順、最大20件）
        self.watchlist = []    # 配信者名リスト
        self.watch_disabled = set()  # ON/OFFトグルでOFFにした配信者（永続化）
        self.last_status = {}  # streamer -> dict(status, checked_at, error)
        self.next_poll_at = {}    # streamer -> 次回確認時刻（epoch）
        self.fast_poll_until = {}  # streamer -> 高速確認の終了時刻（epoch）
        self._prev_external = set()  # 前回検出したSSH起動分の配信者
        self._manual_stop_at = {}  # streamer -> 手動停止時刻（高速確認の誤発火防止）
        self.suppressed = set()  # 手動停止した自動録画。offline確認まで再開しない
        self.cooldown_until = {}  # streamer -> epoch
        self.fail_count = {}   # streamer -> 連続失敗回数
        self.manual_stop = set()  # 手動停止した配信者（クールダウン対象外）
        self.auto_watch_enabled = AUTO_WATCH_DEFAULT
        self.auto_watch_excluded = set()  # 待機削除済み。自動追加の対象外
        self.favorites = set()  # お気に入りの relpath（自動削除の対象外）
        self.progress = {}      # relpath -> {position, duration, updated}
        # 停止した録画（再開ボタン用）。古い順に並べる
        self.stopped_recordings = []
        self.load_watchlist()
        self.load_watch_disabled()
        self.load_auto_watch()
        self.load_favorites()
        self.load_progress()
        self.load_stopped_recordings()

    # --- 待機リスト永続化 ---------------------------------------------------
    def load_watchlist(self):
        try:
            with open(WATCHLIST_FILE, "r", encoding="utf-8") as f:
                names = []
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    name = streamer_from_input(line)
                    if name and name not in names:
                        names.append(name)
                self.watchlist = names
        except FileNotFoundError:
            self.watchlist = []
        log("watchlist loaded: %s" % (", ".join(self.watchlist) or "(empty)"))

    def save_watchlist(self):
        os.makedirs(os.path.dirname(WATCHLIST_FILE) or ".", exist_ok=True)
        tmp = WATCHLIST_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("# 待機リスト（1行1配信者）。WebUIからも編集できる\n")
            for name in self.watchlist:
                f.write(name + "\n")
        os.replace(tmp, WATCHLIST_FILE)

    # --- 待機ON/OFFトグル永続化 ----------------------------------------------
    def load_watch_disabled(self):
        try:
            with open(WATCH_DISABLED_FILE, "r", encoding="utf-8") as f:
                self.watch_disabled = {
                    line.strip() for line in f
                    if line.strip() and not line.startswith("#")
                    and STREAMER_RE.match(line.strip())}
        except FileNotFoundError:
            self.watch_disabled = set()
        except OSError as e:
            log("watch-disabled load failed: %s" % e)
            self.watch_disabled = set()
        # 待機リストにいない人のOFF記録は残さない
        self.watch_disabled &= set(self.watchlist)
        if self.watch_disabled:
            log("watch disabled (toggle OFF): %s"
                % ", ".join(sorted(self.watch_disabled)))

    def save_watch_disabled(self):
        os.makedirs(os.path.dirname(WATCH_DISABLED_FILE) or ".", exist_ok=True)
        tmp = WATCH_DISABLED_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("# 待機ON/OFFトグルでOFFにした配信者（1行1人）。"
                    "リストには残るがポーリングしない\n")
            for name in sorted(self.watch_disabled):
                f.write(name + "\n")
        os.replace(tmp, WATCH_DISABLED_FILE)

    def watch_enabled(self, streamer):
        return streamer in self.watchlist \
            and streamer not in self.watch_disabled

    def watch_set_enabled(self, streamer, enabled=None):
        """待機トグルの切り替え。enabled=None なら反転。
        戻り値: (成功したか, メッセージ, 現在ONか)"""
        with self.lock:
            if streamer not in self.watchlist:
                return False, "%s は待機リストにいない" % streamer, False
            current = streamer not in self.watch_disabled
            target = (not current) if enabled is None else bool(enabled)
            if target:
                self.watch_disabled.discard(streamer)
                # ONに戻したらすぐ状態を確認する。手動停止の抑制も、
                # 本人の明示操作として解除する（クールダウンはそのまま）。
                self.suppressed.discard(streamer)
                self.next_poll_at[streamer] = 0
            else:
                self.watch_disabled.add(streamer)
                self.fast_poll_until.pop(streamer, None)
            self.save_watch_disabled()
        log("watch toggle: %s -> %s" % (streamer, "ON" if target else "OFF"))
        return True, ("%s の待機を%sにした" % (streamer, "ON" if target else "OFF")
                      + ("" if target else "（リストには残るが確認しない）")), target

    # --- 配信終了後の高速ポーリング -------------------------------------------
    def _trigger_fast_poll_locked(self, streamer, now, reason):
        """配信終了直後の高速確認を開始する（lock保持前提）。
        OFF・待機リスト外・無効設定・直近の手動停止では発火しない。"""
        if POLL_FAST_WINDOW <= 0 or not self.watch_enabled(streamer):
            return False
        if now - self._manual_stop_at.get(streamer, 0) < 120:
            return False
        self.fast_poll_until[streamer] = now + POLL_FAST_WINDOW
        # 次回確認を高速間隔以内に引き寄せる（既に期限切れならそのまま即確認）
        nxt = self.next_poll_at.get(streamer)
        if nxt is None or nxt > now + POLL_FAST_INTERVAL:
            self.next_poll_at[streamer] = now + POLL_FAST_INTERVAL
        log("fast poll start: %s (%s) every %ds for %ds"
            % (streamer, reason, POLL_FAST_INTERVAL, POLL_FAST_WINDOW))
        return True

    def _poll_interval_for_locked(self, streamer, now):
        if self.fast_poll_until.get(streamer, 0) > now:
            return POLL_FAST_INTERVAL
        return POLL_INTERVAL

    # --- 自動待機追加の設定・除外リスト永続化 ---------------------------------
    def load_auto_watch(self):
        try:
            with open(AUTO_WATCH_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self.auto_watch_enabled = bool(data.get("enabled", False))
                excluded = data.get("excluded", [])
                if isinstance(excluded, list):
                    self.auto_watch_excluded = {
                        name for name in excluded
                        if isinstance(name, str) and STREAMER_RE.match(name)}
        except FileNotFoundError:
            pass  # 初期値は AUTO_WATCH_RECORDED のまま
        except (OSError, ValueError) as e:
            log("auto-watch settings load failed: %s" % e)
        log("auto-watch: enabled=%s excluded=%s"
            % (self.auto_watch_enabled,
               ", ".join(sorted(self.auto_watch_excluded)) or "(none)"))

    def save_auto_watch(self):
        os.makedirs(os.path.dirname(AUTO_WATCH_FILE) or ".", exist_ok=True)
        tmp = AUTO_WATCH_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"enabled": self.auto_watch_enabled,
                       "excluded": sorted(self.auto_watch_excluded)}, f,
                      ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, AUTO_WATCH_FILE)

    def _auto_watch_add_locked(self, streamer, clear_exclusion=False):
        """自動追加の実処理（lock保持前提）。追加したら True。
        除外中は clear_exclusion のときだけ解除して追加する。"""
        if not self.auto_watch_enabled:
            return False
        if streamer in self.auto_watch_excluded:
            if not clear_exclusion:
                return False
            self.auto_watch_excluded.discard(streamer)
            self.save_auto_watch()
            log("auto-watch exclusion cleared by manual recording: %s" % streamer)
        if streamer in self.watchlist:
            # 既にいる人のON/OFFは変えない（明示的にOFFした人を勝手に戻さない）
            return False
        self.watchlist.append(streamer)
        self.next_poll_at[streamer] = 0
        self.save_watchlist()
        log("watch add (auto): %s" % streamer)
        return True

    def import_recorded_locked(self):
        """既存の録画済み配信者を待機リストへ追加する（lock保持前提）。
        待機リストにある人と除外中の人は除く。追加した名前のリストを返す。"""
        added = []
        for streamer in recorded_streamers():
            if streamer in self.watchlist \
                    or streamer in self.auto_watch_excluded:
                continue
            self.watchlist.append(streamer)
            self.next_poll_at[streamer] = 0
            added.append(streamer)
        if added:
            self.save_watchlist()
            log("watch import recorded: %s" % ", ".join(added))
        return added

    def import_recorded(self):
        with self.lock:
            return self.import_recorded_locked()

    def set_auto_watch(self, enabled, include_existing=False):
        """トグルを切り替えて永続化する。戻り値: 追加した配信者名のリスト。
        include_existing のときだけ、ON化と同時に既存の録画済みも追加する。"""
        with self.lock:
            self.auto_watch_enabled = bool(enabled)
            self.save_auto_watch()
            added = []
            if self.auto_watch_enabled and include_existing:
                added = self.import_recorded_locked()
        log("auto-watch set: enabled=%s include_existing=%s added=%s"
            % (self.auto_watch_enabled, include_existing,
               ", ".join(added) or "(none)"))
        return added

    def clear_auto_watch_exclusion(self, streamer):
        """除外だけを解除する（待機リストへは入れない）。"""
        with self.lock:
            if streamer not in self.auto_watch_excluded:
                return False
            self.auto_watch_excluded.discard(streamer)
            self.save_auto_watch()
        log("auto-watch exclusion cleared: %s" % streamer)
        return True

    # --- お気に入り・再生位置・削除（動画ライブラリ） -------------------------
    def load_favorites(self):
        try:
            with open(FAVORITES_FILE, "r", encoding="utf-8") as f:
                self.favorites = {
                    line.strip() for line in f
                    if line.strip() and not line.startswith("#")
                    and safe_media_path(line.strip())}
        except FileNotFoundError:
            self.favorites = set()
        except OSError as e:
            log("favorites load failed: %s" % e)
            self.favorites = set()

    def save_favorites(self):
        os.makedirs(os.path.dirname(FAVORITES_FILE) or ".", exist_ok=True)
        tmp = FAVORITES_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("# お気に入り（1行1件 <streamer>/<filename>）。"
                    "自動削除（cleanup）の対象外\n")
            for relpath in sorted(self.favorites):
                f.write(relpath + "\n")
        os.replace(tmp, FAVORITES_FILE)

    def set_favorite(self, relpath, favorite=None):
        """お気に入り登録/解除。favorite=None ならトグル。
        戻り値: (成功したか, メッセージ, 現在お気に入りか)"""
        path = safe_media_path(relpath)
        if not path or not os.path.isfile(path):
            return False, "対象の動画が見つからない", False
        with self.lock:
            current = relpath in self.favorites
            target = (not current) if favorite is None else bool(favorite)
            if target:
                self.favorites.add(relpath)
            else:
                self.favorites.discard(relpath)
            self.save_favorites()
        log("favorite %s: %s" % ("add" if target else "remove", relpath))
        return True, ("お気に入りに追加した（自動削除の対象外）" if target
                      else "お気に入りを解除した"), target

    def load_progress(self):
        try:
            with open(PROGRESS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self.progress = {
                    k: v for k, v in data.items()
                    if isinstance(k, str) and safe_media_path(k)
                    and isinstance(v, dict)
                    and isinstance(v.get("position"), (int, float))
                    and v["position"] > 0}
        except FileNotFoundError:
            self.progress = {}
        except (OSError, ValueError) as e:
            log("playback progress load failed: %s" % e)
            self.progress = {}

    def save_progress(self):
        os.makedirs(os.path.dirname(PROGRESS_FILE) or ".", exist_ok=True)
        tmp = PROGRESS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.progress, f, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, PROGRESS_FILE)

    def set_progress(self, relpath, position, duration=None):
        """再生位置を保存する。最後まで見た（残り10秒未満 or 95%以上）ら
        続き位置を消す。戻り値: 保存した位置（消した場合は 0）"""
        path = safe_media_path(relpath)
        if not path or not os.path.isfile(path):
            return None
        try:
            position = float(position)
            duration = float(duration) if duration else None
        except (TypeError, ValueError):
            return None
        if position < 0 or position > 7 * 24 * 3600:
            return None
        finished = bool(duration and duration > 0 and (
            position >= duration - 10 or position >= duration * 0.95))
        with self.lock:
            if finished or position < 5:
                self.progress.pop(relpath, None)
                self.save_progress()
                return 0
            self.progress[relpath] = {
                "position": position, "duration": duration,
                "updated": time.time()}
            self.save_progress()
        return position

    # --- 停止した録画の記録・再開 ---------------------------------------------
    def _bootstrap_stopped_recordings(self):
        """記録ファイルが無い初回起動だけ、直近に終わった録画から
        「止めた録画」を推定で引き継ぐ（この機能の導入前に更新作業で
        止めた分を再開ボタンで拾えるようにするため）。
        自然に終わった配信も混ざり得るが、一覧に名前と理由が出るだけで
        自動再開はしない。再開時に live か確認し、違えばスキップする。"""
        if STOPPED_BOOTSTRAP_WINDOW <= 0:
            return []
        now = time.time()
        active_names = {p["streamer"] for p in scan_record_processes()}
        latest = {}  # streamer -> 最新ファイルの mtime
        try:
            streamers = os.listdir(BASE_DIR)
        except OSError:
            return []
        for entry in streamers:
            channel = channel_from_storage_dir(entry)
            if channel is None or channel.key in active_names:
                continue
            streamer = channel.key
            directory = os.path.join(BASE_DIR, entry)
            if not os.path.isdir(directory):
                continue
            try:
                names = os.listdir(directory)
            except OSError:
                continue
            for name in names:
                if name.startswith(".") or not (
                        name.endswith(MEDIA_EXTS)
                        or name.endswith(".ts.mp4")):
                    continue
                try:
                    st = os.stat(os.path.join(directory, name))
                except OSError:
                    continue
                if st.st_size == 0:
                    continue
                if now - STOPPED_BOOTSTRAP_WINDOW <= st.st_mtime <= now + 300:
                    if st.st_mtime > latest.get(streamer, 0):
                        latest[streamer] = st.st_mtime
        # 直近のものから最大10人まで（古い順に並べ直す）
        picked = sorted(latest.items(), key=lambda kv: kv[1], reverse=True)[:10]
        return [{"streamer": name, "source": "unknown",
                 "stopped_at": mtime, "reason": "before_update"}
                for name, mtime in sorted(picked, key=lambda kv: kv[1])]

    def load_stopped_recordings(self):
        try:
            with open(STOPPED_RECORDINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            self.stopped_recordings = self._bootstrap_stopped_recordings()
            # 空でもファイルを作り、次回起動で推定を繰り返さない
            self._save_stopped_recordings_locked()
            if self.stopped_recordings:
                log("stopped recordings bootstrapped from recent files: %s"
                    % ", ".join(e["streamer"]
                                for e in self.stopped_recordings))
            return
        except (OSError, ValueError) as e:
            log("stopped recordings load failed: %s" % e)
            self.stopped_recordings = []
            return
        entries = []
        seen = set()
        if isinstance(data, list):
            for entry in data:
                if not isinstance(entry, dict):
                    continue
                streamer = entry.get("streamer")
                if not isinstance(streamer, str) \
                        or not STREAMER_RE.match(streamer) \
                        or streamer in seen:
                    continue
                seen.add(streamer)
                stopped_at = entry.get("stopped_at")
                entries.append({
                    "streamer": streamer,
                    "source": entry.get("source")
                    if isinstance(entry.get("source"), str) else "unknown",
                    "stopped_at": float(stopped_at)
                    if isinstance(stopped_at, (int, float)) else 0,
                    "reason": entry.get("reason")
                    if isinstance(entry.get("reason"), str) else "manual",
                    "url": entry.get("url")
                    if isinstance(entry.get("url"), str) else None,
                })
        entries.sort(key=lambda e: e["stopped_at"])
        self.stopped_recordings = entries
        if entries:
            log("stopped recordings loaded: %s"
                % ", ".join(e["streamer"] for e in entries))

    def _save_stopped_recordings_locked(self):
        """停止記録を永続化する（lock保持前提。初回読み込み時も可）。
        保存失敗で録画操作自体を失敗させないため、例外はログだけ残す。"""
        try:
            os.makedirs(os.path.dirname(STOPPED_RECORDINGS_FILE) or ".",
                        exist_ok=True)
            tmp = STOPPED_RECORDINGS_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.stopped_recordings, f, ensure_ascii=False)
                f.write("\n")
            os.replace(tmp, STOPPED_RECORDINGS_FILE)
            return True
        except OSError as e:
            log("stopped recordings save failed: %s" % e)
            return False

    def _remember_stopped_locked(self, streamer, source, reason,
                                 stopped_at=None, url=None):
        """停止した配信者を再開用に記録する（lock保持前提）。"""
        self.stopped_recordings = [
            e for e in self.stopped_recordings
            if e["streamer"] != streamer]
        self.stopped_recordings.append({
            "streamer": streamer, "source": source,
            "stopped_at": stopped_at or time.time(), "reason": reason,
            "url": url,
        })
        self._save_stopped_recordings_locked()
        log("stopped recording remembered: %s (%s, %s)"
            % (streamer, source, reason))

    def _forget_stopped_locked(self, streamer):
        """録画が（再）開始したら停止記録から外す（lock保持前提）。"""
        before = len(self.stopped_recordings)
        self.stopped_recordings = [
            e for e in self.stopped_recordings
            if e["streamer"] != streamer]
        if len(self.stopped_recordings) != before:
            self._save_stopped_recordings_locked()

    def remove_stopped_recording(self, streamer):
        """停止記録から1人だけ外す（推定で混ざった分などを除く用）。"""
        with self.lock:
            before = len(self.stopped_recordings)
            self._forget_stopped_locked(streamer)
            removed = len(self.stopped_recordings) != before
        if removed:
            log("stopped recording removed from list: %s" % streamer)
        return removed

    def clear_stopped_recordings(self):
        """再開せずに停止記録だけ消す。戻り値: 消した件数"""
        with self.lock:
            count = len(self.stopped_recordings)
            self.stopped_recordings = []
            self._save_stopped_recordings_locked()
        if count:
            log("stopped recordings cleared: %d" % count)
        return count

    def remember_active_for_shutdown(self):
        """サービス再起動で止まる管理下の録画を、停止前に記録する。
        SSH起動分はサービス再起動では止まらないため含めない。
        戻り値: 記録した配信者名のリスト"""
        with self.lock:
            entries = [(name, info["source"], info.get("url"))
                       for name, info in self.active.items()]
            for streamer, source, url in entries:
                self._remember_stopped_locked(
                    streamer, source, "service_restart", url=url)
        return [name for name, _, _ in entries]

    def resume_stopped_recordings(self):
        """記録された停止済み配信者のうち、現在 live なものを
        まとめて録画再開する。offline/restricted 等はスキップする。
        再開・スキップ・既に録画中の分は記録から消し、同時録画上限や
        状態確認エラーで再開できなかった分だけ記録に残す。
        戻り値: (成功したか, メッセージ, 内訳dict)"""
        with self.lock:
            entries = [dict(e) for e in self.stopped_recordings]
        details = {"resumed": [], "already": [], "skipped": [], "kept": []}
        if not entries:
            return False, "再開できる停止記録はない", details
        active_names = {a["streamer"] for a in self.active_all()}
        for index, entry in enumerate(entries):
            streamer = entry["streamer"]
            if streamer in active_names:
                details["already"].append(streamer)
                continue
            if index:
                # サイト負荷を避けるため確認の間隔を空ける（ポーリングと同じ）
                time.sleep(1)
            if providers.supports_polling(streamer):
                status, err = check_channel_status(streamer)
                with self.lock:
                    self.last_status[streamer] = {
                        "status": status, "checked_at": time.time(),
                        "error": err,
                    }
                if status is None:
                    details["kept"].append(
                        (streamer, "状態確認エラー: %s" % (err or "不明")))
                    continue
                if status != providers.STATUS_LIVE:
                    details["skipped"].append((streamer, status))
                    continue
            # 状態確認できないプロバイダは、保存したURLでそのまま試す
            ok, msg = self.start_recording(
                streamer, "resume", url=entry.get("url"))
            if ok:
                details["resumed"].append(streamer)
                active_names.add(streamer)
            elif "既に録画中" in msg:
                details["already"].append(streamer)
                active_names.add(streamer)
            else:
                details["kept"].append((streamer, msg))
        kept_names = {name for name, _ in details["kept"]}
        snapshot_keys = {(e["streamer"], e["stopped_at"]) for e in entries}
        with self.lock:
            # 処理中に新しく止めた分（snapshotに無い記録）は残す
            self.stopped_recordings = [
                e for e in self.stopped_recordings
                if e["streamer"] in kept_names
                or (e["streamer"], e["stopped_at"]) not in snapshot_keys]
            self._save_stopped_recordings_locked()
        parts = []
        if details["resumed"]:
            parts.append("%d件を再開した（%s）" % (
                len(details["resumed"]), "、".join(details["resumed"])))
        if details["already"]:
            parts.append("%d件は既に録画中だった（%s）" % (
                len(details["already"]), "、".join(details["already"])))
        if details["skipped"]:
            parts.append("%d件をスキップした（%s）" % (
                len(details["skipped"]),
                "、".join("%s: %s" % item for item in details["skipped"])))
        if details["kept"]:
            parts.append("%d件は再開できず記録に残した（%s）" % (
                len(details["kept"]),
                "、".join("%s: %s" % item for item in details["kept"])))
        msg = "停止した録画の再開: " + "、".join(parts)
        log(msg)
        return bool(details["resumed"] or details["already"]), msg, details

    def delete_recording(self, relpath, active_paths=()):
        """録画済み動画を削除する。サムネイル・長さキャッシュ・お気に入り・
        再生位置も一緒に消す。録画中ファイルは削除しない。"""
        path = safe_media_path(relpath)
        if not path or not os.path.isfile(path):
            return False, "対象の動画が見つからない"
        real = os.path.realpath(path)
        if real in {os.path.realpath(p) for p in active_paths if p}:
            return False, "録画中のファイルは削除できない（先に停止してほしい）"
        try:
            st = os.stat(path)
        except OSError:
            return False, "対象の動画が見つからない"
        thumb = thumbnail_cache_path(relpath, st.st_size, st.st_mtime)
        try:
            os.remove(path)
        except OSError as e:
            return False, "削除に失敗した: %s" % e
        for extra in (thumb,):
            try:
                os.remove(extra)
            except OSError:
                pass
        with _DURATION_LOCK:
            cache = _load_duration_cache()
            stale = [k for k in cache if k.startswith(path + "|")]
            for key in stale:
                del cache[key]
            if stale:
                try:
                    tmp = _duration_cache_path() + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(cache, f)
                    os.replace(tmp, _duration_cache_path())
                except OSError:
                    pass
        with self.lock:
            if relpath in self.favorites:
                self.favorites.discard(relpath)
                self.save_favorites()
            if relpath in self.progress:
                self.progress.pop(relpath, None)
                self.save_progress()
        log("recording deleted: %s" % relpath)
        return True, "%s を削除した" % relpath

    def watch_add(self, streamer):
        with self.lock:
            # 手動で追加し直した場合は除外も解除する
            if streamer in self.auto_watch_excluded:
                self.auto_watch_excluded.discard(streamer)
                self.save_auto_watch()
            if streamer in self.watchlist:
                # 既にいる人を手動追加し直したらONに戻す
                if streamer in self.watch_disabled:
                    self.watch_disabled.discard(streamer)
                    self.save_watch_disabled()
                    self.next_poll_at[streamer] = 0
                    log("watch toggle: %s -> ON (manual re-add)" % streamer)
                return False
            self.watchlist.append(streamer)
            self.next_poll_at[streamer] = 0
            self.save_watchlist()
        log("watch add: %s" % streamer)
        return True

    def watch_remove(self, streamer):
        with self.lock:
            if streamer not in self.watchlist:
                return False
            self.watchlist.remove(streamer)
            self.suppressed.discard(streamer)
            self.watch_disabled.discard(streamer)
            self.fast_poll_until.pop(streamer, None)
            self.next_poll_at.pop(streamer, None)
            self.save_watch_disabled()
            # 削除した配信者が自動追加で勝手に戻らないよう除外に記録する
            self.auto_watch_excluded.add(streamer)
            self.save_watchlist()
            self.save_auto_watch()
        log("watch remove: %s (auto-watch excluded)" % streamer)
        return True

    # --- 録画開始・停止 -----------------------------------------------------
    def start_recording(self, streamer, source, url=None):
        """戻り値: (成功したか, メッセージ)"""
        if providers.is_generic_key(streamer) and not ALLOW_GENERIC_URLS:
            # 停止記録からの再開や待機リストに残った generic も含めて拒否
            return False, ("%s は未検証の汎用URL。ALLOW_GENERIC_URLS=1 を"
                           "設定しない限り録画しない" % streamer)
        if url:
            # 直接URLを渡された場合、そのURL自体も同じ許可判断を通す
            # （既知プロバイダの鍵と任意サイトのURLの組み合わせを防ぐ）
            url_channel = providers.parse_channel_input(
                url, "", allow_generic=ALLOW_GENERIC_URLS)
            key_channel = channel_from_key(streamer)
            if url_channel is None or key_channel is None \
                    or url_channel.provider_id != key_channel.provider_id:
                return False, ("URLが %s のプロバイダと一致しないか、"
                               "許可されていない" % streamer)
        with self.lock:
            if streamer in self.active:
                return False, "%s は既に録画中" % streamer
            # SSHから直接起動された分も二重録画・同時数に数える
            external = [p for p in scan_record_processes()
                        if p["streamer"] not in self.active]
            if any(p["streamer"] == streamer for p in external):
                return False, "%s は既に録画中（SSH起動分）" % streamer
            if len(self.active) + len(external) >= MAX_CONCURRENT:
                return False, "同時録画数の上限（%d）に達している" % MAX_CONCURRENT
            target_url = url or url_for(streamer)
            if not target_url:
                return False, ("%s のURLが分からない（generic は元のURLが要る）"
                               % streamer)
            try:
                validate_stream_url(target_url)
            except UnsafeUrl as e:
                return False, "URLを受け付けられない: %s" % e
            log_dir = os.path.join(BASE_DIR, "logs")
            os.makedirs(log_dir, exist_ok=True)
            log_path = os.path.join(
                log_dir, "daemon-%s-%s.log" % (storage_dir_for(streamer), time.strftime("%Y%m%d_%H%M%S")))
            env = child_env()
            try:
                with open(log_path, "ab") as log_f:
                    proc = subprocess.Popen(
                        [RECORD_SCRIPT, "--channel-key", streamer, target_url],
                        stdout=log_f, stderr=subprocess.STDOUT,
                        stdin=subprocess.DEVNULL, env=env,
                        start_new_session=True)
            except Exception as e:
                return False, "起動失敗: %s" % e
            self.active[streamer] = {
                "proc": proc, "source": source,
                "started": time.time(), "url": target_url,
            }
            self.suppressed.discard(streamer)
            # 録画が始まったら、停止記録と終了直後の高速確認は役目を終える
            self._forget_stopped_locked(streamer)
            self.fast_poll_until.pop(streamer, None)
            # 自動待機追加ONなら、WebUIから手動録画した配信者を待機へ入れる。
            # 本人が始めた録画なので、除外中でも解除して追加する。
            auto_added = False
            if source in ("manual", "resume"):
                auto_added = self._auto_watch_add_locked(
                    streamer, clear_exclusion=True)
        log("record start: %s (%s) pid=%d" % (streamer, source, proc.pid))
        threading.Thread(target=self._reaper, args=(streamer, proc),
                         daemon=True).start()
        msg = "%s の録画を開始した" % streamer
        if auto_added:
            msg += "（待機リストにも追加した）"
        return True, msg

    def _reaper(self, streamer, proc):
        rc = proc.wait()
        with self.lock:
            info = self.active.pop(streamer, None)
            started = info["started"] if info else time.time()
            source = info["source"] if info else "?"
            duration = time.time() - started
            self.history.insert(0, {
                "streamer": streamer, "source": source,
                "started": started, "ended": time.time(), "rc": rc,
            })
            del self.history[20:]
            # 再開ループ防止: 短時間で失敗したら指数バックオフ、
            # 長く録れた場合は短いクールダウンだけ置く（配信継続なら再開する）。
            # 手動停止は失敗ではないのでクールダウンなし
            # （自動録画の再開抑制は suppressed 側で担保する）。
            manual = streamer in self.manual_stop
            if manual:
                self.manual_stop.discard(streamer)
                self.fail_count[streamer] = 0
                cool = 0
            elif rc != 0 and duration < 120:
                n = self.fail_count.get(streamer, 0) + 1
                self.fail_count[streamer] = n
                cool = min(1800, 300 * (2 ** (n - 1)))
            else:
                self.fail_count[streamer] = 0
                cool = 60
            ended_at = time.time()
            self.cooldown_until[streamer] = ended_at + cool
            # 配信終了直後は高速確認する（すぐ再開する配信対策）。
            # 手動停止は「終わった」のではなく止めただけなので発火しない。
            if not manual:
                self._trigger_fast_poll_locked(
                    streamer, ended_at, "recording ended")
        log("record end: %s rc=%d duration=%ds cooldown=%ds"
            % (streamer, rc, int(duration), cool))

    def stop_recording(self, streamer, reason="manual"):
        with self.lock:
            info = self.active.get(streamer)
            if not info:
                return False, "%s は録画していない" % streamer
            proc = info["proc"]
            self.manual_stop.add(streamer)
            self._manual_stop_at[streamer] = time.time()
            self.fast_poll_until.pop(streamer, None)
            # 再開ボタンで戻せるよう、止める前に記録しておく
            # （サービス再起動時は remember_active_for_shutdown でも記録済み）
            self._remember_stopped_locked(streamer, info["source"], reason, url=info.get("url"))
            # 手動停止したら、offlineを確認するまで待機の自動再開をしない。
            # 種別を問わない（手動録画でも待機ONなら数分で勝手に戻って
            # しまうため。更新作業で止めたのに再開する、を防ぐ）。
            # サービス再起動による停止は対象外（復帰後の自動再開を許す）。
            if reason == "manual" and streamer in self.watchlist:
                self.suppressed.add(streamer)
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            try:
                proc.terminate()
            except Exception:
                pass
        log("record stop requested: %s" % streamer)
        return True, "%s の停止を指示した（remux完了まで少し待つ）" % streamer

    def stop_external(self, streamer, pid):
        """SSH起動分の record.sh を止める。PID再利用対策として、
        送信直前に /proc で同じ配信者の record.sh か再確認する。"""
        target = None
        for proc in scan_record_processes():
            if proc["pid"] == pid and proc["streamer"] == streamer:
                target = proc
                break
        if target is None:
            return False, "%s の録画プロセス（pid=%d）が見つからない" % (streamer, pid)
        with self.lock:
            if streamer in self.active:
                return self.stop_recording(streamer)
            self._manual_stop_at[streamer] = time.time()
            self.fast_poll_until.pop(streamer, None)
            # 再開ボタンで戻せるよう記録し、待機の自動再開も抑える
            self._remember_stopped_locked(streamer, "ssh", "manual")
            suppressed_added = streamer in self.watchlist \
                and streamer not in self.suppressed
            if streamer in self.watchlist:
                self.suppressed.add(streamer)
        try:
            os.killpg(target["pgid"], signal.SIGTERM)
        except PermissionError:
            with self.lock:
                self._forget_stopped_locked(streamer)
                if suppressed_added:
                    self.suppressed.discard(streamer)
            return False, ("権限不足で止められない。SSHで kill %d を実行してほしい"
                           % pid)
        except ProcessLookupError:
            with self.lock:
                self._forget_stopped_locked(streamer)
                if suppressed_added:
                    self.suppressed.discard(streamer)
            return False, "%s は既に終了している" % streamer
        log("record stop requested (external): %s pid=%d" % (streamer, pid))
        return True, "%s の停止を指示した（remux完了まで少し待つ）" % streamer

    def active_all(self):
        """WebUI/自動/SSH の全録画中を統合した一覧。"""
        with self.lock:
            managed = {
                name: {"source": info["source"], "started": info["started"],
                       "url": info["url"], "pid": info["proc"].pid}
                for name, info in self.active.items()
            }
        managed_pids = {v["pid"] for v in managed.values()}
        now = time.time()
        result = []
        seen = set()
        for proc in scan_record_processes():
            streamer = proc["streamer"]
            if streamer in seen:
                continue
            seen.add(streamer)
            info = managed.get(streamer)
            if info and proc["pid"] in managed_pids:
                source = info["source"]
                started = info["started"]
                url = info["url"]
            elif info:
                # 管理下のはずだがPIDが一致しない（子孫等）。管理情報を優先
                source = info["source"]
                started = info["started"]
                url = info["url"]
            else:
                source = "ssh"
                started = proc["started"] or now
                url = proc["url"]
            path, size = _active_file_for(streamer, started)
            result.append({
                "streamer": streamer, "source": source,
                "started": started, "elapsed_sec": int(now - started),
                "url": url, "pid": proc["pid"],
                "page_url": url_for(streamer, fallback=url),
                "live_url": "/live/%s" % urllib.parse.quote(streamer, safe=""),
                "size_bytes": size, "path": path,
            })
        # /proc に出ていない管理下プロセス（起動直後等）も落とさない
        for streamer, info in managed.items():
            if streamer in seen:
                continue
            path, size = _active_file_for(streamer, info["started"])
            result.append({
                "streamer": streamer, "source": info["source"],
                "started": info["started"],
                "elapsed_sec": int(now - info["started"]),
                "url": info["url"], "pid": info["pid"],
                "page_url": url_for(streamer, fallback=info["url"]),
                "live_url": "/live/%s" % urllib.parse.quote(streamer, safe=""),
                "size_bytes": size, "path": path,
            })
        result.sort(key=lambda x: x["started"])
        return result

    # --- 旧形式ファイルの faststart 化（ストリーミング再生用） ----------------
    def convert_legacy_once(self):
        """旧方式の録画（.ts.mp4/.mkv/.ts、moov後置mp4）を faststart MP4 へ
        remux する。録画中・直近更新ファイルは触らない。変換件数を返す。"""
        active_paths = {os.path.realpath(a["path"])
                        for a in self.active_all() if a.get("path")}
        converted = 0
        try:
            streamers = os.listdir(BASE_DIR)
        except OSError:
            return 0
        for streamer in streamers:
            if channel_from_storage_dir(streamer) is None:
                continue
            directory = os.path.join(BASE_DIR, streamer)
            if not os.path.isdir(directory):
                continue
            try:
                names = os.listdir(directory)
            except OSError:
                continue
            for name in names:
                target = legacy_target_name(name)
                if target is None and name.endswith(".mp4"):
                    target = name  # moov 後置なら同じ名前で作り直す
                if target is None:
                    continue
                src = os.path.join(directory, name)
                dst = os.path.join(directory, target)
                if os.path.realpath(src) in active_paths:
                    continue
                try:
                    st = os.stat(src)
                except OSError:
                    continue
                if st.st_size == 0 or time.time() - st.st_mtime < 60:
                    continue
                if name == target and is_faststart_mp4(src):
                    continue
                if name != target and os.path.exists(dst):
                    continue
                tmp = os.path.join(
                    directory, name.rsplit(".", 1)[0] + ".faststart.tmp.mp4")
                try:
                    rc = subprocess.run(
                        [FFMPEG, "-nostdin", "-v", "error", "-y",
                         "-protocol_whitelist", FFMPEG_FILE_PROTOCOLS,
                         "-i", src, "-c", "copy",
                         "-movflags", "+faststart", tmp],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        timeout=1800).returncode
                except Exception:
                    rc = 1
                if rc != 0 or not os.path.isfile(tmp) \
                        or os.path.getsize(tmp) == 0 \
                        or not is_faststart_mp4(tmp):
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                    log("legacy convert failed (kept): %s/%s" % (streamer, name))
                    continue
                try:
                    os.utime(tmp, (st.st_atime, st.st_mtime))
                    os.replace(tmp, dst)
                    if name != target:
                        os.remove(src)
                        # お気に入り・再生位置の参照先も追随させる
                        old_rel = "%s/%s" % (streamer, name)
                        new_rel = "%s/%s" % (streamer, target)
                        with self.lock:
                            if old_rel in self.favorites:
                                self.favorites.discard(old_rel)
                                self.favorites.add(new_rel)
                                self.save_favorites()
                            if old_rel in self.progress:
                                self.progress[new_rel] = \
                                    self.progress.pop(old_rel)
                                self.save_progress()
                except OSError as e:
                    log("legacy convert replace failed: %s/%s: %s"
                        % (streamer, name, e))
                    continue
                converted += 1
                log("legacy converted to faststart mp4: %s/%s -> %s"
                    % (streamer, name, target))
        return converted

    def convert_legacy_loop(self, stop_event):
        # 起動直後に1回、その後は1時間ごとに旧形式が残っていないか見る
        while not stop_event.is_set():
            try:
                self.convert_legacy_once()
            except Exception as e:
                log("legacy convert error: %s" % e)
            stop_event.wait(3600)

    # --- 待機ポーリング -------------------------------------------------------
    # 配信者ごとに次回確認時刻（next_poll_at）を持つ。通常は
    # POLL_INTERVAL_SEC ごと、配信終了直後の高速確認中は
    # POLL_FAST_INTERVAL_SEC ごと。OFFの配信者は確認しない。
    def poll_once(self, now=None):
        """ONの待機配信者を全員今すぐ確認する（手動・テスト用）。"""
        self._poll(now=now, force=True)

    def poll_due(self, now=None):
        """確認期限が来た配信者だけ確認する（poll_loop 用）。
        APIを叩かない回でもSSH起動分の終了検知は行う。"""
        self._poll(now=now, force=False)

    def _poll(self, now=None, force=False):
        now = time.time() if now is None else now
        external = scan_record_processes()
        external_names = {p["streamer"] for p in external}
        with self.lock:
            # 自動待機追加ONなら、SSHから手動起動された録画の配信者も
            # 待機へ入れる。ただし除外中（待機削除済み）の人は戻さない。
            if self.auto_watch_enabled:
                for proc in external:
                    if proc["streamer"] not in self.active:
                        self._auto_watch_add_locked(proc["streamer"])
            # SSH起動分の録画が消えた＝配信終了（か手動停止）。
            # 管理下の録画は reaper 側で高速確認を発火させる。
            for name in self._prev_external - external_names:
                if name not in self.active:
                    self._trigger_fast_poll_locked(
                        name, now, "external recording ended")
            self._prev_external = set(external_names)
            targets = []
            for name in self.watchlist:
                if name in self.watch_disabled:
                    continue
                if force or self.next_poll_at.get(name, 0) <= now:
                    targets.append(name)
        for streamer in targets:
            with self.lock:
                if not self.watch_enabled(streamer):
                    continue  # 確認待ちの間にOFF/削除された
                recording = streamer in self.active \
                    or streamer in external_names
                if recording:
                    # 録画中はAPIを叩かない。終了は reaper / SSH終了検知で
                    # 高速確認へ引き継ぐので、次回は通常間隔でよい
                    self.next_poll_at[streamer] = now + POLL_INTERVAL
            if recording:
                continue
            if not providers.supports_polling(streamer):
                with self.lock:
                    self.last_status[streamer] = {
                        "status": providers.STATUS_UNKNOWN,
                        "checked_at": now,
                        "error": "このプロバイダは待機（自動検知）未対応",
                    }
                    self.next_poll_at[streamer] = now + POLL_INTERVAL
                continue
            status, err = check_channel_status(streamer)
            start = False
            with self.lock:
                prev_status = self.last_status.get(streamer, {}).get("status")
                self.last_status[streamer] = {
                    "status": status, "checked_at": now, "error": err,
                }
                if status != providers.STATUS_LIVE:
                    # offline等を確認したら手動停止の抑制を解除する
                    self.suppressed.discard(streamer)
                    # live から終わった直後は高速確認する
                    # （いったん終了してすぐ再開する配信対策）
                    if prev_status == providers.STATUS_LIVE and status is not None:
                        self._trigger_fast_poll_locked(
                            streamer, now, "stream ended")
                suppressed = streamer in self.suppressed
                cooling = now < self.cooldown_until.get(streamer, 0)
                start = status == providers.STATUS_LIVE and not suppressed and not cooling
                if not start:
                    # 次回確認時刻を確定する。高速確認中は短い間隔、
                    # 高速確認の期限を過ぎたら通常間隔へ戻る
                    self.next_poll_at[streamer] = \
                        now + self._poll_interval_for_locked(streamer, now)
            if err:
                log("poll %s: error %s" % (streamer, err))
            elif start:
                ok, msg = self.start_recording(streamer, "auto")
                log("poll %s: live -> %s" % (streamer, msg))
                with self.lock:
                    # 開始できたら高速確認は終了（start_recording でも消す）。
                    # 上限等で開始できなかったら高速確認を続けて再判定する
                    if ok:
                        self.fast_poll_until.pop(streamer, None)
                        self.next_poll_at[streamer] = now + POLL_INTERVAL
                    else:
                        self.next_poll_at[streamer] = \
                            now + self._poll_interval_for_locked(streamer, now)
            # サイト負荷を避けるため配信者ごとに少し間隔を空ける
            time.sleep(1)

    def poll_loop(self, stop_event):
        # 起動直後は少し待ってから初回チェック。
        # 以後は5秒ごとに起きて、期限が来た配信者だけ確認する
        # （高速確認30秒・通常180秒の配信者別スケジュールに対応）。
        if stop_event.wait(5):
            return
        while not stop_event.is_set():
            try:
                self.poll_due()
            except Exception as e:
                log("poll error: %s" % e)
            stop_event.wait(5)

    def snapshot(self):
        active = self.active_all()
        active_names = {a["streamer"] for a in active}
        with self.lock:
            now = time.time()
            watch = []
            for name in self.watchlist:
                st = self.last_status.get(name, {})
                fast_until = self.fast_poll_until.get(name)
                watch.append({
                    "streamer": name,
                    "enabled": name not in self.watch_disabled,
                    "status": st.get("status"),
                    "checked_at": st.get("checked_at"),
                    "error": st.get("error"),
                    "recording": name in active_names,
                    "suppressed": name in self.suppressed,
                    "cooldown_until": self.cooldown_until.get(name),
                    "fast_polling": bool(fast_until and fast_until > now),
                    "fast_poll_until": fast_until,
                    "next_poll_at": self.next_poll_at.get(name),
                    "poll_interval_sec":
                        self._poll_interval_for_locked(name, now),
                })
            return {
                "active": active, "watchlist": watch,
                "history": list(self.history),
                "stopped_recordings": [dict(e)
                                       for e in self.stopped_recordings],
                "max_concurrent": MAX_CONCURRENT,
                "poll_interval_sec": POLL_INTERVAL,
                "poll_fast_interval_sec": POLL_FAST_INTERVAL,
                "poll_fast_window_sec": POLL_FAST_WINDOW,
                "auto_watch_enabled": self.auto_watch_enabled,
                "auto_watch_excluded": sorted(self.auto_watch_excluded),
                "favorites": sorted(self.favorites),
                "progress": dict(self.progress),
                "disk": disk_usage_info(),
            }


MANAGER = Manager()
STOP_EVENT = threading.Event()


def fmt_time(epoch):
    if not epoch:
        return "-"
    return time.strftime("%m-%d %H:%M", time.localtime(epoch))


def fmt_elapsed(sec):
    h, rem = divmod(int(sec), 3600)
    m, s = divmod(rem, 60)
    return "%d:%02d:%02d" % (h, m, s) if h else "%d:%02d" % (m, s)


def fmt_size(num):
    size = float(num or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return "%.0f%s" % (size, unit) if unit == "B" else "%.1f%s" % (size, unit)
        size /= 1024
    return "%.1fTB" % size


def fmt_duration(sec):
    if sec is None:
        return "-"
    return fmt_elapsed(int(sec))


SOURCE_LABELS = {"manual": "手動", "auto": "自動", "ssh": "SSH",
                 "resume": "再開", "unknown": "不明"}

# WebUIのタブ（?tab=... でサーバー側切り替え。自動更新・フォーム送信後の
# 戻り先・検索でも同じURLに留まるのでタブが維持される）
TABS = (("active", "録画中"), ("library", "ライブラリ"),
        ("watch", "待機リスト"), ("settings", "設定"))
TAB_KEYS = tuple(key for key, _ in TABS)


def _conf_int(key, default):
    """設定ファイルの整数値（cleanup.sh が読む保持日数など、recorderd 自身は
    使わない設定の表示用）。数字以外は既定値に倒す（cleanup.sh と同じ扱い）。
    秘密の設定はここでも表示対象にしない（呼び出し側の許可リスト参照）。"""
    val = str(CONF.get(key, "")).strip()
    return int(val) if val.isdigit() else default


STOP_REASON_LABELS = {"manual": "手動停止",
                      "service_restart": "サービス再起動で停止",
                      "before_update": "直近の録画から推定"}


def render_page(msg="", params=None, nonce=None):
    """WebUI の HTML。nonce は CSP の script-src に載せる値（応答ごとに
    呼び出し側が生成して同じ値をヘッダーにも出す。省略時はここで作る）。"""
    params = params or {}
    if not isinstance(nonce, str) \
            or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", nonce):
        nonce = secrets.token_urlsafe(18)
    msg_kind = str(params.get("kind", "ok"))
    if msg_kind not in ("ok", "error", "info"):
        msg_kind = "ok"
    query = str(params.get("q", ""))[:100]
    streamer_filter = str(params.get("streamer", ""))
    if streamer_filter and not STREAMER_RE.match(streamer_filter):
        streamer_filter = ""
    favorites_only = str(params.get("fav", "")) == "1"
    sort_key = str(params.get("sort", "new"))
    if sort_key not in SORT_KEYS:
        sort_key = "new"
    group_by_streamer = str(params.get("group", "")) == "1"
    tab = str(params.get("tab", ""))
    if tab not in TAB_KEYS:
        # 旧URL（タブ無しでライブラリの絞り込みだけ付いている）は
        # ライブラリとして開く。それ以外は日常操作のある録画中タブ。
        tab = "library" if any(params.get(k) for k in
                               ("q", "streamer", "fav", "sort", "group")) \
            else "active"
    filter_qs = urllib.parse.urlencode({
        k: v for k, v in (("tab", "library"), ("q", query),
                          ("streamer", streamer_filter),
                          ("fav", "1" if favorites_only else ""),
                          ("sort", sort_key if sort_key != "new" else ""),
                          ("group", "1" if group_by_streamer else "")) if v})
    next_path = "/?" + filter_qs
    snap = MANAGER.snapshot()
    esc = html.escape
    parts = []
    parts.append("""<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>stealeam</title>
<style>
/* stealeam UI: 放送卓/VTRデッキ寄りの運用画面。
   量産型AI UI（青グラデーション・Inter・大きな角丸カード・ガラス質感）は使わない。
   色・余白・角丸は docs/ui-design.md のトークンに従う。 */
:root{
  --bg:#141210; --panel:#1d1a17; --panel-2:#24201c; --inset:#100e0c;
  --line:#38312b; --line-soft:#2a2521;
  --text:#ece7df; --muted:#a79e92; --faint:#7d756a;
  --accent:#e8a33d; --accent-text:#1d1503;
  --rec:#d64541; --ok:#8fae6b; --danger:#c65a4e;
  --radius:3px; --space:4px;
}
@media (prefers-color-scheme:light){
  :root{--bg:#f4f1ec;--panel:#fffdf9;--panel-2:#efe9df;--inset:#fff;
    --line:#d8cfc0;--line-soft:#e6ded0;--text:#26221d;--muted:#6f6659;
    --faint:#8d8478;--accent:#b97a1e;--accent-text:#fff8ec;--rec:#b3372f;
    --ok:#5d7d3c;--danger:#a63d31}
}
*{box-sizing:border-box}
body{font-family:"Hiragino Kaku Gothic ProN","Yu Gothic UI","Noto Sans JP",sans-serif;
  background:var(--bg);color:var(--text);margin:0 auto;max-width:980px;
  padding:0 16px 48px;line-height:1.55;font-variant-numeric:tabular-nums}
.mono,code,td[data-label="PID"]{font-family:ui-monospace,"SF Mono",Consolas,"Noto Sans Mono",monospace;font-size:.92em}
a{color:var(--accent);text-underline-offset:2px}
a:hover{text-decoration-thickness:2px}
/* ヘッダー: ワードマーク＋RECランプ＋状態サマリ */
.topbar{display:flex;align-items:baseline;gap:14px;flex-wrap:wrap;
  padding:18px 0 10px;border-bottom:2px solid var(--text)}
.wordmark{font-size:1.45em;font-weight:800;letter-spacing:.14em;margin:0}
.wordmark .dot{color:var(--rec)}
.topbar .status{color:var(--muted);font-size:.9em}
.rec-lamp{color:var(--faint);font-weight:700;letter-spacing:.08em}
.rec-lamp.on{color:var(--rec)}
h2{font-size:1em;margin:26px 0 8px;padding-left:8px;border-left:3px solid var(--accent)}
h3{font-size:.95em;margin:20px 0 6px;color:var(--text)}
.muted{color:var(--muted);font-size:.9em}
.live{color:var(--ok);font-weight:700}.offline{color:var(--faint)}
.msg{background:var(--panel-2);border:1px solid var(--line);border-left:3px solid var(--ok);
  padding:8px 12px;border-radius:var(--radius);margin:14px 0 0}
.msg.error{border-left-color:var(--danger)}
.msg.info{border-left-color:var(--muted)}
.msg .kind{font-weight:700;margin-right:6px}
.msg.error .kind{color:var(--danger)}
/* 画面には出さないがスクリーンリーダーには読ませる */
.vh{position:absolute!important;width:1px!important;height:1px!important;
  min-height:0!important;padding:0!important;margin:-1px;
  overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap;border:0}
.skip-link{position:absolute;left:8px;top:-60px;background:var(--accent);
  color:var(--accent-text);padding:8px 12px;border-radius:var(--radius);z-index:10}
.skip-link:focus{top:8px}
.empty{background:var(--panel);border:1px dashed var(--line);border-radius:var(--radius);
  padding:12px 14px;margin:8px 0;color:var(--muted)}
.empty strong{color:var(--text)}
/* タブ: ピルではなく下線。現在地は太字＋下線＋aria-selected */
.tabs{display:flex;flex-wrap:wrap;gap:2px;border-bottom:1px solid var(--line);margin:0 0 6px}
.tabs a{padding:10px 14px;color:var(--muted);text-decoration:none;white-space:nowrap;
  border-bottom:3px solid transparent;margin-bottom:-1px}
.tabs a:hover{color:var(--text)}
.tabs a[aria-selected=true]{color:var(--text);font-weight:700;border-bottom-color:var(--accent)}
/* フォームとボタン: 主操作だけアンバー、危険操作は赤枠、他は地味に */
.inline-form{display:flex;flex-wrap:wrap;gap:8px;align-items:end}
.field{display:flex;flex-direction:column;gap:4px;flex:1 1 280px;min-width:0}
.field label{font-size:.85em;color:var(--muted)}
input[type=text],select{padding:9px 10px;background:var(--inset);color:var(--text);
  border:1px solid var(--line);border-radius:var(--radius);font:inherit;max-width:100%}
input[type=text]::placeholder{color:var(--faint)}
button{padding:9px 16px;background:var(--panel-2);color:var(--text);
  border:1px solid var(--line);border-radius:var(--radius);cursor:pointer;font:inherit}
button:hover{border-color:var(--muted)}
button[type=submit]{background:var(--accent);border-color:var(--accent);
  color:var(--accent-text);font-weight:700}
button.small{padding:4px 10px;font-size:.9em;background:transparent;
  color:var(--text);border-color:var(--line);font-weight:400}
button.stop,button.delete{background:transparent;color:var(--danger);
  border:1px solid var(--danger);font-weight:400}
button.stop:hover,button.delete:hover{background:var(--danger);color:#fff}
button.fav{background:transparent;color:var(--muted)}
button.fav.on{color:var(--accent);border-color:var(--accent)}
button.toggle{width:48px;height:26px;border-radius:999px;background:var(--panel-2);
  border:1px solid var(--line);position:relative;padding:0;vertical-align:middle}
button.toggle .knob{position:absolute;top:2px;left:2px;width:20px;height:20px;
  border-radius:50%;background:var(--faint);transition:left .15s}
button.toggle.on{background:var(--ok);border-color:var(--ok)}
button.toggle.on .knob{left:24px;background:#fff}
.toggle-label{font-weight:700;margin-left:6px;vertical-align:middle}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
/* 表: 運用画面らしく密度を上げ、見出しは小さく地味に */
table{border-collapse:collapse;width:100%}
th{font-size:.8em;color:var(--muted);font-weight:400;text-align:left;
  padding:6px 8px;border-bottom:1px solid var(--line)}
td{border-bottom:1px solid var(--line-soft);padding:7px 8px;text-align:left;overflow-wrap:anywhere}
tbody tr:hover{background:var(--panel)}
.live-row details summary{cursor:pointer;color:var(--accent);padding:6px 0}
.live-row video{width:100%;max-width:720px;height:auto;aspect-ratio:16/9;
  background:#000;display:block;margin:8px 0}
/* ライブラリ: カードは影なし・細枠・小さな角丸 */
.toolbar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:10px 0}
.toolbar input[type=text]{flex:1 1 180px;min-width:0}
.toolbar label{display:flex;align-items:center;gap:6px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(270px,100%),1fr));gap:12px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);padding:10px}
.card video{width:100%;height:auto;aspect-ratio:16/9;background:#000;display:block}
.card .meta{font-size:.9em;margin-top:8px;line-height:1.6;overflow-wrap:anywhere}
.card .actions{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px;align-items:center}
.diskbar{height:8px;background:var(--inset);border:1px solid var(--line);
  border-radius:2px;overflow:hidden;max-width:520px}
.diskbar div{height:100%;background:var(--accent)}
.resume-bar{height:4px;background:var(--line-soft);overflow:hidden;margin-top:6px}
.resume-bar div{height:100%;background:var(--rec)}
.settings{display:grid;grid-template-columns:minmax(11em,auto) 1fr;gap:6px 16px;margin:14px 0}
.settings dt{color:var(--muted)}.settings dd{margin:0;overflow-wrap:anywhere}
code{overflow-wrap:anywhere}
/* 狭幅では表を1行=1ブロックに組み替える（data-label が列見出し） */
@media (max-width:640px){
  body{padding:0 10px 40px}
  .tabs a{flex:1 1 auto;text-align:center;padding:12px 4px;min-height:44px}
  button,select,input[type=text]{min-height:44px;font-size:16px}
  button.small{padding:8px 12px}
  button.toggle{width:56px;height:34px;min-height:34px}
  button.toggle .knob{width:26px;height:26px}
  button.toggle.on .knob{left:26px}
  .toolbar>*{flex:1 1 140px}
  .toolbar input[type=text]{flex-basis:100%}
  .toolbar label{min-height:44px}
  .toolbar label input{width:22px;height:22px;flex:none}
  .inline-form .field{flex-basis:100%}
  .inline-form button{flex:1 1 auto}
  .card .actions a,.toolbar a{display:inline-flex;align-items:center;min-height:44px}
  .card .actions form,.card .actions a{flex:1 1 auto}
  .card .actions button{width:100%}
  table.responsive,table.responsive tbody{display:block;width:100%}
  table.responsive thead{display:none}
  table.responsive tr{display:block;background:var(--panel);border:1px solid var(--line);
    border-radius:var(--radius);padding:6px 10px;margin:0 0 10px}
  table.responsive td{display:flex;justify-content:space-between;align-items:center;
    gap:16px;border-bottom:1px solid var(--line-soft);padding:7px 0;text-align:right}
  table.responsive td:last-child{border-bottom:0}
  table.responsive td::before{content:attr(data-label);color:var(--muted);
    text-align:left;flex:none;font-size:.85em}
  table.responsive td[data-label=""]{justify-content:flex-end}
  table.responsive td[data-label=""]::before{content:none}
  table.responsive tr.live-row{margin-top:-10px;border-top:0}
  table.responsive tr.live-row td{display:block;text-align:left}
  .live-row details summary{padding:10px 0;min-height:44px}
  .settings{grid-template-columns:1fr;gap:2px}
  .settings dt{margin-top:10px}
}
</style>
<script nonce="@@NONCE@@">
// 操作結果のメッセージ（msg/kind）はこの表示の1回だけにする。URL に残すと
// 自動更新・再読み込みのたびに同じ通知（role=alert/status）が繰り返される
(function(){
  if(!window.history||!history.replaceState||!window.URLSearchParams)return;
  var q=new URLSearchParams(location.search);
  if(!q.has('msg')&&!q.has('kind'))return;
  q.delete('msg');q.delete('kind');
  var s=q.toString();
  history.replaceState(null,'',location.pathname+(s?'?'+s:'')+location.hash);
})();
// 30秒ごとに自動更新。ただし再生中・入力中は邪魔しない
setTimeout(function(){
  var playing=false;
  document.querySelectorAll('video').forEach(function(v){if(!v.paused&&!v.ended)playing=true;});
  // 録画中の追っかけ再生を開いている間（一時停止中も）は更新しない
  document.querySelectorAll('video[data-live]').forEach(function(v){if(v.currentTime>0&&!v.ended)playing=true;});
  var typing=false;
  document.querySelectorAll('input[type=text],select').forEach(function(i){if(document.activeElement===i)typing=true;});
  document.querySelectorAll('input[type=text]').forEach(function(i){if(i.value&&i.name==='url')typing=true;});
  if(!playing&&!typing)location.reload();
  else setTimeout(arguments.callee,30000);
},30000);
</script></head><body>""".replace("@@NONCE@@", esc(nonce)))
    parts.append('<a class="skip-link" href="#panel-%s">本文へ移動</a>' % tab)
    parts.append(
        '<header class="topbar"><h1 class="wordmark">stealeam'
        '<span class="dot">.</span></h1>'
        '<span class="rec-lamp%s" aria-hidden="true">● REC</span>'
        '<span class="status">'
        '<span class="vh">%s。</span>録画中 %d / %d・待機 %d件</span></header>'
        % (" on" if snap["active"] else "",
           "録画中のものがある" if snap["active"] else "録画中のものはない",
           len(snap["active"]),
           snap["max_concurrent"], len(snap["watchlist"])))
    if msg:
        kind_label = {"ok": "完了", "error": "エラー", "info": "お知らせ"}[msg_kind]
        parts.append('<p class="msg %s" role="%s"><span class="kind">%s</span>%s</p>'
                     % (msg_kind, "alert" if msg_kind == "error" else "status",
                        kind_label, esc(msg)))
    # タブ（リンク遷移。選択中は太字＋下線＋aria-selected で示し色だけに頼らない。
    # 件数はスナップショットで分かる分だけ付け、停止記録は他タブからも気づけるようにする）
    stopped_count = len(snap.get("stopped_recordings") or [])
    tab_labels = {
        "active": "録画中（%d）" % len(snap["active"])
                  + ("・停止記録%d件" % stopped_count if stopped_count else ""),
        "library": "ライブラリ",
        "watch": "待機リスト（%d）" % len(snap["watchlist"]),
        "settings": "設定",
    }
    parts.append('<nav class="tabs" role="tablist" aria-label="画面切り替え">')
    for key, _label in TABS:
        selected = key == tab
        parts.append(
            '<a role="tab" id="tab-%s" href="/?tab=%s" aria-selected="%s"'
            ' aria-controls="panel-%s" tabindex="%d">%s</a>'
            % (key, key, "true" if selected else "false", key,
               0 if selected else -1, esc(tab_labels[key])))
    parts.append('</nav><section role="tabpanel" id="panel-%s"'
                 ' aria-labelledby="tab-%s" tabindex="-1">' % (tab, tab))
    if tab == "active":
        parts.append("""<h2>URLを指定して録画</h2>
    <form class="inline-form" method="post" action="/start">
    <input type="hidden" name="csrf" value="%s">
    <input type="hidden" name="next" value="/?tab=active">
    <span class="field"><label for="record-url">配信URL、または provider:channel</label><input type="text" id="record-url" name="url" autocomplete="off" autocapitalize="off" spellcheck="false" required aria-describedby="record-url-hint" placeholder="https://…"><span class="muted" id="record-url-hint">例: https://chaturbate.com/name/ ・ chaturbate:name</span></span>
    <button type="submit">録画開始</button></form>""" % CSRF_TOKEN)

        stopped = snap.get("stopped_recordings") or []
        if stopped:
            parts.append("<h2>停止した録画（%d件）</h2>" % len(stopped))
            parts.append(
                '<p class="muted">更新作業などでいったん止めた録画。'
                'ボタンを押すと、現在liveな配信者だけまとめて再開する'
                '（offline/restrictedはスキップして記録から消す。'
                '同時録画上限や状態確認エラーで再開できなかった分は記録に残る）。</p>'
                '<table class="responsive"><caption class="vh">停止した録画</caption>'
                '<thead><tr><th scope="col">配信者</th><th scope="col">停止</th>'
                '<th scope="col">理由</th><th scope="col"><span class="vh">操作</span></th>'
                '</tr></thead><tbody>')
            for entry in stopped:
                parts.append(
                    '<tr><td data-label="配信者"><a href="%s" target="_blank"'
                    ' rel="noopener noreferrer">%s</a></td>'
                    '<td data-label="停止">%s</td><td data-label="理由">%s</td>'
                    '<td data-label=""><form method="post" action="/resume-stopped/remove">'
                    '<input type="hidden" name="csrf" value="%s">'
                    '<input type="hidden" name="next" value="/?tab=active">'
                    '<input type="hidden" name="streamer" value="%s">'
                    '<button class="small" type="submit" aria-label="記録から外す（%s）">'
                    '記録から外す</button>'
                    '</form></td></tr>'
                    % (esc(url_for(entry["streamer"], fallback=entry.get("url")) or "#"), esc(entry["streamer"]),
                       fmt_time(entry.get("stopped_at")),
                       esc(STOP_REASON_LABELS.get(entry.get("reason"),
                                                  entry.get("reason") or "-")),
                       CSRF_TOKEN, esc(entry["streamer"]), esc(entry["streamer"])))
            parts.append(
                '</tbody></table><div class="toolbar">'
                '<form method="post" action="/resume-stopped">'
                '<input type="hidden" name="csrf" value="%s">'
                '<input type="hidden" name="next" value="/?tab=active">'
                '<button type="submit">停止した録画を再開（%d件）</button></form>'
                '<form method="post" action="/resume-stopped/clear"'
                ' data-confirm="再開せずに停止記録を消す？">'
                '<input type="hidden" name="csrf" value="%s">'
                '<input type="hidden" name="next" value="/?tab=active">'
                '<button class="small" type="submit">記録を消す</button></form>'
                '</div>' % (CSRF_TOKEN, len(stopped), CSRF_TOKEN))

        parts.append("<h2>録画中（%d / %d）</h2>" % (len(snap["active"]), snap["max_concurrent"]))
        if snap["active"]:
            parts.append('<table class="responsive"><caption class="vh">録画中の一覧</caption>'
                         '<thead><tr><th scope="col">配信者</th>'
                         '<th scope="col">開始</th><th scope="col">経過</th>'
                         '<th scope="col">サイズ</th><th scope="col">種別</th>'
                         '<th scope="col">PID</th>'
                         '<th scope="col"><span class="vh">操作</span></th>'
                         "</tr></thead><tbody>")
            for a in snap["active"]:
                page_url = a.get("page_url") or url_for(a["streamer"]) or "#"
                live_url = a.get("live_url") or ("/live/%s" % a["streamer"])
                parts.append(
                    '<tr><td data-label="配信者"><a href="%s" target="_blank"'
                    ' rel="noopener noreferrer">%s</a>'
                    ' <a href="%s" target="_blank" rel="noopener noreferrer"'
                    ' title="配信ページを新しいタブで開く">配信ページ↗</a></td>'
                    '<td data-label="開始">%s</td><td data-label="経過">%s</td>'
                    '<td data-label="サイズ">%s</td><td data-label="種別">%s</td>'
                    '<td data-label="PID">%d</td>'
                    '<td data-label=""><form method="post" action="/stop">'
                    '<input type="hidden" name="csrf" value="%s">'
                    '<input type="hidden" name="next" value="/?tab=active">'
                    '<input type="hidden" name="streamer" value="%s">'
                    '<input type="hidden" name="pid" value="%d">'
                    '<button class="stop small" type="submit" aria-label="停止（%s の録画）">'
                    '停止</button></form></td></tr>'
                    '<tr class="live-row"><td data-label="" colspan="7">'
                    '<details><summary>録画中を再生（直近から追っかけ再生）</summary>'
                    '<video controls preload="none" data-live="%s" src="%s"'
                    ' aria-label="%s の録画中映像"></video>'
                    '<p class="muted">書き込み中の録画をそのまま再生する（直近約30秒前から。'
                    '配信が終わるかセグメントが切り替わると再生も終わるので、'
                    'その場合は再生し直してほしい）。'
                    '<button class="small" type="button" data-live-from-start="%s">'
                    '最初から再生</button> '
                    '<a href="%s" target="_blank" rel="noopener noreferrer">'
                    '配信ページを開く↗</a></p>'
                    '</details></td></tr>'
                    % (esc(page_url), esc(a["streamer"]), esc(page_url),
                       fmt_time(a["started"]),
                       fmt_elapsed(a["elapsed_sec"]), fmt_size(a.get("size_bytes")),
                       SOURCE_LABELS.get(a["source"], a["source"]), a["pid"],
                       CSRF_TOKEN, esc(a["streamer"]), a["pid"],
                       esc(a["streamer"]),
                       esc(a["streamer"]), esc(live_url), esc(a["streamer"]),
                       esc(a["streamer"]), esc(page_url)))
            parts.append("</tbody></table>")
        else:
            parts.append(
                '<div class="empty"><p><strong>録画中のものはない。</strong></p>'
                '<p>上のフォームに配信URLを入れると今すぐ録画を始める。'
                '<a href="/?tab=watch">待機リスト</a>に配信者を入れておくと、'
                '配信開始を検知して自動で録画する。</p></div>')

    elif tab == "library":
        all_recordings = list_recordings(
            exclude_paths=[a.get("path") for a in snap["active"]],
            limit=0, probe=False)
        total_size = sum(r["size_bytes"] for r in all_recordings)
        fav_count = sum(1 for r in all_recordings
                        if r["relpath"] in set(snap["favorites"]))
        parts.append("<h2>録画済み（全%d件・%s／お気に入り%d件）</h2>"
                     % (len(all_recordings), fmt_size(total_size), fav_count))
        disk = snap.get("disk")
        if disk:
            parts.append(
                '<p class="muted">ディスク: 使用 %s / %s（%.1f%%）・空き %s</p>'
                '<div class="diskbar" aria-hidden="true"><div style="width:%.1f%%"></div></div>'
                % (fmt_size(disk["used_bytes"]), fmt_size(disk["total_bytes"]),
                   disk["used_pct"], fmt_size(disk["free_bytes"]),
                   min(100.0, disk["used_pct"])))
        streamer_counts = {}
        for r in all_recordings:
            streamer_counts[r["streamer"]] = streamer_counts.get(r["streamer"], 0) + 1
        sort_labels = (("new", "新しい順"), ("old", "古い順"),
                       ("duration", "長さ順"), ("size", "サイズ順"),
                       ("streamer", "配信者順"))
        parts.append(
            '<form class="toolbar" method="get" action="/">'
            '<input type="hidden" name="tab" value="library">'
            '<label class="vh" for="lib-q">検索（配信者名・日付）</label>'
            '<input type="text" id="lib-q" name="q" value="%s" placeholder="検索（配信者名・日付）"'
            ' autocomplete="off" autocapitalize="off" spellcheck="false">'
            '<label class="vh" for="lib-streamer">配信者で絞り込む</label>'
            '<select id="lib-streamer" name="streamer"><option value="">全配信者</option>%s</select>'
            '<label class="vh" for="lib-sort">並び順</label>'
            '<select id="lib-sort" name="sort">%s</select>'
            '<label><input type="checkbox" name="fav" value="1"%s> お気に入りのみ</label>'
            '<label><input type="checkbox" name="group" value="1"%s> 配信者ごとに表示</label>'
            '<button type="submit">絞り込む</button>'
            '<a href="/?tab=library">リセット</a></form>'
            % (esc(query),
               "".join('<option value="%s"%s>%s（%d）</option>'
                       % (esc(name), " selected" if name == streamer_filter else "",
                          esc(name), streamer_counts[name])
                       for name in sorted(streamer_counts, key=str.lower)),
               "".join('<option value="%s"%s>%s</option>'
                       % (key, " selected" if key == sort_key else "", label)
                       for key, label in sort_labels),
               " checked" if favorites_only else "",
               " checked" if group_by_streamer else ""))
        filtered = filter_recordings(
            all_recordings, query=query, streamer=streamer_filter,
            favorites_only=favorites_only, favorites=snap["favorites"],
            sort=sort_key)
        if sort_key == "duration":
            for r in filtered:
                r["duration_sec"] = probe_duration(
                    r["path"], r["size_bytes"], r["mtime"])
            filtered = filter_recordings(
                filtered, favorites=snap["favorites"], sort=sort_key)
        recordings = filtered[:RECORDINGS_LIMIT]
        if sort_key != "duration":
            for r in recordings:
                r["duration_sec"] = probe_duration(
                    r["path"], r["size_bytes"], r["mtime"])
        if len(filtered) != len(all_recordings) or len(recordings) < len(filtered):
            parts.append('<p class="muted" role="status">該当%d件中%d件を表示%s</p>'
                         % (len(filtered), len(recordings),
                            "（表示上限 RECORDINGS_LIMIT=%d。絞り込むと残りも探せる）"
                            % RECORDINGS_LIMIT
                            if len(recordings) < len(filtered) else ""))

        def card_html(r):
            quoted = urllib.parse.quote(r["relpath"])
            note = ""
            if r["ext"] == ".ts":
                note = '<br><span class="muted">TS形式のためブラウザで再生できない場合がある</span>'
            progress = snap.get("progress", {}).get(r["relpath"]) or {}
            resume_sec = progress.get("position") or 0
            resume_html = ""
            if resume_sec >= 5:
                total = r.get("duration_sec") or progress.get("duration")
                pct = min(100.0, 100.0 * resume_sec / total) if total else 0
                resume_html = (
                    '<div class="resume-bar" aria-hidden="true"><div style="width:%.1f%%"></div></div>'
                    '<span class="muted">続きから %s</span>' % (pct, fmt_elapsed(resume_sec)))
            fav = bool(r.get("favorite"))
            # 同じボタン文言がカードの数だけ並ぶので、読み上げ用に対象を足す
            target = "%s %s" % (r["streamer"], fmt_time(r["started"]))
            return (
                '<article class="card" aria-label="%s">'
                '<video controls preload="metadata" poster="/thumb/%s" src="/media/%s"'
                ' data-relpath="%s" data-resume="%.1f" aria-label="%s の録画"></video>'
                '<div class="meta"><strong>%s</strong>%s<br>%s<br>'
                '長さ %s ・ %s%s%s</div>'
                '<div class="actions">'
                '<form method="post" action="/favorite">'
                '<input type="hidden" name="csrf" value="%s">'
                '<input type="hidden" name="relpath" value="%s">'
                '<input type="hidden" name="next" value="%s">'
                '<button class="fav small%s" type="submit"'
                ' aria-label="%s（%s）">%s</button></form>'
                '<a href="/download/%s" aria-label="ダウンロード（%s）">ダウンロード</a>'
                '<form method="post" action="/delete"'
                ' data-confirm="%s を削除する？元に戻せない">'
                '<input type="hidden" name="csrf" value="%s">'
                '<input type="hidden" name="relpath" value="%s">'
                '<input type="hidden" name="next" value="%s">'
                '<button class="delete small" type="submit" aria-label="削除（%s）">'
                '削除</button></form>'
                '</div></article>'
                % (esc(target),
                   quoted, quoted, esc(r["relpath"]), float(resume_sec),
                   esc(target),
                   esc(r["streamer"]), "（お気に入り）" if fav else "",
                   fmt_time(r["started"]), fmt_duration(r.get("duration_sec")),
                   fmt_size(r["size_bytes"]), note, resume_html,
                   CSRF_TOKEN, esc(r["relpath"]), esc(next_path),
                   " on" if fav else "",
                   "お気に入り解除" if fav else "お気に入り", esc(target),
                   "お気に入り解除" if fav else "お気に入り",
                   quoted, esc(target),
                   esc(r["filename"]),
                   CSRF_TOKEN, esc(r["relpath"]), esc(next_path),
                   esc(target)))

        if recordings:
            if group_by_streamer:
                groups = {}
                for r in recordings:
                    groups.setdefault(r["streamer"], []).append(r)
                for name, group_items in groups.items():
                    parts.append("<h3>%s（%d件・%s）</h3>"
                                 % (esc(name), len(group_items),
                                    fmt_size(sum(x["size_bytes"] for x in group_items))))
                    parts.append('<div class="grid">')
                    parts.extend(card_html(r) for r in group_items)
                    parts.append("</div>")
            else:
                parts.append('<div class="grid">')
                parts.extend(card_html(r) for r in recordings)
                parts.append("</div>")
        elif all_recordings:
            parts.append(
                '<div class="empty"><p><strong>条件に合う録画済み動画はない。</strong></p>'
                '<p>検索語や「お気に入りのみ」を外すと見つかるかもしれない。'
                '<a href="/?tab=library">条件をリセット</a></p></div>')
        else:
            parts.append(
                '<div class="empty"><p><strong>録画済みの動画はない。</strong></p>'
                '<p>録画が終わると、ここに新しい順で並ぶ（録画中のものは'
                '<a href="/?tab=active">録画中タブ</a>で追っかけ再生できる）。</p></div>')

    elif tab == "watch":
        parts.append(
            "<h2>待機リスト（通常%d秒ごと、配信終了後%d分間は%d秒ごとに確認）</h2>"
            '<p class="muted">各配信者のスイッチで待機のON/OFFを切り替えられる。'
            'OFFにしてもリストには残り、配信状態の確認だけ止まる'
            '（録画中のものは止まらない）。</p>'
            % (snap["poll_interval_sec"],
               max(1, snap["poll_fast_window_sec"] // 60),
               snap["poll_fast_interval_sec"]))
        auto_on = snap["auto_watch_enabled"]
        parts.append(
            '<p>録画したことのある配信者を自動で待機リストに入れる: '
            '<strong class="%s">%s</strong></p>'
            '<p class="muted">ONの間、手動録画を開始した配信者（SSH起動分も含む）を'
            '自動で待機リストへ追加する。待機リストから削除した配信者は除外として'
            '記録され、自動では戻らない（手動で追加し直すか、WebUIで手動録画を'
            '始めた場合のみ解除される）。設定は再起動後も保持される。</p>'
            '<form method="post" action="/settings/auto-watch">'
            '<input type="hidden" name="csrf" value="%s">'
            '<input type="hidden" name="next" value="/?tab=watch">'
            '<input type="hidden" name="enabled" value="%s">'
            % ("live" if auto_on else "offline", "ON" if auto_on else "OFF",
               CSRF_TOKEN, "0" if auto_on else "1"))
        if not auto_on:
            parts.append(
                '<label><input type="checkbox" name="include_existing" value="1" checked> '
                'ONにするとき、既存の録画済み配信者もまとめて追加する'
                '（削除済み・除外中は除く）</label> ')
        parts.append(
            '<button type="submit">自動追加を%sにする</button></form>'
            % ("OFF" if auto_on else "ON"))
        if auto_on:
            parts.append(
                '<form method="post" action="/watch/import-recorded">'
                '<input type="hidden" name="csrf" value="%s">'
                '<input type="hidden" name="next" value="/?tab=watch">'
                '<button class="small" type="submit">'
                '既存の録画済み配信者を今すぐ追加する（削除済み・除外中は除く）'
                '</button></form>' % CSRF_TOKEN)
        if snap["auto_watch_excluded"]:
            parts.append('<p class="muted">自動追加の除外中（待機リストから削除済み）:</p>'
                         '<table class="responsive"><caption class="vh">自動追加の除外一覧</caption>'
                         '<thead><tr><th scope="col">配信者</th>'
                         '<th scope="col"><span class="vh">操作</span></th></tr></thead><tbody>')
            for name in snap["auto_watch_excluded"]:
                parts.append(
                    '<tr><td data-label="配信者">%s</td>'
                    '<td data-label=""><form method="post" action="/watch/unexclude">'
                    '<input type="hidden" name="csrf" value="%s">'
                    '<input type="hidden" name="next" value="/?tab=watch">'
                    '<input type="hidden" name="streamer" value="%s">'
                    '<button class="small" type="submit" aria-label="除外を解除（%s）">'
                    '除外を解除</button>'
                    '</form></td></tr>'
                    % (esc(name), CSRF_TOKEN, esc(name), esc(name)))
            parts.append("</tbody></table>"
                         '<p class="muted">除外を解除しただけでは待機リストには入らない。'
                         '次に手動録画するか、既存の録画済み追加を実行したときに入る。</p>')
        parts.append("""<form class="inline-form" method="post" action="/watch/add">
    <input type="hidden" name="csrf" value="%s">
    <input type="hidden" name="next" value="/?tab=watch">
    <span class="field"><label for="watch-target">provider:channel、または配信URL</label><input type="text" id="watch-target" name="streamer" autocomplete="off" autocapitalize="off" spellcheck="false" required aria-describedby="watch-target-hint" placeholder="provider:channel"><span class="muted" id="watch-target-hint">例: chaturbate:name ・ 配信ページのURL</span></span>
    <button type="submit">待機に追加</button></form>""" % CSRF_TOKEN)
        if snap["watchlist"]:
            parts.append('<table class="responsive"><caption class="vh">待機リスト</caption>'
                         '<thead><tr><th scope="col">配信者</th>'
                         '<th scope="col">待機</th><th scope="col">状態</th>'
                         '<th scope="col">最終確認</th>'
                         '<th scope="col"><span class="vh">操作</span></th>'
                         "</tr></thead><tbody>")
            for w in snap["watchlist"]:
                status = w["status"] or ("エラー: " + w["error"] if w["error"] else "未確認")
                cls = "live" if w["status"] == "live" else "offline"
                note = ""
                if w["recording"]:
                    note = "（録画中）"
                elif not w["enabled"]:
                    note = "（OFF・確認停止中）"
                elif w["suppressed"]:
                    note = "（手動停止中・offline確認まで再開しない）"
                elif w["fast_polling"]:
                    note = "（配信終了直後・%d秒ごとに高速確認中）" \
                        % snap["poll_fast_interval_sec"]
                elif w["cooldown_until"] and w["cooldown_until"] > time.time():
                    note = "（クールダウン中）"
                enabled = bool(w["enabled"])
                parts.append(
                    '<tr><td data-label="配信者">%s</td>'
                    '<td data-label="待機"><form method="post" action="/watch/toggle">'
                    '<input type="hidden" name="csrf" value="%s">'
                    '<input type="hidden" name="next" value="/?tab=watch">'
                    '<input type="hidden" name="streamer" value="%s">'
                    # 状態は aria-pressed で伝え、名前は状態に依存させない
                    # （「OFFにする」と押下状態が食い違って読まれるのを防ぐ）
                    '<button class="toggle%s" type="submit" aria-pressed="%s"'
                    ' aria-label="%s の待機" title="待機のON/OFF（押すと%sにする）">'
                    '<span class="knob"></span></button>'
                    '<span class="toggle-label %s" aria-hidden="true">%s</span></form></td>'
                    '<td data-label="状態" class="%s">%s%s</td>'
                    '<td data-label="最終確認">%s</td>'
                    '<td data-label=""><form method="post" action="/watch/remove">'
                    '<input type="hidden" name="csrf" value="%s">'
                    '<input type="hidden" name="next" value="/?tab=watch">'
                    '<input type="hidden" name="streamer" value="%s">'
                    '<button class="small" type="submit" aria-label="削除（%s を待機リストから）">'
                    '削除</button></form></td></tr>'
                    % (esc(w["streamer"]),
                       CSRF_TOKEN, esc(w["streamer"]),
                       " on" if enabled else "",
                       "true" if enabled else "false",
                       esc(w["streamer"]), "OFF" if enabled else "ON",
                       "live" if enabled else "offline",
                       "ON" if enabled else "OFF",
                       cls, esc(status), esc(note),
                       fmt_time(w["checked_at"]), CSRF_TOKEN, esc(w["streamer"]),
                       esc(w["streamer"])))
            parts.append("</tbody></table>")
        else:
            parts.append(
                '<div class="empty"><p><strong>待機リストは空。</strong></p>'
                '<p>上のフォームに provider:channel か配信URLを入れて追加すると、'
                '%d秒ごとに配信状態を確認し、配信が始まったら自動で録画する'
                '（状態を確認できるプロバイダのみ）。</p></div>' % snap["poll_interval_sec"])

    # 最近終わった録画は「録画中」タブ側（再生できるファイルの一覧ではなく、
    # 終了結果 rc を含む運用状態のため。録画中・停止記録と並べて見られる）
    if tab == "active" and snap["history"]:
        parts.append('<h2>最近終わった録画</h2><table class="responsive">'
                     '<caption class="vh">最近終わった録画</caption>'
                     '<thead><tr><th scope="col">配信者</th><th scope="col">開始</th>'
                     '<th scope="col">終了</th><th scope="col">結果</th>'
                     "</tr></thead><tbody>")
        for h in snap["history"]:
            parts.append('<tr><td data-label="配信者">%s</td>'
                         '<td data-label="開始">%s</td>'
                         '<td data-label="終了">%s</td>'
                         '<td data-label="結果">%s</td></tr>'
                         % (esc(h["streamer"]), fmt_time(h["started"]),
                            fmt_time(h["ended"]),
                            "正常終了（rc=0）" if h["rc"] == 0
                            else "エラー終了（rc=%d・ログは %s/logs）"
                            % (h["rc"], esc(BASE_DIR))))
        parts.append("</tbody></table>")
    if tab == "settings":
        # 読み取り専用の設定表示。表示するのは下の許可リストだけ。
        # パスワード・cookies の内容や場所など秘密は絶対に出さない。
        disk = snap.get("disk")
        fast = ("無効" if POLL_FAST_WINDOW <= 0 else
                "配信終了後%d分間は%d秒ごと"
                % (max(1, POLL_FAST_WINDOW // 60), POLL_FAST_INTERVAL))
        rows = [
            ("設定ファイル", CONF_PATH),
            ("録画保存先（BASE_DIR）", BASE_DIR),
            ("状態ディレクトリ（STATE_DIR）", STATE_DIR),
            ("同時録画上限", "%d件" % MAX_CONCURRENT),
            ("保持日数（RETENTION_DAYS）",
             "%d日（お気に入りは自動削除の対象外）"
             % _conf_int("RETENTION_DAYS", 30)),
            ("ディスク使用率の上限（MAX_DISK_PCT）",
             "%d%%（超えたら古い順に削除。お気に入りは対象外）"
             % _conf_int("MAX_DISK_PCT", 85)),
            ("待機リスト確認間隔", "%d秒ごと" % POLL_INTERVAL),
            ("配信終了後の高速確認", fast),
            ("ライブラリ表示上限", "%d件" % RECORDINGS_LIMIT),
            ("追っかけ再生",
             "同時%d本まで・末尾から約%s遡って開始"
             % (LIVE_MAX_STREAMS, fmt_size(LIVE_TAIL_BYTES))),
            ("WebUI待ち受け", "%s://%s:%d" % (
                "https" if (WEB_TLS_CERT and WEB_TLS_KEY) else "http",
                WEB_HOST, WEB_PORT)),
            ("受け付けるホスト名（WEB_ALLOWED_HOSTS）",
             "制限なし（*）" if parse_allowed_hosts(WEB_ALLOWED_HOSTS)[0]
             else "IPアドレス・localhost・このマシンの名前%s"
             % ("・" + WEB_ALLOWED_HOSTS if WEB_ALLOWED_HOSTS.strip() else "")),
            ("ログイン失敗の締め出し",
             "%d回失敗したら%d秒（同じ接続元）" % (WEB_AUTH_MAX_FAILURES,
                                                  WEB_AUTH_LOCKOUT_SEC)
             if WEB_AUTH_MAX_FAILURES > 0 else "無効（WEB_AUTH_MAX_FAILURES=0）"),
            ("既定プロバイダ（DEFAULT_PROVIDER）",
             DEFAULT_PROVIDER or "未設定（provider:channel 形式かURLが必要）"),
            ("未検証サイトの汎用URL（ALLOW_GENERIC_URLS）",
             "許可（未検証・自己責任）" if ALLOW_GENERIC_URLS
             else "拒否（既定。対応プロバイダのURLのみ録画する）"),
            ("録画済み配信者の自動追加",
             "%s（切り替えは待機リストタブ）"
             % ("ON" if snap["auto_watch_enabled"] else "OFF")),
            ("ディスク使用量",
             ("使用 %s / %s（%.1f%%）・空き %s"
              % (fmt_size(disk["used_bytes"]), fmt_size(disk["total_bytes"]),
                 disk["used_pct"], fmt_size(disk["free_bytes"])))
             if disk else "取得できなかった"),
        ]
        parts.append(
            "<h2>設定（読み取り専用）</h2>"
            '<p class="muted">現在の設定値の表示だけを行う。変更は設定ファイル'
            '（<code>%s</code>）を編集してサービスを再起動すること'
            '（保持日数とディスク使用率の上限は cleanup の次回実行から反映）。'
            '環境変数で上書きされている項目はそちらが優先される。'
            '認証情報や cookies など秘密の設定はここに表示しない。</p>'
            '<dl class="settings">%s</dl>'
            '<p><a href="/?tab=watch">自動追加の切り替えと除外一覧は'
            '待機リストタブへ</a></p>'
            % (esc(CONF_PATH),
               "".join("<dt>%s</dt><dd>%s</dd>" % (esc(k), esc(v))
                       for k, v in rows)))
    parts.append('<p class="muted">30秒ごとに自動更新。録画ファイルは %s 配下。</p>'
                 '</section>' % esc(BASE_DIR))
    parts.append('''<script nonce="%s">
// 取り消せない操作の確認（CSP で inline の onsubmit は使えないため）
document.querySelectorAll('form[data-confirm]').forEach(function(f){
  f.addEventListener('submit',function(e){
    if(!window.confirm(f.dataset.confirm))e.preventDefault();
  });
});
// タブのキーボード操作（←→/Home/End で移動、Enter/Space で開く）
(function(){
  var tabs=Array.prototype.slice.call(
    document.querySelectorAll('[role="tab"]'));
  tabs.forEach(function(t,i){
    t.addEventListener('keydown',function(e){
      var j=null;
      if(e.key==='ArrowRight')j=(i+1)%%tabs.length;
      else if(e.key==='ArrowLeft')j=(i-1+tabs.length)%%tabs.length;
      else if(e.key==='Home')j=0;
      else if(e.key==='End')j=tabs.length-1;
      else if(e.key===' '){e.preventDefault();t.click();return;}
      else return;
      e.preventDefault();
      tabs.forEach(function(x){x.tabIndex=-1;});
      tabs[j].tabIndex=0;
      tabs[j].focus();
    });
  });
})();
// 録画中の追っかけ再生をセグメント先頭からに切り替える
document.querySelectorAll('button[data-live-from-start]').forEach(function(b){
  b.addEventListener('click',function(){
    var v=document.querySelector(
      'video[data-live="'+b.dataset.liveFromStart+'"]');
    if(!v)return;
    v.src='/live/'+encodeURIComponent(b.dataset.liveFromStart)+'?from=start';
    v.play();
  });
});
// 続きから再生＋再生位置の保存（5秒ごと・一時停止・終了時）
document.querySelectorAll('video[data-relpath]').forEach(function(v){
  var resume=parseFloat(v.dataset.resume||'0'), lastSent=0, seeked=false;
  function send(){
    if(!v.duration||isNaN(v.duration))return;
    var body=new URLSearchParams({csrf:'%s',relpath:v.dataset.relpath,
      position:String(v.currentTime),duration:String(v.duration)});
    fetch('/progress',{method:'POST',body:body,keepalive:true}).catch(function(){});
  }
  v.addEventListener('loadedmetadata',function(){
    if(!seeked&&resume>=5&&v.duration&&resume<v.duration-10){
      v.currentTime=resume;
    }
    seeked=true;
  });
  v.addEventListener('timeupdate',function(){
    var now=Date.now();
    if(now-lastSent>=5000){lastSent=now;send();}
  });
  v.addEventListener('pause',send);
  v.addEventListener('ended',send);
});
</script></body></html>''' % (esc(nonce), CSRF_TOKEN))
    return "".join(parts)


# --- WebUI request policy: Host allow-list, auth limiter, password policy --
_HOST_HEADER_RE = re.compile(
    r"^(?:\[(?P<v6>[0-9A-Fa-f:.]+)\]|(?P<name>[A-Za-z0-9._-]+))"
    r"(?::(?P<port>[0-9]{1,5}))?$")


def parse_host_header(value):
    """Host ヘッダーからホスト名部分（小文字・末尾ドット無し）を返す。
    不正な形式なら None。"""
    m = _HOST_HEADER_RE.match((value or "").strip())
    if not m:
        return None
    host = m.group("v6") or m.group("name")
    return host.lower().rstrip(".") or None


def _is_ip_literal(host):
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


_DEFAULT_HOSTNAMES = None
_DEFAULT_HOSTNAMES_LOCK = threading.Lock()


def default_allowed_hostnames():
    """設定なしでも受け付ける DNS 名（このマシンのホスト名・FQDN と
    WEB_HOST が名前ならその名前）。getfqdn は DNS を引くので初回だけ
    求めてプロセス内で使い回す（リクエストごとに名前解決で詰まらない）。"""
    global _DEFAULT_HOSTNAMES
    with _DEFAULT_HOSTNAMES_LOCK:
        if _DEFAULT_HOSTNAMES is None:
            _DEFAULT_HOSTNAMES = frozenset(_compute_default_hostnames())
        return _DEFAULT_HOSTNAMES


def _compute_default_hostnames():
    names = set()
    for fn in (socket.gethostname, socket.getfqdn):
        try:
            name = (fn() or "").lower().rstrip(".")
        except OSError:
            continue
        if name:
            names.add(name)
    if WEB_HOST and not _is_ip_literal(WEB_HOST.strip("[]")):
        names.add(WEB_HOST.lower().rstrip("."))
    return names


def parse_allowed_hosts(setting):
    """WEB_ALLOWED_HOSTS を (全許可か, 完全一致の集合, 接尾辞の組) にする。"""
    exact, suffixes = set(), []
    for item in re.split(r"[,\s]+", setting or ""):
        item = item.strip().lower().rstrip(".")
        if not item:
            continue
        if item == "*":
            return True, set(), ()
        if item.startswith("."):
            suffixes.append(item)
        else:
            exact.add(item)
    return False, exact, tuple(suffixes)


def host_allowed(header_value, setting=None, extra_names=None):
    """DNS リバインディング対策の Host 判定。
    Host が無い（HTTP/1.0）・IP リテラル・localhost は常に許可。DNS 名は
    WEB_ALLOWED_HOSTS かこのマシン自身の名前に一致するときだけ許可。"""
    if header_value is None:
        return True
    host = parse_host_header(header_value)
    if host is None:
        return False
    allow_all, exact, suffixes = parse_allowed_hosts(
        WEB_ALLOWED_HOSTS if setting is None else setting)
    if allow_all:
        return True
    if _is_ip_literal(host):
        return True
    if host == "localhost" or host.endswith(".localhost"):
        return True
    if host in exact or any(
            host.endswith(s) and len(host) > len(s) for s in suffixes):
        return True
    names = (default_allowed_hostnames()
             if extra_names is None else set(extra_names))
    return host in names


class AuthRateLimiter:
    """Basic 認証の総当たり対策。クライアント（IPv4 アドレス / IPv6 /64）
    ごとに、window 秒以内の失敗が max_failures 回に達したら window 秒の
    間そのクライアントを締め出す（その間はパスワードを照合しない）。"""

    MAX_TRACKED = 4096

    def __init__(self, max_failures, window):
        self.max_failures = max_failures
        self.window = window
        self._lock = threading.Lock()
        self._failures = {}      # key -> [timestamps]
        self._locked_until = {}  # key -> epoch

    @staticmethod
    def client_key(address):
        try:
            addr = ipaddress.ip_address((address or "").split("%", 1)[0])
        except ValueError:
            return address or "?"
        if addr.version == 6:
            if addr.ipv4_mapped is not None:
                return str(addr.ipv4_mapped)
            return str(ipaddress.ip_network("%s/64" % addr, strict=False))
        return str(addr)

    def blocked_for(self, key, now=None):
        """締め出し中なら残り秒数（切り上げ）、そうでなければ 0。"""
        if self.max_failures <= 0:
            return 0
        now = time.time() if now is None else now
        with self._lock:
            until = self._locked_until.get(key, 0)
            if until <= now:
                self._locked_until.pop(key, None)
                return 0
            return int(until - now) + 1

    def record_failure(self, key, now=None):
        """失敗を記録する。この失敗で締め出しが始まったら True。"""
        if self.max_failures <= 0:
            return False
        now = time.time() if now is None else now
        with self._lock:
            recent = [t for t in self._failures.get(key, ())
                      if now - t < self.window]
            recent.append(now)
            if len(recent) >= self.max_failures:
                self._failures.pop(key, None)
                self._locked_until[key] = now + self.window
                started = True
            else:
                self._failures[key] = recent
                started = False
            if len(self._failures) + len(self._locked_until) > self.MAX_TRACKED:
                self._prune_locked(now)
            return started

    def record_success(self, key):
        with self._lock:
            self._failures.pop(key, None)

    def _prune_locked(self, now):
        for key in [k for k, ts in self._failures.items()
                    if not ts or now - ts[-1] >= self.window]:
            del self._failures[key]
        for key in [k for k, u in self._locked_until.items() if u <= now]:
            del self._locked_until[key]
        # Still too many (a flood of distinct sources): forget the oldest
        # failure histories; active lockouts are kept.
        excess = len(self._failures) + len(self._locked_until) \
            - self.MAX_TRACKED
        if excess > 0:
            oldest = sorted(self._failures, key=lambda k: self._failures[k][-1])
            for key in oldest[:excess]:
                del self._failures[key]


AUTH_LIMITER = AuthRateLimiter(WEB_AUTH_MAX_FAILURES, WEB_AUTH_LOCKOUT_SEC)

_COMMON_PASSWORDS = {
    "password", "password1", "password123", "password1234", "passw0rd",
    "changeme", "change-me", "changeme123", "admin", "admin123",
    "administrator", "letmein", "welcome", "qwerty", "qwertyuiop",
    "qwerty123456", "123456789012", "1234567890ab", "iloveyou",
    "stealeam", "recorder", "secret", "default",
}


def password_weakness(password, user=""):
    """弱いパスワードなら理由（日本語）、十分なら None。
    長さ・よくある値・ユーザー名との一致・文字種の少なさだけを見る
    （辞書攻撃への完全な対策ではない。長いランダム値を推奨）。"""
    password = password or ""
    if len(password) < WEB_PASSWORD_MIN_LENGTH:
        return "%d文字未満" % WEB_PASSWORD_MIN_LENGTH
    lowered = password.lower()
    if lowered in _COMMON_PASSWORDS:
        return "よく使われるパスワード"
    if user and lowered == user.lower():
        return "ユーザー名と同じ"
    if user and len(user) >= 3 and lowered.startswith(user.lower()) \
            and len(set(lowered[len(user):])) <= 2:
        return "ユーザー名に数文字を足しただけ"
    if len(set(password)) < 5:
        return "使っている文字の種類が少なすぎる"
    return None


# Security headers (L3).  The page CSP allows only nonce'd inline scripts;
# inline style attributes (progress bars) need 'unsafe-inline' for styles,
# which cannot run code.  Everything else gets a deny-all CSP.  Media
# responses (/media, /download, /thumb, /live) get no CSP or cache policy
# so the browser's built-in video viewer and thumbnail caching keep
# working; they still get nosniff / frame / referrer / CORP headers.
PAGE_CSP = ("default-src 'none'; script-src 'nonce-%s'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self'; "
            "media-src 'self'; connect-src 'self'; form-action 'self'; "
            "frame-ancestors 'none'; base-uri 'none'")
DEFAULT_CSP = ("default-src 'none'; frame-ancestors 'none'; "
               "base-uri 'none'; form-action 'none'")
COMMON_SECURITY_HEADERS = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
)


class Handler(BaseHTTPRequestHandler):
    server_version = "recorderd/1.0"
    # Set per response by media handlers (see COMMON_SECURITY_HEADERS).
    media_response = False
    # Per-recv socket timeout AND total receive deadline (see
    # handle_one_request) for each request.  Replaced by the long
    # WEB_STREAM_TIMEOUT once the request has been fully received.
    timeout = WEB_HEADER_TIMEOUT

    # Set by the server's deadline watchdog when the request line/headers
    # (or the POST body) did not arrive within the header timeout.
    deadline_expired = False

    # Do not advertise the Python version in the Server header.
    sys_version = ""

    def log_message(self, fmt, *args):
        log("http %s %s" % (self.address_string(), fmt % args))

    # --- security headers on every response ---------------------------------
    def send_response(self, code, message=None):
        super().send_response(code, message)
        self._sent_header_names = set()

    def send_header(self, keyword, value):
        names = getattr(self, "_sent_header_names", None)
        if names is not None:
            names.add(keyword.lower())
        super().send_header(keyword, value)

    def end_headers(self):
        sent = getattr(self, "_sent_header_names", None)
        if sent is not None:
            defaults = list(COMMON_SECURITY_HEADERS)
            if not self.media_response:
                defaults += [("Content-Security-Policy", DEFAULT_CSP),
                             ("Cache-Control", "no-store")]
            for name, value in defaults:
                if name.lower() not in sent:
                    super().send_header(name, value)
            self._sent_header_names = None
        super().end_headers()

    def _send_text(self, code, text, extra_headers=()):
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for name, value in extra_headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def check_host(self):
        """DNS リバインディング対策（認証より前に判定する）。"""
        if host_allowed(self.headers.get("Host")):
            return True
        log("http %s rejected Host header %r (add it to WEB_ALLOWED_HOSTS "
            "if it is a legitimate name for this server)"
            % (self.address_string(), (self.headers.get("Host") or "")[:200]))
        self.close_connection = True
        self._send_text(421, "This host name is not allowed for stealeam. "
                             "Add it to WEB_ALLOWED_HOSTS in the config.\n")
        return False

    # --- receive-phase deadline -------------------------------------------
    # The socket timeout alone is per recv() call, so a client trickling one
    # byte every few seconds would never hit it.  The server's watchdog
    # enforces a TOTAL deadline for receiving each request (request line,
    # headers, POST body).  It is disarmed as soon as the request has been
    # received, so response bodies (/media Range playback, /live chase
    # playback, large pages) are never cut by it; those only have the long
    # per-write WEB_STREAM_TIMEOUT.
    def handle_one_request(self):
        try:
            self.connection.settimeout(self.timeout)
        except OSError:
            pass
        arm = getattr(self.server, "arm_deadline", None)
        if arm is not None:
            arm(self.connection, self.timeout, self)
        try:
            super().handle_one_request()
        finally:
            self._disarm_deadline()
            if self.deadline_expired:
                self.close_connection = True

    def _disarm_deadline(self):
        disarm = getattr(self.server, "disarm_deadline", None)
        if disarm is not None:
            disarm(self.connection)

    def _request_received(self):
        """リクエスト受信完了。受信期限を外し、応答送信用の長い
        タイムアウトへ切り替える。期限切れ後なら False。"""
        self._disarm_deadline()
        if self.deadline_expired:
            self.close_connection = True
            return False
        self._begin_stream()
        return True

    def parse_request(self):
        ok = super().parse_request()
        if not ok:
            return False
        if self.deadline_expired:
            # ヘッダー途中で期限切れ（watchdog が shutdown した）。部分的な
            # ヘッダーで処理しない。
            self.close_connection = True
            return False
        if self.command != "POST":
            # GET/HEAD などは本文を読まないので、ここで受信完了
            return self._request_received()
        return True

    def _begin_stream(self):
        """応答を送る前に、受信用の短いタイムアウトを送信用の長いもの
        （再生の一時停止に耐える）へ切り替える。リクエスト受信完了後に呼ぶ
        （未認証の応答は 401/503 の短いものだけ）。"""
        try:
            self.connection.settimeout(WEB_STREAM_TIMEOUT)
        except OSError:
            pass

    def _end_stream(self):
        """短い受信用タイムアウトへ戻す（HTTP/1.0 なので通常は直後に切断）。"""
        try:
            self.connection.settimeout(self.timeout)
        except OSError:
            pass

    def check_auth(self):
        if not WEB_PASSWORD:
            self.send_response(503)
            self.end_headers()
            self.wfile.write("WEB_PASSWORD is not set in recorder.conf\n".encode())
            return False
        client = AuthRateLimiter.client_key(self.client_address[0])
        wait = AUTH_LIMITER.blocked_for(client)
        if wait:
            # Locked out: answer without looking at the credentials, so
            # guessing continues to fail even with the right password.
            self.close_connection = True
            self._send_text(
                429, "too many failed logins; retry after %d seconds\n" % wait,
                extra_headers=(("Retry-After", str(wait)),))
            return False
        header = self.headers.get("Authorization", "")
        if header:
            ok = False
            if header.startswith("Basic "):
                try:
                    decoded = base64.b64decode(header[6:]).decode(
                        "utf-8", "replace")
                    user, _, password = decoded.partition(":")
                    # Compare as bytes: compare_digest refuses non-ASCII str.
                    user_ok = hmac.compare_digest(
                        user.encode("utf-8"), WEB_USER.encode("utf-8"))
                    pass_ok = hmac.compare_digest(
                        password.encode("utf-8"), WEB_PASSWORD.encode("utf-8"))
                    ok = user_ok and pass_ok
                except Exception:
                    ok = False
            if ok:
                AUTH_LIMITER.record_success(client)
                return True
            if AUTH_LIMITER.record_failure(client):
                log("http auth: %d failed logins from %s; locked out for %ds"
                    % (AUTH_LIMITER.max_failures, client, AUTH_LIMITER.window))
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="recorder"')
        self.end_headers()
        self.wfile.write(b"authentication required\n")
        return False

    def _send_file(self, path, content_type, head_only=False, download=False):
        try:
            size = os.path.getsize(path)
        except OSError:
            self.send_response(404)
            self.end_headers()
            return
        range_header = self.headers.get("Range")
        try:
            byte_range = parse_range(range_header, size)
        except ValueError:
            self.send_response(416)
            self.send_header("Content-Range", "bytes */%d" % size)
            self.end_headers()
            return
        if byte_range is None:
            start, end, status = 0, size - 1, 200
        else:
            start, end, status = byte_range[0], byte_range[1], 206
        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range",
                             "bytes %d-%d/%d" % (start, end, size))
        self.send_header("Content-Disposition",
                         '%s; filename="%s"'
                         % ("attachment" if download else "inline",
                            os.path.basename(path)))
        self.end_headers()
        if head_only or length == 0:
            return
        self._begin_stream()
        try:
            with open(path, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            self.close_connection = True
        finally:
            self._end_stream()

    def _send_live(self, streamer, from_start=False, head_only=False):
        """録画中ファイルの追っかけ再生ストリーム（断片化MP4）。
        既定は直近（LIVE_TAIL_BYTES 分遡った位置）から、from_start なら
        セグメント先頭から。録画が終わるかセグメントが切り替わると
        ストリームも終わる。Range は受け付けず常に200で流す。"""
        global _LIVE_COUNT
        entry = None
        for a in MANAGER.active_all():
            if a["streamer"] == streamer and a.get("path"):
                entry = a
                break
        if entry is None or not os.path.isfile(entry["path"]) \
                or os.path.getsize(entry["path"]) == 0:
            self.send_response(404)
            self.end_headers()
            if not head_only:
                self.wfile.write("not recording\n".encode())
            return
        if head_only:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        with _LIVE_LOCK:
            if _LIVE_COUNT >= LIVE_MAX_STREAMS:
                self.send_response(503)
                self.end_headers()
                self.wfile.write("too many live streams\n".encode())
                return
            _LIVE_COUNT += 1
        path = entry["path"]

        def still_recording():
            return any(a["streamer"] == streamer
                       and a.get("path") == path
                       for a in MANAGER.active_all())

        proc = stop_event = feeder = None
        try:
            proc, stop_event, feeder = open_live_stream(
                path, from_start=from_start,
                still_recording=still_recording)
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()
            self._begin_stream()
            log("live stream start: %s from_start=%s" % (streamer, from_start))
            while True:
                chunk = proc.stdout.read(64 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            # 視聴者の切断、または WEB_STREAM_TIMEOUT を超えて読まれなかった
            pass
        except Exception as e:
            log("live stream error: %s: %s" % (streamer, e))
        finally:
            if stop_event is not None:
                stop_event.set()
            if proc is not None:
                try:
                    proc.terminate()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            if feeder is not None:
                feeder.join(timeout=2)
            with _LIVE_LOCK:
                _LIVE_COUNT -= 1
            log("live stream end: %s" % streamer)

    def do_GET(self, head_only=False):
        self.media_response = False
        if not self.check_host():
            return
        if not self.check_auth():
            return
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.startswith(("/live/", "/media/", "/download/", "/thumb/")):
            self.media_response = True
        if parsed.path == "/":
            qs = urllib.parse.parse_qs(parsed.query)
            msg = qs.get("msg", [""])[0][:1000]
            params = {k: v[0] for k, v in qs.items()}
            nonce = secrets.token_urlsafe(18)
            body = render_page(msg, params, nonce=nonce).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Security-Policy", PAGE_CSP % nonce)
            self.end_headers()
            if not head_only:
                self.wfile.write(body)
        elif parsed.path == "/api/status":
            body = json.dumps(MANAGER.snapshot(), ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head_only:
                self.wfile.write(body)
        elif parsed.path.startswith("/live/"):
            streamer = urllib.parse.unquote(parsed.path[len("/live/"):])
            if not STREAMER_RE.match(streamer):
                self.send_response(404)
                self.end_headers()
                return
            qs = urllib.parse.parse_qs(parsed.query)
            self._send_live(
                streamer,
                from_start=qs.get("from", [""])[0] == "start",
                head_only=head_only)
        elif parsed.path.startswith(("/media/", "/download/")):
            prefix = "/download/" if parsed.path.startswith("/download/") else "/media/"
            relpath = urllib.parse.unquote(parsed.path[len(prefix):])
            path = safe_media_path(relpath)
            if not path or not os.path.isfile(path):
                self.send_response(404)
                self.end_headers()
                return
            # 旧方式の .ts.mp4 は中身が MPEG-TS。mp4 と偽るとブラウザが
            # 再生できずくるくるするため、正直に mp2t として配信する
            # （通常は起動時の自動変換で faststart mp4 になっている）。
            if path.endswith(".ts.mp4"):
                content_type = "video/mp2t"
            else:
                content_type = {
                    ".mp4": "video/mp4",
                    ".mkv": "video/x-matroska",
                    ".ts": "video/mp2t",
                }.get(os.path.splitext(path)[1].lower(),
                      "application/octet-stream")
            self._send_file(path, content_type, head_only=head_only,
                            download=(prefix == "/download/"))
        elif parsed.path.startswith("/thumb/"):
            relpath = urllib.parse.unquote(parsed.path[len("/thumb/"):])
            thumb = thumbnail_path(relpath)
            if not thumb:
                self.send_response(404)
                self.end_headers()
                return
            self._send_file(thumb, "image/jpeg", head_only=head_only)
        else:
            self.send_response(404)
            self.end_headers()

    def do_HEAD(self):
        self.do_GET(head_only=True)

    def do_POST(self):
        self.media_response = False
        if not self.check_host():
            return  # check_host closes the connection (body unread)
        if not self.check_auth():
            self.close_connection = True  # 本文を読まずに返したので切る
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0:
            # 負値だと rfile.read(-1) が EOF まで読み続ける
            self.close_connection = True
            self.send_response(400)
            self.end_headers()
            return
        if length > 8192:
            self.close_connection = True
            self.send_response(413)
            self.end_headers()
            return
        body = self.rfile.read(length)
        if len(body) < length or not self._request_received():
            # 本文が期限内に届かなかった（または切断）。処理しない。
            self.close_connection = True
            return
        raw = body.decode("utf-8", "replace")
        form = urllib.parse.parse_qs(raw)
        if not hmac.compare_digest(form.get("csrf", [""])[0].encode("utf-8"),
                                   CSRF_TOKEN.encode("utf-8")):
            # Most often a page left open across a service restart (the
            # token is regenerated at startup).
            self._send_text(
                403, "bad csrf token: 操作を受け付けなかった。ページが古い"
                     "（サービス再起動の前に開いた等）可能性がある。"
                     "ページを再読み込みしてからやり直してほしい。\n")
            return
        path = urllib.parse.urlparse(self.path).path
        if path == "/progress":
            result = MANAGER.set_progress(
                form.get("relpath", [""])[0],
                form.get("position", [""])[0],
                form.get("duration", [""])[0])
            self.send_response(204 if result is not None else 400)
            self.end_headers()
            return
        msg = "不明な操作（ページを再読み込みしてからやり直してほしい）"
        # ok は画面のメッセージを成功（緑）と失敗（赤・role=alert）に
        # 分けるためだけに使う。None は情報（どちらでもない）
        ok = False
        if path == "/resume-stopped":
            ok, msg, _ = MANAGER.resume_stopped_recordings()
        elif path == "/resume-stopped/remove":
            streamer = form.get("streamer", [""])[0]
            if STREAMER_RE.match(streamer) \
                    and MANAGER.remove_stopped_recording(streamer):
                ok = True
                msg = "%s を停止記録から外した（録画は再開していない）" % streamer
            else:
                msg = "停止記録にその配信者はいなかった"
        elif path == "/resume-stopped/clear":
            count = MANAGER.clear_stopped_recordings()
            ok = True if count else None
            msg = ("停止記録%d件を消した（録画は再開していない）" % count
                   if count else "停止記録は空だった")
        elif path == "/start":
            text = form.get("url", [""])[0]
            streamer = streamer_from_input(text)
            if not text.strip():
                msg = ("録画するURLか provider:channel を入力してほしい"
                       "（例: https://chaturbate.com/name/ や chaturbate:name）")
            elif not streamer and not ALLOW_GENERIC_URLS \
                    and providers.parse_channel_input(
                        text, DEFAULT_PROVIDER, allow_generic=True):
                msg = ("対応プロバイダ以外のURLは既定で録画しない"
                       "（未検証サイトを使うなら設定で ALLOW_GENERIC_URLS=1）")
            elif not streamer:
                msg = ("URLまたは配信者名を読み取れない。配信ページのURL"
                       "（https://…）か provider:channel の形で入力してほしい"
                       + ("" if DEFAULT_PROVIDER else
                          "（名前だけの入力は DEFAULT_PROVIDER 設定時のみ）"))
            else:
                # URLが直接貼られた場合はそのURLを、名前だけなら標準URLを使う
                url = text.strip() if text.strip().startswith("http") else None
                ok, msg = MANAGER.start_recording(streamer, "manual", url=url)
        elif path == "/stop":
            streamer = form.get("streamer", [""])[0]
            pid_text = form.get("pid", [""])[0]
            if STREAMER_RE.match(streamer):
                if streamer in MANAGER.active:
                    ok, msg = MANAGER.stop_recording(streamer)
                elif pid_text.isdigit():
                    ok, msg = MANAGER.stop_external(streamer, int(pid_text))
                else:
                    ok, msg = MANAGER.stop_recording(streamer)
        elif path == "/watch/add":
            text = form.get("streamer", [""])[0]
            streamer = streamer_from_input(text)
            if not text.strip():
                msg = ("待機に追加する provider:channel か配信URLを"
                       "入力してほしい")
            elif not streamer:
                msg = ("配信者を読み取れない。provider:channel"
                       "（例: chaturbate:name）か配信ページのURLで入力してほしい")
            elif MANAGER.watch_add(streamer):
                ok = True
                msg = "%s を待機リストに追加した" % streamer
            else:
                ok = None
                msg = "%s は既に待機リストにある" % streamer
        elif path == "/watch/toggle":
            streamer = form.get("streamer", [""])[0]
            if STREAMER_RE.match(streamer):
                ok, msg, _ = MANAGER.watch_set_enabled(streamer)
            else:
                msg = "配信者名を読み取れない"
        elif path == "/watch/remove":
            streamer = form.get("streamer", [""])[0]
            if STREAMER_RE.match(streamer) and MANAGER.watch_remove(streamer):
                ok = True
                msg = ("%s を待機リストから削除した（録画中ならそのまま続く。"
                       "自動追加でも戻らないよう除外に記録した）" % streamer)
            else:
                msg = "削除対象が見つからない（既に削除済みかもしれない）"
        elif path == "/settings/auto-watch":
            ok = True
            enabled = form.get("enabled", [""])[0] == "1"
            include_existing = form.get("include_existing", [""])[0] == "1"
            added = MANAGER.set_auto_watch(enabled, include_existing)
            if enabled:
                msg = "録画済み配信者の自動追加をONにした"
                if include_existing:
                    msg += ("。既存の録画済みから%d人を待機リストへ追加した"
                            % len(added))
                    if added:
                        msg += "（%s）" % "、".join(added[:10])
                        if len(added) > 10:
                            msg += "ほか"
            else:
                msg = "録画済み配信者の自動追加をOFFにした（待機リストはそのまま）"
        elif path == "/watch/import-recorded":
            added = MANAGER.import_recorded()
            if added:
                ok = True
                msg = "既存の録画済みから%d人を待機リストへ追加した（%s）" % (
                    len(added), "、".join(added[:10]))
                if len(added) > 10:
                    msg += "ほか"
            else:
                ok = None
                msg = "追加できる録画済み配信者はいなかった（既に追加済みか除外中）"
        elif path == "/favorite":
            ok, msg, _ = MANAGER.set_favorite(form.get("relpath", [""])[0])
        elif path == "/delete":
            active_paths = [a.get("path") for a in MANAGER.active_all()]
            ok, msg = MANAGER.delete_recording(
                form.get("relpath", [""])[0], active_paths=active_paths)
        elif path == "/watch/unexclude":
            streamer = form.get("streamer", [""])[0]
            if STREAMER_RE.match(streamer) \
                    and MANAGER.clear_auto_watch_exclusion(streamer):
                ok = True
                msg = ("%s の自動追加の除外を解除した"
                       "（待機リストへはまだ入っていない）" % streamer)
            else:
                msg = "除外解除の対象が見つからない"
        next_path = safe_next_path(form.get("next", [""])[0])
        sep = "&" if "?" in next_path else "?"
        kind = {True: "ok", False: "error"}.get(ok, "info")
        self.send_response(303)
        self.send_header("Location", next_path + sep + "msg="
                         + urllib.parse.quote(msg) + "&kind=" + kind)
        self.end_headers()


def safe_next_path(next_path):
    """フォーム送信後の戻り先。同一オリジンの相対パスだけを許す
    （"//host" や "/\\host" はブラウザが別ホストとして解釈する）。"""
    if not isinstance(next_path, str) or not next_path.startswith("/") \
            or next_path.startswith(("//", "/\\")) \
            or any(c in next_path for c in "\r\n\\") \
            or any(ord(c) < 0x20 or ord(c) == 0x7f for c in next_path):
        return "/"
    return next_path


class LimitedHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with a hard cap on concurrent connections and
    optional TLS.  Over the cap a new connection is closed immediately
    instead of spawning another thread.  The TLS handshake runs in the
    per-connection thread under the header timeout, so a slow or silent
    client cannot stall the accept loop.

    A single watchdog thread enforces total receive deadlines (TLS
    handshake, request line + headers, POST body): when one expires the
    socket is shut down, which makes the blocked recv() return EOF.  The
    per-recv socket timeout alone would let a client that trickles bytes
    hold a connection slot indefinitely (slowloris)."""
    daemon_threads = True
    deadline_poll = 0.25

    def __init__(self, server_address, handler_class, max_connections=32,
                 ssl_context=None, handshake_timeout=30):
        self._conn_sem = threading.BoundedSemaphore(max(1, max_connections))
        self.ssl_context = ssl_context
        self.handshake_timeout = handshake_timeout
        self._last_reject_log = 0.0
        self._deadlines = {}
        self._deadline_lock = threading.Lock()
        self._deadline_stop = threading.Event()
        super().__init__(server_address, handler_class)
        threading.Thread(target=self._deadline_loop, daemon=True,
                         name="http-deadline").start()

    # --- receive deadlines --------------------------------------------------
    def arm_deadline(self, sock, seconds, handler=None):
        with self._deadline_lock:
            self._deadlines[id(sock)] = (time.monotonic() + seconds,
                                         sock, handler)

    def disarm_deadline(self, sock):
        with self._deadline_lock:
            self._deadlines.pop(id(sock), None)

    def expire_deadlines(self, now=None):
        """期限切れの接続を shutdown する。戻り値: 切った数。"""
        now = time.monotonic() if now is None else now
        expired = []
        with self._deadline_lock:
            for key, (deadline, sock, handler) in list(self._deadlines.items()):
                if deadline <= now:
                    expired.append(sock)
                    del self._deadlines[key]
                    # Under the lock: a handler that disarms afterwards
                    # is guaranteed to see the flag and not respond.
                    if handler is not None:
                        handler.deadline_expired = True
        for sock in expired:
            try:
                # socket.socket.shutdown directly: for an SSLSocket this
                # shuts the underlying fd without touching the SSL object
                # another thread is using.
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            except OSError:
                pass
        return len(expired)

    def _deadline_loop(self):
        while not self._deadline_stop.wait(self.deadline_poll):
            try:
                self.expire_deadlines()
            except Exception as e:  # never let the watchdog die
                log("http deadline watchdog error: %s" % e)

    def server_close(self):
        self._deadline_stop.set()
        super().server_close()

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (socket.timeout, ConnectionError, ssl.SSLError)):
            # 切断・タイムアウトは日常的に起きる。トレースバックは出さない。
            log("http connection from %s ended: %s"
                % (client_address[0], exc.__class__.__name__))
            return
        super().handle_error(request, client_address)

    def process_request(self, request, client_address):
        if not self._conn_sem.acquire(blocking=False):
            now = time.time()
            if now - self._last_reject_log >= 10:
                self._last_reject_log = now
                log("http connection limit reached; rejecting %s"
                    % (client_address[0],))
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            # スレッドを起動できなかった（TasksMax 等）。枠を返す。
            # ソケットは BaseServer 側の例外処理が閉じる。
            self._conn_sem.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            if self.ssl_context is not None:
                try:
                    request.settimeout(self.handshake_timeout)
                    request = self.ssl_context.wrap_socket(
                        request, server_side=True,
                        do_handshake_on_connect=False)
                    # Total deadline for the handshake (a ClientHello
                    # trickled byte by byte would dodge the per-recv
                    # timeout).
                    self.arm_deadline(request, self.handshake_timeout)
                    try:
                        request.do_handshake()
                    finally:
                        self.disarm_deadline(request)
                except (ssl.SSLError, OSError) as e:
                    log("tls handshake failed from %s: %s"
                        % (client_address[0], e.__class__.__name__))
                    self.shutdown_request(request)
                    return
            super().process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()


def is_loopback_host(host):
    host = (host or "").strip()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def check_bind_policy(host, tls_cert, tls_key, allow_plaintext):
    """WebUI の待ち受け方針。戻り値: (TLSを使うか, 拒否理由 or None)。
    ループバック以外（"" や 0.0.0.0 を含む）を平文で待ち受けるには、
    TLS 設定か WEB_ALLOW_PLAINTEXT=1 の明示が要る。"""
    if bool(tls_cert) != bool(tls_key):
        return False, ("WEB_TLS_CERT と WEB_TLS_KEY は両方設定すること"
                       "（片方だけでは起動しない）")
    if tls_cert:
        return True, None
    if is_loopback_host(host) or allow_plaintext:
        return False, None
    return False, ("WEB_HOST=%s はループバック以外だが TLS が未設定。"
                   "WEB_TLS_CERT/WEB_TLS_KEY を設定するか、平文HTTPを承知の上で"
                   "WEB_ALLOW_PLAINTEXT=1 を明示すること（起動を拒否）"
                   % (host or "(all interfaces)"))


def check_password_policy(password, user, allow_weak):
    """起動時のパスワード方針。拒否理由 or None。
    未設定は別扱い（WebUI が 503 で全拒否する fail-closed のまま起動する）。"""
    if not password:
        return None
    weakness = password_weakness(password, user)
    if not weakness:
        return None
    if allow_weak:
        log("WARNING: WEB_PASSWORD が弱い（%s）が、WEB_ALLOW_WEAK_PASSWORD=1 "
            "により起動する。長いランダム値へ変更すること" % weakness)
        return None
    return ("WEB_PASSWORD が弱い（%s）。%d文字以上のランダムな値"
            "（例: openssl rand -base64 24）に変更すること。承知の上で使うなら "
            "WEB_ALLOW_WEAK_PASSWORD=1（起動を拒否）"
            % (weakness, WEB_PASSWORD_MIN_LENGTH))


def make_tls_context(cert, key):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    return ctx


EXIT_CONFIG = 78  # EX_CONFIG; systemd unit does not restart-loop on it


def main():
    use_tls, refusal = check_bind_policy(
        WEB_HOST, WEB_TLS_CERT, WEB_TLS_KEY, WEB_ALLOW_PLAINTEXT)
    if refusal:
        log("ERROR: " + refusal)
        return EXIT_CONFIG
    refusal = check_password_policy(WEB_PASSWORD, WEB_USER,
                                    WEB_ALLOW_WEAK_PASSWORD)
    if refusal:
        log("ERROR: " + refusal)
        return EXIT_CONFIG
    ssl_context = None
    if use_tls:
        try:
            ssl_context = make_tls_context(WEB_TLS_CERT, WEB_TLS_KEY)
        except (OSError, ssl.SSLError, ValueError) as e:
            # パスは出すが、鍵の中身や例外の詳細文字列は出さない
            log("ERROR: TLS 証明書/鍵を読み込めない（WEB_TLS_CERT=%s）: %s"
                % (WEB_TLS_CERT, e.__class__.__name__))
            return EXIT_CONFIG
    os.makedirs(STATE_DIR, exist_ok=True)
    try:
        os.makedirs(THUMB_DIR, exist_ok=True)
    except OSError as e:
        log("thumbnail dir create failed: %s" % e)
    if not WEB_PASSWORD:
        log("WARNING: WEB_PASSWORD が未設定。WebUIは503で拒否する（fail-closed）。"
            "recorder.conf に WEB_PASSWORD を設定すること")
    server = LimitedHTTPServer(
        (WEB_HOST, WEB_PORT), Handler,
        max_connections=WEB_MAX_CONNECTIONS, ssl_context=ssl_context,
        handshake_timeout=WEB_HEADER_TIMEOUT)
    poll_thread = threading.Thread(target=MANAGER.poll_loop, args=(STOP_EVENT,),
                                   daemon=True)
    poll_thread.start()
    # 旧形式（.ts.mp4 等）を faststart MP4 へ自動変換する（再生くるくる対策）
    threading.Thread(target=MANAGER.convert_legacy_loop, args=(STOP_EVENT,),
                     daemon=True).start()
    if not use_tls and not is_loopback_host(WEB_HOST):
        log("WARNING: WEB_HOST=%s はループバック以外で、WEB_ALLOW_PLAINTEXT=1 "
            "により平文HTTP＋ベーシック認証で待ち受ける。インターネットへ直接"
            "公開しないこと。LAN/tailnet内か、HTTPSリバースプロキシの背後"
            "でのみ使うこと" % WEB_HOST)
    log("recorderd start: web %s://%s:%d/ poll=%ds fast=%ds/%ds "
        "max_concurrent=%d watch=%d auto_watch=%s generic_urls=%s "
        "max_connections=%d allowed_hosts=%s auth_lockout=%d/%ds"
        % ("https" if use_tls else "http", WEB_HOST, WEB_PORT,
           POLL_INTERVAL, POLL_FAST_INTERVAL,
           POLL_FAST_WINDOW, MAX_CONCURRENT,
           len(MANAGER.watchlist), MANAGER.auto_watch_enabled,
           "on" if ALLOW_GENERIC_URLS else "off", WEB_MAX_CONNECTIONS,
           WEB_ALLOWED_HOSTS.strip() or "(auto)", WEB_AUTH_MAX_FAILURES,
           WEB_AUTH_LOCKOUT_SEC))

    def handle_signal(signum, frame):
        log("signal %d: stopping recordings and shutting down" % signum)
        STOP_EVENT.set()
        # 再起動後に「停止した録画を再開」ボタンで戻せるよう、
        # 止める前に録画中だった配信者を永続化しておく
        remembered = MANAGER.remember_active_for_shutdown()
        if remembered:
            log("remembered for resume after restart: %s"
                % ", ".join(remembered))
        with MANAGER.lock:
            streamers = list(MANAGER.active.keys())
        for streamer in streamers:
            MANAGER.stop_recording(streamer, reason="service_restart")
        # record.sh の remux 完了を待つ（systemd TimeoutStopSec 内）
        deadline = time.time() + 240
        while time.time() < deadline:
            with MANAGER.lock:
                if not MANAGER.active:
                    break
            time.sleep(1)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    log("recorderd stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
