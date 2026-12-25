#!/usr/bin/env python3
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import providers  # noqa: E402
from url_safety import (  # noqa: E402
    UnsafeUrl, public_address_error, validate_stream_url)


class TestProviders(unittest.TestCase):
    def test_same_name_different_providers_do_not_collide(self):
        a = providers.parse_channel_input("https://chaturbate.com/alice/")
        b = providers.parse_channel_input("https://www.twitch.tv/alice")
        self.assertEqual(a.key, "chaturbate:alice")
        self.assertEqual(b.key, "twitch:alice")
        self.assertNotEqual(a.storage_dir, b.storage_dir)

    def test_key_and_storage_dir_round_trip(self):
        ch = providers.channel_from_key("youtube:handle-some.one")
        self.assertEqual(ch.storage_dir, "youtube__handle-some.one")
        back = providers.channel_from_storage_dir(ch.storage_dir)
        self.assertEqual(back.key, ch.key)
        self.assertIsNone(providers.channel_from_storage_dir("alice"))
        self.assertIsNone(providers.channel_from_key("alice"))
        self.assertIsNone(providers.channel_from_key("chaturbate:../etc"))

    def test_youtube_forms(self):
        v = providers.parse_channel_input(
            "https://www.youtube.com/watch?v=abc123XYZ_-")
        self.assertEqual(v.key, "youtube:video-abc123XYZ_-")
        h = providers.parse_channel_input("https://www.youtube.com/@someone/live")
        self.assertEqual(h.key, "youtube:handle-someone")

    def test_generic_fallback_is_stable_and_unique(self):
        parse = lambda u: providers.parse_channel_input(u, allow_generic=True)
        a = parse("https://example.com/live/room1")
        b = parse("https://example.com/live/room2")
        a2 = parse("https://example.com/live/room1")
        self.assertTrue(a.key.startswith("generic:"))
        self.assertEqual(a.key, a2.key)
        self.assertNotEqual(a.key, b.key)
        self.assertFalse(providers.supports_polling(a.key))

    def test_generic_refused_by_default(self):
        url = "https://example.com/live/room1"
        self.assertIsNone(providers.parse_channel_input(url))
        key = providers.parse_channel_input(url, allow_generic=True).key
        # Stored generic keys and DEFAULT_PROVIDER=generic are gated too.
        self.assertIsNone(providers.parse_channel_input(key))
        self.assertIsNone(providers.parse_channel_input(
            "room1", default_provider="generic"))
        # Known providers are unaffected.
        self.assertEqual(
            providers.parse_channel_input("https://chaturbate.com/alice/").key,
            "chaturbate:alice")
        # A YouTube URL that the YouTube provider cannot parse would only
        # have matched the generic fallback.
        self.assertIsNone(providers.parse_channel_input(
            "https://www.youtube.com/channel/UCabc"))

    def test_generic_allowed_only_on_exact_1(self):
        self.assertTrue(providers.generic_allowed("1"))
        self.assertTrue(providers.generic_allowed(" 1 "))
        for value in ("", "0", None, "yes", "true", "on", "01"):
            self.assertFalse(providers.generic_allowed(value), value)

    def test_bare_name_needs_default_provider(self):
        self.assertIsNone(providers.parse_channel_input("alice"))
        ch = providers.parse_channel_input("alice", default_provider="chaturbate")
        self.assertEqual(ch.key, "chaturbate:alice")

    def test_only_verified_provider_polls(self):
        self.assertTrue(providers.supports_polling("chaturbate:alice"))
        self.assertFalse(providers.supports_polling("twitch:alice"))
        self.assertFalse(providers.supports_polling("youtube:handle-x"))
        status, err = providers.check_status("twitch:alice")
        self.assertEqual(status, providers.STATUS_UNKNOWN)
        self.assertIsNone(err)


class TestUrlSafety(unittest.TestCase):
    def public(self, host):
        return {"93.184.216.34"}

    def test_accepts_public_https(self):
        url = "https://example.com/live/room"
        self.assertEqual(validate_stream_url(url, resolver=self.public), url)

    def test_rejects_schemes_credentials_ports_playlists(self):
        for url in ("http://example.com/live",
                    "file:///etc/passwd",
                    "https://user:pass@example.com/live",
                    "https://example.com:8443/live",
                    "https://example.com/watch?list=PL123",
                    "https://example.com/playlist/abc",
                    "https://localhost/live",
                    "https://foo.local/live"):
            with self.assertRaises(UnsafeUrl, msg=url):
                validate_stream_url(url, resolver=self.public)

    def test_rejects_non_public_resolution(self):
        for addr in ("127.0.0.1", "10.0.0.5", "192.168.1.10",
                     "169.254.169.254", "172.16.0.1", "::1", "fe80::1"):
            with self.assertRaises(UnsafeUrl, msg=addr):
                validate_stream_url(
                    "https://example.com/live",
                    resolver=lambda host, a=addr: {a})
        # Mixed public+private answers are rejected outright.
        with self.assertRaises(UnsafeUrl):
            validate_stream_url(
                "https://example.com/live",
                resolver=lambda host: {"93.184.216.34", "192.168.1.10"})

    def test_rejects_literal_private_ip(self):
        with self.assertRaises(UnsafeUrl):
            validate_stream_url("https://192.168.1.10/live")

    # --- L2: gaps in the address check -----------------------------------
    def test_rejects_addresses_is_global_misses(self):
        for addr in (
                # multicast: is_global is True for these on Python 3.9-3.12
                "224.0.0.1", "233.252.0.1", "239.255.255.250", "ff0e::1",
                "ff02::1",
                # IPv6 forms that embed a non-public IPv4 address
                "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:169.254.169.254",
                "64:ff9b::7f00:1", "64:ff9b::a00:1", "64:ff9b::a9fe:a9fe",
                "64:ff9b:1::a00:1",
                "2002:c0a8:101::1", "2002:7f00:1::1",
                "::7f00:1", "::a00:1",
                # Teredo, site-local, scoped link-local, misc special-use
                "2001:0:4136:e378:8000:63bf:3fff:fdd2", "fec0::1",
                "fe80::1%eth0", "100.64.0.1", "0.0.0.0", "255.255.255.255",
                "192.0.0.8", "198.18.0.1", "240.0.0.1", "::"):
            with self.assertRaises(UnsafeUrl, msg=addr):
                validate_stream_url(
                    "https://example.com/live",
                    resolver=lambda host, a=addr: {a})
        # Literal forms in the URL itself are checked the same way.
        for url in ("https://224.0.0.1/live", "https://[::ffff:127.0.0.1]/live",
                    "https://[64:ff9b::7f00:1]/live", "https://[ff0e::1]/live",
                    "https://[2002:c0a8:101::1]/live"):
            with self.assertRaises(UnsafeUrl, msg=url):
                validate_stream_url(url, resolver=self.public)

    def test_public_address_error_helper(self):
        for addr in ("93.184.216.34", "8.8.8.8", "1.1.1.1",
                     "2606:4700:4700::1111", "2a00:1450:4001:82a::200e"):
            self.assertIsNone(public_address_error(addr), addr)
        self.assertIn("loopback", public_address_error("::ffff:127.0.0.1"))
        self.assertIn("multicast", public_address_error("233.252.0.1"))

    def test_accepts_public_ipv6(self):
        url = "https://example.com/live"
        self.assertEqual(validate_stream_url(
            url, resolver=lambda host: {"2606:4700:4700::1111"}), url)
        self.assertEqual(validate_stream_url(
            "https://[2606:4700:4700::1111]/live"),
            "https://[2606:4700:4700::1111]/live")

    def test_rejects_local_names_and_noncanonical_ipv4(self):
        # The resolver claims a public address, so only the name rules
        # can reject these.
        for url in ("https://localhost./live", "https://LOCALHOST/live",
                    "https://foo.localhost/live", "https://nas.local./live",
                    "https://router.home.arpa/live",
                    "https://box.localdomain/live",
                    "https://metadata.google.internal/live",
                    "https://2130706433/live", "https://0x7f.1/live",
                    "https://0x7f000001/live", "https://127.1/live",
                    "https://0177.0.0.1/live", "https://10.1/live",
                    "https://./live"):
            with self.assertRaises(UnsafeUrl, msg=url):
                validate_stream_url(url, resolver=self.public)
        # Ordinary names that merely start with digits are fine.
        for url in ("https://1e100.net/live", "https://123abc.example/live"):
            self.assertEqual(validate_stream_url(url, resolver=self.public),
                             url)


if __name__ == "__main__":
    unittest.main()
