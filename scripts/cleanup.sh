#!/usr/bin/env bash
# 古い録画の自動削除。
# 1) 保持日数より古いものを削除
# 2) ディスク使用率が上限を超えたら古い順に追加削除
# 録画ディレクトリ配下の .mp4 / .mkv / .ts のみが対象。ログは90日で削除。
# お気に入り（FAVORITES_FILE に1行1件 <provider>__<channel>/<filename>）は
# 保持日数・ディスク圧迫のどちらでも削除しない。
#
# 誤削除（データ消失）を防ぐための安全装置:
#   - どちらの段階でも、いずれかのプロセスが開いているファイル（録画中・
#     再生中）と、録画中セッション（.record.lock が開かれている／flock
#     されている配信者ディレクトリ）の進行中ファイルは消さない。
#     それを判定できない（走査失敗・お気に入りが読めない）ときは何も消さない。
#   - ディスク圧迫の段階では:
#       * BASE_DIR と同じファイルシステム上のファイルだけを対象にする
#         （find -xdev。別ディスクのファイルを消しても使用率は下がらない）
#       * 直近 CLEANUP_RECENT_MIN 分以内に更新されたものは消さない
#       * 消せる録画を全部消しても上限を下回れない場合は、圧迫の原因が
#         録画以外（BASE_DIR がルートFS上にある等）とみなし、1件も消さない
#       * 1回の実行で消すのは最大 CLEANUP_MAX_DELETE 件（0 で圧迫削除を無効化）
#       * 消しても使用量が減らない状態が3回続いたら打ち切る
set -uo pipefail
unset WEB_PASSWORD  # never needed here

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
CLEANUP_MAX_DELETE="${CLEANUP_MAX_DELETE:-50}"
CLEANUP_RECENT_MIN="${CLEANUP_RECENT_MIN:-15}"
NO_PROGRESS_LIMIT=3

check_base_dir "$BASE_DIR" || exit 1
[ -d "$BASE_DIR" ] || exit 0
case "$RETENTION_DAYS" in *[!0-9]*|"") RETENTION_DAYS=30 ;; esac
case "$MAX_DISK_PCT" in *[!0-9]*|"") MAX_DISK_PCT=85 ;; esac
case "$CLEANUP_MAX_DELETE" in *[!0-9]*|"") CLEANUP_MAX_DELETE=50 ;; esac
case "$CLEANUP_RECENT_MIN" in *[!0-9]*|"") CLEANUP_RECENT_MIN=15 ;; esac

# シンボリックリンクを解決した実パスで扱う（/proc/<pid>/fd の参照先と
# 突き合わせるため）。解決後のパスにも同じ安全確認をかける。
SCAN_BASE="$(cd "$BASE_DIR" && pwd -P)" || exit 1
check_base_dir "$SCAN_BASE" || exit 1

# お気に入りファイルが存在するのに読めない場合は、どれがお気に入りか
# 判断できないので何も消さない（fail-closed）。
if [ -e "$FAVORITES_FILE" ] && [ ! -r "$FAVORITES_FILE" ]; then
  echo "error: cannot read FAVORITES_FILE ($FAVORITES_FILE); refusing to delete anything" >&2
  exit 1
fi

is_favorite() {
  local rel="${1#"$SCAN_BASE"/}" rc
  [ -e "$FAVORITES_FILE" ] || return 1
  grep -Fxq -- "$rel" "$FAVORITES_FILE"
  rc=$?
  # 0=一致、1=不一致。2（読み取りエラー等）は保護側に倒す。
  [ "$rc" -ne 1 ]
}

# --- 使用中ファイルの一覧（1回だけ取る） ------------------------------------
# (a) /proc/<pid>/fd で開かれているファイル。同じユーザーのプロセスの分だけ
#     読める（録画の record.sh / yt-dlp / ffmpeg と recorderd は同じサービス
#     ユーザーで動く）。PID 名前空間が別（Docker の cleanup コンテナ）だと
#     何も見えない。
# (b) flock 中の <dir>/.record.lock。flock はファイル（inode）単位なので
#     PID 名前空間をまたいでも検出できる。共有ロックを非ブロッキングで
#     一瞬だけ試し、取れなければ録画中とみなす（取れたら即解放。record.sh
#     側は flock -w で数秒待つので、この一瞬で録画開始が失敗することはない）。
# 走査に失敗したら何が使用中か判断できないので、何も消さない（fail-closed）。
# STEALEAM_TEST_PROC_ROOT はテスト専用（/proc の代わりに見るディレクトリ）。
declare -A OPEN_FILES=()
declare -A LOCK_MTIME=()
OPEN_LIST="$(mktemp "${TMPDIR:-/tmp}/stealeam-cleanup.XXXXXX")" || exit 1
trap 'rm -f -- "$OPEN_LIST"' EXIT
if ! python3 -I -c '
import fcntl, os, sys
base = os.path.realpath(sys.argv[1]) + os.sep
proc_root = sys.argv[2]
out = sys.stdout.buffer
for pid in os.listdir(proc_root):  # 失敗したら非0終了 = fail-closed
    if not pid.isdigit():
        continue
    fd_dir = os.path.join(proc_root, pid, "fd")
    try:
        fds = os.listdir(fd_dir)
    except OSError:
        continue
    for fd in fds:
        try:
            target = os.readlink(os.path.join(fd_dir, fd))
        except OSError:
            continue
        if target.startswith(base):
            out.write(os.fsencode(target) + b"\0")
for name in os.listdir(base):
    lock = os.path.join(base, name, ".record.lock")
    try:
        fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        continue
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            out.write(os.fsencode(lock) + b"\0")
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
' "$SCAN_BASE" "${STEALEAM_TEST_PROC_ROOT:-/proc}" >"$OPEN_LIST"; then
  echo "error: cannot determine which recordings are in use; refusing to delete anything" >&2
  exit 1
fi
while IFS= read -r -d '' p; do
  OPEN_FILES["$p"]=1
done <"$OPEN_LIST"
# record.sh は録画中ずっと <dir>/.record.lock を開いて flock している。
# 開かれている（またはロック中の）lock の mtime（= 録画セッション開始
# 時刻）を控える。
for p in "${!OPEN_FILES[@]}"; do
  case "$p" in
    */.record.lock)
      m="$(stat -c %Y -- "$p" 2>/dev/null)" && LOCK_MTIME["${p%/.record.lock}"]="$m"
      ;;
  esac
done

# 消してはいけない理由を表示して 0 を返す。消してよければ 1。
# 引数: path mtime(整数秒)
protected_reason() {
  local path="$1" mtime="$2" dir lock_m
  if is_favorite "$path"; then echo "favorite"; return 0; fi
  if [ -n "${OPEN_FILES["$path"]+x}" ]; then echo "open"; return 0; fi
  dir="${path%/*}"
  lock_m="${LOCK_MTIME["$dir"]-}"
  if [ -n "$lock_m" ]; then
    case "$path" in
      *.mkv|*.ts) echo "recording in progress"; return 0 ;;
    esac
    if [ "$mtime" -ge "$lock_m" ]; then
      echo "current recording session"; return 0
    fi
  fi
  return 1
}

# --- 1) 保持日数超過 ----------------------------------------------------------
find "$SCAN_BASE" -type f \( -name '*.mp4' -o -name '*.mkv' -o -name '*.ts' \) \
  -mtime "+$RETENTION_DAYS" -printf '%T@ %p\0' |
while IFS= read -r -d '' entry; do
  mtime="${entry%% *}"; mtime="${mtime%%.*}"
  path="${entry#* }"
  if reason="$(protected_reason "$path" "$mtime")"; then
    echo "keep $reason (retention): $path"
  else
    echo "delete (retention): $path"
    rm -f -- "$path"
  fi
done

find "$SCAN_BASE/logs" -type f -name '*.log' -mtime +90 -delete 2>/dev/null

# --- 2) ディスク使用率 --------------------------------------------------------
# 出力: total used avail pct（バイト、pct は df の Capacity）
read_df() {
  df -P -B1 -- "$SCAN_BASE" 2>/dev/null |
    awk 'NR==2 {gsub("%","",$5); print $2, $3, $4, $5}'
}
is_uint() { case "$1" in ""|*[!0-9]*) return 1 ;; esac; return 0; }

read -r DF_TOTAL DF_USED DF_AVAIL PCT <<<"$(read_df)"
if ! is_uint "${DF_USED:-}" || ! is_uint "${DF_AVAIL:-}" || ! is_uint "${PCT:-}"; then
  echo "warning: cannot read disk usage for $SCAN_BASE; skipping disk-usage cleanup" >&2
  exit 0
fi
[ "$PCT" -le "$MAX_DISK_PCT" ] && exit 0
if [ "$CLEANUP_MAX_DELETE" -eq 0 ]; then
  echo "disk ${PCT}% > ${MAX_DISK_PCT}%: disk-usage deletion disabled (CLEANUP_MAX_DELETE=0)"
  exit 0
fi

# 候補: 同じファイルシステム上（-xdev）、直近更新でない、保護対象でないもの。
# 古い順。
CAND_PATHS=()
DELETABLE=0
mapfile -d '' ENTRIES < <(
  find "$SCAN_BASE" -xdev -type f \( -name '*.mp4' -o -name '*.mkv' -o -name '*.ts' \) \
    ! -mmin "-$CLEANUP_RECENT_MIN" -printf '%T@ %s %p\0' | LC_ALL=C sort -z -n)
for entry in "${ENTRIES[@]}"; do
  mtime="${entry%% *}"; mtime="${mtime%%.*}"
  rest="${entry#* }"
  size="${rest%% *}"
  path="${rest#* }"
  if reason="$(protected_reason "$path" "$mtime")"; then
    echo "keep $reason (disk): $path"
    continue
  fi
  CAND_PATHS+=("$path")
  is_uint "$size" && DELETABLE=$((DELETABLE + size))
done

# df の Capacity は used/(used+avail) 基準。上限まで下げるのに必要な量。
TARGET_USED=$(( (DF_USED + DF_AVAIL) * MAX_DISK_PCT / 100 ))
NEEDED=$(( DF_USED - TARGET_USED ))
if [ "$DELETABLE" -lt "$NEEDED" ]; then
  echo "disk ${PCT}% > ${MAX_DISK_PCT}%: deletable recordings on this filesystem" \
       "(${DELETABLE} bytes) cannot bring usage under the limit (need ${NEEDED} bytes);" \
       "the pressure is not from recordings. Refusing to delete. Free space" \
       "elsewhere or put BASE_DIR on a dedicated filesystem." >&2
  exit 0
fi

DELETED=0
NO_PROGRESS=0
for path in "${CAND_PATHS[@]}"; do
  [ "$PCT" -le "$MAX_DISK_PCT" ] && break
  if [ "$DELETED" -ge "$CLEANUP_MAX_DELETE" ]; then
    echo "disk ${PCT}% > ${MAX_DISK_PCT}%: per-run deletion cap reached" \
         "(CLEANUP_MAX_DELETE=$CLEANUP_MAX_DELETE); stopping" >&2
    break
  fi
  echo "disk ${PCT}% > ${MAX_DISK_PCT}%: delete $path"
  rm -f -- "$path"
  DELETED=$((DELETED + 1))
  read -r _t NEW_USED NEW_AVAIL NEW_PCT <<<"$(read_df)"
  if ! is_uint "${NEW_USED:-}" || ! is_uint "${NEW_PCT:-}"; then
    echo "warning: cannot re-read disk usage; stopping" >&2
    break
  fi
  if [ "$NEW_USED" -ge "$DF_USED" ]; then
    NO_PROGRESS=$((NO_PROGRESS + 1))
    if [ "$NO_PROGRESS" -ge "$NO_PROGRESS_LIMIT" ]; then
      echo "disk usage did not decrease after $NO_PROGRESS deletions in a row;" \
           "stopping (files may be held open, or something else is filling the disk)" >&2
      break
    fi
  else
    NO_PROGRESS=0
  fi
  DF_USED="$NEW_USED"; PCT="$NEW_PCT"
done
exit 0
