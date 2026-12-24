#!/usr/bin/env python3
"""Container healthcheck: the WebUI is up if it answers HTTP at all.

Without credentials a healthy recorderd replies 401 (basic auth) -- or
503 if no password were set, which the entrypoint already prevents.
Any HTTP response therefore means "up"; only a connection failure or
timeout means "down".  No credentials are used or needed here.
"""
import sys
import urllib.error
import urllib.request

try:
    urllib.request.urlopen("http://127.0.0.1:8787/", timeout=4)
except urllib.error.HTTPError:
    sys.exit(0)  # 401 etc.: server is answering
except Exception:
    sys.exit(1)
sys.exit(0)
