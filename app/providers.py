#!/usr/bin/env python3
"""Provider abstraction for stealeam.

A channel is always identified by ``provider_id + channel_id`` (written as
``provider:channel``), never by a bare display name.  The same name on two
sites therefore cannot collide, and a display-name change does not have to
change the stored identity.

Only the Chaturbate provider has been verified end to end (manual +
watchlist) by the project.  YouTube Live manual recording was verified
on 2026-12-24 (NASA ISS stream, H.264+AAC, faststart MP4 remux);
Twitch manual recording is only partially verified (see README).  Any
other https URL falls through to the generic provider, unverified and
used at the operator's own risk.  The generic fallback is disabled by
default (ALLOW_GENERIC_URLS=0): callers must pass allow_generic=True,
which they only do when the operator explicitly set ALLOW_GENERIC_URLS=1.
Status polling is only implemented where a provider exposes a documented
or publicly reachable status endpoint we have verified; other providers
report ``unknown`` and are manual-record only.
"""
import hashlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request

# Common live-status vocabulary.  Provider-specific states (for example
# Chaturbate's public/private) are mapped onto these and never leak out.
STATUS_LIVE = "live"
STATUS_OFFLINE = "offline"
STATUS_RESTRICTED = "restricted"   # private / members-only / paid room
STATUS_NOT_FOUND = "not_found"
STATUS_UNKNOWN = "unknown"

CHANNEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
PROVIDER_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
USER_AGENT = "stealeam/0.1 (+self-hosted)"


class Channel:
    """One channel on one provider."""

    __slots__ = ("provider_id", "channel_id", "display_name", "canonical_url")

    def __init__(self, provider_id, channel_id, display_name=None,
                 canonical_url=None):
        if not PROVIDER_ID_RE.match(provider_id or ""):
            raise ValueError("invalid provider id: %r" % (provider_id,))
        if not CHANNEL_ID_RE.match(channel_id or "") or ".." in channel_id:
            raise ValueError("invalid channel id: %r" % (channel_id,))
        self.provider_id = provider_id
        self.channel_id = channel_id
        self.display_name = display_name or channel_id
        self.canonical_url = canonical_url

    @property
    def key(self):
        """Stable identity used in state files: ``provider:channel``."""
        return "%s:%s" % (self.provider_id, self.channel_id)

    @property
    def storage_dir(self):
        """Directory name under BASE_DIR.  Filesystem-safe, no separators."""
        return "%s__%s" % (self.provider_id, self.channel_id)

    @property
    def label(self):
        return "%s/%s" % (self.provider_id, self.display_name)

    def __eq__(self, other):
        return isinstance(other, Channel) and self.key == other.key

    def __hash__(self):
        return hash(self.key)

    def __repr__(self):
        return "Channel(%r)" % (self.key,)


def channel_from_key(key):
    """Parse a stored ``provider:channel`` key back into a Channel."""
    if not isinstance(key, str) or ":" not in key:
        return None
    provider_id, _, channel_id = key.partition(":")
    try:
        channel = Channel(provider_id, channel_id)
    except ValueError:
        return None
    provider = PROVIDERS.get(provider_id)
    if provider is not None:
        channel.canonical_url = provider.canonical_url(channel_id)
    return channel


def channel_from_storage_dir(name):
    """Inverse of Channel.storage_dir, or None for unrelated directories."""
    if not isinstance(name, str) or "__" not in name:
        return None
    provider_id, _, channel_id = name.partition("__")
    return channel_from_key("%s:%s" % (provider_id, channel_id))


class Provider:
    id = "generic"
    display_name = "Generic (yt-dlp)"
    verified = False          # end-to-end verified by the project
    supports_polling = False  # watchlist auto-record needs a status source
    # yt-dlp format selector, capped at 720p.  Prefer H.264+AAC
    # (browser-playable after a stream-copy MP4 remux), then any
    # separated video+audio, then a combined format also capped at
    # 720p.  The capped combined fallback matters: sites offering only
    # combined formats (e.g. Twitch) would otherwise fall through to an
    # uncapped "best" and record source quality (verified 2026-12-24).
    format_selector = "bestvideo[height<=720][vcodec^=avc1]+bestaudio[acodec^=mp4a]/bestvideo[height<=720]+bestaudio/best[height<=720]/best"

    def parse_url(self, url):
        return None

    def canonical_url(self, channel_id):
        return None

    def check_status(self, channel):
        """Return (status, error).  Default: no status source."""
        return STATUS_UNKNOWN, None


class ChaturbateProvider(Provider):
    id = "chaturbate"
    display_name = "Chaturbate"
    verified = True
    supports_polling = True

    _URL_RE = re.compile(
        r"^https://(?:www\.)?chaturbate\.com/([A-Za-z0-9_-]+)/?(?:[?#].*)?$")
    _STATUS_MAP = {
        "public": STATUS_LIVE,
        "private": STATUS_RESTRICTED,
        "hidden": STATUS_RESTRICTED,
        "offline": STATUS_OFFLINE,
        "away": STATUS_OFFLINE,
    }

    def parse_url(self, url):
        m = self._URL_RE.match(url or "")
        if not m:
            return None
        name = m.group(1)
        return Channel(self.id, name, name, self.canonical_url(name))

    def canonical_url(self, channel_id):
        return "https://chaturbate.com/%s/" % urllib.parse.quote(channel_id)

    def check_status(self, channel):
        url = ("https://chaturbate.com/api/chatvideocontext/%s/"
               % urllib.parse.quote(channel.channel_id))
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read(65536).decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return STATUS_NOT_FOUND, None
            return None, "HTTP %d" % e.code
        except Exception as e:  # network / JSON / timeout
            return None, str(e)
        raw = data.get("room_status") if isinstance(data, dict) else None
        if not isinstance(raw, str):
            return None, "room_status missing"
        return self._STATUS_MAP.get(raw, STATUS_UNKNOWN), None


class TwitchProvider(Provider):
    """Manual recording partially verified (2026-12-24): format listing
    and a native yt-dlp HLS recording + remux worked, but the record.sh
    --hls-use-mpegts path did not succeed in the test environment
    (proxy-related failures suspected; re-verify on a direct-egress
    host).  Status polling would need Twitch API credentials, which
    this project does not manage."""
    id = "twitch"
    display_name = "Twitch"
    verified = False
    supports_polling = False

    _URL_RE = re.compile(
        r"^https://(?:www\.)?twitch\.tv/([A-Za-z0-9_]{1,64})/?(?:[?#].*)?$")
    _RESERVED = {"videos", "directory", "settings", "subscriptions", "wallet"}

    def parse_url(self, url):
        m = self._URL_RE.match(url or "")
        if not m or m.group(1).lower() in self._RESERVED:
            return None
        name = m.group(1).lower()
        return Channel(self.id, name, name, self.canonical_url(name))

    def canonical_url(self, channel_id):
        return "https://www.twitch.tv/%s" % urllib.parse.quote(channel_id)


class YouTubeProvider(Provider):
    """Manual recording verified 2026-12-24 (NASA ISS live stream:
    H.264+AAC, record.sh arguments, faststart MP4 remux).  No watchlist
    polling.  A live URL identifies a video, a handle URL identifies a
    channel; both are kept as distinct channel ids.  Note some YouTube
    streams may serve VP9/AV1/Opus, which a plain MP4 remux cannot
    always make browser-playable; that case is unverified."""
    id = "youtube"
    display_name = "YouTube Live"
    verified = False
    supports_polling = False

    def parse_url(self, url):
        try:
            parts = urllib.parse.urlsplit(url or "")
        except ValueError:
            return None
        if parts.scheme != "https":
            return None
        host = (parts.hostname or "").lower()
        if host not in ("youtube.com", "www.youtube.com", "m.youtube.com",
                        "youtu.be"):
            return None
        path = parts.path or ""
        video_id = None
        if host == "youtu.be":
            video_id = path.strip("/").split("/")[0]
        elif path in ("/watch", "/live"):
            video_id = urllib.parse.parse_qs(parts.query).get("v", [None])[0]
        elif path.startswith("/live/"):
            video_id = path[len("/live/"):].split("/")[0]
        if video_id and re.match(r"^[A-Za-z0-9_-]{6,32}$", video_id):
            return Channel(self.id, "video-" + video_id, video_id,
                           "https://www.youtube.com/watch?v=%s" % video_id)
        m = re.match(r"^/@([A-Za-z0-9_.-]{1,64})(?:/live)?/?$", path)
        if m:
            handle = m.group(1)
            return Channel(self.id, "handle-" + handle, "@" + handle,
                           "https://www.youtube.com/@%s/live" % handle)
        return None

    def canonical_url(self, channel_id):
        if channel_id.startswith("video-"):
            return ("https://www.youtube.com/watch?v=%s"
                    % channel_id[len("video-"):])
        if channel_id.startswith("handle-"):
            return ("https://www.youtube.com/@%s/live"
                    % channel_id[len("handle-"):])
        return None


class GenericProvider(Provider):
    """Any other https URL that yt-dlp might handle.  Unverified: the
    channel id is derived from host + path plus a short hash of the full
    URL, so two different URLs never share a directory by accident."""
    id = "generic"
    display_name = "Generic (yt-dlp, unverified)"
    verified = False
    supports_polling = False

    def parse_url(self, url):
        try:
            parts = urllib.parse.urlsplit(url or "")
        except ValueError:
            return None
        if parts.scheme != "https" or not parts.hostname:
            return None
        slug_source = parts.hostname + "-" + (parts.path or "").strip("/")
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", slug_source).strip("-.")
        slug = slug[:64].strip("-.") or "stream"
        digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:8]
        channel_id = "%s-%s" % (slug, digest)
        return Channel(self.id, channel_id, slug, url)

    def canonical_url(self, channel_id):
        return None  # the original URL is kept in state, not derivable


PROVIDERS = {p.id: p for p in (ChaturbateProvider(), TwitchProvider(),
                               YouTubeProvider(), GenericProvider())}
# Order matters: specific providers first, generic last.
_PARSE_ORDER = ("chaturbate", "twitch", "youtube", "generic")


GENERIC_PROVIDER_ID = "generic"


def generic_allowed(value):
    """Interpret an ALLOW_GENERIC_URLS setting.  Only an explicit "1"
    enables the generic fallback; anything else (unset, empty, "0",
    "yes", ...) keeps it disabled (fail-closed)."""
    return str(value or "").strip() == "1"


def is_generic_key(key):
    return isinstance(key, str) and key.startswith(GENERIC_PROVIDER_ID + ":")


def parse_channel_input(text, default_provider="", allow_generic=False):
    """Resolve user input to a Channel.

    Accepted forms:
      - a full https URL (provider detected; generic fallback only when
        allow_generic is True)
      - ``provider:channel`` (stored key form; ``generic:...`` keys only
        when allow_generic is True)
      - a bare channel name, only when default_provider is configured
    Returns None when the input cannot be identified or is not allowed.
    """
    text = (text or "").strip()
    if not text:
        return None
    if text.startswith("https://"):
        for provider_id in _PARSE_ORDER:
            if provider_id == GENERIC_PROVIDER_ID and not allow_generic:
                continue
            channel = PROVIDERS[provider_id].parse_url(text)
            if channel is not None:
                return channel
        return None
    channel = channel_from_key(text)
    if channel is not None and channel.provider_id in PROVIDERS:
        if channel.provider_id == GENERIC_PROVIDER_ID and not allow_generic:
            return None
        return channel
    if default_provider == GENERIC_PROVIDER_ID and not allow_generic:
        return None
    if default_provider in PROVIDERS and CHANNEL_ID_RE.match(text) \
            and ".." not in text:
        provider = PROVIDERS[default_provider]
        return Channel(provider.id, text, text,
                       provider.canonical_url(text))
    return None


def check_status(key):
    """Common-status check for a stored channel key.  (status, error)"""
    channel = channel_from_key(key)
    if channel is None:
        return None, "invalid channel key"
    provider = PROVIDERS.get(channel.provider_id)
    if provider is None:
        return STATUS_UNKNOWN, None
    return provider.check_status(channel)


def supports_polling(key):
    channel = channel_from_key(key)
    if channel is None:
        return False
    provider = PROVIDERS.get(channel.provider_id)
    return bool(provider and provider.supports_polling)
