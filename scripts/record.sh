#!/usr/bin/env bash
# Record one live stream with yt-dlp until it ends.
# Usage: record.sh [--channel-key provider:channel] <https-stream-url>
#
# The channel key decides the storage directory
# (BASE_DIR/<provider>__<channel>/) and which provider's status check is
# used for auto-reconnect.  Without --channel-key the URL is classified
# by app/providers.py.  With --channel-key the URL must still belong to
# the same provider.  URLs of unsupported sites (the "generic" provider)
# are refused unless ALLOW_GENERIC_URLS=1 is set in the config or
# environment.  Only providers with a verified status source get
# status-based reconnect decisions; for others a yt-dlp exit is retried
# up to RECONNECT_MAX times and then given up.
#
# Output is merged to .mkv first (survives interruption) and remuxed to
# faststart .mp4 (stream-copy, no re-encode) when a segment ends.
# SIGTERM/SIGINT stops recording and still remuxes what was captured.
set -uo pipefail
# The WebUI password is never needed here; do not pass it on to yt-dlp /
# ffmpeg (e.g. `docker compose exec recorder record.sh ...` inherits the
# container environment, which carries WEB_PASSWORD).
unset WEB_PASSWORD
# Recordings, logs and locks are private to the service user/group even
# when started by hand over SSH (the systemd unit sets UMask=0027 too).
umask 027

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR=""
for cand in "$SCRIPT_DIR" "$SCRIPT_DIR/../app" /opt/stealeam; do
  if [ -f "$cand/providers.py" ]; then APP_DIR="$(cd "$cand" && pwd)"; break; fi
done
if [ -z "$APP_DIR" ]; then
  echo "error: providers.py not found near $SCRIPT_DIR" >&2
  exit 2
fi
if [ -f "$SCRIPT_DIR/conf.sh" ]; then
  # shellcheck source=conf.sh
  . "$SCRIPT_DIR/conf.sh"
else
  . "$APP_DIR/conf.sh"
fi

CONF="${RECORDER_CONF:-/etc/stealeam/stealeam.conf}"
load_recorder_conf "$CONF" || true

BASE_DIR="${BASE_DIR:-/srv/recordings}"
FORMAT="${FORMAT:-bestvideo[height<=720][vcodec^=avc1]+bestaudio[acodec^=mp4a]/bestvideo[height<=720]+bestaudio/best[height<=720]/best}"
YTDLP="${YTDLP:-/opt/stealeam/bin/yt-dlp}"
FFMPEG="${FFMPEG:-/usr/bin/ffmpeg}"
COOKIES="${COOKIES:-/etc/stealeam/cookies.txt}"
RECONNECT_MAX="${RECONNECT_MAX:-30}"
RECONNECT_DELAY="${RECONNECT_DELAY:-5}"
case "$RECONNECT_MAX" in *[!0-9]*|"") RECONNECT_MAX=30 ;; esac
case "$RECONNECT_DELAY" in *[!0-9]*|"") RECONNECT_DELAY=5 ;; esac
# Fail-closed: only an explicit "1" enables unverified generic URLs.
ALLOW_GENERIC_URLS="${ALLOW_GENERIC_URLS:-0}"

CHANNEL_KEY=""
URL=""
while [ $# -gt 0 ]; do
  case "$1" in
    --channel-key) CHANNEL_KEY="${2:-}"; shift 2 ;;
    --) shift; URL="${1:-}"; shift ;;
    -*) echo "error: unknown option: $1" >&2; exit 2 ;;
    *) URL="$1"; shift ;;
  esac
done
if [ -z "$URL" ]; then
  echo "usage: $0 [--channel-key provider:channel] <https-stream-url>" >&2
  exit 2
fi

# python3 -I: isolated mode (ignore PYTHON* env vars, user site-packages
# and the current directory), so nothing in the environment or CWD can
# inject modules.  APP_DIR is added to sys.path explicitly where needed.
# Channel/provider gating runs first (no network), then the URL safety
# check (which resolves DNS).
RESOLVED="$(python3 -I - "$APP_DIR" "$URL" "$CHANNEL_KEY" "$ALLOW_GENERIC_URLS" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
import providers
url, key = sys.argv[2], sys.argv[3]
allow_generic = providers.generic_allowed(sys.argv[4])
url_channel = providers.parse_channel_input(url, allow_generic=allow_generic)
if url_channel is None:
    if not allow_generic and providers.parse_channel_input(
            url, allow_generic=True) is not None:
        print("error: URLs of unsupported sites (generic provider) are "
              "disabled; set ALLOW_GENERIC_URLS=1 to allow them at your "
              "own risk", file=sys.stderr)
    sys.exit(1)
if key:
    channel = providers.channel_from_key(key)
    if channel is None or channel.provider_id != url_channel.provider_id:
        print("error: --channel-key provider does not match the URL",
              file=sys.stderr)
        sys.exit(1)
else:
    channel = url_channel
print(channel.key)
print(channel.storage_dir)
print(channel.channel_id)
print("1" if providers.supports_polling(channel.key) else "0")
PY
)" || { echo "error: cannot identify channel from URL/key" >&2; exit 2; }

if ! python3 -I "$APP_DIR/url_safety.py" "$URL"; then
  exit 2
fi
CHANNEL_KEY="$(printf '%s\n' "$RESOLVED" | sed -n 1p)"
STORAGE_DIR="$(printf '%s\n' "$RESOLVED" | sed -n 2p)"
CHANNEL_ID="$(printf '%s\n' "$RESOLVED" | sed -n 3p)"
HAS_STATUS="$(printf '%s\n' "$RESOLVED" | sed -n 4p)"

check_base_dir "$BASE_DIR" || exit 2
OUT_DIR="$BASE_DIR/$STORAGE_DIR"
LOG_DIR="$BASE_DIR/logs"
mkdir -p "$OUT_DIR" "$LOG_DIR"

# Open without truncating (>>): the lock's mtime marks the start of the
# session that holds it, and cleanup.sh protects files newer than that.
# A second, refused attempt must not move it.
exec 9>>"$OUT_DIR/.record.lock"
# -w 5: cleanup.sh probes this lock for an instant (shared, non-blocking)
# to detect in-progress recordings across PID namespaces; wait briefly
# instead of failing if that probe happens to coincide with our start.
if ! flock -w 5 9; then
  echo "error: $CHANNEL_KEY is already recording" >&2
  exit 1
fi
touch -- "$OUT_DIR/.record.lock"  # session start (see above)

STAMP="$(date +%Y-%m-%d_%H%M)"
if [ -e "$OUT_DIR/${STAMP}_${CHANNEL_ID}.mkv" ] \
   || [ -e "$OUT_DIR/${STAMP}_${CHANNEL_ID}.mp4" ] \
   || [ -e "$OUT_DIR/${STAMP}_${CHANNEL_ID}.ts" ]; then
  STAMP="$(date +%Y-%m-%d_%H%M%S)"
fi
COOKIE_ARGS=()
[ -f "$COOKIES" ] && COOKIE_ARGS=(--cookies "$COOKIES")
RATE_ARGS=()
[ -n "${LIMIT_RATE:-}" ] && RATE_ARGS=(--limit-rate "$LIMIT_RATE")

LOG_FILE="$LOG_DIR/${STAMP}_${STORAGE_DIR}.log"

channel_status() {
  if [ -n "${RECORDER_STATUS_CMD:-}" ]; then
    $RECORDER_STATUS_CMD "$CHANNEL_KEY" 2>/dev/null || echo unknown
    return
  fi
  python3 -I - "$APP_DIR" "$CHANNEL_KEY" <<'PY' 2>/dev/null || echo unknown
import sys
sys.path.insert(0, sys.argv[1])
import providers
status, _err = providers.check_status(sys.argv[2])
print(status or "unknown")
PY
}

remux_segment() {
  local base="$1" src="" cand
  for cand in "$base.mkv" "$base.mkv.mp4" "$base.ts.mp4" "$base.ts" \
              "$base.mkv.part" "$base.ts.part"; do
    if [ -s "$cand" ]; then src="$cand"; break; fi
  done
  rm -f "$base.mkv.ytdl" "$base.ts.ytdl" \
        "$base.mkv.part-Frag"*.part "$base.mkv-Frag"* \
        "$base.ts.part-Frag"*.part "$base.ts-Frag"*
  if [ -z "$src" ]; then
    rm -f "$base.mkv" "$base.ts"
    return 1
  fi
  if [ "$src" = "$base.mp4" ]; then
    echo "[$(date '+%F %T')] done: $base.mp4 ($(du -h "$base.mp4" | cut -f1))" | tee -a "$LOG_FILE"
    return 0
  fi
  # -protocol_whitelist file: the input is a local file; never let its
  # content (remote, attacker-influenced) make ffmpeg open URLs.
  if "$FFMPEG" -nostdin -y -protocol_whitelist file -i "$src" -c copy -movflags +faststart "$base.mp4" >>"$LOG_FILE" 2>&1 \
     && [ -s "$base.mp4" ]; then
    rm -f "$src"
    echo "[$(date '+%F %T')] done: $base.mp4 ($(du -h "$base.mp4" | cut -f1))" | tee -a "$LOG_FILE"
  else
    rm -f "$base.mp4"
    echo "[$(date '+%F %T')] remux failed; keeping source: $src" | tee -a "$LOG_FILE"
  fi
  return 0
}

STOPPED=0
CHILD=""
trap 'STOPPED=1; [ -n "$CHILD" ] && kill -TERM "$CHILD" 2>/dev/null' TERM INT

SEGMENT=1
RECONNECTS=0
DELAY="$RECONNECT_DELAY"
ANY_RECORDED=0
while :; do
  if [ "$SEGMENT" -eq 1 ]; then
    BASE="$OUT_DIR/${STAMP}_${CHANNEL_ID}"
  else
    BASE="$OUT_DIR/${STAMP}_${CHANNEL_ID}_p${SEGMENT}"
  fi
  echo "[$(date '+%F %T')] record start: $CHANNEL_KEY $URL -> $BASE.mkv" | tee -a "$LOG_FILE"
  SEG_START=$(date +%s)

  "$YTDLP" \
    --no-config \
    --no-playlist \
    --format "$FORMAT" \
    --no-part \
    --hls-use-mpegts \
    --merge-output-format mkv \
    --fragment-retries 30 \
    --retries 10 \
    --socket-timeout 30 \
    --ffmpeg-location "$FFMPEG" \
    "${COOKIE_ARGS[@]}" \
    "${RATE_ARGS[@]}" \
    -o "$BASE.mkv" \
    "$URL" >>"$LOG_FILE" 2>&1 &
  CHILD=$!
  wait "$CHILD"
  YTDLP_RC=$?
  CHILD=""
  SEG_SEC=$(( $(date +%s) - SEG_START ))
  echo "[$(date '+%F %T')] yt-dlp exited rc=$YTDLP_RC stopped=$STOPPED segment=$SEGMENT duration=${SEG_SEC}s" | tee -a "$LOG_FILE"

  if remux_segment "$BASE"; then
    ANY_RECORDED=1
  fi

  [ "$STOPPED" -eq 1 ] && break

  STATUS="$(channel_status)"
  if [ "$HAS_STATUS" = "1" ] && [ "$STATUS" != "live" ] && [ "$STATUS" != "unknown" ]; then
    echo "[$(date '+%F %T')] status=$STATUS; stream ended" | tee -a "$LOG_FILE"
    break
  fi
  if [ "$HAS_STATUS" != "1" ] && [ "$ANY_RECORDED" -eq 0 ] && [ "$SEG_SEC" -lt 10 ]; then
    echo "[$(date '+%F %T')] no data recorded; giving up" | tee -a "$LOG_FILE"
    break
  fi
  if [ "$RECONNECTS" -ge "$RECONNECT_MAX" ]; then
    echo "[$(date '+%F %T')] reconnect cap $RECONNECT_MAX reached" | tee -a "$LOG_FILE"
    break
  fi
  RECONNECTS=$((RECONNECTS + 1))
  SEGMENT=$((SEGMENT + 1))
  echo "[$(date '+%F %T')] reconnecting in ${DELAY}s (${RECONNECTS}/${RECONNECT_MAX}, status=$STATUS)" | tee -a "$LOG_FILE"
  sleep "$DELAY" &
  CHILD=$!
  wait "$CHILD" 2>/dev/null
  CHILD=""
  [ "$STOPPED" -eq 1 ] && break
  if [ "$SEG_SEC" -ge 120 ]; then
    DELAY="$RECONNECT_DELAY"
  elif [ "$DELAY" -lt 60 ]; then
    DELAY=$((DELAY * 2))
    [ "$DELAY" -gt 60 ] && DELAY=60
  fi
done
trap - TERM INT

if [ "$ANY_RECORDED" -eq 0 ]; then
  echo "error: nothing recorded (offline or wrong URL?). log: $LOG_FILE" >&2
  exit 1
fi
exit 0
