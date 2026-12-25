"""Public marketing site (Stillwater landing) + shared chrome for /guide and /webhook."""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from pathlib import Path

from lib.strip_ai_marks import strip_marks

_ROOT = Path(__file__).resolve().parent
SITE_DIR = (_ROOT / "webapp" / "site").resolve()
ASSETS_DIR = (_ROOT / "assets").resolve()
GUIDE_DIR = (_ROOT / "webapp" / "guide").resolve()
BLOG_DIR = (_ROOT / "webapp" / "blog").resolve()
_BLOG_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

GUIDE_FILES = {
    "ru": (GUIDE_DIR / "ru.html").resolve(),
    "en": (GUIDE_DIR / "en.html").resolve(),
    "uk": (GUIDE_DIR / "uk.html").resolve(),
    "it": (GUIDE_DIR / "it.html").resolve(),
    "es": (GUIDE_DIR / "es.html").resolve(),
}

_BODY_RE = re.compile(
    r"<body\b[^>]*>(.*)</body>", re.IGNORECASE | re.DOTALL
)
_TITLE_RE = re.compile(
    r"<title\b[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL
)

# Primary Telegram username; landing CTAs append ?start=site for PostHog.
BOT_TELEGRAM_PRIMARY = "https://t.me/twitchbot_game"
BOT_TELEGRAM_FROM_SITE = f"{BOT_TELEGRAM_PRIMARY}?start=site"

_UI = {
    "en": {
        "brand": "Twitch X Telegram",
        "nav_home": "Home",
        "nav_features": "Features",
        "nav_pricing": "Pricing",
        "nav_guide": "Guide",
        "nav_blog": "Articles",
        "nav_webhook": "Webhook",
        "nav_start": "Open bot",
        "footer_blurb": (
            "Multi-platform stream alerts for Telegram and Discord. "
            "Built by Marfa. Not affiliated with Twitch."
        ),
        "footer_contact": "Contact",
        "footer_links": "Site links",
        "footer_support": "Support the project",
        "footer_home": "Home",
        "footer_features": "Features",
        "footer_pricing": "Pricing",
        "footer_blog": "Articles",
        "footer_guide": "Guide",
        "footer_webhook": "Webhook docs",
        "footer_privacy": "Privacy",
        "footer_placeholders": "Placeholders",
        "footer_github": "GitHub",
        "footer_donate": "Donate",
        "footer_crypto": "Crypto donate",
        "footer_copy": "© Marfa — Twitch X Telegram",
        "footer_design": "Design by",
        "guide_hero": "User guide",
        "guide_lead": "How to set up alerts, destinations, Premium, and everyday menus.",
        "webhook_hero": "Outbound webhook",
        "webhook_lead": "HTTPS JSON delivery contract with HMAC for integrators.",
        "features_hero": "Features",
        "features_lead": "What the bot can do — short overview before you open the full guide.",
        "features_body": """
<h2>Alert types</h2>
<p>Stream start (free), category change, upcoming from Twitch schedule, stream end, Drops, game alerts, release dates (IGDB), and free giveaways.</p>
__SHOT:alerts__
<h2>Twitch Drops</h2>
<p>Browse active drop campaigns in chat, subscribe to new Drops digests, and get live streams where the reward can be earned — without hunting campaign pages by hand. Premium: alert types beyond stream start.</p>
__SHOTS:drops-catalog,drops-streams__
<h2>Destinations</h2>
<p>Private chat, Telegram channel/group with topics, Discord Incoming Webhook, Max DMs, or your own HTTPS JSON webhook with HMAC.</p>
__SHOT:dest__
<h2>Settings &amp; sync</h2>
<p>Language, bot defaults, topics, Premium, Twitch follow import and optional auto-sync.</p>
__SHOT:settings__
<h2>History, schedule, chat</h2>
<p>Alert history (7 days free / 60 on Premium), Twitch schedule tools, and a Mini App to watch and write stream chat from Telegram.</p>
__SHOTS:history,schedule,chat__
<h2>AI clips</h2>
<p>Premium / à la carte. Pick your VOD — the bot finds up to 5 moments (chat «clip»/«клип», speech, message spikes, loud audio) and creates native Twitch clips. Optional auto for new VODs and a compilation of top clips for the last day / 7 / 30 days (MP4 link kept 3 days).</p>
__SHOT:ai-clips__
<p><a href="/guide?lang=en">Read the full guide →</a></p>
""",
        "pricing_hero": "Pricing",
        "pricing_lead": "Free plan for go-live alerts; Premium unlocks more with Telegram Stars.",
        "pricing_body": """
<h2>Free</h2>
<ul>
<li>Up to 5 active alerts</li>
<li>Stream-start type</li>
<li>DM / channel / Discord / Max / webhook</li>
<li>7-day alert history</li>
</ul>
<h2>Premium</h2>
<p>Paid in Telegram Stars. USD next to Stars is an approximate guide (~$0.015 per Star when buying Stars; not a fixed bank rate).</p>
<ul>
<li>À la carte from <strong>20 Stars</strong> (≈$0.30) / month</li>
<li>Full plan <strong>100 Stars</strong> (≈$1.50) / month</li>
<li>Year <strong>1000 Stars</strong> (≈$15) · lifetime <strong>2000 Stars</strong> (≈$30)</li>
<li>All alert types, Twitch follow sync, advanced options, AI clips, longer history, schedule publish, and more</li>
<li>Proxy VOD — watch VODs via proxy when Twitch is unavailable in your country</li>
</ul>
<h2>Channel advertising (for streamers)</h2>
<p>Make every bot interaction with your Twitch channel free for users, stay visible in Game alert search when you match, and get recommended to new bot users (including the welcome demo). Cost: <strong>300 Stars</strong> (≈$4.50) / month — checkout in the bot after OAuth ownership check.</p>
<p>When any Premium channel (promo or paid, including demo) is live, a muted preview appears below and as a floating widget on the site:</p>
__TWITCH_LIVE_INLINE__
<p>Plans and checkout live in the bot: <a href="https://t.me/twitchbot_game?start=site" target="_blank" rel="noopener noreferrer">Open bot →</a></p>
""",
        "lightbox_label": "Screenshot preview",
        "lightbox_close": "Close",
        "twitch_live_label": "Twitch live",
        "twitch_live_close": "Close",
        "blog_hero": "Articles",
        "blog_lead": "Short how-tos for using Twitch X Telegram — searchable answers next to the full guide.",
        "blog_body": """
<h2>Coming next</h2>
<p>We will publish focused articles on setup, destinations, Premium, schedule, chat, and webhooks. Each post answers one question and links into the matching guide section.</p>
<p>Meanwhile, the complete manual is ready:</p>
<ul>
<li><a href="/guide?lang=en">User guide</a></li>
<li><a href="/features?lang=en">Features overview</a></li>
<li><a href="/pricing?lang=en">Pricing</a></li>
<li><a href="/webhook?lang=en">Webhook docs</a></li>
</ul>
<p><a href="https://t.me/twitchbot_game?start=site" target="_blank" rel="noopener noreferrer">Open the bot →</a></p>
""",
    },
    "ru": {
        "brand": "Twitch X Telegram",
        "nav_home": "Главная",
        "nav_features": "Возможности",
        "nav_pricing": "Тарифы",
        "nav_guide": "Инструкция",
        "nav_blog": "Статьи",
        "nav_webhook": "Webhook",
        "nav_start": "Открыть бота",
        "footer_blurb": (
            "Оповещения о стримах с разных площадок для Telegram и Discord. "
            "Сделано Marfa. Не аффилировано с Twitch."
        ),
        "footer_contact": "Контакты",
        "footer_links": "Ссылки",
        "footer_support": "Поддержка проекта",
        "footer_home": "Главная",
        "footer_features": "Возможности",
        "footer_pricing": "Тарифы",
        "footer_blog": "Статьи",
        "footer_guide": "Инструкция",
        "footer_webhook": "Документация webhook",
        "footer_privacy": "Конфиденциальность",
        "footer_placeholders": "Плейсхолдеры",
        "footer_github": "GitHub",
        "footer_donate": "Донат",
        "footer_crypto": "Донат криптой",
        "footer_copy": "© Marfa — Twitch X Telegram",
        "footer_design": "Дизайн",
        "guide_hero": "Инструкция",
        "guide_lead": "Как настроить оповещения, куда слать, Premium и повседневные меню.",
        "webhook_hero": "Outbound webhook",
        "webhook_lead": "Контракт HTTPS JSON + HMAC для интеграторов.",
        "features_hero": "Возможности",
        "features_lead": "Кратко о том, что умеет бот — перед полной инструкцией.",
        "features_body": """
<h2>Типы оповещений</h2>
<p>Старт стрима (бесплатно), смена категории, предстоящий по Twitch schedule, конец эфира, Drops, оповещение по игре, выход релизов (IGDB) и раздачи.</p>
__SHOT:alerts__
<h2>Twitch Drops</h2>
<p>Каталог активных кампаний в чате, дайджест новых Drops и оповещения о стримах, где награду можно получить — без ручного мониторинга сайтов. Premium: «Типы кроме старта стрима».</p>
__SHOTS:drops-catalog,drops-streams__
<h2>Куда слать</h2>
<p>Личка, канал/группа Telegram с темами, Discord Incoming Webhook, Max или свой HTTPS JSON webhook с HMAC.</p>
__SHOT:dest__
<h2>Настройки и sync</h2>
<p>Язык, настройки по умолчанию, топики, Premium, импорт фолловов Twitch и автосинхронизация.</p>
__SHOT:settings__
<h2>История, расписание, чат</h2>
<p>История оповещений (7 дней бесплатно / 60 на Premium), инструменты расписания Twitch и Mini App чата стрима из Telegram.</p>
__SHOTS:history,schedule,chat__
<h2>AI-клипы</h2>
<p>Premium / а-ля карт. Выберите свой VOD — бот находит до 5 моментов (чат «clip»/«клип», речь, всплески сообщений, громкое аудио) и создаёт нативные клипы на Twitch. Опционально — авто для новых VOD и компиляция топ-клипов за сутки / 7 / 30 дней (ссылка на MP4 на 3 дня).</p>
__SHOT:ai-clips__
<p><a href="/guide?lang=ru">Читать полную инструкцию →</a></p>
""",
        "pricing_hero": "Тарифы",
        "pricing_lead": "Бесплатно — оповещения о старте; Premium открывает больше за Telegram Stars.",
        "pricing_body": """
<h2>Бесплатно</h2>
<ul>
<li>До 5 активных оповещений</li>
<li>Тип «начало стрима»</li>
<li>Личка / канал / Discord / Max / webhook</li>
<li>История за 7 дней</li>
</ul>
<h2>Premium</h2>
<p>Оплата Telegram Stars. Рубли рядом — ориентир ≈1,5&nbsp;₽ за ★ при покупке Stars (не фиксированный курс).</p>
<ul>
<li>А-ля карт от <strong>20 Stars</strong> (≈30&nbsp;₽) / мес</li>
<li>Полный план <strong>100 Stars</strong> (≈150&nbsp;₽) / мес</li>
<li>Год <strong>1000 Stars</strong> (≈1&nbsp;500&nbsp;₽) · навсегда <strong>2000 Stars</strong> (≈3&nbsp;000&nbsp;₽)</li>
<li>Все типы оповещений, sync фолловов Twitch, продвинутые опции, AI-клипы, длинная история, публикация расписания и другие extras</li>
<li>Proxy VOD — просмотр VOD через прокси, если Twitch недоступен в вашей стране</li>
</ul>
<h2>Реклама канала (для стримеров)</h2>
<p>Любые взаимодействия с вашим Twitch-каналом для пользователей бота — бесплатно; канал всегда в выдаче «оповещение по игре» при совпадении и рекомендуется новым пользователям (включая демо при старте). Стоимость: <strong>300 Stars</strong> (≈450&nbsp;₽) / мес — оплата в боте после OAuth-подтверждения владения.</p>
<p>Когда любой Premium-канал (промо или оплаченный, включая демо) в эфире, ниже и плавающим виджетом на сайте показывается превью:</p>
__TWITCH_LIVE_INLINE__
<p>Тарифы и оплата — в боте: <a href="https://t.me/twitchbot_game?start=site" target="_blank" rel="noopener noreferrer">Открыть бота →</a></p>
""",
        "lightbox_label": "Просмотр скриншота",
        "lightbox_close": "Закрыть",
        "twitch_live_label": "Twitch live",
        "twitch_live_close": "Закрыть",
        "blog_hero": "Статьи",
        "blog_lead": "Короткие how-to по работе с ботом — ответы на поиск рядом с полной инструкцией.",
        # blog_body for RU is built from BLOG_POSTS_RU in blog_page().
        "blog_body": "",
    },
    "uk": {
        "brand": "Twitch X Telegram",
        "nav_home": "Головна",
        "nav_features": "Можливості",
        "nav_pricing": "Тарифи",
        "nav_guide": "Інструкція",
        "nav_blog": "Статті",
        "nav_webhook": "Webhook",
        "nav_start": "Відкрити бота",
        "footer_blurb": (
            "Сповіщення про стріми з різних платформ для Telegram і Discord. "
            "Зроблено Marfa. Не афілійовано з Twitch."
        ),
        "footer_contact": "Контакти",
        "footer_links": "Посилання",
        "footer_support": "Підтримка проєкту",
        "footer_home": "Головна",
        "footer_features": "Можливості",
        "footer_pricing": "Тарифи",
        "footer_blog": "Статті",
        "footer_guide": "Інструкція",
        "footer_webhook": "Документація webhook",
        "footer_privacy": "Конфіденційність",
        "footer_placeholders": "Плейсхолдери",
        "footer_github": "GitHub",
        "footer_donate": "Донат",
        "footer_crypto": "Донат криптою",
        "footer_copy": "© Marfa — Twitch X Telegram",
        "footer_design": "Дизайн",
        "guide_hero": "Інструкція",
        "guide_lead": "Як налаштувати сповіщення, куди надсилати, Premium і меню.",
        "webhook_hero": "Outbound webhook",
        "webhook_lead": "Контракт HTTPS JSON + HMAC для інтеграторів.",
        "features_hero": "Можливості",
        "features_lead": "Коротко про те, що вміє бот — перед повною інструкцією.",
        "features_body": """
<h2>Типи сповіщень</h2>
<p>Старт стріму (безкоштовно), зміна категорії, майбутній за Twitch schedule, кінець ефіру, Drops, сповіщення за грою, релізи (IGDB) і роздачі.</p>
__SHOT:alerts__
<h2>Twitch Drops</h2>
<p>Каталог активних кампаній у чаті, дайджест нових Drops і сповіщення про стріми, де можна отримати нагороду — без ручного моніторингу сайтів. Premium: «Типи крім старту стріму».</p>
__SHOTS:drops-catalog,drops-streams__
<h2>Куди надсилати</h2>
<p>Особисті, канал/група Telegram з темами, Discord Incoming Webhook, Max або власний HTTPS JSON webhook з HMAC.</p>
__SHOT:dest__
<h2>Налаштування і sync</h2>
<p>Мова, типові налаштування, топіки, Premium, імпорт фоловів Twitch та автосинхронізація.</p>
__SHOT:settings__
<h2>Історія, розклад, чат</h2>
<p>Історія сповіщень (7 днів безкоштовно / 60 на Premium), інструменти розкладу Twitch і Mini App чату стріму з Telegram.</p>
__SHOTS:history,schedule,chat__
<h2>AI-кліпи</h2>
<p>Premium / à la carte. Оберіть свій VOD — бот знаходить до 5 моментів (чат «clip»/«клип», мова, сплески повідомлень, гучне аудіо) і створює нативні кліпи на Twitch. Опційно — авто для нових VOD і компіляція топ-кліпів за добу / 7 / 30 днів (посилання на MP4 на 3 дні).</p>
__SHOT:ai-clips__
<p><a href="/guide?lang=uk">Читати повну інструкцію →</a></p>
""",
        "pricing_hero": "Тарифи",
        "pricing_lead": "Безкоштовно — сповіщення про старт; Premium відкриває більше за Telegram Stars.",
        "pricing_body": """
<h2>Безкоштовно</h2>
<ul>
<li>До 5 активних сповіщень</li>
<li>Тип «початок стріму»</li>
<li>Особисті / канал / Discord / Max / webhook</li>
<li>Історія за 7 днів</li>
</ul>
<h2>Premium</h2>
<p>Оплата Telegram Stars. USD поруч — орієнтир ≈$0.015 за ★ при купівлі Stars (не фіксований курс).</p>
<ul>
<li>À la carte від <strong>20 Stars</strong> (≈$0.30) / міс</li>
<li>Повний план <strong>100 Stars</strong> (≈$1.50) / міс</li>
<li>Рік <strong>1000 Stars</strong> (≈$15) · назавжди <strong>2000 Stars</strong> (≈$30)</li>
<li>Усі типи сповіщень, sync фоловів Twitch, розширені опції, AI-кліпи, довша історія, публікація розкладу та інші extras</li>
<li>Proxy VOD — перегляд VOD через проксі, якщо Twitch недоступний у вашій країні</li>
</ul>
<h2>Реклама каналу (для стрімерів)</h2>
<p>Будь-які взаємодії з вашим Twitch-каналом для користувачів бота — безкоштовно; канал завжди у видачі «сповіщення за грою» при збігу і рекомендується новим користувачам (включно з демо на старті). Вартість: <strong>300 Stars</strong> (≈$4.50) / міс — оплата в боті після OAuth.</p>
<p>Коли будь-який Premium-канал (промо або оплачений, включно з демо) в ефірі, нижче й плаваючим віджетом на сайті показується прев’ю:</p>
__TWITCH_LIVE_INLINE__
<p>Тарифи й оплата — в боті: <a href="https://t.me/twitchbot_game?start=site" target="_blank" rel="noopener noreferrer">Відкрити бота →</a></p>
""",
        "lightbox_label": "Перегляд скріншота",
        "lightbox_close": "Закрити",
        "twitch_live_label": "Twitch live",
        "twitch_live_close": "Закрити",
        "blog_hero": "Статті",
        "blog_lead": "Короткі how-to про роботу з ботом — відповіді для пошуку поруч із повною інструкцією.",
        "blog_body": """
<h2>Незабаром</h2>
<p>З’являться статті про налаштування, куди надсилати, Premium, розклад, чат і webhook. Кожен матеріал — одне питання та посилання в потрібний розділ інструкції.</p>
<p>Поки доступна повна довідка:</p>
<ul>
<li><a href="/guide?lang=uk">Інструкція</a></li>
<li><a href="/features?lang=uk">Можливості</a></li>
<li><a href="/pricing?lang=uk">Тарифи</a></li>
<li><a href="/webhook?lang=uk">Документація webhook</a></li>
</ul>
<p><a href="https://t.me/twitchbot_game?start=site" target="_blank" rel="noopener noreferrer">Відкрити бота →</a></p>
""",
    },
    "it": {
        "brand": "Twitch X Telegram",
        "nav_home": "Home",
        "nav_features": "Funzionalità",
        "nav_pricing": "Prezzi",
        "nav_guide": "Guida",
        "nav_blog": "Articoli",
        "nav_webhook": "Webhook",
        "nav_start": "Apri il bot",
        "footer_blurb": (
            "Avvisi multi-piattaforma per Telegram e Discord. "
            "Fatto da Marfa. Non affiliato a Twitch."
        ),
        "footer_contact": "Contatti",
        "footer_links": "Link",
        "footer_support": "Supporta il progetto",
        "footer_home": "Home",
        "footer_features": "Funzionalità",
        "footer_pricing": "Prezzi",
        "footer_blog": "Articoli",
        "footer_guide": "Guida",
        "footer_webhook": "Docs webhook",
        "footer_privacy": "Privacy",
        "footer_placeholders": "Placeholder",
        "footer_github": "GitHub",
        "footer_donate": "Donazione",
        "footer_crypto": "Donazione crypto",
        "footer_copy": "© Marfa — Twitch X Telegram",
        "footer_design": "Design di",
        "guide_hero": "Guida",
        "guide_lead": "Come configurare avvisi, destinazioni, Premium e i menu.",
        "webhook_hero": "Outbound webhook",
        "webhook_lead": "Contratto HTTPS JSON + HMAC per gli integrator.",
        "features_hero": "Funzionalità",
        "features_lead": "Cosa fa il bot — panoramica breve prima della guida completa.",
        "features_body": """
<h2>Tipi di avviso</h2>
<p>Inizio stream (gratis), cambio categoria, imminente da Twitch schedule, fine live, Drops, avvisi gioco, uscite (IGDB) e giveaway.</p>
__SHOT:alerts__
<h2>Twitch Drops</h2>
<p>Catalogo delle campagne attive in chat, digest dei nuovi Drops e avvisi sugli stream dove puoi ottenere la ricompensa — senza cercare le pagine a mano. Premium: tipi di avviso oltre all’inizio stream.</p>
__SHOTS:drops-catalog,drops-streams__
<h2>Destinazioni</h2>
<p>Chat privata, canale/gruppo Telegram con topic, Discord Incoming Webhook, Max o il tuo HTTPS JSON webhook con HMAC.</p>
__SHOT:dest__
<h2>Impostazioni e sync</h2>
<p>Lingua, default, topic, Premium, import follow Twitch e sync automatico.</p>
__SHOT:settings__
<h2>Cronologia, schedule, chat</h2>
<p>Cronologia avvisi (7 giorni gratis / 60 con Premium), strumenti schedule Twitch e Mini App chat dallo stream in Telegram.</p>
__SHOTS:history,schedule,chat__
<h2>Clip AI</h2>
<p>Premium / à la carte. Scegli il tuo VOD — il bot trova fino a 5 momenti (chat «clip»/«клип», parlato, picchi di messaggi, audio forte) e crea clip native su Twitch. Opzionale: auto per i nuovi VOD e compilazione dei top clip per giorno / 7 / 30 giorni (link MP4 per 3 giorni).</p>
__SHOT:ai-clips__
<p><a href="/guide?lang=it">Leggi la guida completa →</a></p>
""",
        "pricing_hero": "Prezzi",
        "pricing_lead": "Gratis per gli avvisi di go-live; Premium sblocca di più con Telegram Stars.",
        "pricing_body": """
<h2>Gratis</h2>
<ul>
<li>Fino a 5 avvisi attivi</li>
<li>Tipo inizio stream</li>
<li>DM / canale / Discord / Max / webhook</li>
<li>Cronologia 7 giorni</li>
</ul>
<h2>Premium</h2>
<p>Pagamento in Telegram Stars. USD accanto alle Stars: stima ≈$0.015 per ★ all’acquisto (non un tasso fisso).</p>
<ul>
<li>À la carte da <strong>20 Stars</strong> (≈$0.30) / mese</li>
<li>Piano completo <strong>100 Stars</strong> (≈$1.50) / mese</li>
<li>Anno <strong>1000 Stars</strong> (≈$15) · lifetime <strong>2000 Stars</strong> (≈$30)</li>
<li>Tutti i tipi di avviso, sync follow Twitch, opzioni avanzate, AI clip, cronologia più lunga, pubblicazione schedule e altri extra</li>
<li>Proxy VOD — guarda i VOD tramite proxy se Twitch non è disponibile nel tuo paese</li>
</ul>
<h2>Pubblicità canale (per streamer)</h2>
<p>Rendi gratuite per gli utenti del bot tutte le interazioni con il tuo canale Twitch, resta visibile in Avviso di gioco quando corrisponde e vieni consigliato ai nuovi utenti (incluso il demo di benvenuto). Costo: <strong>300 Stars</strong> (≈$4.50) / mese — pagamento nel bot dopo OAuth.</p>
<p>Quando un canale Premium (promo o a pagamento, incluso demo) è live, sotto e nel widget flottante del sito appare l’anteprima:</p>
__TWITCH_LIVE_INLINE__
<p>Piani e pagamento nel bot: <a href="https://t.me/twitchbot_game?start=site" target="_blank" rel="noopener noreferrer">Apri il bot →</a></p>
""",
        "lightbox_label": "Anteprima screenshot",
        "lightbox_close": "Chiudi",
        "twitch_live_label": "Twitch live",
        "twitch_live_close": "Chiudi",
        "blog_hero": "Articoli",
        "blog_lead": "How-to brevi sull’uso del bot — risposte per la ricerca accanto alla guida completa.",
        "blog_body": """
<h2>In arrivo</h2>
<p>Pubblicheremo articoli su setup, destinazioni, Premium, schedule, chat e webhook. Ogni pezzo risponde a una domanda e punta alla sezione guida corretta.</p>
<p>Nel frattempo c’è il manuale completo:</p>
<ul>
<li><a href="/guide?lang=it">Guida</a></li>
<li><a href="/features?lang=it">Funzionalità</a></li>
<li><a href="/pricing?lang=it">Prezzi</a></li>
<li><a href="/webhook?lang=it">Docs webhook</a></li>
</ul>
<p><a href="https://t.me/twitchbot_game?start=site" target="_blank" rel="noopener noreferrer">Apri il bot →</a></p>
""",
    },
    "es": {
        "brand": "Twitch X Telegram",
        "nav_home": "Inicio",
        "nav_features": "Características",
        "nav_pricing": "Precios",
        "nav_guide": "Guía",
        "nav_blog": "Artículos",
        "nav_webhook": "Webhook",
        "nav_start": "Abrir bot",
        "footer_blurb": (
            """Alertas de retransmisiones multiplataforma para Telegram y Discord. Desarrollado por Marfa. No está afiliado a Twitch."""
        ),
        "footer_contact": "Contacto",
        "footer_links": "Enlaces del sitio",
        "footer_support": "Apoya el proyecto",
        "footer_home": "Inicio",
        "footer_features": "Características",
        "footer_pricing": "Precios",
        "footer_blog": "Artículos",
        "footer_guide": "Guía",
        "footer_webhook": "Documentación sobre webhooks",
        "footer_privacy": "Privacidad",
        "footer_placeholders": "Marcadores de posición",
        "footer_github": "GitHub",
        "footer_donate": "Donar",
        "footer_crypto": "Donación en criptomonedas",
        "footer_copy": "© Marfa — Twitch X Telegram",
        "footer_design": "Diseño de",
        "guide_hero": "Manual de usuario",
        "guide_lead": "Cómo configurar alertas, destinos, Premium y menús diarios.",
        "webhook_hero": "Webhook de salida",
        "webhook_lead": (
            "Contrato de entrega de datos JSON por HTTPS con HMAC para integradores."
        ),
        "features_hero": "Características",
        "features_lead": "Qué puede hacer el bot: breve resumen antes de abrir la guía completa.",
        "features_body": (
            """
<h2>Tipos de alertas</h2>
<p>Inicio de la retransmisión (gratis), cambio de categoría, próximas retransmisiones según la programación de Twitch, fin de la retransmisión, Drops, alertas de juegos, fechas de lanzamiento (IGDB) y sorteos gratuitos.</p>__SHOT:alerts__
<h2>Twitch Drops</h2>
<p>Explora las campañas de Drops activas en el chat, suscríbete a los resúmenes de nuevos Drops y accede a las retransmisiones en directo en las que se puede conseguir la recompensa, sin tener que buscar las páginas de las campañas manualmente. Premium: tipos de alertas más allá del inicio de la retransmisión.</p>__SHOTS:drops-catalog,drops-streams__
<h2>Destinos</h2>
<p>Chat privado, canal o grupo de Telegram con temas, webhook entrante de Discord, mensajes directos de Max o tu propio webhook JSON HTTPS con HMAC.</p>__SHOT:dest__
<h2>Configuración y sincronización</h2>
<p>Idioma, ajustes predeterminados del bot, temas, Premium, importación de seguidores de Twitch y sincronización automática opcional.</p>__SHOT:settings__
<h2>Historial, programación, chat</h2>
<p>Historial de alertas (7 días gratis / 60 en Premium), herramientas de programación de Twitch y una miniaplicación para ver y escribir en el chat de las retransmisiones desde Telegram.</p>__SHOTS:historial,programación,chat__
<h2>Clips de IA</h2>
<p>Premium / a la carta. Elige tu VOD: el bot busca hasta 5 momentos (chat «clip»/«клип», voz, picos de mensajes, audio alto) y crea clips nativos de Twitch. Opción automática para nuevas retransmisiones y una recopilación de los mejores clips del último día / 7 / 30 días (el enlace MP4 se conserva durante 3 días).</p>__SHOT:ai-clips__
<p><a href="/guide?lang=es">Lee la guía completa →</a></p>
"""
        ),
        "pricing_hero": "Precios",
        "pricing_lead": (
            """Plan gratuito para alertas de puesta en marcha; el plan Premium ofrece más funciones con Telegram Stars."""
        ),
        "pricing_body": (
            """
<h2>Gratis</h2>
<ul>
<li>Hasta 5 alertas activas</li>
<li>Tipo de inicio de transmisión</li>
<li>DM / canal / Discord / Max / webhook</li>
<li>Historial de alertas de 7 días</li>
</ul>
<h2>Premium</h2>
<p>Se paga con estrellas de Telegram. La cantidad en USD que aparece junto a las estrellas es orientativa (~0,015 $ por estrella al comprarlas; no es un tipo de cambio fijo).</p>
<ul>
<li>A la carta a partir de <strong>20 Estrellas</strong> (≈0,30 $) al mes</li>
<li>Plan completo: <strong>100 Estrellas</strong> (≈1,50 $) al mes</li>
<li>Anual: <strong>1000 Stars</strong> (≈15 $) · De por vida: <strong>2000 Stars</strong> (≈30 $)</li>
<li>Todos los tipos de alertas, sincronización de seguidores de Twitch, opciones avanzadas, clips de IA, historial más extenso, programación de publicaciones y mucho más</li>
<li>VOD por proxy: ve vídeos bajo demanda a través de un proxy cuando Twitch no esté disponible en tu país</li>
</ul>
<h2>Publicidad en el canal (para streamers)</h2>
<p>Haz que todas las interacciones del bot con tu canal de Twitch sean gratuitas para los usuarios, mantén tu visibilidad en la búsqueda de alertas de juegos cuando coincidas y aparece en las recomendaciones para los nuevos usuarios del bot (incluida la demo de bienvenida). Coste: <strong>300 estrellas</strong> (≈4,50 $) al mes — realiza el pago en el bot tras la verificación de propiedad mediante OAuth.</p>
<p>Cuando cualquier canal Premium (promocional o de pago, incluida la demo) está en directo, aparece una vista previa sin sonido debajo y como un widget flotante en la página web:</p>__TWITCH_LIVE_INLINE__
<p>Los planes y el proceso de pago se realizan directamente en el bot: <a href="https://t.me/twitchbot_game?start=site" target="_blank" rel="noopener noreferrer">Abre el bot →</a></p>
"""
        ),
        "lightbox_label": "Vista previa de la captura de pantalla",
        "lightbox_close": "Cerrar",
        "twitch_live_label": "En directo en Twitch",
        "twitch_live_close": "Cerrar",
        "blog_hero": "Artículos",
        "blog_lead": (
            """Breves tutoriales sobre cómo usar Twitch X Telegram: respuestas con función de búsqueda junto a la guía completa."""
        ),
        "blog_body": (
            """
<h2>Próximamente</h2>
<p>Publicaremos artículos específicos sobre la configuración, los destinos, la versión Premium, los horarios, el chat y los webhooks. Cada entrada responde a una pregunta y contiene un enlace a la sección correspondiente de la guía.</p>
<p>Mientras tanto, el manual completo ya está disponible:</p>
<ul>
<li><a href="/guide?lang=es">Guía de usuario</a></li>
<li><a href="/features?lang=es">Resumen de funciones</a></li>
<li><a href="/pricing?lang=es">Precios</a></li>
<li><a href="/webhook?lang=es">Documentación sobre webhooks</a></li>
</ul>
<p><a href="https://t.me/twitchbot_game?start=site" target="_blank" rel="noopener noreferrer">Abrir el bot →</a></p>
"""
        ),
    },

}


def normalize_lang(raw: str | None, *, default: str = "en") -> str:
    from i18n import DEFAULT_LOCALE, SUPPORTED_LOCALES

    fallback = default if default in SUPPORTED_LOCALES else DEFAULT_LOCALE
    if not raw:
        return fallback
    code = raw.strip().lower().replace("_", "-")
    if code in SUPPORTED_LOCALES:
        return code
    primary = code.split("-", 1)[0]
    if primary in SUPPORTED_LOCALES:
        return primary
    return fallback


def lang_from_accept(header: str | None) -> str:
    from i18n import DEFAULT_LOCALE, SUPPORTED_LOCALES

    if not header:
        return DEFAULT_LOCALE
    scored: list[tuple[float, str]] = []
    for item in header.split(","):
        item = item.strip()
        if not item:
            continue
        lang_part, _, rest = item.partition(";")
        q = 1.0
        if rest.startswith("q="):
            try:
                q = float(rest[2:].strip())
            except ValueError:
                q = 0.0
        scored.append((q, lang_part.strip().lower().replace("_", "-")))
    scored.sort(key=lambda pair: -pair[0])
    for _, code in scored:
        if code in SUPPORTED_LOCALES:
            return code
        primary = code.split("-", 1)[0]
        if primary in SUPPORTED_LOCALES:
            return primary
    return DEFAULT_LOCALE


def request_lang(query_lang: str | None, accept_language: str | None) -> str:
    if query_lang and query_lang.strip():
        return normalize_lang(query_lang)
    return lang_from_accept(accept_language)


_SAFE_REL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_CONTENT_TYPES = {
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".ico": "image/x-icon",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".eot": "application/vnd.ms-fontobject",
    ".otf": "font/otf",
    ".map": "application/json",
}


def safe_file(root: Path, rel: str) -> Path | None:
    """Resolve a relative path under root; reject traversal / odd chars."""
    raw = (rel or "").replace("\\", "/").lstrip("/")
    if not raw or not _SAFE_REL_RE.fullmatch(raw):
        return None
    parts = [p for p in raw.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return None
    try:
        root_resolved = root.resolve(strict=True)
    except OSError:
        return None
    candidate = root_resolved.joinpath(*parts)
    try:
        candidate = candidate.resolve(strict=True)
    except OSError:
        return None
    if root_resolved not in candidate.parents:
        return None
    return candidate if candidate.is_file() else None


def content_type_for(path: Path) -> str:
    return _CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")


def read_site_file(rel: str) -> tuple[bytes, str] | None:
    path = safe_file(SITE_DIR, rel)
    if path is None:
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return data, content_type_for(path)


def read_assets_file(rel: str) -> tuple[bytes, str] | None:
    path = safe_file(ASSETS_DIR, rel)
    if path is None:
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return data, content_type_for(path)


def _file_version(path: Path) -> str | None:
    try:
        return str(int(path.stat().st_mtime))
    except OSError:
        return None


def _resolve_public_asset(url_path: str) -> Path | None:
    """Map /site/… or /assets/… (no query) to a file under the matching root."""
    raw = (url_path or "").split("?", 1)[0].split("#", 1)[0]
    if raw.startswith("/site/"):
        return safe_file(SITE_DIR, raw[len("/site/") :])
    if raw.startswith("/assets/"):
        return safe_file(ASSETS_DIR, raw[len("/assets/") :])
    return None


def versioned_public_url(url: str) -> str:
    """Append ?v=<mtime> so browsers refetch when the file changes."""
    raw = (url or "").strip()
    if not raw or raw.startswith("data:") or raw.startswith("//"):
        return url
    path_part = raw
    prefix = ""
    for origin in ("https://twitchbot.games", "http://twitchbot.games"):
        if raw.startswith(origin + "/"):
            prefix = origin
            path_part = raw[len(origin) :]
            break
    path_only = path_part.split("?", 1)[0].split("#", 1)[0]
    path = _resolve_public_asset(path_only)
    if path is None:
        return url
    ver = _file_version(path)
    if ver is None:
        return url
    return f"{prefix}{path_only}?v={ver}"


_HTML_ASSET_RE = re.compile(
    r'(?P<pre>\b(?:src|href|content|data-image-src)\s*=\s*["\'])'
    r'(?P<url>(?:https?://twitchbot\.games)?/(?:site|assets)/[^"\'?#]+)'
    r'(?:[?#][^"\']*)?'
    r'(?P<post>["\'])',
    re.IGNORECASE,
)

_CSS_URL_RE = re.compile(
    r"url\(\s*(?P<quote>[\"']?)(?P<url>[^)\"'#?\s]+)(?:[?#][^)\"']*)?(?P=quote)\s*\)",
    re.IGNORECASE,
)


def apply_html_asset_versions(html: bytes) -> bytes:
    """Rewrite /site and /assets URLs in HTML with per-file mtime query."""
    try:
        text = html.decode("utf-8")
    except UnicodeDecodeError:
        return html

    def _sub(m: re.Match[str]) -> str:
        return m.group("pre") + versioned_public_url(m.group("url")) + m.group("post")

    return _HTML_ASSET_RE.sub(_sub, text).encode("utf-8")


def apply_css_asset_versions(css: bytes, css_rel: str) -> bytes:
    """Rewrite relative url(...) in a site CSS file to versioned /site/ paths."""
    try:
        text = css.decode("utf-8")
    except UnicodeDecodeError:
        return css
    css_dir = Path(css_rel.replace("\\", "/")).parent

    def _sub(m: re.Match[str]) -> str:
        raw = m.group("url").strip()
        quote = m.group("quote") or ""
        if (
            not raw
            or raw.startswith("data:")
            or raw.startswith("http://")
            or raw.startswith("https://")
            or raw.startswith("//")
        ):
            return m.group(0)
        if raw.startswith("/"):
            versioned = versioned_public_url(raw)
            return f"url({quote}{versioned}{quote})"
        # Relative to the CSS file (e.g. ../images/logo.png → /site/images/…).
        joined = (css_dir / raw).as_posix()
        parts = [p for p in joined.split("/") if p and p != "."]
        resolved: list[str] = []
        for part in parts:
            if part == "..":
                if resolved:
                    resolved.pop()
                continue
            resolved.append(part)
        public = "/site/" + "/".join(resolved)
        versioned = versioned_public_url(public)
        return f"url({quote}{versioned}{quote})"

    return _CSS_URL_RE.sub(_sub, text).encode("utf-8")


# Stillwater landing copy (index.html is the RU shell).
_LANDING = {
    "ru": {
        "title": "Twitch X Telegram — оповещения о стримах",
        "description": (
            "Старт стрима на Twitch, YouTube Live, TikTok, VK Play, GoodGame и Kick — "
            "в Telegram, Discord, Max или на ваш HTTPS webhook. Бесплатно и Premium за Stars."
        ),
        "og_description": "Оповещения о стримах в Telegram, Discord, Max или на ваш webhook.",
        "hero_img_alt": "Типы оповещений в боте",
        "nav_aria": "Навигация",
        "nav_features": "Возможности",
        "nav_pricing": "Тарифы",
        "nav_guide": "Инструкция",
        "nav_blog": "Статьи",
        "nav_start": "Открыть бота",
        "badge": "Оповещения о стримах",
        "h1": "Не пропустите стрим, который ждёте.",
        "lead": (
            "Выберите канал Twitch или ссылку на старт эфира YouTube Live, TikTok, "
            "VK Play Live, GoodGame или Kick; момент оповещения и куда слать — "
            "личка, канал, Discord, Max или подписанный webhook."
        ),
        "cta_tg": "Открыть в Telegram",
        "cta_phone": "Открыть в телефоне",
        "cta_phone_aria": "Открыть QR-код: бот в телефоне",
        "cta_guide": "Читать инструкцию",
        "stats_aria": "Кратко о тарифах",
        "stat_active": "Активных free",
        "stat_langs": "Языка UI",
        "stat_stars_n": "от 20",
        "stat_stars": "Stars ≈ 30 ₽",
        "footnote": (
            'Бесплатно: тип «начало стрима». <a href="/features?lang=ru">Возможности</a> '
            "и <a href=\"/pricing?lang=ru\">тарифы</a> — Premium открывает остальные типы, "
            "sync фолловов, продвинутые опции, историю, AI-клипы, Proxy VOD и другое."
        ),
        "live_pill": "Бот онлайн — статус",
        "cards_aria": "Возможности",
        "cards_hint": "Листайте карточки →",
        "card_alerts_t": "Типы оповещений",
        "card_alerts_d": (
            "Старт стрима, смена категории, schedule, конец эфира, Drops, игра, релизы и раздачи."
        ),
        "card_drops_t": "Каталог Drops",
        "card_drops_d": (
            "Активные кампании в чате и опциональный дайджест, когда появляются новые Drops."
        ),
        "card_drops_live_t": "Стримы с Drops",
        "card_drops_live_d": "Live по кампании, блок «как получить» и ссылка на подробности.",
        "card_dest_t": "Куда угодно",
        "card_dest_d": (
            "Личка, канал/группа Telegram (темы), Discord, Max или свой HTTPS webhook с HMAC."
        ),
        "card_settings_t": "Настройки",
        "card_settings_d": (
            "Premium, язык, sync, топики и настройки по умолчанию для новых оповещений."
        ),
        "card_history_t": "История",
        "card_history_d": "Что бот уже отправил: 7 дней бесплатно, 60 дней на Premium.",
        "card_schedule_t": "Расписание",
        "card_schedule_d": "Недельный мастер, слоты на день, отпуск и публикация на Twitch.",
        "card_chat_t": "Чат",
        "card_chat_d": "Mini App: смотреть и писать в чат стрима Twitch прямо из Telegram.",
        "card_ai_clips_t": "AI-клипы",
        "card_ai_clips_d": (
            "После стрима бот находит до 5 моментов в VOD и создаёт клипы на Twitch. Авто и компиляция."
        ),
        "compare_title": "Сравнение с аналогами",
        "compare_lead": (
            "Live, смена категории, конец, предстоящий, Drops, Discord и webhook — "
            "и сколько это стоит у нас и у платных сервисов. Зелёная колонка и "
            "подсветка строк — фичи, где мы заметно шире рынка."
        ),
        "footer_blurb": (
            "Оповещения о стримах с разных площадок для Telegram и Discord. "
            "Сделано Marfa. Не аффилировано с Twitch."
        ),
        "footer_contact": "Контакты",
        "footer_links": "Ссылки",
        "footer_home": "Главная",
        "footer_features": "Возможности",
        "footer_pricing": "Тарифы",
        "footer_guide": "Инструкция",
        "footer_blog": "Статьи",
        "footer_webhook": "Документация webhook",
        "footer_privacy": "Конфиденциальность",
        "footer_placeholders": "Плейсхолдеры",
        "footer_github": "GitHub",
        "footer_donate": "Донат",
        "footer_crypto": "Донат криптой",
        "lightbox_aria": "Просмотр",
        "lightbox_close": "Закрыть",
        "lightbox_qr_alt": "QR-код бота Twitch X Telegram",
        "lightbox_qr_aria": "QR-код бота",
        "lightbox_shot_aria": "Просмотр скриншота",
        "shot_open": "Открыть скриншот:",
        "alt_dest": "Куда слать",
        "alt_history": "История оповещений",
        "alt_schedule": "Управление расписанием",
        "alt_chat": "Чат стрима",
        "compare_feature": "Фича",
        "compare_legend_yes": "<strong class=\"yes\">Да</strong> — есть как продукт",
        "compare_legend_partial": "<strong class=\"partial\">~</strong> — похоже, но другая модель",
        "compare_legend_no": "<strong class=\"no\">Нет</strong> — публично не заявлено",
        "compare_legend_hl": "<strong>Подсветка строк</strong> — у нас есть, у большинства нет или иначе",
        "compare_note": (
            "Срез по публичным сайтам (Aximo, Streamcord, Twitch&nbsp;Alerts/Sunkwi, ttt.so, "
            "Stream-Alert, Satomi). Цены и состав тарифов меняются — актуальные "
            '<a href="/pricing?lang=ru">наши тарифы</a> и '
            '<a href="/features?lang=ru">возможности</a> в боте. '
            "★ = Telegram Stars; ₽ рядом — ориентир ≈1,5&nbsp;₽ за ★ при покупке Stars "
            "(не фиксированный курс)."
        ),
    },
    "en": {
        "title": "Twitch X Telegram — stream alerts",
        "description": (
            "Go-live for Twitch, YouTube Live, TikTok, VK Play, GoodGame, and Kick — "
            "in Telegram, Discord, Max, or your HTTPS webhook. Free plan + Premium Stars."
        ),
        "og_description": "Stream alerts in Telegram, Discord, Max, or your webhook.",
        "hero_img_alt": "Alert types in the bot",
        "nav_aria": "Navigation",
        "nav_features": "Features",
        "nav_pricing": "Pricing",
        "nav_guide": "Guide",
        "nav_blog": "Articles",
        "nav_start": "Open bot",
        "badge": "Stream alerts",
        "h1": "Never miss a stream you care about.",
        "lead": (
            "Pick a Twitch channel or a go-live link from YouTube Live, TikTok, "
            "VK Play Live, GoodGame, or Kick; choose when to notify and where to send it — "
            "DM, channel, Discord, Max, or a signed webhook."
        ),
        "cta_tg": "Open in Telegram",
        "cta_phone": "Open on phone",
        "cta_phone_aria": "Open QR code: bot on your phone",
        "cta_guide": "Read the guide",
        "stats_aria": "Pricing at a glance",
        "stat_active": "Active free",
        "stat_langs": "UI languages",
        "stat_stars_n": "from 20",
        "stat_stars": "Stars ≈ $0.30",
        "footnote": (
            'Free: stream-start type. <a href="/features?lang=en">Features</a> '
            'and <a href="/pricing?lang=en">pricing</a> — Premium unlocks other types, '
            "follow sync, advanced options, history, AI clips, Proxy VOD, and more."
        ),
        "live_pill": "Bot online — status",
        "cards_aria": "Features",
        "cards_hint": "Swipe cards →",
        "card_alerts_t": "Alert types",
        "card_alerts_d": (
            "Stream start, category change, schedule, stream end, Drops, games, releases, and giveaways."
        ),
        "card_drops_t": "Drops catalog",
        "card_drops_d": "Active campaigns in chat plus an optional digest when new Drops appear.",
        "card_drops_live_t": "Streams with Drops",
        "card_drops_live_d": "Live by campaign, how-to block, and a details link.",
        "card_dest_t": "Anywhere you need",
        "card_dest_d": (
            "DM, Telegram channel/group (topics), Discord, Max, or your own HTTPS webhook with HMAC."
        ),
        "card_settings_t": "Settings",
        "card_settings_d": "Premium, language, sync, topics, and defaults for new alerts.",
        "card_history_t": "History",
        "card_history_d": "What the bot already sent: 7 days free, 60 days on Premium.",
        "card_schedule_t": "Schedule",
        "card_schedule_d": "Weekly wizard, day slots, vacation, and publish to Twitch.",
        "card_chat_t": "Chat",
        "card_chat_d": "Mini App: watch and write Twitch stream chat from Telegram.",
        "card_ai_clips_t": "AI clips",
        "card_ai_clips_d": (
            "After a stream the bot finds up to 5 moments in your VOD and creates Twitch clips. Auto and compilation."
        ),
        "compare_title": "Compared with alternatives",
        "compare_lead": (
            "Live, category change, end, upcoming, Drops, Discord, and webhook — "
            "and what it costs here vs paid services. Green column and row highlights "
            "mark where we are clearly broader."
        ),
        "footer_blurb": (
            "Multi-platform stream alerts for Telegram and Discord. "
            "Built by Marfa. Not affiliated with Twitch."
        ),
        "footer_contact": "Contact",
        "footer_links": "Site links",
        "footer_home": "Home",
        "footer_features": "Features",
        "footer_pricing": "Pricing",
        "footer_guide": "Guide",
        "footer_blog": "Articles",
        "footer_webhook": "Webhook docs",
        "footer_privacy": "Privacy",
        "footer_placeholders": "Placeholders",
        "footer_github": "GitHub",
        "footer_donate": "Donate",
        "footer_crypto": "Crypto donate",
        "lightbox_aria": "Preview",
        "lightbox_close": "Close",
        "lightbox_qr_alt": "Twitch X Telegram bot QR code",
        "lightbox_qr_aria": "Bot QR code",
        "lightbox_shot_aria": "Screenshot preview",
        "shot_open": "Open screenshot:",
        "alt_dest": "Destinations",
        "alt_history": "Alert history",
        "alt_schedule": "Schedule tools",
        "alt_chat": "Stream chat",
        "compare_feature": "Feature",
        "compare_legend_yes": "<strong class=\"yes\">Yes</strong> — shipped as a product",
        "compare_legend_partial": "<strong class=\"partial\">~</strong> — similar, different model",
        "compare_legend_no": "<strong class=\"no\">No</strong> — not publicly offered",
        "compare_legend_hl": "<strong>Highlighted rows</strong> — we have it; most others don’t or do it differently",
        "compare_note": (
            "Based on public sites (Aximo, Streamcord, Twitch&nbsp;Alerts/Sunkwi, ttt.so, "
            "Stream-Alert, Satomi). Prices and plans change — see our "
            '<a href="/pricing?lang=en">pricing</a> and '
            '<a href="/features?lang=en">features</a>. '
            "★ = Telegram Stars; $ nearby is a rough guide, not a fixed rate."
        ),
    },
    "uk": {
        "title": "Twitch X Telegram — сповіщення про стріми",
        "description": (
            "Старт стріму на Twitch, YouTube Live, TikTok, VK Play, GoodGame і Kick — "
            "у Telegram, Discord, Max або на ваш HTTPS webhook. Безкоштовно і Premium за Stars."
        ),
        "og_description": "Сповіщення про стріми в Telegram, Discord, Max або на ваш webhook.",
        "hero_img_alt": "Типи сповіщень у боті",
        "nav_aria": "Навігація",
        "nav_features": "Можливості",
        "nav_pricing": "Тарифи",
        "nav_guide": "Інструкція",
        "nav_blog": "Статті",
        "nav_start": "Відкрити бота",
        "badge": "Сповіщення про стріми",
        "h1": "Не пропустіть стрім, на який чекаєте.",
        "lead": (
            "Оберіть канал Twitch або посилання на старт ефіру YouTube Live, TikTok, "
            "VK Play Live, GoodGame чи Kick; момент сповіщення і куди надсилати — "
            "особисті, канал, Discord, Max або підписаний webhook."
        ),
        "cta_tg": "Відкрити в Telegram",
        "cta_phone": "Відкрити на телефоні",
        "cta_phone_aria": "Відкрити QR-код: бот на телефоні",
        "cta_guide": "Читати інструкцію",
        "stats_aria": "Коротко про тарифи",
        "stat_active": "Активних free",
        "stat_langs": "Мови UI",
        "stat_stars_n": "від 20",
        "stat_stars": "Stars ≈ 30 ₽",
        "footnote": (
            'Безкоштовно: тип «початок стріму». <a href="/features?lang=uk">Можливості</a> '
            'і <a href="/pricing?lang=uk">тарифи</a> — Premium відкриває інші типи, '
            "sync фолловів, розширені опції, історію, AI-кліпи, Proxy VOD та інше."
        ),
        "live_pill": "Бот онлайн — статус",
        "cards_aria": "Можливості",
        "cards_hint": "Гортайте картки →",
        "card_alerts_t": "Типи сповіщень",
        "card_alerts_d": (
            "Старт стріму, зміна категорії, schedule, кінець ефіру, Drops, гра, релізи та роздачі."
        ),
        "card_drops_t": "Каталог Drops",
        "card_drops_d": "Активні кампанії в чаті та опційний дайджест, коли з’являються нові Drops.",
        "card_drops_live_t": "Стріми з Drops",
        "card_drops_live_d": "Live за кампанією, блок «як отримати» і посилання на деталі.",
        "card_dest_t": "Куди завгодно",
        "card_dest_d": (
            "Особисті, канал/група Telegram (теми), Discord, Max або свій HTTPS webhook з HMAC."
        ),
        "card_settings_t": "Налаштування",
        "card_settings_d": "Premium, мова, sync, топіки та типові налаштування для нових сповіщень.",
        "card_history_t": "Історія",
        "card_history_d": "Що бот уже надіслав: 7 днів безкоштовно, 60 днів на Premium.",
        "card_schedule_t": "Розклад",
        "card_schedule_d": "Тижневий майстер, слоти на день, відпустка і публікація на Twitch.",
        "card_chat_t": "Чат",
        "card_chat_d": "Mini App: дивитися і писати в чат стріму Twitch прямо з Telegram.",
        "card_ai_clips_t": "AI-кліпи",
        "card_ai_clips_d": (
            "Після стріму бот знаходить до 5 моментів у VOD і створює кліпи на Twitch. Авто і компіляція."
        ),
        "compare_title": "Порівняння з аналогами",
        "compare_lead": (
            "Live, зміна категорії, кінець, майбутній, Drops, Discord і webhook — "
            "і скільки це коштує в нас і в платних сервісів. Зелена колонка та "
            "підсвітка рядків — фічі, де ми помітно ширші."
        ),
        "footer_blurb": (
            "Сповіщення про стріми з різних платформ для Telegram і Discord. "
            "Зроблено Marfa. Не афілійовано з Twitch."
        ),
        "footer_contact": "Контакти",
        "footer_links": "Посилання",
        "footer_home": "Головна",
        "footer_features": "Можливості",
        "footer_pricing": "Тарифи",
        "footer_guide": "Інструкція",
        "footer_blog": "Статті",
        "footer_webhook": "Документація webhook",
        "footer_privacy": "Конфіденційність",
        "footer_placeholders": "Плейсхолдери",
        "footer_github": "GitHub",
        "footer_donate": "Донат",
        "footer_crypto": "Донат криптою",
        "lightbox_aria": "Перегляд",
        "lightbox_close": "Закрити",
        "lightbox_qr_alt": "QR-код бота Twitch X Telegram",
        "lightbox_qr_aria": "QR-код бота",
        "lightbox_shot_aria": "Перегляд скріншота",
        "shot_open": "Відкрити скріншот:",
        "alt_dest": "Куди надсилати",
        "alt_history": "Історія сповіщень",
        "alt_schedule": "Керування розкладом",
        "alt_chat": "Чат стріму",
        "compare_feature": "Фіча",
        "compare_legend_yes": "<strong class=\"yes\">Так</strong> — є як продукт",
        "compare_legend_partial": "<strong class=\"partial\">~</strong> — схоже, інша модель",
        "compare_legend_no": "<strong class=\"no\">Ні</strong> — публічно не заявлено",
        "compare_legend_hl": "<strong>Підсвітка рядків</strong> — у нас є, у більшості немає або інакше",
        "compare_note": (
            "Зріз за публічними сайтами (Aximo, Streamcord, Twitch&nbsp;Alerts/Sunkwi, ttt.so, "
            "Stream-Alert, Satomi). Ціни змінюються — актуальні "
            '<a href="/pricing?lang=uk">тарифи</a> і '
            '<a href="/features?lang=uk">можливості</a>. '
            "★ = Telegram Stars; ₽ поруч — орієнтир, не фіксований курс."
        ),
    },
    "it": {
        "title": "Twitch X Telegram — avvisi live",
        "description": (
            "Go-live per Twitch, YouTube Live, TikTok, VK Play, GoodGame e Kick — "
            "su Telegram, Discord, Max o il tuo webhook HTTPS. Piano gratis + Premium Stars."
        ),
        "og_description": "Avvisi live su Telegram, Discord, Max o il tuo webhook.",
        "hero_img_alt": "Tipi di avviso nel bot",
        "nav_aria": "Navigazione",
        "nav_features": "Funzioni",
        "nav_pricing": "Prezzi",
        "nav_guide": "Guida",
        "nav_blog": "Articoli",
        "nav_start": "Apri il bot",
        "badge": "Avvisi live",
        "h1": "Non perdere lo stream che aspetti.",
        "lead": (
            "Scegli un canale Twitch o un link go-live di YouTube Live, TikTok, "
            "VK Play Live, GoodGame o Kick; quando avvisare e dove inviare — "
            "DM, canale, Discord, Max o webhook firmato."
        ),
        "cta_tg": "Apri in Telegram",
        "cta_phone": "Apri sul telefono",
        "cta_phone_aria": "Apri QR: bot sul telefono",
        "cta_guide": "Leggi la guida",
        "stats_aria": "Prezzi in breve",
        "stat_active": "Attivi free",
        "stat_langs": "Lingue UI",
        "stat_stars_n": "da 20",
        "stat_stars": "Stars ≈ $0.30",
        "footnote": (
            'Gratis: tipo inizio live. <a href="/features?lang=it">Funzioni</a> '
            'e <a href="/pricing?lang=it">prezzi</a> — Premium sblocca altri tipi, '
            "sync follow, opzioni avanzate, cronologia, AI clip, Proxy VOD e altro."
        ),
        "live_pill": "Bot online — stato",
        "cards_aria": "Funzioni",
        "cards_hint": "Scorri le card →",
        "card_alerts_t": "Tipi di avviso",
        "card_alerts_d": (
            "Inizio live, cambio categoria, schedule, fine stream, Drops, giochi, uscite e giveaway."
        ),
        "card_drops_t": "Catalogo Drops",
        "card_drops_d": "Campagne attive in chat e digest opzionale quando compaiono nuovi Drops.",
        "card_drops_live_t": "Stream con Drops",
        "card_drops_live_d": "Live per campagna, blocco come ottenerli e link ai dettagli.",
        "card_dest_t": "Dove serve",
        "card_dest_d": (
            "DM, canale/gruppo Telegram (topic), Discord, Max o il tuo webhook HTTPS con HMAC."
        ),
        "card_settings_t": "Impostazioni",
        "card_settings_d": "Premium, lingua, sync, topic e default per i nuovi avvisi.",
        "card_history_t": "Cronologia",
        "card_history_d": "Cosa il bot ha già inviato: 7 giorni gratis, 60 con Premium.",
        "card_schedule_t": "Schedule",
        "card_schedule_d": "Wizard settimanale, slot giornalieri, ferie e pubblicazione su Twitch.",
        "card_chat_t": "Chat",
        "card_chat_d": "Mini App: guarda e scrivi nella chat dello stream Twitch da Telegram.",
        "card_ai_clips_t": "Clip AI",
        "card_ai_clips_d": (
            "Dopo lo stream il bot trova fino a 5 momenti nel VOD e crea clip su Twitch. Auto e compilazione."
        ),
        "compare_title": "Confronto con le alternative",
        "compare_lead": (
            "Live, cambio categoria, fine, upcoming, Drops, Discord e webhook — "
            "e quanto costa qui rispetto ai servizi a pagamento. Colonna verde e "
            "righe evidenziate: dove siamo chiaramente più ampi."
        ),
        "footer_blurb": (
            "Avvisi multi-piattaforma per Telegram e Discord. "
            "Fatto da Marfa. Non affiliato a Twitch."
        ),
        "footer_contact": "Contatti",
        "footer_links": "Link",
        "footer_home": "Home",
        "footer_features": "Funzioni",
        "footer_pricing": "Prezzi",
        "footer_guide": "Guida",
        "footer_blog": "Articoli",
        "footer_webhook": "Docs webhook",
        "footer_privacy": "Privacy",
        "footer_placeholders": "Placeholder",
        "footer_github": "GitHub",
        "footer_donate": "Donazione",
        "footer_crypto": "Donazione crypto",
        "lightbox_aria": "Anteprima",
        "lightbox_close": "Chiudi",
        "lightbox_qr_alt": "QR del bot Twitch X Telegram",
        "lightbox_qr_aria": "QR del bot",
        "lightbox_shot_aria": "Anteprima screenshot",
        "shot_open": "Apri screenshot:",
        "alt_dest": "Destinazioni",
        "alt_history": "Cronologia avvisi",
        "alt_schedule": "Gestione schedule",
        "alt_chat": "Chat dello stream",
        "compare_feature": "Funzione",
        "compare_legend_yes": "<strong class=\"yes\">Sì</strong> — offerto come prodotto",
        "compare_legend_partial": "<strong class=\"partial\">~</strong> — simile, modello diverso",
        "compare_legend_no": "<strong class=\"no\">No</strong> — non dichiarato pubblicamente",
        "compare_legend_hl": "<strong>Righe evidenziate</strong> — ce l’abbiamo; la maggior parte no o altrimenti",
        "compare_note": (
            "Da siti pubblici (Aximo, Streamcord, Twitch&nbsp;Alerts/Sunkwi, ttt.so, "
            "Stream-Alert, Satomi). Prezzi e piani cambiano — vedi "
            '<a href="/pricing?lang=it">prezzi</a> e '
            '<a href="/features?lang=it">funzioni</a>. '
            "★ = Telegram Stars; $ vicino è orientativo, non un tasso fisso."
        ),
    },
    "es": {
        "title": "Twitch X Telegram: alertas de retransmisiones",
        "description": (
            """Puesta en marcha para Twitch, YouTube Live, TikTok, VK Play, GoodGame y Kick: en Telegram, Discord, Max o tu webhook HTTPS. Plan gratuito + Estrellas Premium."""
        ),
        "og_description": "Recibe alertas en Telegram, Discord, Max o tu webhook.",
        "hero_img_alt": "Tipos de alertas en el bot",
        "nav_aria": "Navegación",
        "nav_features": "Características",
        "nav_pricing": "Precios",
        "nav_guide": "Guía",
        "nav_blog": "Artículos",
        "nav_start": "Abrir bot",
        "badge": "Alertas de streaming",
        "h1": "No te pierdas nunca una retransmisión que te interese.",
        "lead": (
            """Elige un canal de Twitch o un enlace de retransmisión en directo de YouTube Live, TikTok, VK Play Live, GoodGame o Kick; decide cuándo enviar la notificación y dónde: por mensaje directo, en el canal, en Discord, en Max o mediante un webhook firmado."""
        ),
        "cta_tg": "Abrir en Telegram",
        "cta_phone": "Abrir en el móvil",
        "cta_phone_aria": "Abre el código QR: bot en tu móvil",
        "cta_guide": "Lee la guía",
        "stats_aria": "Resumen de precios",
        "stat_active": "Activo y gratuito",
        "stat_langs": "Idiomas de la interfaz de usuario",
        "stat_stars_n": "a partir de 20",
        "stat_stars": "Estrellas ≈ 0,30 $",
        "footnote": (
            """Gratis: tipo «stream-start». <a href="/features?lang=es">Características</a> y <a href="/pricing?lang=es">precios</a>: la versión Premium desbloquea otros tipos, sincronización de seguidores, opciones avanzadas, historial, clips de IA, VOD por proxy y mucho más."""
        ),
        "live_pill": "Bot en línea — estado",
        "cards_aria": "Características",
        "cards_hint": "Tarjetas magnéticas →",
        "card_alerts_t": "Tipos de alertas",
        "card_alerts_d": (
            """Inicio de la retransmisión, cambio de categoría, programación, fin de la retransmisión, «drops», juegos, lanzamientos y sorteos."""
        ),
        "card_drops_t": "Catálogo de Drops",
        "card_drops_d": (
            "Campañas activas en el chat, además de un resumen opcional cuando aparecen nuevos «Drops»."
        ),
        "card_drops_live_t": "Arroyos con saltos",
        "card_drops_live_d": "Por campaña, guía práctica y enlace a más detalles.",
        "card_dest_t": "Dondequiera que lo necesites",
        "card_dest_d": (
            """Mensajes directos, canal o grupo de Telegram (temas), Discord, Max o tu propio webhook HTTPS con HMAC."""
        ),
        "card_settings_t": "Configuración",
        "card_settings_d": (
            "Premium, idioma, sincronización, temas y valores predeterminados para las nuevas alertas."
        ),
        "card_history_t": "Historia",
        "card_history_d": (
            "Lo que el bot ya ha enviado: 7 días gratis, 60 días en la versión Premium."
        ),
        "card_schedule_t": "Calendario",
        "card_schedule_d": (
            "Asistente semanal, franjas horarias diarias, vacaciones y publicación en Twitch."
        ),
        "card_chat_t": "Chat",
        "card_chat_d": (
            "Mini-app: mira y escribe en el chat de una retransmisión de Twitch desde Telegram."
        ),
        "card_ai_clips_t": "Vídeos de IA",
        "card_ai_clips_d": (
            """Tras una retransmisión, el bot busca hasta 5 momentos destacados en tu vídeo bajo demanda (VOD) y crea clips de Twitch. Automáticos y recopilatorios."""
        ),
        "compare_title": "En comparación con otras opciones",
        "compare_lead": (
            """En directo, cambio de categoría, fin, próximas emisiones, Drops, Discord y webhook, y cuánto cuesta aquí en comparación con los servicios de pago. Las columnas y filas resaltadas en verde indican los ámbitos en los que nuestra oferta es claramente más amplia."""
        ),
        "footer_blurb": (
            """Alertas de retransmisiones multiplataforma para Telegram y Discord. Desarrollado por Marfa. No está afiliado a Twitch."""
        ),
        "footer_contact": "Contacto",
        "footer_links": "Enlaces del sitio",
        "footer_home": "Inicio",
        "footer_features": "Características",
        "footer_pricing": "Precios",
        "footer_guide": "Guía",
        "footer_blog": "Artículos",
        "footer_webhook": "Documentación sobre webhooks",
        "footer_privacy": "Privacidad",
        "footer_placeholders": "Marcadores de posición",
        "footer_github": "GitHub",
        "footer_donate": "Donar",
        "footer_crypto": "Donación en criptomonedas",
        "lightbox_aria": "Vista previa",
        "lightbox_close": "Cerrar",
        "lightbox_qr_alt": "Código QR del bot de Twitch X Telegram",
        "lightbox_qr_aria": "Código QR del bot",
        "lightbox_shot_aria": "Vista previa de la captura de pantalla",
        "shot_open": "Captura de pantalla abierta:",
        "alt_dest": "Destinos",
        "alt_history": "Historial de alertas",
        "alt_schedule": "Herramientas de planificación",
        "alt_chat": "Chat en directo",
        "compare_feature": "Característica",
        "compare_legend_yes": (
            """<strong class="yes">Sí</strong> — se envía como un producto"""
        ),
        "compare_legend_partial": (
            """<strong class="partial">~</strong> — similar, modelo diferente"""
        ),
        "compare_legend_no": (
            """<strong class="no">No</strong>, no cotiza en bolsa"""
        ),
        "compare_legend_hl": (
            """<strong>Filas resaltadas</strong>: nosotros lo tenemos; la mayoría de los demás no lo tienen o lo hacen de otra manera"""
        ),
        "compare_note": (
            """Basado en sitios web públicos (Aximo, Streamcord, Twitch Alerts/Sunkwi, ttt.so, Stream-Alert, Satomi). Los precios y las tarifas pueden variar; consulta nuestra <a href="/pricing?lang=es">sección de precios</a> y <a href="/features?lang=es">características</a>. ★ = Telegram Stars; el símbolo $ que aparece junto a cada precio es orientativo, no es una tarifa fija."""
        ),
    },

}

# Shared EN compare matrix for non-RU landings (cells stay English).
_COMPARE_CELL_EN = (
    ("Фича", "Feature"),
    ("Live (старт стрима)", "Live (stream start)"),
    ("Да · free до&nbsp;5", "Yes · free up to&nbsp;5"),
    ("Да · платный интервал", "Yes · paid interval"),
    ("Да · free/Pro", "Yes · free/Pro"),
    ("Да · free/Premium", "Yes · free/Premium"),
    ("Да · free+", "Yes · free+"),
    ("Да · за пост", "Yes · per post"),
    ("Да · Pro", "Yes · Pro"),
    ("Category (смена категории)", "Category (game change)"),
    ("Да · алерт о смене · от&nbsp;20★", "Yes · change alert · from&nbsp;20★"),
    ("~ фильтр игры, не смена", "~ game filter, not change"),
    ("~ правит пост", "~ edits the post"),
    ("End (конец эфира)", "End (stream end)"),
    ("Да · от&nbsp;20★", "Yes · from&nbsp;20★"),
    ("~ VOD/запись, не end-алерт", "~ VOD/recording, not end alert"),
    ("Да · cleanup Pro", "Yes · cleanup Pro"),
    ("~ правка/удаление", "~ edit/delete"),
    ("Да · Streamer+", "Yes · Streamer+"),
    ("Да · правка/удаление", "Yes · edit/delete"),
    ("Upcoming (расписание Twitch)", "Upcoming (Twitch schedule)"),
    ("~ sync в Discord events · Pro", "~ sync to Discord events · Pro"),
    ("Да · каталог + live · от&nbsp;20★", "Yes · catalog + live · from&nbsp;20★"),
    ("Да · кампании", "Yes · campaigns"),
    ("Да · free", "Yes · free"),
    ("Нет (Telegram)", "No (Telegram)"),
    ("Да · native", "Yes · native"),
    ("Нет (TG/VK)", "No (TG/VK)"),
    ("Webhook (свой HTTPS)", "Webhook (your HTTPS)"),
    ("Да · JSON+HMAC · free", "Yes · JSON+HMAC · free"),
    ("~ Discord webhook · Pro", "~ Discord webhook · Pro"),
    ("~ Discord webhook · Premium", "~ Discord webhook · Premium"),
    ("Да · ссылка /team/… · free/⭐", "Yes · /team/… link · free/⭐"),
    ("Отслеживание релизов", "Release tracking"),
    ("Да · IGDB · free до&nbsp;5", "Yes · IGDB · free up to&nbsp;5"),
    ("Мониторинг скидок", "Deal monitoring"),
    ("Да · раздачи / ITAD · free до&nbsp;5", "Yes · giveaways / ITAD · free up to&nbsp;5"),
    ("Да · мониторинг от&nbsp;20★ · списки free", "Yes · monitor from&nbsp;20★ · lists free"),
    ("AI-клипы", "AI clips"),
    ("Да · из VOD · от&nbsp;20★", "Yes · from VOD · from&nbsp;20★"),
    ("Да · просмотр VOD, если Twitch недоступен · от&nbsp;20★",
     "Yes · watch VOD when Twitch is blocked · from&nbsp;20★"),
    ("Стоимость", "Pricing"),
    (
        "Live free · типы / опции à&nbsp;la&nbsp;carte от&nbsp;20★/мес (≈30&nbsp;₽) ·\n"
        "              полный Premium 100★/мес (≈150&nbsp;₽) · 1000★/год (≈1&nbsp;500&nbsp;₽) ·\n"
        "              2000★ lifetime (≈3&nbsp;000&nbsp;₽)",
        "Live free · types / options à&nbsp;la&nbsp;carte from&nbsp;20★/mo · "
        "full Premium 100★/mo · 1000★/yr · 2000★ lifetime",
    ),
    ("Pro ≈$10 · Expert ≈$25 · Ultra ≈$40/мес", "Pro ≈$10 · Expert ≈$25 · Ultra ≈$40/mo"),
    ("Pro $2.99/мес", "Pro $2.99/mo"),
    ("Premium: Discord Nitro-style sub / саб Twitch",
     "Premium: Discord Nitro-style sub / Twitch sub"),
    ("Streamer $5 · Pro $39/мес", "Streamer $5 · Pro $39/mo"),
    ("~8 коинов за пост в TG", "~8 coins per TG post"),
    ("Satomi Pro через Steam (цена кошелька)", "Satomi Pro via Steam (wallet price)"),
)


def _landing_copy(lang: str) -> dict[str, str]:
    loc = lang if lang in _LANDING else "ru"
    return _LANDING[loc]


def _home_href(lang: str) -> str:
    return "/" if lang == "ru" else f"/?lang={lang}"


def _replace_tag_inner(
    text: str,
    open_prefix: str,
    close: str,
    new_inner: str,
    *,
    count: int = 1,
) -> str:
    """Replace inner HTML of open_prefix…>…close (linear scan, no ReDoS)."""
    out = text
    pos = 0
    replaced = 0
    while replaced < count:
        start = out.find(open_prefix, pos)
        if start < 0:
            break
        gt = out.find(">", start)
        if gt < 0:
            break
        end = out.find(close, gt + 1)
        if end < 0:
            break
        out = out[: gt + 1] + new_inner + out[end:]
        pos = gt + 1 + len(new_inner) + len(close)
        replaced += 1
    return out


def _replace_attr_value(text: str, attr_prefix: str, new_value: str) -> str:
    """Replace content=\"…\" after a fixed attr prefix (linear)."""
    start = text.find(attr_prefix)
    if start < 0:
        return text
    # attr_prefix ends at content="
    q0 = start + len(attr_prefix)
    if q0 > len(text) or text[q0 - 1] != '"':
        # prefix must include the opening quote as last char
        return text
    q1 = text.find('"', q0)
    if q1 < 0:
        return text
    return text[:q0] + new_value + text[q1:]


def _replace_hreflang_cluster(text: str, replacement: str) -> str:
    """Swap the consecutive <link rel=\"alternate\" …> block (linear)."""
    needle = '<link rel="alternate"'
    start = text.find(needle)
    if start < 0:
        return text
    line_start = text.rfind("\n", 0, start) + 1
    pos = start
    while True:
        ws = pos
        while ws < len(text) and text[ws] in " \t\r\n":
            ws += 1
        if not text.startswith(needle, ws):
            break
        gt = text.find(">", ws)
        if gt < 0:
            break
        pos = gt + 1
    return text[:line_start] + replacement + text[pos:]


def _remove_href_anchors(
    text: str, href: str, *, count: int = 1, wrap_li: bool = False
) -> str:
    """Remove <a href=…>…</a> (optionally wrapped in <li>) via find, not regex."""
    out = text
    removed = 0
    while removed < count:
        if wrap_li:
            needle = f'<li><a href="{href}"'
        else:
            needle = f'<a href="{href}"'
        start = out.find(needle)
        if start < 0:
            break
        end = out.find("</a>", start)
        if end < 0:
            break
        end += len("</a>")
        if wrap_li:
            close_li = out.find("</li>", end)
            if close_li < 0:
                break
            end = close_li + len("</li>")
        while end < len(out) and out[end] in " \t\r\n":
            end += 1
        out = out[:start] + out[end:]
        removed += 1
    return out


def _replace_after_h1_paragraph(
    text: str, section_marker: str, new_inner: str
) -> str:
    """Inside section_marker, replace the first <p>…</p> after </h1> (linear)."""
    section = text.find(section_marker)
    if section < 0:
        return text
    h1_end = text.find("</h1>", section)
    if h1_end < 0:
        return text
    p_open = text.find("<p>", h1_end)
    if p_open < 0 or p_open - h1_end > 80:
        return text
    p_close = text.find("</p>", p_open)
    if p_close < 0:
        return text
    return (
        text[: p_open + len("<p>")]
        + f"\n          {new_inner}\n        "
        + text[p_close:]
    )


def _apply_landing_locale(text: str, lang: str) -> str:
    """Rewrite RU Stillwater shell into a localized landing with SEO tags."""
    loc = lang if lang in _LANDING else "ru"
    c = _landing_copy(loc)
    ru = _LANDING["ru"]
    esc = html.escape
    origin = public_origin()
    canonical = _page_canonical("/", loc)
    og_locale = _OG_LOCALE.get(loc, "en_US")
    home = _home_href(loc)

    text = text.replace('<html lang="ru">', f'<html lang="{esc(loc)}">', 1)
    text = _replace_tag_inner(text, "<title", "</title>", esc(c["title"]))
    text = _replace_attr_value(
        text,
        '<meta name="description" content="',
        esc(c["description"], quote=True),
    )
    # Canonical: rewrite whole tag so optional " /" forms stay one line.
    can_start = text.find('<link rel="canonical"')
    if can_start >= 0:
        can_gt = text.find(">", can_start)
        if can_gt >= 0:
            text = (
                text[:can_start]
                + f'<link rel="canonical" href="{esc(canonical, quote=True)}">'
                + text[can_gt + 1 :]
            )
    text = _replace_hreflang_cluster(
        text, "  " + _hreflang_links("/").replace("\n", "\n  ")
    )
    text = _replace_attr_value(
        text, '<meta property="og:locale" content="', esc(og_locale)
    )
    text = _replace_attr_value(
        text,
        '<meta property="og:title" content="',
        esc(c["title"], quote=True),
    )
    text = _replace_attr_value(
        text,
        '<meta property="og:description" content="',
        esc(c["og_description"], quote=True),
    )
    text = _replace_attr_value(
        text,
        '<meta property="og:url" content="',
        esc(canonical, quote=True),
    )
    text = _replace_attr_value(
        text,
        '<meta name="twitter:title" content="',
        esc(c["title"], quote=True),
    )
    text = _replace_attr_value(
        text,
        '<meta name="twitter:description" content="',
        esc(c["og_description"], quote=True),
    )
    # JSON-LD only — do not touch hreflang/canonical hrefs that share the origin.
    ld_open = '<script type="application/ld+json">'
    ld_start = text.find(ld_open)
    if ld_start >= 0:
        ld_end = text.find("</script>", ld_start)
        if ld_end >= 0:
            block = text[ld_start : ld_end + len("</script>")]
            if loc != "ru":
                block = block.replace(f'"{origin}/"', f'"{canonical}"')
                block = block.replace(
                    '"inLanguage":["ru","en","uk","it","es"]',
                    f'"inLanguage":["{loc}"]',
                    1,
                )
                block = block.replace(
                    "Оповещения о старте стримов с Twitch и других площадок в Telegram, Discord, Max или webhook.",
                    c["og_description"],
                    1,
                )
            text = text[:ld_start] + block + text[ld_end + len("</script>") :]

    text = text.replace("__LANG_SWITCH__", _lang_switch("/", loc), 1)
    text = text.replace('href="/"', f'href="{esc(home, quote=True)}"', 1)
    text = text.replace(
        'aria-label="Навигация"',
        f'aria-label="{esc(c["nav_aria"], quote=True)}"',
        1,
    )

    # Nav labels (shell is RU).
    if loc != "ru":
        text = text.replace(
            f'>{ru["nav_features"]}</a>',
            f'>{esc(c["nav_features"])}</a>',
            1,
        )
        text = text.replace(
            f'>{ru["nav_pricing"]}</a>',
            f'>{esc(c["nav_pricing"])}</a>',
            1,
        )
        text = text.replace(
            f'>{ru["nav_guide"]}</a>',
            f'>{esc(c["nav_guide"])}</a>',
            1,
        )
        text = text.replace(
            f'>{ru["nav_blog"]}</a>',
            f'>{esc(c["nav_blog"])}</a>',
            1,
        )
        text = text.replace(
            f'>{ru["nav_start"]}</a>',
            f'>{esc(c["nav_start"])}</a>',
            1,
        )

    # Point chrome links at this locale (blog stays RU-only).
    for path in ("/features", "/pricing", "/guide", "/webhook", "/privacy", "/placeholders"):
        text = text.replace(f"{path}?lang=ru", f"{path}?lang={loc}")
    if loc != "ru":
        # Footer <li> first, then remaining nav <a> (blog is RU-only).
        text = _remove_href_anchors(
            text, "/blog?lang=ru", count=1, wrap_li=True
        )
        text = _remove_href_anchors(text, "/blog?lang=ru", count=2)

    # Hero + CTAs + stats + footnote.
    text = text.replace(
        f'alt="{ru["hero_img_alt"]}"',
        f'alt="{esc(c["hero_img_alt"], quote=True)}"',
        1,
    )
    text = text.replace(
        f'</span> {ru["badge"]}</div>',
        f'</span> {esc(c["badge"])}</div>',
        1,
    )
    text = text.replace(f"<h1>{ru['h1']}</h1>", f"<h1>{esc(c['h1'])}</h1>", 1)
    # Lead paragraph: first <p> after </h1> inside hero (linear).
    text = _replace_after_h1_paragraph(text, '<div class="hero">', c["lead"])
    text = text.replace(ru["cta_tg"], c["cta_tg"], 1)
    text = text.replace(
        f'aria-label="{ru["cta_phone_aria"]}"',
        f'aria-label="{esc(c["cta_phone_aria"], quote=True)}"',
        1,
    )
    text = text.replace(ru["cta_phone"], c["cta_phone"], 1)
    text = text.replace(ru["cta_guide"], c["cta_guide"], 1)
    text = text.replace(
        f'aria-label="{ru["stats_aria"]}"',
        f'aria-label="{esc(c["stats_aria"], quote=True)}"',
        1,
    )
    text = text.replace(ru["stat_active"], c["stat_active"], 1)
    text = text.replace(ru["stat_langs"], c["stat_langs"], 1)
    text = text.replace(
        f"<strong>{ru['stat_stars_n']}</strong>",
        f"<strong>{esc(c['stat_stars_n'])}</strong>",
        1,
    )
    text = text.replace(ru["stat_stars"], c["stat_stars"], 1)
    text = _replace_tag_inner(
        text,
        '<p class="footnote"',
        "</p>",
        f"\n          {c['footnote']}\n        ",
    )

    text = text.replace(
        f'aria-label="{ru["cards_aria"]}"',
        f'aria-label="{esc(c["cards_aria"], quote=True)}"',
        1,
    )
    text = text.replace(ru["live_pill"], c["live_pill"], 1)
    text = text.replace(ru["cards_hint"], c["cards_hint"], 1)

    card_map = (
        ("card_alerts_t", "card_alerts_d"),
        ("card_drops_t", "card_drops_d"),
        ("card_drops_live_t", "card_drops_live_d"),
        ("card_dest_t", "card_dest_d"),
        ("card_settings_t", "card_settings_d"),
        ("card_history_t", "card_history_d"),
        ("card_schedule_t", "card_schedule_d"),
        ("card_chat_t", "card_chat_d"),
        ("card_ai_clips_t", "card_ai_clips_d"),
    )
    for t_key, d_key in card_map:
        text = text.replace(ru[t_key], c[t_key], 1)
        text = text.replace(ru[d_key], c[d_key], 1)
        # alt / aria on card media often mirrors title
        text = text.replace(
            f'alt="{ru[t_key]}"',
            f'alt="{esc(c[t_key], quote=True)}"',
            1,
        )

    text = text.replace(ru["compare_title"], c["compare_title"], 1)
    # compare-head lead: first <p> after </h2> (linear; section has no <h1>).
    ch = text.find('<div class="compare-head">')
    if ch >= 0:
        h2_end = text.find("</h2>", ch)
        if h2_end >= 0:
            p_open = text.find("<p>", h2_end)
            if 0 <= p_open - h2_end <= 80:
                p_close = text.find("</p>", p_open)
                if p_close >= 0:
                    text = (
                        text[: p_open + len("<p>")]
                        + f"\n        {c['compare_lead']}\n      "
                        + text[p_close:]
                    )
    if loc != "ru":
        text = text.replace(ru["alt_dest"], c["alt_dest"])
        text = text.replace(ru["alt_history"], c["alt_history"])
        text = text.replace(ru["alt_schedule"], c["alt_schedule"])
        text = text.replace(ru["alt_chat"], c["alt_chat"])
        # Full aria-labels (RU shell uses lowercase titles after the colon).
        aria_ru = (
            ("типы оповещений", "card_alerts_t"),
            ("каталог Drops", "card_drops_t"),
            ("стримы с Drops", "card_drops_live_t"),
            ("куда слать", "card_dest_t"),
            ("настройки", "card_settings_t"),
            ("история оповещений", "card_history_t"),
            ("управление расписанием", "card_schedule_t"),
            ("чат стрима", "card_chat_t"),
            ("AI-клипы", "card_ai_clips_t"),
        )
        for ru_tail, key in aria_ru:
            text = text.replace(
                f'aria-label="{ru["shot_open"]} {ru_tail}"',
                f'aria-label="{esc(c["shot_open"] + " " + c[key], quote=True)}"',
            )
        text = text.replace(ru["compare_legend_yes"], c["compare_legend_yes"], 1)
        text = text.replace(ru["compare_legend_partial"], c["compare_legend_partial"], 1)
        text = text.replace(ru["compare_legend_no"], c["compare_legend_no"], 1)
        text = text.replace(ru["compare_legend_hl"], c["compare_legend_hl"], 1)
        text = _replace_tag_inner(
            text,
            '<p class="compare-note"',
            "</p>",
            f"\n      {c['compare_note']}\n    ",
        )
        for src, dst in sorted(_COMPARE_CELL_EN, key=lambda p: -len(p[0])):
            text = text.replace(src, dst)
        text = text.replace(">Нет<", ">No<")
        text = text.replace(">Да<", ">Yes<")

    # Footer chrome (first matching blocks).
    text = text.replace(f"<p>{ru['footer_blurb']}</p>", f"<p>{esc(c['footer_blurb'])}</p>", 1)
    text = text.replace(f"<h4>{ru['footer_contact']}</h4>", f"<h4>{esc(c['footer_contact'])}</h4>", 1)
    text = text.replace(f"<h4>{ru['footer_links']}</h4>", f"<h4>{esc(c['footer_links'])}</h4>", 1)
    text = text.replace(
        f'<li><a href="{esc(home, quote=True)}">{ru["footer_home"]}</a></li>',
        f'<li><a href="{esc(home, quote=True)}">{esc(c["footer_home"])}</a></li>',
        1,
    )
    # Fallback if home link still points at bare "/" in footer list.
    text = text.replace(
        f'<li><a href="/">{ru["footer_home"]}</a></li>',
        f'<li><a href="{esc(home, quote=True)}">{esc(c["footer_home"])}</a></li>',
        1,
    )
    for key, path in (
        ("footer_features", f"/features?lang={loc}"),
        ("footer_pricing", f"/pricing?lang={loc}"),
        ("footer_guide", f"/guide?lang={loc}"),
        ("footer_webhook", f"/webhook?lang={loc}"),
        ("footer_privacy", f"/privacy?lang={loc}"),
        ("footer_placeholders", f"/placeholders?lang={loc}"),
    ):
        text = text.replace(
            f">{ru[key]}</a></li>",
            f">{esc(c[key])}</a></li>",
            1,
        )
    text = text.replace(f">{ru['footer_github']}</a></li>", f">{esc(c['footer_github'])}</a></li>", 1)
    text = text.replace(f">{ru['footer_donate']}</a></li>", f">{esc(c['footer_donate'])}</a></li>", 1)
    text = text.replace(f">{ru['footer_crypto']}</a></li>", f">{esc(c['footer_crypto'])}</a></li>", 1)

    text = text.replace(
        f'aria-label="{ru["lightbox_aria"]}"',
        f'aria-label="{esc(c["lightbox_aria"], quote=True)}"',
        1,
    )
    text = text.replace(
        f'aria-label="{ru["lightbox_close"]}"',
        f'aria-label="{esc(c["lightbox_close"], quote=True)}"',
        1,
    )
    text = text.replace(ru["lightbox_qr_alt"], c["lightbox_qr_alt"], 1)
    text = text.replace(ru["lightbox_qr_aria"], c["lightbox_qr_aria"])
    text = text.replace(ru["lightbox_shot_aria"], c["lightbox_shot_aria"])

    # Nav/feature hrefs already rewritten; ensure CTA guide uses locale.
    text = text.replace('href="/guide?lang=ru"', f'href="/guide?lang={loc}"')
    return text


def landing_page(lang: str = "ru") -> bytes | None:
    """Localized Stillwater landing. Bare `/` defaults to RU (marketing + GSC)."""
    raw_lang = (lang or "ru").strip().lower()
    loc = raw_lang if raw_lang in _LANDING else "ru"
    got = read_site_file("index.html")
    if got is None:
        return None
    raw = got[0]
    try:
        text = strip_marks(raw.decode("utf-8"))
    except UnicodeDecodeError:
        return apply_html_asset_versions(raw)
    if "__LANG_SWITCH__" not in text:
        return None
    text = _apply_landing_locale(text, loc)
    widget = twitch_live_widget_html(loc)
    if 'id="twitch-live"' not in text and "</body>" in text:
        text = text.replace("</body>", widget + "\n</body>", 1)
    return apply_html_asset_versions(strip_marks(text).encode("utf-8"))


def sitemap_bytes() -> bytes | None:
    got = read_site_file("sitemap.xml")
    return None if got is None else got[0]


def robots_bytes() -> bytes | None:
    got = read_site_file("robots.txt")
    return None if got is None else got[0]


def llms_txt_bytes() -> bytes | None:
    got = read_site_file("llms.txt")
    return None if got is None else got[0]


_LEADING_H1_RE = re.compile(r"^\s*<h1\b[^>]*>.*?</h1>\s*", re.IGNORECASE | re.DOTALL)


def extract_body_and_title(raw_html: str) -> tuple[str, str | None]:
    title_m = _TITLE_RE.search(raw_html)
    title = html.unescape(title_m.group(1).strip()) if title_m else None
    body_m = _BODY_RE.search(raw_html)
    body = body_m.group(1).strip() if body_m else raw_html
    return body, title


def strip_leading_h1(content_html: str) -> str:
    return _LEADING_H1_RE.sub("", content_html, count=1)


def _ui(lang: str) -> dict[str, str]:
    return _UI.get(lang) or _UI["en"]


def _lang_href(path: str, code: str) -> str:
    """Locale URL for a path. Homepage RU stays bare `/` (indexed default)."""
    base = path if path.startswith("/") else f"/{path}"
    if base in ("", "/"):
        return "/" if code == "ru" else f"/?lang={code}"
    if _is_blog_path(base):
        return f"{base}?lang=ru"
    return f"{base}?lang={code}"


def _lang_switch(path: str, lang: str) -> str:
    bits: list[str] = []
    for code in _SITE_LANGS:
        cls = ' class="is-active"' if code == lang else ""
        href = html.escape(_lang_href(path, code), quote=True)
        bits.append(
            f'<a href="{href}" data-lang="{code}"{cls}>{code.upper()}</a>'
        )
    return (
        '<span class="lang-switch" aria-label="Language">'
        + "".join(bits)
        + "</span>"
    )


_OG_LOCALE = {
    "en": "en_US",
    "ru": "ru_RU",
    "uk": "uk_UA",
    "it": "it_IT",
    "es": "es_ES",
}

_SITE_LANGS = ("en", "ru", "uk", "it", "es")


def public_origin() -> str:
    try:
        from config import PUBLIC_BASE_URL

        base = (PUBLIC_BASE_URL or "").strip().rstrip("/")
    except Exception:
        base = ""
    return base or "https://twitchbot.games"


def _absolute_url(path: str) -> str:
    origin = public_origin()
    if not path or path == "/":
        return f"{origin}/"
    return f"{origin}{path}" if path.startswith("/") else f"{origin}/{path}"


# Public blog hub / posts languages (RU-first).
_BLOG_LANGS = ("ru",)


@dataclass(frozen=True)
class BlogPost:
    slug: str
    title: str
    description: str
    date_published: str  # YYYY-MM-DD
    og_image: str  # site path, e.g. /assets/blog/….png


# Published RU posts (newest first). Bodies: webapp/blog/{slug}.ru.html
BLOG_POSTS_RU: tuple[BlogPost, ...] = (
    BlogPost(
        slug="kak-sozdavat-ai-klipy-iz-vod-twitch",
        title=(
            "Как автоматически создавать клипы из VOD Twitch, "
            "не пересматривая весь стрим"
        ),
        description=(
            "После эфира бот находит до 5 моментов в вашем VOD по чату, "
            "голосу и громким пикам и создаёт нативные клипы на Twitch. "
            "Авто для новых записей и компиляция топ-клипов."
        ),
        date_published="2026-12-11",
        og_image="/assets/blog/ai-clips-hub.ru.png",
    ),
    BlogPost(
        slug="kak-otsledivat-follow-unfollow-twitch",
        title=(
            "Как отслеживать Follow и Unfollow на Twitch, "
            "если платформа не показывает отписки"
        ),
        description=(
            "Twitch отдаёт список фолловеров, но не список отписчиков "
            "и не шлёт алерт об Unfollow. Как в боте включить ежедневный "
            "мониторинг Follow/Unfollow, смотреть списки и искать по имени."
        ),
        date_published="2026-12-10",
        og_image="/assets/blog/follow-monitor-hub.ru.png",
    ),
    BlogPost(
        slug="kak-otsledivat-skidki-na-igry",
        title=(
            "Как отслеживать скидки на игры по платформам "
            "и проценту, не проверяя каждый магазин"
        ),
        description=(
            "Игры лежат в Steam, Epic, GOG и консольных магазинах — "
            "руками не уследить. Как в боте включить дайджест раздач "
            "и скидок с фильтром по платформам и минимальному %, "
            "плюс оповещение по конкретной игре."
        ),
        date_published="2026-12-09",
        og_image="/assets/blog/giveaways-hub.ru.png",
    ),
    BlogPost(
        slug="clipjack-gta6-klipy",
        title=(
            "Clipjack: как нарезать вертикальные клипы "
            "из геймплея GTA VI для Shorts и X"
        ),
        description=(
            "Clipjack читает запись или ссылку на стрим Twitch / Kick / "
            "YouTube, находит громкие и динамичные моменты и отдаёт "
            "вертикальные клипы с субтитрами — скачать, Shorts или X."
        ),
        date_published="2026-12-08",
        og_image="/assets/blog/clipjack-gta6-klipy.ru.png",
    ),
    BlogPost(
        slug="kak-otsledivat-vyhod-relizov-igr",
        title=(
            "Как отслеживать выход релизов игр, "
            "если дата неизвестна или переносится"
        ),
        description=(
            "Дата релиза часто TBA, по платформам разная, а переносы "
            "сбивают календарь. Как в боте подписаться на выход игры "
            "по IGDB и получить оповещение в Telegram даже без точной даты."
        ),
        date_published="2026-12-08",
        og_image="/assets/blog/release-watch-platforms.ru.png",
    ),
    BlogPost(
        slug="gta6-life-prilozhenie-kompanon",
        title=(
            "GTA 6 Life: неофициальный справочник, "
            "чтобы пройти GTA VI на 100%"
        ),
        description=(
            "Неофициальный компаньон GTA 6 Life: интерактивная карта "
            "штата Леонида, прохождение миссия за миссией, трофеи "
            "и чит-коды для PS5 и Xbox. Бесплатно в Google Play."
        ),
        date_published="2026-12-03",
        og_image="/assets/blog/gta6-life-companion-banner.ru.jpg",
    ),
    BlogPost(
        slug="kak-uznat-o-twitch-drops-cherez-bota",
        title=(
            "Как узнать о Twitch Drops и не пропустить стримы, "
            "где их выдают"
        ),
        description=(
            "Сложно уследить, какие Drops есть и где их фармить. "
            "Как в боте открыть каталог кампаний, подписаться на новые "
            "и получать стримы с тегом Drops в Telegram."
        ),
        date_published="2026-12-03",
        og_image="/assets/gallery/cards/card-drops-catalog.ru.png",
    ),
    BlogPost(
        slug="kak-upravlyat-raspisaniem-twitch-cherez-bota",
        title=(
            "Как управлять расписанием Twitch через бота "
            "(и не мучиться с панелью)"
        ),
        description=(
            "Панель Twitch для слотов медленная; без Affiliate ещё уже. "
            "Как набрать неделю текстом в боте, опубликовать на Twitch "
            "и для Affiliate выложить будущие даты."
        ),
        date_published="2026-12-02",
        og_image="/assets/gallery/cards/card-schedule.ru.png",
    ),
    BlogPost(
        slug="kak-zritelyu-poluchat-opovesheniya-o-strimah",
        title=(
            "Как зрителю не пропускать стримы и получать оповещения "
            "только по нужным играм"
        ),
        description=(
            "Twitch-пуш часто опаздывает или шумит всеми категориями. "
            "Как зрителю получать старт стрима в Telegram, фильтровать "
            "игры и синхронизировать фолловы."
        ),
        date_published="2026-12-01",
        og_image="/assets/blog/viewer-category-filter.ru.png",
    ),
    BlogPost(
        slug="kak-opoveshat-zritelej-o-predstoyashchih-strimah",
        title=(
            "Как стримеру оповещать зрителей о предстоящих стримах "
            "(и не терять онлайн)"
        ),
        description=(
            "Twitch-пуш доходит не до всех. Как стримеру напомнить зрителям "
            "в Telegram до эфира и в момент старта — без поста руками перед "
            "каждым стримом."
        ),
        date_published="2026-11-30",
        og_image="/assets/blog/live-go.ru.png",
    ),
)


def _is_blog_path(path: str) -> bool:
    return path == "/blog" or path.startswith("/blog/")


def get_blog_post(slug: str) -> BlogPost | None:
    if not slug or not _BLOG_SLUG_RE.fullmatch(slug):
        return None
    for post in BLOG_POSTS_RU:
        if post.slug == slug:
            return post
    return None


def _blog_hub_list_html() -> str:
    cards: list[str] = []
    for post in BLOG_POSTS_RU:
        href = html.escape(f"/blog/{post.slug}?lang=ru", quote=True)
        title = html.escape(post.title)
        desc = html.escape(post.description)
        date = html.escape(post.date_published)
        img = html.escape(post.og_image, quote=True)
        cards.append(
            f"""<article class="sw-post-card">
  <a class="sw-post-card__img" href="{href}" aria-label="{title}">
    <img src="{img}" alt="" width="600" height="340" loading="lazy" decoding="async">
  </a>
  <div class="sw-post-card__content">
    <h2 class="sw-post-card__title"><a href="{href}">{title}</a></h2>
    <p class="sw-post-card__exc">{desc}</p>
    <div class="sw-post-card__ftr">
      <time datetime="{date}">{date}</time>
    </div>
  </div>
</article>"""
        )
    posts = (
        "\n".join(cards)
        if cards
        else "<p>Скоро появятся новые материалы.</p>"
    )
    cta = html.escape(BOT_TELEGRAM_FROM_SITE, quote=True)
    return f"""
<div class="sw-post-grid">
{posts}
</div>
<p>Полная справка по боту — в <a href="/guide?lang=ru">инструкции</a>. Также:
<a href="/features?lang=ru">возможности</a>,
<a href="/pricing?lang=ru">тарифы</a>,
<a href="/webhook?lang=ru">webhook</a>.</p>
<p><a href="{cta}" target="_blank" rel="noopener noreferrer">Открыть бота →</a></p>
"""


def _page_canonical(path: str, lang: str) -> str:
    """Canonical URL for a public page.

    Homepage is RU-default on bare `/`. Doc pages keep EN on the bare path
    (matches sitemap <loc> / x-default); other locales use ?lang=.
    """
    base = _absolute_url(path)
    if _is_blog_path(path):
        # RU-only blog: always canonical with ?lang=ru.
        return f"{base}?lang=ru"
    if path in ("", "/"):
        return base if lang == "ru" else f"{base}?lang={lang}"
    if lang == "en":
        return base
    return f"{base}?lang={lang}"


def _hreflang_links(path: str) -> str:
    """xhtml-style alternate links for HTML head."""
    bits: list[str] = []
    codes = _BLOG_LANGS if _is_blog_path(path) else _SITE_LANGS
    origin_path = _absolute_url(path)
    for code in codes:
        if path in ("", "/"):
            href = html.escape(
                origin_path if code == "ru" else f"{origin_path}?lang={code}",
                quote=True,
            )
        else:
            # Doc EN alternate may be ?lang=en while canonical is bare.
            href = html.escape(f"{origin_path}?lang={code}", quote=True)
        bits.append(
            f'<link rel="alternate" hreflang="{code}" href="{href}">'
        )
    if _is_blog_path(path):
        default_href = html.escape(f"{origin_path}?lang=ru", quote=True)
    else:
        default_href = html.escape(origin_path, quote=True)
    bits.append(
        f'<link rel="alternate" hreflang="x-default" href="{default_href}">'
    )
    return "\n".join(bits)


def _doc_json_ld(
    *,
    lang: str,
    title: str,
    lead: str,
    path: str,
    blog_post: BlogPost | None = None,
) -> str:
    origin = public_origin()
    canonical = _page_canonical(path, lang)
    home_item = _page_canonical("/", lang)
    u = _ui(lang)
    graph: list[dict] = [
        {
            "@type": "WebSite",
            "@id": f"{origin}/#website",
            "name": u["brand"],
            "url": f"{origin}/",
            "inLanguage": list(_SITE_LANGS),
            "publisher": {"@id": f"{origin}/#organization"},
        },
        {
            "@type": "Organization",
            "@id": f"{origin}/#organization",
            "name": "Marfa",
            "url": origin,
            "email": "biz@themarfa.name",
            "sameAs": [
                "https://t.me/immarfa",
                "https://github.com/Marfa/twitch-telegram-bot",
            ],
        },
        {
            "@type": "WebPage",
            "@id": f"{canonical}#webpage",
            "url": canonical,
            "name": title,
            "description": lead,
            "isPartOf": {"@id": f"{origin}/#website"},
            "inLanguage": lang,
        },
    ]
    crumbs: list[dict] = [
        {
            "@type": "ListItem",
            "position": 1,
            "name": u["nav_home"],
            "item": home_item,
        },
    ]
    if blog_post is not None:
        blog_hub = f"{origin}/blog?lang=ru"
        crumbs.extend(
            [
                {
                    "@type": "ListItem",
                    "position": 2,
                    "name": u["nav_blog"],
                    "item": blog_hub,
                },
                {
                    "@type": "ListItem",
                    "position": 3,
                    "name": blog_post.title,
                    "item": canonical,
                },
            ]
        )
        graph.append(
            {
                "@type": "BlogPosting",
                "@id": f"{canonical}#article",
                "headline": blog_post.title,
                "description": blog_post.description,
                "datePublished": blog_post.date_published,
                "dateModified": blog_post.date_published,
                "inLanguage": "ru",
                "author": {"@type": "Person", "name": "Marfa"},
                "publisher": {"@id": f"{origin}/#organization"},
                "image": f"{origin}{blog_post.og_image}",
                "mainEntityOfPage": {"@id": f"{canonical}#webpage"},
                "isPartOf": {"@id": f"{origin}/#website"},
            }
        )
    else:
        crumbs.append(
            {
                "@type": "ListItem",
                "position": 2,
                "name": title.rsplit(" — ", 1)[-1],
                "item": canonical,
            }
        )
    graph.append({"@type": "BreadcrumbList", "itemListElement": crumbs})
    payload = {"@context": "https://schema.org", "@graph": graph}
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    # Prevent </script> breakouts in JSON-LD.
    safe = raw.replace("<", "\\u003c")
    return f'<script type="application/ld+json">{safe}</script>'


# Landing card screenshots (RU UI assets; used on all locales until localized sets exist).
_FEATURE_CARDS: list[dict[str, object]] = [
    {
        "id": "alerts",
        "file": "card-alerts.ru.png",
        "guide": "#new",
        "title": {
            "en": "Alert types",
            "ru": "Типы оповещений",
            "uk": "Типи сповіщень",
            "it": "Tipi di avviso",
        },
        "blurb": {
            "en": "Stream start, category change, schedule, stream end, Drops, game, releases, and giveaways.",
            "ru": "Старт стрима, смена категории, schedule, конец эфира, Drops, игра, релизы и раздачи.",
            "uk": "Старт стріму, зміна категорії, schedule, кінець ефіру, Drops, гра, релізи і роздачі.",
            "it": "Inizio stream, cambio categoria, schedule, fine live, Drops, gioco, uscite e giveaway.",
        },
    },
    {
        "id": "drops-catalog",
        "file": "card-drops-catalog.ru.png",
        "guide": "#new",
        "title": {
            "en": "Drops catalog",
            "ru": "Каталог Drops",
            "uk": "Каталог Drops",
            "it": "Catalogo Drops",
        },
        "blurb": {
            "en": "Active campaigns in chat plus an optional digest when new Drops appear.",
            "ru": "Активные кампании в чате и опциональный дайджест, когда появляются новые Drops.",
            "uk": "Активні кампанії в чаті й опційний дайджест, коли з’являються нові Drops.",
            "it": "Campagne attive in chat e digest opzionale quando compaiono nuovi Drops.",
        },
    },
    {
        "id": "drops-streams",
        "file": "card-drops-streams.ru.png",
        "guide": "#new",
        "title": {
            "en": "Drops streams",
            "ru": "Стримы с Drops",
            "uk": "Стріми з Drops",
            "it": "Stream con Drops",
        },
        "blurb": {
            "en": "Live channels for a campaign, how-to-earn notes, and a link to campaign details.",
            "ru": "Live по кампании, блок «как получить» и ссылка на подробности.",
            "uk": "Live за кампанією, блок «як отримати» і посилання на деталі.",
            "it": "Live della campagna, note su come ottenere e link ai dettagli.",
        },
    },
    {
        "id": "dest",
        "file": "card-dest.ru.png",
        "guide": "#new",
        "title": {
            "en": "Destinations",
            "ru": "Куда угодно",
            "uk": "Куди завгодно",
            "it": "Destinazioni",
        },
        "blurb": {
            "en": "DM, Telegram channel/group with topics, Discord, Max, or your own HTTPS webhook with HMAC.",
            "ru": "Личка, канал/группа Telegram (темы), Discord, Max или свой HTTPS webhook с HMAC.",
            "uk": "Особисті, канал/група Telegram (теми), Discord, Max або власний HTTPS webhook з HMAC.",
            "it": "DM, canale/gruppo Telegram con topic, Discord, Max o il tuo HTTPS webhook con HMAC.",
        },
    },
    {
        "id": "settings",
        "file": "card-settings.ru.png",
        "guide": "#settings",
        "title": {
            "en": "Settings",
            "ru": "Настройки",
            "uk": "Налаштування",
            "it": "Impostazioni",
        },
        "blurb": {
            "en": "Premium, language, sync, topics, and defaults for new alerts.",
            "ru": "Premium, язык, sync, топики и настройки по умолчанию для новых оповещений.",
            "uk": "Premium, мова, sync, топіки та типові налаштування для нових сповіщень.",
            "it": "Premium, lingua, sync, topic e default per i nuovi avvisi.",
        },
    },
    {
        "id": "history",
        "file": "card-history.ru.png",
        "guide": "#history",
        "title": {
            "en": "History",
            "ru": "История",
            "uk": "Історія",
            "it": "Cronologia",
        },
        "blurb": {
            "en": "What the bot already sent: 7 days free, 60 days on Premium.",
            "ru": "Что бот уже отправил: 7 дней бесплатно, 60 дней на Premium.",
            "uk": "Що бот уже надіслав: 7 днів безкоштовно, 60 днів на Premium.",
            "it": "Cosa il bot ha già inviato: 7 giorni gratis, 60 con Premium.",
        },
    },
    {
        "id": "schedule",
        "file": "card-schedule.ru.png",
        "guide": "#schedule",
        "title": {
            "en": "Schedule",
            "ru": "Расписание",
            "uk": "Розклад",
            "it": "Schedule",
        },
        "blurb": {
            "en": "Weekly wizard, day slots, vacation, and publish to Twitch.",
            "ru": "Недельный мастер, слоты на день, отпуск и публикация на Twitch.",
            "uk": "Тижневий майстер, слоти на день, відпустка і публікація на Twitch.",
            "it": "Wizard settimanale, slot giornalieri, ferie e pubblicazione su Twitch.",
        },
    },
    {
        "id": "chat",
        "file": "card-chat.ru.png",
        "guide": "#chat",
        "title": {
            "en": "Chat",
            "ru": "Чат",
            "uk": "Чат",
            "it": "Chat",
        },
        "blurb": {
            "en": "Mini App: watch and write Twitch stream chat from Telegram.",
            "ru": "Mini App: смотреть и писать в чат стрима Twitch прямо из Telegram.",
            "uk": "Mini App: дивитися й писати в чат стріму Twitch прямо з Telegram.",
            "it": "Mini App: guarda e scrivi nella chat dello stream Twitch da Telegram.",
        },
    },
    {
        "id": "ai-clips",
        "file": "card-ai-clips.ru.png",
        "guide": "#other",
        "title": {
            "en": "AI clips",
            "ru": "AI-клипы",
            "uk": "AI-кліпи",
            "it": "Clip AI",
        },
        "blurb": {
            "en": "After a stream the bot finds up to 5 moments in your VOD and creates Twitch clips. Auto and compilation.",
            "ru": "После стрима бот находит до 5 моментов в VOD и создаёт клипы на Twitch. Авто и компиляция.",
            "uk": "Після стріму бот знаходить до 5 моментів у VOD і створює кліпи на Twitch. Авто і компіляція.",
            "it": "Dopo lo stream il bot trova fino a 5 momenti nel VOD e crea clip su Twitch. Auto e compilazione.",
        },
    },
]


def _card_zoom_svg() -> str:
    return (
        '<svg viewBox="0 0 24 24" fill="none" aria-hidden="true">'
        '<path d="M8 3H3v5M16 3h5v5M8 21H3v-5M16 21h5v-5" stroke="currentColor" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )


def _feature_card_by_id(card_id: str) -> dict[str, object] | None:
    for card in _FEATURE_CARDS:
        if str(card.get("id") or "") == card_id:
            return card
    return None


def _feature_shot_card_html(lang: str, card: dict[str, object]) -> str:
    """One screenshot tile (no separate «In the bot» gallery heading)."""
    loc = normalize_lang(lang)
    esc = html.escape
    titles = card["title"]  # type: ignore[assignment]
    assert isinstance(titles, dict)
    title = str(titles.get(loc) or titles.get("en") or "")
    guide = str(card["guide"])
    file_name = str(card["file"])
    src = f"/assets/gallery/cards/{file_name}"
    open_label = {
        "en": f"Open screenshot: {title}",
        "ru": f"Открыть скриншот: {title}",
        "uk": f"Відкрити скріншот: {title}",
        "it": f"Apri screenshot: {title}",
    }.get(loc, f"Open screenshot: {title}")
    return f"""<article class="sw-feature-card">
  <h3><a href="/guide?lang={esc(loc)}{esc(guide)}">{esc(title)}</a></h3>
  <button type="button" class="card-media" data-lightbox aria-label="{esc(open_label)}">
    <img src="{esc(src)}" alt="{esc(title)}" width="720" height="960" loading="lazy" />
    <span class="card-link" aria-hidden="true">{_card_zoom_svg()}</span>
  </button>
</article>"""


def feature_shots_html(lang: str, *card_ids: str) -> str:
    """Inline screenshot(s) for a features-page section."""
    cards: list[str] = []
    for card_id in card_ids:
        card = _feature_card_by_id(card_id)
        if card is None:
            continue
        cards.append(_feature_shot_card_html(lang, card))
    if not cards:
        return ""
    return (
        '<div class="sw-feature-gallery">\n'
        + "\n".join(cards)
        + "\n</div>"
    )


def inject_feature_shots(body: str, lang: str) -> str:
    """Replace __SHOT:id__ / __SHOTS:a,b__ placeholders in features_body."""
    out = body
    for card in _FEATURE_CARDS:
        card_id = str(card.get("id") or "")
        if not card_id:
            continue
        out = out.replace(f"__SHOT:{card_id}__", feature_shots_html(lang, card_id))
    # Multi-shot sections: __SHOTS:history,schedule,chat__
    while "__SHOTS:" in out:
        start = out.index("__SHOTS:")
        end = out.find("__", start + 8)
        if end < 0:
            break
        token = out[start : end + 2]
        ids_part = token[len("__SHOTS:") : -2]
        ids = tuple(part.strip() for part in ids_part.split(",") if part.strip())
        out = out.replace(token, feature_shots_html(lang, *ids), 1)
    return out


def feature_cards_html(lang: str) -> str:
    """All feature screenshots (legacy helper; features page uses inject_feature_shots)."""
    return feature_shots_html(lang, *(str(c["id"]) for c in _FEATURE_CARDS))


def lightbox_html(lang: str) -> str:
    u = _ui(lang)
    esc = html.escape
    label = esc(u.get("lightbox_label") or "Screenshot preview")
    close = esc(u.get("lightbox_close") or "Close")
    return f"""<div class="sw-lightbox" id="lightbox" hidden aria-hidden="true" role="dialog" aria-modal="true" aria-label="{label}">
  <figure class="sw-lightbox-figure">
    <button type="button" class="sw-lightbox-close" data-lightbox-close aria-label="{close}">&times;</button>
    <img alt="" />
  </figure>
</div>
<script>
(function () {{
  var lb = document.getElementById("lightbox");
  if (!lb) return;
  var img = lb.querySelector("img");
  var lastFocus = null;
  function openLightbox(src, alt) {{
    if (!src) return;
    lastFocus = document.activeElement;
    img.src = src;
    img.alt = alt || "";
    lb.hidden = false;
    lb.classList.add("is-open");
    lb.setAttribute("aria-hidden", "false");
    document.body.style.overflow = "hidden";
    var closeBtn = lb.querySelector("[data-lightbox-close]");
    if (closeBtn) closeBtn.focus();
  }}
  function closeLightbox() {{
    lb.classList.remove("is-open");
    lb.hidden = true;
    lb.setAttribute("aria-hidden", "true");
    img.removeAttribute("src");
    img.alt = "";
    document.body.style.overflow = "";
    if (lastFocus && typeof lastFocus.focus === "function") lastFocus.focus();
  }}
  document.querySelectorAll("[data-lightbox]").forEach(function (el) {{
    el.addEventListener("click", function () {{
      var shot = el.querySelector("img") || el;
      openLightbox(shot.currentSrc || shot.src, shot.alt || "");
    }});
  }});
  document.querySelectorAll(".sw-doc figure img, .sw-doc p > img").forEach(function (img) {{
    if (img.closest("[data-lightbox]")) return;
    img.classList.add("sw-lightbox-thumb");
    img.setAttribute("tabindex", "0");
    img.setAttribute("role", "button");
    function openFromImg() {{
      openLightbox(img.currentSrc || img.src, img.alt || "");
    }}
    img.addEventListener("click", openFromImg);
    img.addEventListener("keydown", function (e) {{
      if (e.key === "Enter" || e.key === " ") {{
        e.preventDefault();
        openFromImg();
      }}
    }});
  }});
  lb.addEventListener("click", function (e) {{
    if (e.target === lb || e.target.closest("[data-lightbox-close]")) closeLightbox();
  }});
  document.addEventListener("keydown", function (e) {{
    if (e.key === "Escape" && lb.classList.contains("is-open")) closeLightbox();
  }});
}})();
</script>"""


def twitch_live_inline_html(lang: str) -> str:
    u = _ui(lang)
    esc = html.escape
    label = esc(u.get("twitch_live_label") or "Twitch live")
    return f"""<aside class="twitch-live-inline" id="twitch-live-inline" hidden aria-label="{label}">
  <div class="twitch-live-inline__bar">
    <a href="https://www.twitch.tv" data-twitch-live-link target="_blank" rel="noopener noreferrer">
      <span class="twitch-live-dot" aria-hidden="true"></span>
      <span data-twitch-live-label>LIVE</span>
    </a>
  </div>
  <div class="twitch-live-inline__frame">
    <a class="twitch-live-inline__poster" data-twitch-live-link href="https://www.twitch.tv" target="_blank" rel="noopener noreferrer">
      <img data-twitch-live-thumb alt="" width="440" height="248" decoding="async">
    </a>
    <div id="twitch-live-inline-player" data-twitch-live-player></div>
  </div>
</aside>"""


def twitch_live_widget_html(lang: str) -> str:
    """Floating preview — visible only while a Premium channel is live."""
    u = _ui(lang)
    esc = html.escape
    label = esc(u.get("twitch_live_label") or "Twitch live")
    close = esc(u.get("twitch_live_close") or "Close")
    return f"""<aside class="twitch-live" id="twitch-live" hidden aria-label="{label}">
  <div class="twitch-live__bar">
    <a class="twitch-live__link" data-twitch-live-link href="https://www.twitch.tv" target="_blank" rel="noopener noreferrer">
      <span class="twitch-live-dot" aria-hidden="true"></span>
      <span id="twitch-live-label">LIVE</span>
    </a>
    <button type="button" class="twitch-live__close" id="twitch-live-close" aria-label="{close}">&times;</button>
  </div>
  <a class="twitch-live__poster" data-twitch-live-link href="https://www.twitch.tv" target="_blank" rel="noopener noreferrer">
    <img id="twitch-live-thumb" alt="" width="440" height="248" decoding="async">
  </a>
  <div class="twitch-live__frame">
    <div id="twitch-live-player"></div>
  </div>
</aside>
<script src="/site/js/twitch-live.js" defer></script>"""


def wrap_doc_page(
    *,
    lang: str,
    title: str,
    hero: str,
    lead: str,
    content_html: str,
    nav_current: str,
    path: str,
    include_lightbox: bool = False,
    blog_post: BlogPost | None = None,
) -> bytes:
    u = _ui(lang)
    esc = html.escape
    origin = public_origin()
    canonical = _page_canonical(path, lang)
    og_locale = _OG_LOCALE.get(lang, "en_US")
    if blog_post is not None:
        og_image = f"{origin}{blog_post.og_image}"
        og_type = "article"
        twitter_card = "summary_large_image"
    else:
        og_image = f"{origin}/site/images/logo-square.png"
        og_type = "website"
        twitter_card = "summary"

    def _nav_cls(key: str) -> str:
        return ' class="is-active"' if nav_current == key else ""

    switch = _lang_switch(path, lang)
    home = _lang_href("/", lang)
    page = f"""<!DOCTYPE html>
<html lang="{esc(lang)}">
<head>
<meta charset="utf-8">
<title>{esc(title)}</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="description" content="{esc(lead)}">
<link rel="canonical" href="{esc(canonical, quote=True)}">
{_hreflang_links(path)}
<meta property="og:type" content="{esc(og_type)}">
<meta property="og:site_name" content="{esc(u["brand"])}">
<meta property="og:locale" content="{esc(og_locale)}">
<meta property="og:title" content="{esc(title)}">
<meta property="og:description" content="{esc(lead)}">
<meta property="og:url" content="{esc(canonical, quote=True)}">
<meta property="og:image" content="{esc(og_image, quote=True)}">
<meta name="twitter:card" content="{esc(twitter_card)}">
<meta name="twitter:title" content="{esc(title)}">
<meta name="twitter:description" content="{esc(lead)}">
<meta name="twitter:image" content="{esc(og_image, quote=True)}">
<link rel="icon" href="/site/images/logo-square.png" type="image/png">
<link rel="stylesheet" href="/site/css/stillwater.css">
<script async src="https://www.googletagmanager.com/gtm.js?id=GTM-M26XCRLZ"></script>
<script>
  window.dataLayer = window.dataLayer || [];
  function gtag(){{dataLayer.push(arguments);}}
  gtag('js', new Date());
</script>
{_doc_json_ld(lang=lang, title=title, lead=lead, path=path, blog_post=blog_post)}
</head>
<body class="sw" id="top">
<noscript><iframe src="https://www.googletagmanager.com/ns.html?id=GTM-M26XCRLZ" height="0" width="0" style="display:none;visibility:hidden" title="Google Tag Manager"></iframe></noscript>
<div class="sw-shell">
  <header class="sw-nav">
    <a class="sw-logo" href="{esc(home, quote=True)}">
      <img src="/site/images/logo-square.png" alt="" width="28" height="28">
      {esc(u["brand"])}
    </a>
    <nav class="sw-nav-links" aria-label="Navigation">
      <a href="{esc(home, quote=True)}"{_nav_cls("home")}>{esc(u["nav_home"])}</a>
      <a href="/features?lang={esc(lang)}"{_nav_cls("features")}>{esc(u["nav_features"])}</a>
      <a href="/pricing?lang={esc(lang)}"{_nav_cls("pricing")}>{esc(u["nav_pricing"])}</a>
      <a href="/guide?lang={esc(lang)}"{_nav_cls("guide")}>{esc(u["nav_guide"])}</a>
      {f'<a href="/blog?lang=ru"{_nav_cls("blog")}>{esc(u["nav_blog"])}</a>' if lang == "ru" else ""}
      <a href="/webhook?lang={esc(lang)}"{_nav_cls("webhook")}>{esc(u["nav_webhook"])}</a>
      <span class="sw-lang">{switch}</span>
      <a class="sw-cta sw-cta-solid" href="{esc(BOT_TELEGRAM_FROM_SITE)}" target="_blank" rel="noopener noreferrer">{esc(u["nav_start"])}</a>
    </nav>
  </header>
  <section class="sw-hero">
    <h1>{esc(hero)}</h1>
    <p>{esc(lead)}</p>
  </section>
  <article class="sw-doc">
{content_html}
  </article>
  {footer_html(lang)}
</div>
{lightbox_html(lang) if include_lightbox else ""}
{twitch_live_widget_html(lang)}
</body>
</html>
"""
    return apply_html_asset_versions(strip_marks(page).encode("utf-8"))


def footer_html(lang: str) -> str:
    u = _ui(lang)
    esc = html.escape
    blog_li = (
        f'<li><a href="/blog?lang=ru">{esc(u["footer_blog"])}</a></li>\n        '
        if lang == "ru"
        else ""
    )
    return f"""<footer class="sw-footer">
    <div>
      <h4>{esc(u["brand"])}</h4>
      <p>{esc(u["footer_blurb"])}</p>
    </div>
    <div>
      <h4>{esc(u["footer_contact"])}</h4>
      <p><a href="https://t.me/immarfa" target="_blank" rel="noopener noreferrer">@immarfa</a><br>
      <a href="mailto:biz@themarfa.name">biz@themarfa.name</a></p>
    </div>
    <div>
      <h4>{esc(u["footer_links"])}</h4>
      <ul>
        <li><a href="{esc(_lang_href("/", lang), quote=True)}">{esc(u["footer_home"])}</a></li>
        <li><a href="/features?lang={esc(lang)}">{esc(u["footer_features"])}</a></li>
        <li><a href="/pricing?lang={esc(lang)}">{esc(u["footer_pricing"])}</a></li>
        <li><a href="/guide?lang={esc(lang)}">{esc(u["footer_guide"])}</a></li>
        {blog_li}<li><a href="/webhook?lang={esc(lang)}">{esc(u["footer_webhook"])}</a></li>
        <li><a href="/privacy?lang={esc(lang)}">{esc(u["footer_privacy"])}</a></li>
        <li><a href="/placeholders?lang={esc(lang)}">{esc(u["footer_placeholders"])}</a></li>
        <li><a href="https://github.com/Marfa/twitch-telegram-bot" target="_blank" rel="noopener noreferrer">{esc(u["footer_github"])}</a></li>
        <li><a href="https://www.donationalerts.com/r/themarfa" target="_blank" rel="noopener noreferrer">{esc(u["footer_donate"])}</a></li>
        <li><a href="https://nowpayments.io/donation/themarfa" target="_blank" rel="noopener noreferrer">{esc(u["footer_crypto"])}</a></li>
      </ul>
    </div>
    <div class="sw-copy">{esc(u["footer_copy"])}</div>
  </footer>"""


def features_page(lang: str) -> bytes:
    loc = normalize_lang(lang)
    u = _ui(loc)
    body = inject_feature_shots(u["features_body"].strip(), loc)
    return wrap_doc_page(
        lang=loc,
        title=f'{u["brand"]} — {u["features_hero"]}',
        hero=u["features_hero"],
        lead=u["features_lead"],
        content_html=body,
        nav_current="features",
        path="/features",
        include_lightbox=True,
    )


def pricing_page(lang: str) -> bytes:
    from config import PREMIUM_CHANNEL_STARS

    loc = normalize_lang(lang)
    u = _ui(loc)
    stars = int(PREMIUM_CHANNEL_STARS)
    usd = stars * 0.015
    rub = stars * 1.5
    body = (
        u["pricing_body"]
        .strip()
        .replace("__TWITCH_LIVE_INLINE__", twitch_live_inline_html(loc))
        .replace("300 Stars", f"{stars} Stars")
        .replace("≈$4.50", f"≈${usd:.2f}")
        .replace("≈450&nbsp;₽", f"≈{rub:.0f}&nbsp;₽")
    )
    return wrap_doc_page(
        lang=loc,
        title=f'{u["brand"]} — {u["pricing_hero"]}',
        hero=u["pricing_hero"],
        lead=u["pricing_lead"],
        content_html=body,
        nav_current="pricing",
        path="/pricing",
    )


def blog_page(lang: str = "ru") -> bytes:
    # Public hub is RU-only; callers should redirect other langs to ?lang=ru.
    _ = lang
    loc = "ru"
    u = _ui(loc)
    return wrap_doc_page(
        lang=loc,
        title=f'{u["brand"]} — {u["blog_hero"]}',
        hero=u["blog_hero"],
        lead=u["blog_lead"],
        content_html=_blog_hub_list_html().strip(),
        nav_current="blog",
        path="/blog",
    )


def blog_post_page(slug: str) -> bytes | None:
    """Render a published RU blog post, or None if missing / invalid."""
    post = get_blog_post(slug)
    if post is None:
        return None
    body_path = (BLOG_DIR / f"{post.slug}.ru.html").resolve()
    try:
        body_path.relative_to(BLOG_DIR)
    except ValueError:
        return None
    try:
        content = body_path.read_text(encoding="utf-8")
    except OSError:
        return None
    u = _ui("ru")
    return wrap_doc_page(
        lang="ru",
        title=f'{u["brand"]} — {post.title}',
        hero=post.title,
        lead=post.description,
        content_html=content.strip(),
        nav_current="blog",
        path=f"/blog/{post.slug}",
        blog_post=post,
        include_lightbox=True,
    )


def guide_page(lang: str) -> bytes | None:
    from i18n import DEFAULT_LOCALE

    loc = normalize_lang(lang, default=DEFAULT_LOCALE)
    path = GUIDE_FILES.get(loc) or GUIDE_FILES[DEFAULT_LOCALE]
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    body, title = extract_body_and_title(raw)
    u = _ui(loc)
    return wrap_doc_page(
        lang=loc,
        title=title or u["guide_hero"],
        hero=u["guide_hero"],
        lead=u["guide_lead"],
        content_html=strip_leading_h1(body),
        nav_current="guide",
        path="/guide",
    )


def webhook_docs_page(lang: str, body_html: str) -> bytes:
    loc = normalize_lang(lang)
    u = _ui(loc)
    return wrap_doc_page(
        lang=loc,
        title=u["webhook_hero"],
        hero=u["webhook_hero"],
        lead=u["webhook_lead"],
        content_html=strip_leading_h1(body_html),
        nav_current="webhook",
        path="/webhook",
    )
