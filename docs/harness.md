# Harness, not hard-coded rules

Minions runs AI agents on any repository: Python, JavaScript/TypeScript, Go, Rust, Java (Maven and Gradle), .NET,
and others. Code only holds the decisions: which tests to run, whether to compare a red test with main, when a
person must approve. What one language's tools look like, and what a team's rules say, are kept as data that people
can edit without a release.

## How other agent platforms do it

| Platform | What carries the rules and the tools |
|---|---|
| Stripe Minions | Agents run in the same devbox an engineer uses. A *blueprint* chains deterministic steps (lint, push, CI) with agent loops. Rule files are written once in Cursor's format, scoped by folder or glob, and synced so Minions, Cursor and Claude Code read the same files. |
| OpenAI Codex | `AGENTS.md` at the root and in sub-folders: the nearest file wins for files under it. A setup script per environment installs the repo's own tools. |
| Claude Code | `CLAUDE.md` (root and nested), `.claude/rules/*.md` with `paths`, skills loaded on demand, hooks that run the repo's commands after an edit. |
| GitHub Copilot | `.github/copilot-instructions.md` and `.github/instructions/*.instructions.md` with an `applyTo` glob. |
| Uber | One harness serves any model behind one interface; language-specific dev pods were replaced by shared environments, and verification is a layer of the harness. |

The shared idea: **the repository describes itself** (instructions, commands), the platform runs those commands and
reads their results, and every rule is a file scoped to the files it is about.

## What Minions does

### Toolchain packs (`src/minions/templates/toolchains/*.yaml`)

One YAML file per language. It says:

- `detect`: the files at the root of a repo that mean this language (`go.mod`, `Cargo.toml`, `pom.xml` …);
- `suggest`: the setup, test, test_changed and lint commands proposed when a project is added. The **Nhận diện lệnh**
  button of a project in Settings fills empty fields with them; people review them before saving;
- `whole_suite_files`: files every test depends on (a change to them runs the whole suite);
- `test_files`: globs of test files;
- `runners`: for each test runner, whether it takes test files, which files it collects, the regex that names a red
  test in its log and the exit codes that mean "some tests red".

To add a language or change a shipped one for your office, put a YAML file in `<data>/toolchains/` (`~/.minions/toolchains/`).
A file with the id of a shipped pack replaces it. The office reads them at start.

The project's own commands (Settings → project) stay the source of truth. A pack only proposes them and knows how
to read their output. A runner that cannot take a list of test files (go test, cargo test, mvn) runs the whole
suite unless the project declares `test_changed`; `{tests}` is replaced by the test files, `{test_names}` by their
names joined with commas (`-Dtest={test_names}` for Maven).

### Repo rules in the formats agents already read

Saving a project in Settings (or `minions rules import <project>`) turns a repo's instruction files into active guidelines of that project:

| File | Applies to |
|---|---|
| `CLAUDE.md`, `AGENTS.md`, `.github/copilot-instructions.md` at the root | every file |
| `AGENTS.md` / `CLAUDE.md` in a sub-folder | the files of that folder |
| `.cursor/rules/*.mdc` | its `globs`; `alwaysApply` = every file; neither = only on request (not given) |
| `.github/instructions/*.instructions.md` | its `applyTo` |
| `.claude/rules/*.md` | its `paths` |
| `.kiro/steering/*.md` | `inclusion: fileMatch` + `fileMatchPattern`; `manual` is not given |

A rule with globs costs one index line in the prompt; its body is given when the AI first reads or edits a
matching file. A team keeps one set of rule files for all its agents, Minions included.

## What is still Python-specific

- The guard that refuses the whole pytest suite in an agent's shell (`security/policy.py`, AO-49) parses pytest
  commands; other runners are not refused.
- `test_related` ranks tests by Python imports first, then by file names for every language.
- Running a red test again on main (AO-58) needs test ids the runner takes back: pytest and jest/vitest today.
