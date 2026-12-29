# TODO: Blog → Ghost + Artalk; лендинг остаётся static

Дата: 2026-11-30 (обновлено 2026-12-28)  
Статус: **публичный `/blog` на Ghost (cutover 2026-12-28); sitemap на каноникалах Ghost; SMTP ждёт открытия портов Hostkey; лендинг static; сайт ещё в этом репо**  
Канонический origin: **https://twitchbot.games**  
Связано: [`todo-site-mintlify-domain.md`](todo-site-mintlify-domain.md) (Фаза D), [`.cursor/rules/ghost-cms.mdc`](../.cursor/rules/ghost-cms.mdc), [`.cursor/rules/seo-site.mdc`](../.cursor/rules/seo-site.mdc), [`webapp/site/`](../webapp/site/), `web_site.blog_page`, Artalk на VPS (`artalk` / `artalk.themarfa.name`), nginx [`deploy/nginx/`](../deploy/nginx/), [ghost-text-prepper](https://github.com/Marfa/ghost-text-prepper)

---

## Решения (зафиксировано)

| # | Вопрос | Решение |
|---|--------|---------|
| 1 | Лендинг `/`, `/features`, `/pricing`, … | ✅ **Остаётся полностью статичным**. На Ghost **не** переносим. После выноса — живёт в **https://github.com/Marfa/Twichxtelegramghost**. |
| 2 | Guide `/guide` | ✅ HTML guide (Mintlify отменён; см. Фазу B site-todo). Вместе с сайтом — в отдельный репо. |
| 3 | Blog `/blog` + `/blog/{slug}` | ✅ Перенос на **Ghost** на том же origin; URL без churn. |
| 4 | Комментарии | ✅ **Artalk** на постах блога (инстанс уже на VPS; новый site key / CORS / nginx под `twitchbot.games`). |
| 5 | Тема Ghost | ✅ **Конвертировать текущую тему сайта** (визуал/разметка лендинга / blog HTML) в **Ghost theme** — не ставить чужой дефолт. |
| 6 | Сколько Ghost | ✅ **Один** инстанс под blog бота. themarfa RU/EN — отдельный план ([Blogtheme VPS plan](https://github.com/Marfa/Blogtheme/blob/master/docs/seo/vps-ghost-migration-plan.md)); не смешивать в один Ghost. |
| 7 | Bot runtime | ✅ `/health`, OAuth, Mini App, hooks — только bot/nginx, **не** через Ghost. |
| 8 | Светлая / тёмная тема | ✅ **Авто** по `prefers-color-scheme` + **ручной** переключатель (лендинг и Ghost theme; выбор пользователя сохранять). |
| 9 | Оповещения о комментариях | ✅ В **тот же Telegram-бот**, что уже принимает Artalk-уведомления с других сайтов — не отдельный бот под twitchbot.games. |
| 10 | Обложки постов | ✅ Генератор из [Marfa/ghost-text-prepper](https://github.com/Marfa/ghost-text-prepper) — не invent свой пайплайн обложек. |
| 11 | Поделиться | ✅ Кнопки **share** на статьях блога. Сниппет uSocial вставлен в `ghost/twitchbot/post.hbs` (uid/pid от владельца). |
| 12 | Где живёт код сайта | ✅ **Полностью убрать** сайт из этого репо и перенести в **https://github.com/Marfa/Twichxtelegramghost** (snapshot уже в том репо; прод лендинга пока отдаёт этот репо). |

**Явно не делаем в этом todo:** перенос всего маркетинга на Ghost; один Ghost на три сайта; локальные «нейронки» / VOD-архивация (отдельные todo); отдельный Telegram-бот только для комментариев blog.

---

## Зачем

1. Статьи редактировать в Ghost (черновики, SEO-поля, публикация), не правя static HTML вручную.  
2. Лендинг и runtime не трогать логикой Ghost — меньше риск cutover.  
3. Комментарии через уже живой Artalk, без Members/Ghost Comments как SoR; модерация/алерты в привычный бот.  
4. Тема = узнаваемый twitchbot.games, не stock Casper; light/dark как у современных сайтов.  
5. Обложки — тот же prepper, что на других Ghost-проектах Marfa.  
6. Репо бота не тащит маркетинговый static — сайт в своём SoR.

---

## Целевая схема

```
https://twitchbot.games/
  /, /features, /pricing, /guide, …  →  static (отдельный репо сайта → деплой на origin)
  /blog, /blog/{slug}                →  nginx → Ghost
  /blog/ghost/                       →  Ghost Admin (не индексировать)
  Artalk embed на post template      →  существующий Artalk (+ site)
  Artalk notify                      →  тот же Telegram-бот, что для прочих сайтов
  Обложки                            →  ghost-text-prepper

  /health, /oauth/*, /app/*, /hooks/* →  bot (этот репо; без изменений под blog)
```

Один MySQL 8 на VPS, отдельная БД на каждый Ghost (blog бота + `blog.themarfa.name` + `en.blog.themarfa.name`). Не шарить эти БД с bot Postgres. SQLite для прод-архива themarfa не использовать.

---

## VPS (минимум под этот scope)

Хост после апгрейда 2026-12-25: **`v2-mini`**, 4 vCPU / **7.7 GiB** / FS **118 GB** (диск гипервизора 120 GB, раздел/LVM/ext4 расширены онлайн). После prune 2026-12-25: `/` 19/118 GB (17%), 94 GB свободно. Hostname пока `vm-nano`.

На тот же VPS: текущий стек (bot, Postgres, FreshRSS, Vikunja, Artalk, marfabot, ghost-translator, jirahelper, nginx) + **три** отдельных Ghost + один MySQL. Инстансы Ghost не смешивать.

| Уровень | Тариф | Когда |
|--------|--------|--------|
| Сейчас | **`v2-mini`** 4 vCPU / **8 GB** / **120 GB NVMe** | этот todo + themarfa RU/EN + запас |
| Запасной апгрейд | `v2-medium` 8 vCPU / 16 GB / 160 GB | после импорта: available RAM стабильно <1.5 GB **или** диск >70% |

Оценка после переноса: RAM в покое ≈3.5–5.5 GB, пик ≈5–6.5 GB (blue/green, ресайз картинок, импорт). Диск: текущие ~19 GB + медиа Ghost порядка 15–40 GB, если бэкапы `content/` уезжают **off-server**. На 118 GB запас есть.

Сделано 2026-12-25: апгрейд HostKey, `/health` ok, PingZen 17/17 UP, `bot` `mem_limit` **384m → 768m** (blue и green, `compose.vps.yml`); `docker builder prune -af` (кэш 6.9 GB → 0) и `journalctl --vacuum-size=500M` (журнал 3.9 GB → 473 MB). Образы `previous` для rollback не трогали. Ghost этот кэш и журнал не возвращает; после cutover prune не повторять, пока снова не накопится мусор от деплоев бота или journal.

MySQL — **один** инстанс, три базы Ghost (RU/EN Ghost ещё не поднимали).

---

## Чеклист

### 0. Prefight

- [x] `free -h` / `docker stats` на VPS; апгрейд до **`v2-mini`** (4 vCPU / 7.7 GiB / FS 118 GB) — 2026-12-25
- [x] После апгрейда: `bot` `mem_limit` 384m → 768m (blue и green)
- [x] Подчистить Docker build cache и journal — 2026-12-25: cache 6.9 GB → 0, journal 3.9 GB → 473 MB; после Ghost не повторять
- [x] Ghost: Docker Compose + MySQL 8 **один** инстанс, отдельные БД `ghost_twitchbot` / `ghost_themarfa_ru` / `ghost_themarfa_en` (RU/EN Ghost ещё не поднимали)
- [x] Инвентарь текущей «темы»: Stillwater (`webapp/site/css/stillwater.css` + `wrap_doc_page` / blog cards)
- [x] Artalk: живой хост **`https://comments.themarfa.name`** (не `artalk.themarfa.name`); site `Twitch X Telegram`; trusted `https://twitchbot.games`
- [x] Artalk notify: тот же webhook → `marfabot` (отдельный бот не заводили). Живой комментарий с `/blog` проверен 2026-12-28
- [ ] Обложки: как подключать [ghost-text-prepper](https://github.com/Marfa/ghost-text-prepper) к этому Ghost (CLI / CI / ручной шаг перед публикацией)
- [x] Дождаться адреса целевого репо сайта от пользователя; зафиксировать в этом todo — https://github.com/Marfa/Twichxtelegramghost

### 1. Ghost theme из текущей темы

- [x] Каркас Ghost theme (`package.json`, `index`, `post`, `default` partials) — [`ghost/twitchbot/`](../ghost/twitchbot/)
- [x] Порт типографики / цветов / nav / footer с лендинга (Stillwater)
- [x] Light / dark: `prefers-color-scheme` по умолчанию + ручной toggle; persist `localStorage` (`twitchbot-color-scheme`). Лендинг — после выноса сайта
- [ ] SEO: на живом посте есть canonical + OG; JSON-LD сейчас `Article`, не `BlogPosting`; hreflang нет (блог RU-only). Довести до [`seo-site.mdc`](../.cursor/rules/seo-site.mdc)
- [x] Artalk embed partial на `post.hbs` (facade / IntersectionObserver)
- [x] Кнопки «поделиться» на `post.hbs` — сниппет uSocial от пользователя
- [x] IGDB/Twitch disclaimers в footer темы + остаются в теле постов
- [x] Staging preview: тема `twitchbot` активна на `127.0.0.1:2368`

### 2. Ghost на VPS

- [x] Контейнер/сервис Ghost + volume `content/` + БД — `/opt/ghost-twitchbot`, bind `127.0.0.1:2368`
- [x] Secrets: VPS plaintext `/opt/ghost-twitchbot/.env` (chmod 600). Local dotenvx — при коммите
- [x] nginx: `location /blog` → Ghost; snippet [`deploy/nginx/twitchbot.games-ghost-blog.conf`](../deploy/nginx/twitchbot.games-ghost-blog.conf). Публичный cutover 2026-12-28
- [x] Admin: при subdirectory URL Ghost admin **`/blog/ghost/`** (не `/ghost/`); `Disallow` в robots после cutover
- [ ] Health/мониторинг (опционально PingZen path или зависимость от origin)

### 3. Artalk на blog

- [x] Site / CORS / referrer для `https://twitchbot.games` (OPTIONS → `access-control-allow-origin`)
- [x] Публичный server URL в теме: `https://comments.themarfa.name`
- [x] Проверка создания комментария на тестовом посте (после публичного `/blog` или через SSH-tunnel на staging) — 2026-12-28, comment id 203 на `/blog/kak-sozdavat-ai-klipy-iz-vod-twitch/`
- [x] Модерация / antiflood как на остальных сайтах Artalk (тот же инстанс)
- [x] Оповещения о новых комментариях → **тот же** Telegram-бот (`marfabot`); проверить доставку после первого комментария на twitchbot.games — webhook 200 после `sendMessage`

### 4. Контент, обложки и cutover `/blog`

- [x] Показать хаб `/blog` в проде (nav + route + sitemap), когда готов первый пост
- [ ] Обложки через **ghost-text-prepper** (не ручной Canva-only SoR; процесс как в том репо)
- [x] Импорт/публикация постов; slug = финальный URL `/blog/{slug}`
- [x] Sitemap: published posts only; nginx `/sitemap.xml` — каноникалы Ghost со слэшем, без `?lang=ru`; robots указывает ещё `https://twitchbot.games/blog/sitemap.xml` (2026-12-28)
- [x] 301/совпадение URL, если что-то уже светилось как static hub — `?lang=ru` снимается, Ghost добавляет trailing slash
- [ ] GSC / Яндекс: обход `/blog` после cutover — владелец делает сам
- [x] Обновить [`ghost-cms.mdc`](../.cursor/rules/ghost-cms.mdc) / product-marketing при расхождении с фактом

### 5. Вынос кода сайта из этого репо

- [x] Получить от пользователя URL целевого репозитория — https://github.com/Marfa/Twichxtelegramghost
- [x] Перенести туда: `webapp/site/`, guide HTML, static blog hub (если ещё не Ghost), связанные скрипты/ассеты деплоя сайта — snapshot `d1b42eb` в Twichxtelegramghost; прод лендинга пока из этого репо
- [ ] Light/dark (auto + manual) перенести/проверить в новом репо для лендинга
- [ ] Убрать из **этого** репо весь перенесённый код сайта; бот (`/health`, OAuth, Mini App, hooks) остаётся здесь
- [ ] Обновить ссылки в rules/docs (`seo-site`, site-todo, этот файл) на новый SoR сайта
- [ ] Деплой static с нового репо на `twitchbot.games` (без поломки bot routes)

### 6. Ops

- [ ] SMTP Ghost: Zoho `smtp.zoho.com` + `ZOHO_APP_PASSWORD` (Infisical Production, From `biz@themarfa.name`). Пароль валиден; VPS не достучится до SMTP — Hostkey режет исходящие 25/465/587. PTR `bot.themarfa.name` выставлен, заявка в InvAPI отправлена 2026-12-28. После открытия портов: SMTP в compose, recreate Ghost, снова включить `staffDeviceVerification`
- [ ] Переезд `blog.themarfa.name` + `en.blog.themarfa.name` на этот VPS — отдельный план; один MySQL уже с БД `ghost_themarfa_ru` / `ghost_themarfa_en`. Сам переезд SMTP не откроет
- [ ] Бэкап БД Ghost + `content/` — скрипт `scripts/ghost-backup.sh` → `/var/backups/ghost-twitchbot`, хранение ≤ 7 дней. Cron ставит `vps-deploy.sh`. Off-server копия не настроена.
- [ ] После импорта: `free -h`, `df -h`; если available RAM стабильно <1.5 GB или диск >70% — resize до `v2-medium`
- [ ] Обновления Ghost / темы / prepper
- [x] Не оставлять окно PingZen открытым после апгрейда VPS (окно 239 закрыто 2026-12-25)
- [x] Не оставлять окно PingZen открытым после cutover `/blog` (окно 242 закрыто 2026-12-28)

---

## Порядок работ (осталось)

1. SMTP Ghost после Hostkey (пароль в Infisical уже есть; не включать `staffDeviceVerification` раньше)
2. Обложки через ghost-text-prepper; опционально PingZen `/blog`
3. GSC / Яндекс — владелец
4. Light/dark лендинга в Twichxtelegramghost → деплой static с нового репо → убрать сайт из этого репо
5. Позже: themarfa RU/EN Ghost на том же MySQL (отдельные инстансы); бэкап Ghost DB + `content/`

---

## Не делать из агента без запроса

- Не апгрейдить VPS / не recreate bot без явного «да» (+ PingZen window).  
- Не переносить лендинг на Ghost «заодно».  
- Не ставить stock-тему вместо конвертации текущей.  
- Не менять `PUBLIC_BASE_URL` и OAuth ради блога.  
- Не коммитить Artalk/Ghost admin secrets.  
- Не смешивать themarfa RU/EN и blog бота в один инстанс Ghost.  
- Не заводить отдельный Telegram-бот для комментариев blog.  
- Не invent свой генератор обложек мимо [ghost-text-prepper](https://github.com/Marfa/ghost-text-prepper).  
- Не писать свой share-виджет для статей, пока пользователь не дал код.  
- Не удалять `webapp/site/` из этого репо, пока пользователь не попросил cutover лендинга с Twichxtelegramghost.

---

## Готово сейчас (контекст)

- Static лендинг + guide + runtime на `https://twitchbot.games`
- `/blog/` и 10 RU-постов **в проде на Ghost**; каноникалы со слэшем; старые `?lang=ru` → 301
- Artalk SoR: `https://comments.themarfa.name`; комментарии и notify `marfabot` проверены
- Правила SEO / Ghost gates / skills в репо (Фаза D site-todo)
- Обложки: SoR = [ghost-text-prepper](https://github.com/Marfa/ghost-text-prepper) — ещё не подключены
- VPS **`v2-mini`**: 4 vCPU / 7.7 GiB / 118 GB, bot `mem_limit` 768m
- Вынос сайта: snapshot в https://github.com/Marfa/Twichxtelegramghost; прод лендинга пока из этого репо
- SMTP Ghost: ждём Hostkey; mail пока Direct, `staffDeviceVerification` выключен
