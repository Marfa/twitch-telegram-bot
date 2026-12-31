#!/usr/bin/env bash
# Deploy / update the bot on the VPS from the local git checkout.
# Expected layout: /opt/twitch-telegram-bot with compose.vps.yml and .env
#
# If only assets/ changed since the last successful deploy, copy gallery/blog
# images into the running bot and /opt/twitchbot-site (no image rebuild).
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/twitch-telegram-bot}"
COMPOSE_FILE="${COMPOSE_FILE:-compose.vps.yml}"
BRANCH="${DEPLOY_BRANCH:-main}"
DEPLOY_SHA_FILE="${DEPLOY_SHA_FILE:-$APP_DIR/.deploy-sha}"

cd "$APP_DIR"

if [[ ! -f .env ]]; then
  echo "ERROR: $APP_DIR/.env is missing" >&2
  exit 1
fi

# Keep secrets across hard reset
cp -a .env /tmp/twitch-telegram-bot.env.bak

PREV_SHA=""
if [[ -f "$DEPLOY_SHA_FILE" ]]; then
  PREV_SHA="$(tr -d '[:space:]' <"$DEPLOY_SHA_FILE" || true)"
fi

git fetch --prune origin
git checkout "$BRANCH"
git reset --hard "origin/$BRANCH"

cp -a /tmp/twitch-telegram-bot.env.bak .env
rm -f /tmp/twitch-telegram-bot.env.bak

NEW_SHA="$(git rev-parse HEAD)"

mark_deployed() {
  printf '%s\n' "$NEW_SHA" >"$DEPLOY_SHA_FILE"
}

classify_mode() {
  local mode
  if [[ -z "$PREV_SHA" ]]; then
    echo "full"
    return 0
  fi
  if [[ "$PREV_SHA" == "$NEW_SHA" ]]; then
    echo "noop"
    return 0
  fi
  if ! git cat-file -e "${PREV_SHA}^{commit}" 2>/dev/null; then
    echo "full"
    return 0
  fi
  mapfile -t _changed < <(git diff --name-only "$PREV_SHA" "$NEW_SHA")
  if [[ ${#_changed[@]} -eq 0 ]]; then
    echo "noop"
    return 0
  fi
  mode="$(python3 scripts/classify_deploy_paths.py "${_changed[@]}")"
  echo "$mode"
}

# One-shot: typo POSHTOG_API_KEY_PERSONAL on VPS → POSTHOG_API_KEY_PERSONAL
if grep -q '^POSHTOG_API_KEY_PERSONAL=' .env; then
  if grep -qE '^POSTHOG_API_KEY_PERSONAL=.+' .env; then
    sed -i '/^POSHTOG_API_KEY_PERSONAL=/d' .env
  else
    sed -i '/^POSTHOG_API_KEY_PERSONAL=/d' .env
    sed -i 's/^POSHTOG_API_KEY_PERSONAL=/POSTHOG_API_KEY_PERSONAL=/' .env
  fi
  echo "env: POSHTOG_API_KEY_PERSONAL → POSTHOG_API_KEY_PERSONAL"
fi

# Production product flags (source defaults are off / OSS-free).
_ensure_env_flag() {
  local key="$1" val="$2"
  local quiet="${3:-}"
  if grep -q "^${key}=" .env; then
    sed -i "s|^${key}=.*|${key}=${val}|" .env
  else
    printf '\n%s=%s\n' "$key" "$val" >> .env
  fi
  if [[ "$quiet" == "quiet" ]]; then
    echo "env: ${key}=<set>"
  else
    echo "env: ${key}=${val}"
  fi
}
_ensure_env_flag ENABLE_PREMIUM 1
_ensure_env_flag ENABLE_HELP 1
_ensure_env_flag ENABLE_PARTNER 1
_ensure_env_flag TELEGRAM_MODE webhook
# Stable webhook/persist secret (shared by both colors + deploy flush).
if ! grep -qE '^TELEGRAM_WEBHOOK_SECRET=.+' .env; then
  _wh_secret="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  _ensure_env_flag TELEGRAM_WEBHOOK_SECRET "$_wh_secret" quiet
fi

DEPLOY_MODE="$(classify_mode)"
echo "deploy: mode=${DEPLOY_MODE} prev=${PREV_SHA:-none} new=${NEW_SHA}"

# shellcheck source=scripts/bot-color.sh
source "$APP_DIR/scripts/bot-color.sh"

wait_bot_health() {
  local url="${1:-}"
  if [[ -z "$url" ]]; then
    local color port
    color="$(bot_read_active_color)"
    port="$(bot_port_for_color "$color")"
    url="http://127.0.0.1:${port}/health"
  fi
  bash scripts/wait-bot-health.sh "$url"
}

sync_site_into_bot() {
  local color svc ctr port
  color="$(bot_read_active_color)"
  svc="$(bot_service_for_color "$color")"
  port="$(bot_port_for_color "$color")"
  ctr="$(docker compose -f "$COMPOSE_FILE" ps -q "$svc" 2>/dev/null || true)"
  if [[ -z "$ctr" ]]; then
    # Legacy single-service name during first blue/green migrate.
    ctr="$(docker compose -f "$COMPOSE_FILE" ps -q bot 2>/dev/null || true)"
    port=8080
  fi
  if [[ -z "$ctr" ]]; then
    echo "deploy: bot container not running" >&2
    return 1
  fi
  if ! wait_bot_health "http://127.0.0.1:${port}/health"; then
    echo "deploy: bot /health not ready before site sync" >&2
    return 1
  fi
  # Public landing/guide/assets are nginx → /opt/twitchbot-site.
  # Keep a copy of blog/gallery images there so Ghost hotlinks stay live.
  if [[ -d assets && -d /opt/twitchbot-site ]]; then
    mkdir -p /opt/twitchbot-site/assets
    cp -a assets/. /opt/twitchbot-site/assets/
  fi
  if [[ -d assets ]]; then
    docker cp assets/. "${ctr}:/app/assets/"
  fi
  if ! wait_bot_health "http://127.0.0.1:${port}/health"; then
    echo "deploy: bot /health not ready after asset sync" >&2
    return 1
  fi
  return 0
}

if [[ "$DEPLOY_MODE" == "noop" ]]; then
  echo "deploy: already at ${NEW_SHA}; nothing to do"
  mark_deployed
  exit 0
fi

if [[ "$DEPLOY_MODE" == "site" ]]; then
  if sync_site_into_bot; then
    echo "deploy: site-only sync ok (bot not recreated)"
    docker compose -f "$COMPOSE_FILE" ps
    mark_deployed
    exit 0
  fi
  echo "deploy: site-only sync failed; falling back to full recreate" >&2
fi

# Dump 17→18 / 18→19 before compose up. Each script's --check-needed says whether
# an upgrade is still pending; a pending one runs inside the one maintenance
# window, which stops the bot for the dump and recreates the previous bot when the
# script exits nonzero. A database already on the target major opens no window, so
# a steady-state deploy does not restart the bot for nothing.
run_pg_upgrade() {
  local script="$1"
  [[ -f "$script" ]] || return 0
  if ! bash "$script" --check-needed; then
    echo "deploy: $script: database is already on the target major; no window"
    return 0
  fi
  if [[ ! -f scripts/bot-maintenance.sh ]]; then
    echo "ERROR: $script needs scripts/bot-maintenance.sh; refusing to stop the bot without a maintenance window" >&2
    return 1
  fi
  bash scripts/bot-maintenance.sh -- bash "$script"
}
run_pg_upgrade scripts/pg-upgrade-to-18.sh
run_pg_upgrade scripts/pg-upgrade-to-19.sh

# Build-first: image is compiled while the old bot container still runs;
# then only bot is recreated (~5–15s gap vs stopping during the whole build).
wait_db() {
  local i
  for i in $(seq 1 30); do
    if docker compose -f "$COMPOSE_FILE" exec -T db pg_isready -U bot -d bot >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
  done
  echo "ERROR: db not ready after 60s" >&2
  return 1
}

docker compose -f "$COMPOSE_FILE" up -d db
wait_db

# ASR sidecar is independent of blue/green cutover. First start downloads
# GigaAM + tinylid into asr-models; bot falls back to Groq Whisper if it is down.
if docker compose -f "$COMPOSE_FILE" config --services | grep -qx asr; then
  echo "deploy: building/starting asr sidecar"
  docker compose -f "$COMPOSE_FILE" build asr
  docker compose -f "$COMPOSE_FILE" up -d --no-deps asr
  asr_ok=0
  for i in $(seq 1 90); do
    if docker compose -f "$COMPOSE_FILE" exec -T asr python -c \
      "import urllib.request; b=urllib.request.urlopen('http://127.0.0.1:8090/health', timeout=4).read(); assert b==b'ok'" \
      >/dev/null 2>&1; then
      asr_ok=1
      break
    fi
    sleep 5
  done
  if [[ "$asr_ok" == "1" ]]; then
    echo "deploy: asr sidecar healthy"
  else
    echo "WARNING: asr sidecar /health not ready; AI clips keep Groq Whisper fallback" >&2
    docker compose -f "$COMPOSE_FILE" logs --tail=40 asr || true
  fi
fi

# Install nginx upstream include once (vhost must proxy_pass http://twitchbot_backend).
if [[ -f deploy/nginx/twitchbot-upstream.conf ]] && [[ -d /etc/nginx/conf.d ]]; then
  if [[ ! -f "$NGINX_UPSTREAM_CONF" ]]; then
    install -m 644 deploy/nginx/twitchbot-upstream.conf "$NGINX_UPSTREAM_CONF"
  fi
  if [[ -f deploy/nginx/twitchbot.games.conf ]]; then
    # Best-effort refresh of the sample vhost when it already uses the upstream name.
    if grep -q 'twitchbot_backend' /etc/nginx/sites-available/twitchbot 2>/dev/null; then
      :
    elif [[ -f /etc/nginx/sites-available/twitchbot ]]; then
      echo "deploy: tip — update sites-available/twitchbot to proxy_pass http://twitchbot_backend (see deploy/nginx/twitchbot.games.conf)" >&2
    fi
  fi
fi

ACTIVE_COLOR="$(bot_read_active_color)"
IDLE_COLOR="$(bot_other_color "$ACTIVE_COLOR")"
ACTIVE_SVC="$(bot_service_for_color "$ACTIVE_COLOR")"
IDLE_SVC="$(bot_service_for_color "$IDLE_COLOR")"
ACTIVE_PORT="$(bot_port_for_color "$ACTIVE_COLOR")"
IDLE_PORT="$(bot_port_for_color "$IDLE_COLOR")"
echo "deploy: active=${ACTIVE_COLOR}(:${ACTIVE_PORT}) idle=${IDLE_COLOR}(:${IDLE_PORT})"

# Stop legacy single `bot` service if present (first migrate to blue/green).
if docker compose -f "$COMPOSE_FILE" ps -q bot 2>/dev/null | grep -q .; then
  echo "deploy: migrating legacy service bot → bot-blue (active)"
  docker compose -f "$COMPOSE_FILE" stop bot || true
  docker compose -f "$COMPOSE_FILE" rm -f bot || true
  ACTIVE_COLOR=blue
  IDLE_COLOR=green
  ACTIVE_SVC=bot-blue
  IDLE_SVC=bot-green
  ACTIVE_PORT=8080
  IDLE_PORT="$(bot_port_for_color green)"
  bot_write_active_color blue
fi

# Snapshot the running active image for rollback.
BOT_CTR="$(docker compose -f "$COMPOSE_FILE" ps -q "$ACTIVE_SVC" 2>/dev/null || true)"
PREV_IMAGE_ID=""
PREV_IMAGE_REF=""
BOT_IMAGE_REF="twitch-telegram-bot-${ACTIVE_SVC}:latest"
if [[ -n "${BOT_CTR}" ]]; then
  PREV_IMAGE_ID="$(docker inspect -f '{{.Image}}' "$BOT_CTR" 2>/dev/null || true)"
  BOT_IMAGE_REF="$(docker inspect -f '{{.Config.Image}}' "$BOT_CTR" 2>/dev/null || echo "$BOT_IMAGE_REF")"
  case "$BOT_IMAGE_REF" in
    *:*) ;;
    *) BOT_IMAGE_REF="${BOT_IMAGE_REF}:latest" ;;
  esac
fi

if [[ -n "$PREV_IMAGE_ID" ]]; then
  PREV_IMAGE_REF="${BOT_IMAGE_REF%:*}:previous"
  if ! docker tag "$PREV_IMAGE_ID" "$PREV_IMAGE_REF" 2>/dev/null; then
    if docker image inspect "$PREV_IMAGE_REF" >/dev/null 2>&1; then
      PREV_IMAGE_ID="$(docker image inspect -f '{{.Id}}' "$PREV_IMAGE_REF" 2>/dev/null || true)"
      echo "WARNING: running bot image is gone; using $PREV_IMAGE_REF from an earlier deploy as the rollback image" >&2
    else
      echo "ERROR: the running bot image $PREV_IMAGE_ID is gone and $PREV_IMAGE_REF is not tagged on this host" >&2
      echo "ERROR: refusing to deploy without a rollback image; the running bot is unchanged" >&2
      exit 1
    fi
  fi
  echo "deploy: rollback image $PREV_IMAGE_REF = $PREV_IMAGE_ID"
fi

# Build both colors while active still serves traffic.
docker compose -f "$COMPOSE_FILE" build bot-blue bot-green

DEPLOY_GAP_START="$(date +%s)"

# Both colors run with BOT_ROLE=active; /data/bot_leader_color gates JobQueue.
export BOT_BLUE_ROLE=active
export BOT_GREEN_ROLE=active

# Ensure active is up (steady state / first boot) and owns the leader file.
docker compose -f "$COMPOSE_FILE" up -d --no-deps --remove-orphans "$ACTIVE_SVC"
bot_write_leader_file "$ACTIVE_COLOR" "$ACTIVE_SVC"

# Idle: new image, wait /health while active still leads jobs + nginx.
docker compose -f "$COMPOSE_FILE" up -d --no-deps --force-recreate "$IDLE_SVC"

if ! wait_bot_health "http://127.0.0.1:${IDLE_PORT}/health"; then
  echo "WARNING: idle ${IDLE_COLOR} /health failed; leaving active=${ACTIVE_COLOR}" >&2
  docker compose -f "$COMPOSE_FILE" logs --tail=80 "$IDLE_SVC" || true
  docker compose -f "$COMPOSE_FILE" stop "$IDLE_SVC" || true
  exit 1
fi

# Phase 3 — expand/contract migrations. The guard runs on the host (no DB):
# destructive SQL in an @expand phase is refused before traffic moves.
# @expand runs on the idle color: additive only, the old color keeps running.
# Pending @contract migrations wait for the maintenance window after cutover.
MIGRATIONS_CONTRACT_PENDING=0
if [[ -f scripts/expand-contract.py ]] && [[ -d db/migrations ]]; then
  if ! python3 scripts/expand-contract.py --guard; then
    echo "ERROR: db/migrations has unsafe SQL in an @expand phase; move it under '-- @contract'" >&2
    docker compose -f "$COMPOSE_FILE" stop "$IDLE_SVC" || true
    exit 1
  fi
  if ! docker compose -f "$COMPOSE_FILE" exec -T "$IDLE_SVC" \
    python scripts/expand-contract.py --phase expand; then
    echo "ERROR: expand migrations failed on idle ${IDLE_COLOR}; leaving active=${ACTIVE_COLOR}" >&2
    docker compose -f "$COMPOSE_FILE" logs --tail=80 "$IDLE_SVC" || true
    docker compose -f "$COMPOSE_FILE" stop "$IDLE_SVC" || true
    exit 1
  fi
  # exit 0 = a contract migration is pending (pg-upgrade style --check-needed)
  if docker compose -f "$COMPOSE_FILE" exec -T "$IDLE_SVC" \
    python scripts/expand-contract.py --check-needed contract; then
    MIGRATIONS_CONTRACT_PENDING=1
  fi
fi

# Persistence handoff: reject new Telegram updates on active, finish every
# accepted update, then flush. Any failure before cutover reopens active intake.
PERSISTENCE_DRAINED=0
LEGACY_ACTIVE_STOPPED=0
restore_active_persistence_intake() {
  local rc=$?
  trap - EXIT
  if [[ "$LEGACY_ACTIVE_STOPPED" == "1" ]]; then
    echo "deploy: restoring old active container ${ACTIVE_SVC}" >&2
    if docker compose -f "$COMPOSE_FILE" start "$ACTIVE_SVC" \
      && wait_bot_health "http://127.0.0.1:${ACTIVE_PORT}/health"; then
      bot_write_nginx_upstream "$ACTIVE_COLOR"
      bot_write_active_color "$ACTIVE_COLOR"
    else
      echo "ERROR: failed to restore old active ${ACTIVE_SVC}" >&2
    fi
  fi
  if [[ "$PERSISTENCE_DRAINED" == "1" ]]; then
    echo "deploy: restoring Telegram intake on active :${ACTIVE_PORT}" >&2
    bot_resume_persistence "$ACTIVE_PORT" || true
  fi
  exit "$rc"
}
trap restore_active_persistence_intake EXIT

PERSISTENCE_DRAINED=1
if bot_handoff_persistence "$ACTIVE_PORT"; then
  echo "deploy: persistence drained and flushed on active :${ACTIVE_PORT}"
else
  handoff_rc=$?
  if [[ "$handoff_rc" -eq 3 ]]; then
    # A pre-drain image cannot reject new webhook work after a final HTTP flush.
    # Point nginx at the stopped idle color, then let old active drain and flush
    # during shutdown. This one transition has a bounded 502 window.
    PERSISTENCE_DRAINED=0
    LEGACY_ACTIVE_STOPPED=1
    echo "warning: active has no drain endpoint; using stop-and-reload cutover" >&2
    docker compose -f "$COMPOSE_FILE" stop "$IDLE_SVC"
    bot_write_nginx_upstream "$IDLE_COLOR"
    docker compose -f "$COMPOSE_FILE" stop --timeout 65 "$ACTIVE_SVC"
  else
    echo "ERROR: persistence handoff failed; leaving active unchanged" >&2
    exit 1
  fi
fi

docker compose -f "$COMPOSE_FILE" up -d --no-deps --force-recreate "$IDLE_SVC"
if ! wait_bot_health "http://127.0.0.1:${IDLE_PORT}/health"; then
  echo "WARNING: idle recreate after persistence handoff failed health" >&2
  docker compose -f "$COMPOSE_FILE" stop "$IDLE_SVC" || true
  exit 1
fi

# Nginx cutover → idle becomes public. Stop the old color before it loses
# leadership so mixed-version and restored jobs never run on both colors.
bot_write_nginx_upstream "$IDLE_COLOR"
PERSISTENCE_DRAINED=0
LEGACY_ACTIVE_STOPPED=0
CUTOVER_AT="$(date +%s)"
docker compose -f "$COMPOSE_FILE" stop "$ACTIVE_SVC"
bot_write_leader_file "$IDLE_COLOR" "$IDLE_SVC"
bot_write_active_color "$IDLE_COLOR"
NEW_ACTIVE="$IDLE_COLOR"
NEW_ACTIVE_SVC="$IDLE_SVC"
NEW_ACTIVE_PORT="$IDLE_PORT"

DEPLOY_GAP_MS=$(( (CUTOVER_AT - DEPLOY_GAP_START) * 1000 ))
echo "deploy: cutover to ${NEW_ACTIVE} deploy_gap_ms=${DEPLOY_GAP_MS} (build→nginx flip)"

# Best-effort PostHog ops event (never fails the deploy).
if [[ -f scripts/posthog-ops-event.py ]]; then
  docker compose -f "$COMPOSE_FILE" exec -T "$NEW_ACTIVE_SVC" \
    python scripts/posthog-ops-event.py --job deploy_cutover --status ok \
    --reason "deploy_gap_ms=${DEPLOY_GAP_MS} color=${NEW_ACTIVE}" \
    >/dev/null 2>&1 || true
fi

# Host uses /etc/cron.d for nightly dump + Aiven DR. Ubuntu images may ship
# without the cron package — without the daemon those files never run and
# PostHog never sees ops_job_* (silence ≠ healthy).
if ! command -v cron >/dev/null 2>&1 || ! systemctl is-active --quiet cron 2>/dev/null; then
  if command -v apt-get >/dev/null 2>&1; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq cron
  fi
  systemctl enable --now cron 2>/dev/null || service cron start 2>/dev/null || true
fi
if ! systemctl is-active --quiet cron 2>/dev/null; then
  echo "warning: cron is not active; nightly pg-backup / pg-sync-aiven / ghost-backup will not run" >&2
fi

# Nightly Postgres dump (7 newest files under /var/backups/twitch-telegram-bot)
if [[ -f scripts/pg-backup.sh ]]; then
  install -m 755 scripts/pg-backup.sh /usr/local/sbin/twitch-telegram-bot-pg-backup
  cat >/etc/cron.d/twitch-telegram-bot-pg-backup <<EOF
# Nightly dump of twitch-telegram-bot Postgres (keep 7)
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
0 3 * * * root APP_DIR=$APP_DIR /usr/local/sbin/twitch-telegram-bot-pg-backup >>/var/log/twitch-telegram-bot-pg-backup.log 2>&1
EOF
  chmod 644 /etc/cron.d/twitch-telegram-bot-pg-backup
fi

# Nightly restore of newest dump into Aiven (cold DR; needs AIVEN_DATABASE_URL in .env)
if [[ -f scripts/pg-sync-aiven.sh ]]; then
  install -m 755 scripts/pg-sync-aiven.sh /usr/local/sbin/twitch-telegram-bot-pg-sync-aiven
  cat >/etc/cron.d/twitch-telegram-bot-pg-sync-aiven <<EOF
# Nightly DR sync: VPS dump → Aiven (after pg-backup)
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
15 3 * * * root APP_DIR=$APP_DIR /usr/local/sbin/twitch-telegram-bot-pg-sync-aiven >>/var/log/twitch-telegram-bot-pg-sync-aiven.log 2>&1
EOF
  chmod 644 /etc/cron.d/twitch-telegram-bot-pg-sync-aiven
fi

# Nightly Ghost dump (MySQL + content; keep ≤7 days)
GHOST_DIR="${GHOST_DIR:-/opt/ghost-twitchbot}"
if [[ -f scripts/ghost-backup.sh && -d "$GHOST_DIR" ]]; then
  install -m 755 scripts/ghost-backup.sh /usr/local/sbin/ghost-twitchbot-backup
  cat >/etc/cron.d/ghost-twitchbot-backup <<EOF
# Nightly dump of Ghost MySQL + content (keep 7 days)
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
30 3 * * * root GHOST_DIR=$GHOST_DIR APP_DIR=$APP_DIR /usr/local/sbin/ghost-twitchbot-backup >>/var/log/ghost-twitchbot-backup.log 2>&1
EOF
  chmod 644 /etc/cron.d/ghost-twitchbot-backup
fi

# Contract migrations (destructive) need the bot stopped: one maintenance
# window, after the cutover, so a failed deploy never contracts the schema.
if [[ "$MIGRATIONS_CONTRACT_PENDING" == "1" ]]; then
  if [[ -f scripts/run-contract-migrations.sh ]] && [[ -f scripts/bot-maintenance.sh ]]; then
    echo "deploy: pending contract migrations; opening the maintenance window"
    bash scripts/bot-maintenance.sh -- bash scripts/run-contract-migrations.sh
  else
    echo "WARNING: pending @contract migrations but no scripts/run-contract-migrations.sh or scripts/bot-maintenance.sh" >&2
    echo "WARNING: run scripts/expand-contract.py --phase contract inside a maintenance window" >&2
  fi
fi

echo "health: ok"
if [[ -f scripts/migrate-import-template.py ]]; then
  echo "migration: running import/sync template update..."
  docker compose -f "$COMPOSE_FILE" exec -T "$NEW_ACTIVE_SVC" python scripts/migrate-import-template.py
fi
docker compose -f "$COMPOSE_FILE" ps
mark_deployed
exit 0
