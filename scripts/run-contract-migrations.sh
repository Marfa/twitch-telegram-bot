#!/usr/bin/env bash
# Apply pending @contract migrations (destructive SQL) while the bot is stopped.
#
# Must run inside scripts/bot-maintenance.sh, which stops the active color and
# sets BOT_MAINTENANCE_WINDOW=1. Runs in a one-off container of the active
# color's image (same .env, DATABASE_URL and /data volume as the bot).
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/twitch-telegram-bot}"
COMPOSE_FILE="${COMPOSE_FILE:-compose.vps.yml}"

cd "$APP_DIR"

if [[ "${BOT_MAINTENANCE_WINDOW:-0}" != "1" ]]; then
  echo "ERROR: run-contract-migrations: contract SQL is destructive; run through scripts/bot-maintenance.sh" >&2
  exit 1
fi

if [[ ! -f scripts/expand-contract.py ]] || [[ ! -d db/migrations ]]; then
  echo "run-contract-migrations: no expand-contract tooling or db/migrations; nothing to do"
  exit 0
fi

# shellcheck source=scripts/bot-color.sh
source "$APP_DIR/scripts/bot-color.sh"

ACTIVE_COLOR="$(bot_read_active_color)"
ACTIVE_SVC="$(bot_service_for_color "$ACTIVE_COLOR")"

docker compose -f "$COMPOSE_FILE" run --rm --no-deps -T \
  -e BOT_MAINTENANCE_WINDOW=1 \
  "$ACTIVE_SVC" \
  python scripts/expand-contract.py --phase contract
