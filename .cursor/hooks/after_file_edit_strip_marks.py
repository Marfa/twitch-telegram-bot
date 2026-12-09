#!/usr/bin/env python3
"""afterFileEdit: снять скрытые Unicode-метки с текстов сайта."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from lib.strip_ai_marks import clean_file, is_text_artifact_path

_SITE_PREFIXES = (
    "webapp/blog/",
    "webapp/guide/",
    "webapp/site/",
    ".agents/blog-drafts/",
)


def _file_path(payload: dict) -> Path | None:
    for key in ("file_path", "path", "filePath"):
        value = payload.get(key)
        if value:
            return Path(value)
    nested = payload.get("file") or {}
    if isinstance(nested, dict):
        value = nested.get("path") or nested.get("file_path")
        if value:
            return Path(value)
    return None


def _is_site_text(path: Path) -> bool:
    if not is_text_artifact_path(path):
        return False
    try:
        rel = path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return False
    return any(rel.startswith(prefix) for prefix in _SITE_PREFIXES)


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        print("{}")
        return
    path = _file_path(payload if isinstance(payload, dict) else {})
    if path and path.is_file() and _is_site_text(path):
        try:
            clean_file(path, force=True)
        except Exception:
            pass
    print("{}")


if __name__ == "__main__":
    main()
