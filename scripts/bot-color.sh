# shellcheck shell=bash
# Blue/green helpers for compose.vps.yml (bot-blue :8080, bot-green :8088).
# Source from deploy / maintenance scripts after APP_DIR / COMPOSE_FILE are set.

ACTIVE_COLOR_FILE="${ACTIVE_COLOR_FILE:-$APP_DIR/.deploy-active-color}"
NGINX_UPSTREAM_CONF="${NGINX_UPSTREAM_CONF:-/etc/nginx/conf.d/twitchbot-upstream.conf}"

bot_other_color() {
  case "$1" in
    blue) echo green ;;
    green) echo blue ;;
    *) echo blue ;;
  esac
}

bot_port_for_color() {
  case "$1" in
    green) echo 8088 ;;
    *) echo 8080 ;;
  esac
}

bot_service_for_color() {
  echo "bot-$1"
}

bot_read_active_color() {
  local c=""
  if [[ -f "$ACTIVE_COLOR_FILE" ]]; then
    c="$(tr -d '[:space:]' <"$ACTIVE_COLOR_FILE" || true)"
  fi
  case "$c" in
    blue|green) echo "$c" ;;
    *)
      # Migrate from legacy single `bot` service → blue.
      if docker compose -f "$COMPOSE_FILE" ps -q bot 2>/dev/null | grep -q .; then
        echo blue
      elif docker compose -f "$COMPOSE_FILE" ps -q bot-green 2>/dev/null | grep -q .; then
        # Prefer whichever answers /health as ok.
        if curl -fsS --max-time 2 "http://127.0.0.1:$(bot_port_for_color green)/health" >/dev/null 2>&1; then
          echo green
        else
          echo blue
        fi
      else
        echo blue
      fi
      ;;
  esac
}

bot_write_active_color() {
  printf '%s\n' "$1" >"$ACTIVE_COLOR_FILE"
}

bot_write_leader_file() {
  # Shared volume path inside containers is /data/bot_leader_color.
  # On the host we write via the active/idle container.
  local color="$1"
  local svc="$2"
  docker compose -f "$COMPOSE_FILE" exec -T "$svc" \
    sh -c "printf '%s\\n' '$color' > /data/bot_leader_color" 2>/dev/null \
    || echo "warning: could not write bot_leader_color=$color via $svc" >&2
}

bot_write_nginx_upstream() {
  local color="$1"
  local port
  port="$(bot_port_for_color "$color")"
  local tmp
  tmp="$(mktemp)"
  cat >"$tmp" <<EOF
# Managed by scripts/vps-deploy.sh — active color=${color}
upstream twitchbot_backend {
    server 127.0.0.1:${port};
    keepalive 8;
}
EOF
  if [[ -d "$(dirname "$NGINX_UPSTREAM_CONF")" ]]; then
    install -m 644 "$tmp" "$NGINX_UPSTREAM_CONF"
    if command -v nginx >/dev/null 2>&1; then
      nginx -t && nginx -s reload
    fi
  else
    echo "warning: nginx conf.d missing; upstream not installed ($NGINX_UPSTREAM_CONF)" >&2
  fi
  rm -f "$tmp"
}

bot_persist_token() {
  # Prefer TELEGRAM_WEBHOOK_SECRET from .env; fallback empty (caller skips flush).
  if [[ -f "$APP_DIR/.env" ]]; then
    # shellcheck disable=SC1091
    set -a
    # Only pull the one key without sourcing whole secrets into the shell log.
    local line
    line="$(grep -E '^TELEGRAM_WEBHOOK_SECRET=' "$APP_DIR/.env" | tail -n1 || true)"
    if [[ -n "$line" ]]; then
      echo "${line#TELEGRAM_WEBHOOK_SECRET=}" | sed 's/^"//;s/"$//;s/^'\''//;s/'\''$//'
      return 0
    fi
  fi
  echo ""
}

bot_flush_persistence() {
  local port="$1"
  local token
  token="$(bot_persist_token)"
  if [[ -z "$token" ]]; then
    echo "deploy: TELEGRAM_WEBHOOK_SECRET unset; skip persistence flush" >&2
    return 0
  fi
  curl -fsS --max-time 25 \
    -X POST \
    -H "X-Persist-Token: ${token}" \
    "http://127.0.0.1:${port}/internal/persistence/flush" \
    >/dev/null
}


# Print only the HTTP status for a persistence operation. The shared secret stays
# in the request header, matching bot_flush_persistence above.
_bot_persistence_status() {
  local port="$1" operation="$2" token
  token="$(bot_persist_token)"
  if [[ -z "$token" ]]; then
    echo "deploy: TELEGRAM_WEBHOOK_SECRET unset; cannot drain persistence" >&2
    return 1
  fi
  curl -sS --max-time 30 -o /dev/null -w '%{http_code}' \
    -X POST \
    -H "X-Persist-Token: ${token}" \
    "http://127.0.0.1:${port}/internal/persistence/${operation}"
}

bot_handoff_persistence() {
  local status
  status="$(_bot_persistence_status "$1" handoff || true)"
  case "$status" in
    200) return 0 ;;
    404) return 3 ;; # One-transition deploy from the pre-drain image.
    *)
      echo "deploy: persistence handoff failed with HTTP ${status:-unknown}" >&2
      return 1
      ;;
  esac
}

bot_resume_persistence() {
  local status
  status="$(_bot_persistence_status "$1" resume || true)"
  if [[ "$status" != "200" ]]; then
    echo "WARNING: persistence intake resume failed with HTTP ${status:-unknown}" >&2
    return 1
  fi
}
