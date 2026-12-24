#!/usr/bin/env bash
# 古い録画の自動削除。
# 1) 保持日数より古いものを削除
# 2) ディスク使用率が上限を超えたら古い順に追加削除
# 録画ディレクトリ配下の .mp4 / .mkv / .ts のみが対象。ログは90日で削除。
# お気に入り（FAVORITES_FILE に1行1件 <provider>__<channel>/<filename>）は
# 保持日数・ディスク圧迫のどちらでも削除しない。
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
if [ -f "$SCRIPT_DIR/conf.sh" ]; then . "$SCRIPT_DIR/conf.sh"; else . /opt/stealeam/conf.sh; fi
CONF="${RECORDER_CONF:-/etc/stealeam/stealeam.conf}"
load_recorder_conf "$CONF" || true

BASE_DIR="${BASE_DIR:-/srv/recordings}"
BASE_DIR="${BASE_DIR%/}"
RETENTION_DAYS="${RETENTION_DAYS:-30}"
MAX_DISK_PCT="${MAX_DISK_PCT:-85}"
STATE_DIR="${STATE_DIR:-/var/lib/stealeam}"
FAVORITES_FILE="${FAVORITES_FILE:-$STATE_DIR/favorites.txt}"

check_base_dir "$BASE_DIR" || exit 1
[ -d "$BASE_DIR" ] || exit 0
case "$RETENTION_DAYS" in *[!0-9]*|"") RETENTION_DAYS=30 ;; esac
case "$MAX_DISK_PCT" in *[!0-9]*|"") MAX_DISK_PCT=85 ;; esac

is_favorite() {
  local rel="${1#"$BASE_DIR"/}"
  [ -f "$FAVORITES_FILE" ] || return 1
  grep -Fxq -- "$rel" "$FAVORITES_FILE"
}

# 1) 保持日数超過（お気に入りは除く）
find "$BASE_DIR" -type f \( -name '*.mp4' -o -name '*.mkv' -o -name '*.ts' \) \
  -mtime "+$RETENTION_DAYS" -print0 |
while IFS= read -r -d '' path; do
  if is_favorite "$path"; then
    echo "keep favorite (retention): $path"
  else
    echo "delete (retention): $path"
    rm -f "$path"
  fi
done

find "$BASE_DIR/logs" -type f -name '*.log' -mtime +90 -delete 2>/dev/null

# 2) ディスク使用率チェック（古い順に消して上限以下にする。お気に入りは除く）
while :; do
  PCT="$(df -P "$BASE_DIR" | awk 'NR==2 {gsub("%","",$5); print $5}')"
  [ "${PCT:-0}" -le "$MAX_DISK_PCT" ] && break
  OLDEST=""
  while IFS= read -r line; do
    candidate="${line#* }"
    if ! is_favorite "$candidate"; then
      OLDEST="$candidate"
      break
    fi
  done <<EOF
$(find "$BASE_DIR" -type f \( -name '*.mp4' -o -name '*.mkv' -o -name '*.ts' \) \
            -printf '%T@ %p\n' | sort -n)
EOF
  [ -z "$OLDEST" ] && break
  echo "disk ${PCT}% > ${MAX_DISK_PCT}%: delete $OLDEST"
  rm -f "$OLDEST"
done
exit 0
