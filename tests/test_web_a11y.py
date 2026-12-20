"""AO-72: the team page's scripts and colours — icon-only buttons are named, text reads at 4.5:1 on both themes, and
no emoji or character stands in for an icon (icons come from icons.js)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

TEAM = Path(__file__).resolve().parents[1] / "src" / "minions" / "web" / "static" / "team"
# Emoji and the symbol blocks (dingbats, geometric shapes, technical) that were used as icons: ⛔ ❌ ● ⏳ ✅ …
ICON_CHARACTER = re.compile("[\U0001f300-\U0001faff☀-➿⬀-⯿■-◿⌀-⏿]")
ICON_ONLY_BUTTON = re.compile(r"<button([^>]*)>\s*\$\{icon\([^)]*\)\}\s*</button>")
TEXT_COLOURS = ("text", "muted", "faint", "accent", "ok", "warn", "danger", "needs", "info")
BACKGROUNDS = ("bg", "bg-2", "panel", "panel-2")


def icon_characters(folder: Path) -> list[str]:
    """Every "file:line: characters" of a script in `folder` that holds an emoji or icon character."""
    found = []
    for script in sorted(folder.glob("*.js")):
        for number, text in enumerate(script.read_text(encoding="utf-8").splitlines(), 1):
            if hits := ICON_CHARACTER.findall(text):
                found.append(f"{script.name}:{number}: {''.join(hits)}")
    return found


def _tokens(block: str) -> dict[str, str]:
    return dict(re.findall(r"--([a-z0-9-]+):\s*(#[0-9a-fA-F]{6})", block))


def _themes() -> dict[str, dict[str, str]]:
    css = (TEAM / "team.css").read_text(encoding="utf-8")
    dark = css[css.index(":root {") : css.index("}", css.index(":root {"))]
    light_start = css.index("@media (prefers-color-scheme: light)")
    light = css[light_start : css.index("}", css.index(":root {", light_start))]
    return {"dark": _tokens(dark), "light": {**_tokens(dark), **_tokens(light)}}


def _luminance(colour: str) -> float:
    channels = [int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast(foreground: str, background: str) -> float:
    light, dark = sorted((_luminance(foreground), _luminance(background)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


def test_ac15_team_scripts_hold_no_emoji_or_icon_character() -> None:
    assert icon_characters(TEAM) == []


def test_ac15_the_scan_names_the_file_and_line_of_an_icon_character(tmp_path) -> None:
    (tmp_path / "cards.js").write_text('const a = 1;\nconst who = `<div class="who">⛔ CI đỏ</div>`;\n', encoding="utf-8")

    assert icon_characters(tmp_path) == ["cards.js:2: ⛔"]


def test_ac13_every_icon_only_button_has_an_aria_label() -> None:
    unnamed = [
        f"{script.name}: {match.group(0)[:80]}"
        for script in sorted(TEAM.glob("*.js"))
        for match in ICON_ONLY_BUTTON.finditer(script.read_text(encoding="utf-8"))
        if "aria-label=" not in match.group(1)
    ]

    assert unnamed == []


@pytest.mark.parametrize("theme", ["dark", "light"])
@pytest.mark.parametrize("colour", TEXT_COLOURS)
def test_ac13_text_colour_reads_at_4_5_to_1_on_every_background(theme: str, colour: str) -> None:
    tokens = _themes()[theme]

    worst = min(round(contrast(tokens[colour], tokens[background]), 2) for background in BACKGROUNDS)

    assert worst >= 4.5
