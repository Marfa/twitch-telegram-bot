#!/usr/bin/env bash
# Nightly Ghost dump: MySQL (ghost_twitchbot + sibling DBs) and content volume.
# Keeps files for at most KEEP_DAYS days and at most KEEP_COUNT copies of each kind.
# Failures emit PostHog ops_job_failed (via scripts/posthog-ops-event.py) when the bot is up.
set -euo pipefail

GHOST_DIR="${GHOST_DIR:-/opt/ghost-twitchbot}"
COMPOSE_FILE="${COMPOSE_FILE:-compose.yml}"
APP_DIR="${APP_DIR:-/opt/twitch-telegram-bot}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/ghost-twitchbot}"
KEEP_DAYS="${KEEP_DAYS:-7}"
KEEP_COUNT="${KEEP_COUNT:-7}"
ENV_FILE="${ENV_FILE:-$GHOST_DIR/.env}"
STAMP="$(date -u +%Y%m%d-%H%M%S)"
SQL_OUT="$BACKUP_DIR/ghost-db-${STAMP}.sql.gz"
CONTENT_OUT="$BACKUP_DIR/ghost-content-${STAMP}.tar.gz"
JOB_NAME="ghost_backup"

_ops_posthog() {
  local status="$1" reason="${2:-}" code="${3:-0}"
  local py="$APP_DIR/scripts/posthog-ops-event.py"
  [[ -f "$py" ]] || return 0
  (
    cd "$APP_DIR"
    if docker compose -f compose.vps.yml exec -T bot \
      python scripts/posthog-ops-event.py \
      --job "$JOB_NAME" --status "$status" --reason "$reason" --exit-code "$code"
    then
      return 0
    fi
    python3 "$py" \
      --job "$JOB_NAME" --status "$status" --reason "$reason" --exit-code "$code" \
      --env-file "$APP_DIR/.env" || true
  ) >/dev/null 2>&1 || true
}

_on_err() {
  local ec=$?
  _ops_posthog failed "exit_${ec}" "$ec"
  exit "$ec"
}
trap _on_err ERR

_env_get() {
  local key="$1"
  grep -E "^[[:space:]]*${key}=" "$ENV_FILE" \
    | tail -n1 \
    | sed -e "s/^[[:space:]]*${key}=//" -e 's/^["'\'']//' -e 's/["'\'']$//' \
    | tr -d '\r'
}

_prune() {
  local pattern="$1"
  # Drop anything older than KEEP_DAYS, then keep only the newest KEEP_COUNT.
  find "$BACKUP_DIR" -maxdepth 1 -type f -name "$pattern" -mtime +"$((KEEP_DAYS - 1))" -delete
  mapfile -t old < <(ls -1t "$BACKUP_DIR"/$pattern 2>/dev/null | tail -n +"$((KEEP_COUNT + 1))" || true)
  if ((${#old[@]} > 0)); then
    rm -f "${old[@]}"
  fi
}

if [[ ! -d "$GHOST_DIR" ]]; then
  echo "error: missing $GHOST_DIR" >&2
  exit 1
fi
if [[ ! -f "$ENV_FILE" ]]; then
  echo "error: missing $ENV_FILE" >&2
  exit 1
fi

MYSQL_ROOT_PASSWORD="$(_env_get MYSQL_ROOT_PASSWORD)"
if [[ -z "$MYSQL_ROOT_PASSWORD" ]]; then
  echo "error: MYSQL_ROOT_PASSWORD unset in $ENV_FILE" >&2
  exit 1
fi

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
cd "$GHOST_DIR"

docker compose -f "$COMPOSE_FILE" exec -T -e MYSQL_PWD="$MYSQL_ROOT_PASSWORD" db \
  mysqldump -uroot --single-transaction --routines --triggers --events \
  --databases ghost_twitchbot ghost_themarfa_ru ghost_themarfa_en \
  | gzip -c >"$SQL_OUT.tmp"
mv -f "$SQL_OUT.tmp" "$SQL_OUT"

ghost_cid="$(docker compose -f "$COMPOSE_FILE" ps -q ghost)"
if [[ -z "$ghost_cid" ]]; then
  echo "error: ghost container is not running" >&2
  exit 1
fi
docker compose -f "$COMPOSE_FILE" exec -T ghost \
  tar -czf - -C /var/lib/ghost/content . >"$CONTENT_OUT.tmp"
mv -f "$CONTENT_OUT.tmp" "$CONTENT_OUT"

_prune 'ghost-db-*.sql.gz'
_prune 'ghost-content-*.tar.gz'

trap - ERR
_ops_posthog ok "" 0
echo "backup ok: $SQL_OUT ($(du -h "$SQL_OUT" | awk '{print $1}')), $CONTENT_OUT ($(du -h "$CONTENT_OUT" | awk '{print $1}'))"
