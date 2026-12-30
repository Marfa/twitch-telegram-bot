---
name: blog-article
description: "When the user wants to write, outline, draft, or refresh a marketing blog article for twitchbot.games (/blog/{slug}). One excellent how-to per run: pick a fresh topic, answer one search question, write in product voice, edit AI tells, add SEO/schema hooks. Use for blog posts, informational articles, or «напиши статью». For topic planning only see content-strategy; for landing/pricing page copy see copywriting; for polishing an existing draft see copy-editing."
metadata:
  version: 1.0.0
  sources:
    - coreyhaines31/marketingskills (content-strategy, copywriting, copy-editing)
    - hyperfx-ai/marketing-skills (blog-generation: memory log, one post, AI-citable)
    - jaredrhod/ai-marketing-skills (help-first content, ungated lead magnet)
    - superamped/ai-marketing-skills (social-post-writer for distribution)
---

# Blog article (Twitch X Telegram)

You write **one** informational how-to for https://twitchbot.games/blog — not a second full guide, not a sales landing.

## Always read first

1. [`.agents/product-marketing.md`](../../product-marketing.md) — voice, ICP, proof rules, CTA.
2. [`.agents/blog-strategy.md`](../../blog-strategy.md) — topic log + cluster plan. **Read before choosing a topic; append after publishing a draft.**
3. Project gates: `.cursor/rules/marketing-pages.mdc`, `seo-site.mdc`, `ghost-cms.mdc`, `blog-articles.mdc`.

## Skill chain (do not skip)

| Step | Skill / rule | Output |
|------|----------------|--------|
| 1. Topic | `content-strategy` + `blog-strategy.md` log | One primary question + slug; must not repeat a logged post |
| 2. Draft | This skill + `copywriting` patterns | Full article Markdown/HTML-ready |
| 3. Edit | `copy-editing` | Remove AI tells; tighten |
| 4. SEO | `seo-site` / `schema` / `ai-seo` | title, description, canonical, headings, JSON-LD fields |
| 5. Distribute (optional) | `social-post-writer` | 2–3 short posts from the article |

Do **not** pull HyperFX / WordPress / Firecrawl toolkits. Drafts and published posts live in Ghost. Create and edit drafts through the Admin API (`https://twitchbot.games/blog/ghost/api/admin/`) with `GHOST_TWITCH_ADMIN_API_KEY` from dotenvx `.env`. Load via `dotenv_loader`; never print the key or JWT. Do not write article files into git.

## Memory contract (non-skippable)

File: `.agents/blog-strategy.md`

1. **Before** picking a topic — read the Published / Draft log. Never repeat a slug or the same primary question.
2. **After** delivering a draft — append a log row (date, slug, primary question, status `draft` or `published`).
3. If the file is missing, recreate it from the template in that path, then continue.

## What a good post is

From Jared: content is an **ungated lead magnet** — help the reader with their problem; do not lead with company biography.

From HyperFX blog-generation (adapted, no Hyper MCP):

- One post per run; people-first; clear point of view.
- Open with the **answer** (AI-citable); then steps; end with CTA.
- Unique value vs SERP: product-true steps only this bot can give (menus, limits, Stars, destinations). If you cannot name the information gain, stop and pick another topic.

## Article shape

1. **Title** — matches search intent; no clickbait.
2. **Lead (2–4 sentences)** — answer the primary question.
3. **Steps / sections** — H2/H3 that mirror how people ask; product language from guide / `product-marketing.md`.
4. **CTA** — open bot `https://t.me/twitchbot_game?start=site` + link to the matching `/guide?lang=ru#…` anchor.
5. **Product links** — 1–2 in-body links to `https://twitchbot.games/` and `/guide?lang=ru`, with anchors such as «бот для оповещений о стримах в Telegram». Guide and doc pages default to English unless `?lang=ru` is on the URL.
6. **Related** — link hub `/blog` and 1–2 sibling posts when they exist.
7. **Legal** — Twitch not affiliated; IGDB credit only if the article shows IGDB data.

## Facts (do not invent)

- Prices, free limits, Premium feature ids — from code / README / `locales`, not guesses.
- No fake case studies, user counts, or rankings.
- RU default for apex marketing copy unless the user asks for another locale; keep EN parity when shipping both.

## Output locations

- Create or update the post in Ghost as a **draft** through the Admin API (`GHOST_TWITCH_ADMIN_API_KEY`). Do not add `.agents/blog-drafts/` or `webapp/blog/` files.
- When the user asks to ship: publish in Ghost and keep `/blog/{slug}/`. Ghost sitemap and RSS update themselves; `scripts/refresh-llms-txt.py` refreshes the Articles list in `llms.txt`. Do not hand-add the slug to a static sitemap.
- Topic memory stays in `.agents/blog-strategy.md` only.

Do not add nav/sitemap entries for drafts.

## Done checklist

- [ ] Topic not in `blog-strategy.md` log (or explicitly a refresh)
- [ ] One primary question answered in the first screen of text
- [ ] Steps match real bot UX
- [ ] CTA to bot + guide, plus homepage/guide product anchors
- [ ] `copy-editing` pass (no «it's not X, it's Y» / empty triad lists)
- [ ] Draft created or updated in Ghost (not in git)
- [ ] Log row appended to `blog-strategy.md`
- [ ] Optional: social variants via `social-post-writer`
