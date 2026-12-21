# TODO: Оповещения о стримах в Bluesky / Mastodon

Дата: 2026-11-30  
Статус: **анализ готов** — код не начат; product scope ниже как черновик до явного «делаем»  
Контекст: только **went_live** (начало стрима). End / category / upcoming / repeats — вне scope первой версии.  
Связанный код (когда стартуем): `handlers/delivery.py`, `handlers/wizard.py`, `handlers/subscriptions.py`, `db/models.py`, `db/sqlite.py` (+ postgres), `token_crypto.py`, `i18n` / locales, `premium.py`, `self_check/`  
Образцы dest: `discord_webhook.py`, `outbound_webhook.py`, `max_bot.py`  
Обход уже есть: `dest_type=webhook` (свой мост) — натив нужен для UX «токен / OAuth в боте».

---

## Решение (черновик)

| # | Решение |
|---|---|
| 1 | Новые `dest_type`: `mastodon` / `bluesky` (две отдельные ветки, как Discord) |
| 2 | Доставка **только** при live (`notify_on_live`); другие типы для этих dest не слать / не предлагать в wizard |
| 3 | Рендер: plain-text шаблон (HTML → plain, по аналогии с Discord); короткий дефолт + ссылка на стрим |
| 4 | Секреты в БД через `encrypt_secret` / `enc:v2:` AES-256-GCM (`TOKEN_ENCRYPTION_KEY`) |
| 5 | Порядок внедрения: **Mastodon → Bluesky** |
| 6 | Premium: TBD (`advanced_mode` vs отдельный feature id) — спросить перед кодом |
| 7 | Viaduct: после согласия — внешние системы + sequence live → social post |

**Явно не в MVP:**

- Правка / удаление старых постов в соцсетях (аналог pin/delete-previous Telegram)
- Повторные оповещения while-live в соцсети
- Картинки в соцсетях

---

## Сравнение платформ

| | Mastodon | Bluesky |
|---|---|---|
| Сложность | Низкая | Средняя |
| Auth MVP | Instance URL + access token (или OAuth) | Handle + App Password (OAuth — для чужих аккаунтов) |
| API | `POST /api/v1/statuses` (+ media) | `com.atproto.repo.createRecord` (`app.bsky.feed.post`) |
| Лимит текста | ~500 (зависит от инстанса) | **300** graphemes |
| Медиа / превью | Media API просто | Image blob или link card (`embed.external`) |
| Главный риск | Разный max chars / федерация | Короткий пост; multi-user OAuth тяжелее Discord |

Доки:

- Mastodon: [statuses](https://docs.joinmastodon.org/methods/statuses/), [OAuth](https://docs.joinmastodon.org/methods/oauth/), [media](https://docs.joinmastodon.org/methods/media/)
- Bluesky / ATProto: [create post](https://atproto.com/blog/create-post), [OAuth](https://atproto.com/specs/oauth), [auth](https://atproto.com/guides/auth)

---

## Архитектура в боте

```mermaid
flowchart LR
  checkStreams[check_streams / notify_on_live]
  sendNotif[_send_notification_inner]
  checkStreams --> sendNotif
  sendNotif -->|dest_type mastodon| Masto[mastodon_client]
  sendNotif -->|dest_type bluesky| Bsky[bluesky_client]
  Masto --> MastoAPI[instance /api/v1/statuses]
  Bsky --> AtProto[PDS createRecord]
```

Хранение (ориентир):

| dest | Поля (encrypted где нужно) |
|------|----------------------------|
| `mastodon` | `mastodon_instance_url`, `mastodon_access_token` (+ optional visibility) |
| `bluesky` | `bluesky_handle`, `bluesky_app_password` или OAuth refresh; `bluesky_did` / session cache |

Wizard: рядом с Discord / webhook / Max — кнопки соцсетей → инструкция → креды → **тест-пост** → дальше как у других dest.

---

## Рекомендация по фазам

### Фаза 1 — Mastodon
- [ ] Клиент + test post + Idempotency-Key
- [ ] `dest_type=mastodon`, DB columns, wizard, locales
- [ ] Delivery только live; truncate под лимит инстанса
- [ ] `self_check` + README / guide / `user-flow-map.ru.md` § dest

### Фаза 2 — Bluesky
- [ ] App-password MVP (createSession / refresh / createRecord)
- [ ] Facets для URL + опционально `embed.external` (Twitch card)
- [ ] Дефолтный шаблон ≤ 300 graphemes
- [ ] (позже) ATProto OAuth для чужих аккаунтов

---

## Открытые вопросы (перед кодом)

1. Premium: `advanced_mode` или отдельный `FEATURE_IDS`?
2. Одна подписка = один dest (как сейчас) или fan-out «Telegram + Mastodon»?
3. Bluesky multi-tenant: остаёмся на app password или сразу OAuth?
4. Нужна ли рассылка `bot_update` после GA первой сети?

---

## Do not

- Слать non-live в соцсети «заодно»
- Хранить токены plaintext в БД / логах
- Тянуть тяжёлые SDK без явного approve зависимостей
- Путать с уже существующим `stream_platforms` (VK Play как *источник* live, не dest публикации)
