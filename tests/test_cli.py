"""The command line builds and every team command parses (a syntax error in a CLI module must fail the suite)."""

from __future__ import annotations

import pytest

from mimions.__main__ import build_parser


@pytest.mark.parametrize(
    "argv",
    [
        ["init"],
        ["team"],
        ["team", "set", "--jira", "SHP"],
        ["project", "add", "shop", "--path", "."],
        ["project", "set", "shop", "--profile", "{}"],
        ["task", "Thử", "--owner", "Lan", "--project", "shop", "--template", "code"],
        ["stage", "AO-1", "steer", "ưu", "tiên", "VIP"],
        ["rules", "add", "Test Java", "--body", "JUnit 5", "--scope", "global"],
        ["resource", "add", "payments", "--kind", "http", "--config", "{}"],
        ["jira", "sync"],
        ["connections"],
        ["connections", "list"],
        ["connections", "test", "git-main"],
        ["connections", "add", "git-main", "--use", "bitbucket_server", "--config", "{}", "--scope", "office", "--write", "--secret-file", "t.json"],
        ["connections", "remove", "git-main"],
        ["doctor"],
        ["serve", "--no-browser"],
    ],
)
def test_commands_parse(argv: list[str]) -> None:
    args = build_parser().parse_args(argv)
    assert callable(args.fn)


def test_data_of_the_old_name_moves_to_the_new_home(tmp_path, monkeypatch) -> None:
    from pathlib import Path

    from mimions.config import default_home

    monkeypatch.delenv("MIMIONS_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    (tmp_path / ".actoroffice").mkdir()
    (tmp_path / ".actoroffice" / "config.yaml").write_text("language: Vietnamese\n", encoding="utf-8")
    assert default_home() == tmp_path / ".mimions"
    assert (tmp_path / ".mimions" / "config.yaml").exists() and not (tmp_path / ".actoroffice").exists()
    (tmp_path / ".actoroffice").mkdir()  # a later old folder is left alone: the new home exists
    assert default_home() == tmp_path / ".mimions" and (tmp_path / ".actoroffice").exists()
