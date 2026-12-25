# TODO: Zero-downtime deploy бота

Дата: 2026-10-15 · обновлено 2026-12-25  
Статус: **фазы 0–2 в коде** (webhook + blue/green + persistence); фаза 3 отложена; апгрейд RAM сделан 2026-12-25  
Связанный код: `scripts/vps-deploy.sh`, `scripts/bot-color.sh`, `compose.vps.yml`, `main.py`, `bot.py`, `health.py`, `ptb_persistence.py`, `deploy/nginx/`

---

## Главный вывод

Polling dual-run невозможен (`409 Conflict`). Prod: **webhook** → nginx `twitchbot_backend` → `bot-blue`/:8080 или `bot-green`/:8088 (`8081` на VPS занят jirahelper). JobQueue гейтится файлом `/data/bot_leader_color` (без recreate после flip). Persistence мастеров: Pickle на `/data` со scrub секретов (leader-only write).

VPS после апгрейда 2026-12-25: **`v2-mini`** 4 vCPU / 7.7 GiB / 118 GB; `mem_limit` бота **768m**. FreshRSS на хосте уже **128m**.

---

## Сделано

| Фаза | Что |
|------|-----|
| 0 | `mark_not_ready` / `post_stop` / `post_shutdown`; Max bootstrap после `mark_ready`; `deploy_gap_ms` + PostHog `deploy_cutover` |
| 1 | `ScrubbingPicklePersistence`, `persistent=True` на 3 ConversationHandler |
| 2 | `TELEGRAM_MODE=webhook`, `/telegram/webhook` в health, blue/green compose, nginx upstream flip, leader file, drain/flush→recreate idle→flip; первый upgrade со старого образа: stop-and-reload |

## Отложено

1. ~~Апгрейд VPS (Hostkey/InvAPI); `free -h`, swap не норма.~~ Сделано 2026-12-25: `v2-mini`, swap 0.
2. ~~`bot` `mem_limit` **384 → 768** в `compose.vps.yml` (оба цвета).~~ Сделано 2026-12-25.
3. Expand/contract migrate tooling + hook в deploy (фаза 3). До этого — только запрет destructive migrate в dual-run.

## Вне скоупа навсегда

- Dual polling; persist `bot_data`

## Критерии готовности

- [x] Wiring + self_check (`python -m self_check` → `checks_zdt`)
- [x] Первый prod cutover prep: nginx vhost на `twitchbot_backend` + include upstream
- [ ] Ручной cutover: mid-wizard / Stars / OAuth; нет `409`; нет двойных live-алертов
- [ ] Rollback = flip upstream &lt; 30 s (после первого успешного idle bring-up)

## Ops notes (первый деплой)

1. Live nginx: `proxy_pass http://twitchbot_backend;` + файл `/etc/nginx/conf.d/twitchbot-upstream.conf` (образец `deploy/nginx/`).
2. `.env`: `TELEGRAM_MODE=webhook`, `TELEGRAM_WEBHOOK_SECRET=…` (deploy выставляет сам, если пусто; **не логировать значение**).
3. Legacy service `bot` → migrate на `bot-blue` в том же `vps-deploy.sh`.
4. FreshRSS: `mem_limit: 128m` в `/opt/freshrss/docker-compose.yml` (уже на VPS).
5. **Порты на этом VPS:** blue `8080`, green `8088` (`8081` = jirahelper — не трогать).
6. После утечки секрета в Actions: ротировать `TELEGRAM_WEBHOOK_SECRET` на VPS и recreate active color.

## Hotfix backlog (после первого failed Deploy VPS)

- [x] green host port `8081` → `8088` (jirahelper conflict)
- [x] `_ensure_env_flag` не печатает `TELEGRAM_WEBHOOK_SECRET` в stdout
- [x] Live nginx vhost → `proxy_pass http://twitchbot_backend` (VPS 2026-12-17)
- [x] Rotate leaked webhook secret + recreate active (VPS 2026-12-17)
- [x] Успешный blue→green (или green→blue) cutover в Actions (`6be4d0c` Deploy VPS)
