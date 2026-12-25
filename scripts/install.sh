#!/usr/bin/env bash
# 録画VM構築スクリプト。新しいAlmaLinux 9/10 VM上で root として実行する。
#   sudo bash scripts/install.sh
# 前提: ユーザー recorder が存在し（無ければ作る）、/srv/recordings が
#       録画用ディスクにマウント済み（または通常ディレクトリでも可）。
#       SELinux は有効（enforcing）のまま使う前提。
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"
REC_USER="${REC_USER:-stealeam}"

if [ "$(id -u)" -ne 0 ]; then
  echo "rootで実行してください: sudo bash scripts/install.sh" >&2
  exit 1
fi
id "$REC_USER" >/dev/null 2>&1 || useradd -m -s /bin/bash "$REC_USER"

# --- パッケージ（dnf） -----------------------------------------------------
# ffmpeg は標準リポジトリに無いため EPEL + RPM Fusion free から入れる。
# （EPEL の ffmpeg-free でも -c copy の remux だけなら足りるが、
#   コーデック制限で後から詰まらないようフル版の ffmpeg を使う）
dnf -y install epel-release
# CRB（CodeReady Builder）を有効化する。ffmpeg の依存（ladspa 等）が
if [ -x /usr/bin/crb ]; then
  /usr/bin/crb enable
else
  dnf config-manager --set-enabled crb
fi
dnf -y install \
  "https://mirrors.rpmfusion.org/free/el/rpmfusion-free-release-$(rpm -E %rhel).noarch.rpm"
# util-linux: flock / policycoreutils-python-utils: semanage（SELinuxラベル設定）
# curl は curl-minimal が標準で入っているため追加しない（競合回避）。
# python3: recorderd（WebUI/待機デーモン、標準ライブラリのみ）
dnf -y install ffmpeg util-linux ca-certificates policycoreutils-python-utils python3

# --- yt-dlp（公式スタンドアロンバイナリ） ----------------------------------
# AlmaLinux 9 の標準Pythonは3.9で新しい yt-dlp の要求を満たさない場合があるため、
# Pythonに依存しない公式バイナリを使う。更新は root で yt-dlp -U。
mkdir -p /opt/stealeam/bin /etc/stealeam /srv/recordings/logs
# Pin + verify yt-dlp.  Set YTDLP_VERSION to a release tag to pin;
# the SHA-256 is checked against the release's SHA2-256SUMS either way.
YTDLP_VERSION="${YTDLP_VERSION:-latest}"
if [ "$YTDLP_VERSION" = "latest" ]; then
  YTDLP_BASE="https://github.com/yt-dlp/yt-dlp/releases/latest/download"
else
  YTDLP_BASE="https://github.com/yt-dlp/yt-dlp/releases/download/$YTDLP_VERSION"
fi
curl -fL --retry 3 -o /opt/stealeam/bin/yt-dlp "$YTDLP_BASE/yt-dlp_linux"
curl -fL --retry 3 -o /tmp/yt-dlp-SHA2-256SUMS "$YTDLP_BASE/SHA2-256SUMS"
EXPECTED="$(awk '$2 == "yt-dlp_linux" {print $1}' /tmp/yt-dlp-SHA2-256SUMS)"
ACTUAL="$(sha256sum /opt/stealeam/bin/yt-dlp | awk '{print $1}')"
if [ -z "$EXPECTED" ] || [ "$EXPECTED" != "$ACTUAL" ]; then
  echo "error: yt-dlp checksum verification failed; refusing to install" >&2
  rm -f /opt/stealeam/bin/yt-dlp
  exit 1
fi
chmod 0755 /opt/stealeam/bin/yt-dlp

install -m 0755 "$SRC_DIR/scripts/record.sh"  /opt/stealeam/record.sh
install -m 0755 "$SRC_DIR/scripts/cleanup.sh" /opt/stealeam/cleanup.sh
install -m 0644 "$SRC_DIR/scripts/conf.sh" /opt/stealeam/conf.sh
install -m 0755 "$SRC_DIR/scripts/convert-legacy.sh" /opt/stealeam/convert-legacy.sh
install -m 0755 "$SRC_DIR/app/recorderd.py"   /opt/stealeam/recorderd.py
install -m 0644 "$SRC_DIR/app/providers.py" /opt/stealeam/providers.py
install -m 0644 "$SRC_DIR/app/url_safety.py" /opt/stealeam/url_safety.py
if [ ! -f /etc/stealeam/stealeam.conf ]; then
  install -m 0640 "$SRC_DIR/config/stealeam.conf.example" /etc/stealeam/stealeam.conf
fi
# 既存設定に WebUI/待機まわりの項目が無ければ追記する（値は上書きしない）
for kv in "WEB_HOST=127.0.0.1" "WEB_PORT=8787" "WEB_USER=admin" "WEB_PASSWORD=" \
          "POLL_INTERVAL_SEC=180" "POLL_FAST_INTERVAL_SEC=30" "POLL_FAST_WINDOW_SEC=1800" \
          "WATCH_DISABLED_FILE=/var/lib/stealeam/watch-disabled.txt" \
          "MAX_CONCURRENT=3" "STATE_DIR=/var/lib/stealeam" \
          "RECORDINGS_LIMIT=60" "THUMB_DIR=/var/lib/stealeam/thumbnails" \
          "FFPROBE=/usr/bin/ffprobe" "AUTO_WATCH_RECORDED=0" "FAVORITES_FILE=/var/lib/stealeam/favorites.txt" \
          "PROGRESS_FILE=/var/lib/stealeam/playback-progress.json" \
          "STOPPED_RECORDINGS_FILE=/var/lib/stealeam/stopped-recordings.json" \
          "STOPPED_BOOTSTRAP_WINDOW_SEC=1200" \
          "LIVE_TAIL_BYTES=12582912" "LIVE_MAX_STREAMS=4" \
          "ALLOW_GENERIC_URLS=0"; do
  key="${kv%%=*}"
  grep -q "^${key}=" /etc/stealeam/stealeam.conf || echo "$kv" >> /etc/stealeam/stealeam.conf
done
# WebUI パスワードが未設定ならランダム生成して書き込む。
# 設定ファイルにはパスワードが入るため権限は 640（root:recorder）。
if grep -q '^WEB_PASSWORD=$' /etc/stealeam/stealeam.conf; then
  GEN_PASS="$(head -c 24 /dev/urandom | base64 | tr -d '/+=' | head -c 20)"
  sed -i "s|^WEB_PASSWORD=$|WEB_PASSWORD=$GEN_PASS|" /etc/stealeam/stealeam.conf
  echo "WebUIパスワードを生成しました（後述の完了メッセージにも表示）"
else
  GEN_PASS=""
fi
chown "root:$REC_USER" /etc/stealeam/stealeam.conf
chmod 640 /etc/stealeam/stealeam.conf
mkdir -p /var/lib/stealeam
chown "$REC_USER:$REC_USER" /var/lib/stealeam
chmod 750 /var/lib/stealeam
# cookies are placed by the operator only if needed.
touch /etc/stealeam/cookies.txt
chown "$REC_USER:$REC_USER" /etc/stealeam/cookies.txt
chmod 600 /etc/stealeam/cookies.txt
# 空のcookiesファイルは yt-dlp が嫌がる場合があるため、実物が無い間は消しておく。
[ -s /etc/stealeam/cookies.txt ] || rm -f /etc/stealeam/cookies.txt

# Code stays root-owned (read-only to the service user); only data and
# state belong to the service user.
chown -R "$REC_USER:$REC_USER" /srv/recordings
chown -R root:root /opt/stealeam

# --- SELinux ----------------------------------------------------------------
# /srv/recordings 配下を var_t に固定する。録画用ディスクを後からマウントした
# 場合や、別FSから持ち込んだファイルはラベルがずれていることがあり、
# systemd の cleanup（init_t）から削除できない原因になる。
# SELinux 自体は無効化しない。
if command -v semanage >/dev/null 2>&1 && [ "$(getenforce 2>/dev/null || echo Disabled)" != "Disabled" ]; then
  semanage fcontext -a -t var_t "/srv/recordings(/.*)?" 2>/dev/null \
    || semanage fcontext -m -t var_t "/srv/recordings(/.*)?"
  restorecon -R /srv/recordings
  # WebUI ポートを SELinux の http_port_t に登録する（bind 拒否防止）
  WEB_PORT_VAL="$(grep '^WEB_PORT=' /etc/stealeam/stealeam.conf | cut -d= -f2)"
  WEB_PORT_VAL="${WEB_PORT_VAL:-8787}"
  semanage port -a -t http_port_t -p tcp "$WEB_PORT_VAL" 2>/dev/null \
    || semanage port -m -t http_port_t -p tcp "$WEB_PORT_VAL" 2>/dev/null \
    || true
fi

# cleanup を毎日実行する systemd timer
install -m 0644 "$SRC_DIR/systemd/stealeam-cleanup.service" /etc/systemd/system/
install -m 0644 "$SRC_DIR/systemd/stealeam-cleanup.timer"   /etc/systemd/system/
install -m 0644 "$SRC_DIR/systemd/stealeam.service"         /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now stealeam-cleanup.timer
systemctl enable stealeam.service
# 旧方式の録画（.ts.mp4 等、中身がMPEG-TSでブラウザ再生できない）を
# faststart MP4 へ変換する。録画中のものは触らない。失敗しても構築は続ける。
# 新 recorderd の起動時自動変換と競合しないよう restart の前に行う。
echo "旧形式の録画ファイルを faststart MP4 へ変換中..."
runuser -u "$REC_USER" -- /opt/stealeam/convert-legacy.sh \
  || echo "警告: 一部の変換に失敗。後で sudo -u $REC_USER /opt/stealeam/convert-legacy.sh を再実行してください"
# 既存設定が非ループバックの平文待ち受けなら、新しい recorderd は起動を
# 拒否する（TLS か WEB_ALLOW_PLAINTEXT=1 の明示が必要）。先に知らせる。
conf_val() {
  { grep "^$1=" /etc/stealeam/stealeam.conf || true; } | tail -1 | cut -d= -f2- | tr -d "\"'"
}
# WEB_HOST は上の追記処理で必ず存在する。空（全インターフェース）も非ループバック扱い。
WEB_HOST_VAL="$(conf_val WEB_HOST)"
case "$WEB_HOST_VAL" in
  127.*|::1|localhost) ;;
  *)
    if [ -z "$(conf_val WEB_TLS_CERT)" ] && [ "$(conf_val WEB_ALLOW_PLAINTEXT)" != "1" ]; then
      echo "警告: WEB_HOST=$WEB_HOST_VAL（ループバック以外）で TLS 未設定のため、" >&2
      echo "      recorderd は起動を拒否する。WEB_TLS_CERT/WEB_TLS_KEY を設定するか、" >&2
      echo "      平文HTTPを承知の上で WEB_ALLOW_PLAINTEXT=1 を設定すること。" >&2
    fi
    ;;
esac
# 再実行時に新しい recorderd.py を読み込ませるため restart する
systemctl restart stealeam.service

echo
echo "構築完了。"
echo "  yt-dlp : $(/opt/stealeam/bin/yt-dlp --version)  (更新: sudo /opt/stealeam/bin/yt-dlp -U)"
echo "  ffmpeg : $(ffmpeg -version | head -1)"
echo "  SELinux: $(getenforce 2>/dev/null || echo unknown)"
echo "  設定   : /etc/stealeam/stealeam.conf を確認してください"
echo "  録画   : sudo -u $REC_USER /opt/stealeam/record.sh <https-stream-url>"
WEB_PORT_VAL="$(grep '^WEB_PORT=' /etc/stealeam/stealeam.conf | cut -d= -f2)"
WEB_USER_VAL="$(grep '^WEB_USER=' /etc/stealeam/stealeam.conf | cut -d= -f2)"
echo "  WebUI  : http://127.0.0.1:${WEB_PORT_VAL:-8787}/  ユーザー=${WEB_USER_VAL:-admin}（既定はループバックのみ）"
if [ -n "${GEN_PASS:-}" ]; then
  echo "           パスワード（今回生成）: $GEN_PASS"
  echo "           ※この表示を控えること。設定ファイルにも保存済み（権限640）"
fi
echo "  WebUIは既定で127.0.0.1のみ。LAN/tailnetから使う場合はWEB_HOSTを変更し、"
echo "  WEB_TLS_CERT/WEB_TLS_KEY で HTTPS にするか（推奨）、平文を承知で"
echo "  WEB_ALLOW_PLAINTEXT=1 を明示すること（どちらも無いと起動を拒否する）。"
echo "  firewalldで送信元を絞り、インターネットへ直接公開しないこと。"
