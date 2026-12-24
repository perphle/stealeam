#!/usr/bin/env python3
"""The shell config loader must treat the config as data, not code."""
import os
import subprocess
import tempfile
import unittest


class TestConfigLoader(unittest.TestCase):
    def test_config_values_are_not_executed(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = os.path.join(tmp, "pwned")
            conf = os.path.join(tmp, "stealeam.conf")
            with open(conf, "w") as f:
                f.write("BASE_DIR=/srv/recordings\n")
                f.write("FORMAT=$(touch %s)\n" % marker)
                f.write("EVIL=`touch %s`\n" % marker)
                f.write("RETENTION_DAYS=30; touch %s\n" % marker)
            script = os.path.join(os.path.dirname(__file__), "..",
                                  "scripts", "conf.sh")
            out = subprocess.run(
                ["bash", "-c",
                 '. "$1"; load_recorder_conf "$2"; '
                 'printf "%s|%s|%s" "$BASE_DIR" "$FORMAT" "$RETENTION_DAYS"',
                 "_", script, conf],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
            self.assertEqual(out.returncode, 0, out.stdout.decode())
            self.assertFalse(os.path.exists(marker))
            self.assertIn("/srv/recordings|$(touch", out.stdout.decode())

    def test_check_base_dir(self):
        script = os.path.join(os.path.dirname(__file__), "..",
                              "scripts", "conf.sh")
        for bad in ("/", "/etc", "/etc/passwd", "relative/path", "/srv"):
            out = subprocess.run(
                ["bash", "-c", '. "$1"; check_base_dir "$2"', "_", script, bad],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
            self.assertNotEqual(out.returncode, 0, bad)
        out = subprocess.run(
            ["bash", "-c", '. "$1"; check_base_dir "$2"', "_", script,
             "/srv/recordings"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
        self.assertEqual(out.returncode, 0, out.stdout.decode())


if __name__ == "__main__":
    unittest.main()
