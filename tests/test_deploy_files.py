#!/usr/bin/env python3
# Static checks of deployment files (systemd units, installer, shell
# scripts, Docker entrypoint) for the 2026-12-25 audit's Low items.
# Nothing here installs anything or needs root; shell scripts are only
# syntax-checked with `bash -n`.
import os
import re
import shutil
import subprocess
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def unit_directives(text):
    """systemd unit -> {key: [values]} (comments and sections ignored)."""
    result = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";", "[")) or "=" not in line:
            continue
        key, _, value = line.partition("=")
        result.setdefault(key.strip(), []).append(value.strip())
    return result


class TestSystemdUnits(unittest.TestCase):
    """L7: sandboxing and file permissions in the systemd units."""

    COMMON = {
        "NoNewPrivileges": "true", "PrivateTmp": "true",
        "PrivateDevices": "true", "ProtectHome": "true",
        "ProtectSystem": "strict", "CapabilityBoundingSet": "",
        "AmbientCapabilities": "", "UMask": "0027",
        "ProtectKernelTunables": "true", "ProtectKernelModules": "true",
        "ProtectKernelLogs": "true", "ProtectControlGroups": "true",
        "ProtectClock": "true", "ProtectHostname": "true",
        "RestrictNamespaces": "true", "RestrictRealtime": "true",
        "RestrictSUIDSGID": "true", "LockPersonality": "true",
        "SystemCallArchitectures": "native",
        "SystemCallFilter": "@system-service",
        "SystemCallErrorNumber": "EPERM",
    }

    def _check_common(self, d, name):
        for key, value in self.COMMON.items():
            self.assertIn(key, d, "%s: %s missing" % (name, key))
            self.assertEqual(d[key][-1], value, "%s: %s" % (name, key))
        self.assertEqual(d["User"], ["stealeam"])
        self.assertEqual(d["ReadWritePaths"],
                         ["/srv/recordings /var/lib/stealeam"])
        # RemoveIPC acts on every process of the user (shared between the
        # daemon, the cleanup oneshot and SSH-started recordings).
        self.assertNotIn("RemoveIPC", d, name)

    def test_main_unit(self):
        d = unit_directives(read("systemd", "stealeam.service"))
        self._check_common(d, "stealeam.service")
        self.assertEqual(d["StateDirectoryMode"], ["0750"])
        families = d["RestrictAddressFamilies"][-1].split()
        for fam in ("AF_UNIX", "AF_INET", "AF_INET6"):
            self.assertIn(fam, families)
        # Would break yt-dlp JS runtimes / SSH-started recording detection.
        self.assertNotIn("MemoryDenyWriteExecute", d)
        self.assertNotIn("ProtectProc", d)
        self.assertEqual(d["ExecStart"],
                         ["/usr/bin/python3 -I /opt/stealeam/recorderd.py"])
        self.assertEqual(d["RestartPreventExitStatus"], ["78"])

    def test_cleanup_unit(self):
        d = unit_directives(read("systemd", "stealeam-cleanup.service"))
        self._check_common(d, "stealeam-cleanup.service")
        self.assertEqual(d["PrivateNetwork"], ["true"])
        self.assertEqual(d["RestrictAddressFamilies"], ["AF_UNIX"])
        self.assertEqual(d["MemoryDenyWriteExecute"], ["true"])

    def test_units_verify_if_possible(self):
        tool = shutil.which("systemd-analyze")
        if not tool:
            self.skipTest("systemd-analyze not available")
        for unit in ("stealeam.service", "stealeam-cleanup.service"):
            out = subprocess.run(
                [tool, "verify", os.path.join(ROOT, "systemd", unit)],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
            text = out.stdout.decode("utf-8", "replace")
            # Missing ExecStart binaries / users on a dev box are fine;
            # unknown directives or unparsable values are not.
            for line in text.splitlines():
                self.assertNotRegex(
                    line, r"Unknown key name|Unknown lvalue|Failed to parse",
                    "%s: %s" % (unit, line))


class TestShellScripts(unittest.TestCase):
    SCRIPTS = (("scripts", "install.sh"), ("scripts", "record.sh"),
               ("scripts", "cleanup.sh"), ("scripts", "convert-legacy.sh"),
               ("scripts", "conf.sh"), ("docker", "entrypoint.sh"))

    def test_bash_syntax(self):
        for parts in self.SCRIPTS:
            out = subprocess.run(["bash", "-n", os.path.join(ROOT, *parts)],
                                 stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, timeout=30)
            self.assertEqual(out.returncode, 0,
                             "%s: %s" % ("/".join(parts), out.stdout.decode()))

    def test_ffmpeg_inputs_are_protocol_restricted(self):
        """L8: every ffmpeg/ffprobe run on a local recording in the shell
        scripts restricts the input protocol to file."""
        for name in ("record.sh", "convert-legacy.sh"):
            text = read("scripts", name)
            runs = [line for line in text.splitlines()
                    if re.search(r'"\$(FFMPEG|FFPROBE)"\s', line)
                    and "--ffmpeg-location" not in line]
            self.assertTrue(runs, name)
            for line in runs:
                self.assertIn("-protocol_whitelist file", line,
                              "%s: %s" % (name, line.strip()))
                if " -i " in line:
                    self.assertLess(line.index("-protocol_whitelist"),
                                    line.index(" -i "), line)

    def test_scripts_create_private_files(self):
        """L7: hand-started recordings are not world-readable either."""
        for name in ("record.sh", "convert-legacy.sh"):
            self.assertRegex(read("scripts", name), r"(?m)^umask 027$", name)


class TestInstaller(unittest.TestCase):
    """L10: supply verification and service-user hardening."""

    def setUp(self):
        self.text = read("scripts", "install.sh")

    def test_ytdlp_pin_matches_dockerfile(self):
        docker = read("Dockerfile")

        def arg(name, text, prefix):
            m = re.search(r"(?m)^%s%s=(\S+)$" % (prefix, name), text)
            self.assertIsNotNone(m, name)
            return m.group(1)

        self.assertEqual(arg("YTDLP_PINNED_VERSION", self.text, ""),
                         arg("YTDLP_VERSION", docker, "ARG "))
        self.assertEqual(arg("YTDLP_PINNED_SHA256_X86_64", self.text, ""),
                         arg("YTDLP_SHA256_AMD64", docker, "ARG "))
        self.assertEqual(arg("YTDLP_PINNED_SHA256_AARCH64", self.text, ""),
                         arg("YTDLP_SHA256_ARM64", docker, "ARG "))

    def test_downloads_are_verified_and_private(self):
        # No predictable /tmp paths written as root.
        self.assertNotRegex(self.text, r"/tmp/yt-dlp")
        self.assertIn('mktemp -d /tmp/stealeam-install.XXXXXXXX', self.text)
        self.assertIn("trap 'rm -rf -- \"$WORK_DIR\"' EXIT", self.text)
        # HTTPS only, also across redirects.
        self.assertIn("--proto '=https' --proto-redir '=https' --tlsv1.2",
                      self.text)
        self.assertNotRegex(self.text, r"(?m)^\s*curl ")
        # Unverified binary never lands in the final location.
        self.assertNotIn("-o /opt/stealeam/bin/yt-dlp", self.text)
        self.assertIn('"$YTDLP_PIN" != "$ACTUAL"', self.text)
        self.assertIn("YTDLP_ALLOW_UNPINNED", self.text)
        self.assertIn("RPMFUSION_RELEASE_SHA256", self.text)
        # dnf no longer installs a URL directly.
        self.assertNotRegex(self.text, r"dnf -y install \\\n\s+\"https://")

    def test_service_user_is_a_system_user_without_shell(self):
        self.assertNotIn("useradd -m -s /bin/bash", self.text)
        m = re.search(r"useradd .*?(?:\\\n.*?)*\n", self.text, re.S)
        self.assertIsNotNone(m)
        cmd = m.group(0)
        self.assertIn("--system", cmd)
        self.assertIn('--shell "$NOLOGIN"', cmd)
        self.assertIn("--no-create-home", cmd)
        self.assertIn("chmod 750 /etc/stealeam", self.text)
        self.assertIn("chmod 750 /srv/recordings", self.text)


class TestNewSettingsWired(unittest.TestCase):
    """New config keys reach recorderd in both install methods."""

    KEYS = ("WEB_ALLOWED_HOSTS", "WEB_AUTH_MAX_FAILURES",
            "WEB_AUTH_LOCKOUT_SEC", "WEB_ALLOW_WEAK_PASSWORD")

    def test_entrypoint_and_config_example(self):
        entry = read("docker", "entrypoint.sh")
        example = read("config", "stealeam.conf.example")
        for key in self.KEYS:
            # In DEFAULTS (else ignored as unknown) and in the unset list.
            self.assertIn('"%s":' % key, entry, key)
            self.assertGreaterEqual(entry.count(key), 2, key)
            self.assertRegex(example, r"(?m)^%s=" % key, key)

    def test_compose_passes_new_settings_from_env(self):
        # Otherwise a value set in .env never reaches the entrypoint (e.g.
        # WEB_ALLOW_WEAK_PASSWORD, which the startup refusal tells users
        # to set).
        compose = read("compose.yaml")
        for key in self.KEYS:
            self.assertRegex(
                compose, r'(?m)^\s+%s: "\$\{%s:-\}"$' % (key, key), key)
        self.assertIn("WEB_ALLOW_WEAK_PASSWORD", read("docker", ".env.example"))


if __name__ == "__main__":
    unittest.main()
