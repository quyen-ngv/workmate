"""Checks whose verdict comes from the client's own tool (SonarQube, Jenkins, an MCP server…) through a shared
connection `use: http | mcp | command` (AO-37). They are declared in the project profile under `external_checks`;
each one is the check `ext:<name>`.

The office only reads a result the tool already has: one request, tool call or command with `{branch}`, `{commit}`,
`{pr}` filled in, its answer read as JSON by paths. Secrets stay in the connection. A tool that cannot answer is not
the AI's to fix: its result is marked TOOL_ERROR and a person decides (services/stages.py).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field, ValidationError, field_validator, model_validator

from mimions.adapters.generic.command import check_argv
from mimions.adapters.generic.common import Strict, as_text, check_path, check_plain_headers, fill, pick
from mimions.adapters.generic.http import HttpRequest
from mimions.ports.connection import ConnectionSpec, ConnectorError

from .check_errors import cut

if TYPE_CHECKING:
    from mimions.app import Office

log = logging.getLogger(__name__)

PREFIX = "ext:"
PROFILE_KEY = "external_checks"
TOOL_ERROR = "tool_error"  # in a result's data: the tool did not answer, nothing for the AI to fix
MAX_ISSUES = 20  # issues the AI gets of one check (AO-37 AC-3)
MAX_CHARS = 4000  # characters of those issues, the "còn N lỗi" line included
NO_ISSUES = "công cụ không trả lỗi chi tiết"
NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
PR_NUMBER = re.compile(r"/(?:pulls?|pull-requests|pullrequests|merge_requests)/(\d+)")
NOT_REPLACEABLE = ("no_secrets",)  # never waived (stages.UNWAIVABLE), so never replaced either
WHAT = {"http": "request", "mcp": "tool", "command": "argv"}


class ExternalRequest(HttpRequest):
    headers: dict[str, str] = Field(default_factory=dict, description="Header không bí mật của yêu cầu này, ví dụ Accept")

    @field_validator("headers")
    @classmethod
    def _headers(cls, value: dict[str, str]) -> dict[str, str]:
        return check_plain_headers(value)


class IssueFields(Strict):
    """Where the parts of one issue are, inside each item of the issue list. Every path is optional."""

    message: str = ""
    file: str = ""
    line: str = ""
    url: str = ""

    @field_validator("message", "file", "line", "url")
    @classmethod
    def _paths(cls, value: str) -> str:
        return check_path(value)


class ExternalCheck(Strict):
    name: str
    connection: str
    request: ExternalRequest | None = None  # use: http
    tool: str = ""  # use: mcp
    args: dict[str, Any] = Field(default_factory=dict)
    argv: list[str] | None = None  # use: command
    status_path: str
    pass_values: list[str] = Field(min_length=1)
    issues_path: str = ""
    issue: IssueFields = Field(default_factory=IssueFields)
    replaces: list[str] = Field(default_factory=list)
    stage: Literal["build", "pr"] = "pr"

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not NAME_RE.fullmatch(value):
            raise ValueError("chỉ gồm chữ thường, số, '-' và '_' (tối đa 40 ký tự), ví dụ sonar")
        return value

    @field_validator("argv", mode="before")
    @classmethod
    def _argv(cls, value: Any) -> Any:
        return None if value is None else check_argv(value, None)

    @field_validator("status_path")
    @classmethod
    def _status_path(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("cần đường dẫn tới trạng thái, ví dụ $.projectStatus.status")
        return check_path(value)

    @field_validator("issues_path")
    @classmethod
    def _issues_path(cls, value: str) -> str:
        return check_path(value)

    @field_validator("pass_values", mode="before")
    @classmethod
    def _pass_values(cls, value: Any) -> Any:
        return [str(v) for v in value] if isinstance(value, list) else value

    @field_validator("replaces")
    @classmethod
    def _replaces(cls, value: list[str]) -> list[str]:
        for check_id in value:
            if check_id in NOT_REPLACEABLE or check_id.startswith(PREFIX):
                raise ValueError(f"không thay được {check_id}")
        return value

    @model_validator(mode="after")
    def _one_call(self) -> ExternalCheck:
        given = [what for what, present in (("request", self.request is not None), ("tool", bool(self.tool)), ("argv", self.argv is not None)) if present]
        if len(given) != 1:
            raise ValueError("khai đúng một trong request / tool / argv (request cho kết nối http, tool cho mcp, argv cho command)")
        return self

    @property
    def check_id(self) -> str:
        return PREFIX + self.name

    @property
    def use(self) -> str:
        """The kind of connection this check calls."""
        if self.request is not None:
            return "http"
        return "mcp" if self.tool else "command"


@dataclass
class Verdict:
    status: str  # passed | failed | skipped
    summary: str
    data: dict[str, Any] = field(default_factory=dict)
    detail: str | None = None  # the issues, for the AI
    output: str = ""  # the tool's answer, kept as the check's log


def parse(profile: dict[str, Any]) -> list[ExternalCheck]:
    """The external checks of a profile. Raises ValueError naming every field to fix."""
    value = profile.get(PROFILE_KEY)
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"profile.{PROFILE_KEY} phải là danh sách check, mỗi check một object")
    checks: list[ExternalCheck] = []
    problems: list[str] = []
    for index, item in enumerate(value):
        try:
            checks.append(ExternalCheck.model_validate(item))
        except ValidationError as exc:
            problems += [f"{_where(index, error['loc'])}: {error['msg']}" for error in exc.errors()]
    names = [check.name for check in checks]
    problems += [f"{PROFILE_KEY}: tên {name} bị khai hai lần" for name in dict.fromkeys(n for n in names if names.count(n) > 1)]
    if problems:
        raise ValueError("; ".join(problems))
    return checks


def _where(index: int, loc: tuple[Any, ...]) -> str:
    path = ".".join(str(part) for part in loc)
    return f"{PROFILE_KEY}[{index}]" + (f".{path}" if path else "")


def checks_of(profile: dict[str, Any]) -> list[ExternalCheck]:
    """The profile's external checks; none when the stored profile is not valid (it is checked when saved)."""
    try:
        return parse(profile)
    except ValueError as exc:
        log.warning("profile has invalid external checks: %s", exc)
        return []


def stage_ids(profile: dict[str, Any], stage_id: str) -> list[str]:
    """The ids of the external checks that run at this stage."""
    return [check.check_id for check in checks_of(profile) if check.stage == stage_id]


def pr_number(pr_url: str | None) -> str:
    """The number of a pull request from its link (GitHub, Bitbucket, GitLab), "" when there is none."""
    found = PR_NUMBER.search(pr_url or "")
    return found.group(1) if found else ""


async def connection_of(office: Office, check: ExternalCheck) -> ConnectionSpec | None:
    """The check's connection when it is configured and enabled."""
    spec = await office.connections.get(check.connection)
    return spec if spec is not None and spec.enabled else None


def not_configured(check: ExternalCheck) -> Verdict:
    return Verdict("skipped", f"kết nối «{check.connection}» chưa được cấu hình (hoặc đang tắt)")


def tool_error(check: ExternalCheck, reason: str, **data: Any) -> Verdict:
    """The tool (or the way to it) failed: a person decides, the AI is not asked to fix it."""
    return Verdict("failed", f"công cụ của {check.connection} không trả lời được: {reason}", data={TOOL_ERROR: True, "connection": check.connection, **data})


async def ask(office: Office, check: ExternalCheck, spec: ConnectionSpec, values: dict[str, str]) -> Verdict:
    """Ask the tool once and read its verdict. Every text that leaves here went through the office's redaction."""
    for name, secret in office.connections.secret(spec).items():
        if name != "username":
            office.redact.register(secret)
    if spec.use != check.use:
        return tool_error(check, f"kết nối là use: {spec.use} nhưng check khai {WHAT[check.use]} (dùng {WHAT.get(spec.use, '?')})")
    try:
        adapter = await office.connections.adapter(spec.id)
        raw, data = await _call(adapter, check, values)
    except ConnectorError as exc:
        log.warning("external check %s: connection %s failed (%s)", check.check_id, spec.id, exc.kind)
        return tool_error(check, office.redact(str(exc)), kind=exc.kind)
    verdict = read(check, data, office.redact)
    verdict.output = office.redact(raw)
    return verdict


async def _call(adapter: Any, check: ExternalCheck, values: dict[str, str]) -> tuple[str, Any]:
    if check.request is not None:
        return await adapter.ask(check.request, values, check.request.headers)
    if check.tool:
        return await adapter.ask(check.tool, fill(check.args, values))
    return await adapter.ask(fill(check.argv, values))


def read(check: ExternalCheck, data: Any, redact: Callable[[str], str]) -> Verdict:
    """The verdict in the tool's answer (`data`: the answer as JSON, None when it is not JSON)."""
    if data is None:
        return tool_error(check, "câu trả lời không phải JSON")
    status = pick(data, check.status_path)
    if status is None or isinstance(status, dict | list):
        return tool_error(check, f"không thấy trạng thái tại {check.status_path}")
    said = redact(as_text(status).strip())
    if said in check.pass_values:
        return Verdict("passed", f"{check.connection}: {said}", data={"status": said})
    issues = [{key: redact(value) for key, value in issue.items()} for issue in issues_of(check, data)]
    summary = f"{check.connection}: {said} (qua khi: {', '.join(check.pass_values)}), {len(issues)} lỗi"
    return Verdict("failed", summary, data={"status": said, "issues": issues[:MAX_ISSUES], "total": len(issues)}, detail=render(issues))


def issues_of(check: ExternalCheck, data: Any) -> list[dict[str, str]]:
    """The issues of the answer, each {message, file, line, url} (empty strings for what the tool does not give)."""
    found = pick(data, check.issues_path) if check.issues_path else None
    if not isinstance(found, list):
        return []
    paths = check.issue.model_dump()
    issues = []
    for item in found:
        if isinstance(item, dict):
            issues.append({key: as_text(pick(item, path)).strip() if path else "" for key, path in paths.items()})
        else:
            issues.append({"message": as_text(item).strip(), "file": "", "line": "", "url": ""})
    return issues


def render(issues: list[dict[str, str]]) -> str:
    """At most MAX_ISSUES issues in MAX_CHARS characters, one line each, then "còn N lỗi" for the rest."""
    if not issues:
        return NO_ISSUES
    shown = issues[:MAX_ISSUES]
    left = len(issues) - len(shown)
    tail = f"còn {left} lỗi" if left else ""
    room = MAX_CHARS - (len(tail) + 1 if tail else 0)
    each = room // len(shown) - 1  # every line ends with a line break but the last
    lines = [cut(_line(issue), each) for issue in shown]
    return "\n".join([*lines, *([tail] if tail else [])])


def _line(issue: dict[str, str]) -> str:
    place = issue["file"] + (f":{issue['line']}" if issue["file"] and issue["line"] else "")
    message = " ".join(issue["message"].split()) or "(không có thông báo)"
    return f"- {place + ' ' if place else ''}{message}" + (f" ({issue['url']})" if issue["url"] else "")
