# Blog strategy (Twitch X Telegram)

**Canonical hub:** https://twitchbot.games/blog/ (**RU-only** Ghost; old `/blog?lang=ru` 301 → `/blog/`; published posts enter Ghost `/blog/sitemap.xml` and RSS automatically)  
**CTA:** https://t.me/twitchbot_game?start=site  
**Voice / ICP:** see [product-marketing.md](product-marketing.md)  
**Skill:** `.agents/skills/blog-article/`

## Clusters (plan)

| Cluster | Reader job | Example questions |
|---------|------------|-------------------|
| Setup | First alert working | How to get a Twitch go-live alert in Telegram |
| Compare | Twitch vs Telegram | Twitch vs Telegram / Telegram vs Twitch: what each platform is for |
| Destinations | Where alerts go | Channel vs group vs Discord vs webhook |
| Premium | What to pay for | Free vs Stars; à la carte vs full plan |
| Channel ad | Streamers | What «Реклама канала» gives (incl. site preview) |
| Schedule | Twitch calendar | /when, week wizard, publish |
| Chat | Mini App | Watch/write Twitch chat from Telegram |
| History / cart | Retention UI | Free 7 vs Premium 60 days |
| Drops | Viewer rewards | Active campaigns, digest, streams with Drops tag |
| Releases | Game launch watch | TBA / platform dates / slip — Telegram alert via IGDB |
| Giveaways / deals | Store sales & freebies | Filter by store/platform/%; watch one game for cut |
| Channel ops | Streamer channel hygiene | Follow/Unfollow monitor for own channel (not alerts you follow) |
| Stream audio | Streamer hears mix problems | Telegram warning if game is louder than voice or game audio is missing |
| Clips | Post-stream highlight cut | AI clips from own VOD; auto + compilation |

## Information-gain rule

Before drafting: one sentence on what this post adds that a generic «Twitch Telegram bot» article does not (real menus, limits, Stars prices, multi-destination). If empty — pick another topic.

## Topic log

Append one row per draft or publish. Status: `idea` · `draft` · `published` · `retired`.

| Date | Slug | Primary question | Lang | Status | Notes |
|------|------|------------------|------|--------|-------|
| 2026-11-30 | kak-opoveshat-zritelej-o-predstoyashchih-strimah | Как стримеру автоматически оповещать зрителей о предстоящих и начавшихся стримах, если Twitch-уведомления опаздывают, а ручные анонсы в сообществах забываются? | ru | published | Ghost `/blog/{slug}/`; assets/blog/*; sitemap |
| 2026-12-01 | kak-zritelyu-poluchat-opovesheniya-o-strimah | Как зрителю получать оповещения о стримах в Telegram вовремя и только по нужным играм, если уведомления Twitch опаздывают и приходят обо всех категориях? | ru | published | Ghost `/blog/{slug}/`; assets/blog/viewer-* |
| 2026-12-02 | kak-upravlyat-raspisaniem-twitch-cherez-bota | Как удобно вести расписание Twitch через бота, если панель неудобна, а без Affiliate возможности сильно ограничены? | ru | published | Ghost `/blog/{slug}/`; card-schedule |
| 2026-12-03 | kak-uznat-o-twitch-drops-cherez-bota | Как зрителю узнать, какие Twitch Drops сейчас активны, и вовремя попасть на стрим, где их можно получить? | ru | published | Ghost `/blog/{slug}/`; cards drops-catalog/streams |
| 2026-12-03 | gta6-life-prilozhenie-kompanon | Какое приложение поможет пройти GTA VI на 100% — с картой Леониды, подсказками к миссиям, трофеями и чит-кодами? | ru | published | Ghost `/blog/{slug}/`; banner assets/blog/gta6-life-companion-banner.ru.jpg; CTA Play Store |
| 2026-12-08 | kak-otsledivat-vyhod-relizov-igr | Как вовремя узнать о выходе интересующей игры на нужную платформу, если дата неизвестна, по платформам разная или релиз переносят? | ru | published | Ghost `/blog/{slug}/`; assets/blog/release-watch-*.ru.png |
| 2026-12-08 | clipjack-gta6-klipy | Как быстро нарезать вертикальные клипы из записи или стрима GTA VI для YouTube Shorts и X, не сидя часами в таймлайне? | ru | published | Ghost `/blog/{slug}/`; assets/blog/clipjack-gta6-klipy.ru.png; CTA = clipjack.gg |
| 2026-12-09 | kak-otsledivat-skidki-na-igry | Как получать оповещения о скидках на игры только по нужным платформам и от заданного процента, не проверяя каждый магазин вручную? | ru | published | Ghost `/blog/{slug}/`; assets/blog/giveaways-hub|card.ru.png |
| 2026-12-10 | kak-otsledivat-follow-unfollow-twitch | Как узнать, кто отписался от вашего Twitch-канала, и получать оповещения о новых Follow и Unfollow, если Twitch показывает только список подписчиков и не уведомляет об отписках? | ru | published | Ghost `/blog/{slug}/`; assets/blog/follow-monitor-{twitch-gap,hub,digest}.ru.png; 2026-12-30 refresh: title/H2 «как посмотреть кто отписался на твиче», FAQ |
| 2026-12-11 | kak-sozdavat-ai-klipy-iz-vod-twitch | Как после стрима быстро получить клипы ярких моментов из VOD, если вручную искать таймкоды долго, а яркие куски сложно вспомнить? | ru | published | Ghost `/blog/{slug}/`; assets/blog/ai-clips-hub.ru.png; 2026-12-30 refresh: title/H2 «как сделать клип» / «как делать клипы на твиче», FAQ |
| 2026-12-30 | sravnenie-twitch-i-telegram | Twitch vs Telegram и Telegram vs Twitch: чем отличаются площадки и как получать старт стрима в Telegram? | ru | draft | Ghost draft slug `sravnenie-twitch-i-telegram`; H1/title «Twitch vs Telegram»; table + FAQ + CTA; Ghost sitemap picks it up only after publish |
| 2026-12-31 | kak-sledit-za-zvukom-na-strime | Как стримеру во время эфира узнать, что игра громче голоса или игру не слышно, если смотреть микшер некогда, а сообщения в чате в пылу игры не видно? | ru | draft | Ghost draft slug `kak-sledit-za-zvukom-na-strime`; Windows agent + OBS/Streamlabs; Telegram DM after ~1 min imbalance; no screenshots yet |
