# stealeam container image.
#
# Base: Debian trixie slim, pinned by dated tag + digest.
#   - ffmpeg/ffprobe are in Debian main, so no third-party repositories
#     (EPEL + RPM Fusion, as the AlmaLinux installer needs) are added.
#   - slim keeps the image much smaller than a full AlmaLinux + dnf stack;
#     ffmpeg's libraries dominate the size either way.
#   - The digest pin means `docker compose build --pull` does NOT silently
#     move the base.  To update the base/ffmpeg, bump the tag+digest below
#     (or rebuild with --no-cache to refresh apt packages within trixie)
#     and rebuild.  See README "Docker" section.
#
# yt-dlp: official standalone binary, version-pinned and SHA-256 verified
# against a hash pinned here (and cross-checked against the release's
# SHA2-256SUMS, the same method as scripts/install.sh).  To update yt-dlp,
# bump YTDLP_VERSION and both hashes from the new release's SHA2-256SUMS,
# then rebuild the image.  Never run `yt-dlp -U` inside the container:
# the root filesystem is read-only, the process is non-root, and any
# in-container change would be lost on recreate anyway.
#
# The WebUI inside the container binds 0.0.0.0:8787 (see entrypoint).
# That is required for Docker port publishing to reach it, and it is safe
# only because compose.yaml publishes it on the host loopback interface
# only (127.0.0.1:8787:8787).  Do not publish it on 0.0.0.0 or expose it
# directly to the internet: it is plain HTTP with basic authentication.

# --- yt-dlp fetch + verify (build stage only; curl stays out of runtime) ---
FROM debian:trixie-20261218-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 AS ytdlp

ARG TARGETARCH
ARG YTDLP_VERSION=2026.12.12
ARG YTDLP_SHA256_AMD64=57fb976d662123be366065e364f0f4a8924007c2988c7b1ca3b309201333cc7a
ARG YTDLP_SHA256_ARM64=13bfe554bc33a4c476a57f95484ddc3003a67d57381002ce2193005b84cbb81a

RUN set -eu; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl; \
    rm -rf /var/lib/apt/lists/*; \
    case "$TARGETARCH" in \
      amd64) asset=yt-dlp_linux;         pinned="$YTDLP_SHA256_AMD64" ;; \
      arm64) asset=yt-dlp_linux_aarch64; pinned="$YTDLP_SHA256_ARM64" ;; \
      *) echo "error: unsupported architecture: $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    base="https://github.com/yt-dlp/yt-dlp/releases/download/${YTDLP_VERSION}"; \
    curl -fL --retry 3 -o /tmp/yt-dlp "$base/$asset"; \
    curl -fL --retry 3 -o /tmp/SHA2-256SUMS "$base/SHA2-256SUMS"; \
    expected="$(awk -v a="$asset" '$2 == a {print $1}' /tmp/SHA2-256SUMS)"; \
    actual="$(sha256sum /tmp/yt-dlp | awk '{print $1}')"; \
    if [ -z "$expected" ] || [ "$expected" != "$actual" ]; then \
      echo "error: yt-dlp checksum mismatch vs release SHA2-256SUMS" >&2; exit 1; \
    fi; \
    if [ "$pinned" != "$actual" ]; then \
      echo "error: yt-dlp checksum mismatch vs hash pinned in Dockerfile" >&2; \
      echo "       (update YTDLP_VERSION and the pinned hashes together)" >&2; \
      exit 1; \
    fi; \
    chmod 0755 /tmp/yt-dlp; \
    /tmp/yt-dlp --version

# --- runtime -----------------------------------------------------------------
FROM debian:trixie-20261218-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979

LABEL org.opencontainers.image.title="stealeam" \
      org.opencontainers.image.description="Self-hosted live-stream recorder with WebUI (yt-dlp + ffmpeg)" \
      org.opencontainers.image.licenses="MIT"

# python3: recorderd (stdlib only).  ffmpeg: remux/thumbnails/ffprobe.
# ca-certificates: TLS to streaming sites.  tzdata: TZ handling for
# recording timestamps.  bash/coreutils/findutils/util-linux (flock) are
# already in the slim base and are what record.sh/cleanup.sh use.
RUN set -eu; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
      ca-certificates ffmpeg python3 tzdata; \
    rm -rf /var/lib/apt/lists/*; \
    groupadd --gid 10001 stealeam; \
    useradd --uid 10001 --gid 10001 --no-create-home \
      --shell /usr/sbin/nologin stealeam; \
    mkdir -p /opt/stealeam/bin /srv/recordings/logs \
      /var/lib/stealeam/thumbnails; \
    chown -R 10001:10001 /srv/recordings /var/lib/stealeam; \
    chmod 0750 /srv/recordings /var/lib/stealeam

# Code layout mirrors scripts/install.sh: flat /opt/stealeam,
# root-owned and read-only to the service user.
COPY app/recorderd.py app/providers.py app/url_safety.py /opt/stealeam/
COPY scripts/record.sh scripts/cleanup.sh scripts/convert-legacy.sh \
     scripts/conf.sh /opt/stealeam/
COPY docker/entrypoint.sh docker/healthcheck.py /opt/stealeam/
COPY --from=ytdlp /tmp/yt-dlp /opt/stealeam/bin/yt-dlp
RUN chmod 0755 /opt/stealeam/record.sh /opt/stealeam/cleanup.sh \
      /opt/stealeam/convert-legacy.sh /opt/stealeam/entrypoint.sh \
      /opt/stealeam/bin/yt-dlp \
 && chmod 0644 /opt/stealeam/recorderd.py /opt/stealeam/providers.py \
      /opt/stealeam/url_safety.py /opt/stealeam/conf.sh \
      /opt/stealeam/healthcheck.py

ENV RECORDER_CONF=/run/stealeam/stealeam.conf \
    BASE_DIR=/srv/recordings \
    STATE_DIR=/var/lib/stealeam \
    WEB_HOST=0.0.0.0 \
    WEB_PORT=8787 \
    HOME=/tmp/home \
    XDG_CACHE_HOME=/tmp/cache \
    TMPDIR=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Metadata only; compose.yaml decides what is actually published
# (host loopback only by default).
EXPOSE 8787

USER 10001:10001
WORKDIR /opt/stealeam
ENTRYPOINT ["/opt/stealeam/entrypoint.sh"]
CMD ["recorder"]
