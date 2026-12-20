"""Code hosts (Bitbucket, GitHub…): repositories, files, pull requests, pushed events."""

from __future__ import annotations

from typing import Any, Protocol

from pydantic import BaseModel, Field


class RepoRef(BaseModel):
    connection: str = ""
    slug: str  # "acme/payments"
    default_branch: str = "main"
    url: str = ""


class TreeEntry(BaseModel):
    path: str
    blob_sha: str
    size: int = 0


class ChangedFile(BaseModel):
    path: str
    status: str = "modified"  # added | modified | removed | renamed
    old_path: str | None = None


class CloneAuth(BaseModel):
    url: str  # https clone URL without credentials
    username: str = ""
    password: str = ""  # token; handed to git through the child's environment only, never written to .git/config
    bearer: str = ""  # a token sent as `Authorization: Bearer` instead (Bitbucket Server HTTP access tokens): no user name needed


class PullRequest(BaseModel):
    id: int
    title: str = ""
    state: str = ""  # open | merged | declined
    url: str = ""
    source: str = ""
    destination: str = ""
    author: str = ""
    merged: bool = False
    head_commit: str = ""  # the last commit of the source branch: the one whose CI counts


class CiCheck(BaseModel):
    """One check run, commit status or build of a commit (AO-26)."""

    name: str
    state: str  # passed | failed | running
    description: str = ""
    url: str = ""
    ref: str = ""  # what the adapter needs to read the errors of this check (`ci_errors`); "" when it has none


class PrComment(BaseModel):
    id: int
    author: str = ""
    body: str = ""
    path: str | None = None
    line: int | None = None
    parent_id: int | None = None
    created: str = ""


class WebhookEvent(BaseModel):
    kind: str  # push | pr_opened | pr_updated | pr_merged | pr_declined | pr_comment | ci | other
    repo: str = ""  # slug
    ref: str = ""  # branch
    commit: str = ""
    pr_id: int | None = None
    check: CiCheck | None = None  # kind ci: the one check or build the event is about, when it says (AO-39)
    # what stays the same across runs of that check when its name does not (a Bitbucket build named "shop-ci #88" has
    # the key "shop-ci"); "" = the name
    check_key: str = ""
    raw: dict[str, Any] = Field(default_factory=dict)


class CodeHost(Protocol):
    # ---- read
    async def repos(self, query: str | None = None) -> list[RepoRef]: ...

    async def head(self, repo: RepoRef, branch: str | None = None) -> str: ...

    async def tree(self, repo: RepoRef, at: str) -> list[TreeEntry]: ...

    async def file(self, repo: RepoRef, path: str, at: str) -> bytes: ...

    async def compare(self, repo: RepoRef, base: str, head: str) -> list[ChangedFile]: ...

    async def clone_auth(self, repo: RepoRef) -> CloneAuth | None: ...  # None: cloning is not allowed

    # Where git reaches the repository and with which credential, whatever the `clone` switch says. `write=True` on a
    # read-only connection raises ConnectorError("forbidden"). None: the connection has no credential yet.
    async def git_auth(self, repo: RepoRef, *, write: bool) -> CloneAuth | None: ...

    # The canonical reference of a repository named by its slug, its web link or a clone link (https, ssh, git@host:…).
    # None: the text is not a repository of this connection (another host, another context path, another owner).
    # No request is made and no allow-list is checked.
    def repo_ref(self, text: str) -> RepoRef | None: ...

    # ---- pull requests (create and reply need write)
    async def pr_create(self, repo: RepoRef, source: str, destination: str, title: str, body: str) -> PullRequest: ...

    async def pr_get(self, repo: RepoRef, pr_id: int) -> PullRequest: ...

    async def pr_comments(self, repo: RepoRef, pr_id: int) -> list[PrComment]: ...

    async def pr_reply(self, repo: RepoRef, pr_id: int, text: str, *, parent_id: int | None = None) -> None: ...

    def parse_pr_url(self, url: str) -> tuple[RepoRef, int] | None: ...

    # ---- CI: the checks and builds the host knows for a commit (optional: a host without it has no CI)
    async def ci_checks(self, repo: RepoRef, commit: str) -> list[CiCheck]: ...

    # What went wrong in one failed check, as text (optional: "" or missing when the host tells nothing more)
    async def ci_errors(self, repo: RepoRef, check: CiCheck) -> str: ...

    # ---- events
    def verify_webhook(self, headers: dict[str, str], body: bytes) -> WebhookEvent | None: ...  # None: bad signature
