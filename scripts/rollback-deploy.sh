#!/usr/bin/env bash
# Roll back the last deploy: bring the other color up on its :previous image
# (tagged by scripts/vps-deploy.sh before it built the new image), wait for
# /health, then flip the nginx upstream and the leader file to it.
#
# Target: under 30 s (image is already on the host, no build).
#
# Usage: scripts/rollback-deploy.sh
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/twitch-telegram-bot}"
COMPOSE_FILE="${COMPOSE_FILE:-compose.vps.yml}"

cd "$APP_DIR"

# shellcheck source=scripts/bot-color.sh
source "$APP_DIR/scripts/bot-color.sh"

START_AT="$(date +%s)"

ACTIVE_COLOR="$(bot_read_active_color)"
ROLLBACK_COLOR="$(bot_other_color "$ACTIVE_COLOR")"
ACTIVE_SVC="$(bot_service_for_color "$ACTIVE_COLOR")"
ROLLBACK_SVC="$(bot_service_for_color "$ROLLBACK_COLOR")"
ROLLBACK_PORT="$(bot_port_for_color "$ROLLBACK_COLOR")"
ROLLBACK_IMAGE="twitch-telegram-bot-${ROLLBACK_SVC}:previous"
ROLLBACK_TARGET="${ROLLBACK_IMAGE%:*}:latest"

echo "rollback: active=${ACTIVE_COLOR} → target=${ROLLBACK_COLOR}(:${ROLLBACK_PORT})"

if ! docker image inspect "$ROLLBACK_IMAGE" >/dev/null 2>&1; then
  echo "ERROR: rollback image $ROLLBACK_IMAGE is missing on this host; cannot roll back" >&2
  exit 1
fi

# Both colors run with BOT_ROLE=active; /data/bot_leader_color gates JobQueue.
# The leader file still names the current active color, so the rolled-back
# container starts as a non-leader until the flip below.
export BOT_BLUE_ROLE=active
export BOT_GREEN_ROLE=active

docker tag "$ROLLBACK_IMAGE" "$ROLLBACK_TARGET"
docker compose -f "$COMPOSE_FILE" up -d --no-deps --force-recreate "$ROLLBACK_SVC"

if ! bash scripts/wait-bot-health.sh "http://127.0.0.1:${ROLLBACK_PORT}/health"; then
  echo "ERROR: rollback ${ROLLBACK_COLOR} failed /health; production stays on ${ACTIVE_COLOR}" >&2
  docker compose -f "$COMPOSE_FILE" logs --tail=80 "$ROLLBACK_SVC" || true
  docker compose -f "$COMPOSE_FILE" stop "$ROLLBACK_SVC" || true
  exit 1
fi

# Same order as deploy: public traffic moves first, old jobs stop, then the
# new leader is named.
bot_write_nginx_upstream "$ROLLBACK_COLOR"
docker compose -f "$COMPOSE_FILE" stop "$ACTIVE_SVC" || true
bot_write_leader_file "$ROLLBACK_COLOR" "$ROLLBACK_SVC"
bot_write_active_color "$ROLLBACK_COLOR"

ELAPSED=$(( $(date +%s) - START_AT ))
echo "rollback: done in ${ELAPSED}s; active=${ROLLBACK_COLOR} image=${ROLLBACK_IMAGE}"
