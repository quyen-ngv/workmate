"""Skills as files (portable SKILL.md format), versioned with git.

    <data>/skills/shared/<skill>/SKILL.md
    <data>/skills/positions/<position>/<skill>/SKILL.md
    <data>/skills/actors/<actor>/<skill>/SKILL.md   (+ sub-skill / reference files next to SKILL.md)

An actor sees shared + its position's + its own skills; a closer scope overrides a same-named skill.
Actors read skills through office tools (server side), so the files never need to be in a workspace.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import unicodedata
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from minions.core.events import EventBus
from minions.domain.errors import NotFound, OfficeError
from minions.domain.knowledge import Skill, SkillRef, SkillScope
from minions.domain.org import Actor, Position
from minions.store.db import Database

log = logging.getLogger(__name__)

NAME = re.compile(r"^[a-z0-9][a-z0-9-]{1,48}$")
FILE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_\-./]{0,80}\.(md|txt|py|json|ya?ml|csv)$")
MAX_BYTES = 100_000


class SkillError(OfficeError):
    code = 422


def slug(text: str) -> str:
    # Vietnamese marks are dropped first ("xử lý" → "xu-ly", not "x-l"); đ has no decomposition, so it is mapped by hand
    plain = unicodedata.normalize("NFKD", text.lower().replace("đ", "d"))
    plain = "".join(char for char in plain if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:48]


ARCHIVE = ".archive"  # <root>/.archive/actors/<AI>/<skill>: never scanned by list()
DRAFTS = ".drafts"  # <root>/.drafts/actors/<AI>/<skill>: proposed after a ticket, not in prompts until confirmed (AO-78)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class SkillService:
    """Skill files plus the lifecycle of the ones an actor wrote (reads, edits, stale, archive, pin).

    Usage is kept in the `skill_usage` table, read through an in-memory copy (`load()`), so the state shown in
    prompts is a synchronous lookup and reading a skill never touches the git folder. Without a database the
    service only stores files and every skill stays active. `now` is injected so tests can move time."""

    def __init__(
        self,
        root: Path,
        bus: EventBus,
        db: Database | None = None,
        *,
        stale_days: int = 14,
        archive_days: int = 30,
        now: Callable[[], datetime] = _utcnow,
    ) -> None:
        self.root = root
        self.bus = bus
        self.db = db
        self.stale_days = stale_days
        self.archive_days = archive_days
        self.now = now
        self._git_ready: bool | None = None
        self._lock = asyncio.Lock()
        self._usage: dict[tuple[str, str, str], dict[str, Any]] = {}

    # ---- usage ----------------------------------------------------------------------------------

    async def load(self) -> None:
        if self.db is None:
            return
        try:
            rows = await self.db.fetchall("SELECT * FROM skill_usage")
        except Exception:
            log.warning("could not read skill usage", exc_info=True)
            return
        self._usage = {(r["scope"], r["owner"], r["name"]): r for r in rows}

    @staticmethod
    def _key(ref: SkillRef) -> tuple[str, str, str]:
        return (ref.scope.value, ref.owner, ref.name)

    def usage(self, ref: SkillRef) -> dict[str, Any] | None:
        return self._usage.get(self._key(ref))

    async def _write(self, sql: str, params: tuple, ref_key: tuple[str, str, str]) -> None:
        """Run one statement, then refresh the cached row. A failure is logged and swallowed: counting must never
        break the tool call that triggered it."""
        if self.db is None:
            return
        try:
            await self.db.execute(sql, params)
            row = await self.db.fetchone("SELECT * FROM skill_usage WHERE scope=? AND owner=? AND name=?", ref_key)
            if row:
                self._usage[ref_key] = row
        except Exception:
            log.warning("could not record skill usage for %s", "/".join(ref_key), exc_info=True)

    async def _relocate(self, sql: str, params: tuple, *, drop: tuple[str, str, str] | None = None) -> bool:
        """Change a row's address in one transaction (optionally dropping another row first) and rebuild the cache.
        False when the database fails: the caller then moves nothing."""
        if self.db is None:
            return False
        try:
            async with self.db.tx() as tx:
                if drop:
                    await tx.execute("DELETE FROM skill_usage WHERE scope=? AND owner=? AND name=?", drop)
                await tx.execute(sql, params)
        except Exception:
            log.warning("could not update skill usage", exc_info=True)
            return False
        await self.load()
        return True

    def _iso(self) -> str:
        return self.now().isoformat(timespec="seconds")

    async def touch_view(self, ref: SkillRef) -> None:
        if ref.scope != SkillScope.ACTOR:
            return
        now = self._iso()
        await self._write(
            "INSERT INTO skill_usage(scope, owner, name, view_count, last_viewed_at, created_at) VALUES(?,?,?,1,?,?) "
            "ON CONFLICT(scope, owner, name) DO UPDATE SET view_count = view_count + 1, last_viewed_at = excluded.last_viewed_at",
            (*self._key(ref), now, now),
            self._key(ref),
        )

    async def touch_patch(self, ref: SkillRef) -> None:
        if ref.scope != SkillScope.ACTOR:
            return
        now = self._iso()
        await self._write(
            "INSERT INTO skill_usage(scope, owner, name, patch_count, last_patched_at, created_at) VALUES(?,?,?,1,?,?) "
            "ON CONFLICT(scope, owner, name) DO UPDATE SET patch_count = patch_count + 1, last_patched_at = excluded.last_patched_at",
            (*self._key(ref), now, now),
            self._key(ref),
        )

    def _last_used(self, row: dict[str, Any]) -> datetime:
        stamps = [datetime.fromisoformat(row[k]) for k in ("last_viewed_at", "last_patched_at", "created_at") if row.get(k)]
        return max(stamps)

    def last_used_at(self, ref: SkillRef) -> str:
        """The day (YYYY-MM-DD) a skill was last read, edited or created; '' when it is not counted."""
        row = self.usage(ref)
        return self._last_used(row).date().isoformat() if row else ""

    def _idle_days(self, row: dict[str, Any]) -> int:
        """Whole days since the last use (rounded down): 14 days and 23 hours is still 14 (BR-4)."""
        return max(0, (self.now() - self._last_used(row)).days)

    def _annotate(self, ref: SkillRef, created_by: str) -> dict[str, Any]:
        """Lifecycle fields of a skill. Only a skill an actor wrote, not pinned, can be stale."""
        if ref.scope != SkillScope.ACTOR:
            return {}
        row = self.usage(ref)
        if not row:
            return {}
        out: dict[str, Any] = {"pinned": bool(row["pinned"]), "view_count": row["view_count"]}
        if row["pinned"]:
            return out
        idle = self._idle_days(row)
        out["idle_days"] = idle
        if self.stale_days > 0 and idle > self.stale_days:
            out["state"] = "stale"
        return out

    def _is_due(self, row: dict[str, Any]) -> bool:
        return self.archive_days > 0 and self._idle_days(row) > self.archive_days

    # ---- paths ----------------------------------------------------------------------------

    def _dir(self, ref: SkillRef) -> Path:
        if not NAME.match(ref.name):
            raise SkillError("Tên skill: chữ thường, số và dấu '-' (2–49 ký tự)")
        if ref.scope == SkillScope.SHARED:
            base = self.root / "shared"
        else:
            if not ref.owner or not re.match(r"^[\w\-]+$", ref.owner, re.UNICODE):
                raise SkillError("Thiếu chủ sở hữu skill")
            base = self.root / ("positions" if ref.scope == SkillScope.POSITION else "actors") / ref.owner
        return base / ref.name

    @staticmethod
    def refs_for(actor: Actor, position: Position) -> list[tuple[SkillScope, str]]:
        return [(SkillScope.SHARED, ""), (SkillScope.POSITION, position.name), (SkillScope.ACTOR, actor.name)]

    # ---- read -----------------------------------------------------------------------------

    def list(self, scope: SkillScope | None = None, owner: str | None = None) -> list[Skill]:
        out: list[Skill] = []
        for sc, base in (
            (SkillScope.SHARED, self.root / "shared"),
            (SkillScope.POSITION, self.root / "positions"),
            (SkillScope.ACTOR, self.root / "actors"),
        ):
            if scope and sc != scope:
                continue
            if not base.exists():
                continue
            owners = [("", base)] if sc == SkillScope.SHARED else [(d.name, d) for d in sorted(base.iterdir()) if d.is_dir()]
            for own, folder in owners:
                if owner is not None and sc != SkillScope.SHARED and own != owner:
                    continue
                for skill_dir in sorted(folder.iterdir()):
                    if (skill_dir / "SKILL.md").exists():
                        out.append(self._load(SkillRef(scope=sc, owner=own, name=skill_dir.name), body=False))
        return out

    def for_actor(self, actor: Actor, position: Position) -> list[Skill]:
        merged: dict[str, Skill] = {}
        for scope, owner in self.refs_for(actor, position):
            for skill in self.list(scope, owner):
                merged[skill.ref.name] = skill  # closer scope wins
        return sorted(merged.values(), key=lambda s: (s.state != "active", s.ref.name))  # stale ones last

    def resolve(self, actor: Actor, position: Position, name: str) -> Skill:
        for scope, owner in reversed(self.refs_for(actor, position)):
            ref = SkillRef(scope=scope, owner=owner, name=name)
            if (self._dir(ref) / "SKILL.md").exists():
                return self._load(ref)
        raise NotFound(f"Skill '{name}' not found")

    def exists(self, ref: SkillRef) -> bool:
        return (self._dir(ref) / "SKILL.md").exists()

    def get(self, ref: SkillRef) -> Skill:
        if not (self._dir(ref) / "SKILL.md").exists():
            raise NotFound(f"Skill '{ref.name}' not found")
        return self._load(ref)

    def read_file(self, ref: SkillRef, path: str) -> str:
        target = self._file(ref, path)
        if not target.exists():
            raise NotFound(f"File '{path}' not found in skill '{ref.name}'")
        return target.read_text(encoding="utf-8")

    def _load(self, ref: SkillRef, *, body: bool = True, folder: Path | None = None) -> Skill:
        folder = folder or self._dir(ref)
        meta, text = split_front_matter((folder / "SKILL.md").read_text(encoding="utf-8"))
        files = sorted(
            str(p.relative_to(folder)).replace("\\", "/") for p in folder.rglob("*") if p.is_file() and p.name != "SKILL.md"
        )
        stat = (folder / "SKILL.md").stat()
        created_by = str((meta.get("metadata") or {}).get("created_by", ""))
        return Skill(
            ref=ref,
            description=str(meta.get("description", "")),
            body=text if body else "",
            files=files,
            created_by=created_by,
            updated_at=datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(timespec="seconds"),
            **self._annotate(ref, created_by),
        )

    # ---- lifecycle ------------------------------------------------------------------------------

    def archived(self, owner: str | None = None) -> list[Skill]:
        """Skills in the archive (newest first), each with its own name and `archived_at`."""
        out: list[Skill] = []
        for (scope, own, leaf), row in self._usage.items():
            if scope != "archived" or (owner is not None and own != owner):
                continue
            folder = self.root / ARCHIVE / "actors" / own / leaf
            if not (folder / "SKILL.md").exists():
                continue
            ref = SkillRef(scope=SkillScope.ACTOR, owner=own, name=row["orig_name"] or leaf)
            skill = self._load(ref, body=False, folder=folder)
            out.append(skill.model_copy(update={"state": "archived", "archived_at": row["archived_at"] or "", "pinned": False}))
        return sorted(out, key=lambda s: s.archived_at, reverse=True)

    def archived_row(self, owner: str, name: str) -> dict[str, Any] | None:
        """The newest archive entry of this skill name, for `skill_read` to explain why it is gone."""
        rows = [r for (sc, o, _), r in self._usage.items() if sc == "archived" and o == owner and r["orig_name"] == name]
        return max(rows, key=lambda r: r["archived_at"] or "", default=None)

    async def curate(self) -> list[SkillRef]:
        """Archive the actor skills idle longer than `archive_days`. Idempotent; never deletes anything."""
        done: list[SkillRef] = []
        await self.load()  # the CLI pins and restores from another process: judge by what the database says now
        for skill in self.list(SkillScope.ACTOR):
            ref = skill.ref
            row = self.usage(ref)
            if row is None:
                # a skill that predates the table (or was never counted): start its clock now, never archive at once
                now = self._iso()
                await self._write(
                    "INSERT OR IGNORE INTO skill_usage(scope, owner, name, created_at) VALUES(?,?,?,?)", (*self._key(ref), now), self._key(ref)
                )
                continue
            if row["pinned"] or not self._is_due(row):
                continue
            try:
                if await self._archive(skill, row):
                    done.append(ref)
            except OSError:
                log.warning("could not archive skill %s/%s", ref.owner, ref.name, exc_info=True)
        return done

    async def _archive(self, skill: Skill, row: dict[str, Any]) -> bool:
        ref = skill.ref
        idle = int(self._idle_days(row))
        async with self._lock:
            src = self._dir(ref)
            if not (src / "SKILL.md").exists():
                return False
            base = self.root / ARCHIVE / "actors" / ref.owner
            leaf = ref.name
            if (base / leaf).exists():
                leaf = f"{ref.name}-{self.now().strftime('%Y%m%d')}"
                n = 2
                while (base / leaf).exists():
                    leaf = f"{ref.name}-{self.now().strftime('%Y%m%d')}-{n}"
                    n += 1
            base.mkdir(parents=True, exist_ok=True)
            old = self._key(ref)
            # the database first: when it fails nothing has moved, so the skill never ends up in neither place
            if not await self._relocate(
                "UPDATE skill_usage SET scope='archived', name=?, orig_name=?, archived_at=? WHERE scope=? AND owner=? AND name=?",
                (leaf, ref.name, self._iso(), *old),
            ):
                return False
            try:
                shutil.move(str(src), str(base / leaf))
            except OSError:
                await self._relocate(
                    "UPDATE skill_usage SET scope='actor', name=?, orig_name=NULL, archived_at=NULL WHERE scope='archived' AND owner=? AND name=?",
                    (ref.name, ref.owner, leaf),
                )
                raise
            await self._commit(f"office: archive skill actors/{ref.owner}/{ref.name} ({idle} ngày không dùng)", "office")
        self.bus.publish("skill.archived", ref=ref.model_dump(), idle_days=idle, path=f"{ARCHIVE}/actors/{ref.owner}/{leaf}")
        return True

    def find_archived(self, name: str, owner: str | None = None) -> list[Skill]:
        return [s for s in self.archived(owner) if s.ref.name == name]

    async def restore(self, ref: SkillRef, *, author: str = "office") -> Skill:
        """Move an archived skill back. Refuses (422) when a skill now uses the name; nothing is overwritten."""
        await self.load()
        rows = [
            (key, r) for key, r in self._usage.items() if key[0] == "archived" and key[1] == ref.owner and r["orig_name"] == ref.name
        ]
        if not rows:
            raise NotFound(f"Skill '{ref.name}' không có trong kho lưu trữ")
        (_, owner, leaf), row = max(rows, key=lambda kr: kr[1]["archived_at"] or "")
        async with self._lock:
            dest = self._dir(ref)
            if dest.exists():
                raise SkillError(f"Không khôi phục được: đã có skill '{ref.name}'. Đổi tên hoặc xoá skill đó trước")
            src = self.root / ARCHIVE / "actors" / owner / leaf
            if not (src / "SKILL.md").exists():
                raise NotFound(f"Thư mục lưu trữ của '{ref.name}' không còn")
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not await self._relocate(
                "UPDATE skill_usage SET scope='actor', name=?, orig_name=NULL, archived_at=NULL, last_viewed_at=? "
                "WHERE scope='archived' AND owner=? AND name=?",
                (ref.name, self._iso(), owner, leaf),
                drop=self._key(ref),  # a leftover row of the name (its folder is gone) must not block the move back
            ):
                raise SkillError("Không ghi được số đo skill, chưa khôi phục. Thử lại sau")
            try:
                shutil.move(str(src), str(dest))
            except OSError:
                await self._relocate(
                    "UPDATE skill_usage SET scope='archived', name=?, orig_name=?, archived_at=? WHERE scope='actor' AND owner=? AND name=?",
                    (leaf, ref.name, row["archived_at"], owner, ref.name),
                )
                raise
            await self._commit(f"{author}: restore skill actors/{owner}/{ref.name}", author)
        self.bus.publish("skill.restored", ref=ref.model_dump(), by=author)
        return self._load(ref)

    async def pin(self, ref: SkillRef, pinned: bool = True) -> Skill:
        if ref.scope != SkillScope.ACTOR:
            raise SkillError("Chỉ ghim được skill do AI viết (phạm vi actors)")
        self.get(ref)  # NotFound when it does not exist
        now = self._iso()
        await self._write(
            "INSERT INTO skill_usage(scope, owner, name, created_at, pinned) VALUES(?,?,?,?,?) "
            "ON CONFLICT(scope, owner, name) DO UPDATE SET pinned = excluded.pinned",
            (*self._key(ref), now, int(pinned)),
            self._key(ref),
        )
        return self._load(ref)

    def _file(self, ref: SkillRef, path: str) -> Path:
        if not FILE.match(path) or ".." in path.split("/") or path == "SKILL.md":
            raise SkillError("Tên file không hợp lệ (cho phép .md .txt .py .json .yaml .csv, không có '..')")
        folder = self._dir(ref).resolve()
        target = (folder / path).resolve()
        if folder not in target.parents:
            raise SkillError("File phải nằm trong thư mục skill")
        return target

    # ---- write ----------------------------------------------------------------------------

    async def save(
        self,
        ref: SkillRef,
        description: str,
        body: str,
        *,
        author: str,
        context: dict[str, object] | None = None,
        commit: bool = True,
    ) -> Skill:
        description = " ".join(description.split())[:300]
        if not description:
            raise SkillError("Cần mô tả: skill dùng khi nào")
        if len(body.encode()) > MAX_BYTES:
            raise SkillError("Skill quá dài")
        folder = self._dir(ref)
        existing = folder / "SKILL.md"
        created_by = author
        if existing.exists():
            meta, _ = split_front_matter(existing.read_text(encoding="utf-8"))
            created_by = str((meta.get("metadata") or {}).get("created_by") or author)
        front = {"name": ref.name, "description": description, "metadata": {"created_by": created_by, "updated_by": author}}
        async with self._lock:
            folder.mkdir(parents=True, exist_ok=True)
            existing.write_text(
                "---\n" + yaml.safe_dump(front, allow_unicode=True, sort_keys=False) + "---\n\n" + body.strip() + "\n",
                encoding="utf-8",
            )
            if commit:
                await self._commit(f"{author}: save skill {ref.scope.value}/{ref.owner or '-'}/{ref.name}", author)
        await self.touch_patch(ref)
        skill = self._load(ref)
        # context: where it happened (conversation_id / ticket_id), so the notice shows up there
        self.bus.publish("skill.saved", skill=skill.model_dump(), author=author, **(context or {}))
        return skill

    async def save_file(self, ref: SkillRef, path: str, content: str, *, author: str, commit: bool = True) -> Skill:
        if not (self._dir(ref) / "SKILL.md").exists():
            raise NotFound(f"Skill '{ref.name}' not found")
        if len(content.encode()) > MAX_BYTES:
            raise SkillError("File quá lớn")
        target = self._file(ref, path)
        async with self._lock:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            if commit:
                await self._commit(f"{author}: save {ref.name}/{path}", author)
        await self.touch_patch(ref)
        return self._load(ref)

    def _draft_dir(self, ref: SkillRef) -> Path:
        if ref.scope != SkillScope.ACTOR:
            raise SkillError("Chỉ có skill nháp của một AI (phạm vi actors)")
        self._dir(ref)  # checks the name and the owner
        return self.root / DRAFTS / "actors" / ref.owner / ref.name

    async def save_draft(self, ref: SkillRef, description: str, body: str, *, author: str) -> Skill:
        """Write a proposed skill where list() does not look, so no prompt has it until a person confirms it."""
        description = " ".join(description.split())[:300]
        if not description:
            raise SkillError("Cần mô tả: skill dùng khi nào")
        if len(body.encode()) > MAX_BYTES:
            raise SkillError("Skill quá dài")
        folder = self._draft_dir(ref)
        front = {"name": ref.name, "description": description, "metadata": {"created_by": author, "updated_by": author}}
        async with self._lock:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "SKILL.md").write_text(
                "---\n" + yaml.safe_dump(front, allow_unicode=True, sort_keys=False) + "---\n\n" + body.strip() + "\n",
                encoding="utf-8",
            )
        return self._load(ref, folder=folder)

    async def confirm_draft(self, ref: SkillRef, *, author: str) -> Skill:
        """Move a proposed skill among the actor's skills. Refuses (422) when a skill already uses the name; nothing is
        overwritten."""
        async with self._lock:
            src = self._draft_dir(ref)
            if not (src / "SKILL.md").exists():
                raise NotFound(f"Skill nháp '{ref.name}' không còn")
            dest = self._dir(ref)
            if dest.exists():
                raise SkillError(f"Không xác nhận được: đã có skill '{ref.name}'. Đổi tên hoặc xoá skill đó trước")
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dest))
            await self._commit(f"{author}: confirm skill actors/{ref.owner}/{ref.name}", author)
        await self.touch_patch(ref)
        skill = self._load(ref)
        self.bus.publish("skill.saved", skill=skill.model_dump(), author=author)
        return skill

    async def drop_draft(self, ref: SkillRef) -> None:
        async with self._lock:
            shutil.rmtree(self._draft_dir(ref), ignore_errors=True)

    async def delete(self, ref: SkillRef, *, author: str, path: str | None = None) -> None:
        async with self._lock:
            if path:
                self._file(ref, path).unlink(missing_ok=True)
            else:
                folder = self._dir(ref)
                if not folder.exists():
                    raise NotFound(f"Skill '{ref.name}' not found")
                shutil.rmtree(folder)
            await self._commit(f"{author}: delete {ref.name}{'/' + path if path else ''}", author)
        if not path and self.db is not None:
            self._usage.pop(self._key(ref), None)
            try:
                await self.db.execute("DELETE FROM skill_usage WHERE scope=? AND owner=? AND name=?", self._key(ref))
            except Exception:
                log.warning("could not drop skill usage of %s", ref.name, exc_info=True)
        self.bus.publish("skill.deleted", ref=ref.model_dump(), author=author)

    async def commit(self, message: str, author: str) -> None:
        async with self._lock:
            await self._commit(message, author)

    async def _commit(self, message: str, author: str) -> None:
        """Best effort: every change is a git commit so the user can diff and revert."""
        if self._git_ready is None:
            self._git_ready = shutil.which("git") is not None
            if self._git_ready and not (self.root / ".git").exists():
                self.root.mkdir(parents=True, exist_ok=True)
                self._git_ready = (await _git(self.root, "init", "-q"))[0] == 0
        if not self._git_ready:
            return
        await _git(self.root, "add", "-A")
        name = re.sub(r"[^\w .-]", "", author) or "office"
        await _git(
            self.root, "-c", f"user.name={name}", "-c", "user.email=office@minions.local", "commit", "-q", "-m", message
        )


def split_front_matter(text: str) -> tuple[dict, str]:
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            try:
                meta = yaml.safe_load(parts[1]) or {}
            except yaml.YAMLError:
                meta = {}
            return (meta if isinstance(meta, dict) else {}), parts[2].strip()
    return {}, text.strip()


async def _git(cwd: Path, *args: str) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", *args, cwd=str(cwd), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        out, _ = await proc.communicate()
    except OSError as exc:
        log.warning("git unavailable for skills: %s", exc)
        return 1, str(exc)
    return proc.returncode or 0, out.decode("utf-8", "replace")
