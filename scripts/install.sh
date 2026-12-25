#!/usr/bin/env bash
# 録画VM構築スクリプト。新しいAlmaLinux 9/10 VM上で root として実行する。
#   sudo bash scripts/install.sh
# 前提: サービスユーザー（既定 stealeam）が無ければログイン不可の
#       システムユーザーとして作る。/srv/recordings が録画用ディスクに
#       マウント済み（または通常ディレクトリでも可）。
#       SELinux は有効（enforcing）のまま使う前提。
#
# 供給元の検証:
#   - yt-dlp は既定でバージョンと SHA-256 をこのスクリプト内に固定
#     （Dockerfile と同じ値）し、リリースの SHA2-256SUMS とも照合する。
#     別バージョンを入れるときは YTDLP_VERSION と YTDLP_SHA256 を両方指定する
#     （ハッシュ無しで最新を入れるには YTDLP_ALLOW_UNPINNED=1 の明示が要る）。
#   - RPM Fusion のリリース RPM は RPMFUSION_RELEASE_SHA256 を指定すると
#     照合してから入れる（未指定時は HTTPS のみが信頼の根拠になる旨を警告）。
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"
REC_USER="${REC_USER:-stealeam}"

if [ "$(id -u)" -ne 0 ]; then
  echo "rootで実行してください: sudo bash scripts/install.sh" >&2
  exit 1
fi
case "$REC_USER" in
  ""|root|*[!a-z0-9_-]*|[!a-z_]*)
    echo "error: REC_USER は小文字英数字・_・- のみ（root 不可）: '$REC_USER'" >&2
    exit 1 ;;
esac
umask 022

# 一時ファイルは予測できない名前の専用ディレクトリに置く
# （固定名の /tmp/... は他ユーザーのシンボリックリンクで root 書き込みを
#   乗っ取られ得る）。終了時に必ず消す。
WORK_DIR="$(mktemp -d /tmp/stealeam-install.XXXXXXXX)"
trap 'rm -rf -- "$WORK_DIR"' EXIT
# HTTPS 以外へのリダイレクトを拒否し、TLS 1.2 以上に限る
CURL=(curl -fsSL --proto '=https' --proto-redir '=https' --tlsv1.2 --retry 3)

NOLOGIN=/usr/sbin/nologin
[ -x "$NOLOGIN" ] || NOLOGIN=/sbin/nologin
if ! id "$REC_USER" >/dev/null 2>&1; then
  # システムユーザー・ログインシェル無し・ホームは状態ディレクトリ
  # （SSH からの手動録画は sudo -u "$REC_USER" で行う。シェルは不要）
  useradd --system --user-group --home-dir /var/lib/stealeam \
    --no-create-home --shell "$NOLOGIN" "$REC_USER"
else
  REC_SHELL="$(getent passwd "$REC_USER" | cut -d: -f7)"
  case "$REC_SHELL" in
    */nologin|*/false) ;;
    *)
      echo "警告: 既存ユーザー $REC_USER のログインシェルが $REC_SHELL。" >&2
      echo "      サービス専用なら: sudo usermod -s $NOLOGIN $REC_USER" >&2
      ;;
  esac
fi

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
# RPM Fusion のリリース RPM（リポジトリ定義と署名鍵）。以後の ffmpeg 等は
# この鍵による署名検証（gpgcheck=1）付きで入る。リリース RPM 自体は
# 署名鍵より先に来るので、固定ハッシュを渡せばそれで照合する。
if ! rpm -q rpmfusion-free-release >/dev/null 2>&1; then
  RPMFUSION_RPM="$WORK_DIR/rpmfusion-free-release.noarch.rpm"
  "${CURL[@]}" -o "$RPMFUSION_RPM" \
    "https://mirrors.rpmfusion.org/free/el/rpmfusion-free-release-$(rpm -E %rhel).noarch.rpm"
  if [ -n "${RPMFUSION_RELEASE_SHA256:-}" ]; then
    if ! echo "${RPMFUSION_RELEASE_SHA256}  $RPMFUSION_RPM" | sha256sum -c --status -; then
      echo "error: RPM Fusion release RPM の SHA-256 が一致しない。中止する" >&2
      exit 1
    fi
  else
    echo "注意: RPM Fusion のリリース RPM はハッシュ未固定（HTTPS のみで取得）。" >&2
    echo "      固定するには RPMFUSION_RELEASE_SHA256=<sha256> を指定して再実行する。" >&2
  fi
  dnf -y install "$RPMFUSION_RPM"
fi
# util-linux: flock / policycoreutils-python-utils: semanage（SELinuxラベル設定）
# curl は curl-minimal が標準で入っているため追加しない（競合回避）。
# python3: recorderd（WebUI/待機デーモン、標準ライブラリのみ）
dnf -y install ffmpeg util-linux ca-certificates policycoreutils-python-utils python3

# --- yt-dlp（公式スタンドアロンバイナリ） ----------------------------------
# AlmaLinux 9 の標準Pythonは3.9で新しい yt-dlp の要求を満たさない場合があるため、
# Pythonに依存しない公式バイナリを使う。更新はこのスクリプトを
# YTDLP_VERSION と YTDLP_SHA256 を指定して再実行する（yt-dlp -U は
# ここで固定したハッシュの外へ出るので使わない）。
mkdir -p /opt/stealeam/bin /etc/stealeam /srv/recordings/logs
# 既定の固定値。Dockerfile の YTDLP_VERSION / YTDLP_SHA256_* と揃えて更新する。
YTDLP_PINNED_VERSION=2026.12.12
YTDLP_PINNED_SHA256_X86_64=57fb976d662123be366065e364f0f4a8924007c2988c7b1ca3b309201333cc7a
YTDLP_PINNED_SHA256_AARCH64=13bfe554bc33a4c476a57f95484ddc3003a67d57381002ce2193005b84cbb81a
case "$(uname -m)" in
  x86_64)  YTDLP_ASSET=yt-dlp_linux;         YTDLP_PIN_FOR_ARCH="$YTDLP_PINNED_SHA256_X86_64" ;;
  aarch64) YTDLP_ASSET=yt-dlp_linux_aarch64; YTDLP_PIN_FOR_ARCH="$YTDLP_PINNED_SHA256_AARCH64" ;;
  *) echo "error: unsupported architecture for yt-dlp: $(uname -m)" >&2; exit 1 ;;
esac
YTDLP_VERSION="${YTDLP_VERSION:-$YTDLP_PINNED_VERSION}"
if [ -n "${YTDLP_SHA256:-}" ]; then
  YTDLP_PIN="$YTDLP_SHA256"
elif [ "$YTDLP_VERSION" = "$YTDLP_PINNED_VERSION" ]; then
  YTDLP_PIN="$YTDLP_PIN_FOR_ARCH"
elif [ "${YTDLP_ALLOW_UNPINNED:-0}" = "1" ]; then
  YTDLP_PIN=""
  echo "注意: yt-dlp $YTDLP_VERSION をハッシュ固定なしで入れる（YTDLP_ALLOW_UNPINNED=1）。" >&2
  echo "      リリースの SHA2-256SUMS（同じ配布元）との照合だけになる。" >&2
else
  echo "error: YTDLP_VERSION=$YTDLP_VERSION にはハッシュの固定が要る。" >&2
  echo "       リリースの SHA2-256SUMS から $YTDLP_ASSET の値を確認して" >&2
  echo "       YTDLP_SHA256=<sha256> を指定する（承知の上で省くなら YTDLP_ALLOW_UNPINNED=1）。" >&2
  exit 1
fi
if [ "$YTDLP_VERSION" = "latest" ]; then
  YTDLP_BASE="https://github.com/yt-dlp/yt-dlp/releases/latest/download"
else
  YTDLP_BASE="https://github.com/yt-dlp/yt-dlp/releases/download/$YTDLP_VERSION"
fi
"${CURL[@]}" -o "$WORK_DIR/yt-dlp" "$YTDLP_BASE/$YTDLP_ASSET"
"${CURL[@]}" -o "$WORK_DIR/SHA2-256SUMS" "$YTDLP_BASE/SHA2-256SUMS"
EXPECTED="$(awk -v a="$YTDLP_ASSET" '$2 == a {print $1}' "$WORK_DIR/SHA2-256SUMS")"
ACTUAL="$(sha256sum "$WORK_DIR/yt-dlp" | awk '{print $1}')"
if [ -z "$EXPECTED" ] || [ "$EXPECTED" != "$ACTUAL" ]; then
  echo "error: yt-dlp checksum mismatch vs release SHA2-256SUMS; refusing to install" >&2
  exit 1
fi
if [ -n "$YTDLP_PIN" ] && [ "$YTDLP_PIN" != "$ACTUAL" ]; then
  echo "error: yt-dlp checksum mismatch vs pinned hash; refusing to install" >&2
  echo "       (update YTDLP_VERSION and YTDLP_SHA256 together)" >&2
  exit 1
fi
# 検証済みのものだけを最終位置へ置く（途中で失敗しても未検証品が残らない）
install -o root -g root -m 0755 "$WORK_DIR/yt-dlp" /opt/stealeam/bin/yt-dlp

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
          "ALLOW_GENERIC_URLS=0" "WEB_ALLOWED_HOSTS=" \
          "WEB_AUTH_MAX_FAILURES=10" "WEB_AUTH_LOCKOUT_SEC=300"; do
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
# 設定ディレクトリ（パスワード・cookies・TLS 鍵が入る）は他ユーザーから見せない
chown "root:$REC_USER" /etc/stealeam
chmod 750 /etc/stealeam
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
# 録画は他ユーザーから読めないようにする（既存ファイルの権限は変えない。
# 新規分はユニットの UMask=0027 で 640/750 になる）。SSH のログイン
# ユーザーで見たい場合は: sudo usermod -aG $REC_USER <user>
chmod 750 /srv/recordings
chown -R root:root /opt/stealeam
chmod 755 /opt/stealeam /opt/stealeam/bin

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
# ユニットの User=/Group= は REC_USER に合わせる（既定 stealeam ならそのまま）
for unit in stealeam-cleanup.service stealeam.service; do
  sed -e "s/^User=stealeam\$/User=$REC_USER/" \
      -e "s/^Group=stealeam\$/Group=$REC_USER/" \
      "$SRC_DIR/systemd/$unit" > "$WORK_DIR/$unit"
  install -m 0644 "$WORK_DIR/$unit" /etc/systemd/system/
done
install -m 0644 "$SRC_DIR/systemd/stealeam-cleanup.timer"   /etc/systemd/system/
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
# 弱い WEB_PASSWORD（12文字未満など）も起動を拒否する。先に知らせる
# （詳細な判定は recorderd.py の password_weakness）。
WEB_PASSWORD_VAL="$(conf_val WEB_PASSWORD)"
if [ -n "$WEB_PASSWORD_VAL" ] && [ "${#WEB_PASSWORD_VAL}" -lt 12 ] \
   && [ "$(conf_val WEB_ALLOW_WEAK_PASSWORD)" != "1" ]; then
  echo "警告: WEB_PASSWORD が12文字未満のため recorderd は起動を拒否する。" >&2
  echo "      長いランダム値（例: openssl rand -base64 24）に変更すること。" >&2
fi
unset WEB_PASSWORD_VAL
# 再実行時に新しい recorderd.py を読み込ませるため restart する
systemctl restart stealeam.service

echo
echo "構築完了。"
echo "  yt-dlp : $(/opt/stealeam/bin/yt-dlp --version)  (更新: YTDLP_VERSION と YTDLP_SHA256 を指定してこのスクリプトを再実行)"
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
