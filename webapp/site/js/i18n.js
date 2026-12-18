/* Client locale: ?lang= → localStorage → navigator → en */
(function () {
  var SUPPORTED = ["en", "ru", "uk", "it", "es"];
  var STORAGE_KEY = "site_lang";

  var STRINGS = {
    en: {
      meta_title: "Twitch X Telegram — stream alerts",
      meta_desc:
        "Go-live for Twitch, YouTube Live, TikTok, VK Play, GoodGame, and Kick; Twitch category, schedule, and end-of-stream — in Telegram, Discord, Max, or your HTTPS webhook. Free plan + Premium Stars.",
      nav_home: "Home",
      nav_about: "Features",
      nav_pricing: "Pricing",
      nav_guide: "Guide",
      nav_start: "Open bot",
      hero_eyebrow: "Multi-platform stream alerts in Telegram",
      hero_title: "Never miss a stream you care about.",
      hero_cta_bot: "Open in Telegram",
      hero_cta_guide: "Read the guide",
      hero_scroll: "Scroll Down",
      about_title: "What the bot does",
      about_lead:
        "Pick a Twitch channel or a go-live link from YouTube Live, TikTok, VK Play Live, GoodGame, or Kick; choose when to notify and where to send it — DM, channel, Discord, Max, or a signed webhook.",
      feat_alerts_t: "Alert types",
      feat_alerts_d:
        "Stream start (Twitch + YouTube Live, TikTok, VK Play, GoodGame, Kick), category change, upcoming from Twitch schedule, stream end, Drops, game alerts, release dates, and free giveaways.",
      feat_dest_t: "Anywhere you need",
      feat_dest_d:
        "Private chat, Telegram channel/group (topics supported), Discord Incoming Webhook, Max DMs, or your own HTTPS JSON webhook with HMAC.",
      feat_tpl_t: "Templates & covers",
      feat_tpl_d:
        "Message templates with placeholders, stream preview, game cover, GIF/video preview, and optional AI cover on Premium.",
      feat_import_t: "Import follows",
      feat_import_d:
        "OAuth once and pull Twitch follows into subscriptions. Premium can keep them in sync automatically.",
      feat_extra_t: "Extras",
      feat_extra_d:
        "Lucky pick, AI clips from VOD, channel stats — open more with Premium.",
      screens_title: "Settings, history, schedule, chat",
      screens_lead:
        "The four screens you touch every day: tune alerts once, check what was sent, plan the week, and jump into stream chat.",
      card_settings_t: "Settings",
      card_settings_d:
        "Default templates and options, language, ignored words, buttons, and destinations — all in one menu.",
      card_history_t: "History",
      card_history_d:
        "Every alert the bot sent: what fired, when, and where it went. 7 days on Free, longer on Premium.",
      card_schedule_t: "Schedule",
      card_schedule_d:
        "Weekly Twitch schedule, an upcoming-stream reminder before the slot, plus /when, /day, and /week.",
      card_chat_t: "Chat",
      card_chat_d:
        "Stream chat Mini App inside Telegram: read and post without daily limits, with a chat button right in the alert.",
      feat_langs_t: "Five languages",
      feat_langs_d:
        "Russian, English, Ukrainian, Italian, and Spanish in the bot UI. This site follows your browser locale by default.",
      how_title: "How it works",
      how_1_t: "Open the bot",
      how_1_before: "Start ",
      how_1_or: " or ",
      how_1_after: " and pick a language.",
      how_2_t: "Add a streamer",
      how_2_d: "New subscription → alert type → Twitch link/username or a go-live link from another platform → destination.",
      how_3_t: "Tune the message",
      how_3_d: "Template, image, buttons, advanced filters — keep free defaults or unlock Premium options.",
      how_4_t: "Get notified",
      how_4_d: "When the event fires, the bot sends exactly where you pointed it.",
      pricing_title: "Free and Premium",
      pricing_lead:
        "Free covers stream-start alerts with up to 5 active subscriptions. Premium unlocks more types, sync, advanced options, history, AI clips, and more — paid in Telegram Stars.",
      plan_free_t: "Free",
      plan_free_price: "0",
      plan_free_per: "Stars",
      plan_free_1: "5 active alerts",
      plan_free_2: "Stream start type",
      plan_free_3: "DM / channel / Discord / Max / webhook",
      plan_free_4: "7-day alert history",
      plan_free_cta: "Start free",
      plan_prem_t: "Premium",
      plan_prem_price: "from 20",
      plan_prem_per: "Stars",
      plan_prem_1: "All alert types",
      plan_prem_2: "Twitch follow sync",
      plan_prem_3: "Advanced options & AI tools",
      plan_prem_4: "Month / year / lifetime / à la carte",
      plan_prem_cta: "See plans in bot",
      cta_title: "Ready when the stream goes live",
      cta_lead:
        "Open the bot, add your first streamer, and keep the guide handy for every menu.",
      cta_bot: "Open bot",
      cta_guide: "User guide",
      cta_status: "Status page",
      footer_blurb:
        "Multi-platform stream alerts for Telegram, Discord, and Max. Built by Marfa. Not affiliated with Twitch.",
      footer_contact: "Contact",
      footer_links: "Site links",
      footer_support: "Support the project",
      footer_home: "Home",
      footer_guide: "Guide",
      footer_webhook: "Webhook docs",
      footer_privacy: "Privacy",
      footer_placeholders: "Placeholders",
      footer_github: "GitHub",
      footer_donate: "Donate",
      footer_crypto: "Crypto donate",
      footer_copy: "© Marfa — Twitch X Telegram",
      footer_design: "Design by",
      doc_back: "Home",
    },
    ru: {
      meta_title: "Twitch X Telegram — оповещения о стримах",
      meta_desc:
        "Старт стрима на Twitch, YouTube Live, TikTok, VK Play, GoodGame и Kick; смена категории, расписание и конец эфира для Twitch — в Telegram, Discord, Max или на ваш HTTPS webhook. Бесплатно и Premium за Stars.",
      nav_home: "Главная",
      nav_about: "Возможности",
      nav_pricing: "Тарифы",
      nav_guide: "Инструкция",
      nav_start: "Открыть бота",
      hero_eyebrow: "Оповещения о стримах в Telegram",
      hero_title: "Не пропустите стрим, который ждёте.",
      hero_cta_bot: "Открыть в Telegram",
      hero_cta_guide: "Читать инструкцию",
      hero_scroll: "Листайте вниз",
      about_title: "Что умеет бот",
      about_lead:
        "Выберите канал Twitch или ссылку на старт эфира YouTube Live, TikTok, VK Play Live, GoodGame или Kick; момент оповещения и куда слать — личка, канал, Discord, Max или подписанный webhook.",
      feat_alerts_t: "Типы оповещений",
      feat_alerts_d:
        "Старт стрима (Twitch + YouTube Live, TikTok, VK Play, GoodGame, Kick), смена категории, предстоящий по расписанию Twitch, конец эфира, Drops, оповещения по игре, релизы и раздачи.",
      feat_dest_t: "Куда угодно",
      feat_dest_d:
        "Личка, канал/группа Telegram (темы), Discord Incoming Webhook, ЛС Max или свой HTTPS JSON webhook с HMAC.",
      feat_tpl_t: "Шаблоны и обложки",
      feat_tpl_d:
        "Шаблоны с плейсхолдерами, превью стрима, обложка игры, GIF/видео-превью и ИИ-обложка на Premium.",
      feat_import_t: "Импорт фолловов",
      feat_import_d:
        "OAuth один раз — подтянуть фолловы в подписки. Premium может синхронизировать их автоматически.",
      feat_extra_t: "Ещё",
      feat_extra_d:
        "«Мне повезёт», AI-клипы из VOD, статистика канала — больше на Premium.",
      screens_title: "Настройки, история, расписание, чат",
      screens_lead:
        "Четыре экрана на каждый день: один раз настроить оповещения, посмотреть, что уже ушло, спланировать неделю и зайти в чат стрима.",
      card_settings_t: "Настройки",
      card_settings_d:
        "Шаблоны и опции по умолчанию, язык, игнорируемые слова, кнопки и куда слать — всё в одном меню.",
      card_history_t: "История",
      card_history_d:
        "Каждое отправленное оповещение: что сработало, когда и куда ушло. 7 дней бесплатно, дольше — на Premium.",
      card_schedule_t: "Расписание",
      card_schedule_d:
        "Недельное расписание Twitch, напоминание до эфира, а ещё /when, /day и /week прямо в чате.",
      card_chat_t: "Чат",
      card_chat_d:
        "Mini App чата стрима в Telegram: читать и писать без дневных лимитов, кнопка чата — в самом оповещении.",
      feat_langs_t: "Пять языков",
      feat_langs_d:
        "Русский, English, українська, italiano и español в боте. Сайт по умолчанию берёт язык браузера.",
      how_title: "Как это работает",
      how_1_t: "Откройте бота",
      how_1_before: "Старт ",
      how_1_or: " или ",
      how_1_after: " и выбор языка.",
      how_2_t: "Добавьте стримера",
      how_2_d: "Новая подписка → тип → ссылка/ник Twitch или ссылка другой площадки (начало стрима) → куда слать.",
      how_3_t: "Настройте текст",
      how_3_d: "Шаблон, картинка, кнопки, фильтры — бесплатные опции или Premium.",
      how_4_t: "Получайте оповещения",
      how_4_d: "Когда событие случилось, бот пишет туда, куда вы указали.",
      pricing_title: "Бесплатно и Premium",
      pricing_lead:
        "Бесплатно: старт стрима и до 5 активных подписок. Premium открывает типы, sync, продвинутые опции, историю, AI-клипы и другое — оплата Stars в Telegram.",
      plan_free_t: "Бесплатно",
      plan_free_price: "0",
      plan_free_per: "Stars",
      plan_free_1: "5 активных оповещений",
      plan_free_2: "Тип «начало стрима»",
      plan_free_3: "ЛС / канал / Discord / Max / webhook",
      plan_free_4: "История 7 дней",
      plan_free_cta: "Начать бесплатно",
      plan_prem_t: "Premium",
      plan_prem_price: "от 20",
      plan_prem_per: "Stars",
      plan_prem_1: "Все типы оповещений",
      plan_prem_2: "Синхронизация фолловов",
      plan_prem_3: "Продвинутые опции и AI",
      plan_prem_4: "Месяц / год / forever / а-ля карт",
      plan_prem_cta: "Тарифы в боте",
      cta_title: "Готово к выходу в эфир",
      cta_lead:
        "Откройте бота, добавьте первого стримера и держите инструкцию под рукой.",
      cta_bot: "Открыть бота",
      cta_guide: "Инструкция",
      cta_status: "Статус",
      footer_blurb:
        "Оповещения о стримах с разных площадок для Telegram, Discord и Max. Сделано Marfa. Не аффилировано с Twitch.",
      footer_contact: "Контакты",
      footer_links: "Ссылки",
      footer_support: "Поддержка проекта",
      footer_home: "Главная",
      footer_guide: "Инструкция",
      footer_webhook: "Документация webhook",
      footer_privacy: "Конфиденциальность",
      footer_placeholders: "Плейсхолдеры",
      footer_github: "GitHub",
      footer_donate: "Донат",
      footer_crypto: "Донат криптой",
      footer_copy: "© Marfa — Twitch X Telegram",
      footer_design: "Дизайн",
      doc_back: "Главная",
    },
    uk: {
      meta_title: "Twitch X Telegram — сповіщення про стріми",
      meta_desc:
        "Старт стріму на Twitch, YouTube Live, TikTok, VK Play, GoodGame і Kick; зміна категорії, розклад і кінець ефіру для Twitch — у Telegram, Discord, Max або на ваш HTTPS webhook.",
      nav_home: "Головна",
      nav_about: "Можливості",
      nav_pricing: "Тарифи",
      nav_guide: "Інструкція",
      nav_start: "Відкрити бота",
      hero_eyebrow: "Сповіщення про стріми в Telegram",
      hero_title: "Не пропустіть стрім, на який чекаєте.",
      hero_cta_bot: "Відкрити в Telegram",
      hero_cta_guide: "Читати інструкцію",
      hero_scroll: "Гортайте вниз",
      about_title: "Що вміє бот",
      about_lead:
        "Оберіть канал Twitch або посилання на старт ефіру YouTube Live, TikTok, VK Play Live, GoodGame чи Kick; момент сповіщення і куди надсилати — особисті, канал, Discord, Max або підписаний webhook.",
      feat_alerts_t: "Типи сповіщень",
      feat_alerts_d:
        "Старт стріму (Twitch + YouTube Live, TikTok, VK Play, GoodGame, Kick), зміна категорії, майбутній за розкладом Twitch, кінець ефіру, Drops, гра, релізи та роздачі.",
      feat_dest_t: "Куди завгодно",
      feat_dest_d:
        "Особисті, канал/група Telegram, Discord Incoming Webhook, ЛС Max або власний HTTPS JSON webhook з HMAC.",
      feat_tpl_t: "Шаблони та обкладинки",
      feat_tpl_d:
        "Шаблони з плейсхолдерами, прев’ю стріму, обкладинка гри, GIF/відео та AI-обкладинка на Premium.",
      feat_import_t: "Імпорт фолловів",
      feat_import_d:
        "OAuth один раз — підтягнути фоллови. Premium може синхронізувати їх автоматично.",
      feat_extra_t: "Ще",
      feat_extra_d:
        "«Мені пощастить», AI-кліпи з VOD, статистика каналу — більше на Premium.",
      screens_title: "Налаштування, історія, розклад, чат",
      screens_lead:
        "Чотири екрани на щодень: один раз налаштувати сповіщення, подивитися, що вже надіслано, спланувати тиждень і зайти в чат стріму.",
      card_settings_t: "Налаштування",
      card_settings_d:
        "Шаблони й опції за замовчуванням, мова, ігноровані слова, кнопки та куди надсилати — все в одному меню.",
      card_history_t: "Історія",
      card_history_d:
        "Кожне надіслане сповіщення: що спрацювало, коли і куди пішло. 7 днів безкоштовно, довше — на Premium.",
      card_schedule_t: "Розклад",
      card_schedule_d:
        "Тижневий розклад Twitch, нагадування перед ефіром, а також /when, /day і /week у чаті.",
      card_chat_t: "Чат",
      card_chat_d:
        "Mini App чату стріму в Telegram: читати й писати без денних лімітів, кнопка чату — у самому сповіщенні.",
      feat_langs_t: "П\'ять мов",
      feat_langs_d:
        "Українська, російська, English, italiano та español в боті. Сайт за замовчуванням бере мову браузера.",
      how_title: "Як це працює",
      how_1_t: "Відкрийте бота",
      how_1_before: "Старт ",
      how_1_or: " або ",
      how_1_after: " і вибір мови.",
      how_2_t: "Додайте стрімера",
      how_2_d: "Нова підписка → тип → посилання/нік Twitch або посилання іншої платформи (початок стріму) → куди слати.",
      how_3_t: "Налаштуйте текст",
      how_3_d: "Шаблон, зображення, кнопки, фільтри — безкоштовно або Premium.",
      how_4_t: "Отримуйте сповіщення",
      how_4_d: "Коли подія сталась, бот пише туди, куди ви вказали.",
      pricing_title: "Безкоштовно і Premium",
      pricing_lead:
        "Безкоштовно: старт стріму і до 5 активних підписок. Premium відкриває більше типів і опцій — оплата Stars у Telegram.",
      plan_free_t: "Безкоштовно",
      plan_free_price: "0",
      plan_free_per: "Stars",
      plan_free_1: "5 активних сповіщень",
      plan_free_2: "Тип «початок стріму»",
      plan_free_3: "Особисті / канал / Discord / Max / webhook",
      plan_free_4: "Історія 7 днів",
      plan_free_cta: "Почати безкоштовно",
      plan_prem_t: "Premium",
      plan_prem_price: "від 20",
      plan_prem_per: "Stars",
      plan_prem_1: "Усі типи сповіщень",
      plan_prem_2: "Синхронізація фолловів",
      plan_prem_3: "Розширені опції та AI",
      plan_prem_4: "Місяць / рік / forever / à la carte",
      plan_prem_cta: "Тарифи в боті",
      cta_title: "Готово до виходу в ефір",
      cta_lead:
        "Відкрийте бота, додайте першого стрімера і тримайте інструкцію під рукою.",
      cta_bot: "Відкрити бота",
      cta_guide: "Інструкція",
      cta_status: "Статус",
      footer_blurb:
        "Сповіщення про стріми з різних платформ для Telegram, Discord і Max. Зроблено Marfa. Не афілійовано з Twitch.",
      footer_contact: "Контакти",
      footer_links: "Посилання",
      footer_support: "Підтримка проєкту",
      footer_home: "Головна",
      footer_guide: "Інструкція",
      footer_webhook: "Документація webhook",
      footer_privacy: "Конфіденційність",
      footer_placeholders: "Плейсхолдери",
      footer_github: "GitHub",
      footer_donate: "Донат",
      footer_crypto: "Донат криптою",
      footer_copy: "© Marfa — Twitch X Telegram",
      footer_design: "Дизайн",
      doc_back: "Головна",
    },
    it: {
      meta_title: "Twitch X Telegram — avvisi live",
      meta_desc:
        "Go-live per Twitch, YouTube Live, TikTok, VK Play, GoodGame e Kick; categoria, schedule e fine stream per Twitch — su Telegram, Discord, Max o il tuo webhook HTTPS. Piano gratis + Premium con Stars.",
      nav_home: "Home",
      nav_about: "Funzioni",
      nav_pricing: "Prezzi",
      nav_guide: "Guida",
      nav_start: "Apri il bot",
      hero_eyebrow: "Avvisi multi-piattaforma su Telegram",
      hero_title: "Non perdere lo stream che aspetti.",
      hero_cta_bot: "Apri in Telegram",
      hero_cta_guide: "Leggi la guida",
      hero_scroll: "Scorri in basso",
      about_title: "Cosa fa il bot",
      about_lead:
        "Scegli un canale Twitch o un link go-live di YouTube Live, TikTok, VK Play Live, GoodGame o Kick; quando avvisare e dove inviare — DM, canale, Discord, Max o webhook firmato.",
      feat_alerts_t: "Tipi di avviso",
      feat_alerts_d:
        "Inizio live (Twitch + YouTube Live, TikTok, VK Play, GoodGame, Kick), cambio categoria, upcoming dallo schedule Twitch, fine stream, Drops, giochi, uscite e giveaway.",
      feat_dest_t: "Dove serve",
      feat_dest_d:
        "Chat privata, canale/gruppo Telegram, Discord Incoming Webhook, DM Max o il tuo webhook JSON HTTPS con HMAC.",
      feat_tpl_t: "Template e cover",
      feat_tpl_d:
        "Template con placeholder, preview dello stream, cover del gioco, GIF/video e cover AI su Premium.",
      feat_import_t: "Import follow",
      feat_import_d:
        "OAuth una volta e importa i follow Twitch. Premium può sincronizzarli automaticamente.",
      feat_extra_t: "Extra",
      feat_extra_d:
        "Lucky pick, AI clip da VOD, stats canale — di più con Premium.",
      screens_title: "Impostazioni, cronologia, schedule, chat",
      screens_lead:
        "Le quattro schermate di ogni giorno: configura gli avvisi una volta, controlla cosa è stato inviato, pianifica la settimana ed entra nella chat dello stream.",
      card_settings_t: "Impostazioni",
      card_settings_d:
        "Template e opzioni predefiniti, lingua, parole ignorate, pulsanti e destinazioni — tutto in un menu.",
      card_history_t: "Cronologia",
      card_history_d:
        "Ogni avviso inviato: cosa è scattato, quando e dove è arrivato. 7 giorni gratis, di più con Premium.",
      card_schedule_t: "Schedule",
      card_schedule_d:
        "Schedule settimanale Twitch, promemoria prima dello slot e /when, /day e /week in chat.",
      card_chat_t: "Chat",
      card_chat_d:
        "Mini App della chat dello stream in Telegram: leggi e scrivi senza limiti giornalieri, col pulsante chat nell’avviso.",
      feat_langs_t: "Cinque lingue",
      feat_langs_d:
        "Italiano, inglese, russo, ucraino e spagnolo nel bot. Il sito usa la lingua del browser di default.",
      how_title: "Come funziona",
      how_1_t: "Apri il bot",
      how_1_before: "Avvia ",
      how_1_or: " o ",
      how_1_after: " e scegli la lingua.",
      how_2_t: "Aggiungi uno streamer",
      how_2_d: "Nuova iscrizione → tipo → link/username Twitch o link di un’altra piattaforma (inizio live) → destinazione.",
      how_3_t: "Configura il messaggio",
      how_3_d: "Template, immagine, pulsanti, filtri — gratis o opzioni Premium.",
      how_4_t: "Ricevi gli avvisi",
      how_4_d: "Quando scatta l’evento, il bot scrive dove hai indicato.",
      pricing_title: "Gratis e Premium",
      pricing_lead:
        "Gratis: avvisi di inizio live fino a 5 iscrizioni attive. Premium sblocca tipi, sync, opzioni avanzate e altro — paghi in Stars su Telegram.",
      plan_free_t: "Gratis",
      plan_free_price: "0",
      plan_free_per: "Stars",
      plan_free_1: "5 avvisi attivi",
      plan_free_2: "Tipo inizio stream",
      plan_free_3: "DM / canale / Discord / Max / webhook",
      plan_free_4: "Cronologia 7 giorni",
      plan_free_cta: "Inizia gratis",
      plan_prem_t: "Premium",
      plan_prem_price: "da 20",
      plan_prem_per: "Stars",
      plan_prem_1: "Tutti i tipi di avviso",
      plan_prem_2: "Sync dei follow Twitch",
      plan_prem_3: "Opzioni avanzate e AI",
      plan_prem_4: "Mese / anno / lifetime / à la carte",
      plan_prem_cta: "Piani nel bot",
      cta_title: "Pronto per il go-live",
      cta_lead:
        "Apri il bot, aggiungi il primo streamer e tieni la guida a portata di mano.",
      cta_bot: "Apri il bot",
      cta_guide: "Guida",
      cta_status: "Stato",
      footer_blurb:
        "Avvisi multi-piattaforma per Telegram, Discord e Max. Fatto da Marfa. Non affiliato a Twitch.",
      footer_contact: "Contatti",
      footer_links: "Link",
      footer_support: "Supporta il progetto",
      footer_home: "Home",
      footer_guide: "Guida",
      footer_webhook: "Docs webhook",
      footer_privacy: "Privacy",
      footer_placeholders: "Placeholder",
      footer_github: "GitHub",
      footer_donate: "Donazione",
      footer_crypto: "Donazione crypto",
      footer_copy: "© Marfa — Twitch X Telegram",
      footer_design: "Design di",
      doc_back: "Home",
    },
    es: {
      meta_title: "Twitch X Telegram: alertas de retransmisiones",
      meta_desc: "Notificaciones de inicio de retransmisión en Twitch, YouTube Live, TikTok, VK Play, GoodGame y Kick; categoría de Twitch, horario y fin de la retransmisión —en Telegram, Discord, Max o tu webhook HTTPS—. Plan gratuito + Premium Stars.",
      nav_home: "Inicio",
      nav_about: "Características",
      nav_pricing: "Precios",
      nav_guide: "Guía",
      nav_start: "Abrir bot",
      hero_eyebrow: "Alertas multiplataforma en Telegram",
      hero_title: "No te pierdas nunca una retransmisión que te interese.",
      hero_cta_bot: "Abrir en Telegram",
      hero_cta_guide: "Lee la guía",
      hero_scroll: "Desplázate hacia abajo",
      about_title: "Qué hace el bot",
      about_lead: "Elige un canal de Twitch o un enlace de retransmisión en directo de YouTube Live, TikTok, VK Play Live, GoodGame o Kick; decide cuándo enviar la notificación y dónde: por mensaje directo, en el canal, en Discord, en Max o mediante un webhook firmado.",
      feat_alerts_t: "Tipos de alertas",
      feat_alerts_d: "Inicio de la retransmisión (Twitch + YouTube Live, TikTok, VK Play, GoodGame, Kick), cambio de categoría, próximas retransmisiones según la programación de Twitch, fin de la retransmisión, Drops, alertas de juegos, fechas de lanzamiento y sorteos gratuitos.",
      feat_dest_t: "Dondequiera que lo necesites",
      feat_dest_d: "Chat privado, canal o grupo de Telegram (se admiten temas), webhook de entrada de Discord, mensajes directos de Max o tu propio webhook JSON HTTPS con HMAC.",
      feat_tpl_t: "Plantillas y portadas",
      feat_tpl_d: "Plantillas de mensajes con marcadores de posición, vista previa de la retransmisión, portada del juego, vista previa de GIF o vídeo y portada generada por IA (opcional) en la versión Premium.",
      feat_import_t: "A continuación, la importación",
      feat_import_d: "Inicia sesión con OAuth una vez e importa los seguidores de Twitch a tus suscripciones. Con la cuenta Premium, puedes mantenerlos sincronizados automáticamente.",
      feat_extra_t: "Extras",
      feat_extra_d: "Selección aleatoria, clips de IA de VOD, estadísticas de canales… Accede a mucho más con Premium.",
      screens_title: "Configuración, historial, calendario, chat",
      screens_lead: "Las cuatro pantallas que utilizas a diario: configura las alertas una vez, comprueba lo que se ha enviado, planifica la semana y entra en el chat de la retransmisión.",
      card_settings_t: "Configuración",
      card_settings_d: "Plantillas y opciones predeterminadas, idioma, palabras ignoradas, botones y destinos: todo en un solo menú.",
      card_history_t: "Historia",
      card_history_d: "Todas las alertas enviadas por el bot: qué las activó, cuándo y adónde se enviaron. 7 días en la versión gratuita; más tiempo en la versión Premium.",
      card_schedule_t: "Calendario",
      card_schedule_d: "Programación semanal de Twitch, un recordatorio de las próximas retransmisiones antes de que empiecen, además de los comandos /when, /day y /week.",
      card_chat_t: "Chat",
      card_chat_d: "Mini-app de chat en Telegram: lee y publica sin límites diarios, con un botón de chat directamente en la notificación.",
      feat_langs_t: "Cinco idiomas",
      feat_langs_d: "Ruso, inglés, ucraniano, italiano y español en la interfaz de usuario del bot. Esta página web se adapta a la configuración regional de tu navegador de forma predeterminada.",
      how_title: "Cómo funciona",
      how_1_t: "Abre el bot",
      how_1_before: "Inicio ",
      how_1_or: " o ",
      how_1_after: " y elige un idioma.",
      how_2_t: "Añadir una serpentina",
      how_2_d: "Nueva suscripción → tipo de alerta → enlace o nombre de usuario de Twitch, o un enlace a una retransmisión en directo de otra plataforma → destino.",
      how_3_t: "Adapta el mensaje",
      how_3_d: "Plantillas, imágenes, botones, filtros avanzados… Mantén las opciones predeterminadas gratuitas o desbloquea las opciones Premium.",
      how_4_t: "Recibe notificaciones",
      how_4_d: "Cuando se activa el evento, el bot envía el mensaje exactamente al lugar que le hayas indicado.",
      pricing_title: "Gratuito y Premium",
      pricing_lead: "La versión gratuita incluye alertas de inicio de reproducción con hasta 5 suscripciones activas. La versión Premium ofrece más tipos de alertas, sincronización, opciones avanzadas, historial, clips generados por IA y mucho más; se paga con Telegram Stars.",
      plan_free_t: "Gratis",
      plan_free_price: "0",
      plan_free_per: "Estrellas",
      plan_free_1: "5 alertas activas",
      plan_free_2: "Tipo de inicio de la transmisión",
      plan_free_3: "DM / canal / Discord / Max / webhook",
      plan_free_4: "Historial de alertas de los últimos 7 días",
      plan_free_cta: "Empieza gratis",
      plan_prem_t: "Premium",
      plan_prem_price: "a partir de 20",
      plan_prem_per: "Estrellas",
      plan_prem_1: "Todos los tipos de alertas",
      plan_prem_2: "Sincronización de seguidores en Twitch",
      plan_prem_3: "Opciones avanzadas y herramientas de IA",
      plan_prem_4: "Mensual / anual / de por vida / a la carta",
      plan_prem_cta: "Consulta los planes en el bot",
      cta_title: "Listo para cuando empiece la retransmisión en directo",
      cta_lead: "Abre el bot, añade a tu primer streamer y ten a mano esta guía para cada menú.",
      cta_bot: "Abrir bot",
      cta_guide: "Manual de usuario",
      cta_status: "Página de estado",
      footer_blurb: "Alertas de retransmisiones multiplataforma para Telegram, Discord y Max. Desarrollado por Marfa. No está afiliado a Twitch.",
      footer_contact: "Contacto",
      footer_links: "Enlaces del sitio",
      footer_support: "Apoya el proyecto",
      footer_home: "Inicio",
      footer_guide: "Guía",
      footer_webhook: "Documentación sobre webhooks",
      footer_privacy: "Privacidad",
      footer_placeholders: "Marcadores de posición",
      footer_github: "GitHub",
      footer_donate: "Donar",
      footer_crypto: "Donación en criptomonedas",
      footer_copy: "© Marfa — Twitch X Telegram",
      footer_design: "Diseño de",
      doc_back: "Inicio",
    },

  };

  function normalize(raw) {
    if (!raw) return null;
    var code = String(raw).trim().toLowerCase().replace("_", "-");
    if (SUPPORTED.indexOf(code) >= 0) return code;
    var primary = code.split("-")[0];
    if (SUPPORTED.indexOf(primary) >= 0) return primary;
    return null;
  }

  function fromNavigator() {
    var list = [];
    if (navigator.languages && navigator.languages.length) {
      list = navigator.languages;
    } else if (navigator.language) {
      list = [navigator.language];
    }
    for (var i = 0; i < list.length; i++) {
      var hit = normalize(list[i]);
      if (hit) return hit;
    }
    return "en";
  }

  function detect() {
    var params = new URLSearchParams(window.location.search);
    var fromQuery = normalize(params.get("lang"));
    if (fromQuery) return fromQuery;
    try {
      var stored = normalize(localStorage.getItem(STORAGE_KEY));
      if (stored) return stored;
    } catch (e) {}
    return fromNavigator();
  }

  function apply(lang) {
    var pack = STRINGS[lang] || STRINGS.en;
    document.documentElement.lang = lang;
    document.querySelectorAll("[data-i18n]").forEach(function (el) {
      var key = el.getAttribute("data-i18n");
      if (pack[key] != null) el.textContent = pack[key];
    });
    document.querySelectorAll("[data-i18n-placeholder]").forEach(function (el) {
      var key = el.getAttribute("data-i18n-placeholder");
      if (pack[key] != null) el.setAttribute("placeholder", pack[key]);
    });
    var title = pack.meta_title;
    if (title) document.title = title;
    var meta = document.querySelector('meta[name="description"]');
    if (meta && pack.meta_desc) meta.setAttribute("content", pack.meta_desc);
    document.querySelectorAll(".lang-switch a[data-lang]").forEach(function (a) {
      a.classList.toggle("is-active", a.getAttribute("data-lang") === lang);
    });
    var langPages = {
      guide: "/guide",
      privacy: "/privacy",
      placeholders: "/placeholders",
    };
    document.querySelectorAll("a[data-lang-page]").forEach(function (a) {
      var key = a.getAttribute("data-lang-page");
      var base = langPages[key];
      if (!base) return;
      a.setAttribute("href", base + "?lang=" + encodeURIComponent(lang));
    });
    try {
      localStorage.setItem(STORAGE_KEY, lang);
    } catch (e) {}
    try {
      var url = new URL(window.location.href);
      url.searchParams.set("lang", lang);
      window.history.replaceState({}, "", url.pathname + url.search + url.hash);
    } catch (e) {}
  }

  function bindSwitcher() {
    document.querySelectorAll(".lang-switch a[data-lang]").forEach(function (a) {
      a.addEventListener("click", function (ev) {
        var next = a.getAttribute("data-lang");
        // Doc pages keep server-rendered body copy — follow ?lang= href.
        if (document.body.classList.contains("page-docs")) {
          try {
            localStorage.setItem(STORAGE_KEY, next);
          } catch (e) {}
          return;
        }
        ev.preventDefault();
        apply(next);
      });
    });
  }

  var lang = detect();
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () {
      apply(lang);
      bindSwitcher();
    });
  } else {
    apply(lang);
    bindSwitcher();
  }

  window.SiteI18n = { detect: detect, apply: apply, supported: SUPPORTED };
})();
