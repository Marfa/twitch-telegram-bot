#!/usr/bin/env bash
# Run Marfa/ghost-text-prepper against the twitchbot Ghost (/blog).
# Covers, excerpt, Layer A scrub, Telegram OG jpg — same process as the prepper repo.
# Secrets stay in the environment; this script never prints them.
set -euo pipefail

PREPPER_DIR="${PREPPER_DIR:-/opt/ghost-text-prepper}"
APP_DIR="${APP_DIR:-/opt/twitch-telegram-bot}"
ENV_FILE="${ENV_FILE:-$APP_DIR/.env}"
VENV="${VENV:-$PREPPER_DIR/.venv}"
GHOST_URL="${GHOST_URL:-https://twitchbot.games/blog}"

if [[ ! -f "$PREPPER_DIR/app.py" ]]; then
  echo "ERROR: $PREPPER_DIR/app.py is missing" >&2
  exit 1
fi
if [[ ! -x "$VENV/bin/python" ]]; then
  echo "ERROR: $VENV is missing; create it and pip install -r requirements.txt" >&2
  exit 1
fi
if [[ ! -f "$ENV_FILE" ]]; then
  echo "ERROR: $ENV_FILE is missing" >&2
  exit 1
fi

# Read selected keys from the bot plaintext .env without sourcing the whole file.
_env_get() {
  local key="$1"
  python3 - "$ENV_FILE" "$key" <<'PY'
import sys
path, key = sys.argv[1], sys.argv[2]
prefix = key + "="
for raw in open(path, encoding="utf-8"):
    line = raw.strip()
    if not line or line.startswith("#") or not line.startswith(prefix):
        continue
    val = line[len(prefix):].strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
        val = val[1:-1]
    print(val, end="")
    break
PY
}

GHOST_ADMIN_API_KEY="$(_env_get GHOST_TWITCH_ADMIN_API_KEY)"
GROQ_API_KEY="$(_env_get GROQ_API_KEY)"
GROQ_TEXT_MODEL="$(_env_get GROQ_TEXT_MODEL)"
BOTHUB_API_KEY="$(_env_get BOTHUB_API_KEY)"
BOTHUB_BASE_URL="$(_env_get BOTHUB_BASE_URL)"
# Cover model stays the prepper default (gemini-2.5-flash-image).
# Bot BOTHUB_IMAGE_MODEL is the alert-cover model and must not be reused here.
HF_TOKEN="$(_env_get HF_TOKEN)"

if [[ -z "$GHOST_ADMIN_API_KEY" ]]; then
  echo "ERROR: GHOST_TWITCH_ADMIN_API_KEY is empty" >&2
  exit 1
fi

export GHOST_URL GHOST_ADMIN_API_KEY
export GROQ_API_KEY GROQ_TEXT_MODEL
export BOTHUB_API_KEY BOTHUB_BASE_URL
export HF_TOKEN
export MAX_EXCERPT_LEN="${MAX_EXCERPT_LEN:-146}"
export SKIP_COMPLETE="${SKIP_COMPLETE:-1}"
export SKIP_COVER_COMPLETE="${SKIP_COVER_COMPLETE:-1}"
export FIX_TELEGRAM_OG="${FIX_TELEGRAM_OG:-1}"
export STATE_FILE="${STATE_FILE:-$PREPPER_DIR/state/twitchbot-last-run.json}"

cd "$PREPPER_DIR"
exec "$VENV/bin/python" app.py "$@"
