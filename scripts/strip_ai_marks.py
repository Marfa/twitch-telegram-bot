#!/usr/bin/env python3
"""Очистить файл(ы) от скрытых AI Unicode-меток (Layer A)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lib.strip_ai_marks import clean_file, is_text_artifact_path, strip_marks

# Default site / content trees for twitchbot.games
DEFAULT_ROOTS = (
    ROOT / "webapp" / "blog",
    ROOT / "webapp" / "guide",
    ROOT / "webapp" / "site",
    ROOT / ".agents" / "blog-drafts",
)


def _iter_paths(raw: list[Path]) -> list[Path]:
    out: list[Path] = []
    for path in raw:
        if path.is_dir():
            for child in path.rglob("*"):
                if child.is_file() and is_text_artifact_path(child):
                    out.append(child)
        elif path.is_file():
            out.append(path)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "paths",
        nargs="*",
        type=Path,
        help="Файлы или каталоги (по умолчанию — blog/guide/site + drafts)",
    )
    parser.add_argument(
        "--stdin",
        action="store_true",
        help="Читать текст из stdin, писать в stdout",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Только проверить; exit 1 если есть метки",
    )
    args = parser.parse_args()

    if args.stdin:
        cleaned = strip_marks(sys.stdin.read())
        sys.stdout.write(cleaned)
        return 0

    paths = list(args.paths) if args.paths else list(DEFAULT_ROOTS)
    changed = 0
    for path in _iter_paths(paths):
        if args.check:
            original = path.read_text(encoding="utf-8")
            if strip_marks(original) != original:
                print(f"dirty {path}")
                changed += 1
            continue
        if clean_file(path, force=True):
            print(f"cleaned {path}")
            changed += 1
    print(f"changed={changed}")
    return 1 if args.check and changed else 0


if __name__ == "__main__":
    raise SystemExit(main())
