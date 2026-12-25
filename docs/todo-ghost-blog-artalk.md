# TODO: Blog → Ghost + Artalk; лендинг остаётся static

Дата: 2026-11-30 (обновлено 2026-12-25)  
Статус: **VPS апгрейд сделан (v2-mini); Ghost ещё не начат**  
Канонический origin: **https://twitchbot.games**  
Связано: [`todo-site-mintlify-domain.md`](todo-site-mintlify-domain.md) (Фаза D), [`.cursor/rules/ghost-cms.mdc`](../.cursor/rules/ghost-cms.mdc), [`.cursor/rules/seo-site.mdc`](../.cursor/rules/seo-site.mdc), [`webapp/site/`](../webapp/site/), `web_site.blog_page`, Artalk на VPS (`artalk` / `artalk.themarfa.name`), nginx [`deploy/nginx/`](../deploy/nginx/), [ghost-text-prepper](https://github.com/Marfa/ghost-text-prepper)

---

## Решения (зафиксировано)

| # | Вопрос | Решение |
|---|--------|---------|
| 1 | Лендинг `/`, `/features`, `/pricing`, … | ✅ **Остаётся полностью статичным**. На Ghost **не** переносим. После выноса — живёт в **отдельном репо сайта** (адрес — позже). |
| 2 | Guide `/guide` | ✅ HTML guide (Mintlify отменён; см. Фазу B site-todo). Вместе с сайтом — в отдельный репо. |
| 3 | Blog `/blog` + `/blog/{slug}` | ✅ Перенос на **Ghost** на том же origin; URL без churn. |
| 4 | Комментарии | ✅ **Artalk** на постах блога (инстанс уже на VPS; новый site key / CORS / nginx под `twitchbot.games`). |
| 5 | Тема Ghost | ✅ **Конвертировать текущую тему сайта** (визуал/разметка лендинга / blog HTML) в **Ghost theme** — не ставить чужой дефолт. |
| 6 | Сколько Ghost | ✅ **Один** инстанс под blog бота. themarfa RU/EN — отдельный план ([Blogtheme VPS plan](https://github.com/Marfa/Blogtheme/blob/master/docs/seo/vps-ghost-migration-plan.md)); не смешивать в один Ghost. |
| 7 | Bot runtime | ✅ `/health`, OAuth, Mini App, hooks — только bot/nginx, **не** через Ghost. |
| 8 | Светлая / тёмная тема | ✅ **Авто** по `prefers-color-scheme` + **ручной** переключатель (лендинг и Ghost theme; выбор пользователя сохранять). |
| 9 | Оповещения о комментариях | ✅ В **тот же Telegram-бот**, что уже принимает Artalk-уведомления с других сайтов — не отдельный бот под twitchbot.games. |
| 10 | Обложки постов | ✅ Генератор из [Marfa/ghost-text-prepper](https://github.com/Marfa/ghost-text-prepper) — не invent свой пайплайн обложек. |
| 11 | Поделиться | ✅ Кнопки **share** на статьях блога. **Код даст пользователь** — не писать свой виджет с нуля до получения сниппета. |
| 12 | Где живёт код сайта | ✅ **Полностью убрать** сайт из этого репо (`webapp/site/`, guide, `web_site`/blog static, связанные артефакты) и **перенести в другой репозиторий**. URL/имя репо — **скажет пользователь позже**; до адреса — не создавать пустой remote «на глаз». |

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
  /ghost/                            →  Ghost Admin (не индексировать)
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

Ещё до cutover Ghost:

- MySQL — **один** инстанс, три базы Ghost.

---

## Чеклист

### 0. Prefight

- [x] `free -h` / `docker stats` на VPS; апгрейд до **`v2-mini`** (4 vCPU / 7.7 GiB / FS 118 GB) — 2026-12-25
- [x] После апгрейда: `bot` `mem_limit` 384m → 768m (blue и green)
- [x] Подчистить Docker build cache и journal — 2026-12-25: cache 6.9 GB → 0, journal 3.9 GB → 473 MB; после Ghost не повторять
- [ ] Ghost: Docker Compose или Ghost-CLI; MySQL 8 **один** инстанс, отдельная БД на blog бота / RU / EN
- [ ] Инвентарь текущей «темы»: CSS/layout из `webapp/site/` + разметка `blog_page` / будущих постов — что переносим в Handlebars
- [ ] Artalk: как добавить site для `twitchbot.games` (server URL, trusted domains, moderation)
- [ ] Artalk notify: подтвердить, что webhook/бот совпадает с остальными сайтами (не заводить новый)
- [ ] Обложки: как подключать [ghost-text-prepper](https://github.com/Marfa/ghost-text-prepper) к этому Ghost (CLI / CI / ручной шаг перед публикацией)
- [ ] Дождаться адреса целевого репо сайта от пользователя; зафиксировать в этом todo

### 1. Ghost theme из текущей темы

- [ ] Каркас Ghost theme (`package.json`, `index`, `post`, `default` partials)
- [ ] Порт типографики / цветов / nav / footer с лендинга (без тяжёлых page builders)
- [ ] Light / dark: `prefers-color-scheme` по умолчанию + ручной toggle; persist выбора (localStorage / cookie — как на лендинге)
- [ ] SEO: canonical, OG, JSON-LD `BlogPosting`, hreflang — по [`seo-site.mdc`](../.cursor/rules/seo-site.mdc)
- [ ] Artalk embed partial на `post.hbs` (lazy/facade; не ломать CWV)
- [ ] Кнопки «поделиться» на `post.hbs` — **вставить код от пользователя** (не invent свой share-виджет до сниппета)
- [ ] IGDB/Twitch disclaimers не выкидывать, если пост/шаблон их показывает
- [ ] Локальный preview темы (`ghost start` / theme upload)

### 2. Ghost на VPS

- [ ] Контейнер/сервис Ghost + volume `content/` + БД
- [ ] Secrets: Admin URL, DB password — dotenvx local + plaintext VPS (как остальные critical)
- [ ] nginx: `location /blog` (+ asset paths Ghost) → Ghost; остальное без изменений
- [ ] Admin `/ghost/` — auth; `Disallow` в robots; не в sitemap
- [ ] Health/мониторинг (опционально PingZen path или зависимость от origin)

### 3. Artalk на blog

- [ ] Site / CORS / referrer для `https://twitchbot.games`
- [ ] Ключ/server в теме (публичный server URL; секреты модерации не в git)
- [ ] Проверка создания комментария на тестовом посте
- [ ] Модерация / antiflood как на остальных сайтах Artalk
- [ ] Оповещения о новых комментариях → **тот же** Telegram-бот, что для других Artalk-сайтов (проверка доставки в прод)

### 4. Контент, обложки и cutover `/blog`

- [ ] Показать хаб `/blog` в проде (nav + route + sitemap), когда готов первый пост
- [ ] Обложки через **ghost-text-prepper** (не ручной Canva-only SoR; процесс как в том репо)
- [ ] Импорт/публикация постов; slug = финальный URL `/blog/{slug}`
- [ ] Sitemap: published posts only; merge static sitemap + Ghost posts **или** единый индекс без дублей
- [ ] 301/совпадение URL, если что-то уже светилось как static hub
- [ ] GSC / Яндекс: обход `/blog` после cutover
- [ ] Обновить [`ghost-cms.mdc`](../.cursor/rules/ghost-cms.mdc) / product-marketing при расхождении с фактом

### 5. Вынос кода сайта из этого репо

- [ ] Получить от пользователя URL целевого репозитория
- [ ] Перенести туда: `webapp/site/`, guide HTML, static blog hub (если ещё не Ghost), связанные скрипты/ассеты деплоя сайта
- [ ] Light/dark (auto + manual) перенести/проверить в новом репо для лендинга
- [ ] Убрать из **этого** репо весь перенесённый код сайта; бот (`/health`, OAuth, Mini App, hooks) остаётся здесь
- [ ] Обновить ссылки в rules/docs (`seo-site`, site-todo, этот файл) на новый SoR сайта
- [ ] Деплой static с нового репо на `twitchbot.games` (без поломки bot routes)

### 6. Ops

- [ ] Бэкап БД Ghost + `content/` (off-server; локальная полная копия архива на 120 GB не держать)
- [ ] После импорта: `free -h`, `df -h`; если available RAM стабильно <1.5 GB или диск >70% — resize до `v2-medium`
- [ ] Обновления Ghost / темы / prepper
- [x] Не оставлять окно PingZen открытым после апгрейда VPS (окно 239 закрыто 2026-12-25)
- [ ] Не оставлять окно PingZen открытым после следующих деплоев Ghost/cutover

---

## Порядок работ (рекомендуемый)

1. Тема Ghost (light/dark + Artalk embed; можно параллельно с апгрейдом VPS)  
2. ~~Апгрейд VPS до `v2-mini` → `mem_limit` бота 768m → prune cache/journal~~ (сделано 2026-12-25) → поднять Ghost staging на том же хосте / path preview  
3. Artalk site + notify в общий Telegram-бот + embed в теме  
4. nginx cutover `/blog` → Ghost; обложки через ghost-text-prepper  
5. Контент + sitemap + Search Console  
6. После адреса репо: вынести static сайт из этого репо → новый remote; подчистить bot-репо  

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
- Не создавать «целевой» репо сайта и не удалять `webapp/site/` из этого репо, пока пользователь не дал адрес и не попросил перенос.

---

## Готово сейчас (контекст)

- Static лендинг + guide + runtime на `https://twitchbot.games`
- Хаб `/blog` в коде (`blog_page`), **скрыт в проде** до запуска
- Правила SEO / Ghost gates / skills в репо (Фаза D site-todo)
- Artalk уже крутится на VPS (нужна привязка к blog + тот же notify-бот)
- Обложки: SoR = [ghost-text-prepper](https://github.com/Marfa/ghost-text-prepper)
- VPS **`v2-mini`**: 4 vCPU / 7.7 GiB / 118 GB, bot `mem_limit` 768m, cache/journal prune, `/` 19/118 GB (2026-12-25)
- Вынос сайта: **ждём адрес нового репозитория**
