"""The eval suite (AO-32): replay closed tickets in a temporary office and grade the result deterministically.

Each case runs in its own office (its own data folder, no Telegram, a scheduler of one run) on a clone of the repo
that stops at the commit before the fix. The runner plays the people: it answers questions with the AI's
recommended option and approves the gates, until the card of the `eval` gate opens after the build stage (stage pr
never runs). Then the hidden tests of the fix commit are put in the worktree and run, and the files that must change
are compared with the base. A case over its cost or time cap is stopped and does not pass; the next one runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import stat
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mimions.app import Office
from mimions.config import Settings
from mimions.domain.errors import OfficeError
from mimions.domain.evalcase import EvalCase, EvalResult, VerifyReport, load_cases
from mimions.domain.stage import StageTemplate, default_templates
from mimions.domain.team import TeamSettings
from mimions.domain.work import Interaction, InteractionKind, ProjectAccess, TicketStatus
from mimions.engine.workspace import without_office_venv
from mimions.runtimes.base import AgentRuntime
from mimions.services.checks import run_argv

log = logging.getLogger(__name__)

EVAL_GATE = "eval"  # the gate after build where the runner grades the case
PERSON = "eval"  # the name the runner answers cards with
NO_COLLEAGUE = "Không có đồng nghiệp nào trong eval: tự quyết theo đề xuất của bạn."
GIT_TIMEOUT_S = 600
STOP_WAIT_S = 60  # how long a stopped ticket's run may take to end before the worktree is graded
CLOSED = (TicketStatus.DONE, TicketStatus.CANCELLED)
REFUSED_KINDS = (InteractionKind.ENV_ACCESS, InteractionKind.WAIVE_CHECK, InteractionKind.APPROVE_ACCESS)


class EvalError(OfficeError):
    """A git or file step of a case failed: the case does not pass, the next one runs."""


@dataclass(frozen=True)
class EvalConfig:
    model: str = "sonnet"
    cost_cap_usd: float = 3.0
    time_cap_s: float = 1800.0
    poll_s: float = 2.0  # how often the runner looks at the ticket
    template: StageTemplate | None = None  # the workflow cases run; None = the office's "code"
    tmp_root: Path | None = None  # where the temporary folders go; None = the system's temp folder


def eval_template(base: StageTemplate) -> StageTemplate:
    """`base` up to its build stage, which gets the `eval` gate: the ticket stops there instead of going to pr."""
    stages = []
    for stage in base.stages:
        if stage.id == "build":
            stages.append(stage.model_copy(update={"gate": EVAL_GATE}))
            break
        stages.append(stage)
    return StageTemplate(name=base.name, stages=stages)


class EvalRunner:
    def __init__(self, config: EvalConfig, runtime: AgentRuntime | None = None) -> None:
        """`runtime`: the AI the temporary offices run on; None = the real one (Claude / Kiro)."""
        self.config = config
        self.runtime = runtime
        self.template = eval_template(config.template or default_templates()["code"])

    async def run_files(self, paths: list[Path]) -> list[EvalResult]:
        """Run every case, one after the other. Every file is read first: a bad one stops the run before any model call."""
        cases = load_cases(paths)
        results = []
        with self._scratch() as root:
            for case in cases:
                log.info("eval %s: start", case.id)
                result = await self.run_case(case, root / case.id)
                log.info("eval %s: %s %s", case.id, "passed" if result.passed else "failed", result.reason)
                results.append(result)
        return results

    async def verify_files(self, paths: list[Path]) -> list[VerifyReport]:
        """Check the cases themselves, without the AI: their hidden tests fail at the base commit and pass at the fix."""
        cases = load_cases(paths)
        with self._scratch() as root:
            return [await self.verify_case(case, root / case.id) for case in cases]

    @contextlib.contextmanager
    def _scratch(self) -> Iterator[Path]:
        """A temporary folder for this call, removed with everything in it at the end."""
        if self.config.tmp_root is not None:
            self.config.tmp_root.mkdir(parents=True, exist_ok=True)
        root = Path(tempfile.mkdtemp(prefix="mimions-eval-", dir=self.config.tmp_root))
        try:
            yield root
        finally:
            remove_tree(root)

    # ---- one case ----------------------------------------------------------------------------------------

    async def run_case(self, case: EvalCase, folder: Path) -> EvalResult:
        started = time.monotonic()
        try:
            repo = await clean_clone(source_of(case), case.base_commit, folder / "repo")
        except EvalError as exc:
            return EvalResult(case=case.id, passed=False, cost_usd=0, seconds=time.monotonic() - started, check_rounds=0, reason=str(exc))
        office = Office(self._settings(folder / "office"), runtime=self.runtime)
        await office.start()
        try:
            ticket_id = await self._start_ticket(office, case, repo)
            outcome = await self._drive(office, ticket_id, started)
            seconds = time.monotonic() - started
            # the AI may still be ending its turn after stage_complete: nothing writes to the worktree while it is graded
            await office.stages.stop(ticket_id, by=PERSON, reason="eval xong")
            with contextlib.suppress(TimeoutError):
                await office.scheduler.wait_idle(timeout=STOP_WAIT_S)
            ticket = await office.tickets.get(ticket_id)
            if outcome.get("gate") == EVAL_GATE:
                try:
                    outcome["reason"] = await grade(case, office.settings.workspaces_dir / ticket.key, folder / "answer")
                except EvalError as exc:
                    outcome["reason"] = f"không chấm được: {exc}"
            cost = (await office.budget.state(ticket))["spent_usd"]
            rounds = await check_rounds(office, ticket_id)
        finally:
            await office.close()
        return EvalResult(
            case=case.id,
            passed=outcome.get("gate") == EVAL_GATE and not outcome["reason"],
            cost_usd=cost,
            seconds=seconds,
            check_rounds=rounds,
            reason=outcome.get("reason", ""),
            stage=ticket.stage,
            gate=outcome.get("gate"),
        )

    def _settings(self, data_dir: Path) -> Settings:
        return Settings(
            data_dir=data_dir,
            default_model=self.config.model,
            cost_cap_ticket_usd=self.config.cost_cap_usd,  # the office itself starts no run past the cap
            max_concurrent_runs=1,
            approval_wait_s=5,
            jira_poll_s=0,
            doc_sweep_s=0,
            index_sweep_s=0,
        )

    async def _start_ticket(self, office: Office, case: EvalCase, repo: Path) -> int:
        team = await office.teams.create_team("Eval", settings=TeamSettings(stage_templates={self.template.name: self.template}))
        project = await office.projects.create(case.id, path=str(repo), access=ProjectAccess.WORKTREE)
        await office.projects.configure(project.id, team_id=team.id, profile=case.profile or None)
        await office.rules.import_conventions(project, by=PERSON)
        ticket = await office.tickets.create(case.title, description=case.description, project_id=project.id)
        await office.stages.start(ticket.id, template=self.template.name, by=PERSON, team_id=team.id)
        return ticket.id

    async def _drive(self, office: Office, ticket_id: int, started: float) -> dict[str, Any]:
        """Play the people until the eval gate opens, a cap is reached or the ticket cannot go on."""
        cost_cap, time_cap = self.config.cost_cap_usd, self.config.time_cap_s
        retried = False
        while True:
            ticket = await office.tickets.get(ticket_id)
            spent = (await office.budget.state(ticket))["spent_usd"]
            if spent >= cost_cap:
                return {"reason": f"vượt trần: chi phí {spent:.2f}/{cost_cap:.2f} USD"}
            if time.monotonic() - started >= time_cap:
                return {"reason": f"vượt trần: thời gian {time_cap:.0f} giây"}
            if ticket.status in CLOSED:
                return {"reason": f"ticket {ticket.status.value} trước gate {EVAL_GATE}"}
            ended = await self._answer_cards(office, ticket_id)
            if ended is not None:
                return ended
            if (await office.stages.status(ticket))["status"] == "failed":
                if retried:
                    return {"reason": f"run lỗi ở giai đoạn {ticket.stage}"}
                retried = True
                await office.stages.retry(ticket_id, by=PERSON)
            office.scheduler.kick()
            await asyncio.sleep(self.config.poll_s)

    async def _answer_cards(self, office: Office, ticket_id: int) -> dict[str, Any] | None:
        """Answer what waits for a person; the outcome of the case when a card ends it (the eval gate is open, or the AI
        failed the checks as many rounds as allowed: no run would start again), else None."""
        for item in await office.interactions.pending(ticket_id=ticket_id):
            if item.kind == InteractionKind.APPROVE_STAGE and item.payload.get("gate") == EVAL_GATE:
                return {"gate": EVAL_GATE}
            if item.kind == InteractionKind.ROUND_LIMIT:
                return {"reason": f"hết vòng check ở giai đoạn {item.payload.get('stage')} ({item.payload.get('limit')} vòng)"}
            response = people_answer(item)
            if response is None:
                continue
            try:
                await office.answer(item.id, response, by=PERSON)
            except OfficeError as exc:  # the card went stale meanwhile (the ticket moved on): the next look sees the new one
                log.info("eval: card %s not answered: %s", item.id, exc)
        return None

    # ---- checking the cases themselves --------------------------------------------------------------------

    async def verify_case(self, case: EvalCase, folder: Path) -> VerifyReport:
        """The hidden tests fail at the base commit and pass at the fix; the fix changes every file of must_change."""
        try:
            repo = folder / "repo"
            await git(folder.parent, "clone", "--quiet", "--no-hardlinks", source_of(case), str(repo))
            changed = await git_lines(repo, "diff", "--name-only", case.base_commit, case.fix_commit)
            untouched = [path for path in case.must_change if path not in changed]
            if untouched:
                return VerifyReport(case=case.id, ok=False, reason=f"commit sửa không đổi file phải đổi: {', '.join(untouched)}")
            await git(repo, "checkout", "--quiet", "--detach", case.base_commit)
            await put_hidden_tests(case, repo, repo)
            if not await failing_tests(case, repo):
                return VerifyReport(case=case.id, ok=False, reason=f"test ẩn đã qua ở commit gốc: {', '.join(case.tests)}")
            await git(repo, "clean", "-fdq")
            await git(repo, "checkout", "--quiet", "--force", "--detach", case.fix_commit)
            failing = await failing_tests(case, repo)
            if failing:
                return VerifyReport(case=case.id, ok=False, reason=f"test ẩn fail ở commit sửa: {', '.join(failing)}")
        except EvalError as exc:
            return VerifyReport(case=case.id, ok=False, reason=str(exc))
        return VerifyReport(case=case.id, ok=True)


def people_answer(item: Interaction) -> dict[str, Any] | None:
    """What a person in the eval says to a card: yes to questions (the recommended option), gates and tool calls; no to
    access and waivers, which a real team decides; None for what needs no answer from the eval."""
    payload = item.payload
    if item.kind == InteractionKind.QUESTION:
        options = payload.get("options") or []
        return {"answer": payload.get("recommended") or (options[0] if options else "Làm theo đề xuất của bạn.")}
    if item.kind == InteractionKind.ASK_COLLEAGUE:  # the temporary office has no colleague who would answer
        return {"answer": NO_COLLEAGUE, "answered_by": PERSON}
    if item.kind in (InteractionKind.APPROVE_STAGE, InteractionKind.APPROVE_TOOL):
        return {"approved": True}
    if item.kind in REFUSED_KINDS:
        return {"approved": False, "note": "eval: không cấp"}
    return None


async def grade(case: EvalCase, workspace: Path, answer: Path) -> str:
    """Why the case fails ("" when it passes): hidden tests that fail, files of must_change left as at the base."""
    changed = set(await git_lines(workspace, "diff", "--name-only", case.base_commit))
    changed |= set(await git_lines(workspace, "ls-files", "--others", "--exclude-standard"))
    untouched = [path for path in case.must_change if path not in changed]
    await git(answer.parent, "clone", "--quiet", "--no-hardlinks", "--no-checkout", source_of(case), str(answer))
    await put_hidden_tests(case, answer, workspace)
    failing = await failing_tests(case, workspace)
    reasons = []
    if failing:
        reasons.append(f"test fail: {', '.join(failing)}")
    if untouched:
        reasons.append(f"file chưa đổi: {', '.join(untouched)}")
    return "; ".join(reasons)


async def check_rounds(office: Office, ticket_id: int) -> int:
    """stage_complete calls of the ticket where a check failed, plus one."""
    row = await office.db.fetchone(
        "SELECT COUNT(*) AS n FROM run_events e JOIN runs r ON r.id = e.run_id WHERE r.ticket_id = ? AND e.kind = 'stage_complete' "
        "AND json_array_length(json_extract(e.payload_json, '$.failed')) > 0",
        (ticket_id,),
    )
    return int(row["n"] if row else 0) + 1


def source_of(case: EvalCase) -> str:
    """The repo of a case: its `repo` field, or the git repo that holds the case file."""
    if case.repo:
        return case.repo
    if case.source_file is None:
        raise EvalError(f"{case.id}: không biết repo của ca")
    folder = case.source_file.resolve().parent
    while not (folder / ".git").exists():
        if folder.parent == folder:
            raise EvalError(f"{case.source_file}: file ca không nằm trong repo git nào, cần trường repo")
        folder = folder.parent
    return str(folder)


async def clean_clone(source: str, base_commit: str, target: Path) -> Path:
    """A clone that holds only the history up to `base_commit`, on branch main, without a remote: the AI cannot reach
    the fix or push anywhere."""
    target.parent.mkdir(parents=True, exist_ok=True)
    await git(target.parent, "clone", "--quiet", "--no-hardlinks", "--no-checkout", source, str(target))
    await git(target, "checkout", "--quiet", "-B", "main", base_commit)
    await git(target, "remote", "remove", "origin")
    for ref in await git_lines(target, "for-each-ref", "--format=%(refname)"):
        if ref != "refs/heads/main":
            await git(target, "update-ref", "-d", ref)
    await git(target, "reflog", "expire", "--expire=now", "--all")
    await git(target, "gc", "--quiet", "--prune=now")
    return target


async def put_hidden_tests(case: EvalCase, answer: Path, workspace: Path) -> None:
    """Write into `workspace` the files under hidden_paths as the fix commit has them (read from the clone `answer`)."""
    changed = await git_lines(answer, "diff", "--name-only", "--diff-filter=d", case.base_commit, case.fix_commit)
    for path in changed:
        if not any(path.startswith(prefix) for prefix in case.hidden_paths):
            continue
        target = workspace / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(await git_blob(answer, f"{case.fix_commit}:{path}"))


async def failing_tests(case: EvalCase, workspace: Path) -> list[str]:
    """The hidden tests that fail in `workspace`. One run for all of them (a test command starts in seconds); each one
    alone only when that run fails, to name the failing ones. Tests that pass alone but not together all count as failing."""
    if await run_tests(case, workspace, case.tests):
        return []
    failing = [test for test in case.tests if not await run_tests(case, workspace, [test])]
    return failing or list(case.tests)


async def run_tests(case: EvalCase, workspace: Path, tests: list[str]) -> bool:
    env = {**os.environ, **without_office_venv()}  # the worktree's own interpreter, not the office's
    code, out, _ = await run_argv([*case.test_command, *tests], workspace, timeout=case.test_timeout_s, env=env)
    if code != 0:
        log.debug("eval %s: %s exit %s\n%s", case.id, " ".join(tests), code, out[-2000:])
    return code == 0


async def git(cwd: Path, *args: str) -> str:
    code, out, _ = await run_argv(["git", "-c", "core.quotepath=off", *args], cwd, timeout=GIT_TIMEOUT_S)
    if code != 0:
        raise EvalError(f"git {' '.join(args[:2])} lỗi: {out.strip()[-300:]}")
    return out


async def git_lines(cwd: Path, *args: str) -> list[str]:
    return [line.strip() for line in (await git(cwd, *args)).splitlines() if line.strip()]


async def git_blob(cwd: Path, spec: str) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        "git", "-C", str(cwd), "show", spec, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise EvalError(f"git show {spec} lỗi: {err.decode('utf-8', 'replace').strip()[-300:]}")
    return out


def remove_tree(path: Path) -> None:
    """Remove a folder of the eval; git leaves read-only files on Windows."""

    def writable_then_retry(function: Any, target: str, _exc: BaseException) -> None:
        os.chmod(target, stat.S_IWRITE)
        function(target)

    shutil.rmtree(path, onexc=writable_then_retry)
