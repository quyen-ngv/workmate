// The IDE view of a workspace (a project folder or a ticket's worktree): file tree, editor tabs, changes.
// Mounted by team.js into a pane: `mountIde(el, ref, {api, toast, esc})`. Saving sends the sha the text was opened
// with: a file the AI changed meanwhile is a conflict (reopen), never a silent overwrite.

import { icon } from "./icons.js";

// A file with unsaved changes: a dot drawn by CSS (.ide-dirty), named for screen readers.
const DIRTY = '<span class="ide-dirty" role="img" aria-label="chưa lưu" title="chưa lưu"></span>';

export function mountIde(root, ref, { api, toast, esc, titled }) {
  const st = { ref, editable: false, open: new Map(), active: null, expanded: new Set([""]), tree: new Map(), view: "files", changes: null };

  async function loadDir(path) {
    const data = await api(`/api/workspace/tree?ref=${encodeURIComponent(ref)}&path=${encodeURIComponent(path)}`);
    st.editable = data.editable;
    if (data.title && data.title !== st.title) { st.title = data.title; titled?.(data.title); }
    st.tree.set(path, data.entries);
  }

  async function openFile(path, line) {
    if (!st.open.has(path)) {
      const f = await api(`/api/workspace/file?ref=${encodeURIComponent(ref)}&path=${encodeURIComponent(path)}`);
      st.open.set(path, { ...f, draft: f.text ?? "" });
    }
    st.active = path;
    st.view = "files";
    render();
    if (line) goToLine(line);
  }

  // Put the caret at the start of a line and scroll it into view (search results).
  function goToLine(line) {
    const ta = root.querySelector(".ide-editor");
    if (!ta) return;
    const lines = ta.value.split("\n");
    const at = lines.slice(0, line - 1).reduce((n, l) => n + l.length + 1, 0);
    ta.focus();
    ta.setSelectionRange(at, at + (lines[line - 1] || "").length);
    const height = parseFloat(getComputedStyle(ta).lineHeight) || 19;
    ta.scrollTop = Math.max(0, (line - 5) * height);
  }

  async function search(q) {
    st.query = q;
    if (q.trim().length < 2) { st.hits = null; render(); return; }
    st.hits = await api(`/api/workspace/search?ref=${encodeURIComponent(ref)}&q=${encodeURIComponent(q)}`);
    render();
  }

  async function saveActive() {
    const f = st.open.get(st.active);
    if (!f || f.text == null || f.draft === f.text) return;
    try {
      const r = await api("/api/workspace/file", { method: "PUT", body: { ref, path: f.path, text: f.draft, base_sha: f.sha } });
      Object.assign(f, { text: f.draft, sha: r.sha });
      toast(`Đã lưu ${f.path}`);
      render();
    } catch (e) {
      toast(String(e.message || e), true);
    }
  }

  async function reload(path) {
    st.open.delete(path);
    await openFile(path);
  }

  async function showChanges() {
    st.view = "changes";
    st.changes = await api(`/api/workspace/changes?ref=${encodeURIComponent(ref)}`);
    render();
  }

  function treeHtml(path, depth) {
    const items = st.tree.get(path) || [];
    return items.map((e) => {
      const pad = `data-depth="${depth}"`;  // indented in render(): the page's CSP forbids style attributes
      if (e.dir) {
        const open = st.expanded.has(e.path);
        return `<div class="ide-row dir" data-ide-dir="${esc(e.path)}" ${pad}>${icon(open ? "chevron-down" : "chevron-right")} ${esc(e.name)}</div>${open ? treeHtml(e.path, depth + 1) : ""}`;
      }
      const dirty = st.open.get(e.path)?.draft !== st.open.get(e.path)?.text;
      return `<div class="ide-row file${st.active === e.path ? " active" : ""}" data-ide-file="${esc(e.path)}" ${pad}>${esc(e.name)}${dirty ? DIRTY : ""}</div>`;
    }).join("");
  }

  function hitsHtml() {
    const h = st.hits;
    if (!h.hits.length) return `<div class="ide-empty">Không thấy "${esc(st.query)}" (${h.files} file).</div>`;
    return h.hits.map((x) => `<div class="ide-row file ide-hit" data-ide-file="${esc(x.path)}" data-ide-line="${x.line}" title="${esc(x.text)}"><b>${esc(x.path)}:${x.line}</b><div class="ide-hit-text">${esc(x.text)}</div></div>`).join("")
      + (h.truncated ? `<div class="ide-empty">Còn nữa: tìm cụ thể hơn.</div>` : "");
  }

  function editorHtml() {
    const f = st.open.get(st.active);
    if (!f) return `<div class="ide-empty">Chọn một file bên trái.</div>`;
    if (f.too_big) return `<div class="ide-empty">File quá lớn để mở (${f.size} byte).</div>`;
    if (f.binary) return `<div class="ide-empty">File nhị phân: không mở trong trình soạn thảo.</div>`;
    const ro = !st.editable ? " readonly" : "";
    return `<textarea class="ide-editor" spellcheck="false"${ro}>${esc(f.draft)}</textarea>`;
  }

  function diffHtml() {
    const c = st.changes;
    if (!c) return "";
    if (!c.git) return `<div class="ide-empty">Thư mục này không phải git repo.</div>`;
    const files = c.files.map((f) => `<div class="ide-row file" data-ide-file="${esc(f.path)}">${esc(f.path)} <span class="ide-add">+${f.added}</span> <span class="ide-del">-${f.removed}</span>${f.untracked ? " (mới)" : ""}</div>`).join("");
    const lines = (c.diff || "").split("\n").map((l) => {
      const cls = l.startsWith("+") && !l.startsWith("+++") ? "ide-add" : l.startsWith("-") && !l.startsWith("---") ? "ide-del" : l.startsWith("@@") ? "ide-hunk" : "";
      return `<div class="${cls}">${esc(l) || "&nbsp;"}</div>`;
    }).join("");
    return `<div class="ide-changes"><div class="ide-files">${files || '<div class="ide-empty">Chưa có thay đổi.</div>'}</div><pre class="ide-diff">${lines}</pre></div>`;
  }

  // The unsaved marker (a dot) of the open file, on its tab and its tree row, updated in place.
  function marks() {
    const f = st.open.get(st.active);
    if (!f) return;
    const dirty = f.draft !== f.text;
    for (const el of root.querySelectorAll(`[data-ide-tab="${CSS.escape(f.path)}"], .ide-tree [data-ide-file="${CSS.escape(f.path)}"]`)) {
      let dot = el.querySelector(".ide-dirty");
      if (dirty && !dot) {
        const close = el.querySelector(".ide-x");
        if (close) close.insertAdjacentHTML("beforebegin", DIRTY);
        else el.insertAdjacentHTML("beforeend", DIRTY);
      } else if (!dirty && dot) dot.remove();
    }
  }

  function render() {
    const tabs = [...st.open.values()].map((f) => `<button class="ide-tab${f.path === st.active && st.view === "files" ? " active" : ""}" data-ide-tab="${esc(f.path)}">${esc(f.path.split("/").pop())}${f.draft !== f.text ? DIRTY : ""}<span class="ide-x" data-ide-close="${esc(f.path)}">${icon("x-mark")}</span></button>`).join("");
    root.innerHTML = `<div class="ide">
      <div class="ide-tree"><div class="ide-head" title="${esc(ref)}">${esc(st.title || ref)}${st.editable ? "" : ' <span class="chip">chỉ đọc</span>'}</div>
        <input class="ide-search" data-ide-search placeholder="Tìm trong code… (Enter)" value="${esc(st.query || "")}">
        ${st.hits ? hitsHtml() : treeHtml("", 0)}</div>
      <div class="ide-main">
        <div class="ide-tabs">${tabs}<span class="ide-spacer"></span>
          <button class="btn small${st.view === "changes" ? " primary" : ""}" data-ide-changes>Changes</button>
          ${st.editable && st.view === "files" && st.active ? '<button class="btn small" data-ide-save>Lưu (Ctrl+S)</button>' : ""}
          ${st.active && st.view === "files" ? '<button class="btn small" data-ide-reload>Mở lại</button>' : ""}
        </div>
        <div class="ide-body">${st.view === "changes" ? diffHtml() : editorHtml()}</div>
      </div></div>`;
    for (const row of root.querySelectorAll("[data-depth]")) row.style.paddingLeft = `${8 + Number(row.dataset.depth) * 14}px`;
    const ta = root.querySelector(".ide-editor");
    if (ta) {
      ta.addEventListener("input", () => {
        const f = st.open.get(st.active);
        f.draft = ta.value;
        marks();  // only the unsaved markers: redrawing would take the focus from the editor
      });
      ta.addEventListener("keydown", (e) => {
        if ((e.ctrlKey || e.metaKey) && e.key === "s") { e.preventDefault(); saveActive(); }
        if (e.key === "Tab") { e.preventDefault(); ta.setRangeText("    ", ta.selectionStart, ta.selectionEnd, "end"); ta.dispatchEvent(new Event("input")); }
      });
    }
  }

  root.addEventListener("keydown", (e) => {
    if (!e.target.matches("[data-ide-search]")) return;
    if (e.key === "Enter") { e.preventDefault(); search(e.target.value).catch((err) => toast(String(err.message || err), true)); }
    if (e.key === "Escape") { e.target.value = ""; search(""); }
  });

  root.addEventListener("click", async (e) => {
    const t = e.target.closest("[data-ide-dir],[data-ide-file],[data-ide-tab],[data-ide-close],[data-ide-changes],[data-ide-save],[data-ide-reload]");
    if (!t) return;
    try {
      if (t.dataset.ideClose != null) {
        e.stopPropagation();
        const f = st.open.get(t.dataset.ideClose);
        if (f && f.draft !== f.text && !f.closeWarned) { f.closeWarned = true; toast("File chưa lưu: bấm đóng lần nữa để bỏ thay đổi", true); return; }
        st.open.delete(t.dataset.ideClose);
        if (st.active === t.dataset.ideClose) st.active = [...st.open.keys()].pop() || null;
        render();
      } else if (t.dataset.ideDir != null) {
        const p = t.dataset.ideDir;
        if (st.expanded.has(p)) st.expanded.delete(p);
        else { st.expanded.add(p); if (!st.tree.has(p)) await loadDir(p); }
        render();
      } else if (t.dataset.ideFile != null) await openFile(t.dataset.ideFile, Number(t.dataset.ideLine) || 0);
      else if (t.dataset.ideTab != null) { st.active = t.dataset.ideTab; st.view = "files"; render(); }
      else if (t.dataset.ideChanges != null) await showChanges();
      else if (t.dataset.ideSave != null) await saveActive();
      else if (t.dataset.ideReload != null) await reload(st.active);
    } catch (err) {
      toast(String(err.message || err), true);
    }
  });

  const ide = {
    async start() { await loadDir(""); render(); },
    // the office's WebSocket says a file changed (a person saved, or the AI wrote): refresh what is not being edited
    async changed(path, by) {
      const f = st.open.get(path);
      if (f && f.draft === f.text) await reload(path).catch(() => {});
      else if (f && by === "ai") toast(`AI vừa sửa ${path} trong lúc bạn đang sửa: lưu sẽ báo xung đột, bấm "Mở lại" để lấy bản mới`, true);
      if (st.view === "changes") await showChanges().catch(() => {});
    },
    title: () => st.title,
    dirty: () => [...st.open.values()].some((f) => f.draft !== f.text),
  };
  return ide;
}
