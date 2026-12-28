#!/usr/bin/env python3
"""Build a Ghost import JSON from the current static RU blog posts."""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from web_site import BLOG_DIR, BLOG_POSTS_RU  # noqa: E402

# Ghost subdirectory rewrites __GHOST_URL__ to https://twitchbot.games/blog,
# so root-relative /assets and /guide in post HTML must be origin-absolute.
_ORIGIN = "https://twitchbot.games"


def _absolute_root_urls(html: str) -> str:
    return (
        html.replace('href="/', f'href="{_ORIGIN}/')
        .replace('src="/', f'src="{_ORIGIN}/')
    )


def _ms(day: str) -> int:
    dt = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def build() -> dict:
    now = int(time.time() * 1000)
    posts = []
    for i, post in enumerate(BLOG_POSTS_RU, start=1):
        html = _absolute_root_urls(
            (BLOG_DIR / f"{post.slug}.ru.html").read_text(encoding="utf-8")
        )
        published = _ms(post.date_published)
        posts.append(
            {
                "id": i,
                "title": post.title,
                "slug": post.slug,
                "html": html,
                "comment_id": str(i),
                "feature_image": f"https://twitchbot.games{post.og_image}",
                "featured": 0,
                "type": "post",
                "status": "published",
                "locale": "ru",
                "visibility": "public",
                "created_at": published,
                "updated_at": published,
                "published_at": published,
                "custom_excerpt": post.description,
                "meta_title": f"Twitch X Telegram — {post.title}",
                "meta_description": post.description,
                "og_image": f"https://twitchbot.games{post.og_image}",
                "og_title": post.title,
                "og_description": post.description,
                "twitter_image": f"https://twitchbot.games{post.og_image}",
                "twitter_title": post.title,
                "twitter_description": post.description,
            }
        )
    return {
        "meta": {
            "exported_on": now,
            "version": "5.0.0",
        },
        "data": {
            "posts": posts,
        },
    }


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "tmp" / "ghost-blog-import.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(build(), ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"wrote {out} ({len(BLOG_POSTS_RU)} posts)")


if __name__ == "__main__":
    main()
