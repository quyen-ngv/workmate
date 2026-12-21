"""Toolchain packs: a language's tools described as data (domain/toolchains.py), used by test_scope and the checks."""

from __future__ import annotations

from pathlib import Path

import pytest

from minions.domain import toolchains
from minions.services import test_scope
from minions.services.checks import command_list


@pytest.fixture(autouse=True)
def _builtin_only():
    toolchains.configure(None)
    yield
    toolchains.configure(None)


def test_the_office_ships_packs_for_the_common_languages() -> None:
    assert {p.id for p in toolchains.packs()} >= {"python", "node", "go", "rust", "java-maven", "java-gradle", "dotnet"}


@pytest.mark.parametrize(
    ("marker", "pack", "test"),
    [("go.mod", "go", ["go", "test", "./..."]), ("Cargo.toml", "rust", ["cargo", "test"]), ("pom.xml", "java-maven", ["mvn", "-q", "test"]),
     ("pyproject.toml", "python", ["uv", "run", "pytest", "-q"]), ("App.csproj", "dotnet", ["dotnet", "test"])],
)  # fmt: skip
def test_a_repo_is_recognised_by_its_marker_file_and_gets_commands(tmp_path: Path, marker: str, pack: str, test: list[str]) -> None:
    (tmp_path / marker).write_text("", encoding="utf-8")
    got = toolchains.suggest(tmp_path)
    assert (got["toolchains"][0]["id"], got["commands"]["test"]) == (pack, [test])


def test_a_folder_of_no_known_language_gets_no_proposal(tmp_path: Path) -> None:
    assert toolchains.suggest(tmp_path) == {"toolchains": [], "commands": {}}


def test_pytest_red_lines_are_read_as_before() -> None:
    out = "FAILED tests/a.py::test_x[a b] - AssertionError\nERROR tests/b.py - ImportError\nFAILED tests/a.py::test_x[a b] - again"
    assert test_scope.failed_tests(out) == ["tests/a.py::test_x[a b]"]
    assert test_scope.failed_tests(out, ["uv", "run", "pytest", "-q"]) == ["tests/a.py::test_x[a b]"]


def test_jest_red_files_are_read_from_its_log() -> None:
    assert test_scope.failed_tests(" FAIL  src/a.test.ts\n PASS  src/b.test.ts", ["npx", "jest"]) == ["src/a.test.ts"]


def test_a_runner_that_takes_no_files_gives_no_ids_to_run_again() -> None:
    assert test_scope.failed_tests("--- FAIL: TestX (0.00s)", ["go", "test", "./..."]) == []


def test_the_red_exit_code_comes_from_the_pack() -> None:
    assert toolchains.ran_tests(["cargo", "test"], 101) and not toolchains.ran_tests(["cargo", "test"], 2)
    assert toolchains.ran_tests(["pytest"], 1) and not toolchains.ran_tests(["pytest"], 5)


def test_every_packs_build_files_reach_the_whole_suite() -> None:
    assert test_scope.needs_whole_suite(["crates/x/Cargo.toml"]) == "Cargo.toml"
    assert test_scope.needs_whole_suite(["tests/conftest.py"]) == "conftest.py"
    assert test_scope.needs_whole_suite(["src/lib.rs"]) is None


def test_a_pack_glob_with_a_folder_marks_test_files_by_path() -> None:
    assert test_scope.runnable("tests/api.rs") and not test_scope.runnable("src/api.rs")


def test_a_maven_command_gets_the_test_class_names() -> None:
    profile = {"test": ["mvn", "-q", "test"], "test_changed": ["mvn", "-q", "test", "-Dtest={test_names}"]}
    tests = ["src/test/java/a/FooTest.java", "src/test/java/b/BarTest.java"]
    assert test_scope.commands_for(profile, command_list(profile, "test"), tests, command_list) == [["mvn", "-q", "test", "-Dtest=FooTest,BarTest"]]


def test_a_pack_in_the_data_folder_adds_or_replaces_a_language(tmp_path: Path) -> None:
    (tmp_path / "toolchains").mkdir()
    (tmp_path / "toolchains" / "zig.yaml").write_text(
        "id: zig\nname: Zig\ndetect: [build.zig]\nsuggest: {test: [[zig, build, test]]}\nrunners: [{match: [zig build test], red_exit: [1]}]\n", encoding="utf-8"
    )
    (tmp_path / "toolchains" / "go.yaml").write_text("id: go\nname: Go (ours)\ndetect: [go.mod]\nsuggest: {test: [[make, test]]}\n", encoding="utf-8")
    (tmp_path / "toolchains" / "broken.yaml").write_text("id: [", encoding="utf-8")
    toolchains.configure(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "build.zig").write_text("", encoding="utf-8")
    (repo / "go.mod").write_text("", encoding="utf-8")
    got = toolchains.suggest(repo)
    assert [t["id"] for t in got["toolchains"]] == ["go", "zig"]
    assert got["commands"]["test"] == [["make", "test"]]
