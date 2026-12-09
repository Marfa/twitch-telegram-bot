#!/usr/bin/env python3
"""Синхронизировать vendored Layer A из guillaumemeyer/watermarks-remover.

Upstream: skills/clean-user-facing-text/scripts/text_unicode.py
Target:   lib/strip_ai_marks.py
Pin:      config/vendored/watermarks-remover.json

Политика (не менять без явного решения):
- только Layer A (clean_text); без Layer B / paraphrase;
- без LATIN_CONFUSABLES (кириллица не мапится на латиницу);
- без inspect/report API.

Примеры:
  python scripts/sync_watermarks_remover.py --check
  python scripts/sync_watermarks_remover.py --apply
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "config" / "vendored" / "watermarks-remover.json"
TARGET = ROOT / "lib" / "strip_ai_marks.py"

API_VERSION = "2022-11-28"


def _http_json(url: str) -> dict | list:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": "twitch-telegram-bot-sync-watermarks",
    }
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if not token:
        try:
            token = subprocess.run(
                ["gh", "auth", "token"],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
            ).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            token = ""
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise SystemExit(f"HTTP {e.code} for {url}: {body[:500]}") from e


def load_manifest() -> dict:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def save_manifest(data: dict) -> None:
    MANIFEST.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def latest_source_commit(repo: str, source_path: str) -> str:
    url = (
        f"https://api.github.com/repos/{repo}/commits"
        f"?path={quote(source_path)}&per_page=1"
    )
    data = _http_json(url)
    if not isinstance(data, list) or not data:
        raise SystemExit(f"no commits for {repo}:{source_path}")
    return data[0]["sha"]


def fetch_source(repo: str, source_path: str, ref: str) -> str:
    url = f"https://api.github.com/repos/{repo}/contents/{source_path}?ref={ref}"
    data = _http_json(url)
    if not isinstance(data, dict) or "content" not in data:
        raise SystemExit(f"unexpected contents payload for {source_path}@{ref}")
    return base64.b64decode(data["content"]).decode("utf-8")


def transform_upstream(upstream: str, pin: str) -> str:
    """Adapt upstream text_unicode.py → lib/strip_ai_marks.py."""
    start = upstream.index("# Optional confusable Latin lookalikes")
    end = upstream.index("# Variation selectors beyond FE0x")
    upstream = upstream[:start] + upstream[end:]

    upstream = upstream.replace(
        """    normalize_spaces: bool,
    treat_confusables: bool,
    strip_emoji_glue: bool,
    strip_bidi: bool,
""",
        """    normalize_spaces: bool,
    strip_emoji_glue: bool,
    strip_bidi: bool,
""",
    )
    upstream = upstream.replace(
        """    if normalize_spaces and cp in SPACE_HOMOGLYPHS:
        return ("replace", SPACE_HOMOGLYPHS[cp], "space")
    if treat_confusables and cp in LATIN_CONFUSABLES:
        return ("replace", LATIN_CONFUSABLES[cp], "confusable")
    if unicodedata.category(ch) == "Cf" and cp not in SPACE_HOMOGLYPHS:
""",
        """    if normalize_spaces and cp in SPACE_HOMOGLYPHS:
        return ("replace", SPACE_HOMOGLYPHS[cp], "space")
    if unicodedata.category(ch) == "Cf" and cp not in SPACE_HOMOGLYPHS:
""",
    )

    cut_inspect = upstream.index("\n@dataclass\nclass CharHit:")
    human = upstream.index("\ndef human_report(")
    clean_start = upstream.index("\ndef clean_text(")
    clean_block = upstream[clean_start:human]
    upstream = upstream[:cut_inspect].rstrip() + "\n" + clean_block.rstrip() + "\n"

    upstream = upstream.replace("from dataclasses import dataclass, field\n", "")
    upstream = upstream.replace(
        "from difflib import SequenceMatcher\n",
        "from difflib import SequenceMatcher\nfrom pathlib import Path\n",
    )
    upstream = upstream.replace(
        """            normalize_spaces=normalize_spaces,
            treat_confusables=aggressive_homoglyphs,
            strip_emoji_glue=strip_emoji_glue,
            strip_bidi=strip_bidi,
""",
        """            normalize_spaces=normalize_spaces,
            strip_emoji_glue=strip_emoji_glue,
            strip_bidi=strip_bidi,
""",
    )
    upstream = upstream.replace(
        """def clean_text(
    text: str,
    *,
    nfkc: bool = False,
    aggressive_homoglyphs: bool = False,
    normalize_spaces: bool = True,
    strip_emoji_glue: bool = False,
    strip_bidi: bool = False,
) -> tuple[str, dict]:
""",
        """def clean_text(
    text: str,
    *,
    nfkc: bool = False,
    normalize_spaces: bool = True,
    strip_emoji_glue: bool = False,
    strip_bidi: bool = False,
) -> tuple[str, dict]:
""",
    )

    short_pin = pin[:12]
    header = f'''"""Снять невидимые Unicode-метки (Layer A) с текстов сайта.

Vendored Layer A из https://github.com/guillaumemeyer/watermarks-remover
(`skills/clean-user-facing-text/scripts/text_unicode.py`), pin `{short_pin}`.

Политика:
- только Layer A (нет Layer B / paraphrase);
- кириллица не мапится на латиницу (aggressive confusables не переносятся);
- default clean: normalize_spaces=True, strip_bidi=False, strip_emoji_glue=False.

Применяется к HTML/копии на twitchbot.games (web_site + webapp/blog|guide|site).
"""

'''

    if upstream.startswith('"""'):
        end_doc = upstream.index('"""', 3) + 3
        body = upstream[end_doc:].lstrip("\n")
    else:
        body = upstream

    footer = '''

def strip_marks(text: str) -> str:
    """Layer A: убрать невидимые носители; экзотические пробелы → U+0020."""
    cleaned, _stats = clean_text(text)
    return cleaned


strip_ai_marks = strip_marks

TEXT_SUFFIXES = {
    ".txt",
    ".md",
    ".xml",
    ".json",
    ".csv",
    ".html",
    ".yml",
    ".yaml",
}


def is_text_artifact_path(path: Path) -> bool:
    return path.suffix.lower() in TEXT_SUFFIXES


def clean_file(path: Path, *, force: bool = False) -> bool:
    """Очистить текстовый файл на диске. True, если содержимое изменилось."""
    if not force and not is_text_artifact_path(path):
        return False
    original = path.read_text(encoding="utf-8")
    cleaned = strip_marks(original)
    if cleaned == original:
        return False
    path.write_bytes(cleaned.encode("utf-8"))
    return True


def _self_check() -> None:
    assert strip_marks("hello\\u200bworld") == "helloworld"
    assert strip_marks("a\\u00a0b") == "a b"
    rus = "Оповещения о стримах"
    assert strip_marks(rus) == rus
    assert strip_marks("Twitch X Telegram") == "Twitch X Telegram"
    heart = "❤\\ufe0f"
    assert strip_marks(heart) == heart
    # Upstream default: directional marks preserved
    assert strip_marks("шаг\\u200e один") == "шаг\\u200e один"
    assert strip_marks("a\\u2065b") == "ab"
    assert strip_marks("x\\uffa0y") == "xy"
    assert strip_marks("p\\ufdd0q") == "pq"
    assert strip_marks("") == ""


if __name__ == "__main__":
    _self_check()
    print("ok")
'''
    footer = footer.replace("\\\\u", "\\u")
    out = header + body + footer
    for needle in ("LATIN_CONFUSABLES", "treat_confusables", "inspect_text", "aggressive_homoglyphs"):
        if needle in out:
            raise SystemExit(f"transform leaked {needle!r}")
    if "def clean_text" not in out or "def strip_marks" not in out:
        raise SystemExit("transform missing clean_text/strip_marks")
    return out


def run_self_check(path: Path) -> None:
    proc = subprocess.run(
        [sys.executable, str(path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise SystemExit(f"self-check failed:\n{proc.stdout}\n{proc.stderr}")


def current_pin_from_target() -> str | None:
    if not TARGET.is_file():
        return None
    m = re.search(r"pin `([0-9a-f]+)`", TARGET.read_text(encoding="utf-8"))
    return m.group(1) if m else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Exit 1 if upstream newer than pin")
    mode.add_argument("--apply", action="store_true", help="Rewrite lib/strip_ai_marks.py + manifest pin")
    args = parser.parse_args()

    manifest = load_manifest()
    repo = manifest["repo"]
    source_path = manifest["source_path"]
    pinned = manifest["pin"]
    latest = latest_source_commit(repo, source_path)
    print(f"pinned  {pinned[:12]}")
    print(f"latest  {latest[:12]}")
    print(f"doc-pin {current_pin_from_target()}")

    def _same(a: str, b: str) -> bool:
        return a == b or a.startswith(b) or b.startswith(a)

    if args.check:
        if _same(pinned, latest):
            print("up to date")
            return 0
        print("OUTDATED: run python scripts/sync_watermarks_remover.py --apply")
        return 1

    source = fetch_source(repo, source_path, latest)
    lib_text = transform_upstream(source, latest)
    prev = TARGET.read_text(encoding="utf-8") if TARGET.is_file() else ""
    if prev.replace("\r\n", "\n") == lib_text.replace("\r\n", "\n") and pinned == latest:
        print(f"unchanged {TARGET.relative_to(ROOT)} pin={latest[:12]}")
    else:
        TARGET.parent.mkdir(parents=True, exist_ok=True)
        TARGET.write_text(lib_text, encoding="utf-8", newline="\n")
        run_self_check(TARGET)
        print(f"wrote {TARGET.relative_to(ROOT)} pin={latest[:12]}")
    if pinned != latest or manifest.get("pin") != latest:
        manifest["pin"] = latest
        save_manifest(manifest)
        print(f"updated {MANIFEST.relative_to(ROOT)}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
