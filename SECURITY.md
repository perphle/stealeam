# Security policy

Please report vulnerabilities privately to the maintainer rather than
opening a public issue with exploit details.

Deployment notes that are part of the security model:

- The WebUI is plain HTTP with basic authentication. It binds
  `127.0.0.1` by default; do not expose it directly to the internet.
- User-supplied stream URLs are validated before yt-dlp fetches them
  (https only, public addresses only, no playlists). DNS rebinding
  between validation and yt-dlp's own resolution, and redirects issued
  by the target site, cannot be fully controlled by this tool; run it
  where it cannot reach sensitive LAN services.
- The config file is parsed as data and never executed.
- Treat `cookies.txt`, if you create one, like a password.
