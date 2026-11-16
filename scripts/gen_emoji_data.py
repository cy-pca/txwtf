#!/usr/bin/env python3
"""Regenerate the bundled standard-emoji dataset.

Downloads the canonical iamcal/emoji-data ``emoji.json`` (the same dataset
Slack uses for its standard shortcodes) and writes a compact
``{short_name: unicode_char}`` mapping to ``txwtf/core/data/slack_emoji.json``.

Usage:
    python scripts/gen_emoji_data.py
"""

from __future__ import annotations

import json
import os
import urllib.request

SOURCE_URL = "https://raw.githubusercontent.com/iamcal/emoji-data/master/emoji.json"
OUTPUT_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "txwtf",
    "core",
    "data",
    "slack_emoji.json",
)


def unified_to_char(unified: str) -> str:
    """Convert a hyphen-joined ``unified`` codepoint string to a glyph."""
    return "".join(chr(int(cp, 16)) for cp in unified.split("-"))


def main() -> None:
    with urllib.request.urlopen(SOURCE_URL) as resp:  # noqa: S310 (trusted URL)
        data = json.load(resp)

    mapping: dict[str, str] = {}
    for entry in data:
        unified = entry.get("unified")
        if not unified:
            continue
        try:
            char = unified_to_char(unified)
        except (ValueError, OverflowError):
            continue
        for short_name in entry.get("short_names", []):
            if short_name and short_name not in mapping:
                mapping[short_name] = char

    mapping = dict(sorted(mapping.items()))
    os.makedirs(os.path.dirname(OUTPUT_PATH), exist_ok=True)
    with open(OUTPUT_PATH, "w", encoding="utf-8") as fh:
        json.dump(mapping, fh, ensure_ascii=False, separators=(",", ":"))
        fh.write("\n")
    print(f"Wrote {len(mapping)} emojis to {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
