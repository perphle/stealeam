# stealeam

A self-hosted live-stream recorder with a small WebUI: paste a stream URL
to record it, keep a watchlist of channels to record automatically when
they go live, and browse/play back the recordings (thumbnails, seekable
streaming playback, favorites, resume-where-you-left-off, catch-up
playback of a recording still in progress).

Recording is done by [yt-dlp](https://github.com/yt-dlp/yt-dlp) and
[ffmpeg](https://ffmpeg.org/) (stream-copy remux only, no re-encoding).
The daemon is a single Python file using only the standard library, plus
small shell scripts, managed by systemd.

## ⚠️ Read this first: rights, terms, and your responsibility

- This tool is for recording streams **you have the right to record** —
  your own streams, or streams whose owner has given you permission —
  for private, personal use on your own server.
- Many streaming sites' terms of service prohibit downloading or copying
  their content. Using this tool against a site may violate that site's
  terms and can get your account suspended. **That decision and its
  consequences are entirely yours.** This project does not encourage or
  assist violating any site's terms.
- Recordings may be protected by copyright and related rights. Do not
  redistribute, publish, or re-upload recordings. What private copying
  is permitted varies by country; check your local law.
- The tool does not bypass paywalls, members-only/private rooms, age or
  region restrictions, or DRM. Restricted rooms are detected as
  `restricted` and are not recorded.
- **Do not expose the WebUI directly to the internet.** It uses basic
  authentication and binds `127.0.0.1` by default. A non-loopback bind
  is refused at startup unless you configure TLS (`WEB_TLS_CERT` +
  `WEB_TLS_KEY`) or explicitly accept plain HTTP with
  `WEB_ALLOW_PLAINTEXT=1`. Either way, restrict sources with a firewall.

## Supported sites

Channels are identified as `provider:channel` (for example
`chaturbate:alice`), never by bare name, so the same name on two sites
cannot collide. Recordings are stored under
`BASE_DIR/<provider>__<channel>/`.

| Provider | Manual URL recording | Watchlist auto-record (polling) | Status |
|---|---|---|---|
| Chaturbate | ✅ | ✅ | **Verified** end to end |
| YouTube Live | ✅ | ❌ | **Manual recording verified** 2026-12-24 (see below) |
| Twitch | ⚠️ partially verified | ❌ (needs Twitch API credentials, not managed here) | See below |
| Anything else yt-dlp supports | ⚠️ generic fallback, **off by default** (`ALLOW_GENERIC_URLS=1`) | ❌ | Unverified |

Verification notes (yt-dlp 2026.12.12, 2026-12-24):

- **YouTube Live**: recorded ~40 s of NASA's official ISS live stream
  with the default `FORMAT` and the usual `record.sh` arguments.
  Selected formats were H.264 720p60 + AAC; the faststart MP4 remux
  succeeded (moov before mdat), i.e. browser-playable. Caveat: that
  stream offered only H.264 formats, and the test host had no JS
  runtime (yt-dlp warns some formats may be missing), so streams that
  serve VP9/AV1/Opus remain unverified — a stream-copy remux to MP4
  cannot always make those browser-playable. The default `FORMAT`
  prefers H.264+AAC when available.
- **Twitch**: format listing works (combined H.264+AAC formats only),
  and a ~30 s recording + faststart remux succeeded via yt-dlp's native
  HLS downloader. However, the `record.sh` path (`--hls-use-mpegts`,
  i.e. ffmpeg fetching HLS) did **not** succeed in the test
  environment: Twitch GraphQL/m3u8 responses were repeatedly truncated
  and ffmpeg HLS opens failed, while YouTube worked through the same
  proxy. This is suspected to be specific to that proxied environment,
  but until it is re-verified on a direct-egress host, Twitch manual
  recording is only partially verified. No authentication, bot-check,
  or region errors were seen. Note the default `FORMAT` caps the
  combined-format fallback at 720p; an earlier uncapped fallback
  silently recorded Twitch source quality (1080p).

For unverified sites: yt-dlp may support them, but this project has not
tested them. They are **refused by default** — in the WebUI, in the
daemon, and in `record.sh`. Set `ALLOW_GENERIC_URLS=1` in the config (or
environment) to accept them as generic URLs; you then use them **at
your own risk** — recording, reconnect, and playback may or may not
work. `record.sh --channel-key provider:channel <url>` also checks that
the URL belongs to that provider. Notes:
- Providers without a status source cannot be watchlist-polled; they are
  manual-record only, and auto-reconnect is a bounded retry rather than
  a live check.
- Playlist / channel-collection URLs are rejected on purpose, so one
  paste cannot start a bulk download.

## Features

- WebUI in four tabs — **Recording** (manual record, resume stopped,
  in-progress list with catch-up playback, recently finished),
  **Library** (search / playback / favorites / delete / download),
  **Watchlist**, and **Settings** (read-only view of current settings;
  secrets are never shown — edit the config file and restart to
  change). The tab is in the URL (`?tab=...`) and survives auto-refresh,
  form submissions, and library searches. On narrow screens tables
  switch to a card layout.
- Manual recording by URL or `provider:channel`
- Watchlist with per-channel ON/OFF toggle; auto-record when live
  (verified providers only)
- Fast polling for 30 minutes after a stream ends, to catch immediate
  restarts
- Auto-reconnect when a CDN session dies mid-stream (segments become
  `_p2`, `_p3`, … files)
- Recording list including recordings started from SSH, with stop
  buttons and links to the stream page
- Catch-up playback of a recording still in progress
- Library: start-frame thumbnails, in-page seekable playback, search /
  filter / sort, favorites (exempt from auto-deletion), delete,
  download, resume playback position, disk usage
- "Resume stopped recordings" button after maintenance/updates
- Retention + disk-usage cleanup via systemd timer (with data-loss
  guards; see "Cleanup" below)
- Basic auth + CSRF token; refuses everything if no password is set

## Requirements

- Either AlmaLinux 9 or 10 with systemd (the installer is dnf-based;
  other distros need manual adaptation), or Docker with the Compose
  plugin (see the Docker install below)
- Python 3.9+, ffmpeg, yt-dlp (installed by the script / image build)
- A disk for recordings — a dedicated mount at `/srv/recordings` is
  recommended. Budget roughly 1–2 GB/hour per 720p stream.

## Install

```bash
git clone <this-repo> stealeam
cd stealeam
sudo bash scripts/install.sh
```

The installer:

- installs ffmpeg (EPEL + RPM Fusion free; note this adds third-party
  repositories) and a yt-dlp binary whose version and SHA-256 are
  pinned in the script (same values as the `Dockerfile`) and also
  checked against the release's `SHA2-256SUMS`. To install another
  release pass both `YTDLP_VERSION=<tag>` and `YTDLP_SHA256=<sha256>`
  (or `YTDLP_ALLOW_UNPINNED=1` to accept the release checksums alone).
  Update yt-dlp the same way, not with `yt-dlp -U`. Optionally pin the
  RPM Fusion release RPM with `RPMFUSION_RELEASE_SHA256=<sha256>`;
  otherwise it is trusted on HTTPS alone (the packages installed from
  that repository are then GPG-checked with its key). Downloads use
  HTTPS-only curl into a private temporary directory.
- creates the `stealeam` **system** user (no login shell, home
  `/var/lib/stealeam`; an existing user is kept and only warned about if
  it has a login shell); code in `/opt/stealeam` stays root-owned, only
  recordings/state are writable by the service
- writes `/etc/stealeam/stealeam.conf` (mode 640, directory 750
  `root:stealeam`) and generates a WebUI password if unset, printed
  once at the end
- installs and starts `stealeam.service` and the daily cleanup
  timer, with systemd sandboxing. New recordings, logs and state files
  are created `640`/`750` (`UMask=0027`) and `/srv/recordings` is `750`;
  to read recordings as your own login user, add it to the group:
  `sudo usermod -aG stealeam <you>`

Then open `http://127.0.0.1:8787/` (user `admin`, generated password).
To reach it from your LAN/tailnet, set `WEB_HOST` in the config to that
interface's address and **either**:

- enable HTTPS (recommended): set `WEB_TLS_CERT` and `WEB_TLS_KEY` to a
  PEM certificate (chain) and key readable by the `stealeam` user (e.g.
  `/etc/stealeam/tls/`, key mode 640 `root:stealeam`). TLS 1.2+ only,
  Python's standard `ssl` module; then open `https://<host>:8787/`; or
- accept plain HTTP + basic auth explicitly with `WEB_ALLOW_PLAINTEXT=1`.

Without one of these, the service refuses to start (exit code 78, logged;
systemd does not restart-loop on it). **Upgrading an existing install
that already binds a non-loopback address?** Add one of the two settings
before restarting, or the WebUI will not come up. Then restart the
service and open the port in your firewall **restricted to your LAN
source range**. See the warning above.

Two more startup / request checks to know about when upgrading:

- a weak `WEB_PASSWORD` (under 12 characters, a common value, the user
  name, or very few distinct characters) also makes the service refuse
  to start (exit 78). Replace it with e.g. `openssl rand -base64 24`
  (or set `WEB_ALLOW_WEAK_PASSWORD=1` knowingly);
- if you open the WebUI by a DNS name other than this machine's own
  hostname (a tailnet FQDN such as `myvm.tail1234.ts.net`, or the name
  an HTTPS reverse proxy forwards), add it to `WEB_ALLOWED_HOSTS`;
  otherwise requests get `421`. IP addresses and `localhost` always
  work.

Manual recording from SSH also works:

```bash
sudo -u stealeam /opt/stealeam/record.sh <https-stream-url>
```

## Install with Docker Compose (alternative)

Requires Docker with the Compose plugin. No systemd or AlmaLinux needed.

```bash
git clone <this-repo> stealeam
cd stealeam
cp docker/.env.example .env   # then set WEB_PASSWORD in .env
docker compose up -d --build
```

Then open `http://127.0.0.1:8787/` (user `admin`, password from `.env`).
`WEB_PASSWORD` is required: without it Compose refuses to start
(fail-closed, same as the systemd install). `.env` contains a secret —
never commit or share it (it is gitignored).

> **Do not expose the WebUI directly to the internet.** Inside the
> container it binds `0.0.0.0:8787` (required for Docker port
> publishing), but `compose.yaml` publishes it on the host loopback
> interface only (`127.0.0.1:8787:8787`). Keep it that way. For
> LAN/tailnet access use a firewall-restricted bind or, preferably, an
> HTTPS reverse proxy; the WebUI is plain HTTP with basic auth.

Data lives in two named volumes (`recordings`, `state`), separate from
the container, so `docker compose down` / image rebuilds keep your
recordings, watchlist and favorites (`docker compose down -v` deletes
them). To keep recordings on a dedicated disk, replace the `recordings`
volume in `compose.yaml` with a bind mount and
`sudo chown -R 10001:10001 <host-directory>` first; the container runs
as uid/gid 10001, never root, with a read-only root filesystem.

Configuration precedence: defaults < `docker/config/stealeam.conf`
(optional; copy `config/stealeam.conf.example` there — it is
mounted read-only, and container-internal paths such as `BASE_DIR`,
`STATE_DIR` and `WEB_HOST` are forced by the entrypoint) < non-empty
values in `.env`. Put `WEB_PASSWORD` only in `.env`, never in the config
file. If a site requires login, place a Netscape-format `cookies.txt`
in `docker/cookies/` (read-only mount; optional — the service starts
without it) and restart the container after replacing it. Treat it like
a password.

A separate `cleanup` service runs retention/disk-usage cleanup once at
startup and then daily (`CLEANUP_INTERVAL_SEC` in `.env`; `0` disables
it). Favorites are never deleted. Note the first run happens at first
`up`, so retention applies immediately to anything already in the
recordings volume. The cleanup container has its own PID namespace, so
it cannot see which files the recorder container holds open (e.g. during
playback). In-progress recordings are still protected: cleanup detects
the recording session through the `flock` on the channel's
`.record.lock` (file locks are visible across containers sharing the
volume), plus the `CLEANUP_RECENT_MIN` "recently modified" rule. On
Docker's default named volume, `df` reports the filesystem holding
Docker's data (often the root filesystem); if that is full for reasons
other than recordings, cleanup refuses to delete (see "Cleanup").

TLS is not wired up inside the container: the entrypoint sets
`WEB_ALLOW_PLAINTEXT=1` because the port is published on host loopback
only. If you change the port mapping to a non-loopback address, put an
HTTPS reverse proxy in front instead.

Manual recording also works:
`docker compose exec recorder /opt/stealeam/record.sh <https-stream-url>`

### Updating (Docker)

Updates are image rebuilds; never run `yt-dlp -U` inside the container
(read-only root filesystem, non-root, and changes would be lost on
recreate anyway).

- **yt-dlp**: edit `YTDLP_VERSION` and the two pinned SHA-256 hashes in
  the `Dockerfile` (take the hashes from the new release's
  `SHA2-256SUMS`), then `docker compose up -d --build`. The build fails
  if the downloaded binary does not match both the pinned hash and the
  release checksums.
- **ffmpeg / base image**: the base is pinned by tag+digest, so
  `--pull` alone does not move it. Rebuild with
  `docker compose build --no-cache` to refresh Debian packages
  (including ffmpeg) within the pinned release, or bump the base tag
  and digest in the `Dockerfile` for a newer base, then
  `docker compose up -d`.

## Configuration

See `config/stealeam.conf.example` — every option is documented
there. The config file is parsed as plain `KEY=VALUE` data and is never
executed as shell code.

Notable options: `BASE_DIR`, `FORMAT`, `DEFAULT_PROVIDER` (provider
assumed for bare channel names; empty rejects them),
`ALLOW_GENERIC_URLS` (default `0`), `WEB_HOST`, `WEB_TLS_CERT` /
`WEB_TLS_KEY`, `WEB_ALLOW_PLAINTEXT`, `WEB_MAX_CONNECTIONS`,
`WEB_ALLOWED_HOSTS`, `WEB_AUTH_MAX_FAILURES` / `WEB_AUTH_LOCKOUT_SEC`,
`MAX_CONCURRENT`, `RETENTION_DAYS`, `MAX_DISK_PCT`,
`CLEANUP_MAX_DELETE`, `CLEANUP_RECENT_MIN`, polling intervals.

### Cleanup

`cleanup.sh` (daily systemd timer / Docker `cleanup` service):

1. **Retention**: deletes recordings older than `RETENTION_DAYS`.
2. **Disk usage**: while the filesystem holding `BASE_DIR` is above
   `MAX_DISK_PCT`, deletes the oldest recordings first.

Never deleted, in either step: favorites, files currently open by any
process of the service user (being recorded or played back), and files
of a recording session still in progress (the channel's `.record.lock`
is open or `flock`ed). If cleanup cannot determine this (the process /
lock scan fails, or `FAVORITES_FILE` exists but is unreadable), it
deletes nothing and exits non-zero. The disk-usage step additionally:

- only considers files on the **same filesystem** as `BASE_DIR`
  (other mounts below it are skipped; deleting them would not help);
- skips files modified within `CLEANUP_RECENT_MIN` minutes (default 15);
- **refuses to delete anything** if even deleting every eligible
  recording could not bring usage below `MAX_DISK_PCT` — then the disk is
  being filled by something else (typically `BASE_DIR` on the root
  filesystem). Put recordings on a dedicated filesystem;
- deletes at most `CLEANUP_MAX_DELETE` files per run (default 50; `0`
  disables disk-usage deletion, retention still runs);
- stops if usage has not decreased after 3 deletions in a row.

If a site requires authentication, you may place a Netscape-format
`cookies.txt` (mode 600) at `/etc/stealeam/cookies.txt` yourself.
Treat it like a password; it is never needed for public streams.

## Security

- WebUI: basic auth (fail-closed without a password) + CSRF token,
  loopback bind by default. A non-loopback bind requires TLS
  (`WEB_TLS_CERT`/`WEB_TLS_KEY`) or an explicit `WEB_ALLOW_PLAINTEXT=1`,
  otherwise the daemon refuses to start. Request headers must arrive
  within `WEB_HEADER_TIMEOUT_SEC` (default 30 s; authenticated playback
  streams are not cut by it), simultaneous connections are capped by
  `WEB_MAX_CONNECTIONS` (default 32), and the systemd unit sets
  `TasksMax=256`.
- DNS rebinding: requests whose `Host` is a DNS name not in
  `WEB_ALLOWED_HOSTS` (or this machine's own hostname/FQDN) are refused
  with 421 before authentication, so a hostile web page that points its
  own name at the recorder cannot reach it — not even to guess the
  password from your browser. IP-literal hosts and `localhost` are
  always accepted.
- Password guessing: after `WEB_AUTH_MAX_FAILURES` (default 10) wrong
  passwords from one client (IPv4 address / IPv6 /64) within
  `WEB_AUTH_LOCKOUT_SEC` (default 300 s), that client gets 429 for the
  same period without the password being checked. Behind a reverse
  proxy all clients share the proxy's address, so a lockout affects
  everyone there. Weak passwords are refused at startup (see Install).
- Response headers: the page has a nonce-based Content-Security-Policy
  (no inline event handlers; only that response's scripts run),
  `frame-ancestors 'none'` / `X-Frame-Options: DENY`,
  `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`,
  `Cross-Origin-Resource-Policy` / `-Opener-Policy: same-origin`, and
  `Cache-Control: no-store` on everything except media. HSTS is not sent
  (self-signed LAN certificates and later switching TLS off would lock
  browsers out); add it in your HTTPS reverse proxy if you use one.
- ffmpeg/ffprobe runs on recordings (thumbnails, durations, remux,
  legacy conversion, catch-up playback) are restricted with
  `-protocol_whitelist file` (or `pipe`), so a recorded file whose
  content probes as a playlist cannot make ffmpeg fetch URLs. yt-dlp's
  own download-time ffmpeg runs need the network and are not restricted.
- The WebUI password is removed from the daemon's `os.environ` right
  after it is read and is never passed to `record.sh`, yt-dlp or ffmpeg;
  `record.sh`, `cleanup.sh` and the Docker entrypoint's non-recorder
  modes also drop it (e.g. for `docker compose exec recorder
  /opt/stealeam/record.sh`). Note that `/proc/<pid>/environ` of the
  daemon itself still shows its initial environment to same-user
  processes, so in Docker keep treating the recorder container's user as
  trusted.
- Request receipt (request line, headers, POST body, TLS handshake) has a
  total deadline of `WEB_HEADER_TIMEOUT_SEC`, so a client trickling bytes
  cannot hold a connection slot. Response bodies are not subject to it;
  a playback stream whose client stops reading for more than 10 minutes
  is closed (the browser re-requests on resume).
- Unsupported-site (generic) URLs are refused unless
  `ALLOW_GENERIC_URLS=1`.
- Recording processes are only discovered (listed, counted, stoppable)
  if they run as the daemon's own user.
- Shell scripts run Python in isolated mode (`python3 -I`), so
  `PYTHON*` environment variables, user site-packages and the current
  directory cannot inject code.
- URL boundary: user-supplied URLs must be https, carry no credentials,
  use port 443, not be playlists, and resolve only to public unicast
  addresses (private/loopback/link-local/reserved/multicast are
  rejected, as are IPv6 forms that embed such an IPv4 address —
  IPv4-mapped, IPv4-compatible, NAT64, 6to4 — Teredo, local names such
  as `*.localhost`/`*.local`/`*.internal`/`*.home.arpa`, and
  non-canonical IPv4 literals like `2130706433` or `127.1`). This
  is the SSRF boundary between the WebUI and your LAN.
  Known limitations: DNS is resolved again by yt-dlp (rebinding TOCTOU
  is possible in principle), and redirects issued by the target site are
  followed by yt-dlp. Run the recorder where it cannot reach sensitive
  LAN services, and consider egress firewalling.
- Config is data, not code; shell scripts load it through an allowlisted
  parser (`scripts/conf.sh`).
- Deletion/conversion refuse dangerous `BASE_DIR` values, skip files
  being recorded, and never delete favorites (see "Cleanup" for the
  disk-usage guards).
- The systemd units run as a dedicated user with sandboxing
  (`ProtectSystem=strict`, `NoNewPrivileges`, `PrivateDevices`,
  `ProtectKernel*`, `RestrictNamespaces`, `RestrictAddressFamilies`,
  `SystemCallFilter=@system-service`, `UMask=0027`, …; the cleanup unit
  additionally has no network and `MemoryDenyWriteExecute`). Check a
  unit's exposure with `systemd-analyze security stealeam.service`.

Found a vulnerability? Please report it privately to the maintainer
instead of opening a public issue with exploit details.

## Development

```bash
python3 -m unittest discover -s tests -v
```

Tests never contact real streaming sites (status checks are stubbed).

Layout:

```
app/recorderd.py    WebUI + watchlist daemon (stdlib only)
app/providers.py    provider abstraction (identity, URL parsing, status)
app/url_safety.py   URL safety boundary (SSRF guard)
scripts/record.sh   record one stream (yt-dlp + remux + reconnect)
scripts/cleanup.sh  retention / disk-usage cleanup
scripts/convert-legacy.sh  remux legacy files to faststart MP4
scripts/conf.sh     non-executing config loader for shell scripts
scripts/install.sh  AlmaLinux installer
systemd/            service + cleanup timer
Dockerfile          container image (Debian slim, pinned yt-dlp)
compose.yaml        recorder + cleanup services, loopback-only publish
docker/             entrypoint, healthcheck, .env example, config/cookies mounts
config/             example configuration
docs/ui-design.md   WebUI design tokens and anti-patterns
tests/              unit tests
```

The WebUI is an operations screen, not a landing page: warm dark
palette, amber primary actions, a red REC lamp, dense tables, and no
web fonts or icon libraries. See `docs/ui-design.md` before restyling.

## License

MIT — see [LICENSE](LICENSE). yt-dlp and ffmpeg are separate projects
under their own licenses; they are downloaded/installed, not bundled.
