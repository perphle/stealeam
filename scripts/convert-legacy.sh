#!/usr/bin/env bash
# 旧方式の録画ファイルを、ブラウザでストリーミング再生できる
# faststart MP4（moov 先頭）へ remux する（再エンコードなし）。
#
# 対象:
#   *.ts.mp4 … 中身は MPEG-TS のまま mp4 と名乗っている旧ファイル。
#              video/mp4 として配信されてもブラウザが再生できず
#   *.mkv / *.ts … video タグで再生できない場合がある。
#   *.mp4 で moov が mdat より後ろにあるもの … 全体ダウンロード待ちになる。
# 録画中のファイル（直近60秒以内に更新 / record.sh 実行中の配信者）は触らない。
# 成功したものだけ元ファイルを消す。何度実行してもよい（冪等）。
set -uo pipefail
umask 027

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
if [ -f "$SCRIPT_DIR/conf.sh" ]; then . "$SCRIPT_DIR/conf.sh"; else . /opt/stealeam/conf.sh; fi
CONF="${RECORDER_CONF:-/etc/stealeam/stealeam.conf}"
load_recorder_conf "$CONF" || true
BASE_DIR="${BASE_DIR:-/srv/recordings}"
check_base_dir "$BASE_DIR" || exit 1
FFMPEG="${FFMPEG:-/usr/bin/ffmpeg}"
FFPROBE="${FFPROBE:-/usr/bin/ffprobe}"

# mp4 の moov が mdat より前にあるか（faststart か）を判定する。
# 戻り値: 0=faststart / 1=変換が必要（moov後置・無し・mp4でない）
is_faststart() {
  python3 -I - "$1" <<'PY'
import struct, sys
path = sys.argv[1]
try:
    with open(path, "rb") as f:
        f.seek(0, 2); size = f.tell(); off = 0
        seen_mdat = False
        while off + 8 <= size:
            f.seek(off); hdr = f.read(8)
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
                sys.exit(1 if seen_mdat else 0)
            if typ == b"mdat":
                seen_mdat = True
            off += sz
except OSError:
    pass
sys.exit(1)
PY
}

# ファイルが誰かに開かれているか（録画中ファイルの誤変換防止）
is_open() {
  python3 -I - "$1" <<'PY'
import os, sys
target = os.path.realpath(sys.argv[1])
for pid in os.listdir("/proc"):
    if not pid.isdigit():
        continue
    fd_dir = "/proc/%s/fd" % pid
    try:
        fds = os.listdir(fd_dir)
    except OSError:
        continue
    for fd in fds:
        try:
            if os.readlink(os.path.join(fd_dir, fd)) == target:
                sys.exit(0)
        except OSError:
            continue
sys.exit(1)
PY
}

converted=0; skipped=0; failed=0
shopt -s nullglob
for dir in "$BASE_DIR"/*/; do
  streamer="$(basename "$dir")"
  [ "$streamer" = "logs" ] && continue
  for src in "$dir"*.ts.mp4 "$dir"*.mkv "$dir"*.ts "$dir"*.mp4; do
    [ -f "$src" ] || continue
    case "$src" in *.ts.mp4) base="${src%.ts.mp4}" ;;
      *.mkv) base="${src%.mkv}" ;;
      *.ts)  base="${src%.ts}" ;;
      *.mp4) base="${src%.mp4}" ;;
    esac
    dst="${base}.mp4"
    # 既に faststart な mp4 はそのまま
    if [ "$src" = "$dst" ] && is_faststart "$src"; then
      continue
    fi
    # 直近60秒以内に更新されたもの・開かれているものは録画中なので触らない
    # （同じ配信者が再び録画中でも、古い録画ファイル自体は変換してよい）
    now=$(date +%s); mtime=$(stat -c %Y "$src")
    if [ $((now - mtime)) -lt 60 ] || is_open "$src"; then
      echo "skip (recording/recent): $src"; skipped=$((skipped + 1)); continue
    fi
    # 変換先が別に存在する場合は上書きしない
    if [ "$src" != "$dst" ] && [ -e "$dst" ]; then
      echo "skip (dst exists): $src -> $dst"; skipped=$((skipped + 1)); continue
    fi
    tmp="${base}.faststart.tmp.mp4"
    rm -f "$tmp"
    echo "convert: $src -> $dst"
    # -protocol_whitelist file: local input only (see record.sh)
    if "$FFMPEG" -nostdin -v error -y -protocol_whitelist file -i "$src" -c copy \
         -movflags +faststart "$tmp" \
       && [ -s "$tmp" ] && is_faststart "$tmp" \
       && "$FFPROBE" -v error -protocol_whitelist file -show_entries format=duration \
            -of csv=p=0 "$tmp" >/dev/null 2>&1; then
      # 元ファイルの所有者・時刻を引き継ぐ
      chown --reference="$src" "$tmp" 2>/dev/null || true
      touch -r "$src" "$tmp" 2>/dev/null || true
      mv -f "$tmp" "$dst"
      [ "$src" != "$dst" ] && rm -f "$src"
      converted=$((converted + 1))
    else
      rm -f "$tmp"
      echo "FAILED (元ファイルは残す): $src" >&2
      failed=$((failed + 1))
    fi
  done
done
echo "convert-legacy: converted=$converted skipped=$skipped failed=$failed"
[ "$failed" -eq 0 ]
