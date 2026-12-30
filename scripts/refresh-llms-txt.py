#!/usr/bin/env python3
"""Rewrite the Articles section of llms.txt from the public Ghost RSS feed.

Ghost already publishes /blog/rss/ and /blog/sitemap-posts.xml when a post
goes live. This script keeps /llms.txt on the same published set, without a
hand-maintained slug list.
"""
from __future__ import annotations

import argparse
import html
import sys
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

RSS_URL = "https://twitchbot.games/blog/rss/"
ARTICLES_HEADING = "## Articles (Russian)"
OPTIONAL_HEADING = "## Optional"
USER_AGENT = "twitchbot-llms-refresh/1.0"


def fetch_rss(url: str = RSS_URL) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read()


def articles_from_rss(xml_bytes: bytes) -> list[tuple[str, str]]:
    root = ET.fromstring(xml_bytes)
    items: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in root.findall("./channel/item"):
        title = html.unescape((item.findtext("title") or "").strip())
        link = (item.findtext("link") or "").strip()
        if not title or not link or link in seen:
            continue
        if "/blog/" not in link or link.rstrip("/").endswith("/blog"):
            continue
        seen.add(link)
        items.append((title, link))
    return items


def render_articles(items: list[tuple[str, str]]) -> str:
    lines = [ARTICLES_HEADING, ""]
    if not items:
        lines.append("- [Blog](https://twitchbot.games/blog/)")
    else:
        for title, link in items:
            safe_title = title.replace("[", "\\[").replace("]", "\\]")
            lines.append(f"- [{safe_title}]({link})")
    lines.append("")
    return "\n".join(lines)


def replace_articles_section(text: str, items: list[tuple[str, str]]) -> str:
    start = text.find(ARTICLES_HEADING)
    end = text.find(OPTIONAL_HEADING)
    if start < 0 or end < 0 or end <= start:
        raise ValueError("llms.txt is missing Articles or Optional heading")
    block = render_articles(items)
    return text[:start] + block + "\n" + text[end:]


def refresh(path: Path, rss_bytes: bytes | None = None) -> str:
    original = path.read_text(encoding="utf-8")
    items = articles_from_rss(rss_bytes if rss_bytes is not None else fetch_rss())
    updated = replace_articles_section(original, items)
    if updated != original:
        path.write_text(updated, encoding="utf-8")
    return updated


def self_check() -> None:
    rss = b"""<?xml version="1.0"?>
    <rss><channel>
      <item><title>Clip &amp; Follow</title><link>https://twitchbot.games/blog/clip-follow/</link></item>
      <item><title>Skip hub</title><link>https://twitchbot.games/blog/</link></item>
    </channel></rss>
    """
    items = articles_from_rss(rss)
    assert items == [("Clip & Follow", "https://twitchbot.games/blog/clip-follow/")]
    src = "# T\n\n## Articles (Russian)\n\n- [Old](https://example.test/old)\n\n## Optional\n\n- x\n"
    out = replace_articles_section(src, items)
    assert "[Clip & Follow](https://twitchbot.games/blog/clip-follow/)" in out
    assert "example.test/old" not in out
    assert out.endswith("## Optional\n\n- x\n")
    print("self-check ok")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", nargs="?", help="llms.txt to update")
    parser.add_argument("--self-check", action="store_true")
    args = parser.parse_args()
    if args.self_check:
        self_check()
        return 0
    if not args.path:
        parser.error("path is required unless --self-check")
    path = Path(args.path)
    refresh(path)
    print(f"updated {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
