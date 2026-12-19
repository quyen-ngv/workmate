"""Resolve what parsing found into graph edges: which symbol a call points to, which file an import names, which class
a base is, and the facts of the extractors.

There is no type information, so every edge says how it was found:
  exact      read from the syntax (an import of a file, a route literal)
  resolved   through an import, the same file or the same class
  heuristic  by name only (a unique name in the repository, `limitService` → class `LimitService`)
A call to something that is not defined in the repository (a builtin, a library) gives no edge.

After a pass that changed a few files only part of the graph is resolved again (`Dirty`): the changed files, the files
with an edge to what the changed and removed files had, and the files whose calls, bases or imports name something
those files defined or stopped defining. Every lookup of `_resolve_call` and of the bases ends on a name the calling
file writes (a segment of a call, a base, an import), so a file that writes none of the changed names resolves to the
same edges. One known difference with a resolve from scratch: two files that define the same qualified name (the
first one by id wins) may swap after one of them is parsed again.
"""

from __future__ import annotations

import json
import posixpath
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from .store import IndexStore

CHUNK = 500  # ids per `IN (...)`
MAX_PREFILTER = 100  # changed names SQLite filters the raw rows by before Python splits them into tokens
TOKEN = re.compile(r"[\w$]+")
PACKAGE_FILES = {"index", "__init__", "mod", "main", "lib"}  # a file named after its folder: the folder is imported
Signature = tuple[str, str, str, str]  # name, qualified, sub_kind, qualified of the parent


@dataclass
class Dirty:
    """What one pass changed, for a partial resolve."""

    files: set[int] = field(default_factory=set)  # ids of the files parsed again
    names: set[str] = field(default_factory=set)  # names whose definitions changed (symbols, modules of added/removed files)
    nodes: set[int] = field(default_factory=set)  # node ids the changed and removed files had before the pass


@dataclass
class FileShape:
    """What other files can see of one file: its module and its symbols."""

    module: str
    symbols: set[Signature]
    nodes: set[int]


def _tokens(text: str) -> list[str]:
    return TOKEN.findall(text)


def _chunks(ids: list[int]) -> list[list[int]]:
    return [ids[i : i + CHUNK] for i in range(0, len(ids), CHUNK)]


def shapes(store: IndexStore, file_ids: list[int]) -> dict[str, FileShape]:
    """path → shape of these files (read before they are dropped, or after they are written)."""
    rows: list[Any] = []
    for part in _chunks(file_ids):
        marks = ",".join("?" * len(part))
        rows += store.all(
            f"SELECT n.id, n.kind, n.sub_kind, n.name, n.qualified, n.parent, n.meta_json, f.path FROM nodes n JOIN files f ON f.id = n.file_id "
            f"WHERE n.file_id IN ({marks}) AND n.kind IN ('file', 'symbol')",
            part,
        )
    qualified = {int(r["id"]): r["qualified"] for r in rows}
    found: dict[str, FileShape] = {}
    for r in rows:
        shape = found.setdefault(r["path"], FileShape("", set(), set()))
        shape.nodes.add(int(r["id"]))
        if r["kind"] == "file":
            shape.module = json.loads(r["meta_json"] or "{}").get("module", "")
        else:
            shape.symbols.add((r["name"], r["qualified"], r["sub_kind"], qualified.get(r["parent"], "")))
    return found


def changed_names(before: dict[str, FileShape], after: dict[str, FileShape]) -> set[str]:
    """Names whose meaning for other files changed: symbols defined, dropped or moved; and the module and path of a
    file that appeared, disappeared or changed its module."""
    names: set[str] = set()
    for path in before.keys() | after.keys():
        old, new = before.get(path), after.get(path)
        if old is None or new is None or old.module != new.module:
            # an import names a module or a path by its last part: `from pkg import mod`, `./dir` for dir/index.ts
            for shape in (old, new):
                if shape is not None:
                    names.update(_tokens(shape.module)[-1:])
            parts = _tokens(path.rsplit(".", 1)[0] if "." in path.rsplit("/", 1)[-1] else path)
            names.update(parts[-2:] if parts and parts[-1] in PACKAGE_FILES else parts[-1:])
        for name, qualified, _, _ in (old.symbols if old else set()) ^ (new.symbols if new else set()):
            names.update(_tokens(name))
            names.update(_tokens(qualified.rsplit(".", 1)[-1]))
    return names


def affected(store: IndexStore, repo_id: int, dirty: Dirty) -> set[int]:
    """The files whose edges a partial resolve rebuilds."""
    found = set(dirty.files)
    for part in _chunks(sorted(dirty.nodes)):
        marks = ",".join("?" * len(part))
        for column in ("dst", "src"):
            found.update(int(r[0]) for r in store.all(f"SELECT DISTINCT file_id FROM edges WHERE {column} IN ({marks})", part) if r[0] is not None)
    names = dirty.names
    if names:
        listed = sorted(names)
        for table, text in (("raw_calls", "name"), ("raw_bases", "base"), ("raw_imports", "module || ' ' || names_json || ' ' || alias_json")):
            # SQLite keeps the rows that hold one of the names somewhere (fast, in C); the tokens decide
            sql = f"SELECT file_id, {text} FROM {table} WHERE repo_id = ?"
            if len(listed) <= MAX_PREFILTER:
                sql += " AND (" + " OR ".join(f"instr({text}, ?) > 0" for _ in listed) + ")"
            for file_id, value in store.conn.execute(sql, (repo_id, *listed) if len(listed) <= MAX_PREFILTER else (repo_id,)):
                if file_id not in found and not names.isdisjoint(TOKEN.findall(value)):
                    found.add(file_id)
    return found

SELF = {"self", "this", "cls", "super"}
CLASS_KINDS = {"class", "interface", "enum", "record"}
CALLABLE = {"function", "method", "class", "interface", "record", "enum"}
MAX_CANDIDATES = 3  # a name with more definitions than this says nothing about which one is called
JS_EXTENSIONS = ("", ".ts", ".tsx", ".js", ".jsx", "/index.ts", "/index.tsx", "/index.js")


def _norm(name: str) -> str:
    return re.sub(r"[_\W]", "", name).lower()


class _Symbols:
    def __init__(self, store: IndexStore, repo_id: int) -> None:
        self.by_qualified: dict[str, int] = {}
        self.by_name: dict[str, list[int]] = defaultdict(list)
        self.by_norm_class: dict[str, list[int]] = defaultdict(list)
        self.info: dict[int, Any] = {}
        self.members: dict[int, dict[str, int]] = defaultdict(dict)  # class id → member name → id
        self.file_node: dict[int, int] = {}
        self.file_module: dict[int, str] = {}
        self.module_file: dict[str, int] = {}  # module name → file id
        self.path_file: dict[str, int] = {}
        self.file_lang: dict[int, str] = {}
        for f in store.all("SELECT id, path, lang FROM files WHERE repo_id = ?", (repo_id,)):
            self.path_file[f["path"]] = int(f["id"])
            self.file_lang[int(f["id"])] = f["lang"]
        for n in store.all("SELECT * FROM nodes WHERE repo_id = ? AND kind IN ('file', 'symbol') ORDER BY id", (repo_id,)):
            nid = int(n["id"])
            self.info[nid] = n
            if n["kind"] == "file":
                self.file_node[int(n["file_id"])] = nid
                module = json.loads(n["meta_json"] or "{}").get("module", "")
                self.file_module[int(n["file_id"])] = module
                if module:
                    self.module_file.setdefault(module, int(n["file_id"]))
                continue
            self.by_qualified.setdefault(n["qualified"], nid)
            self.by_name[n["name"]].append(nid)
            if n["sub_kind"] in CLASS_KINDS:
                self.by_norm_class[_norm(n["name"])].append(nid)
            parent = n["parent"]
            if parent is not None and parent in self.info and self.info[parent]["kind"] == "symbol":
                self.members[int(parent)].setdefault(n["name"], nid)

    def owner_class(self, node_id: int | None) -> int | None:
        while node_id is not None and node_id in self.info:
            n = self.info[node_id]
            if n["kind"] == "symbol" and n["sub_kind"] in CLASS_KINDS:
                return node_id
            node_id = n["parent"]
        return None

    def unique(self, name: str, kinds: set[str]) -> list[int]:
        found = [i for i in self.by_name.get(name, []) if self.info[i]["sub_kind"] in kinds]
        return found if 0 < len(found) <= MAX_CANDIDATES else []


def _import_table(store: IndexStore, repo_id: int, sym: _Symbols, only: str = "") -> tuple[dict[int, dict[str, str]], list[tuple[int, int, int]]]:
    """Per file: local name → qualified name (of a symbol or a module) it was imported as. And the file → file edges."""
    names: dict[int, dict[str, str]] = defaultdict(dict)
    file_edges: list[tuple[int, int, int]] = []
    for r in store.all(f"SELECT * FROM raw_imports WHERE repo_id = ?{only}", (repo_id,)):
        file_id = int(r["file_id"])
        lang = sym.file_lang.get(file_id, "")
        module = r["module"]
        imported = json.loads(r["names_json"])
        alias = json.loads(r["alias_json"])
        if lang == "python":
            module = _py_absolute(module, sym.file_module.get(file_id, ""), _is_init(sym, file_id))
        elif lang in ("javascript", "typescript", "tsx"):
            module = _js_module(module, file_id, sym)
        target = sym.module_file.get(module)
        if target is not None and target != file_id:
            file_edges.append((file_id, target, int(r["line"])))
        table = names[file_id]
        if not imported:
            local = module.rsplit(".", 1)[-1] if lang == "python" else module
            table.setdefault(local, module)
            if lang == "python":
                table.setdefault(module, module)
        for name in imported:
            sep = "." if module else ""
            table[name] = f"{module}{sep}{name}"
            if lang == "python" and f"{module}.{name}" in sym.module_file:  # `from pkg import module`
                sub = sym.module_file[f"{module}.{name}"]
                if sub != file_id:
                    file_edges.append((file_id, sub, int(r["line"])))
        for local, real in alias.items():
            table[local] = f"{module}.{real}" if real in imported and module else real
    return names, file_edges


def _is_init(sym: _Symbols, file_id: int) -> bool:
    node = sym.info.get(sym.file_node.get(file_id, -1))
    return bool(node is not None and node["name"] == "__init__.py")


def _py_absolute(module: str, current: str, is_package: bool) -> str:
    if not module.startswith("."):
        return module
    dots = len(module) - len(module.lstrip("."))
    base = current.split(".") if current else []
    if not is_package:
        base = base[:-1]
    base = base[: len(base) - (dots - 1)] if dots > 1 else base
    rest = module.lstrip(".")
    return ".".join([*base, rest] if rest else base)


def _js_module(module: str, file_id: int, sym: _Symbols) -> str:
    if not module.startswith("."):
        return module
    node = sym.info.get(sym.file_node.get(file_id, -1))
    here = posixpath.dirname(node["qualified"]) if node is not None else ""
    joined = posixpath.normpath(posixpath.join(here, module))
    for ext in JS_EXTENSIONS:
        if joined + ext in sym.path_file:
            return (joined + ext).rsplit(".", 1)[0] if ext else joined
    return joined


def _resolve_call(name: str, caller: int | None, file_id: int, sym: _Symbols, imports: dict[str, str]) -> list[tuple[int, str]]:
    parts = name.split(".")
    last = parts[-1]
    module = sym.file_module.get(file_id, "")
    if len(parts) == 1:
        cls = sym.owner_class(caller)
        if cls is not None and last in sym.members[cls] and sym.file_lang.get(file_id) == "java":
            return [(sym.members[cls][last], "resolved")]  # an unqualified call inside a Java class is a method of it
        for qualified in (f"{module}.{last}", imports.get(last, "")):
            if qualified in sym.by_qualified:
                return [(sym.by_qualified[qualified], "resolved")]
        return [(i, "heuristic") for i in sym.unique(last, CALLABLE)]
    head = parts[0]
    if head in SELF:
        cls = sym.owner_class(caller)
        if cls is not None and len(parts) == 2 and last in sym.members[cls]:
            return [(sym.members[cls][last], "resolved")]
        if len(parts) == 2:
            return [(i, "heuristic") for i in sym.unique(last, {"method"})]
        head, parts = parts[1], parts[1:]  # self.service.check → service.check
    # an imported module or class, then its member: stage.default_templates(), LimitService.check()
    target = imports.get(head) or (f"{module}.{head}" if f"{module}.{head}" in sym.by_qualified else "")
    if target:
        qualified = ".".join([target, *parts[1:]])
        if qualified in sym.by_qualified:
            return [(sym.by_qualified[qualified], "resolved")]
        owner = sym.by_qualified.get(target)
        if owner is not None and last in sym.members[owner]:
            return [(sym.members[owner][last], "resolved")]
    # a variable named after a class: limitService.check(), limit_service.check()
    owner_name = parts[-2] if len(parts) >= 2 else head
    classes = sym.by_norm_class.get(_norm(owner_name), [])
    hits = [sym.members[c][last] for c in classes if last in sym.members[c]]
    if 0 < len(hits) <= MAX_CANDIDATES:
        return [(i, "heuristic") for i in hits]
    # an attribute named after the start of a class name: office.sources.sync() → SourceService.sync
    stem = _norm(owner_name).rstrip("s")
    if len(stem) >= 4:
        hits = [sym.members[c][last] for norm, ids in sym.by_norm_class.items() if norm.startswith(stem) for c in ids if last in sym.members[c]]
        if 0 < len(hits) <= MAX_CANDIDATES:
            return [(i, "heuristic") for i in hits]
    return [(i, "heuristic") for i in sym.unique(last, {"method"})] if len(sym.by_name.get(last, [])) == 1 else []


def resolve(store: IndexStore, repo_id: int, dirty: Dirty | None = None) -> int:
    """Rebuild the edges and fact nodes of the repository (inside the caller's transaction): all of them, or with
    `dirty` only those of the affected files (a resolve from scratch when they are more than half the repository).
    Returns how many files were resolved again."""
    only = ""
    fact_nodes: dict[tuple[str, str], int] = {}
    done: set[tuple[int, int]] = set()
    total = int(store.one("SELECT count(*) FROM files WHERE repo_id = ?", (repo_id,))[0])  # type: ignore[index]
    files = affected(store, repo_id, dirty) if dirty is not None else None
    if files is not None and not files:
        return 0  # a pass that changed no file the graph sees
    if files is not None and len(files) * 2 <= total:
        store.run("CREATE TEMP TABLE IF NOT EXISTS resolve_files (id INTEGER PRIMARY KEY)")
        store.run("DELETE FROM resolve_files")
        store.conn.executemany("INSERT INTO resolve_files(id) VALUES (?)", [(i,) for i in files])
        only = " AND file_id IN (SELECT id FROM resolve_files)"
        store.run(f"DELETE FROM edges WHERE repo_id = ?{only}", (repo_id,))
        # what the other files keep: their fact nodes are shared, their calls from a node of these files are not repeated
        for r in store.all("SELECT id, kind, name FROM nodes WHERE repo_id = ? AND kind NOT IN ('file', 'symbol') ORDER BY id", (repo_id,)):
            fact_nodes.setdefault((r["kind"], r["name"]), int(r["id"]))
        done = {
            (int(r[0]), int(r[1]))
            for r in store.all(f"SELECT src, dst FROM edges WHERE kind = 'calls' AND src IN (SELECT id FROM nodes WHERE repo_id = ?{only})", (repo_id,))
        }
    else:
        store.run("DELETE FROM edges WHERE repo_id = ?", (repo_id,))
        store.run("DELETE FROM nodes WHERE repo_id = ? AND kind NOT IN ('file', 'symbol')", (repo_id,))
        files = None
    sym = _Symbols(store, repo_id)
    imports, file_edges = _import_table(store, repo_id, sym, only)

    def add(src: int, dst: int, kind: str, confidence: str, file_id: int | None, line: int | None, source: str, meta: dict[str, Any] | None = None) -> None:
        store.run(
            "INSERT INTO edges(repo_id, src, dst, kind, confidence, file_id, line, source, meta_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (repo_id, src, dst, kind, confidence, file_id, line, source, json.dumps(meta or {}, ensure_ascii=False)),
        )

    seen: set[tuple[int, int]] = set()
    for src_file, dst_file, line in file_edges:
        if (src_file, dst_file) not in seen and src_file in sym.file_node and dst_file in sym.file_node:
            seen.add((src_file, dst_file))
            add(sym.file_node[src_file], sym.file_node[dst_file], "imports", "exact", src_file, line, "parse")

    for r in store.all(f"SELECT * FROM raw_calls WHERE repo_id = ?{only}", (repo_id,)):
        file_id = int(r["file_id"])
        caller = sym.by_qualified.get(r["caller"]) if r["caller"] else None
        src = caller if caller is not None else sym.file_node.get(file_id)
        if src is None:
            continue
        for dst, confidence in _resolve_call(r["name"], caller, file_id, sym, imports.get(file_id, {})):
            if dst != src and (src, dst) not in done:
                done.add((src, dst))
                add(src, dst, "calls", confidence, file_id, int(r["line"]), "parse")

    for r in store.all(f"SELECT * FROM raw_bases WHERE repo_id = ?{only}", (repo_id,)):
        file_id = int(r["file_id"])
        src = sym.by_qualified.get(r["symbol"])
        if src is None:
            continue
        base = r["base"]
        table = imports.get(file_id, {})
        module = sym.file_module.get(file_id, "")
        qualified = next((q for q in (table.get(base, ""), f"{module}.{base}", ".".join([table.get(base.split(".")[0], ""), *base.split(".")[1:]])) if q in sym.by_qualified), "")
        targets = [(sym.by_qualified[qualified], "resolved")] if qualified else [(i, "heuristic") for i in sym.unique(base.split(".")[-1], CLASS_KINDS)]
        for dst, confidence in targets:
            if dst != src:
                add(src, dst, "extends", confidence, file_id, int(r["line"]), "parse")

    for r in store.all(f"SELECT * FROM raw_facts WHERE repo_id = ?{only}", (repo_id,)):
        fact = json.loads(r["fact_json"])
        file_id = int(r["file_id"])
        key = (fact["node_kind"], fact["name"])
        if key not in fact_nodes:
            cur = store.run(
                "INSERT INTO nodes(repo_id, kind, name, qualified, meta_json) VALUES (?, ?, ?, ?, ?)",
                (repo_id, key[0], key[1], key[1], json.dumps({k: v for k, v in (fact.get("meta") or {}).items() if k in ("library", "broker")})),
            )
            fact_nodes[key] = int(cur.lastrowid or 0)
        src = sym.by_qualified.get(fact.get("symbol") or "") or sym.file_node.get(file_id)
        if src is not None:
            add(src, fact_nodes[key], fact["edge"], fact.get("confidence", "exact"), file_id, int(fact.get("line") or 0), r["extractor"], fact.get("meta"))
    if files is None:
        return total
    # a fact node no edge reaches any more (the last file that named it changed or went away)
    store.run(
        "DELETE FROM nodes WHERE repo_id = ? AND kind NOT IN ('file', 'symbol') AND NOT EXISTS (SELECT 1 FROM edges WHERE edges.dst = nodes.id)",
        (repo_id,),
    )
    return len(files)
