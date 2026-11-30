# TODO: Blog → Ghost + Artalk; лендинг остаётся static

Дата: 2026-11-30  
Статус: **решения зафиксированы; реализация не начата**  
Канонический origin: **https://twitchbot.games**  
Связано: [`todo-site-mintlify-domain.md`](todo-site-mintlify-domain.md) (Фаза D), [`.cursor/rules/ghost-cms.mdc`](../.cursor/rules/ghost-cms.mdc), [`.cursor/rules/seo-site.mdc`](../.cursor/rules/seo-site.mdc), [`webapp/site/`](../webapp/site/), `web_site.blog_page`, Artalk на VPS (`artalk` / `artalk.themarfa.name`), nginx [`deploy/nginx/`](../deploy/nginx/)

---

## Решения (зафиксировано)

| # | Вопрос | Решение |
|---|--------|---------|
| 1 | Лендинг `/`, `/features`, `/pricing`, … | ✅ **Остаётся полностью статичным** (`webapp/site/` + `web_site.py`). На Ghost **не** переносим. |
| 2 | Guide `/guide` | ✅ HTML в `webapp/guide/` (Mintlify отменён; см. Фазу B site-todo). |
| 3 | Blog `/blog` + `/blog/{slug}` | ✅ Перенос на **Ghost** на том же origin; URL без churn. |
| 4 | Комментарии | ✅ **Artalk** на постах блога (инстанс уже на VPS; новый site key / CORS / nginx под `twitchbot.games`). |
| 5 | Тема Ghost | ✅ **Конвертировать текущую тему сайта** (визуал/разметка лендинга / blog HTML) в **Ghost theme** — не ставить чужой дефолт. |
| 6 | Сколько Ghost | ✅ **Один** инстанс под blog бота. themarfa RU/EN — отдельный план ([Blogtheme VPS plan](https://github.com/Marfa/Blogtheme/blob/master/docs/seo/vps-ghost-migration-plan.md)); не смешивать в один Ghost. |
| 7 | Bot runtime | ✅ `/health`, OAuth, Mini App, hooks — только bot/nginx, **не** через Ghost. |

**Явно не делаем в этом todo:** перенос всего маркетинга на Ghost; один Ghost на три сайта; локальные «нейронки» / VOD-архивация (отдельные todo).

---

## Зачем

1. Статьи редактировать в Ghost (черновики, SEO-поля, публикация), не правя static HTML вручную.  
2. Лендинг и runtime не трогать — меньше риск cutover.  
3. Комментарии через уже живой Artalk, без Members/Ghost Comments как SoR.  
4. Тема = узнаваемый twitchbot.games, не stock Casper.

---

## Целевая схема

```
https://twitchbot.games/
  /, /features, /pricing, /guide, …  →  static (bot / webapp)
  /blog, /blog/{slug}                →  nginx → Ghost
  /ghost/                            →  Ghost Admin (не индексировать)
  Artalk embed на post template      →  существующий Artalk (+ site)

  /health, /oauth/*, /app/*, /hooks/* →  bot (без изменений)
```

Один MySQL (или SQLite на старте — решить в префлайте) только под этот Ghost; не шарить БД с bot Postgres.

---

## VPS (минимум под этот scope)

Текущий хост уже тесный (~2 vCPU / ~1.8 GiB, swap в ходу).  
Для **одного** Ghost + MySQL рядом с bot/FreshRSS/Vikunja/Artalk:

| Уровень | Тариф | Когда |
|--------|--------|--------|
| Практичный минимум | **`v3-mini`** 4 vCPU / **8 GB** / **120 GB** | этот todo + запас |
| `nano` 4 GB | ❌ | не хватит вместе с текущим стеком |

Апгрейд VPS — отдельный ops-шаг до cutover Ghost в прод (PingZen maintenance при recreate).

---

## Чеклист

### 0. Prefight

- [ ] `free -h` / `docker stats` на VPS; подтвердить апгрейд до `v3-mini` (или эквивалент ≥8 GB)
- [ ] Решить: Ghost Docker Compose vs Ghost-CLI; MySQL 8 vs SQLite (для одного блога SQLite допустим на старте)
- [ ] Инвентарь текущей «темы»: CSS/layout из `webapp/site/` + разметка `blog_page` / будущих постов — что переносим в Handlebars
- [ ] Artalk: как добавить site для `twitchbot.games` (server URL, trusted domains, moderation)

### 1. Ghost theme из текущей темы

- [ ] Каркас Ghost theme (`package.json`, `index`, `post`, `default` partials)
- [ ] Порт типографики / цветов / nav / footer с лендинга (без тяжёлых page builders)
- [ ] SEO: canonical, OG, JSON-LD `BlogPosting`, hreflang — по [`seo-site.mdc`](../.cursor/rules/seo-site.mdc)
- [ ] Artalk embed partial на `post.hbs` (lazy/facade; не ломать CWV)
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

### 4. Контент и cutover `/blog`

- [ ] Показать хаб `/blog` в проде (nav + route + sitemap), когда готов первый пост
- [ ] Импорт/публикация постов; slug = финальный URL `/blog/{slug}`
- [ ] Sitemap: published posts only; merge static sitemap + Ghost posts **или** единый индекс без дублей
- [ ] 301/совпадение URL, если что-то уже светилось как static hub
- [ ] GSC / Яндекс: обход `/blog` после cutover
- [ ] Обновить [`ghost-cms.mdc`](../.cursor/rules/ghost-cms.mdc) / product-marketing при расхождении с фактом

### 5. Ops

- [ ] Бэкап БД Ghost + `content/` (off-server)
- [ ] Обновления Ghost / темы
- [ ] Не оставлять окно PingZen открытым после апгрейда/деплоя

---

## Порядок работ (рекомендуемый)

1. Тема Ghost (можно параллельно с апгрейдом VPS)  
2. Апгрейд VPS → поднять Ghost staging на том же хосте / path preview  
3. Artalk site + embed в теме  
4. nginx cutover `/blog` → Ghost  
5. Контент + sitemap + Search Console  

---

## Не делать из агента без запроса

- Не апгрейдить VPS / не recreate bot без явного «да» (+ PingZen window).  
- Не переносить лендинг на Ghost «заодно».  
- Не ставить stock-тему вместо конвертации текущей.  
- Не менять `PUBLIC_BASE_URL` и OAuth ради блога.  
- Не коммитить Artalk/Ghost admin secrets.  
- Не смешивать themarfa RU/EN и blog бота в один инстанс Ghost.

---

## Готово сейчас (контекст)

- Static лендинг + guide + runtime на `https://twitchbot.games`
- Хаб `/blog` в коде (`blog_page`), **скрыт в проде** до запуска
- Правила SEO / Ghost gates / skills в репо (Фаза D site-todo)
- Artalk уже крутится на VPS (нужна привязка к blog, не новый сервис с нуля)
