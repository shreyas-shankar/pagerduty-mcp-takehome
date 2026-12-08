#!/usr/bin/env bash
# Install the PagerDuty MCP server and, optionally, connect it to an LLM client.
#
# Usage:
#   ./setup.sh                          # install, then ask which client to connect
#   ./setup.sh --client claude-code     # register with Claude Code (user scope)
#   ./setup.sh --client claude-desktop  # add to Claude Desktop's config file
#   ./setup.sh --client none            # install only
#   ./setup.sh --dev                    # also install the test dependencies
#
# The API token is read from PAGERDUTY_API_TOKEN, or asked for (hidden) when a
# client is being connected. It is checked against PagerDuty before it is saved.
#
# Environment overrides:
#   PYTHON                  the Python used to create the virtual environment (default: python3)
#   CLAUDE_DESKTOP_CONFIG   path to Claude Desktop's claude_desktop_config.json

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$ROOT/.venv"
VENV_PYTHON="$VENV/bin/python"
SERVER="$ROOT/server.py"
SERVER_NAME="pagerduty"
PYTHON="${PYTHON:-python3}"

CLIENT=""
DEV=0

die() { echo "Error: $*" >&2; exit 1; }
step() { echo; echo "==> $*"; }

usage() { sed -n '2,17p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --client) [[ $# -ge 2 ]] || die "--client needs a value"; CLIENT="$2"; shift 2 ;;
    --client=*) CLIENT="${1#*=}"; shift ;;
    --dev) DEV=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option '$1' (see ./setup.sh --help)" ;;
  esac
done

case "$CLIENT" in
  ""|claude-code|claude-desktop|none) ;;
  *) die "--client must be claude-code, claude-desktop or none" ;;
esac

# ------------------------------------------------------------------ install

step "Checking Python"
command -v "$PYTHON" >/dev/null 2>&1 || die "'$PYTHON' not found. Install Python 3.10 or later, or set PYTHON=/path/to/python."
"$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 10))' \
  || die "Python 3.10 or later is needed; '$PYTHON' is $("$PYTHON" -c 'import platform; print(platform.python_version())')."
echo "Using $("$PYTHON" -c 'import sys; print(sys.executable, sys.version.split()[0])')"

step "Creating the virtual environment in .venv"
if [[ -x "$VENV_PYTHON" ]]; then
  echo "Already exists; reusing it."
else
  "$PYTHON" -m venv "$VENV"
fi

step "Installing dependencies"
if [[ $DEV -eq 1 ]]; then
  "$VENV_PYTHON" -m pip install --quiet --disable-pip-version-check -r "$ROOT/requirements-dev.txt"
else
  "$VENV_PYTHON" -m pip install --quiet --disable-pip-version-check -r "$ROOT/requirements.txt"
fi
"$VENV_PYTHON" -c 'import mcp, httpx' || die "the dependencies did not install correctly."
echo "Installed."

# ------------------------------------------------------------- pick a client

if [[ -z "$CLIENT" ]]; then
  if [[ -t 0 ]]; then
    echo
    echo "Connect the server to an LLM client?"
    echo "  1) Claude Code"
    echo "  2) Claude Desktop"
    echo "  3) Not now"
    read -rp "Choose 1-3 [3]: " choice
    case "${choice:-3}" in
      1) CLIENT="claude-code" ;;
      2) CLIENT="claude-desktop" ;;
      *) CLIENT="none" ;;
    esac
  else
    CLIENT="none"
  fi
fi

if [[ "$CLIENT" == "none" ]]; then
  echo
  echo "Done. To connect a client later, run: ./setup.sh --client claude-code (or claude-desktop)"
  exit 0
fi

# -------------------------------------------------------------------- token

step "PagerDuty API token"
TOKEN="${PAGERDUTY_API_TOKEN:-}"
if [[ -z "$TOKEN" ]]; then
  [[ -t 0 ]] || die "set PAGERDUTY_API_TOKEN, or run interactively to be asked for it."
  read -rsp "PagerDuty REST API token (input hidden): " TOKEN
  echo
fi
[[ -n "$TOKEN" ]] || die "no token given."

# Check the token before saving it anywhere. It is passed in the environment, not as an argument.
PAGERDUTY_API_TOKEN="$TOKEN" "$VENV_PYTHON" - <<'PY' || die "the token was not accepted (see above)."
import os, sys
import httpx
try:
    r = httpx.get(
        "https://api.pagerduty.com/services",
        params={"limit": 1},
        headers={
            "Authorization": f"Token token={os.environ['PAGERDUTY_API_TOKEN']}",
            "Accept": "application/vnd.pagerduty+json;version=2",
        },
        timeout=20,
    )
except httpx.HTTPError as exc:
    sys.exit(f"Could not reach PagerDuty: {exc}")
if r.status_code == 401:
    sys.exit("PagerDuty rejected the token (401).")
if r.status_code >= 400:
    sys.exit(f"PagerDuty answered {r.status_code} to a test request.")
print("Token accepted by PagerDuty.")
PY

# ------------------------------------------------------------------ connect

if [[ "$CLIENT" == "claude-code" ]]; then
  step "Registering with Claude Code"
  command -v claude >/dev/null 2>&1 || die "the 'claude' command was not found. Install Claude Code, or use --client claude-desktop."
  # User scope: available in every project, not just this folder.
  if claude mcp remove "$SERVER_NAME" --scope user >/dev/null 2>&1; then
    echo "Replaced an existing '$SERVER_NAME' server in your user configuration."
  fi
  claude mcp add "$SERVER_NAME" --scope user -e "PAGERDUTY_API_TOKEN=$TOKEN" -- "$VENV_PYTHON" "$SERVER" >/dev/null
  echo "Registered '$SERVER_NAME'. Start a new Claude Code session and run /mcp to see it."
fi

if [[ "$CLIENT" == "claude-desktop" ]]; then
  step "Adding to Claude Desktop"
  if [[ -n "${CLAUDE_DESKTOP_CONFIG:-}" ]]; then
    CONFIG="$CLAUDE_DESKTOP_CONFIG"
  else
    case "$(uname -s)" in
      Darwin) CONFIG="$HOME/Library/Application Support/Claude/claude_desktop_config.json" ;;
      Linux) CONFIG="${XDG_CONFIG_HOME:-$HOME/.config}/Claude/claude_desktop_config.json" ;;
      *) die "unknown OS: set CLAUDE_DESKTOP_CONFIG to the path of claude_desktop_config.json." ;;
    esac
  fi
  # Merge into the existing config (keeping its other servers), after a backup.
  PAGERDUTY_API_TOKEN="$TOKEN" "$VENV_PYTHON" - "$CONFIG" "$SERVER_NAME" "$VENV_PYTHON" "$SERVER" <<'PY' || die "could not update the Claude Desktop config."
import json, os, shutil, sys
config, name, python, server = sys.argv[1:5]
data = {}
if os.path.exists(config):
    with open(config) as f:
        text = f.read()
    if text.strip():
        try:
            data = json.loads(text)
        except ValueError as exc:
            sys.exit(f"{config} is not valid JSON ({exc}); fix or move it, then run again.")
    if not isinstance(data, dict):
        sys.exit(f"{config} does not contain a JSON object; fix or move it, then run again.")
    shutil.copy2(config, config + ".bak")
    print(f"Backed up the existing config to {config}.bak")
servers = data.setdefault("mcpServers", {})
if name in servers:
    print(f"Replacing the existing '{name}' entry.")
servers[name] = {"command": python, "args": [server], "env": {"PAGERDUTY_API_TOKEN": os.environ["PAGERDUTY_API_TOKEN"]}}
os.makedirs(os.path.dirname(config) or ".", exist_ok=True)
fd = os.open(config, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # it holds the token
with os.fdopen(fd, "w") as f:
    json.dump(data, f, indent=2)
    f.write("\n")
os.chmod(config, 0o600)
print(f"Added '{name}' to {config}")
PY
  echo "Restart Claude Desktop to load it."
fi

echo
echo "Done. Try asking: \"Who's on call for <a service> right now?\""
