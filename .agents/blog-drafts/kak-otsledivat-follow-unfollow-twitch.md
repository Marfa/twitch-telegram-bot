---
title: "Как отслеживать Follow и Unfollow на Twitch, если платформа не показывает отписки"
slug: kak-otsledivat-follow-unfollow-twitch
lang: ru
primary_question: "Как узнать, кто отписался от вашего Twitch-канала, и получать оповещения о новых Follow и Unfollow, если Twitch показывает только список подписчиков и не уведомляет об отписках?"
description: "Twitch отдаёт список фолловеров, но не список отписчиков и не шлёт алерт об Unfollow. Как в боте включить ежедневный мониторинг Follow/Unfollow, смотреть списки и искать по имени."
canonical: https://twitchbot.games/blog/kak-otsledivat-follow-unfollow-twitch?lang=ru
datePublished: 2026-12-10
author: Marfa
og_title: "Follow и Unfollow Twitch-канала в Telegram"
og_description: "Ежедневный мониторинг подписок и отписок: списки, поиск по имени, оповещения — без ручной сверки фолловеров."
schema_type: BlogPosting
status: published
published_html: webapp/blog/kak-otsledivat-follow-unfollow-twitch.ru.html
cta_bot: https://t.me/twitchbot_game?start=site
cta_guide: https://twitchbot.games/guide?lang=ru#other
related:
  - https://twitchbot.games/blog/kak-opoveshat-zritelej-o-predstoyashchih-strimah?lang=ru
  - https://twitchbot.games/blog/kak-upravlyat-raspisaniem-twitch-cherez-bota?lang=ru
  - https://twitchbot.games/blog?lang=ru
  - https://twitchbot.games/guide?lang=ru#other
legal: "Бот не аффилирован с Twitch Interactive, Inc."
og_image: /assets/blog/follow-monitor-hub.ru.png
---

# Как отслеживать Follow и Unfollow на Twitch

Twitch даёт посмотреть, кто сейчас подписан на канал, но не даёт список тех, кто отписался, и не присылает уведомление об Unfollow. В [Twitch X Telegram](https://t.me/twitchbot_game?start=site) раздел **Follow/Unfollow** раз в сутки сверяет фолловеров вашего канала и запоминает всех, кто подписался или отписался от вас. А затем присылает оповещения об этом прямо в Telegram.

## Что не так у Twitch

1. **Есть список фолловеров** — в Creator Dashboard видно текущих подписчиков канала.
2. **Нет списка отписчиков** — об отписках нет никакой информации.
3. **Нет пуша об Unfollow** — оповещение о новой подписке ещё можно поймать в интерфейсе Twitch, об отписке — нет.


<figure>
  <img src="/assets/blog/follow-monitor-twitch-gap.ru.png" alt="Twitch Creator Dashboard: список фолловеров без истории отписок" width="1080" height="629" loading="lazy" decoding="async">
  <figcaption>Dashboard Twitch: текущие фолловеры есть, отписок и истории изменений — нет</figcaption>
</figure>

Для стримера это слепая зона: отток фолловеров незаметен.

## Что делает бот

Раздел 📦 **Прочее** → 👥 **Follow/Unfollow**:

• После авторизации в вашем Twitch бот получит права отслеживать ваших подписчиков;
• **Раз в сутки** он автоматически сравнивает, кто появился — Follow, кого не стало — Unfollow;
• При необходимости вы можете включать оповещения о новых Follow и о новых Unfollow;
• В меню — **Список Follow, новые Follow / Unfollow за 30 дней** (с датой), полный **Список Unfollow, Поиск** по логину или отображаемому имени.

Включение мониторинга и оповещений — **Premium** (полный план или оплата функции à la carte). Сами списки и поиск остаются доступны и без Premium, если данные уже накопились.

## Как включить мониторинг

В личке с ботом:

1. 📦 **Прочее** → 👥 **Follow/Unfollow.**
2. **Включить мониторинг** — откроется авторизация Twitch (нужно выдать права читать фолловеров вашего канала).
3. После бот подтвердит включение и поставит первую синхронизацию в очередь.
4. Когда мониторинг активен, появятся переключатели **Оповещать о новых Follow** и **Оповещать о новых Unfollow** — включите нужные.

<figure>
  <img src="/assets/blog/follow-monitor-hub.ru.png" alt="Экран Follow/Unfollow в боте: мониторинг, оповещения, списки и поиск" width="1080" height="854" loading="lazy" decoding="async">
  <figcaption>Прочее → Follow/Unfollow: мониторинг, тумблеры оповещений, списки и поиск</figcaption>
</figure>

Дальше раз в сутки приходит дайджест с изменениями (если соответствующий тумблер включён): блоки новых Follow и Unfollow со ссылками на профили.

<figure>
  <img src="/assets/blog/follow-monitor-digest.ru.png" alt="Дайджест Follow/Unfollow в Telegram: новый Follow со ссылкой на Twitch" width="1012" height="390" loading="lazy" decoding="async">
  <figcaption>Дайджест после sync: новые Follow (и Unfollow) со ссылками на профили</figcaption>
</figure>

## Списки и поиск

На экране Follow/Unfollow:

| Кнопка | Что показывает |
|--------|----------------|
| Список Follow | Текущие фолловеры по последней sync |
| Список новых Follow | Кто подписался за последние 30 дней |
| Список новых Unfollow | Кто отписался за последние 30 дней |
| Список Unfollow | Накопленные отписки с момента включения мониторинга |
| Поиск | Логин или имя — ответ с пометкой, в каком списке нашлось |

## Когда это полезно

• Смотрите отток после долгого офлайна, смены расписания или спорного стрима.
• Ищете конкретного человека: «был ли @login в фолловерах / когда отписался».
• Нужен тихий журнал Unfollow без ручного контроля.

## Открыть бота

[Открыть Twitch X Telegram](https://t.me/twitchbot_game?start=site) → **Прочее → Follow/Unfollow**. Кратко в [справке](https://twitchbot.games/guide?lang=ru#other).

Читать ещё: [как оповещать зрителей о стримах](https://twitchbot.games/blog/kak-opoveshat-zritelej-o-predstoyashchih-strimah?lang=ru), [расписание Twitch через бота](https://twitchbot.games/blog/kak-upravlyat-raspisaniem-twitch-cherez-bota?lang=ru), [все статьи](https://twitchbot.games/blog?lang=ru).

*Бот не аффилирован с Twitch Interactive, Inc.*
