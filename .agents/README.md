# Agent skills (SEO + marketing)

Установлены для Cursor / Agent Skills. Upstream:

- [seo-landing](https://github.com/aleksandr-alhoff/seo-landing) → `.agents/skills/seo-landing/`
- [marketingskills](https://github.com/coreyhaines31/marketingskills) (выборка) → `.agents/skills/{product-marketing,seo-audit,schema,ai-seo,site-architecture,copywriting,copy-editing,cro,content-strategy,programmatic-seo}/`
- [superamped/ai-marketing-skills](https://github.com/superamped/ai-marketing-skills) → `social-post-writer`
- Проектный **`blog-article`** — статьи `/blog` (идеи из HyperFX blog-generation + Jared content + coreyhaines chain; без Hyper MCP)

Контекст продукта: [product-marketing.md](product-marketing.md).  
Лог тем блога: [blog-strategy.md](blog-strategy.md) · черновики: `blog-drafts/`.  
Проектные гейты: `.cursor/rules/seo-site.mdc`, `marketing-pages.mdc`, `blog-articles.mdc`, `ghost-cms.mdc`.

## Написать статью

Скажи агенту «напиши статью …» — он читает `blog-article` + `blog-strategy.md`, пишет один how-to, правит через `copy-editing`, логирует тему.

## Что сознательно не ставили

Полные движки [ericosiu](https://github.com/ericosiu/ai-marketing-skills), swarm [shalintripathi/saas-marketing-agents](https://github.com/shalintripathi/saas-marketing-agents), suite [zubair-trabzada](https://github.com/zubair-trabzada/ai-marketing-claude), HyperFX toolkits — тяжело / другой стек; нужные идеи уже в `blog-article`.

## Обновление

```bash
# из /tmp клонов (см. историю агента) или:
npx skills add coreyhaines31/marketingskills --skill seo-audit schema ai-seo copy-editing …
# seo-landing:
rsync -a --delete --exclude=.git /path/to/seo-landing/ .agents/skills/seo-landing/
```

После обновления — новая чат-сессия.
