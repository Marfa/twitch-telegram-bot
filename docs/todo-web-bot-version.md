# TODO: Web-версия бота с лендинга

Дата: 2026-12-15  
Статус: **решения зафиксированы; реализация не начата**  
Канонический origin: **https://twitchbot.games**  
Связано: [`webapp/site/`](../webapp/site/), [`web_site.py`](../web_site.py), [`chat_webapp.py`](../chat_webapp.py), [`premium.py`](../premium.py), [`handlers/`](../handlers/), [`health.py`](../health.py), [`config.py`](../config.py), [`.cursor/rules/marketing-pages.mdc`](../.cursor/rules/marketing-pages.mdc), [`.cursor/rules/seo-site.mdc`](../.cursor/rules/seo-site.mdc), [`.cursor/rules/premium-beta-pause.mdc`](../.cursor/rules/premium-beta-pause.mdc), [`.cursor/rules/active-subscription-gate.mdc`](../.cursor/rules/active-subscription-gate.mdc)

---

## Решения (зафиксировано)

| # | Вопрос | Решение |
|---|--------|---------|
| 1 | Идентичность | ✅ **Отдельный веб-аккаунт**, не Telegram Login как primary |
| 2 | Вход | ✅ **Twitch OAuth** (отдельный redirect path для web-login; не смешивать с import-follows) |
| 3 | Dest вне Telegram (Discord / webhook / Max) | ✅ Полностью в вебе, **привязка Telegram не нужна** |
| 4 | Dest = Telegram | ✅ Сразу deep-link в бота для настройки (привязка + wizard dest) |
| 5 | Premium на вебе | ✅ Только **полный план**; а-ля карт **недоступен** |
| 6 | Корзина удалённых подписок | ✅ На вебе **не показывать** / API не экспонировать |
| 7 | Оплата | ✅ Вне Telegram; **отдельный этап** — в этом todo только заглушка «скоро» |

**Явно не делаем в этом todo:** реальные платёжные провайдеры; смена primary CTA лендинга на веб вместо бота; Ghost/blog.

---

## Зачем

1. Пользователи без Telegram (или предпочитающие браузер) управляют теми же подписками и функциями.  
2. Один SoR (Postgres бота), без второй «продуктовой» БД.  
3. Оплата и Stars разведены: веб → полный план через внешнего провайдера (позже); а-ля карт остаётся Telegram-only.  
4. Telegram-dest не дублируем в вебе — handoff в уже отлаженный wizard бота.

---

## Целевая схема

```mermaid
flowchart LR
  Landing["twitchbot.games CTA"] --> WebApp["/app/web/"]
  WebApp --> Auth["Twitch OAuth login"]
  Auth --> Session["HTTP session cookie"]
  Session --> API["/app/web/api/*"]
  API --> Core["premium.py + db + handlers logic"]
  API --> DestNonTg["dest: discord / webhook / max"]
  API --> DestTg["dest: telegram"]
  DestTg --> BotLink["t.me bot start=web_..."]
  BotLink --> LinkAcc["link telegram_user_id"]
```

| Слой | Решение |
|------|---------|
| SoR | Тот же Postgres (`subscriptions`, `users`, premium-колонки) |
| Владелец | Синтетический `users.user_id` для web-only (`WEB_OWNER_ID_MIN`, без пересечения с Telegram snowflake) |
| Таблица | `web_accounts`: `id`, `owner_id` → users, `twitch_user_id` UNIQUE, `linked_telegram_user_id` NULL, timestamps |
| Сессия | Signed HttpOnly cookie `web_session` → `owner_id` (не Telegram `initData`) |
| API | JSON `/app/web/api/…`; гейты через существующие `premium.*` / `may_enable_subscription` / pause-map |
| UI | `webapp/web/` (рядом с `webapp/chat/`); меню ≈ New / Import / List / History / Other / Settings |

При первой привязке Telegram: **merge owner → telegram `user_id`**, перенос подписок с synthetic owner одним шагом (чтобы DM/`chat_id=user_id` и delivery не ломались). Конфликт «telegram уже с данными» — экран «аккаунт уже используется».

---

## Лендинг

В [`webapp/site/index.html`](../webapp/site/index.html) (все локали сайта): рядом с «Открыть бота» вторичная CTA **«Запустить web-версию»** → `https://twitchbot.games/app/web/`. Primary CTA бота не убирать.

---

## Dest = Telegram (handoff)

1. В вебе: экран «Настройка в боте» + deep-link `t.me/<bot>?start=web_dest_<token>`.  
2. Бот `/start`: токен → `linked_telegram_user_id` + merge owner → существующий wizard dest в ЛС.  
3. Discord / webhook / Max — только веб, без этого шага.

---

## Premium / корзина на вебе

- А-ля карт: не показывать; отдельные фичи на вебе только через `has_full_plan`.  
- Корзина: не показывать.  
- Экран Premium: полный план + статус; оплата — disabled / «скоро» до отдельного todo провайдера.

---

## Фазы

### Фаза 0 — каркас

- [ ] Роут static + registration `/app/web/`
- [ ] CTA на лендинге (все локали)
- [ ] Twitch login/logout, session, `web_accounts` + synthetic `users` row
- [ ] Пустой shell UI (меню-заглушки)
- [ ] Feature-flag `WEB_APP_ENABLED`

### Фаза 1 — ядро подписок

- [ ] List / create / edit / toggle / delete (**без** корзины)
- [ ] Dest: Discord / webhook / Max + CTA «через бота» для Telegram
- [ ] Гейты active-subscription / alert_types / advanced_mode как в боте
- [ ] Import follows через Twitch OAuth (web login + нужные scopes)
- [ ] Link/merge owner при handoff в бота

### Фаза 2 — parity меню

- [ ] History, Settings (язык, ignored words, defaults)
- [ ] Other: chat, schedule, watch, follow monitor, AI clips, VOD proxy, channel stats, game info — те же entitlement/pause правила
- [ ] Admin/demo — только при linked admin telegram; иначе скрыть

### Фаза 3 — Premium UI (без оплаты)

- [ ] Full-plan / trial / promo статус + апселл без Stars / без checkout
- [ ] nginx `limit_req` на `/app/web/` ([`deploy/nginx/`](../deploy/nginx/))
- [ ] Не индексировать `/app/web/` в sitemap/robots
- [ ] Self-check: session, telegram handoff, нет cart/à la carte, synthetic owner не уходит в Bot API без link

### Фаза 4 — оплата (отдельный todo)

- [ ] Провайдер вне Telegram → webhook → `premium_*` full plan  
  (не реализовывать в рамках фаз 0–3)

---

## Инфра

- PingZen: recreate ≤60s — окно без user `availability` broadcast; >60s — спросить про рассылку ([`pingzen-maintenance.mdc`](../.cursor/rules/pingzen-maintenance.mdc)).  
- Viaduct: после фазы 0 предложить C4 (web container + Twitch OAuth login) — писать в модель только после согласия.

---

## Вне скоупа

- Реальные платёжные провайдеры и витрина цен на вебе  
- Полный silent-merge двух богатых аккаунтов без UI конфликта  
- Перенос marketing site в другой репо / Ghost  
