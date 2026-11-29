# Agent skills (SEO + marketing)

Установлены для Cursor / Agent Skills. Upstream:

- [seo-landing](https://github.com/aleksandr-alhoff/seo-landing) → `.agents/skills/seo-landing/`
- [marketingskills](https://github.com/coreyhaines31/marketingskills) (выборка) → `.agents/skills/{product-marketing,seo-audit,schema,ai-seo,site-architecture,copywriting,cro,content-strategy,programmatic-seo}/`

Контекст продукта: [product-marketing.md](product-marketing.md).  
Проектные гейты: `.cursor/rules/seo-site.mdc`, `marketing-pages.mdc`, `ghost-cms.mdc`.

## Обновление

```bash
# из /tmp клонов (см. историю агента) или:
npx skills add coreyhaines31/marketingskills --skill seo-audit schema ai-seo …
# seo-landing:
rsync -a --delete --exclude=.git /path/to/seo-landing/ .agents/skills/seo-landing/
```

После обновления — новая чат-сессия.
