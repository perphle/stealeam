# Security policy

Please report vulnerabilities privately to the maintainer rather than
opening a public issue with exploit details.

Deployment notes that are part of the security model:

- The WebUI uses basic authentication and binds `127.0.0.1` by
  default. Binding any other address requires TLS (`WEB_TLS_CERT` +
  `WEB_TLS_KEY`) or an explicit `WEB_ALLOW_PLAINTEXT=1`; without either
  the daemon refuses to start. Do not expose it directly to the
  internet.
- Requests with a `Host` header naming a DNS name that is not in
  `WEB_ALLOWED_HOSTS` (or this machine's own name) are refused before
  authentication (DNS rebinding). Repeated wrong passwords lock the
  client out for `WEB_AUTH_LOCKOUT_SEC`; weak passwords are refused at
  startup unless `WEB_ALLOW_WEAK_PASSWORD=1`.
- URLs of sites without a dedicated provider (generic yt-dlp fallback)
  are refused unless `ALLOW_GENERIC_URLS=1`.
- User-supplied stream URLs are validated before yt-dlp fetches them
  (https only, public addresses only, no playlists). DNS rebinding
  between validation and yt-dlp's own resolution, and redirects issued
  by the target site, cannot be fully controlled by this tool; run it
  where it cannot reach sensitive LAN services.
- The config file is parsed as data and never executed.
- Treat `cookies.txt`, if you create one, like a password.
