# Shared, non-executing config loader for stealeam shell scripts.
#
# The config file is data, not shell code.  It is parsed as plain
# KEY=VALUE lines by python3 and only allowlisted keys are emitted,
# shell-quoted.  A value containing $(...), backticks, semicolons or
# redirections is therefore inert.  Never source the config file itself.
#
# Usage:  . "$(dirname "$0")/conf.sh"; load_recorder_conf "$CONF"

load_recorder_conf() {
  local conf_path="$1"
  [ -f "$conf_path" ] || return 0
  local assignments
  # -I: isolated mode; PYTHON* env vars, user site and CWD are ignored.
  assignments="$(python3 -I - "$conf_path" <<'PY'
import re, shlex, sys

ALLOWLIST = {
    "BASE_DIR", "FORMAT", "RETENTION_DAYS", "MAX_DISK_PCT", "YTDLP",
    "FFMPEG", "FFPROBE", "COOKIES", "RECONNECT_MAX", "RECONNECT_DELAY",
    "STATE_DIR", "FAVORITES_FILE", "LIMIT_RATE", "DEFAULT_PROVIDER",
    "ALLOW_GENERIC_URLS", "CLEANUP_MAX_DELETE", "CLEANUP_RECENT_MIN",
}
KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
try:
    with open(sys.argv[1], encoding="utf-8") as f:
        lines = f.readlines()
except OSError:
    sys.exit(0)
for line in lines:
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    key, _, val = line.partition("=")
    key = key.strip()
    if key not in ALLOWLIST or not KEY_RE.match(key):
        continue
    val = val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
        val = val[1:-1]
    print("%s=%s" % (key, shlex.quote(val)))
PY
)" || return 1
  eval "$assignments"
}

# Refuse obviously dangerous BASE_DIR values before any deletion or
# conversion work.  BASE_DIR must be an absolute path at least two levels
# deep and outside system directories.
check_base_dir() {
  local dir="${1%/}"
  case "$dir" in
    ""|"/"|"/etc"|"/etc/"*|"/usr"|"/usr/"*|"/var"|"/bin"|"/sbin"|"/boot" \
    |"/dev"|"/proc"|"/sys"|"/root"|"/home"|"/opt")
      echo "error: unsafe BASE_DIR: $1" >&2
      return 1
      ;;
  esac
  case "$dir" in
    /*/*) ;;
    *)
      echo "error: BASE_DIR must be an absolute path at least two levels deep: $1" >&2
      return 1
      ;;
  esac
  case "$dir" in
    *".."*|*"~"*)
      echo "error: unsafe BASE_DIR: $1" >&2
      return 1
      ;;
  esac
  return 0
}
