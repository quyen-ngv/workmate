"""Checks the office runs before a stage may finish. The AI never marks its own work as passed: these results
come from the machine (documents present, acceptance criteria testable, tests changed, the repo's own
build/test/lint commands from the project profile).

A check id is a builtin name or "repo:<profile key>". Unknown ids and checks that do not apply (no git
workspace, no profile entry) are reported as skipped, never as failed.
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import hashlib
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from minions.domain import toolchains
from minions.domain.directives import CHECK as CD_CHECK
from minions.domain.directives import unanswered
from minions.domain.dossier import SYNC_SECTION, parse_dossier, render_dossier, set_sync_line, sync_line
from minions.domain.errors import OfficeError
from minions.domain.stage import StageDef, StageRun
from minions.domain.work import Project, Ticket
from minions.engine.workspace import drop_worktree
from minions.proctree import kill_tree

from . import check_errors, external_checks, test_scope
from .doccontext import CHANGE_KIND, IMPACT_TOOLS, KIND_VI

if TYPE_CHECKING:
    from minions.app import Office
    from minions.ports.connection import ConnectionSpec

log = logging.getLogger(__name__)

OUTPUT_TAIL = 4000
# Used only when the repo has no identity of its own (as for a fresh project, services/projects.py)
IDENTITY = ["-c", "user.name=minions", "-c", "user.email=office@localhost", "-c", "commit.gpgsign=false"]
NOT_SYNCED = "chưa cập nhật theo nhánh chính"
DEFAULT_TEST_GLOBS = ["**/test/**", "**/tests/**", "**/__tests__/**", "**/*_test.*", "**/*.test.*", "**/*.spec.*", "**/test_*", "**/*Test.*", "**/*Tests.*", "**/spec/**"]
AC_RE = re.compile(r"\bAC[-\s]?(\d+)\b", re.IGNORECASE)
GIVEN = re.compile(r"\b(given|cho|giả sử)\b", re.IGNORECASE)
WHEN = re.compile(r"\b(when|khi)\b", re.IGNORECASE)
THEN = re.compile(r"\b(then|thì)\b", re.IGNORECASE)
# Words an AC must not use because no test can decide them (ISO/IEC/IEEE 29148 "requirements smells": subjective
# language, loopholes, placeholders). Kept short on purpose: a longer list reports too many false alarms.
VAGUE_TERMS = (
    "fast", "scalable", "secure", "intuitive", "robust", "user friendly", "user-friendly", "easy to use", "cost effective",
    "significant", "minimal", "almost always", "as far as possible", "if possible", "etc.", "tbd",
    "nhanh", "dễ dùng", "dễ sử dụng", "thân thiện", "hợp lý", "linh hoạt", "tối ưu", "mượt", "nếu có thể", "khi cần thiết", "v.v.", "vân vân",
    "todo", "???",
)
# A word counts only when it stands alone: no letter, digit or hyphen right before or after (works for accented
# letters too), so a compound such as "fast-forward" is not judged
VAGUE_RE = re.compile(
    "(?<![\\w-])(?:" + "|".join(re.escape(t).replace("\\ ", " ") for t in sorted(VAGUE_TERMS, key=len, reverse=True)) + ")(?![\\w-])",
    re.IGNORECASE,
)
# Verbatim text (a button label, code) written between quotes on one line is not judged; an unclosed quote hides nothing
QUOTED = re.compile(r'"[^"\n]*"|“[^”\n]*”|`[^`\n]*`')
OPTION = re.compile(r"(?im)^\s*(?:#+\s*|[-*]\s*|\d+[.)]\s*)?(?:\*\*)?(?:phương án|option|approach|cách)\s*[A-Z0-9]")
# "AC-5 [review]: …": checked by a person at the gate instead of a test; only spaces may sit between id and tag.
# "[ui]" (SI-23) may stand before or after it: "AC-5 [ui] [review]" and "AC-5 [review] [ui]".
REVIEW_TAG = re.compile(r"\bAC[-\s]?(\d+)(?!\d)[ \t]*(?:\[ui\][ \t]*)?\[review\]", re.IGNORECASE)
# "AC-3 [ui]: …": a UI criterion; when UI files changed, the build stage wants a screenshot of it (check ui_evidence)
UI_TAG = re.compile(r"\bAC[-\s]?(\d+)(?!\d)[ \t]*(?:\[review\][ \t]*)?\[ui\]", re.IGNORECASE)
NO_SHOT = re.compile(r"(?i)không chụp được[ \t]*:[ \t]*(.+)")
NO_RED = re.compile(r"(?im)^[ \t]*(?:[-*>][ \t]+|\d+[.)][ \t]+)*(?:\*\*)?[ \t]*không cần test đỏ[ \t]*(?:\*\*)?[ \t]*:[ \t]*(?:\*\*)?[ \t]*([^\n]*)")
NO_RED_REASON_MAX = 200
AC_HEAD = re.compile(r"(?i)^AC[-\s]?\d+[ \t]*(?:\[\w+\][ \t]*)*[:.\-–]?[ \t]*")
# Same line only: an empty "Cách kiểm:" must not take the text of the next line
HOW_TO_CHECK = re.compile(r"(?im)\bcách kiểm[ \t]*(?:\*\*)?[ \t]*:[ \t]*(?:\*\*)?[ \t]*(.*)$")
NO_HANDOFF_LINE = "chưa ghi cách kiểm"
# tests_catch_change builds its mutant in workspaces_dir/.mutant-<KEY> (AO-19); the office removes any left at start
MUTANT_PREFIX = ".mutant-"
MUTANT_TESTS_NAMED = 10  # test files named in the check's summary, the rest counted
# repo:test runs the branch's red tests again on the tip of main in workspaces_dir/.mainred-<KEY> (AO-58)
MAIN_RERUN_PREFIX = ".mainred-"
RED_TESTS_NAMED = 10  # red tests named in repo:test's summary, the rest counted


class CheckResult(BaseModel):
    id: str
    status: str  # passed | failed | skipped
    summary: str
    output_ref: str | None = None
    data: dict[str, Any] = {}
    detail: str | None = None  # the error lines filtered out of a failed command's log (services/check_errors.py)

    @property
    def failed(self) -> bool:
        return self.status == "failed"


@dataclass
class MainRerun:
    """What the branch's red tests do on the tip of main (AO-58): red there too, or red because of the branch."""

    sha: str = ""
    preexisting: list[str] = field(default_factory=list)
    branch: list[str] = field(default_factory=list)
    problem: str = ""  # why they could not be run on main: the check cannot tell, so it fails
    output: str = ""


@dataclass
class RerunTarget:
    """Where red tests run again (AO-61): the repo to read commit `sha` from, its project, the ticket naming the
    scratch worktree."""

    repo: Path
    project: Project | None
    key: str
    sha: str


@dataclass
class CheckContext:
    office: Office
    ticket: Ticket
    stage: StageDef
    stage_run: StageRun
    workspace: Path | None
    project: Project | None
    run_id: str | None
    docs: dict[str, str] = field(default_factory=dict)
    # time.time() when repo:test started in this round: coverage_changed_lines ignores a report older than it
    test_started: float | None = None
    # the results of the checks that ran before this one in the same pass (crosscheck_clean spends no round after a failure)
    results: list[CheckResult] = field(default_factory=list)
    # what the AI wrote in stage_complete: gate_notes_addressed reads its "CD-n: …" lines
    summary: str = ""


def _runs_code(check_id: str) -> bool:
    """Checks that run the project's commands (build, tests, the mutant run): the slow ones."""
    return check_id.startswith("repo:") or check_id in ("tests_catch_change", "flaky_rerun")


NEVER_MEMO = ("flaky_rerun",)  # its point is to run again


class CheckRunner:
    def __init__(self, office: Office) -> None:
        self.office = office
        self._memo: dict[tuple[Any, ...], CheckResult] = {}  # a check's result for one commit (AO-25), kept until restart
        # one test command at a time on this machine: suites of several tickets running together slowed each other
        # to twice their time and failed on timeouts that were nobody's bug (AO-13 and AO-22, 19/12)
        self._tests = asyncio.Lock()

    async def run_tests(self, argv: list[str], cwd: Path, *, timeout: float, env: dict[str, str] | None) -> tuple[int, str, float]:
        """run_argv for a test command, after the test command of any other ticket has finished."""
        async with self._tests:
            return await run_argv(argv, cwd, timeout=timeout, env=env)

    async def run(
        self,
        ticket: Ticket,
        stage: StageDef,
        stage_run: StageRun,
        *,
        workspace: Path | None,
        run_id: str | None,
        only: list[str] | None = None,
        summary: str = "",
    ) -> list[CheckResult]:
        office = self.office
        project = None
        if ticket.project_id:
            with contextlib.suppress(OfficeError):
                project = await office.projects.get(ticket.project_id)
        docs = {d.key: d.body for d in await office.tickets.list_documents(ticket.id)}
        ctx = CheckContext(office, ticket, stage, stage_run, workspace, project, run_id, docs, summary=summary)
        results: list[CheckResult] = []
        ctx.results = results
        not_synced = False
        check_ids = self._derived(ticket, stage, list(only if only is not None else stage.checks))
        replaced = await self._replaced(ctx)
        for n, check_id in enumerate(check_ids, 1):
            call_id = None
            off = test_scope.check_off(office.settings, ticket, check_id)
            if not off and check_id in replaced:  # the client's tool gives this verdict instead (AO-37)
                off = f"thay bằng {replaced[check_id]}"
            if off:  # an optional test check the settings or this ticket turned off: it says so, and holds nothing
                results.append(CheckResult(id=check_id, status="skipped", summary=off))
                if run_id:
                    await office.runs.event(run_id, "check", results[-1].model_dump())
                continue
            if run_id and _runs_code(check_id) and not not_synced:
                # a check that runs the project's commands takes minutes: say so before, so the activity shows what
                # the office is doing instead of a finished line and silence (AO-19); the result replaces this line
                call_id = f"check:{check_id}:{time.time():.0f}"
                start = {"id": check_id, "n": n, "of": len(check_ids), "call_id": call_id}
                last_s = await self._last_seconds(ticket, check_id)
                await office.runs.event(run_id, "check_start", start if last_s is None else {**start, "last_s": last_s})
            memo_key = await self._memo_key(ctx, check_id) if _runs_code(check_id) and check_id not in NEVER_MEMO else None
            kept = self._memo.get(memo_key) if memo_key else None
            if kept is not None and not not_synced:
                # the same commit, a clean tree and the same commands: the result cannot differ (AO-25). It took no time,
                # so it carries no seconds: the next estimate comes from a real run (AO-19 BR-2)
                result = kept.model_copy(
                    update={
                        "summary": f"{kept.summary} (giữ kết quả lần trước: commit {memo_key[2][:8]} không đổi)",
                        "data": {k: v for k, v in kept.data.items() if k != "seconds"},
                    }
                )
                results.append(result)
                if run_id:
                    await office.runs.event(run_id, "check", {**result.model_dump(), **({"call_id": call_id} if call_id else {})})
                continue
            if not_synced and (check_id.startswith("repo:") or check_id in ("coverage_changed_lines", "tests_catch_change")):
                # The branch lacks main's new commits: building or testing it now would test old code (SI-21);
                # coverage reads the report of the repo:test that did not run, so it would score an old one (SI-37)
                result = CheckResult(id=check_id, status="skipped", summary=f"{NOT_SYNCED} (xem check main_synced)")
            else:
                started = time.monotonic()
                try:
                    result = await self._one(check_id, ctx)
                except Exception as exc:  # a broken check must never pass silently
                    result = CheckResult(id=check_id, status="failed", summary=f"check crashed: {type(exc).__name__}: {exc}")
                if _runs_code(check_id):  # the estimate of its next run ("lần trước ~N", AO-19)
                    result = result.model_copy(update={"data": {**result.data, "seconds": round(time.monotonic() - started, 1)}})
            not_synced = not_synced or (check_id == "main_synced" and result.failed)
            # a verdict against main is not kept: main may be fixed while the branch's HEAD stays the same (AO-58)
            kept_ok = result.status in ("passed", "failed") and "main" not in result.data
            if memo_key and kept_ok and memo_key == await self._memo_key(ctx, check_id):
                self._memo[memo_key] = result
            results.append(result)
            if run_id:
                await office.runs.event(run_id, "check", {**result.model_dump(), **({"call_id": call_id} if call_id else {})})
        return results

    async def _last_seconds(self, ticket: Ticket, check_id: str) -> float | None:
        """How long the check's last real run took: on this ticket, else on another ticket of its project (AO-19 BR-2)."""
        row = await self.office.db.fetchone(
            "SELECT json_extract(c.value, '$.data.seconds') AS seconds FROM stage_runs r JOIN tickets t ON t.id = r.ticket_id, "
            "json_each(r.checks_json) c WHERE json_extract(c.value, '$.id') = ? AND json_extract(c.value, '$.data.seconds') IS NOT NULL "
            "AND (r.ticket_id = ? OR t.project_id = ?) ORDER BY r.ticket_id = ? DESC, r.id DESC LIMIT 1",
            (check_id, ticket.id, ticket.project_id, ticket.id),
        )
        return float(row["seconds"]) if row else None

    async def _memo_key(self, ctx: CheckContext, check_id: str) -> tuple[Any, ...] | None:
        """(ticket, check, HEAD, what runs) for a clean git workspace; None when the result may not be kept."""
        head, clean = await git_state(ctx.workspace)
        if not head or not clean:
            return None
        profile = ctx.project.profile if ctx.project else {}
        scope = test_scope.scope_of(self.office.settings, profile, ctx.ticket)
        commands = json.dumps(profile_commands(profile), sort_keys=True)
        return (ctx.ticket.id, check_id, head, scope, hashlib.sha1(commands.encode()).hexdigest())

    def _derived(self, ticket: Ticket, stage: StageDef, check_ids: list[str]) -> list[str]:
        """The checks of a pass with the ones that follow from the pack, so no pack has to list them: a stage whose
        documents are checked against the standard (`doc_rules`) also gets `grounded` (what an item says is in what
        it cites), and `impact_covered` when its documents may hold changes to the code (items of kind C). Both run
        right after the rules."""
        if "doc_rules" not in check_ids or not self.office.docs.applies(ticket):
            return check_ids
        doc_types = self.office.docs.pack_of(ticket).doc_types
        changes = any(CHANGE_KIND in doc_types[o].items for out in stage.outputs for o in out.split("|") if o in doc_types)
        extra = [c for c in ("grounded", *(["impact_covered"] if changes else [])) if c not in check_ids]
        at = check_ids.index("doc_rules") + 1
        return check_ids[:at] + extra + check_ids[at:]

    async def _one(self, check_id: str, ctx: CheckContext) -> CheckResult:
        if check_id.startswith("repo:"):
            return await self._repo(check_id, ctx)
        if check_id.startswith("rule:"):
            return await self._rule(check_id, ctx)
        if check_id.startswith(external_checks.PREFIX):
            return await self._external(check_id, ctx)
        fn = BUILTIN.get(check_id)
        if fn is None:
            return CheckResult(id=check_id, status="skipped", summary="chưa hỗ trợ check này")
        return await fn(ctx)

    async def _replaced(self, ctx: CheckContext) -> dict[str, str]:
        """Office checks an external check replaces (`replaces`) → its id, for the ones whose connection is configured."""
        replaced: dict[str, str] = {}
        for check in external_checks.checks_of(ctx.project.profile if ctx.project else {}):
            if await external_checks.connection_of(self.office, check) is not None:
                for check_id in check.replaces:
                    replaced.setdefault(check_id, check.check_id)
        return replaced

    async def _external(self, check_id: str, ctx: CheckContext) -> CheckResult:
        """The verdict of the client's tool (services/external_checks.py). At stage build the branch is pushed first,
        so the tool sees the commit it is asked about."""
        found = [c for c in external_checks.checks_of(ctx.project.profile if ctx.project else {}) if c.check_id == check_id]
        if not found:
            return CheckResult(id=check_id, status="skipped", summary="profile của project không khai check này")
        check = found[0]
        spec = await external_checks.connection_of(self.office, check)
        if spec is None:
            verdict = external_checks.not_configured(check)
        elif check.stage == "build" and (problem := await self._push(ctx)):
            verdict = external_checks.tool_error(check, f"office không push được nhánh trước khi hỏi: {problem}")
        elif check.trigger is not None:
            return await self._job(check, spec, ctx)
        else:
            verdict = await external_checks.ask(self.office, check, spec, await self._values(ctx))
        ref = self._save(ctx, check_id, verdict.output) if verdict.output else None
        return CheckResult(id=check_id, status=verdict.status, summary=verdict.summary, output_ref=ref, data=verdict.data, detail=verdict.detail)

    async def _job(self, check: external_checks.ExternalCheck, spec: ConnectionSpec, ctx: CheckContext) -> CheckResult:
        """A check that starts a job and waits for it (AO-56). The same commit never starts a second job: its result is
        reused, or the job already started is still waited for. A new commit starts a new job."""
        watcher = self.office.external_wait
        values = await self._values(ctx)
        kept = await watcher.kept(ctx.stage_run.id, check.check_id)
        if kept is not None and kept["commit"] == values["commit"]:
            if kept.get("result"):
                result = CheckResult.model_validate(kept["result"])
                return result.model_copy(update={"summary": f"{result.summary} (kết quả job {kept['job']} của commit {values['commit'][:8]})"})
            return watcher.waiting_result(check.check_id, kept)
        verdict = await external_checks.start(self.office, check, spec, values)
        ref = self._save(ctx, check.check_id, verdict.output) if verdict.output else None
        if verdict.status != external_checks.WAITING:
            return CheckResult(id=check.check_id, status=verdict.status, summary=verdict.summary, output_ref=ref, data=verdict.data, detail=verdict.detail)
        entry = await watcher.begin(ctx.stage_run.id, check, str(verdict.data["job"]), values, ctx.summary)
        return watcher.waiting_result(check.check_id, entry).model_copy(update={"output_ref": ref})

    async def _push(self, ctx: CheckContext) -> str | None:
        """Push the ticket's branch to its remote; None when done, else why it could not."""
        from .atlassian import code_hosts, push_branch

        if ctx.workspace is None or not (ctx.workspace / ".git").exists():
            return "không có worktree git"
        hosts = await code_hosts(self.office, self.office.sourcehub.scope(ctx.ticket), write=True)
        try:
            await push_branch(self.office, ctx.ticket.id, ctx.workspace, hosts, repo=ctx.project.repo_url if ctx.project else "")
        except OfficeError as exc:
            return self.office.redact(str(exc))[-500:]
        return None

    async def _values(self, ctx: CheckContext) -> dict[str, str]:
        """What `{branch}`, `{commit}` and `{pr}` stand for: the ticket's branch, its last commit, its pull request."""
        branch = commit = ""
        if ctx.workspace is not None and (ctx.workspace / ".git").exists():
            code, out, _ = await run_argv(["git", "rev-parse", "--abbrev-ref", "HEAD"], ctx.workspace, timeout=30)
            branch = out.strip() if code == 0 else ""
            code, out, _ = await run_argv(["git", "rev-parse", "HEAD"], ctx.workspace, timeout=30)
            commit = out.strip() if code == 0 else ""
        return {"branch": branch, "commit": commit, "pr": external_checks.pr_number(ctx.ticket.pr_url)}

    async def _repo(self, check_id: str, ctx: CheckContext) -> CheckResult:
        key = check_id.split(":", 1)[1]
        profile = ctx.project.profile if ctx.project else {}
        argv_list = command_list(profile, key)
        if not argv_list:
            return CheckResult(id=check_id, status="skipped", summary=f"project chưa khai báo '{key}' trong profile")
        if ctx.workspace is None:
            return CheckResult(id=check_id, status="skipped", summary="không có workspace")
        outputs: list[str] = []
        timeout = _timeout(profile, key)
        # The commit that was tested, taken before the command runs: flaky_rerun reuses this result when it is unchanged.
        state: dict[str, Any] = {}
        note = ""
        preexisting: list[str] = []  # red tests that are red on the tip of main too (AO-58)
        if key == "test":
            head, clean = await git_state(ctx.workspace)
            state = {"head": head, "clean": clean} if head else {}
            ctx.test_started = time.time()
            plan = await test_plan(ctx, argv_list)
            argv_list, note = plan.commands, f" · {plan.note}"
            state = {**state, **plan.data}
            outputs.append(f"# {plan.note}" + ("\n" + "\n".join(plan.tests) if plan.tests else ""))
        for argv in argv_list:
            run = self.run_tests if key == "test" else run_argv
            code, out, secs = await run(argv, ctx.workspace, timeout=timeout, env=self._env(ctx))
            outputs.append(f"$ {' '.join(argv)}\n{out}\n(exit {code}, {secs:.0f}s)")
            if code == 0:
                continue
            nodeids = test_scope.failed_tests(out, argv) if key == "test" else []
            rerun = await self._on_main(ctx, nodeids) if nodeids else None
            if rerun is not None:
                outputs.append(rerun.output)
                preexisting += rerun.preexisting
                state = {**state, "main": rerun.sha, "preexisting": preexisting, "branch": rerun.branch}
                if not rerun.problem and not rerun.branch:
                    continue  # red on main too: not the branch's doing, the next command still runs
            ref = self._save(ctx, check_id, "\n\n".join(outputs))
            return CheckResult(
                id=check_id, status="failed", summary=f"`{' '.join(argv)[:80]}` → exit {code}{against_main(rerun)}{note}", output_ref=ref,
                data={**state, "exit": code}, detail=self._detail(out),
            )  # fmt: skip
        ref = self._save(ctx, check_id, "\n\n".join(outputs))
        summary = f"{len(argv_list)} lệnh chạy thành công{note}"
        if preexisting:
            summary = f"⚠️ chỉ có test đỏ sẵn trên main {state['main'][:7]}: {named(preexisting)}{note}"
        return CheckResult(id=check_id, status="passed", summary=summary, output_ref=ref, data=state)

    async def _on_main(self, ctx: CheckContext, nodeids: list[str]) -> MainRerun:
        """Run the branch's red tests again on the tip of main (AO-58)."""
        ws = ctx.workspace
        if ws is None:
            return MainRerun(problem="không có workspace")
        main = ctx.project.main_branch if ctx.project else "main"
        code, out, _ = await run_argv(["git", "rev-parse", "--verify", "-q", f"{main}^{{commit}}"], ws, timeout=30)
        if code != 0 or not out.strip():
            return MainRerun(problem=f"không đọc được commit đỉnh của nhánh {main}")
        return await self.rerun_on(RerunTarget(ws, ctx.project, ctx.ticket.key, out.strip()), nodeids)

    async def rerun_on(self, target: RerunTarget, nodeids: list[str]) -> MainRerun:
        """Run red tests again on commit `target.sha` in a scratch worktree, like tests_catch_change: a test the commit
        does not have is the branch's without running (AO-58 BR-2, BR-3). repo:test and the merge gate (AO-61) use it."""
        ws = target.repo
        rerun = MainRerun(sha=target.sha)
        on_main = [n for n in nodeids if await _on_commit(ws, rerun.sha, n)]
        rerun.branch = [n for n in nodeids if n not in on_main]
        if not on_main:
            return rerun
        profile = target.project.profile if target.project else {}
        main = target.project.main_branch if target.project else "main"
        full = command_list(profile, "test")
        commands = test_scope.gate_commands(profile, full, on_main, command_list)  # the runner commands, given node ids
        if not commands:
            rerun.problem = "lệnh test của project không nhận danh sách test"
            return rerun
        scratch = self.office.settings.workspaces_dir / f"{MAIN_RERUN_PREFIX}{target.key}"
        await drop_worktree(ws, scratch)  # left over by an office that stopped mid-check
        scratch.parent.mkdir(parents=True, exist_ok=True)
        made, out, _ = await run_argv(["git", "worktree", "add", "--detach", str(scratch), rerun.sha], ws, timeout=120)
        if made != 0:
            await drop_worktree(ws, scratch)
            rerun.problem = f"không tạo được worktree tạm: {out.strip()[-200:]}"
            return rerun
        try:
            red, rerun.problem, output = await self._run_in(target.project, scratch, commands)
        finally:
            await drop_worktree(ws, scratch)
        rerun.output = f"# chạy lại {len(on_main)} test đỏ trên {main} {rerun.sha[:7]}\n\n{output}"
        rerun.preexisting = [n for n in on_main if n in red]
        rerun.branch += [n for n in on_main if n not in red]
        return rerun

    async def _run_in(self, project: Project | None, scratch: Path, commands: list[list[str]]) -> tuple[list[str], str, str]:
        """The profile's setup then `commands` in the scratch worktree: (the node ids red there, why the commands ran
        nothing to compare — setup failed, a time-out… — or "", their output)."""
        profile = project.profile if project else {}
        timeout = _timeout(profile, "test")
        env = project_env(self.office, project)
        outputs: list[str] = []
        for argv in command_list(profile, "setup"):  # a fresh worktree has no dependencies yet
            done, out, secs = await run_argv(argv, scratch, timeout=timeout, env=env)
            outputs.append(f"$ {' '.join(argv)}\n{out}\n(exit {done}, {secs:.0f}s)")
            if done != 0:
                return [], f"lệnh setup `{' '.join(argv)[:80]}` lỗi trong worktree tạm (exit {done})", "\n\n".join(outputs)
        red: list[str] = []
        for argv in commands:
            code, out, secs = await self.run_tests(argv, scratch, timeout=timeout, env=env)
            outputs.append(f"$ {' '.join(argv)}\n{out}\n(exit {code}, {secs:.0f}s)")
            if not toolchains.ran_tests(argv, code):  # pytest: 1 = some tests red; any other exit ran nothing to compare
                problem = "lệnh test hết giờ trên main" if code == 124 else f"lệnh test trên main thoát mã {code}"
                return [], problem, "\n\n".join(outputs)
            red += test_scope.failed_tests(out, argv)
        return red, "", "\n\n".join(outputs)

    async def _rule(self, check_id: str, ctx: CheckContext) -> CheckResult:
        rule = await self.office.rules.get(check_id.split(":", 1)[1])
        if rule.files and ctx.workspace is not None and (ctx.workspace / ".git").exists():
            from .on_edit import matches  # on_edit imports this module

            changed = await changed_files(ctx.workspace, ctx.project.main_branch if ctx.project else "main")
            if not any(matches(rule.files, f) for f in changed):
                return CheckResult(id=check_id, status="skipped", summary=f"{rule.id} {rule.title}: không file đổi nào khớp {', '.join(rule.files)}")
        builtin = rule.spec.get("builtin")
        if builtin:
            fn = BUILTIN.get(str(builtin))
            if fn is None:
                return CheckResult(id=check_id, status="skipped", summary=f"{rule.id}: chưa hỗ trợ check {builtin}")
            result = await fn(ctx)
            return result.model_copy(update={"id": check_id, "summary": f"{rule.id} {rule.title}: {result.summary}"})
        if ctx.workspace is None:
            return CheckResult(id=check_id, status="skipped", summary="không có workspace")
        argv_list = command_list({"cmd": rule.spec.get("cmd")}, "cmd")
        outputs = []
        for argv in argv_list:
            code, out, secs = await run_argv(argv, ctx.workspace, timeout=float(rule.spec.get("timeout_s") or 900), env=self._env(ctx))
            outputs.append(f"$ {' '.join(argv)}\n{out}\n(exit {code}, {secs:.0f}s)")
            if code != 0:
                ref = self._save(ctx, check_id, "\n\n".join(outputs))
                return CheckResult(id=check_id, status="failed", summary=f"{rule.id} {rule.title}: exit {code}", output_ref=ref, detail=self._detail(out))
        ref = self._save(ctx, check_id, "\n\n".join(outputs))
        return CheckResult(id=check_id, status="passed", summary=f"{rule.id} {rule.title}", output_ref=ref)

    def _detail(self, output: str) -> str:
        """The error lines of the command that failed, redacted like the saved log."""
        return check_errors.filter_log(self.office.redact(output))

    def _env(self, ctx: CheckContext) -> dict[str, str]:
        return project_env(self.office, ctx.project)

    def _save(self, ctx: CheckContext, check_id: str, text: str) -> str | None:
        if not ctx.run_id:
            return None
        folder = self.office.settings.runs_dir / ctx.run_id
        folder.mkdir(parents=True, exist_ok=True)
        name = f"check-{re.sub(r'[^a-z0-9]+', '-', check_id.lower())}.txt"
        (folder / name).write_text(self.office.redact(text[-200_000:]), encoding="utf-8")
        return name


# What the project's own commands inherit from the office's environment: where the tools are, and how they reach
# the network of a company (proxy, package mirror, CA). Never the office's own secrets.
PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY")
ENV_KEEP = (
    *("PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "TEMP", "TMP", "LANG", "JAVA_HOME", "COMSPEC", "PATHEXT", "APPDATA", "LOCALAPPDATA"),
    *PROXY_VARS,
    *("MAVEN_HOME", "M2_HOME", "MAVEN_OPTS", "MAVEN_ARGS", "GRADLE_USER_HOME", "GRADLE_OPTS", "JAVA_TOOL_OPTIONS"),
    *("NODE_EXTRA_CA_CERTS", "NODE_OPTIONS", "NPM_CONFIG_REGISTRY", "NPM_CONFIG_USERCONFIG", "NPM_CONFIG_CAFILE", "YARN_REGISTRY"),
    *("PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL", "PIP_TRUSTED_HOST", "PIP_CERT", "UV_INDEX_URL", "UV_DEFAULT_INDEX"),
    *("REQUESTS_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR", "CURL_CA_BUNDLE", "GOPROXY", "GOFLAGS", "DOTNET_ROOT", "NUGET_PACKAGES"),
    *("ProgramFiles", "ProgramData", "SystemDrive", "windir", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "USERNAME", "USER"),
)
# curl, pip, npm … also read these in lower case (on Windows names have no case, see _kept)
ENV_KEEP_LOWER = tuple(n.lower() for n in (*PROXY_VARS, "NPM_CONFIG_REGISTRY", "NPM_CONFIG_USERCONFIG", "NPM_CONFIG_CAFILE"))
SECRET_ENV_NAME = re.compile(r"(?i)TOKEN|SECRET|PASSWORD|PASSWD|KEY|CREDENTIAL")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# set by the office for every command of a project; a profile may not change them
ENV_FIXED = ("GIT_CEILING_DIRECTORIES",)


def _kept(name: str) -> bool:
    if sys.platform == "win32":  # os.environ gives upper-case names there
        return name.upper() in _KEEP_UPPER
    return name in ENV_KEEP or name in ENV_KEEP_LOWER


_KEEP_UPPER = frozenset(n.upper() for n in ENV_KEEP)


def test_env(office: Office) -> dict[str, str]:
    """Environment of the project's own commands (repo checks, the test of a merge): an allow-list (tools, proxy,
    package mirrors, CA files), no secrets. The password of a proxy URL is registered so it never shows in output."""
    from minions.core.http import ca_bundle, node_ca_file

    env = {k: v for k, v in os.environ.items() if _kept(k)}
    env["GIT_CEILING_DIRECTORIES"] = str(office.settings.workspaces_dir.resolve())
    env["CI"] = "1"
    env["PYTHONUTF8"] = "1"  # Windows pipes default to the ANSI code page; tools printing Vietnamese would crash
    env["PYTHONIOENCODING"] = "utf-8"
    # The company's CA (TLS inspection): Node tools do not read the system store, Python/curl tools read these files
    if not env.get("NODE_EXTRA_CA_CERTS"):
        node_ca = node_ca_file(office.settings.data_dir)
        if node_ca:
            env["NODE_EXTRA_CA_CERTS"] = node_ca
    bundle = ca_bundle()
    if bundle:
        for name in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
            if not env.get(name):
                env[name] = bundle
    _hide_proxy_passwords(office, env)
    return env


def project_env(office: Office, project: Project | None) -> dict[str, str]:
    """test_env plus the project's own variables (`profile.env`, not secret: a name that looks like a secret is
    refused when the profile is saved, and left out here if it is stored anyway)."""
    env = test_env(office)
    extra = (project.profile or {}).get("env") if project else None
    if isinstance(extra, dict):
        for name, value in extra.items():
            if isinstance(name, str) and ENV_NAME.fullmatch(name) and not SECRET_ENV_NAME.search(name) and name not in ENV_FIXED and value is not None:
                env[name] = str(value)
        _hide_proxy_passwords(office, env)
    return env


def _hide_proxy_passwords(office: Office, env: dict[str, str]) -> None:
    """`http://user:pass@proxy:8080`: the password (and `user:pass`, for a short one) is masked in everything saved."""
    from urllib.parse import unquote, urlsplit

    for name, value in env.items():
        if name.upper() not in PROXY_VARS or "@" not in value:
            continue
        try:
            netloc = urlsplit(value if "://" in value else f"http://{value}").netloc
        except ValueError:
            continue
        userinfo = netloc.rpartition("@")[0]
        user, sep, password = userinfo.partition(":")
        if not sep or not password:
            continue
        for secret in (password, unquote(password), userinfo):
            office.redact.register(secret)


def check_profile(profile: dict[str, Any]) -> None:
    """What a profile may hold beside its commands, checked when it is saved: `env` (names → plain strings, no
    secret), `timeouts` (command → seconds) and `external_checks` (AO-37). Raises OfficeError (422) with what to change."""
    env = profile.get("env")
    if env is not None:
        if not isinstance(env, dict):
            raise ProfileError("profile.env phải là danh sách TÊN=GIÁ TRỊ")
        for name, value in env.items():
            if not isinstance(name, str) or not ENV_NAME.fullmatch(name):
                raise ProfileError(f"Tên biến môi trường không hợp lệ: {name!r} (chỉ chữ, số và dấu _)")
            if SECRET_ENV_NAME.search(name):
                raise ProfileError(
                    f"Biến {name} trông như một bí mật (TOKEN, SECRET, PASSWORD, KEY, CREDENTIAL) nên không lưu trong profile của dự án. "
                    "Hãy đặt nó trong môi trường của máy chạy văn phòng, hoặc dùng một kết nối."
                )
            if name in ENV_FIXED:
                raise ProfileError(f"Biến {name} do văn phòng đặt, không đổi được trong profile")
            if not isinstance(value, str):
                raise ProfileError(f"Giá trị của biến {name} phải là một chuỗi")
    timeouts = profile.get("timeouts")
    if timeouts is not None:
        if not isinstance(timeouts, dict):
            raise ProfileError("profile.timeouts phải là danh sách LỆNH=SỐ GIÂY")
        for key, seconds in timeouts.items():
            if isinstance(seconds, bool) or not isinstance(seconds, int | float) or seconds <= 0:
                raise ProfileError(f"Timeout của '{key}' phải là số giây lớn hơn 0")
    try:
        external_checks.parse(profile)
    except ValueError as exc:
        raise ProfileError(f"Check ngoài không hợp lệ: {exc}") from exc
    scopes = [profile]
    if isinstance(profile.get("os"), dict):
        scopes += [v for v in profile["os"].values() if isinstance(v, dict)]
    for scope in scopes:
        _check_on_edit(scope)


def _check_on_edit(scope: dict[str, Any]) -> None:
    on_edit = scope.get("on_edit")
    if on_edit is not None:
        if not (isinstance(on_edit, list) and on_edit and all(isinstance(v, str) for v in on_edit)):
            raise ProfileError('profile.on_edit phải là một lệnh dạng danh sách chuỗi, vd. ["uv", "run", "ruff", "check", "{file}"]')
        if not any("{file}" in part for part in on_edit):
            raise ProfileError("profile.on_edit cần {file} trong một tham số: đó là chỗ đường dẫn file vừa sửa được điền vào")
    files = scope.get("on_edit_files")
    if files is not None and not (isinstance(files, list) and all(isinstance(v, str) for v in files)):
        raise ProfileError('profile.on_edit_files phải là danh sách glob dạng chuỗi, vd. ["src/**/*.py"]')


class ProfileError(OfficeError):
    code = 422


# The profile keys that hold commands the office (or the AI, without asking) runs; `os.<platform>` may override each.
# Other keys (ports, logs, env, timeouts, ui …) are settings, never commands.
COMMAND_KEYS = ("setup", "build", "test", "lint", "run", "on_edit")


def command_list(profile: dict[str, Any], key: str) -> list[list[str]]:
    """profile[key] is an argv list, a list of argv lists, or a string (split on spaces); `os.<platform>` overrides."""
    override = (profile.get("os") or {}).get(_platform_key(), {}) if isinstance(profile.get("os"), dict) else {}
    value = override.get(key, profile.get(key)) if isinstance(override, dict) else profile.get(key)
    if not value:
        return []
    if isinstance(value, str):
        return [value.split()]
    if isinstance(value, list) and value and all(isinstance(v, str) for v in value):
        return [list(value)]
    if isinstance(value, list):
        return [list(v) if isinstance(v, list) else str(v).split() for v in value if v]
    return []


def profile_commands(profile: dict[str, Any]) -> list[list[str]]:
    """Every command of the profile (COMMAND_KEYS, with this platform's override), as argv lists."""
    return [argv for key in COMMAND_KEYS for argv in command_list(profile, key) if argv]


def _platform_key() -> str:
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


async def test_plan(ctx: CheckContext, full: list[list[str]]) -> test_scope.Plan:
    """This round's test commands: the tests the change needs, or the whole suite (services/test_scope.py)."""
    profile = ctx.project.profile if ctx.project else {}
    main = ctx.project.main_branch if ctx.project else "main"
    return await test_scope.plan(ctx.office.settings, ctx.workspace, main, profile, full, command_list, ctx.ticket)


async def run_argv(argv: list[str], cwd: Path, *, timeout: float, env: dict[str, str] | None = None) -> tuple[int, str, float]:
    """Run one command (argv, no shell), kill its whole process tree on timeout. Returns (exit, output tail, seconds)."""
    started = time.monotonic()
    exe = argv[0]
    if sys.platform == "win32":
        import shutil

        exe = shutil.which(exe) or exe  # resolves mvn.cmd, gradlew.bat …
    try:
        proc = await asyncio.create_subprocess_exec(
            exe, *argv[1:], cwd=str(cwd), env=env, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
    except OSError as exc:
        return 127, f"cannot start {argv[0]}: {exc}", 0.0
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        kill_tree(proc.pid)
        with contextlib.suppress(Exception):
            await proc.wait()
        return 124, f"timeout after {timeout:.0f}s", time.monotonic() - started
    except asyncio.CancelledError:
        kill_tree(proc.pid)  # a cancelled caller (a merge job closed with the office) leaves no process behind
        raise
    text = out.decode("utf-8", "replace").replace("\r\n", "\n")
    return proc.returncode or 0, text[-OUTPUT_TAIL * 10 :], time.monotonic() - started


async def git_state(workspace: Path | None) -> tuple[str | None, bool | None]:
    """(HEAD sha, tree clean: no uncommitted change and no untracked file), or (None, None) outside a git workspace."""
    if workspace is None or not (workspace / ".git").exists():
        return None, None
    code, head, _ = await run_argv(["git", "rev-parse", "HEAD"], workspace, timeout=30)
    if code != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", head.strip()):
        return None, None
    code, status, _ = await run_argv(["git", "status", "--porcelain"], workspace, timeout=30)
    return head.strip(), code == 0 and not status.strip()


def _timeout(profile: dict[str, Any], key: str) -> float:
    """Seconds a command of the profile may take (`timeouts.<key>`, 900 by default)."""
    timeouts = profile.get("timeouts")
    return float(timeouts.get(key, 900)) if isinstance(timeouts, dict) else 900.0


async def _on_commit(workspace: Path, sha: str, nodeid: str) -> bool:
    """Whether commit `sha` has the file and the test function of a pytest node id (a class's method counts)."""
    path, _, rest = nodeid.partition("::")
    name = rest.split("::")[-1].split("[")[0]
    if not re.fullmatch(r"[A-Za-z_]\w*", name):  # not a function name: the run on main tells
        code, _, _ = await run_argv(["git", "cat-file", "-e", f"{sha}:{path}"], workspace, timeout=30)
        return code == 0
    code, _, _ = await run_argv(["git", "grep", "-q", "-E", f"def[[:space:]]+{name}([^[:alnum:]_]|$)", sha, "--", path], workspace, timeout=30)
    return code == 0


def named(nodeids: list[str]) -> str:
    """Red tests for a summary: the first RED_TESTS_NAMED by name, the rest counted."""
    more = f" và {len(nodeids) - RED_TESTS_NAMED} test khác" if len(nodeids) > RED_TESTS_NAMED else ""
    return ", ".join(nodeids[:RED_TESTS_NAMED]) + more


def against_main(rerun: MainRerun | None) -> str:
    """What a failure of repo:test or the merge gate adds about the run on main (AO-58, AO-61); "" when it did not run
    there."""
    if rerun is None:
        return ""
    if rerun.problem:
        return f" · không so được với main: {rerun.problem}"
    text = f" · test đỏ do nhánh (qua trên main {rerun.sha[:7]} hoặc main chưa có): {named(rerun.branch)} — gộp main hoặc sửa test"
    if rerun.preexisting:
        text += f" · đỏ sẵn trên main: {named(rerun.preexisting)}"
    return text


def merge_failure(files: list[str], output: str) -> str:
    """Why a `git merge` failed, for the people and the AI: a conflict names its files (status U); any other failure
    (a hook, a file the merge would overwrite …) is a merge error with the tail of git's output, never a conflict."""
    if files:
        return "xung đột ở: " + ", ".join(files)
    return "lỗi: " + (" ".join(output.split())[-300:] or "git không in gì")


# ---- builtin checks ----------------------------------------------------------------------------------


async def check_outputs(ctx: CheckContext) -> CheckResult:
    missing = []
    for wanted in ctx.stage.outputs:
        options = wanted.split("|")
        if not any(ctx.docs.get(o, "").strip() for o in options):
            missing.append(wanted)
    if missing:
        return CheckResult(id="outputs", status="failed", summary=f"thiếu tài liệu: {', '.join(missing)} (dùng doc_put)")
    return CheckResult(id="outputs", status="passed", summary="đủ tài liệu: " + ", ".join(ctx.stage.outputs) if ctx.stage.outputs else "không yêu cầu tài liệu")


def ac_blocks(text: str) -> dict[str, str]:
    """AC-n → its text (until the next AC id)."""
    matches = list(AC_RE.finditer(text))
    blocks: dict[str, str] = {}
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        key = f"AC-{m.group(1)}"
        blocks[key] = blocks.get(key, "") + text[m.start() : end]
    return blocks


def review_ids(text: str) -> set[str]:
    """AC ids tagged [review] right after the id, anywhere in the text."""
    return {f"AC-{m.group(1)}" for m in REVIEW_TAG.finditer(text)}


def ui_ids(text: str) -> set[str]:
    """AC ids tagged [ui] right after the id (or after its [review] tag), anywhere in the text."""
    return {f"AC-{m.group(1)}" for m in UI_TAG.finditer(text)}


def ac_id(value: Any) -> str | None:
    """"ac-3", "AC 3", "AC-3" → "AC-3"."""
    m = AC_RE.search(str(value or ""))
    return f"AC-{m.group(1)}" if m else None


def ui_evidence(text: str, handoff: str, products: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each AC [ui] of `text` (requirements, or the quick plan): its screenshots (work products) and the reasons a
    screenshot could not be taken (environment errors the tool recorded, handoff lines "AC-n … không chụp được: …")."""
    tagged = ui_ids(text)
    items = []
    for key, body in ac_blocks(text).items():
        if key not in tagged:
            continue
        shots = [
            {"id": p["id"], "name": Path(str(p["ref"])).name, "caption": (p.get("metadata") or {}).get("note") or ""}
            for p in products
            if p["kind"] == "screenshot" and ac_id((p.get("metadata") or {}).get("ac")) == key
        ]
        reasons = [
            str((p.get("metadata") or {}).get("reason") or p["ref"])
            for p in products
            if p["kind"] == "ui_error" and ac_id((p.get("metadata") or {}).get("ac")) == key
        ]
        pattern = re.compile(rf"(?i)(?<![a-z])AC[-_\s]?{key.split('-')[1]}(?!\d)")
        for line in handoff.splitlines():
            m = NO_SHOT.search(line)
            if m and pattern.search(line[: m.start()]):
                reasons.append(m.group(1).strip().rstrip("|").strip()[:300])
        first = body.strip().splitlines()[0].strip() if body.strip() else ""
        title = AC_HEAD.sub("", first)[:200]  # the id and tags are shown apart: "AC-3 [ui]: Hộp" → "Hộp"
        items.append({"id": key, "title": title or key, "shots": shots, "reasons": list(dict.fromkeys(reasons))})
    return items


def ui_evidence_markdown(items: list[dict[str, Any]]) -> str:
    """The "Bằng chứng giao diện" section of a PR description."""
    if not items:
        return ""
    lines = ["## Bằng chứng giao diện"]
    for item in items:
        if item["shots"]:
            shots = "; ".join(f"`{s['name']}`" + (f" ({s['caption']})" if s["caption"] else "") for s in item["shots"])
            lines.append(f"- {item['id']}: {shots}")
        elif item["reasons"]:
            lines.append(f"- {item['id']}: ⚠️ không chụp được: {'; '.join(item['reasons'])}")
        else:
            lines.append(f"- {item['id']}: chưa có ảnh")
    return "\n".join(lines)


def how_to_check(body: str) -> str | None:
    """The text after "Cách kiểm:" in an AC body, or None when the line is missing or empty."""
    m = HOW_TO_CHECK.search(body)
    return (m.group(1).strip().strip("*").strip() or None) if m else None


def handoff_line(handoff: str, ac_id: str) -> str | None:
    """The first non-heading handoff line that names the AC (AC-1 does not match AC-11), cut to 300 chars."""
    pattern = re.compile(rf"(?i)(?<![a-z])AC[-_\s]?{ac_id.split('-')[1]}(?!\d)")
    for line in handoff.splitlines():
        if not line.lstrip().startswith("#") and pattern.search(line):
            return line.strip()[:300]
    return None


def review_acs(requirements: str, handoff: str) -> list[dict[str, str]]:
    """Each AC [review]: id, first line, how it is to be checked (requirements) and how it was (handoff)."""
    tagged = review_ids(requirements)
    items = []
    for key, body in ac_blocks(requirements).items():
        if key in tagged:
            first = body.strip().splitlines()[0].strip() if body.strip() else ""
            title = AC_HEAD.sub("", first)[:200]  # the pane shows the id apart (AO-103 AC-7)
            items.append({"id": key, "title": title or key, "how": how_to_check(body) or "", "done": handoff_line(handoff, key) or NO_HANDOFF_LINE})
    return items


def vague_terms(body: str) -> list[str]:
    """The vague terms of VAGUE_TERMS in `body` (lowercase, once each, in order of appearance), ignoring quoted text."""
    text = " ".join(QUOTED.sub(" ", body).split())
    found: list[str] = []
    for match in VAGUE_RE.finditer(text):
        term = match.group(0).lower()
        if term not in found:
            found.append(term)
    return found


async def check_ac_testable(ctx: CheckContext) -> CheckResult:
    text = ctx.docs.get("requirements", "")
    blocks = ac_blocks(text)
    if not blocks:
        return CheckResult(id="ac_testable", status="failed", summary="requirements chưa có acceptance criteria đánh số AC-1, AC-2…")
    tagged = review_ids(text)
    review = [k for k in blocks if k in tagged]
    weak = [k for k, body in blocks.items() if not (GIVEN.search(body) and WHEN.search(body) and THEN.search(body))]
    no_how = [k for k in review if how_to_check(blocks[k]) is None]
    problems = []
    if weak:
        problems.append(f"AC chưa ở dạng Given/When/Then: {', '.join(weak)}")
    if no_how:
        problems.append(f"AC [review] thiếu dòng 'Cách kiểm:': {', '.join(no_how)}")
    if 2 * len(review) > len(blocks):
        problems.append(f"quá nhiều AC [review]: {len(review)}/{len(blocks)} AC, tối đa {len(blocks) // 2} (không quá một nửa)")
    vague = {k: terms for k, body in blocks.items() if (terms := vague_terms(body))}
    if vague:
        listed = "; ".join(f"{k} ({', '.join(json.dumps(t, ensure_ascii=False) for t in terms)})" for k, terms in vague.items())
        problems.append(f"AC có từ mơ hồ, hãy thay bằng số đo hoặc kết quả quan sát được: {listed}")
    if problems:
        data: dict = {"weak": weak, "no_how": no_how, "review": review}
        if vague:
            data["vague"] = vague
        return CheckResult(id="ac_testable", status="failed", summary="; ".join(problems), data=data)
    summary = f"{len(blocks)} AC đều kiểm thử được"
    if review:
        summary += f", {len(review)} AC kiểm bằng review ({', '.join(review)})"
    return CheckResult(id="ac_testable", status="passed", summary=summary, data={"acs": list(blocks), "review": review})


async def check_plan_ac(ctx: CheckContext) -> CheckResult:
    """Quick workflow: the short plan states at least one acceptance criterion (AC-1 …)."""
    acs = list(ac_blocks(ctx.docs.get("plan", "")))
    if not acs:
        return CheckResult(id="plan_ac", status="failed", summary="plan chưa có tiêu chí chấp nhận AC-1 (1–3 dòng là đủ)")
    return CheckResult(id="plan_ac", status="passed", summary=f"{len(acs)} AC", data={"acs": acs})


def _plan_and_cases(ctx: CheckContext) -> str:
    """The plan with the ticket's `test-cases` document: the AC → test map and the cases live there since the
    documents were split; older tickets have them inside the plan."""
    return ctx.docs.get("plan", "") + "\n" + ctx.docs.get("test-cases", "")


async def check_plan_has_ac_map(ctx: CheckContext) -> CheckResult:
    requirements = ctx.docs.get("requirements", "")
    acs = list(ac_blocks(requirements))
    if not acs:
        return CheckResult(id="plan_has_ac_map", status="skipped", summary="requirements không có AC đánh số")
    plan = _plan_and_cases(ctx)
    tagged = review_ids(requirements)
    review = [a for a in acs if a in tagged]
    missing = [a for a in acs if not re.search(rf"\bAC[-\s]?{a.split('-')[1]}\b", plan, re.IGNORECASE)]
    if missing:
        return CheckResult(id="plan_has_ac_map", status="failed", summary=f"plan chưa map test cho: {', '.join(missing)}", data={"missing": missing, "review": review})
    summary = f"plan map đủ {len(acs) - len(review)} AC test, {len(review)} AC review"
    if review:
        summary += f" ({', '.join(review)})"
    return CheckResult(id="plan_has_ac_map", status="passed", summary=summary, data={"review": review})


TC_RE = re.compile(r"(?<![\w-])TC-(\d+)(?!\d)", re.IGNORECASE)
CASE_KINDS = ("hợp lệ", "biên", "lỗi", "bảng", "trạng thái")
CASE_SPLIT = re.compile(r"[|\[\](),:]")
EXEMPT_RE = re.compile(r"^AC[-\s]?(\d+)\s*:\s*không có ca biên/lỗi\s*:(.*)$", re.IGNORECASE)


def read_test_plan(plan: str) -> tuple[list[dict[str, str]], list[str], list[str], dict[str, str]]:
    """(cases, unmapped TC ids, unclassified TC ids, exemptions AC-n → reason) read line by line from a plan.

    A line is a case when it has TC-n, then the first AC id after it, then a kind label (one of CASE_KINDS)."""
    cases: list[dict[str, str]] = []
    unmapped: list[str] = []
    unclassified: list[str] = []
    exempt: dict[str, str] = {}
    for line in plan.splitlines():
        plain = line.replace("*", "").strip().lstrip("-+ \t").strip()
        skip = EXEMPT_RE.match(plain)
        if skip:
            if skip.group(2).strip():
                exempt[f"AC-{int(skip.group(1))}"] = skip.group(2).strip()
            continue
        tc = TC_RE.search(line)
        if not tc:
            continue
        tc_id = f"TC-{int(tc.group(1))}"
        ac = AC_RE.search(line, tc.end())
        if not ac:
            unmapped.append(tc_id)
            continue
        kind = next((p.strip().lower() for p in CASE_SPLIT.split(line[ac.end() :].replace("*", "")) if p.strip().lower() in CASE_KINDS), None)
        if kind is None:
            unclassified.append(tc_id)
            continue
        cases.append({"id": tc_id, "ac": f"AC-{int(ac.group(1))}", "kind": kind})
    return cases, unmapped, unclassified, exempt


def test_cases(plan: str) -> list[dict[str, str]]:
    """The test cases (id, ac, kind) written as TC-n lines of a plan."""
    return read_test_plan(plan)[0]


async def check_test_design(ctx: CheckContext) -> CheckResult:
    requirements = ctx.docs.get("requirements", "")
    acs = list(ac_blocks(requirements))
    tagged = review_ids(requirements)
    needed = [a for a in acs if a not in tagged]
    if not needed:
        return CheckResult(id="test_design", status="skipped", summary="requirements không có AC đánh số cần ca kiểm" if not acs else "mọi AC đều kiểm bằng review")
    cases, unmapped, unclassified, exempt = read_test_plan(_plan_and_cases(ctx))
    ids = [c["id"] for c in cases]
    duplicates = list(dict.fromkeys(i for i in ids if ids.count(i) > 1))
    unknown = list(dict.fromkeys(c["ac"] for c in cases if c["ac"] not in acs))
    unmapped = [i for i in dict.fromkeys(unmapped) if i not in ids]
    unclassified = [i for i in dict.fromkeys(unclassified) if i not in ids]
    mine = [c for c in cases if c["ac"] in needed]
    missing: list[str] = []
    problems: list[str] = []
    for ac in needed:
        kinds = [c["kind"] for c in mine if c["ac"] == ac]
        if not kinds:
            problems.append(f"{ac} chưa có ca kiểm nào")
        elif "hợp lệ" not in kinds:
            problems.append(f"{ac} chưa có ca hợp lệ")
        elif set(kinds) == {"hợp lệ"} and ac not in exempt:
            problems.append(f"{ac} chỉ có ca hợp lệ (thêm ca biên/lỗi, hoặc ghi '{ac}: không có ca biên/lỗi: <lý do>')")
        else:
            continue
        missing.append(ac)
    counts = {k: n for k in CASE_KINDS if (n := sum(1 for c in mine if c["kind"] == k))}
    data = {
        "cases": cases, "counts": counts, "missing": missing, "exempt": {a: r for a, r in exempt.items() if a in needed},
        "unmapped": unmapped, "unclassified": unclassified, "duplicates": duplicates, "unknown_ac": unknown,
    }
    if missing or duplicates:
        parts = problems + ([f"trùng id ca kiểm: {', '.join(duplicates)}"] if duplicates else [])
        if unmapped:
            parts.append(f"dòng thiếu id AC (không tính): {', '.join(unmapped)}")
        if unclassified:
            parts.append(f"dòng thiếu loại ca hợp lệ, dùng một trong {', '.join(CASE_KINDS)} (không tính): {', '.join(unclassified)}")
        return CheckResult(id="test_design", status="failed", summary="; ".join(parts), data=data)
    summary = f"{len(mine)} ca kiểm cho {len(needed)} AC: " + ", ".join(f"{n} {k}" for k, n in counts.items())
    for ac in needed:
        if ac in data["exempt"]:
            summary += f"; {ac} không có ca biên/lỗi: {data['exempt'][ac]}"
    return CheckResult(id="test_design", status="passed", summary=summary, data=data)


async def check_plan_has_options(ctx: CheckContext) -> CheckResult:
    count = len(OPTION.findall(ctx.docs.get("plan", "")))
    if count < 2:
        return CheckResult(id="plan_has_options", status="failed", summary="plan cần ít nhất 2 phương án (Phương án A / B…) để Dev chọn")
    return CheckResult(id="plan_has_options", status="passed", summary=f"{count} phương án")


FINISH_STEP = re.compile(r"(?i)^\W*(?:gọi|call|run|chạy)?\s*(?:`)?stage[_\s]complete(?:`)?(?:\s*\(.*\))?\W*$")


async def check_steps_done(ctx: CheckContext) -> CheckResult:
    steps = ctx.stage_run.steps
    if not steps:
        if ctx.stage.requires_steps:
            return CheckResult(id="steps_done", status="failed", summary="chưa khai các bước (plan_steps)")
        return CheckResult(id="steps_done", status="skipped", summary="không có bước")
    # a step that only calls stage_complete cannot be done before this check runs
    left = [s.text for s in steps if not s.done and not FINISH_STEP.match(s.text)]
    if left:
        return CheckResult(id="steps_done", status="failed", summary=f"còn {len(left)} bước chưa xong: {left[0][:80]}")
    return CheckResult(id="steps_done", status="passed", summary=f"{len(steps)}/{len(steps)} bước xong")


async def check_tests_changed(ctx: CheckContext) -> CheckResult:
    if ctx.workspace is None or not (ctx.workspace / ".git").exists():
        return CheckResult(id="tests_changed", status="skipped", summary="không phải git worktree")
    base = ctx.project.main_branch if ctx.project else "main"
    files = await changed_files(ctx.workspace, base)
    if not files:
        return CheckResult(id="tests_changed", status="failed", summary="chưa có thay đổi nào so với " + base)
    globs = (ctx.project.profile.get("test_glob") if ctx.project else None) or DEFAULT_TEST_GLOBS
    tests = [f for f in files if is_test(f, globs)]
    if not tests:
        return CheckResult(id="tests_changed", status="failed", summary=f"{len(files)} file đổi nhưng không có file test nào", data={"files": files[:50]})
    return CheckResult(id="tests_changed", status="passed", summary=f"{len(tests)} file test trong {len(files)} file đổi", data={"tests": tests[:50]})


def is_test(path: str, globs: list[str]) -> bool:
    p = "/" + path.replace("\\", "/").lstrip("/")
    for glob in globs:
        pat = glob.replace("\\", "/")
        if pat.startswith("**/"):
            pat = "*/" + pat[3:]
        elif not pat.startswith(("*", "/")):
            pat = "*/" + pat
        if fnmatch.fnmatch(p, pat):
            return True
    return False


async def changed_files(workspace: Path, base: str) -> list[str]:
    files: set[str] = set()
    for args in (["diff", "--name-only", f"{base}...HEAD"], ["diff", "--name-only", "HEAD"], ["ls-files", "--others", "--exclude-standard"]):
        proc = await asyncio.create_subprocess_exec(
            "git", "-C", str(workspace), *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        out, _ = await proc.communicate()
        if proc.returncode == 0:
            files |= {line.strip() for line in out.decode("utf-8", "replace").splitlines() if line.strip()}
    return sorted(files)


async def check_pr_linked(ctx: CheckContext) -> CheckResult:
    if ctx.ticket.pr_url:
        return CheckResult(id="pr_linked", status="passed", summary=ctx.ticket.pr_url)
    from .atlassian import has_code_host

    local = not await has_code_host(ctx.office, ctx.office.sourcehub.scope(ctx.ticket))
    if local and ctx.workspace is not None and (ctx.workspace / ".git").exists():
        # A repo without a code host is reviewed on this machine: the ticket's branch is what people merge.
        base = ctx.project.main_branch if ctx.project else "main"
        _code, branch, _ = await run_argv(["git", "rev-parse", "--abbrev-ref", "HEAD"], ctx.workspace, timeout=30)
        code, count, _ = await run_argv(["git", "rev-list", "--count", f"{base}..HEAD"], ctx.workspace, timeout=30)
        _code, dirty, _ = await run_argv(["git", "status", "--porcelain"], ctx.workspace, timeout=30)
        if code == 0 and count.strip().isdigit() and int(count.strip()) > 0 and not dirty.strip():
            return CheckResult(
                id="pr_linked", status="passed", summary=f"nhánh local {branch.strip()} ({count.strip()} commit) chờ người review và merge",
                data={"branch": branch.strip(), "base": base},
            )
        reason = "còn thay đổi chưa commit" if dirty.strip() else f"nhánh chưa có commit nào so với {base}"
        return CheckResult(id="pr_linked", status="failed", summary=f"chưa có PR và {reason}")
    return CheckResult(id="pr_linked", status="failed", summary="chưa có link PR (pr_link)")


async def check_main_synced(ctx: CheckContext) -> CheckResult:
    """Bring the ticket's branch up to date with the local main branch before the build stage's other checks (SI-21).

    The one check with a side effect: when main has commits the branch lacks and the worktree is clean, it merges
    main into the branch (a merge commit in the ticket's worktree; main itself is only read, nothing is fetched).
    A failed merge is aborted, so on failure HEAD and the worktree are as they were. A detached HEAD is never merged
    into: the merge commit would be on no branch (SI-30)."""
    ws = ctx.workspace
    if ws is None or not (ws / ".git").exists():
        return CheckResult(id="main_synced", status="skipped", summary="không phải git worktree")
    if ctx.project is None:
        return CheckResult(id="main_synced", status="skipped", summary="ticket không thuộc dự án nào nên không biết nhánh chính")
    main = ctx.project.main_branch
    code, out, _ = await run_argv(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{main}"], ws, timeout=30)
    if code != 0:
        return CheckResult(id="main_synced", status="skipped", summary=f"repo không có nhánh chính {main}")
    main_sha = out.strip()
    code, out, _ = await run_argv(["git", "symbolic-ref", "-q", "--short", "HEAD"], ws, timeout=30)
    branch = out.strip() if code == 0 else None  # None: HEAD is detached
    if branch == main:
        return CheckResult(id="main_synced", status="skipped", summary=f"đang làm trên chính nhánh {main}")
    code, out, _ = await run_argv(["git", "merge-base", "--is-ancestor", main_sha, "HEAD"], ws, timeout=60)
    if code == 0:
        await _record_sync(ctx, main, main_sha)
        return CheckResult(id="main_synced", status="passed", summary=f"nhánh đã có mọi commit của {main} ({main_sha[:7]})",
                           data={"main": main, "main_sha": main_sha})
    if code != 1:
        return CheckResult(id="main_synced", status="failed", summary=f"không so được nhánh với {main}: {out.strip()[-300:]}")
    if branch is None:
        head = (await run_argv(["git", "rev-parse", "--short", "HEAD"], ws, timeout=30))[1].strip()
        return CheckResult(
            id="main_synced", status="failed",
            summary=f"worktree đang ở HEAD detached ({head}) nên office không merge {main} vào được. "
                    "Hãy `git switch <nhánh của ticket>` rồi gọi stage_complete lại.",
            data={"main": main, "main_sha": main_sha, "detached": head},
        )
    dirty = (await run_argv(["git", "status", "--porcelain"], ws, timeout=30))[1].strip()
    if dirty:
        return CheckResult(
            id="main_synced", status="failed",
            summary=f"{main} có commit mới nhưng worktree còn thay đổi chưa commit: hãy commit trước rồi gọi stage_complete lại "
                    f"(office sẽ merge {main} vào nhánh). Chưa commit: {' '.join(dirty.split())[:200]}",
        )
    identity = [] if (await run_argv(["git", "config", "user.email"], ws, timeout=30))[0] == 0 else IDENTITY
    message = f"Merge {main} into {branch} ({ctx.ticket.key})"
    code, out, _ = await run_argv(["git", *identity, "merge", "--no-ff", "--no-edit", "-m", message, main_sha], ws, timeout=300)
    if code != 0:
        files = (await run_argv(["git", "diff", "--name-only", "--diff-filter=U"], ws, timeout=30))[1].split()
        await run_argv(["git", "merge", "--abort"], ws, timeout=60)
        why = merge_failure(files, out)
        if files:
            summary = (f"merge {main} ({main_sha[:7]}) vào nhánh bị {why}. Office đã huỷ merge, nhánh giữ nguyên. "
                       f"Hãy chạy `git merge {main}`, giải quyết conflict, commit, rồi gọi stage_complete lại.")
        else:
            summary = (f"merge {main} ({main_sha[:7]}) vào nhánh {why}. Office đã huỷ merge, nhánh giữ nguyên. "
                       "Xem lỗi git ở trên, sửa nguyên nhân rồi gọi stage_complete lại.")
        return CheckResult(id="main_synced", status="failed", summary=summary,
                           data={"main": main, "main_sha": main_sha, "conflicts": files[:50]})
    merge_sha = (await run_argv(["git", "rev-parse", "HEAD"], ws, timeout=30))[1].strip()
    try:
        await ctx.office.tickets.add_comment(
            ctx.ticket.id, f"🔄 Đã cập nhật nhánh {branch} theo {main} ({main_sha[:7]}), commit merge {merge_sha[:7]}.",
            author_kind="system", author_id=None,
        )
    except Exception:  # the merge is made: a failed note must not fail the check
        log.exception("comment on the main sync of %s", ctx.ticket.key)
    await _record_sync(ctx, main, main_sha)
    return CheckResult(id="main_synced", status="passed", summary=f"đã merge {main} ({main_sha[:7]}) vào nhánh, commit {merge_sha[:7]}",
                       data={"main": main, "main_sha": main_sha, "merge_sha": merge_sha})


async def _record_sync(ctx: CheckContext, main: str, main_sha: str) -> None:
    """Keep the office's one line in the dossier's tests section; written only when it changes. Never raises."""
    tickets = ctx.office.tickets
    try:
        for _ in range(3):  # optimistic revisions, as dossier_update
            doc = await tickets.get_document(ctx.ticket.id, "dossier")
            sections = parse_dossier(doc.body if doc else "")
            current = sections.get(SYNC_SECTION, "")
            updated = set_sync_line(current, sync_line(main, main_sha, date.today().isoformat()))
            if updated == current:
                return
            sections[SYNC_SECTION] = updated
            try:
                await tickets.put_document(ctx.ticket.id, "dossier", render_dossier(sections), author="office",
                                           base_revision=doc.revision if doc else None)
            except OfficeError:
                continue
            return
        log.warning("dossier of %s kept changing: main sync line not written", ctx.ticket.key)
    except Exception:
        log.exception("dossier line of the main sync of %s", ctx.ticket.key)


async def check_automation_saved(ctx: CheckContext) -> CheckResult:
    row = await ctx.office.db.fetchone("SELECT name FROM automations WHERE ticket_id = ? ORDER BY created_at DESC LIMIT 1", (ctx.ticket.id,))
    if not row:
        return CheckResult(id="automation_saved", status="failed", summary="chưa lưu automation (automation_save)")
    return CheckResult(id="automation_saved", status="passed", summary=f"automation {row['name']}")


async def check_gate_notes_addressed(ctx: CheckContext) -> CheckResult:
    """Every binding directive of the ticket (AO-18) has its line "CD-n: <how it was handled>" in the summary."""
    found = await ctx.office.stages.directives(ctx.ticket)
    if not found:
        return CheckResult(id=CD_CHECK, status="passed", summary="không có chỉ dẫn ràng buộc")
    left = unanswered(found, ctx.summary)
    if not left:
        return CheckResult(id=CD_CHECK, status="passed", summary=f"đã trả lời {len(found)} chỉ dẫn ràng buộc")
    by_code = {d.code: d for d in found}
    lines = "\n".join(f'- {c} ({by_code[c].by}, {by_code[c].source}): "{by_code[c].text[:200]}"' for c in left)
    return CheckResult(
        id=CD_CHECK,
        status="failed",
        summary=f'{len(left)} chỉ dẫn ràng buộc chưa trả lời; thêm vào summary một dòng "CD-n: <đã xử lý thế nào>" cho mỗi chỉ dẫn:\n{lines}',
        data={"unanswered": left},
    )


BUILTIN = {
    "outputs": check_outputs,
    CD_CHECK: check_gate_notes_addressed,
    "ac_testable": check_ac_testable,
    "plan_has_ac_map": check_plan_has_ac_map,
    "plan_ac": check_plan_ac,
    "test_design": check_test_design,
    "plan_has_options": check_plan_has_options,
    "steps_done": check_steps_done,
    "tests_changed": check_tests_changed,
    "pr_linked": check_pr_linked,
    "main_synced": check_main_synced,
    "automation_saved": check_automation_saved,
}


# ---- diff-based checks -------------------------------------------------------------------------------------

SECRET_PATTERNS = [
    (re.compile(r"-----BEGIN (RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"), "private key"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AWS access key"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"), "GitHub token"),
    (re.compile(r"\bxox[abpr]-[A-Za-z0-9-]{10,}\b"), "Slack token"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}\b"), "Google API key"),
    (re.compile(r"\bATATT[0-9A-Za-z_\-=]{20,}\b"), "Atlassian API token"),
    (re.compile(r"\bsk-(ant-)?[A-Za-z0-9_\-]{20,}\b"), "API key"),
    (re.compile(r"(?i)\b(password|passwd|secret|api[_-]?key|token)\b\s*[:=]\s*[\"'][^\"'\s]{6,}[\"']"), "hard-coded credential"),
]
LOG_SMELLS = [
    (re.compile(r"\bSystem\.(out|err)\.print"), "System.out/err thay vì logger"),
    (re.compile(r"\bconsole\.log\("), "console.log còn sót"),
    (re.compile(r"\b(log|logger|LOG|LOGGER)\.(trace|debug|info|warn|warning|error)\(\s*f?[\"'][^\"']*[\"']\s*\+"), "nối chuỗi trong log (dùng tham số)"),
    (re.compile(r"(?i)\b(log|logger)\.\w+\(.*\b(password|passwd|token|secret)\b"), "log có thể lộ thông tin nhạy cảm"),
    (re.compile(r"\be\.printStackTrace\(\)"), "printStackTrace thay vì log có ngữ cảnh"),
]
PY_PRINT = re.compile(r"^\s*print\(")


async def merge_base(workspace: Path, base: str) -> str | None:
    proc = await asyncio.create_subprocess_exec(
        "git", "-C", str(workspace), "merge-base", "HEAD", base, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    out, _ = await proc.communicate()
    return out.decode().strip() or None if proc.returncode == 0 else None


async def added_lines(workspace: Path, base: str) -> dict[str, list[tuple[int, str]]]:
    """file → [(line number, text)] added since the merge base (committed, uncommitted and untracked)."""
    start = await merge_base(workspace, base) or "HEAD"
    proc = await asyncio.create_subprocess_exec(
        "git", "-C", str(workspace), "diff", "-U0", "--no-color", "--no-ext-diff", start,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    result: dict[str, list[tuple[int, str]]] = {}
    current: str | None = None
    line_no = 0
    for raw in out.decode("utf-8", "replace").splitlines():
        if raw.startswith("+++ "):
            path = raw[4:].strip()
            current = None if path == "/dev/null" else path.removeprefix("b/")
            continue
        if raw.startswith("@@"):
            m = re.search(r"\+(\d+)(?:,(\d+))?", raw)
            line_no = int(m.group(1)) if m else 0
            continue
        if current and raw.startswith("+") and not raw.startswith("+++"):
            result.setdefault(current, []).append((line_no, raw[1:]))
            line_no += 1
    proc = await asyncio.create_subprocess_exec(
        "git", "-C", str(workspace), "ls-files", "--others", "--exclude-standard", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    out, _ = await proc.communicate()
    for path in out.decode("utf-8", "replace").splitlines():
        file = workspace / path
        if file.is_file() and file.stat().st_size < 2_000_000:
            text = file.read_text(encoding="utf-8", errors="replace")
            result[path] = list(enumerate(text.splitlines(), 1))
    return result


def _git_ctx(ctx: CheckContext) -> tuple[Path, str] | None:
    if ctx.workspace is None or not (ctx.workspace / ".git").exists():
        return None
    return ctx.workspace, (ctx.project.main_branch if ctx.project else "main")


async def check_ac_coverage(ctx: CheckContext) -> CheckResult:
    requirements = ctx.docs.get("requirements", "")
    acs = list(ac_blocks(requirements))
    if not acs:
        return CheckResult(id="ac_coverage", status="skipped", summary="requirements không có AC đánh số")
    tagged = review_ids(requirements)
    review = [a for a in acs if a in tagged]
    tested = [a for a in acs if a not in tagged]
    # an AC [review] needs no test, but the handoff must say how it was checked (also outside a git worktree)
    handoff = ctx.docs.get("handoff", "")
    no_handoff = [a for a in review if handoff_line(handoff, a) is None]
    git = _git_ctx(ctx)
    if git is None and not no_handoff:
        return CheckResult(id="ac_coverage", status="skipped", summary="không phải git worktree")
    missing: list[str] = []
    if git is not None:
        globs = (ctx.project.profile.get("test_glob") if ctx.project else None) or DEFAULT_TEST_GLOBS
        added = await added_lines(*git)
        text = "\n".join(line for f, lines in added.items() if is_test(f, globs) for _, line in lines)
        # "AC-1", "ac1" in test_ac1_total, @DisplayName("AC 1 …"): any non-letter may precede it
        missing = [a for a in tested if not re.search(rf"(?i)(?<![a-z])AC[-_\s]?{a.split('-')[1]}(?!\d)", text)]
    data = {"missing": missing, "no_handoff": no_handoff, "review": review}
    problems = []
    if missing:
        problems.append(f"chưa có test gắn với: {', '.join(missing)} (đặt AC id trong tên/annotation test)")
    if no_handoff:
        problems.append(f"AC [review] chưa có dòng cách kiểm trong handoff: {', '.join(no_handoff)} (thêm dòng có AC id vào bảng AC của handoff)")
    if problems:
        return CheckResult(id="ac_coverage", status="failed", summary="; ".join(problems), data=data)
    summary = f"{len(tested)}/{len(tested)} AC có test"
    if review:
        summary += f", {len(review)} AC kiểm bằng review: {', '.join(review)}"
    return CheckResult(id="ac_coverage", status="passed", summary=summary, data=data)


async def check_ui_evidence(ctx: CheckContext) -> CheckResult:
    """When the change touches UI files (profile ui.paths), every AC [ui] has a screenshot, or a reason it could
    not be taken (environment error recorded by ui_screenshot, or a handoff line "không chụp được: …")."""
    ui = (ctx.project.profile.get("ui") if ctx.project else None) or {}
    paths = [str(p) for p in ui.get("paths") or [] if str(p).strip()] if isinstance(ui, dict) else []
    if not paths:
        return CheckResult(id="ui_evidence", status="skipped", summary="project chưa khai báo giao diện (profile ui.paths)")
    text = ctx.docs.get("requirements") or ctx.docs.get("plan", "")  # the quick workflow has its ACs in the plan
    if not ui_ids(text):
        return CheckResult(id="ui_evidence", status="skipped", summary="không có AC [ui]")
    git = _git_ctx(ctx)
    if git is None:
        return CheckResult(id="ui_evidence", status="skipped", summary="không phải git worktree")
    touched = [f for f in await changed_files(*git) if is_test(f, paths)]
    if not touched:
        return CheckResult(id="ui_evidence", status="skipped", summary="thay đổi không chạm file giao diện")
    items = ui_evidence(text, ctx.docs.get("handoff", ""), await ctx.office.tickets.work_products(ctx.ticket.id))
    missing = [i["id"] for i in items if not i["shots"] and not i["reasons"]]
    warnings = [f"{i['id']}: {'; '.join(i['reasons'])}" for i in items if not i["shots"] and i["reasons"]]
    shot = [i["id"] for i in items if i["shots"]]
    data = {"missing": missing, "warnings": warnings, "shots": shot, "ui_files": touched[:30]}
    if missing:
        return CheckResult(
            id="ui_evidence", status="failed", data=data,
            summary=f"AC [ui] chưa có ảnh: {', '.join(missing)} (chụp bằng ui_screenshot với ac=…; không chụp được thì ghi 'không chụp được: <lý do>' vào handoff)",
        )
    if warnings:
        return CheckResult(id="ui_evidence", status="passed", data=data, summary=f"⚠️ không chụp được ảnh cho {', '.join(w.split(':')[0] for w in warnings)}: {' | '.join(warnings)}"[:600])
    return CheckResult(id="ui_evidence", status="passed", data=data, summary=f"{len(shot)}/{len(items)} AC [ui] có ảnh")


async def check_no_secrets(ctx: CheckContext) -> CheckResult:
    git = _git_ctx(ctx)
    if git is None:
        return CheckResult(id="no_secrets", status="skipped", summary="không phải git worktree")
    found = []
    for path, lines in (await added_lines(*git)).items():
        for no, line in lines:
            for pattern, label in SECRET_PATTERNS:
                if pattern.search(line):
                    found.append(f"{path}:{no} {label}")
    if found:
        return CheckResult(id="no_secrets", status="failed", summary=f"{len(found)} chỗ giống secret: {found[0]}", data={"found": found[:30]})
    return CheckResult(id="no_secrets", status="passed", summary="không thấy secret trong phần thay đổi")


async def check_log_lint(ctx: CheckContext) -> CheckResult:
    git = _git_ctx(ctx)
    if git is None:
        return CheckResult(id="log_lint", status="skipped", summary="không phải git worktree")
    globs = (ctx.project.profile.get("test_glob") if ctx.project else None) or DEFAULT_TEST_GLOBS
    found = []
    for path, lines in (await added_lines(*git)).items():
        if is_test(path, globs):
            continue
        for no, line in lines:
            for pattern, label in LOG_SMELLS:
                if pattern.search(line):
                    found.append(f"{path}:{no} {label}")
            if path.endswith(".py") and PY_PRINT.match(line) and "/scripts/" not in f"/{path}":
                found.append(f"{path}:{no} print() thay vì logging")
    if found:
        return CheckResult(id="log_lint", status="failed", summary=f"{len(found)} chỗ log chưa chuẩn: {found[0]}", data={"found": found[:30]})
    return CheckResult(id="log_lint", status="passed", summary="log trong phần thay đổi đạt chuẩn")


def parse_coverage(kind: str, text: str, root: Path) -> dict[str, dict[int, bool]]:
    """file (relative, posix) → {line: covered} from an lcov, cobertura or jacoco report."""
    out: dict[str, dict[int, bool]] = {}
    if kind == "lcov":
        current = None
        for line in text.splitlines():
            if line.startswith("SF:"):
                path = Path(line[3:].strip())
                with contextlib.suppress(ValueError):
                    path = path.resolve().relative_to(root.resolve()) if path.is_absolute() else path
                current = path.as_posix()
                out.setdefault(current, {})
            elif line.startswith("DA:") and current:
                no, hits = line[3:].split(",")[:2]
                out[current][int(no)] = int(hits) > 0
        return out
    import xml.etree.ElementTree as ET

    tree = ET.fromstring(text)
    if kind == "jacoco":
        for package in tree.iter("package"):
            pkg = package.get("name", "")
            for source in package.iter("sourcefile"):
                name = f"{pkg}/{source.get('name')}".strip("/")
                out[name] = {int(ln.get("nr", 0)): int(ln.get("ci", 0)) > 0 for ln in source.iter("line")}
        return out
    for cls in tree.iter("class"):  # cobertura
        name = cls.get("filename", "")
        lines = out.setdefault(name, {})
        for ln in cls.iter("line"):
            lines[int(ln.get("number", 0))] = int(ln.get("hits", 0)) > 0
    return out


REPORT_MTIME_SLACK_S = 2.0  # file systems with coarse mtimes (FAT: 2s) must not make a fresh report look old


async def check_coverage_changed_lines(ctx: CheckContext) -> CheckResult:
    git = _git_ctx(ctx)
    spec = (ctx.project.profile.get("coverage") if ctx.project else None) or {}
    if git is None or not spec.get("path"):
        return CheckResult(id="coverage_changed_lines", status="skipped", summary="project chưa khai báo coverage report (profile.coverage)")
    report = git[0] / spec["path"]
    if not report.is_file():
        return CheckResult(id="coverage_changed_lines", status="failed", summary=f"không thấy báo cáo coverage {spec['path']} (chạy test có coverage trước)")
    if ctx.test_started is not None and report.stat().st_mtime < ctx.test_started - REPORT_MTIME_SLACK_S:
        # repo:test of this round did not write it (it failed before the report): the numbers are from an older run
        return CheckResult(
            id="coverage_changed_lines", status="skipped", summary=f"báo cáo coverage {spec['path']} cũ hơn lần chạy test vừa rồi (lệnh test không ghi lại báo cáo)"
        )
    coverage = parse_coverage(str(spec.get("kind") or "lcov"), report.read_text(encoding="utf-8", errors="replace"), git[0])
    minimum = float(spec.get("min") or 80)
    total = covered = 0
    for path, lines in (await added_lines(*git)).items():
        known = next((v for k, v in coverage.items() if path.endswith(k) or k.endswith(path)), None)
        if not known:
            continue
        for no, _ in lines:
            if no in known:
                total += 1
                covered += known[no]
    if total == 0:
        return CheckResult(id="coverage_changed_lines", status="skipped", summary="không có dòng code thay đổi nằm trong báo cáo coverage")
    pct = 100.0 * covered / total
    status = "passed" if pct >= minimum else "failed"
    return CheckResult(id="coverage_changed_lines", status=status, summary=f"{pct:.0f}% dòng thay đổi được test ({covered}/{total}, cần ≥ {minimum:.0f}%)", data={"pct": pct})


async def _mutant_files(workspace: Path, base: str) -> dict[str, str] | None:
    """path → A/M/D of what the branch changed since `base` (a rename is a delete and an add), None when git fails."""
    code, out, _ = await run_argv(["git", "diff", "--name-status", "--no-renames", "-z", f"{base}...HEAD"], workspace, timeout=60)
    if code != 0:
        return None
    parts = out.split("\0")
    return {path: kind[:1] for kind, path in zip(parts[0::2], parts[1::2], strict=False) if kind and path}


def no_red_reason(handoff: str) -> str | None:
    """The reason of a handoff line "không cần test đỏ: <lý do>", None when there is no such line or its reason is empty."""
    for m in NO_RED.finditer(handoff):
        reason = re.sub(r"[\s*]+$", "", m.group(1)).strip()
        if reason and not re.fullmatch(r"<[^>]*>", reason):  # the prompt's own "<lý do>" is no reason
            return reason[:NO_RED_REASON_MAX]
    return None


async def _make_mutant(scratch: Path, base: str, main: str, code_files: dict[str, str]) -> str:
    """Put the changed code files of the scratch worktree back to the merge base; why it failed, "" when it did not."""
    for path, kind in code_files.items():
        if kind == "A":
            try:
                (scratch / path).unlink(missing_ok=True)  # not there at the merge base
            except OSError as exc:
                return f"không xoá được {path}: {exc}"
            continue
        put, out, _ = await run_argv(["git", "checkout", base, "--", path], scratch, timeout=60)
        if put != 0:
            return f"không đặt được {path} về điểm chung với {main}: {out.strip()[-150:]}"
    return ""


def _ran(plan: test_scope.Plan) -> str:
    """The test files a run took, for its summary: the names, or the plan's words for the whole suite."""
    if not plan.tests:
        return plan.note
    names = ", ".join(plan.tests[:MUTANT_TESTS_NAMED])
    more = f" và {len(plan.tests) - MUTANT_TESTS_NAMED} file khác" if len(plan.tests) > MUTANT_TESTS_NAMED else ""
    return f"{len(plan.tests)} file test: {names}{more}"


async def check_tests_catch_change(ctx: CheckContext) -> CheckResult:
    """One mutant, no library: in a scratch worktree at HEAD, put the files the branch changed (not the tests) back to
    the merge base and run the tests the change needs once. A red run proves the tests look at the change; a green run
    means they pass without it (SELF-9). The ticket's worktree is never touched: people, the AI and the code index keep
    reading it while the tests run (AO-19)."""
    cid = "tests_catch_change"

    def skip(why: str) -> CheckResult:
        return CheckResult(id=cid, status="skipped", summary=why)

    git = _git_ctx(ctx)
    if git is None:
        return skip("không phải git worktree")
    ws, main = git
    profile = ctx.project.profile if ctx.project else {}
    argv_list = command_list(profile, "test")
    if not argv_list:
        return skip("project chưa khai báo lệnh test (profile.test)")
    test_result = next((r for r in ctx.results if r.id == "repo:test"), None)
    if test_result is None or test_result.status != "passed":
        return skip("repo:test của vòng này chưa qua nên chưa có gì để so")
    head, clean = await git_state(ws)
    if not head:
        return skip("không đọc được HEAD của worktree")
    if not clean:
        return skip("cây làm việc chưa sạch (còn thay đổi chưa commit): commit trước, office không tự commit hay stash")
    base = await merge_base(ws, main)
    changes = await _mutant_files(ws, base) if base else None
    if not base or changes is None:
        return skip(f"không tìm được điểm chung với nhánh {main}")
    globs = profile.get("test_glob") or DEFAULT_TEST_GLOBS
    code_files = {f: k for f, k in changes.items() if not is_test(f, globs)}
    if not any(is_test(f, globs) for f in changes):
        return skip("diff không có file test")
    if not code_files:
        return skip("diff không có file code ngoài test")
    timeout = float(profile.get("timeouts", {}).get("test", 900)) if isinstance(profile.get("timeouts"), dict) else 900.0
    runner = ctx.office.stages.checks
    env = runner._env(ctx)
    plan = await test_plan(ctx, argv_list)  # chosen in the ticket's worktree: the same commit as the scratch one
    ran = f" · chạy {_ran(plan)}"
    scratch = ctx.office.settings.workspaces_dir / f"{MUTANT_PREFIX}{ctx.ticket.key}"
    await drop_worktree(ws, scratch)  # left over by an office that stopped mid-check
    scratch.parent.mkdir(parents=True, exist_ok=True)
    made, out, _ = await run_argv(["git", "worktree", "add", "--detach", str(scratch), head], ws, timeout=120)
    if made != 0:
        await drop_worktree(ws, scratch)
        return CheckResult(id=cid, status="failed", summary=f"không tạo được worktree tạm để thử bỏ phần code thay đổi: {out.strip()[-200:]}")
    outputs: list[str] = []
    code = 0
    problem = ""  # why the mutant could not be made or run: the verdict would be about the wrong tree
    try:
        for argv in command_list(profile, "setup"):  # a fresh worktree has no dependencies yet (BR-1)
            done, out, secs = await run_argv(argv, scratch, timeout=timeout, env=env)
            outputs.append(f"$ {' '.join(argv)}\n{out}\n(exit {done}, {secs:.0f}s)")
            if done != 0:
                problem = f"lệnh setup `{' '.join(argv)[:80]}` lỗi trong worktree tạm (exit {done})"
                break
        problem = problem or await _make_mutant(scratch, base, main, code_files)
        if not problem:
            for argv in plan.commands:
                code, out, secs = await runner.run_tests(argv, scratch, timeout=timeout, env=env)
                outputs.append(f"$ {' '.join(argv)}\n{out}\n(exit {code}, {secs:.0f}s)")
                if code != 0:  # the first command that does not pass decides
                    break
    except Exception as exc:  # the verdict would be about nothing: reported, and the scratch worktree still goes
        problem = f"lệnh test ném lỗi: {type(exc).__name__}: {exc}"
    finally:
        await drop_worktree(ws, scratch)
    ref = runner._save(ctx, cid, "\n\n".join(outputs))
    if problem:
        return CheckResult(id=cid, status="failed", output_ref=ref, summary=problem, data={"exit": code})
    data: dict[str, Any] = {"exit": code, "files": sorted(code_files)[:50], **plan.data}
    if code in (124, 127):
        what = "hết giờ" if code == 124 else "không chạy được"
        return CheckResult(id=cid, status="skipped", summary=f"lệnh test {what} (exit {code}) trên code cũ nên không cho kết luận{ran}", output_ref=ref, data=data)
    if code != 0:
        data["note"] = "module mới chưa có ở code cũ thì test đỏ vì lỗi import: tín hiệu yếu hơn"
        return CheckResult(id=cid, status="passed", summary=f"test đỏ khi bỏ phần code thay đổi (exit {code}){ran}", output_ref=ref, data=data)
    reason = no_red_reason(ctx.docs.get("handoff", ""))
    if reason:
        return CheckResult(
            id=cid, status="passed", summary=f"⚠️ test vẫn qua khi bỏ phần code thay đổi, handoff miễn: {reason}{ran}", output_ref=ref, data={**data, "exempt": reason}
        )
    return CheckResult(
        id=cid, status="failed", output_ref=ref, data=data,
        summary="test vẫn qua khi bỏ phần code thay đổi: test chưa kiểm phần vừa sửa (thêm assert vào hành vi mới; "
                f"nếu là refactor thuần thì ghi 'không cần test đỏ: <lý do>' vào handoff){ran}",
    )  # fmt: skip


async def check_flaky_rerun(ctx: CheckContext) -> CheckResult:
    argv_list = command_list(ctx.project.profile if ctx.project else {}, "test")
    if not argv_list or ctx.workspace is None:
        return CheckResult(id="flaky_rerun", status="skipped", summary="project chưa khai báo lệnh test")
    runner = ctx.office.stages.checks
    codes = []
    note = ""
    data: dict[str, Any] = {"runs": 2}
    previous = await _build_test_result(ctx)
    if previous is not None:
        head, clean = await git_state(ctx.workspace)
        if head and clean and previous["data"].get("clean") is True and previous["data"]["head"] == head:
            # Same commit, clean tree both times: the build stage's run is the first of the two.
            codes.append(0 if previous["status"] == "passed" else int(previous["data"].get("exit", 1)))
            note = f" (lần 1 là kết quả repo:test của bước Làm, commit {head[:7]})"
            data = {"runs": 1, "reused_head": head}
    plan = await test_plan(ctx, argv_list)
    argv_list = plan.commands
    data = {**data, **plan.data}
    while len(codes) < 2:
        code = 0
        for argv in argv_list:
            code, _out, _secs = await runner.run_tests(argv, ctx.workspace, timeout=1800, env=runner._env(ctx))
            if code:
                break
        codes.append(code)
    if codes[0] != codes[1]:
        return CheckResult(
            id="flaky_rerun", status="failed", summary=f"test cho kết quả khác nhau giữa 2 lần chạy (exit {codes[0]} rồi {codes[1]}): có test flaky{note}", data=data
        )
    if codes[0] != 0:
        return CheckResult(id="flaky_rerun", status="failed", summary=f"test lỗi cả 2 lần (exit {codes[0]}){note}", data=data)
    return CheckResult(id="flaky_rerun", status="passed", summary=f"test ổn định qua 2 lần chạy{note}", data=data)


async def _build_test_result(ctx: CheckContext) -> dict[str, Any] | None:
    """The repo:test result of the ticket's last finished build stage run, when it ran (passed/failed) and knows its commit."""
    runs = [r for r in await ctx.office.stages.runs(ctx.ticket.id) if r.stage == "build" and r.finished_at]
    if not runs:
        return None
    result = next((c for c in runs[-1].checks if c.get("id") == "repo:test"), None)
    if result is None or result.get("status") not in ("passed", "failed") or not (result.get("data") or {}).get("head"):
        return None
    return result


async def check_review_clean(ctx: CheckContext) -> CheckResult:
    return await ctx.office.review.review(ctx)


async def check_kb_noted(ctx: CheckContext) -> CheckResult:
    items = await ctx.office.knowledge.list(ticket_id=ctx.ticket.id)
    if items:
        kinds = sorted({i.kind for i in items})
        return CheckResult(id="kb_noted", status="passed", summary=f"{len(items)} mục kiến thức ({', '.join(kinds)})")
    if re.search(r"(?i)\b(none|không có)\b", ctx.docs.get("kb-draft", "")):
        return CheckResult(id="kb_noted", status="passed", summary="không có kiến thức dùng lại được (đã ghi rõ)")
    return CheckResult(id="kb_noted", status="failed", summary="chưa ghi kiến thức nào (kb_note), hoặc ghi 'none' trong kb-draft nếu thật sự không có")


IMPACT_LIMIT = 15  # things a design does not deal with that one failure lists
GROUNDED_LIMIT = 15


async def check_doc_rules(ctx: CheckContext) -> CheckResult:
    """The stage's documents follow the standard pack and match what they are written from (Doc Core): template,
    coverage, traces, sources that exist and are still what was read, baseline, open questions."""
    findings = await ctx.office.docs.check(ctx.ticket, ctx.stage)
    errors = [f for f in findings if f.status == "open" and f.severity == "error"]
    warnings = [f for f in findings if f.status == "open" and f.severity != "error"]
    accepted = [f for f in findings if f.status == "accepted"]
    data = {"findings": ctx.office.docs.dump(findings)}
    if errors:
        return CheckResult(id="doc_rules", status="failed", summary=f"{len(errors)} điểm chưa đạt:\n{ctx.office.docs.summary(findings)}", data=data)
    note = f"{len(warnings)} cảnh báo, {len(accepted)} điểm đã được chấp nhận" if warnings or accepted else "tài liệu đúng mẫu và khớp"
    return CheckResult(id="doc_rules", status="passed", summary=note, data=data)


async def check_crosscheck_clean(ctx: CheckContext) -> CheckResult:
    return await ctx.office.crosscheck.check(ctx)


async def check_sources_read(ctx: CheckContext) -> CheckResult:
    """Every source the ticket names that the AI must read was read (run activity), skipped with a reason, or
    could not be read (SI-39). External URLs and other teams' tickets are not required. It runs in every stage that
    lists it. In a pack flow the documents the stage is written from count too (the task's spec, the epic's analysis
    and breakdown): each must have been opened in this stage attempt."""
    sources = await ctx.office.sources.list(ctx.ticket) + await ctx.office.sources.basis(ctx.ticket, ctx.stage, ctx.stage_run.id)
    if not sources:
        return CheckResult(id="sources_read", status="skipped", summary="ticket không nhắc nguồn nào")
    unread = [s["display"] for s in sources if s["required"] and s["status"] == "unread"]
    counts: dict[str, int] = {}
    for s in sources:
        counts[s["status"]] = counts.get(s["status"], 0) + 1
    data = {"unread": unread, "counts": counts}
    if unread:
        return CheckResult(
            id="sources_read", status="failed", summary=f"chưa đọc: {', '.join(unread)} (đọc, hoặc source_skip kèm lý do)", data=data
        )
    return CheckResult(id="sources_read", status="passed", summary=f"{len(sources)} nguồn đã xử lý", data=data)


async def check_grounded(ctx: CheckContext) -> CheckResult:
    """What the items of the stage's documents say is in what they cite (no model is asked): names written in
    backticks, numbers with a unit or a comparison, quoted lines. See DocContext.grounding. What could not be looked
    up is said in the summary; a pass means it was looked up."""
    cid = "grounded"
    found = await ctx.office.doccontext.grounding(ctx.ticket, ctx.stage)
    notes = (" Không kiểm được: " + "; ".join(found.notes) + ".") if found.notes else ""
    data = {"findings": ctx.office.docs.dump(found.findings), "checked": found.checked, "notes": found.notes}
    if not found.checked:
        return CheckResult(id=cid, status="skipped", summary="không mục nào của tài liệu có nguồn ghim để đối chiếu." + notes, data=data)
    errors = [f for f in found.findings if f.severity == "error"]
    warnings = [f for f in found.findings if f.severity != "error"]
    listed = "\n".join(f"- {f.rule} · {f.doc} · {f.item}: {f.message}" for f in (errors + warnings)[:GROUNDED_LIMIT])
    more = f"\n- … (còn {len(found.findings) - GROUNDED_LIMIT} mục)" if len(found.findings) > GROUNDED_LIMIT else ""
    if errors:
        return CheckResult(
            id=cid, status="failed", summary=f"{len(errors)} điều tài liệu viết không có trong nguồn ({len(warnings)} cảnh báo):\n{listed}{more}{notes}", data=data
        )
    head = f"{found.checked} mục có nguồn: tên, con số và dòng trích đều có trong nguồn"
    if warnings:
        head = f"{len(warnings)} con số cần xem lại (không chặn):\n{listed}{more}"
    return CheckResult(id=cid, status="passed", summary=head + notes, data=data)


async def check_impact_covered(ctx: CheckContext) -> CheckResult:
    """A document that changes code deals with what depends on that code. For every place its `C` items cite, the code
    graph is asked who calls it and which endpoints, topics and tables are reached from there; each of them must be
    named somewhere in the document (changed too, or said to be unaffected). The AI must also have asked the graph
    itself (code_impact / code_refs) in this stage attempt. Skipped, with the reason, when there is nothing to look
    up or the graph cannot be read: never passed without having looked."""
    cid = "impact_covered"
    office, ticket = ctx.office, ctx.ticket
    ds = await office.docs.docset(ticket)
    keys = office.docs.output_keys(ticket, ctx.stage, ds)
    changes = [k for k in sorted(keys) if any(i.kind == CHANGE_KIND for i in ds.docs[k].items)]
    if not changes:
        return CheckResult(id=cid, status="skipped", summary=f"tài liệu của giai đoạn chưa có mục {CHANGE_KIND} nào")
    cited = [
        e for e in await office.docs.evidence(ticket, ds)
        if e.doc in changes and e.category == "code" and not e.error and getattr(ds.docs[e.doc].item(e.item), "kind", "") == CHANGE_KIND
    ]  # fmt: skip
    if not cited:
        return CheckResult(id=cid, status="skipped", summary=f"không mục {CHANGE_KIND} nào trích code đang có (mọi thay đổi đều là phần mới), nên không có gì để dò ảnh hưởng")
    asked = [c for c in await office.sources.stage_calls(ctx.stage_run.id) if c.get("tool") in IMPACT_TOOLS]
    if not asked:
        places = ", ".join(sorted({f"{e.ref.split(':', 1)[-1]}{e.locator}" for e in cited})[:8])
        return CheckResult(
            id=cid, status="failed",
            summary=f"design sửa code đang có ({places}) nhưng lượt này chưa lần nào hỏi đồ thị code: gọi code_impact(targets=[các chỗ design sửa]) "
            "(hoặc code_refs cho từng hàm), rồi ghi vào design mọi nơi gọi, endpoint, topic, bảng bị ảnh hưởng.",
        )  # fmt: skip
    reach = await office.doccontext.reach(ticket, cited)
    if reach.skipped:
        return CheckResult(id=cid, status="skipped", summary=f"không dò được ảnh hưởng: {reach.skipped}")
    text = "\n".join(ds.own[k].body for k in changes)
    missing = [r for r in reach.found if not r.mentioned_in(text)]
    unknown = f" Không dò được (không có ký hiệu trong chỉ mục): {', '.join(reach.unknown[:6])}." if reach.unknown else ""
    data = {"targets": reach.targets, "unknown": reach.unknown, "reached": len(reach.found), "missing": [r.line() for r in missing]}
    if not missing:
        return CheckResult(id=cid, status="passed", summary=f"design đã nhắc tới cả {len(reach.found)} nơi phụ thuộc vào chỗ nó sửa ({len(reach.targets)} chỗ).{unknown}", data=data)
    lines = [
        f"- {KIND_VI.get(r.kind, r.kind)} {r.qualified or r.name} ({r.cite}) dùng tới chỗ design sửa nhưng design không nhắc tới: thêm vào mục Ảnh hưởng "
        f"(xử lý bởi {'/'.join(r.items) or 'C-n'}, hoặc ghi rõ không ảnh hưởng vì sao)"
        for r in missing[:IMPACT_LIMIT]
    ]
    more = f"\n- … và {len(missing) - IMPACT_LIMIT} nơi nữa (code_impact liệt kê đủ)" if len(missing) > IMPACT_LIMIT else ""
    return CheckResult(id=cid, status="failed", summary=f"{len(missing)} nơi phụ thuộc chưa được design nhắc tới:\n" + "\n".join(lines) + more + unknown, data=data)


BUILTIN.update(
    {
        "sources_read": check_sources_read,
        "doc_rules": check_doc_rules,
        "grounded": check_grounded,
        "impact_covered": check_impact_covered,
        "crosscheck_clean": check_crosscheck_clean,
        "kb_noted": check_kb_noted,
        "ac_coverage": check_ac_coverage,
        "ui_evidence": check_ui_evidence,
        "no_secrets": check_no_secrets,
        "log_lint": check_log_lint,
        "coverage_changed_lines": check_coverage_changed_lines,
        "flaky_rerun": check_flaky_rerun,
        "tests_catch_change": check_tests_catch_change,
        "review_clean": check_review_clean,
    }
)
