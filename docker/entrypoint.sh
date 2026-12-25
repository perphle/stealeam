#!/usr/bin/env bash
# Container entrypoint for stealeam.
#
# Why this exists: recorderd.py reads config as "environment > config file
# > defaults", while record.sh/cleanup.sh load the config file through
# scripts/conf.sh and let file values override the environment.  To keep
# both consistent (and to keep container-internal paths correct), this
# script merges, in order:
#   1. built-in defaults (mirroring config/stealeam.conf.example)
#   2. /config/stealeam.conf, if the operator mounted one (read-only)
#   3. non-empty environment variables (compose passes .env values through)
#   4. forced container paths (volumes, tool locations, bind address)
# and writes the result to $RECORDER_CONF on a tmpfs.  The config-env
# variables are then unset so recorderd and the shell scripts read exactly
# the same generated file.
#
# WEB_PASSWORD is deliberately NOT written into the generated file: it
# stays in the environment, where recorderd.py reads it.  Without it the
# recorder refuses to start (fail-closed, same as the systemd install);
# compose.yaml also marks it required so `docker compose up` fails early.
#
# Modes:
#   recorder      (default) exec recorderd.py
#   cleanup-loop  run cleanup.sh now and then every CLEANUP_INTERVAL_SEC
#                 (0 disables cleanup entirely)
#   record ...    exec record.sh with the given arguments
#   anything else exec it as-is
set -euo pipefail
umask 077

MODE="${1:-recorder}"

if [ "$MODE" = "recorder" ] && [ -z "${WEB_PASSWORD:-}" ]; then
  echo "error: WEB_PASSWORD is not set; refusing to start (fail-closed)." >&2
  echo "       Copy docker/.env.example to .env and set a long random" >&2
  echo "       WEB_PASSWORD there, then run: docker compose up -d" >&2
  exit 78
fi

# Writable scratch: /run/stealeam is a tmpfs from compose.yaml;
# /tmp is a tmpfs too (yt-dlp's standalone binary unpacks itself there,
# which is why /tmp must not be mounted noexec).
mkdir -p /run/stealeam /tmp/home /tmp/cache

python3 -I - <<'PY'
import os
import sys

STATE = "/var/lib/stealeam"
DEFAULTS = {
    "BASE_DIR": "/srv/recordings",
    "FORMAT": "bestvideo[height<=720][vcodec^=avc1]+bestaudio[acodec^=mp4a]/bestvideo[height<=720]+bestaudio/best[height<=720]/best",
    "DEFAULT_PROVIDER": "",
    "RETENTION_DAYS": "30",
    "MAX_DISK_PCT": "85",
    "YTDLP": "/opt/stealeam/bin/yt-dlp",
    "FFMPEG": "/usr/bin/ffmpeg",
    "FFPROBE": "/usr/bin/ffprobe",
    # Working copy on tmpfs; see setup_cookies below.  The operator's
    # file itself stays on the read-only mount.
    "COOKIES": "/run/stealeam/cookies.txt",
    "RECONNECT_MAX": "30",
    "RECONNECT_DELAY": "5",
    "WEB_HOST": "0.0.0.0",
    "WEB_PORT": "8787",
    "WEB_USER": "admin",
    "POLL_INTERVAL_SEC": "180",
    "POLL_FAST_INTERVAL_SEC": "30",
    "POLL_FAST_WINDOW_SEC": "1800",
    "MAX_CONCURRENT": "3",
    "STATE_DIR": STATE,
    "WATCHLIST_FILE": STATE + "/watchlist.txt",
    "WATCH_DISABLED_FILE": STATE + "/watch-disabled.txt",
    "RECORDINGS_LIMIT": "60",
    "THUMB_DIR": STATE + "/thumbnails",
    "AUTO_WATCH_RECORDED": "0",
    "AUTO_WATCH_FILE": STATE + "/auto-watch.json",
    "FAVORITES_FILE": STATE + "/favorites.txt",
    "PROGRESS_FILE": STATE + "/playback-progress.json",
    "STOPPED_RECORDINGS_FILE": STATE + "/stopped-recordings.json",
    "STOPPED_BOOTSTRAP_WINDOW_SEC": "1200",
    "LIVE_TAIL_BYTES": "12582912",
    "LIVE_MAX_STREAMS": "4",
    "RECORD_SCRIPT": "/opt/stealeam/record.sh",
    "LIMIT_RATE": "",
    "ALLOW_GENERIC_URLS": "0",
    "CLEANUP_MAX_DELETE": "50",
    "CLEANUP_RECENT_MIN": "15",
    "WEB_HEADER_TIMEOUT_SEC": "30",
    "WEB_MAX_CONNECTIONS": "32",
    # Host-header allow-list (DNS rebinding defence).  127.0.0.1 and
    # localhost always work; add the name a reverse proxy forwards.
    "WEB_ALLOWED_HOSTS": "",
    "WEB_AUTH_MAX_FAILURES": "10",
    "WEB_AUTH_LOCKOUT_SEC": "300",
    "WEB_ALLOW_WEAK_PASSWORD": "0",
    # The container must bind 0.0.0.0 for Docker port publishing, which
    # recorderd refuses without TLS unless plain HTTP is acknowledged.
    # It is acknowledged here because compose.yaml publishes the port on
    # the host loopback only.  TLS inside the container is not wired up;
    # terminate HTTPS in a reverse proxy on the host instead.
    "WEB_ALLOW_PLAINTEXT": "1",
    "WEB_TLS_CERT": "",
    "WEB_TLS_KEY": "",
}
# Paths that must point at the container layout no matter what the mounted
# config or environment says; otherwise recordings/state would land on the
# read-only root filesystem or outside the volumes and be lost.
FORCED = {
    "BASE_DIR", "STATE_DIR", "YTDLP", "FFMPEG", "FFPROBE", "COOKIES",
    "WEB_HOST", "WEB_PORT", "WEB_ALLOW_PLAINTEXT", "WEB_TLS_CERT",
    "WEB_TLS_KEY", "RECORD_SCRIPT", "THUMB_DIR",
    "WATCHLIST_FILE", "WATCH_DISABLED_FILE", "AUTO_WATCH_FILE",
    "FAVORITES_FILE", "PROGRESS_FILE", "STOPPED_RECORDINGS_FILE",
}

conf = dict(DEFAULTS)
source = {key: "default" for key in DEFAULTS}

base_path = "/config/stealeam.conf"
if os.path.isfile(base_path):
    with open(base_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key, val = key.strip(), val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                val = val[1:-1]
            if key == "WEB_PASSWORD":
                print("warning: WEB_PASSWORD in %s is ignored in Docker; "
                      "set it in .env instead" % base_path, file=sys.stderr)
                continue
            if key not in DEFAULTS:
                print("warning: unknown config key ignored: %s" % key,
                      file=sys.stderr)
                continue
            conf[key] = val
            source[key] = base_path

for key in DEFAULTS:
    val = os.environ.get(key)
    if val:  # empty env means "not set" (compose passes blanks through)
        conf[key] = val
        source[key] = "environment"

for key in sorted(FORCED):
    if conf[key] != DEFAULTS[key]:
        print("note: %s=%s from %s overridden to %s (container layout)"
              % (key, conf[key], source[key], DEFAULTS[key]),
              file=sys.stderr)
    conf[key] = DEFAULTS[key]

out_path = os.environ.get(
    "RECORDER_CONF", "/run/stealeam/stealeam.conf")
lines = ["# Generated by docker/entrypoint.sh; do not edit.",
         "# WEB_PASSWORD is intentionally absent (environment only)."]
for key in sorted(conf):
    val = conf[key]
    if "\n" in val or "\r" in val:
        print("error: config value for %s contains a newline" % key,
              file=sys.stderr)
        sys.exit(78)
    if val and any(c in val for c in " \t#'\""):
        if '"' in val:
            print("error: config value for %s contains a double quote; "
                  "not supported in Docker config generation" % key,
                  file=sys.stderr)
            sys.exit(78)
        val = '"%s"' % val
    lines.append("%s=%s" % (key, val))

fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as f:
    f.write("\n".join(lines) + "\n")
PY

# recorderd.py would otherwise let these environment values override the
# generated file; record.sh/cleanup.sh would do the opposite.  Unset them
# so every component reads the one generated config.  WEB_PASSWORD and
# WEB_USER stay: the password is env-only by design, and the user name is
# also in the generated file with the same value.
for key in BASE_DIR FORMAT DEFAULT_PROVIDER RETENTION_DAYS MAX_DISK_PCT \
           YTDLP FFMPEG FFPROBE COOKIES RECONNECT_MAX RECONNECT_DELAY \
           POLL_INTERVAL_SEC POLL_FAST_INTERVAL_SEC POLL_FAST_WINDOW_SEC \
           MAX_CONCURRENT STATE_DIR WATCHLIST_FILE WATCH_DISABLED_FILE \
           RECORDINGS_LIMIT THUMB_DIR AUTO_WATCH_RECORDED AUTO_WATCH_FILE \
           FAVORITES_FILE PROGRESS_FILE STOPPED_RECORDINGS_FILE \
           STOPPED_BOOTSTRAP_WINDOW_SEC LIVE_TAIL_BYTES LIVE_MAX_STREAMS \
           RECORD_SCRIPT LIMIT_RATE ALLOW_GENERIC_URLS CLEANUP_MAX_DELETE \
           CLEANUP_RECENT_MIN WEB_HEADER_TIMEOUT_SEC WEB_MAX_CONNECTIONS \
           WEB_ALLOW_PLAINTEXT WEB_TLS_CERT WEB_TLS_KEY WEB_ALLOWED_HOSTS \
           WEB_AUTH_MAX_FAILURES WEB_AUTH_LOCKOUT_SEC \
           WEB_ALLOW_WEAK_PASSWORD; do
  unset "$key"
done
[ -n "${WEB_USER:-}" ] || unset WEB_USER
export RECORDER_CONF="${RECORDER_CONF:-/run/stealeam/stealeam.conf}"
export BASE_DIR=/srv/recordings
export STATE_DIR=/var/lib/stealeam
# Inside the container the WebUI must bind all interfaces or Docker's port
# publishing cannot reach it.  Exposure is controlled on the host side:
# compose.yaml publishes 127.0.0.1:8787 only.  Never publish this port on
# a non-loopback host address or directly to the internet (plain HTTP +
# basic auth); use an HTTPS reverse proxy for remote access.
export WEB_HOST=0.0.0.0
export WEB_PORT=8787
export HOME=/tmp/home
export XDG_CACHE_HOME=/tmp/cache
export TMPDIR=/tmp

for dir in "$BASE_DIR" "$STATE_DIR"; do
  if [ ! -w "$dir" ]; then
    echo "error: $dir is not writable by uid $(id -u)." >&2
    echo "       Named volumes work out of the box; for bind mounts run:" >&2
    echo "       sudo chown -R 10001:10001 <host-directory>" >&2
    exit 78
  fi
done
mkdir -p "$BASE_DIR/logs" "$STATE_DIR/thumbnails"

# yt-dlp saves its cookie jar back to the --cookies path on exit, so
# pointing it at the read-only mount can fail the run.  Copy the
# operator's file (read-only mount) to a tmpfs working copy instead.
# Cookie updates during the container's life live in that copy and are
# discarded on recreate; re-export cookies.txt when it goes stale, and
# restart the container after replacing it on the host.
setup_cookies() {
  local src=/run/secrets/cookies.d/cookies.txt
  local dst=/run/stealeam/cookies.txt
  if [ -f "$src" ] && [ -s "$src" ]; then
    install -m 0600 "$src" "$dst"
    echo "cookies: copied from read-only mount to tmpfs working copy"
  elif [ -f "$src" ]; then
    rm -f "$dst"
    echo "warning: cookies.txt is empty; ignoring it." >&2
    echo "         Remove docker/cookies/cookies.txt if unused." >&2
  else
    rm -f "$dst"
    echo "cookies: none (optional; only needed if a site requires login)"
  fi
}

case "$MODE" in
  recorder)
    setup_cookies
    echo "stealeam: WebUI on container 0.0.0.0:8787;" \
         "compose publishes it on host 127.0.0.1:8787 only"
    # -I: isolated mode (ignores PYTHON* env vars, so keep output
    # unbuffered and bytecode off with explicit -u / -B).
    exec python3 -I -u -B /opt/stealeam/recorderd.py
    ;;
  cleanup-loop)
    unset WEB_PASSWORD
    interval="${CLEANUP_INTERVAL_SEC:-86400}"
    case "$interval" in
      *[!0-9]*|"") echo "error: CLEANUP_INTERVAL_SEC must be a number" >&2
                   exit 78 ;;
    esac
    if [ "$interval" -eq 0 ]; then
      echo "cleanup: disabled (CLEANUP_INTERVAL_SEC=0)"
      exec sleep infinity
    fi
    echo "cleanup: running now, then every ${interval}s" \
         "(retention/disk rules from the generated config)"
    sleep_pid=""
    # shellcheck disable=SC2064
    trap 'if [ -n "$sleep_pid" ]; then kill "$sleep_pid" 2>/dev/null || true; fi; exit 0' TERM INT
    while :; do
      /opt/stealeam/cleanup.sh \
        || echo "warning: cleanup.sh failed; will retry next interval" >&2
      sleep "$interval" &
      sleep_pid=$!
      wait "$sleep_pid" || true
      sleep_pid=""
    done
    ;;
  record)
    shift
    unset WEB_PASSWORD  # only recorderd needs it
    setup_cookies
    exec /opt/stealeam/record.sh "$@"
    ;;
  *)
    unset WEB_PASSWORD  # only recorderd needs it
    exec "$@"
    ;;
esac
