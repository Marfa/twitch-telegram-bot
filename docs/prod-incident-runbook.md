# Prod incident runbook (без Polylane)

Канонический путь для агента и человека, когда Free Polylane без кредитов / MCP недоступен.
Цель: **инфра и прод-сбои** — detect → evidence → fix PR. Не ждать Polylane autofix.

## Сигналы (что считать «что-то сломалось»)

| Сигнал | Откуда | Что значит |
|---|---|---|
| `twitchbot.games` DOWN | PingZen / https://pingzen.dev/status/twitchbot | Бот/origin недоступен |
| `/health/c/<name>` DOWN | PingZen component monitors | Зависимость или probe деградировал (Helix, DB, Telegram, …) |
| Admin DM PostHog issue | webhook `/hooks/posthog-issues` | Error Tracking: created / reopened / spiking |
| Admin DM Inbox report | `poll_posthog_inbox_reports` | PostHog Inbox нашёл отчёт |
| `ops_job_failed` | PostHog events | Cron ops (pg-backup, Aiven DR, …) упал |
| Actions deploy red / 502 | GitHub Actions + `/health` | Полудеплой / crash-loop |

Не смешивать: PingZen **maintenance window** на плановый recreate — не инцидент.

## Порядок (всегда)

1. **Классифицировать** — bot-wide (`/health`) vs component (`/health/c/*`) vs app exception (PostHog) vs ops job.
2. **Снять evidence** (ниже по типу) — не править код вслепую.
3. **Починить** минимальным diff / VPS hotfix по существующим rules (PingZen window, GitHub status gate, `vps-db`).
4. **Подтвердить** — monitor UP или issue resolved; `/health` ok.
5. **PR** — только если нужна смена в репо; иначе заметка в чат «hotfixed on VPS, follow-up commit: …».

Polylane: **не блокер**. MCP-чтение Issues ок, если сервер жив; autofix/credits не ждать. Если кредиты кончились — этот runbook SoR.

## A. Bot / origin DOWN (`/health`)

1. Публично: `curl -sS -o /dev/null -w '%{http_code}\n' https://twitchbot.games/health` (ожидаем 200 + body ok).
2. PingZen: `list_monitors` / status page — не в maintenance ли окно.
3. VPS: `docker compose -f compose.vps.yml ps` и `logs --tail=80 bot` (SSH / HostKey). Не ждать зелёный Actions при 502.
4. Типичные ветки: crash-loop → логи + hotfix/rollback; half-deploy → [`github-status-before-push.mdc`](../.cursor/rules/github-status-before-push.mdc); диск/DB → `/health/c/db`.
5. После UP: не ресендить live-алерты «на всякий случай» — сначала `alert_history` / `alert_delivery_log` через `vps-db`.

## B. Component DOWN (`/health/c/<name>`)

Мониторы: `db`, `twitch`, `telegram`, `igdb`, `posthog`, `groq`, `bothub`, `deepl`, `youtube`, `gamerpower`, `twitchdrops`, `donationalerts`, `clips_oauth`, `max`, `webhook_delivery`, `itad`, …

1. Открыть probe: `https://twitchbot.games/health/c/<name>` — тело/код (503 = probe failed или dep down).
2. Отделить **наш** сбой (ключ, сеть с VPS, код probe) от **vendor** outage.
3. Vendor outage → зафиксировать, не крутить recreate бота без нужды; при длинном простое — по правилам `availability` / PingZen.
4. Наш сбой → VPS `.env` / логи bot / правки probe или клиента → PR или plaintext env sync ([`twitch-client-secret.mdc`](../.cursor/rules/twitch-client-secret.mdc)).

## C. PostHog Error Tracking (admin DM / UI)

1. Issue URL + fingerprint из DM / PostHog Error Tracking.
2. MCP PostHog: triage / investigate issue (события, стек, версия `bot_version`).
3. Сопоставить с недавним deploy (`BOT_VERSION` / Actions run).
4. Фикс в коде → PR; подавление шума — grouping/suppress только осознанно.
5. Не дублировать один и тот же fingerprint в админ-чатах (cooldown уже в боте ~45 мин).

## D. Ops job / DR

1. PostHog: последнее `ops_job_failed` / `ops_job_ok` / `ops_job_skipped`.
2. Скрипт/workflow из payload (pg-backup, Aiven mirror, …).
3. Чинить job/секреты/расписание; Aiven = cold DR, не live SoR ([`vps-db-query.mdc`](../.cursor/rules/vps-db-query.mdc)).

## E. «Инфра-дефект» без DOWN (конфиг, секреты, CI, disk)

Нет готового авто-SRE. Триггер вручную или из чата:

1. Симптом → какой слой (compose, nginx, `.env`, Actions, DNS/CF, диск).
2. Evidence: VPS files/logs, `gh run`, PingZen history.
3. Diff минимальный; disruptive ops только внутри PingZen maintenance ([`pingzen-maintenance.mdc`](../.cursor/rules/pingzen-maintenance.mdc)).

## Инструменты агента (чеклист)

| Нужно | Инструмент |
|---|---|
| UP/DOWN monitors | MCP `pingzen-local` → `list_monitors` / `get_monitor` |
| Maintenance | `create_maintenance` / `list_maintenance` |
| Error issue / insights | MCP `posthog` (skills через `learn`) |
| Live DB | MCP `vps-db` → `run_sql` (или `scripts/vps-psql.sh`) |
| Container logs | SSH VPS → `docker compose -f compose.vps.yml logs --tail=80 bot` |
| Deploy status | `gh run list` / `gh run watch` |

## Не делать

- Не начинать с Polylane autofix, если кредиты кончились или MCP мёртв.
- Не recreate bot без PingZen window, когда мониторы смотрят.
- Не писать в Aiven; не считать local `data/bot.db` продом.
- Не пушить при degraded GitHub Actions (status gate).
- Не открывать «инфра-PR» без evidence из таблицы сигналов выше.
