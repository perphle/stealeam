#!/usr/bin/env python3
"""URL safety boundary for user-supplied stream URLs.

stealeam hands a user-supplied URL to yt-dlp, which then makes
network requests from the server.  Without a boundary that is an SSRF
primitive against the LAN the server sits on.  This module is the single
place that decides whether a URL may be fetched:

  - https only (no http, file, ftp, ...), no embedded credentials
  - no explicit port other than 443
  - host must resolve, and *every* resolved address must be a public
    unicast address (private / loopback / link-local / reserved /
    multicast / unspecified are rejected)
  - playlist / channel-collection URLs are rejected so one paste cannot
    start a bulk download

Known limitation: DNS is resolved here and again by yt-dlp, so a hostile
DNS server could in principle rebind between the two lookups (TOCTOU).
Fully closing that needs egress firewalling; see README "Security".
Redirects issued by the target site are followed by yt-dlp and cannot be
re-validated here either.  Treat the recorder host as untrusted-egress
and do not place it where it can reach sensitive LAN services.
"""
import ipaddress
import socket
import sys
import urllib.parse

_PLAYLIST_QUERY_KEYS = {"list", "playlist", "playlist_id"}
_PLAYLIST_PATH_PARTS = {"playlist", "playlists"}


class UnsafeUrl(ValueError):
    pass


def _resolve(hostname):
    infos = socket.getaddrinfo(hostname, 443, proto=socket.IPPROTO_TCP)
    return {info[4][0] for info in infos}


def validate_stream_url(url, resolver=None):
    """Return the normalized URL, or raise UnsafeUrl with a reason."""
    if not isinstance(url, str) or not url.strip():
        raise UnsafeUrl("empty URL")
    url = url.strip()
    if any(ord(c) < 0x20 or ord(c) == 0x7f for c in url):
        raise UnsafeUrl("control characters in URL")
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError as e:
        raise UnsafeUrl("unparseable URL: %s" % e)
    if parts.scheme != "https":
        raise UnsafeUrl("only https URLs are accepted")
    if parts.username or parts.password:
        raise UnsafeUrl("URLs with embedded credentials are not accepted")
    hostname = parts.hostname
    if not hostname:
        raise UnsafeUrl("URL has no host")
    try:
        port = parts.port
    except ValueError:
        raise UnsafeUrl("invalid port")
    if port is not None and port != 443:
        raise UnsafeUrl("only port 443 is accepted")
    host_lower = hostname.lower()
    if host_lower in ("localhost",) or host_lower.endswith(".local") \
            or host_lower.endswith(".internal"):
        raise UnsafeUrl("local hostnames are not accepted")

    query_keys = {k.lower() for k in urllib.parse.parse_qs(parts.query)}
    if query_keys & _PLAYLIST_QUERY_KEYS:
        raise UnsafeUrl("playlist URLs are not accepted")
    path_parts = {p.lower() for p in (parts.path or "").split("/") if p}
    if path_parts & _PLAYLIST_PATH_PARTS:
        raise UnsafeUrl("playlist URLs are not accepted")

    # Literal IP hosts are checked directly; names are resolved and every
    # answer must be public (a name answering with one public and one
    # private address is rejected outright).
    try:
        literal = ipaddress.ip_address(hostname)
        addresses = [literal]
    except ValueError:
        resolve = resolver or _resolve
        try:
            resolved = resolve(hostname)
        except Exception as e:
            raise UnsafeUrl("cannot resolve host: %s" % e)
        if not resolved:
            raise UnsafeUrl("cannot resolve host")
        addresses = []
        for text in resolved:
            try:
                addresses.append(ipaddress.ip_address(text))
            except ValueError:
                raise UnsafeUrl("resolver returned a non-IP address")
    for addr in addresses:
        if not addr.is_global:
            raise UnsafeUrl(
                "host resolves to a non-public address (%s)" % addr)
    return url


def main(argv):
    if len(argv) != 2:
        print("usage: url_safety.py <https-url>", file=sys.stderr)
        return 2
    try:
        validate_stream_url(argv[1])
    except UnsafeUrl as e:
        print("unsafe URL: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
