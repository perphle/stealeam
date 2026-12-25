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
    multicast / unspecified are rejected).  ``ipaddress.is_global`` alone
    is not enough: on the Pythons we support it reports multicast
    (224.0.0.0/4, ff00::/8) as global, and IPv6 forms that embed an IPv4
    address (IPv4-mapped, IPv4-compatible, NAT64 64:ff9b::/96, 6to4
    2002::/16) are judged by the IPv6 prefix, not by the IPv4 address
    they actually reach.  ``public_address_error`` checks all of these.
  - non-canonical IPv4 spellings (``2130706433``, ``0x7f.1``, ``127.1``,
    ``0177.0.0.1``) that inet_aton/getaddrinfo would accept as a literal
    are rejected, as are ``localhost``/``*.localhost`` and trailing-dot
    variants of the local names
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


_NAT64_NETWORKS = (ipaddress.ip_network("64:ff9b::/96"),
                   ipaddress.ip_network("64:ff9b:1::/48"))
_TEREDO_NETWORK = ipaddress.ip_network("2001::/32")
# Special-use ranges that ``ipaddress`` classifies differently across
# Python patch releases (its tables were reworked in 3.12.4 / 3.13).  No
# streaming site is served from these, so they are refused outright.
_EXTRA_NON_PUBLIC = tuple(ipaddress.ip_network(n) for n in (
    "192.0.0.0/24",     # IETF protocol assignments
    "192.88.99.0/24",   # deprecated 6to4 relay anycast
    "100::/64",         # discard-only
    "2001::/23",        # IETF protocol assignments (incl. Teredo, ORCHID)
    "2001:db8::/32",    # documentation
    "3fff::/20",        # documentation (RFC 9637)
    "5f00::/16",        # SRv6 SIDs
))
_LOCAL_NAME_SUFFIXES = (".localhost", ".local", ".internal",
                        ".localdomain", ".home.arpa")


def _resolve(hostname):
    infos = socket.getaddrinfo(hostname, 443, proto=socket.IPPROTO_TCP)
    return {info[4][0] for info in infos}


def _embedded_ipv4(addr):
    """IPv4 address an IPv6 address actually reaches, or None."""
    if addr.version != 6:
        return None
    if addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    if addr.sixtofour is not None:
        return addr.sixtofour
    packed = int(addr)
    for net in _NAT64_NETWORKS:
        if addr in net:
            return ipaddress.IPv4Address(packed & 0xFFFFFFFF)
    # Deprecated IPv4-compatible ::a.b.c.d (but not :: or ::1 themselves).
    if packed >> 32 == 0 and packed > 1:
        return ipaddress.IPv4Address(packed & 0xFFFFFFFF)
    return None


def public_address_error(addr):
    """None if ``addr`` is a public unicast address, else a short reason.

    Checks every property explicitly instead of trusting ``is_global``
    alone (see the module docstring for the gaps it has)."""
    if isinstance(addr, str):
        addr = ipaddress.ip_address(addr)
    if addr.version == 6 and addr in _TEREDO_NETWORK:
        return "Teredo tunnel address"
    inner = _embedded_ipv4(addr)
    if inner is not None:
        reason = public_address_error(inner)
        if reason:
            return "embeds %s (%s)" % (inner, reason)
    for attr in ("is_unspecified", "is_loopback", "is_link_local",
                 "is_multicast", "is_private", "is_reserved"):
        if getattr(addr, attr, False):
            return attr[3:].replace("_", "-")
    if addr.version == 6 and addr.is_site_local:
        return "site-local"
    for net in _EXTRA_NON_PUBLIC:
        if addr.version == net.version and addr in net:
            return "special-use %s" % net
    if not addr.is_global:
        return "not globally routable"
    return None


def _non_canonical_ipv4(hostname):
    """True if the C resolver would read ``hostname`` as an IPv4 literal
    that is not written in canonical dotted-quad form."""
    try:
        packed = socket.inet_aton(hostname)
    except (OSError, ValueError):
        return False
    return socket.inet_ntoa(packed) != hostname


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
    # "localhost." and "foo.local." are the same names as without the dot.
    host_lower = hostname.lower().rstrip(".")
    if not host_lower:
        raise UnsafeUrl("URL has no host")
    if host_lower in ("localhost", "localhost.localdomain") \
            or host_lower.endswith(_LOCAL_NAME_SUFFIXES):
        raise UnsafeUrl("local hostnames are not accepted")
    if _non_canonical_ipv4(host_lower):
        raise UnsafeUrl("non-canonical IP address literals are not accepted")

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
        reason = public_address_error(addr)
        if reason:
            raise UnsafeUrl(
                "host resolves to a non-public address (%s: %s)"
                % (addr, reason))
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
