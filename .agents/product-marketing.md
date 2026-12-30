# Product Marketing Context

**Document version:** v1  
**Last updated:** 2026-11-30  
**Canonical origin:** https://twitchbot.games  
**Bot CTA:** https://t.me/twitchbot_game?start=site

## Product Overview

**One-liner:** Оповещения о старте стримов с Twitch (и других площадок) в Telegram, Discord, Max или на webhook.  
**What it does:** Telegram-бот следит за стримерами и шлёт алерты в личку / канал / группу (темы), Discord, Max или HTTPS webhook. Есть шаблоны, история, Premium (Stars), guide, Mini App чат Twitch.  
**Product category:** Twitch / stream alerts bot · Telegram notification bot  
**Product type:** Bot SaaS (Telegram Stars Premium)  
**Business model:** Free tier + Premium / à la carte за Telegram Stars; донаты Marfa.

## Target Audience

**Target companies:** Не B2B SaaS — стримеры, моды, комьюнити-каналы, зрители.  
**Decision-makers:** Владелец Telegram-канала / группы; стример; админ Discord.  
**Primary use case:** Не пропустить выход стримера в эфир без открытия Twitch.  
**Jobs to be done:**
- Получать алерт «стрим начался» туда, где уже сидит аудитория (Telegram).
- Вести канал/группу с оповещениями без ручного копипаста.
- Настроить шаблон и типы алертов один раз.

## Problems & Pain Points

**Core problem:** Пропуск стримов; ручные анонсы в Telegram медленные и забываются.  
**Why alternatives fall short:**
- Нативные Twitch-уведомления — только в приложении Twitch.
- StreamElements / подобные — сильнее про виджеты стримера, не про fan Telegram-каналы.
- Самописные боты — поддержка, OAuth, лимиты Helix.

**Emotional tension:** FOMO аудитории; страх «канал молчит, пока стрим уже идёт».

## Competitive Landscape

**Direct:** Другие Twitch→Telegram alert-боты — часто один язык, мало площадок, слабый guide.  
**Secondary:** Discord webhooks / Streamlabs notifications — не закрывают Telegram-каналы.  
**Indirect:** Проверить Twitch вручную / подписка на push в приложении.

## Differentiation

**Key differentiators:**
- Несколько источников (Twitch + др.) и назначений (Telegram / Discord / Max / webhook).
- Темы в Telegram, шаблоны, Premium-фичи (история, sync, AI clips и т.д.).
- Публичный guide + webhook-дока на том же origin.
- Честный disclaimers: не аффилировано с Twitch; IGDB attribution где нужно.

**Primary conversion:** «Открыть в Telegram» → `t.me/twitchbot_game?start=site`.

## Brand Voice

| Attribute | Means | Doesn't mean | Example |
|-----------|-------|--------------|---------|
| Прямой | Что делает бот за 1–2 предложения | Маркетинговый туман | «Старт стрима — в Telegram» |
| Честный | Лимиты free / Stars / ToS | «#1», выдуманные метрики | «Не аффилировано с Twitch» |
| Практичный | Путь в боте и ссылки на guide | Длинные манифесты | CTA «Открыть бота» |

**Words to use:** оповещения, алерт, стрим, эфир, подписка, Telegram Stars, guide.  
**Words to avoid:** affiliation/endorsement с Twitch; продажа «сырых» IGDB/Helix данных; гарантии PageSpeed/ранжирования.

## Proof & Legal

- IGDB: user-facing credit `Games metadata is powered by IGDB.com` → https://www.igdb.com  
- Twitch: `twitch_not_affiliated` / trademark guidelines  
- Contact: @immarfa · biz@themarfa.name · DonationAlerts / crypto в README Marfa

## Site & CMS notes

- **Now:** static landing and guide live in https://github.com/Marfa/Twichxtelegramghost; nginx serves them from `/opt/twitchbot-site`. Sitemap/robots stay on the apex.  
- **Articles:** informational how-tos at `/blog/` + `/blog/{slug}/` on Ghost. Hub is live RU-only. Old `/blog?lang=ru` URLs 301 to the clean Ghost URL. Draft and publish in Ghost; log the topic in [blog-strategy.md](blog-strategy.md). Do not keep article bodies in git.  
- **Live:** `/blog/` на Ghost; лендинг/guide static; bot runtime (`/health`, OAuth, Mini App, hooks) остаётся на origin — см. `.cursor/rules/ghost-cms.mdc`.  
- Public indexable URLs: marketing pages in `/sitemap-pages.xml` (`/`, `/features`, `/pricing`, `/blog/`, `/guide`, `/webhook`, `/privacy`, `/placeholders`). Published articles `/blog/{slug}/` come from Ghost `/blog/sitemap.xml`. Apex `/sitemap.xml` is the index of those two.

## Goals

**Primary:** Больше стартов бота с сайта (UTM/`start=site`).  
**Secondary:** Органика (GSC / Яндекс) на `twitchbot.games`; guide как support SEO.  
**Do not invent:** числа пользователей, рейтинги, кейсы без источника.

## Learnings

- (пусто — заполнять после аудитов / экспериментов)
