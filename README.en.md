# Twitch X Telegram / Discord / Max — stream alerts (Twitch, YouTube Live, TikTok, VK Play, GoodGame, Kick), Drops, whispers, and schedule tools

**Go-live on Twitch, YouTube Live, TikTok, VK Play Live, GoodGame, or Kick; category change, upcoming or stream end, a new Drop, game giveaways, or a Twitch whisper — the bot notifies wherever you choose: Telegram, Discord, Max, or your own Webhook.** AI clips from VOD. Manage Twitch schedule from Telegram.

> [!IMPORTANT]
> **Official site:** [twitchbot.games](https://twitchbot.games/) · **Live bot:** [@twitchbot_game](https://t.me/twitchbot_game) / [@twitch2telegram_bot](https://t.me/twitch2telegram_bot) — `/start` for the menu · [status](https://pingzen.dev/status/twitchbot)

Русский: [README.md](README.md)

| Alert types | Destination |
|---|---|
| ![Alert types](assets/gallery/ph-gallery-02-alert-types.png) | ![Destination](assets/gallery/ph-gallery-05-destinations.png) |
| Schedule | History |
| ![Schedule](assets/gallery/ph-gallery-07-schedule.png) | ![History](assets/gallery/ph-gallery-08-history.png) |
| Settings | Chat |
| ![Settings](assets/gallery/ph-gallery-09-settings.png) | ![Chat](assets/gallery/ph-gallery-10-chat.png) |

| Feature | How it works |
|---|---|
| Live bot | [@twitchbot_game](https://t.me/twitchbot_game) / [@twitch2telegram_bot](https://t.me/twitch2telegram_bot) — `/start` for the menu; [status](https://pingzen.dev/status/twitchbot) |
| Languages | Russian, English, Ukrainian, Italian — picked on first `/start`, change in **⚙️ Settings** |
| Alert types | Stream start · category change · upcoming (Twitch schedule) · stream end · New Drops · game alert · release alerts (IGDB) · game giveaways (GamerPower + ITAD) |
| Destinations | DM, channel/group/community (with topics), Discord, Max, or a universal HTTPS Webhook (JSON + HMAC) |
| Channel | Twitch: link, `m.twitch.tv`, or username; **Twitch Team** — `twitch.tv/team/…` (live / category change / end; `{team_name}`, `{team_member}`); for **stream start** also a YouTube Live / TikTok / VK Play Live / GoodGame / Kick link. A Twitch link in DM outside a wizard → offer to create an alert |
| Message template | Placeholders; examples `{username}`, `{game}`, `{name}`, `{steam_price}` / `{steam_players}` (GaugeDB), `{rgg_game}` / `{rgg_turn}` (RGG Land, only if the stream title contains RGG/РГГ; otherwise omitted from the message) — [full list](https://twitchbot.games/placeholders?lang=en). With **advanced options** ⭐ you can paste a Rich Markdown template (headings, lists, tables); the alert is sent as a Telegram rich message. Without Premium, Rich Markdown is not saved; after Premium ends the stored Markdown stays and delivery sends plain text. While the stream is live and the title has RGG/РГГ, messages with `{rgg_*}` may be updated (edit). **Category change** with RGG/РГГ in the title also fires when the current game on RGG Land changes (skipped if Helix already fired a category change in the same window). With **game cover** on and RGG/РГГ in the title: if Helix is Just Chatting/Retro and RGG has an in-progress game, the cover comes from IGDB via `{rgg_game}`; if only completed (or Helix is a real game), Helix cover wins. **Clean title** — in Extras on create and in the edit menu on edit: strips `@streamers` (only if the channel exists on Twitch) and `!commands` from `{name}` (off by default) |
| 🎲 Game alert | In **➕ New** (under Drops): search streams or alert; category → filters (tags / viewers / language / 18+) → **realtime or hourly digest**; live → else VOD; own category in **📋 Subs** |
| 📅 Release alerts | **➕ New** under Game alert; IGDB search (local dump, live API on miss); **Import from Steam** (GaugeDB: library and wishlist) → release watches only when a future **PC/Steam** date exists (not console ports); My subscriptions → Releases/discounts has a “Steam sync” checkbox (same as import: SteamID → period → initial sync); manual dates/platforms (if unknown — still create, backfill later); N days before; shared free active cap of 5; pauses after notify for every selected platform; on the card for **ru** — “Buy” → https://gglead.org/go22483 |
| 🎁 Game giveaways | **➕ New** under Release alerts; stores + platforms (GamerPower + IsThereAnyDeal); optional minimum discount % (ITAD deals from N%+); cards 5 at a time (photo+caption, discount after dates, Steam price via GaugeDB when mapped, store / streams, “Show more”); new games as a short summary + “Details”; **Notify about giveaway** — wait for a giveaway/discount of a chosen game (IGDB platforms + discount %), then pause; **Import from Steam** — wishlist via GaugeDB → discount watches for games already out on PC/Steam |
| 🎲 What to watch? | In **📦 Other**: feeling lucky immediately |
| Cover | Optional alert cover — stream preview (frame, 30‑min refresh; Twitch, YouTube, Kick, VK Play), stream GIF preview ⭐ (~30s autoplay MP4, 30‑min refresh; Twitch), stream video preview ⭐ (~30s muted MP4, 30‑min refresh; Twitch), game cover (Twitch, Kick, VK Play), **AI image** ⭐ (generated from the game description when the alert is sent; Advanced options; Twitch, Kick, VK Play), or your own photo / GIF; caption above or below; caption length is counted the way Telegram does (visible text, up to 1024); if the template is longer, the image goes after the text; link preview then off |
| Delayed send | N minutes after go-live, category change, or going offline (Helix re-check); ⭐ on Extras |
| Restart mute | For stream start: don’t alert again for X minutes if the stream restarts quickly; ⭐ on Extras |
| Repeats | For stream start: re-send the same alert every N minutes from CSV (e.g. `15` or `10,30` — independent intervals) while still live; `0` = off; ⭐ |
| Overlap guard | Channel/group: don’t send a new alert while the previous one for that streamer is still in chat; optionally skip repeats while your message is still the latest; ⭐ |
| Schedule reminders | If the streamer has a Twitch schedule — remind N minutes before |
| Alert history | DM only: last 7 days free, 60 days with Premium (or pay-per-feature); viewed / unviewed marks, “viewed all below”, **To unwatched** pagination jump |
| Advanced options | Extras checklist for everyone (**Main features** / **Advanced settings** sections); the screen ends with a [Full description of the options](https://twitchbot.games/advanced?lang=en) link. The subscription editor repeats the same paragraph and link: image, clean title, ignore / **categories** (alert only when the streamer is online in selected Twitch games) / delay / **alert update** (stream end: rewrite the matching start alert) / restart mute / **repeats** / **overlap guard** (stream start) / delete previous / **pin message** until stream ends (not in DMs) / **custom URL buttons** ⭐, remind about stream (upcoming), **top donations** (stream end: DonationAlerts), **stream cancel** ⭐ (upcoming: day’s slots removed without replacement), **multistream** ⭐ (stream start: GoodGame / VK Play / YouTube / TikTok — prefer all online, send after 15 min anyway), **collab support** ⭐ (stream start: Guest Star / Stream Together on your own channel — OAuth + separate collab template ({guest_login}/{guest_name}/{guest_url}); after the template — mode: send a new alert or edit the previous message), **Create topic** ⭐ (setup step when destination is DM; up to 5 streamers), button color is set on each custom button (`Label | link | Color`; omitted color uses the default), **silent publication** (Telegram: alert without sound), link preview (if URL in template; off with image). DM alerts include a **⏸ Pause alert** button (disables that subscription without blocking the bot; not shown in groups/channels) |
| Subscriptions | **📋 Subs** in the main menu: paginated list; per sub — enable/disable, edit, delete, **Share**; bottom of the list — **🗑 Delete several** (multi-select), **🧺 Cart** and **⏸ Pause** (cart/pause also on type pick; bottom reply stays main menu); **💬 Stream chat** — Mini App with embed + Helix send / Simple IRC |
| Streamer Telegram | After manually creating a stream alert, TG channels are appended to the “Setup complete” message after the alert note (Helix/seeds = curated, no disclaimer; otherwise crowd with disclaimer) |
| Import from Twitch | OAuth → one-time or periodic sync; new follows only, manual subs kept |
| Stream schedule | **📅 Schedule** in **📦 Other**: weekly text wizard; **fix a day** / **vacation** / **skip today’s stream** / Twitch publish — **Premium** (“Twitch schedule tools”); **Time zone** (UTC) |
| System alerts | Toggle admin broadcasts (updates / availability / other / **promotions** for non-Premium users / sync / **new betas**, default off, auto-on on first beta opt-in); Twitch outages (status.twitch.com) when availability is on; Cursor (status.cursor.com) — admins with the same toggle; status DMs include a “turn off in Settings” footer |
| Premium | Trial / Stars month·year·lifetime / à la carte / Twitch sub / premium channel / **gift** — see [Premium](#premium) |
| Partner program | Referral link, 10% of invitees’ Stars Premium, manual withdrawal requests |
| Admin | Background broadcast; scheduled sends; stats; DeepL; withdrawals; demo; **daily digest of new Premium payments** (purchase source from analytics); a new KnockAds creative is shown to the admin for approval first |
| Analytics | [PostHog](https://posthog.com): usage events, Error tracking, Logs (WARNING+), daily `daily_bot_stats` (03:00 UTC), ops cron (`ops_job_ok` / `ops_job_failed` / `ops_job_skipped` for pg-backup and Aiven DR) |
| Commands | Menu: `/start`, `/new`, `/import`, `/list`, `/history`, `/other`, `/settings`, `/help`; also `/cancel`, `/schedule`, `/when`, `/day`, `/week`, `/feedback`, `/chat`, `/etc` |
| Deploy | VPS (Docker) |

## Premium

Stars (Telegram) plans and feature unlocks. A full plan unlocks every row in the features table.

| Plan | Stars | Duration |
|---|---:|---|
| Trial | 0 | 7 days (once) |
| Month | 100 | 30 days, auto-renew |
| Year | 1000 | 365 days |
| Lifetime | 2000 | permanent |
| Gift (month / year / forever) | 100 / 1000 / 2000 | one-time, no renew; link for recipient |
| Single feature | 20 | 30 days each |
| Channel advertising (streamers) | 300 | Stars subscription / month |

Also: a Twitch sub to `PREMIUM_TWITCH_LOGIN` (default `marfapr`) grants full Premium without Stars. Free path **Get for free → Add label**: an active alert into a Telegram channel/group with 500+ members and ≥1 delivery in the last week unlocks full Premium; publications get “Created with @twitchbot_game” (Discord/webhook/Max use https://twitchbot.games/). If conditions fail — one DM and the checkbox turns off. **À la carte** is always available; **month / year / lifetime and trial** unlock after the first delivered alert (Stars grace is an exception). Gates and browse with a known feature open feature-first (buy this feature / pre-select) plus “All plans”. Canceling Stars auto-renew asks a short reason. **Request refund** (first button when paid Premium is active) lists payments from the last 3 days with Yes/No confirm; Telegram keeps a 15% fee, and used-days surcharge is not added to the next purchase. One day before any Stars payment ends (full plan / à la carte / channel ad) — a reminder; for aligned (one-shot) features and canceled channel ads the DM includes a full-period auto-renew invoice. After Stars expiry or a lost Twitch sub — 24h grace with a restore button, then Premium features pause. With Russian locale — **Buy Stars with RF card** button (external link) on the Premium menu and the Stars invoice screen. At checkout you can enter a promo code (discount on the first payment only; auto-renew / repurchase is full price). Mid-cycle à la carte add-ons are invoiced proportionally until the first feature’s billing date (list prices stay the same); then full price.

| Feature | What it unlocks |
|---|---|
| More than 5 active alerts | Removes the free-plan cap of 5 active alerts |
| Alert types beyond live start | Category change, upcoming (schedule), stream end, New Drops (JSON catalog from twitchdrops.app with attribution, hourly digest, stream alerts up to 5 live with Drops-tag priority) |
| Syncs (Twitch + Steam) | Periodic Twitch follow sync and Steam library import into discount/release alerts |
| Advanced alert options | Ignore keywords, **category filter** (alert only when the streamer is online in selected Twitch games; up to 5), delayed send, **alert update** (stream end: rewrite the matching start alert), restart mute, repeats and overlap guard, delete previous, pin until stream ends, multistream (prefer GG/VK/YouTube/TikTok online; send after 15 min anyway), AI cover from the game description on send, schedule stream cancel, **private-chat topic per streamer** (up to 5; otherwise alerts by type) |
| Twitch schedule tools | Publish slots, fix a day, vacation mode, skip today’s stream on Twitch |
| Alert history for 60 days | Free plan keeps 7 days |
| Deleted subscriptions cart for 30 days | Free plan keeps 10 days |
| Channel Follow/Unfollow | Monitoring and alerts — Premium; Live alerts notify new Follows immediately during a stream (off-stream only the digest); Follow / new Follow & Unfollow lists (last 30 days) available without Premium |
| AI clips from VOD | **📦 Other → 🤖 AI clips** (Premium / à la carte `ai_clips`): up to 5 clips — chat «clip»/«клип» → emotion (ASR+score>3; ru/en via local GigaAM-v4, otherwise Groq Whisper) → Groq game context on chat spikes → remaining audio → remaining spikes; without Groq LLM falls back to peaks; Helix Create Clip From VOD; auto for new VODs; **Make compilation** — top clips from your channel for day/week/month → MP4 download link (3 days) |
| Channel stats | **📦 Other → 📊 Channel** (Premium / à la carte `channel_stats`): OAuth your channel → PNG card (avg/peak/airtime/games); Helix poll ~10 min; TwitchTracker summary enrich; polling pauses when Premium ends |
| Proxy VOD | **📦 Other → ▶️ Proxy VOD** (Premium / à la carte `vod_proxy`): send a public VOD link — the bot creates a personal player page for 24 hours; video streams through the bot server (for when Twitch is unavailable in your country), quality up to source with a picker in the player; while a link is active it is also listed on the Proxy VOD screen under “Generated links”; subscriber-only VODs are not shown |
| Audio watch | **📦 Other → 🔊 Audio watch**. Download the Windows agent from the setup screen, extract it, and run it while live: it reads OBS Studio or Streamlabs Desktop meters; if the imbalance lasts about a minute, the bot writes to Telegram that the game is louder than your voice or the game cannot be heard; those messages are deleted when the stream ends. Raw audio is not sent to the server |
| Channel advertising for streamers | Free bot interactions for viewers, Game alert priority, welcome recommend; while live — preview on twitchbot.games (Stars subscription) |

Prices from env: `PREMIUM_STARS_AMOUNT`, `PREMIUM_STARS_YEAR`, `PREMIUM_STARS_LIFETIME`, `PREMIUM_STARS_FEATURE`, `PREMIUM_CHANNEL_STARS`, `PREMIUM_TRIAL_DAYS`, `PREMIUM_FREE_ACTIVE_LIMIT`.

## Quick Start

1. Create a bot via [@BotFather](https://t.me/BotFather) → `TELEGRAM_BOT_TOKEN`
2. Register an app at [Twitch Developer Console](https://dev.twitch.tv/console) → `TWITCH_CLIENT_ID`, `TWITCH_CLIENT_SECRET`
3. Copy `.env.example` to `.env` and fill in values
4. Run `docker compose up -d --build`

Local run:

```bash
python -m venv.venv && source.venv/bin/activate
pip install -r requirements.txt
python main.py
```

Local secrets: encrypted `.env` in git + private key in Bitwarden ([dotenvx](https://dotenvx.com/) — [`docs/dotenvx.md`](docs/dotenvx.md)): `dotenvx encrypt` → `dotenvx bitwarden up` → `git add.env && git commit -m "encrypt.env"` → `dotenvx run -- python main.py`.

## Twitch API keys

1. [Twitch Developer Console](https://dev.twitch.tv/console) → **Register Your Application**
2. **OAuth Redirect URLs** — `https://<your-service>/oauth/twitch/callback` (for follow import; locally use public HTTPS via ngrok/`PUBLIC_BASE_URL`)
3. **Client ID** → `TWITCH_CLIENT_ID`
4. **New Secret** → `TWITCH_CLIENT_SECRET`

Live checks use **Client Credentials**. Follow import uses user OAuth (`user:read:follows`).

## Usage

On first `/start` the bot asks for a language (Russian / English / Ukrainian / Italian), then shows the welcome text with inline **New subscription** / **Help** buttons and the main menu. The Premium-channel demo is **not** created immediately: if after **~24 h** the user still has zero subscriptions, the bot sends an opt-in offer (enable demo / add own streamer / decline). For **en**/**it**, `PREMIUM_TWITCH_LOGIN` (`marfapr`) is excluded from the demo candidate pool.

### New subscription

**➕ New** — pick an alert type first: the screen groups types into three blocks with a short line under each (same wizard starts if you paste a `twitch.tv` link in DM outside a wizard). During wizard steps and alert editing the bot deletes its previous card so the chat is not filled with leftover screens:

| Type | What it does |
|---|---|
| Stream start | Notify when the channel goes live |
| Create with AI | Free-text → basic alert on Twitch or another platform (YouTube Live / TikTok / VK Play Live / GoodGame / Kick — stream start only); Twitch when no platform is named; advanced options only after Premium |
| Category change | Watches the stream start silently; notifies on every category change until the stream ends (no repeat-suppression step; **Premium**) |
| Upcoming stream | Remind N minutes ahead if the streamer has a Twitch schedule (error if none) |
| Stream end | Notify when the stream ends (same wizard, no repeat-suppression step) |

After the stream types (**Stream start** / **Stream end** / **Upcoming stream**) — **Create with AI** (free, needs `GROQ_API_KEY`): describe the alert in your own words → confirm → DM or group/channel bind. Works for Twitch and for YouTube Live, TikTok, VK Play Live, GoodGame and Kick links (those are stream-start only); Twitch is used when no platform is named. If the description has no channel, the bot asks for the username and then builds the alert text from the request. Clip and highlight requests are pointed to **Other → AI clips**. You can upload your own cover after creating the alert. The AI only handles subscription create, not open-ended chat.

Then the wizard (for stream start / category change / stream end / upcoming):

1. **Destination** (you can **Skip** and set it at the end) — DM / channel / group / Discord / Max / Webhook. Channel and group — inline “Choose … (bot already there)” (@ / link / forward) / “Add bot…” (deep link) or `@` / link / ID / forward right away. Starting **New** with an unfinished draft offers finish-draft vs create-new
2. Twitch channel (if an alert of the same type already exists — open editor or continue)
3. Message template — write your own with placeholders. **Manual template** checkbox: after you turn it on, the bot asks you to confirm that the alert will not go out by itself to the channel or chat — before the stream starts you get one message to set the text, that text stays for the whole stream, and only after your reply does the bot publish the alert. **« Back** returns to the template step and clears the checkbox. For **stream end**, **Stream stats** sits under it: a recap (duration, viewers, peak, average) is added to the end of the template
4. **Extras** — checklist with **Main features** / **Advanced settings** sections; the screen ends with **Full description of the options** linking to [`PUBLIC_BASE_URL/advanced`](https://twitchbot.games/advanced?lang=en). The subscription editor repeats the advanced-settings paragraph and the same link. Options: image, clean title, ignore keywords ⭐, **categories ⭐** (stream start / category change: allowlist of up to 5 Twitch games — alert only when the streamer is online in selected ones), delayed send ⭐, **alert update ⭐** (stream end), restart mute ⭐ (stream start), **repeats ⭐** / **overlap guard ⭐** (stream start — overlap is channel/group only), delete previous in channel/group ⭐, pin message until stream ends ⭐, custom URL buttons ⭐, “Reminder button” (upcoming), **“Top donations”** (stream end, DonationAlerts), **“Stream cancel” ⭐** (upcoming), **“Multistream” ⭐** (stream start: GoodGame / VK Play / YouTube / TikTok links — prefer all online, send after 15 min anyway), **“Collab support” ⭐** (stream start: Guest Star / Stream Together on your channel — OAuth + separate collab template ({guest_login}/{guest_name}/{guest_url}); after the template — mode: send a new alert or edit the previous message), **“Create topic” ⭐** (setup step only for DM), button color is set when creating a custom button (`Label | link | Color`; omitted color uses the default), **silent publication** (Telegram: alert without sound), link preview (if the template has a URL); free users see ⭐ options but cannot enable them; unchecked steps are skipped; preview turns off quietly with an image; **💾 Save draft** — paused subscription with current settings
5. Cover (if checked) — `⬜️/✅ Stream preview` (live frame, refreshed every 30 min; Twitch, YouTube, Kick, VK Play), `⬜️/✅ Stream GIF preview ⭐` (~30s MP4 as autoplay animation, refreshed every 30 min; Advanced options; Twitch), `⬜️/✅ Stream video preview ⭐` (~30s muted MP4 as video, refreshed every 30 min; Advanced options; Twitch), `⬜️/✅ Use game cover` (Twitch, Kick, VK Play), `🎨 AI image ⭐` (from game description, generated when the alert is sent; Advanced options; Twitch, Kick, VK Play), or your own photo / GIF and position: start or end of caption (`« Back` on this step; if the visible text is over 1024, only “at the end” is offered); `Next`
6. Link preview (skipped when an image is set)
7. Delay send (minutes) — if checked; after go-live / category change / offline; Helix re-checked before send
8. Restart mute (minutes) — if checked; **stream start** only
9. Repeats (interval minutes, e.g. `15` or `10,30`) — if checked; **stream start** only; `0` = off
10. **Destination** again — silent auto-draft; DM / channel / group / Discord / Max / Webhook → **💾 Save draft**; if early dest is set — **✅ Continue** below that. Cannot enable until a destination is set
11. Channel/group — “Choose … (bot already there)” / “Add bot…” or `@` / link / ID / forward; if the bot is not in the chat yet, setup waits for join; Discord — Incoming Webhook URL; Max — link code; Webhook — HTTPS URL + HMAC. JSON contract + sample: [`docs/outbound-webhook.md`](docs/outbound-webhook.md), [`examples/outbound_webhook_receiver.py`](examples/outbound_webhook_receiver.py)
12. Delete previous bot message? — if checked, before a new alert the bot deletes prior ones for the same streamer in that chat / Discord webhook (type and template do not matter; other streamers are left alone). If the previous alert went out as two messages (text and image), both are deleted. Pin is not available on Discord, Max, or Webhook; delete-previous is also unavailable for Webhook and Max.

Steps 5 / 7 / 8 / 9 / 12 only after checking Extras (and Premium for ⭐). “Reminder button”, clean title, and image are free.

For **upcoming stream**, after the channel and schedule check — template and settings (“Reminder button” — a button with a share link for a stream-start alert; optional “Block repeats” — one upcoming alert per day, schedule changes for that day are ignored; “Stream cancel” ⭐ — separate template when a day’s schedule slots are removed without replacement), then reminder minutes and destination (no “do you want reminders?” ask).

Each step has **Back** and **Cancel** (inline); the **Main menu** stays on the bottom reply keyboard. When editing a subscription — the same Back/Cancel.

**Message template** — the wizard shows examples `{username}`, `{game}`, `{name}`. With advanced options ⭐ the template can be Rich Markdown (`#`, `**`, lists, tables); the alert is sent as a rich message. Full placeholder list (including `started_at`, `viewer_count`, `viewer_avg`, `viewer_peak`, `tags`, `{game_description}`, and for YouTube and TikTok also `{display_name}`, `{followers}`, …): [`PUBLIC_BASE_URL/placeholders`](https://twitchbot.games/placeholders?lang=en) (prod: `https://twitchbot.games`). **Clean title**: on create — **Extras**; on edit — edit menu (same labels as Extras). Strips streamer mentions and commands from `{name}`: removes `@username` when that streamer exists on Twitch, and `!command`-style tokens. Off by default.


**Group or community** — send:
- group link: `https://t.me/name` (no topic — general chat)
- topic link: `https://t.me/c/name/30`
- group `@username`
- group ID (`-100…`)
- forwarded message from the group (“Forwarded from: …”)

Bot permissions in a group: **send messages** (admin is not required for alerts). Also needs permission to **delete messages** (if “delete previous” or “pin message” is on — the bot removes the “pinned a …” service line) and **pin messages** (if “pin message” is on). To post into a **closed topic** — **manage topics** (admin): the bot temporarily reopens the topic → sends → closes it again. During setup the bot must be an **administrator** so Telegram allows checking that you are an admin too; after binding, admin is optional if the needed rights remain.

With “delete old” enabled, the bot removes the previous alert before a new one and also auto-deletes it after about 47 hours (Telegram’s ~48-hour limit), without waiting for the next stream.

After setup the bot sends **“✅ Setup complete!”** (and after edit — **“Subscription updated”**) with an inline **“📨 Test alert”** for stream alerts: live / end / category / upcoming (full test to the chosen destination from the last stream; placeholder if none). The same button sits in the alert editor under Copy / Copy and change type — stream alerts only.

### Game alert / What to watch?

**🎲 What to watch?** (**📦 Other**) — feeling lucky immediately (random games → live).

**🎲 Game alert** (**➕ New**, under Drops) — no feeling lucky. First pick a mode:

| Mode | What it does |
|---|---|
| Search streams by game | Category → filters → live suggestions (else recent VODs); no alert created |
| Game alerts | Category → filters → realtime or hourly digest → creates the alert + suggestions (duplicate → warning only) |

Filters: checkboxes for tags / viewers / language / exclude 18+; value prompts for checked items. Delivery mode and frequency (minutes, default 60, realtime only) — in the **✏️** editor. Digest — hourly, up to 5 streams with “Show more”.

After suggestions: **Suggest again** (no “Filters / new search”).

The bot polls live streams by `game_id` and notifies when a **new** matching stream appears (using the alert’s filters).

### Import from Twitch

**⬇️ Import** — Twitch OAuth, then choose **one-time import** or **sync**:

- if a refresh token is already stored (sync or schedule) — **Import subscriptions manually** instead of authorize (one-time import, paused);
- one-time — same as before, token not stored;
- sync — period in days, refresh token stored encrypted; each run adds new follows (**enabled**) and removes unedited sync imports on unfollow; if an alert was **edited** or is **manual**, the bot asks “Delete alerts?” (Yes / No);
- on import, alerts are created **paused** (DM to self); the bot explains the free active-alert cap and offers **«Enable first N»** or pick channels; Settings → **Sync** (change period / disable).

Twitch Console needs Redirect URL: `https://<service>/oauth/twitch/callback` (see `PUBLIC_BASE_URL`).

### Stream schedule

**📅 Schedule** in **📦 Other** (everyone) — choose a mode:

| Mode | What it does |
|---|---|
| **Create schedule for the week** | Starts the wizard immediately: slots as `HH:MM game | description` (multiple lines = multiple slots; `| description` optional) |
| **Fix slots for a day** | **Premium** (“Twitch schedule tools”): pick a day → text slots → sync to Twitch |
| **Vacation mode** | **Premium**: if already on vacation — exit / change dates; otherwise calendar → auto-exit → Twitch Vacation; “Upcoming stream” alerts skipped while on vacation |
| **Skip today’s stream** | **Premium**: OAuth → cancel remaining slots for today on Twitch (same as Creator Dashboard «Skip») |
| **Time zone** | Set UTC offset (`UTC+3`, `UTC-5`, …); saved for Twitch publishing |

**Weekly wizard:**

1. For each day: slots as text (`15:30 Deponia` or `15:30 Deponia | Description` — multiple lines at once; text after `|` fills the Twitch schedule Description)
2. **No stream planned** — skip the day
3. From day 2 — **Finish** (not shown on the last day)

Result — ready-to-post text, for example:

```
- 20 Jul 15:30 Sovereign Syndicate
- 21 Jul 18:00 Just Chatting
```

Dates and month names follow the user’s language.

Optionally **publish to Twitch** (**Premium**):

1. Confirm “Publish schedule on Twitch?”
2. If no time zone is saved yet — enter UTC (example: New York `UTC-5`)
3. Slot duration: 1–4 h or “Not sure” (default 2 h)
4. OAuth / saved token with `channel:manage:schedule`
5. Existing segments are cleared before creating new ones (full clear for weekly mode; selected day only for "Fix slots for a day")
6. Segments are one-off (Partner/Affiliate) or weekly recurring (fallback); Helix gets the chosen UTC offset
7. Non–Partner/Affiliate + week: Helix publish is deferred until Monday so the current week’s slots are not wiped

### Deleted subscriptions cart

When a subscription is deleted (manually or via Twitch sync) it is saved to the cart. **📋 Subs** includes **🧺 Cart**:

- If there are several alert types — pick a type first (same as view / edit / delete)
- Lists deleted subscriptions from the last **10 days** (free) or **30 days** (Premium / à la carte)
- Multi-select + **♻️ Restore selected**
- Partial restore with a message when the subscription limit is hit

### Twitch stream chat

**📦 Other → 💬 Chat** and New alert → Other: Mini App opens immediately (WebApp button). Menu Button next to the input lists `/start` `/new` `/import` `/list` `/history` `/other` `/settings` `/help` (mirrors the reply keyboard). Mini App: live streams from active subscriptions, search by name/link, stream chat (Twitch embed + send via the field under chat; **Simple** = IRC). Read and send are free with no daily cap.

### Pause notifications

**📋 Subs** includes **⏸ Pause notifications**: enter a number of days (0 turns them back on). Subscriptions stay active; the bot does not deliver stream or system messages until that date.

### Menu and commands

| Button / command | Action |
|---|---|
| `/start` | Main menu |
| `/new` | ➕ New |
| `/import` | ⬇️ Import |
| `/list` | 📋 Subs |
| `/history` | 📜 History |
| `/other` | 📦 Other (alias `/etc`) |
| `/settings` | ⚙️ Settings |
| `/help` | ❓ Help (alias `/feedback`) |
| `/chat` | Stream chat Mini App (from Other — WebApp opens immediately; not in Menu Button) |
| `/cancel` | Cancel current wizard |
| `/schedule` | Manage schedule |
| `/when` | When is the stream? In a group (next Twitch schedule slot; witty reply if none). Slash reply is ephemeral (only the caller; status → result; no auto-delete). Multiple streamers — pick buttons. Free-text “When stream?” stays a public reply |
| `/day` | Today’s schedule (MSK): `- date time game` lines. Also “schedule for the day”. In a group, slash is ephemeral like `/when` |
| `/week` | Next 7 days (MSK). Also “schedule for the week”. All other bot management is DM-only |
| ➕ New | Alert type → wizard |
| ⬇️ Import | OAuth → one-time or sync |
| 📋 Subs | List with enable/disable, edit, delete, share; **🗑 Delete several** (multi-select) / **🧺 Cart** / **⏸ Pause** — last inline on the list |
| 📜 History | DM: 7 days free / 60 days Premium; 🙄/🫣 viewed marks, “viewed all below”, **To unwatched** |
| 📦 Other | Follow/Unfollow (settings Premium), AI clips (Premium / à la carte), whisper alerts, schedule, what to watch (feeling lucky), chat, game info (IGDB card; upcoming / unknown date — “Remind about release” → release alerts wizard; already out — “Find streams”; for **ru** — “Buy” → https://gglead.org/go22483), channel stats (Premium / à la carte), Proxy VOD (Premium / à la carte), audio watch |
| ↳ 📩 Whispers | On after Twitch OAuth; Telegram gets sender, text, conversation link |
| ↳ 📅 Schedule | Week text free; day / vacation / skip today’s stream / publish — Premium “Twitch schedule tools” |
| ↳ 🎲 What to watch? | Feeling lucky immediately; suggest again |
| ↳ 💬 Chat | Twitch stream chat Mini App |
| ⚙️ Settings | Premium, sync, **🤖 Bot**, beta, system alerts, partner program |
| ↳ 🤖 Bot | Ignored words (incl. IGDB), language, auth tokens, **🗂 Topics** (on by default for new users; PostHog A/B `topics-default-on`; legacy users get an opt-in after the first alert; turning off offers to delete Telegram topics or keep them; alerts only → private topics, all other UI stays in General; Premium: optional topic per streamer), **🤝 Team work** (a chat admin lets chosen subscribers post alerts to that chat without moderator/admin rights; they set up the bot from their own account), **⚙️ Defaults** (stream-alert template/options) |
| ↳ ⭐ Premium | Stars, free via Twitch sub / channel·group label (500+), channel ads |
| ↳ 🧪 Beta | Opt-in for new features before public release; Premium features are free during beta |
| ↳ 🔑 Tokens | Revoke Twitch or DonationAlerts (from Bot settings) |
| ↳ 🤝 Partner program | Stats, link, withdraw (≥ 500 Stars), your requests |
| ↳ 🔔 System notifications | Bot update, availability (bot / Twitch status), other, promotions, sync, and new-beta alerts |
| ⚙️ Admin | Broadcast, stats, withdrawals, demo mode (`ADMIN_USER_IDS` only) |
| ↳ 📣 Broadcast | “Bot updates”, “Bot availability”, “Other”, or “Promotions” (non-Premium only); scheduled send (MSK default, per-user UTC offset when set); final stats after all UTC waves; footer with type and how to disable in Settings |
| ↳ 💸 Withdrawals | Partner requests: ✅ paid / ❌ reject (balance restored) |
| ↳ 📊 Statistics | Users, subscriptions, languages, paid Premium; same snapshot sent daily to PostHog (`daily_bot_stats`) |
| ↳ 🎬 Demo mode | Start from Admin: free-user menu without Premium, demo subscriptions; **Admin is hidden**, «Demo mode» stays on the main menu — press again to exit and wipe all demo data |
| ❓ Help | @immarfa or [Issues](https://github.com/Marfa/twitch-telegram-bot/issues); [bot status](https://pingzen.dev/status/twitchbot) |

### Partner program

In **⚙️ Settings → 🤝 Partner program**:

1. **Get link** — `t.me/<bot>?start=ref_<your_id>`
2. Invitee opens the link → referrer is bound once
3. Each **Stars Premium** payment / renewal by the invitee credits **10%** Stars to the partner balance
4. **Request withdrawal** — full available balance if ≥ 500 Stars; admin gets a request with action buttons
5. **My requests** — statuses: pending / paid / rejected

Commission applies only to Stars Premium (not Twitch-sub Premium or external donations). Telegram Bot API cannot transfer Stars to users — the admin pays out manually and marks the request in the bot.

Weekly admin report (Mon 10:00 MSK): total users (parentheses = change vs the previous mailing), new users and Stars payers for the week, active trials. On the 1st at 10:00 MSK — the same for the previous calendar month.

**Edit** — same shared options order as Extras: image, `⬜️/✅` clean title / delete previous (same streamer in chat) / pin message / remind about stream (upcoming) / top donations (stream end) / link preview / **“How soon to remind”** / **“Block repeats”** (upcoming, when reminder is on) / **“Stream cancel” ⭐** (upcoming), restart mute, repeats / overlap guard (live), ignore and **categories** / delay (minutes step, ⭐ where needed), plus template, destination, change type / copy.

Notification template example:

```
{username} is live!
{name}
Category: {game}
```

## Deploy

### VPS (auto-deploy)

Server checkout: `/opt/twitch-telegram-bot` (with `.env` beside it).

On push to `main`, GitHub Actions SSHs in, runs `git fetch` + `reset --hard origin/main`, then `scripts/vps-deploy.sh`: build while the old bot still runs, recreate, `/health` check. If health fails, roll back to the image tagged `twitch-telegram-bot-bot:previous` before the build (the workflow stays red, but the old bot answers again). If that image is already gone, the deploy stops before the build and leaves the running bot untouched. Also nightly pg-backup cron, Ghost backup (`/var/backups/ghost-twitchbot`, kept at most 7 days), and (if `AIVEN_DATABASE_URL` is set) DR sync of live Postgres into Aiven at 03:15 UTC (`igdb_*` excluded — rebuilt on VPS). Secrets: `VPS_HOST`, `VPS_USER`, `VPS_SSH_KEY`.

Manual run: Actions → **Deploy VPS** → **Run workflow**.

Public HTTPS is terminated by **nginx** on the VPS (`twitchbot.games` via Cloudflare Proxied → upstream `twitchbot_backend`). `compose.vps.yml` has **bot-blue** (`127.0.0.1:8080`) and **bot-green** (`127.0.0.1:8088`); Deploy brings up idle. It pauses new Telegram updates on active, finishes accepted updates, and flushes persistence. It recreates idle from the final snapshot, flips nginx, stops the old color, and writes `/data/bot_leader_color`. The first upgrade from an older image uses a brief stop-and-reload cutover instead. Prod: `TELEGRAM_MODE=webhook` (local polling). nginx applies per-client `limit_req` on Mini App `/app/` and `/app/chat/api/` (sample: [`deploy/nginx/`](deploy/nginx/)); `/health` and `/health/c/` are unlimited (PingZen).

VPS `.env` needs `POSTGRES_PASSWORD` (Postgres via `compose.vps.yml`), `PUBLIC_BASE_URL` for OAuth (e.g. `https://twitchbot.games`), and `ENABLE_PREMIUM=1`, `ENABLE_HELP=1`, `ENABLE_PARTNER=1` (off by default in source). Optional `AIVEN_DATABASE_URL` — cold Postgres mirror on Aiven (the bot does not use it).

### Local / Docker

Leave `DATABASE_URL` unset — SQLite is used (`DATABASE_PATH`, volume in `compose.yml`).

## Environment variables

| Variable | Description |
|---|---|
| `TELEGRAM_BOT_TOKEN` | BotFather token |
| `TWITCH_CLIENT_ID` | Twitch Client ID |
| `TWITCH_CLIENT_SECRET` | Twitch Client Secret |
| `ADMIN_USER_IDS` | Admin Telegram user IDs (comma-separated) |
| `CHECK_INTERVAL` | Twitch live poll interval, seconds (default 60) |
| `SCHEDULE_CHECK_INTERVAL` | Twitch schedule reminder poll, seconds (default 180) |
| `POSTGRES_PASSWORD` | Postgres password on VPS (`compose.vps.yml`) |
| `DATABASE_URL` | PostgreSQL. If unset — SQLite (`compose.vps.yml` sets it) |
| `AIVEN_DATABASE_URL` | VPS: nightly DR sync into Aiven excluding `igdb_*` (not used by the bot; usually `sslmode=require`) |
| `DATABASE_PATH` | SQLite: local `data/bot.db`, Docker `/data/bot.db` |
| `MAX_SUBSCRIPTIONS_PER_OWNER` | Subscription limit per user (default 25) |
| `ENABLE_PREMIUM` | Premium shop and gates (`0` default — all paid features free; set `1` on VPS) |
| `ENABLE_HELP` | Help button (`0` default — hidden, paid features free; set `1` on VPS) |
| `ENABLE_PARTNER` | Partner program (`0` default — off; set `1` on VPS) |
| `PREMIUM_FREE_ACTIVE_LIMIT` | Active alerts without Premium (default 5) |
| `PREMIUM_STARS_AMOUNT` | Monthly Stars subscription (default 100) |
| `PREMIUM_STARS_YEAR` | Yearly Stars one-shot (default 1000) |
| `PREMIUM_STARS_LIFETIME` | Lifetime Premium Stars (default 2000) |
| `PREMIUM_STARS_FEATURE` | Per-feature monthly Stars (default 20) |
| `PREMIUM_CHANNEL_STARS` | Channel advertising for streamers, Stars / month (default 300) |
| `PREMIUM_TRIAL_DAYS` | Trial length in days (default 7) |
| `PREMIUM_SUBSCRIPTION_PERIOD` | Stars subscription period, seconds (default 2592000 ≈ 30 days) |
| `PREMIUM_TWITCH_LOGIN` | Twitch login for free Premium via sub (default `marfapr`) |
| `REFERRAL_COMMISSION_PERCENT` | Partner commission on Stars Premium, % (default 10) |
| `REFERRAL_WITHDRAW_MIN_STARS` | Minimum withdrawal request, Stars (default 500) |
| `PUBLIC_BASE_URL` | Public HTTPS origin: [landing](https://twitchbot.games/) (`/`), OAuth (`…/oauth/twitch/callback`), placeholders (`…/placeholders`), advanced settings (`…/advanced`), [user guide](https://twitchbot.games/guide?lang=en) (`…/guide`), [webhook](https://twitchbot.games/webhook) (`…/webhook`), sitemap/robots. Prod: `https://twitchbot.games` |
| `TOKEN_ENCRYPTION_KEY` | Optional 32-byte key (url-safe base64) for at-rest AES-256-GCM (`enc:v2:`; else derived from `TELEGRAM_BOT_TOKEN`) |
| `WEBAPP_TOKEN_KEY` | Optional HMAC key for Mini App URL tokens `t=` (else `TELEGRAM_BOT_TOKEN`; use a dedicated value in prod) |
| `PORT` | Health/OAuth port (default 8080) |
| `DEEPL_API_KEY` | DeepL — auto-translate admin broadcasts to recipient language |
| `GROQ_API_KEY` | (opt.) Groq LLM + Whisper fallback — emotion score on top-10 audio and game/chat context on chat spikes for AI clips |
| `ASR_SIDECAR_URL` | (opt.) local ASR sidecar (`http://asr:8090` in compose): tinylid + GigaAM-v4 for ru/en windows |
| `BOTHUB_API_KEY` | (opt.) BotHub — AI alert covers; feature skipped if unset |
| `BOTHUB_IMAGE_MODEL` | Cover model (default `gemini-3.1-flash-lite-image`) |
| `BOTHUB_IMAGE_MODEL_FALLBACK` | Fallback on CAPS / NOT_ENOUGH_TOKENS error code (default `gemini-2.5-flash-image`; empty = no fallback) |
| `ISTHEREANYDEAL_API_KEY` | (opt.) IsThereAnyDeal game giveaways; without it only GamerPower is used |
| `GAUGEDB_API_KEY` | (opt.) GaugeDB — `{steam_price}` / `{steam_players}` / … and Steam price on giveaway cards; Bearer `gdb_…` |
| `GAUGEDB_DEFAULT_COUNTRY` | (opt.) fallback Steam country when user lang is unknown; else ru→RU, uk→UA, it→IT, en→US |
| `YOUTUBE_API_KEY` | (opt.) YouTube Data API v3 — Multistream live checks (Google Cloud → API key); YouTube alert display name and followers |
| `ORIANE_API_KEY` | (opt.) TikTok alert cards: display name and followers ([Oriane](https://www.oriane.xyz/api)); YouTube fallback when the Data API key is missing |
| `KICK_CLIENT_ID` / `KICK_CLIENT_SECRET` | (opt.) Kick Public API — live state, title, and category for Kick alerts (Account Settings → Developer, 2FA required) |
| `VKVIDEO_CLIENT_ID` / `VKVIDEO_CLIENT_SECRET` | (opt.) VK Video Live DevAPI — live state, title, category, and past-broadcast preview for VK Play (app at dev.live.vkvideo.ru) |
| `YOUTUBE_SEARCH_CALLS_PER_DAY` | Daily `search.list` budget, default 90. Live polls use uploads and `videos.list`; search is for a custom URL and for a live that is not among the latest uploads |
| `YOUTUBE_DATA_UNITS_PER_DAY` | Daily YouTube Data API units for `channels` / `playlistItems` / `videos`, default 9000 |
| `STREAM_PREVIEW_REFRESH_SECONDS` | Preview/MP4 refresh interval while live (default 1800) |
| `POSTHOG_API_KEY` | PostHog **Project API key** (`phc_…`). Analytics off if unset |
| `POSTHOG_HOST` | Ingestion host (default `https://us.i.posthog.com`; EU: `https://eu.i.posthog.com`) |
| `POSTHOG_ISSUE_WEBHOOK_SECRET` | Bearer secret for `POST /hooks/posthog-issues` (Issue + Inbox Report → admins) |
| `HOSTKEY_LOGIN_WEBHOOK_SECRET` | Secret for `POST /hooks/hostkey-login?token=…` (InvAPI API-key usage notify → admins only) |
| `POSTHOG_API_KEY_PERSONAL` | Personal API key (`phx_…`) for Inbox reports polling. Empty = polling off |
| `TRACES_SAMPLE_RATIO` | Share of requests traced over OTLP (1.0 = all; needs `POSTHOG_API_KEY`) |
| `TRACES_OTLP_ENDPOINT` | OTLP traces endpoint (default `POSTHOG_HOST` + `/i/v1/traces`) |
### PostHog

Optional. Use the **Project API key** (`phc_…`) from Project settings → Project variables (not Personal `phx_` or Project secret `phs_`).

| What | Where in PostHog |
|---|---|
| `/start`, alerts, import, premium, blocks | Activity / Product analytics → Trends |
| Unhandled exceptions | Error tracking |
| New / reopened Issue | Alert → HTTP webhook → Telegram admins (RU via DeepL) |
| New Inbox Report (`$scout_report_emitted`, `outcome=surfaced`) | Webhook + poll `signals/reports/` every 5 min (also reports with no Scout event) |
| `logger.warning` / `logger.error` / `exception` | Logs (`service.name=twitch-telegram-bot`, no INFO) |
| Admin stats snapshot | `daily_bot_stats` event daily at 03:00 UTC |

`daily_bot_stats` properties: `users`, `notify_users`, `unique_owners`, `subscriptions_*`, `unique_twitch_channels`, `premium_paid`, `blocked_users`, `sys_*`, `locale_*`, `max_users`, `max_destinations_enabled`, `max_channel_subscribers` (Max channel subscribers when the API is available).

Premium (already in PostHog, Trends / Funnels):

| Event | When | Useful properties |
|---|---|---|
| `premium_gate_shown` / `premium_gate_get` | feature gate → Get Premium | `feature`, `first_step` |
| `premium_opened` | Premium screen | `source`, `feature` |
| `premium_pay_started` | invoice link issued | `kind`, `stars`, `source`, `feature` |
| `premium_purchased` | plan / à la carte paid | `kind`, `stars`, `features`, `source`, `feature` |
| `premium_channel_purchased` | streamer Premium channel | `stars`, `twitch_login`, `source` |
| `premium_gift_purchased` / `premium_gift_redeemed` | gift bought / claimed | `kind`, `stars` / `buyer_id` |

Funnel: `premium_opened` → `premium_pay_started` → `premium_purchased` (break down by `source` / `kind`). Stars volume: Trends → `premium_purchased` → Property value `stars` (sum).

Churn / blocks: `bot_blocked` with `source` (`my_chat_member`, `delivery`, `handler`, `system_dm`, `whisper`, …), optional `alert_type` / `dest_type`, plus DB context (`active_subs`, `total_subs`, `has_demo_sub`, `last_alert_channel` / `last_alert_age_hours`, …); successful delivery to any dest (`dm` / `channel` / `group` / `discord` / `webhook` / `max`) → `alert_sent` (`alert_type`, `dest_type`). Menu Button sync discovering already-unreachable users → separate `bot_unreachable_detected` (`source=stream_chat_menu`), not churn. In Trends: path `alert_sent` → `bot_blocked`, or break down `bot_blocked` by `source`. Pause from an alert: callback `alert_pause:{sub_id}` (older messages — deep link `?start=pause_{sub_id}`) → `subscription_paused_from_alert`. Edits of posts in channels and groups → `post_edited` (`chat_id`, `chat_type`, `is_channel_post`, `message_id`, `edit_date`, `editor_id` / `editor_username`, `editor_known_user`); channel edits arrive as `edited_channel_post`, not `edited_message`, and the Bot API does not name the admin who edited.

One-shot snapshot / approximate backfill: `python scripts/posthog-stats-snapshot.py [--backfill]` (on VPS inside the bot container).

## Architecture

| Module | Role |
|---|---|
| `bot.py` | App wiring (`build_application`), edit flow, handler re-exports |
| `handlers/` | Domain handlers: wizard, subscriptions, watch, broadcast, schedule, settings, … |
| `bot_helpers.py` | Shared UI helpers (menu, wizard, admin, DM) |
| `db/` | SQLite or PostgreSQL, watch filters, referrals |
| `self_check/` | Characterization checks + handler smoke (`python -m self_check`; CI: ruff F821) |
| `analytics.py` | PostHog: usage events, errors, WARNING+ Logs, daily `daily_bot_stats` |
| `locales/` + `i18n.py` | Strings (en/ru/uk/it/es) and keyboards |
| `premium.py` / `premium_handlers.py` | Premium (Stars / Twitch), referral credits |
| `beta.py` | Beta catalog (`beta/manifest.json`), opt-in/out, runtime gate, Premium bypass |
| `demo_mode.py` | Admin Demo mode flag (free UX + wipe demo subscriptions) |
| `twitch.py` | Helix API, live discovery, templates, status.twitch.com |
| `translate.py` | DeepL for admin broadcasts / IGDB blurbs |
| `links.py` | `t.me/c/…/topic` parsing |
| `health.py` | `/health` (DB ping + `check_streams` freshness; deploy gate), `/health/c/<name>` (components: db, twitch, telegram, igdb, posthog, groq, bothub, deepl, youtube, itad, gamerpower, twitchdrops, donationalerts, clips_oauth, max, webhook_delivery), `/media/compilations/{token}.mp4` (clip compilation download, 3-day TTL), `/placeholders`, `/advanced`, `/privacy`, `/webhook`, `/api/site/live-premium`, Twitch OAuth callback, PostHog Issue/Report webhook, Max `/hooks/max/*`. Landing, `/guide`, sitemap, and robots are served by nginx from `/opt/twitchbot-site` ([Twichxtelegramghost](https://github.com/Marfa/Twichxtelegramghost)) |

Twitch Helix poll ~60 s, Statuspage (Twitch, Cursor) ~120 s, Telegram polling; public HTTPS: landing `/` and `/guide` (nginx, site in Twichxtelegramghost), `/blog/` (Ghost), webhook/privacy/placeholders/advanced, OAuth, `/health`, PostHog Issue+Report webhook.

## License

**CC BY-NC-SA 4.0** — see [LICENSE](LICENSE)

## Twitch and privacy

This bot is **not affiliated with**, endorsed by, or sponsored by Twitch Interactive, Inc. Helix data is used only to power bot features (alerts, import, schedule, chat, etc.) and is not sold as a dataset. OAuth prompts include a short privacy notice; details: [`/privacy`](https://twitchbot.games/privacy?lang=en).

Games metadata (lucky pick, ignore genres/publishers, covers, releases) is powered by [IGDB.com](https://www.igdb.com); the bot keeps the needed CSV dumps locally and refreshes them about once a day. Steam prices and player counts in templates/giveaways come from [GaugeDB](https://gaugedb.com) (*Source: GaugeDB*); not affiliated with Valve or Steam. RGG Land fields in `{rgg_*}` come from [rgg.land](https://rgg.land) (public pages, with organizers’ permission); this bot is not affiliated with RGG Land.

---

Built with Cursor

Support: [Donate](https://www.donationalerts.com/r/themarfa) · [Crypto](https://nowpayments.io/donation/themarfa) · [Telegram Tribute](https://t.me/tribute/app?startapp=dBlc)
