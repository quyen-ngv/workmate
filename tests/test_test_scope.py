"""The office's test checks run the tests a change needs by default; the whole suite when that is not safe or is asked for."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from minions.services import test_scope
from minions.services.checks import command_list

from .test_web import HEADERS, client, login  # noqa: F401  (fixture re-export)

FULL = [["uv", "run", "python", "-m", "pytest", "-q"]]
ON = SimpleNamespace(test_scope="changed")


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path) -> Path:
    files = {
        "src/app/billing.py": "def total(): return 1\n",
        "src/app/mailer.py": "def send(): return 1\n",
        "src/app/static/page.js": "let x = 1\n",
        "tests/test_billing.py": "from app import billing\n",
        "tests/test_mailer.py": "from app.mailer import send\n",
        "tests/test_page.py": "PAGE = 'static/page.js'\n",
        "tests/test_other.py": "def test_x(): pass\n",
        "tests/helpers.py": "def make(): return 1\n",
    }
    for name, body in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(body, encoding="utf-8")
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "base")
    git(tmp_path, "checkout", "-q", "-b", "t/work")
    return tmp_path


def change(repo: Path, name: str, body: str = "# changed\n", commit: bool = True) -> None:
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    with (repo / name).open("a", encoding="utf-8") as f:
        f.write(body)
    if commit:
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", f"change {name}")


async def plan(repo: Path, profile: dict | None = None, settings=ON, full=FULL) -> test_scope.Plan:
    return await test_scope.plan(settings, repo, "main", profile or {}, full, command_list)


async def test_a_code_change_runs_the_tests_that_name_it(repo) -> None:
    change(repo, "src/app/billing.py")

    p = await plan(repo)

    assert p.scope == "changed" and p.tests == ["tests/test_billing.py"]
    assert p.commands == [[*FULL[0], "tests/test_billing.py"]]
    assert "1 file test" in p.note and p.data == {"scope": "changed", "scope_note": p.note, "tests": 1}


async def test_changed_tests_new_tests_and_uncommitted_work_all_count(repo) -> None:
    change(repo, "tests/test_other.py")
    change(repo, "src/app/static/page.js")  # named by its file name in a test
    change(repo, "tests/test_new.py", "def test_new(): pass\n", commit=False)  # not committed, not even tracked

    p = await plan(repo)

    assert p.tests == ["tests/test_new.py", "tests/test_other.py", "tests/test_page.py"]


async def test_a_test_helper_is_code_not_a_test_to_run(repo) -> None:
    (repo / "tests/test_mailer.py").write_text("from .helpers import make\n", encoding="utf-8")
    git(repo, "commit", "-qam", "use helper")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "t/work")
    git(repo, "checkout", "-q", "t/work")
    change(repo, "tests/helpers.py")

    p = await plan(repo)

    assert p.tests == ["tests/test_mailer.py"], "helpers.py itself holds no tests"


@pytest.mark.parametrize("name", ["conftest.py", "tests/conftest.py", "pyproject.toml", "package.json", "requirements-dev.txt"])
async def test_a_file_every_test_depends_on_runs_the_whole_suite(repo, name) -> None:
    change(repo, "src/app/billing.py")
    change(repo, name)

    p = await plan(repo)

    assert p.scope == "all" and p.commands == FULL and name.rsplit("/", 1)[-1] in p.note


async def test_no_related_test_or_no_change_runs_the_whole_suite(repo) -> None:
    assert (await plan(repo)).scope == "all", "nothing changed yet"
    change(repo, "docs/notes.md")

    p = await plan(repo)

    assert p.scope == "all" and "không tìm thấy" in p.note


async def test_the_setting_and_the_project_can_ask_for_the_whole_suite(repo) -> None:
    change(repo, "src/app/billing.py")

    assert (await plan(repo, settings=SimpleNamespace(test_scope="all"))).commands == FULL
    assert (await plan(repo, profile={"test_scope": "all"})).scope == "all", "the project's own choice wins"
    assert (await plan(repo, profile={"test_scope": "changed"}, settings=SimpleNamespace(test_scope="all"))).scope == "changed"


async def test_a_runner_that_takes_no_files_needs_test_changed(repo) -> None:
    change(repo, "src/app/billing.py")
    maven = [["mvn", "-q", "test"]]

    p = await plan(repo, full=maven)
    assert p.scope == "all" and p.commands == maven and "test_changed" in p.note

    p = await plan(repo, profile={"test_changed": ["mvn", "-q", "test", "-Dfiles", "{tests}"]}, full=maven)
    assert p.commands == [["mvn", "-q", "test", "-Dfiles", "tests/test_billing.py"]]



async def test_only_the_runner_among_several_commands_takes_the_files(repo) -> None:
    change(repo, "src/app/billing.py")
    two = [["uv", "run", "ruff", "check", "src", "tests"], ["uv", "run", "python", "-m", "pytest", "-q"]]

    p = await plan(repo, full=two)

    assert p.scope == "changed" and p.commands == [two[0], [*two[1], "tests/test_billing.py"]], "the linter runs as it is"


async def test_outside_git_the_whole_suite_runs(tmp_path) -> None:
    assert (await plan(tmp_path)).scope == "all"


def test_names_a_test_would_use_for_a_file() -> None:
    assert test_scope.names_of("src/minions/engine/overlap.py") == ["overlap.py", "overlap"]
    assert test_scope.names_of("src/pkg/billing/__init__.py") == ["__init__.py", "billing"]
    assert test_scope.names_of("src/app.py") == ["app.py"], "too common a word to search by"
    assert test_scope.runnable("tests/test_x.py") and test_scope.runnable("web/Page.test.tsx") and test_scope.runnable("src/FooTest.java")
    assert not test_scope.runnable("tests/helpers.py")


def test_the_switch_in_settings_is_saved(client, tmp_path) -> None:  # noqa: F811
    login(client)
    assert client.get("/api/setup").json()["tests"]["scope"] == "changed", "the default"

    saved = client.post("/api/setup/tests", json={"scope": "all"}, headers=HEADERS).json()
    assert (saved["ok"], saved["scope"]) == (True, "all")

    assert client.get("/api/setup").json()["tests"]["scope"] == "all"
    assert yaml.safe_load((tmp_path / "home" / "config.yaml").read_text(encoding="utf-8"))["test_scope"] == "all"
    assert client.post("/api/setup/tests", json={"scope": "some"}, headers=HEADERS).status_code == 422


def test_the_settings_page_has_the_switch() -> None:
    js = (Path(test_scope.__file__).parents[1] / "web" / "static" / "team" / "team.js").read_text(encoding="utf-8")
    assert "data-test-scope" in js and '"/api/setup/tests"' in js


async def test_a_file_most_tests_name_runs_the_whole_suite(repo) -> None:
    for n in range(8):
        (repo / f"tests/test_m{n}.py").write_text("from app import billing\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "many tests on billing")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "t/work")
    git(repo, "checkout", "-q", "t/work")
    change(repo, "src/app/billing.py")

    p = await plan(repo)

    assert p.scope == "all" and "src/app/billing.py" in p.note, "9 of 13 test files name it"
    change(repo, "src/app/mailer.py")
    assert (await plan(repo)).scope == "all", "one central file is enough, whatever else changed"


def test_an_entry_point_is_not_its_package() -> None:
    assert test_scope.names_of("src/minions/__main__.py") == ["__main__.py", "__main__"]


async def test_test_commands_of_two_tickets_never_run_together(tmp_path) -> None:
    import asyncio
    import sys

    from minions.services.checks import CheckRunner

    runner = CheckRunner(office=None)  # type: ignore[arg-type]
    log = tmp_path / "log.txt"
    script = "import sys,time; f=open(sys.argv[1],'a'); f.write('start\\n'); f.flush(); time.sleep(0.6); f.write('end\\n'); f.close()"
    argv = [sys.executable, "-c", script, str(log)]

    results = await asyncio.gather(*(runner.run_tests(argv, tmp_path, timeout=30, env=None) for _ in range(2)))

    assert [code for code, _, _ in results] == [0, 0]
    assert log.read_text(encoding="utf-8").split() == ["start", "end", "start", "end"], "the second waits for the first"


class _Settings:
    test_scope = "changed"
    checks_off = ["flaky_rerun"]


class _Ticket:
    def __init__(self, **options: object) -> None:
        self.checks_json = json.dumps(options) if options else None


def test_a_ticket_follows_the_office_settings_until_it_chooses_for_itself() -> None:
    from minions.services.test_scope import check_off, scope_of

    settings = _Settings()

    assert scope_of(settings, {}, _Ticket()) == "changed"
    assert scope_of(settings, {}, _Ticket(test_scope="all")) == "all"
    assert scope_of(settings, {"test_scope": "all"}, _Ticket(test_scope="changed")) == "changed", "the ticket wins over the project"
    assert check_off(settings, _Ticket(), "flaky_rerun"), "off in the settings"
    assert check_off(settings, _Ticket(flaky_rerun=True), "flaky_rerun") is None
    assert check_off(settings, _Ticket(), "tests_catch_change") is None
    assert check_off(settings, _Ticket(tests_catch_change=False), "tests_catch_change")
    assert check_off(settings, _Ticket(tests_catch_change=False), "repo:test") is None, "only the optional checks"


def test_a_tickets_options_keep_only_what_it_may_choose() -> None:
    from minions.services.test_scope import clean_options

    given = {"test_scope": "some", "flaky_rerun": True, "tests_catch_change": None, "repo:test": False}

    assert clean_options(given) == {"flaky_rerun": True, "repo:test": False}


def make_billing_central(repo: Path) -> None:
    """On main: 8 more test files name billing.py (9 of 13), and test_mailer.py is a test pytest can run."""
    for n in range(8):
        (repo / f"tests/test_m{n}.py").write_text("from app import billing\n", encoding="utf-8")
    (repo / "tests/test_mailer.py").write_text("MODULE = 'app.mailer'\n\n\ndef test_send():\n    assert MODULE\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "many tests on billing")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "t/work")
    git(repo, "checkout", "-q", "t/work")


def test_ac1_select_skipping_the_central_file_keeps_the_tests_of_the_others(repo) -> None:
    make_billing_central(repo)
    tracked = [str(p.relative_to(repo).as_posix()) for p in (repo / "tests").glob("*.py")]

    chosen = test_scope.select(repo, ["src/app/billing.py", "src/app/mailer.py"], tracked, skip_central=True)

    assert chosen == (["tests/test_mailer.py"], "src/app/billing.py")


async def test_ac1_the_check_still_runs_the_whole_suite_for_a_central_file(repo) -> None:
    make_billing_central(repo)
    change(repo, "src/app/billing.py")
    change(repo, "src/app/mailer.py")

    p = await plan(repo)

    assert p.scope == "all"
    assert p.note == "toàn bộ test (hơn nửa số file test nhắc tới src/app/billing.py)"


async def test_ac1_skipping_with_only_the_central_file_changed_runs_the_whole_suite(repo) -> None:
    make_billing_central(repo)
    change(repo, "src/app/billing.py")

    p = test_scope._plan(repo, "main", {}, FULL, command_list, "changed", True)

    assert p.scope == "all"
    assert p.note == "toàn bộ test (hơn nửa số file test nhắc tới src/app/billing.py)"


def tool_ctx(repo: Path, full: list[str]) -> object:
    from minions.tools.registry import ToolCtx

    ticket = SimpleNamespace(id=1, key="AO-1", project_id=7)
    project = SimpleNamespace(profile={"test": full}, main_branch="main")

    async def get_ticket(_ticket_id: int) -> SimpleNamespace:
        return ticket

    async def get_project(_project_id: int) -> SimpleNamespace:
        return project

    office = SimpleNamespace(tickets=SimpleNamespace(get=get_ticket), projects=SimpleNamespace(get=get_project))
    return ToolCtx(office, None, None, "run_1", ticket_id=1, workspace=repo)  # type: ignore[arg-type]


async def test_ac2_test_related_with_only_a_central_file_changed_runs_nothing_and_warns_of_the_limit(repo) -> None:
    from minions.tools.stage_tools import test_related

    make_billing_central(repo)
    change(repo, "src/app/billing.py")

    out = await test_related({}, tool_ctx(repo, ["no-such-runner", "pytest"]))

    assert out.startswith("No related test file found (toàn bộ test (hơn nửa số file test nhắc tới src/app/billing.py)).")
    assert "longer than the 900s command limit: run the one test file that covers your change yourself" in out


async def test_ac3_test_related_runs_the_tests_of_the_other_changed_files(repo) -> None:
    import sys

    from minions.tools.stage_tools import test_related

    make_billing_central(repo)
    change(repo, "src/app/billing.py")
    change(repo, "src/app/mailer.py")

    out = await test_related({}, tool_ctx(repo, [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]))

    assert out.splitlines()[0] == (
        "Scope: 1 file test liên quan tới 2 file đã đổi; bỏ qua src/app/billing.py (hơn nửa số file test nhắc tới), "
        "toàn bộ test chạy ở check repo:test khi stage_complete"
    )
    assert "-p no:cacheprovider tests/test_mailer.py → exit 0" in out
