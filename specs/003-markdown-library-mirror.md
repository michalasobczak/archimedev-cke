# 003 — Markdown library mirror

## 1. TL;DR

Write every saved procedure to a Markdown file in `library/` as soon as it is saved, and commit and push that directory once an hour, so the library can be read on GitHub without running the server.

## 2. Abstract

**Current state.** Procedures live only in SQLite (`cke_recipes`, `cke_recipe_versions`). They can be read in the UI or exported as one JSON document (`GET /api/cke/library/export`).

**Gap or problem.** `data/` is not committed, so the repository shows the engine but none of the knowledge it produced. Reviewing what the crawl saved requires a running server.

**Rationale for the change.** A derived, deterministic Markdown tree gives a readable library on GitHub, and git history shows how each procedure changed. SQLite stays the only source of truth, so the mirror can always be rebuilt.

**Decision history.** 2026-12-11: the operator asked for procedures as Markdown files in the repository, generated automatically, with a commit and push once an hour. Folders follow the seven fixed domains, not the topic tree, because topics are reused, merged and moved between sessions.

## 3. Objective

**Goals**
- One Markdown file per active procedure, plus a README index per domain and one for the whole library.
- Automatic export while the server runs, without slowing down or stopping the crawl.
- An optional commit of `library/` at most once per configured interval, with an optional push.
- A manual full rebuild: `python3 -m cke export-md`.

**Out of scope**
- Importing Markdown back into SQLite. Edits to the generated files are overwritten.
- Older revisions as files. History is in git and in SQLite.
- Resolving push conflicts. A rejected push is logged and retried at the next interval.

**Success criteria**
- After a checkpoint, the changed procedures appear in `library/` within one poll interval (30 s).
- Exporting an unchanged library writes no file.
- A git sync commits only `library/` and leaves other staged or modified files untouched.

## 4. Artefact Inventory

**System**

| Artefact | State |
|---|---|
| `cke/library_md.py`: rendering, deterministic write, `LibraryMirror` thread, git commit/push | to create |
| `cke/config.py`: `library.export`, `library.dir`, `library.git_interval_s`, `library.push` | to change |
| `cke/__main__.py`: start/stop the mirror in `serve`; new `export-md` command | to change |
| `tests/test_library_md.py` | to create |

**Data**

| Artefact | State |
|---|---|
| `library/README.md`, `library/<domain>/README.md`, `library/<domain>/<id8>-<slug>.md` | to create |
| `data/config.json` with the operator's `library` settings (not committed) | to change |

**Organization**

| Artefact | State |
|---|---|
| Hourly commits `Library: N new, M updated, K removed` on the checked-out branch | to create |

## 5. Functional Domain Changes

**State**
- No new database state. The time of the last git sync is the commit time of the last commit that touched `library/`, so restarts do not reset the hour.

**Rules**
- Only active procedures are written: the current revision of each, without revisions merged into another procedure.
- File path: `<root domain id>/<first 8 characters of the id after its prefix>-<slug of the name>.md`. A renamed procedure moves to a new file and the old one is removed.
- Each file has a YAML front matter (`id`, `revision`, `domain`, `topic`, `status`, `content_hash`) and sections Purpose, When to use, When not to use, Steps, Verification, Limitations, Example, Related procedures, Provenance.
- No timestamps in the output. Files are written atomically and only when their content differs.
- Any `.md` file in the mirror directory that is not part of the export is removed.
- The mirror re-exports only when a cheap signature of the library (revisions, procedures, validation records, domains and topics) changes.
- A git sync runs `git add -A -- library` and `git commit --only -- library`. With `push`, it pushes the current branch to its upstream when it is ahead, which also pushes other local commits on that branch.

**Resilience**
- An export or git error is logged and retried on the next poll. It never stops the crawl or the server.
- Without `git_interval_s`, the mirror only writes files.

**Data**
- Defaults: mirror on, directory `library/` at the repository root, no commit, no push. The operator's `data/config.json` sets `{"library": {"git_interval_s": 3600, "push": true}}`.

## 6. Critical Path

**Goal.** A procedure saved by the crawl reaches GitHub as a Markdown file.

**Minimum scope.** Checkpoint → signature change → export → hourly commit of `library/` → push.

**Order of evidence.**
1. Unit tests with the seed library: rendering, determinism, rename, stale-file removal.
2. Git tests against a temporary repository with a bare remote: only `library/` committed, at most once per interval, push reaches the remote.
3. Live run: the server mirrors the existing library and the first hourly commit appears on `origin/main`.

**Completion condition.** All gates in section 7 pass.

## 7. Control Gates

| Gate | Pass condition | Verification | Blocks | Negative gate |
|---|---|---|---|---|
| Unit | Mirror tests pass | `bash scripts/ci.sh test` (`tests/test_library_md.py`) | Integration | Exporting an unchanged library writes no file |
| Integration | Commit and push in a temporary repository | `GitSyncTest` | Manual | Staged changes outside `library/` stay uncommitted |
| Build | Python compiles | `bash scripts/ci.sh build` | Manual | — |
| Manual | Live server writes `library/` and pushes within an hour | Operator check on GitHub | — | No commit when the library did not change |

## 8. Expected Outcome

**Direct effect.** The library can be browsed on GitHub, grouped by domain and topic.

**Measurable effect.** At most 24 automatic commits a day.

**Side effects.** Automatic commits land on whatever branch is checked out, and the push also publishes other unpushed commits on that branch.

**Rollback.** Set `library.export` to `false` (or remove `git_interval_s`) and restart. The files can be deleted; SQLite is unaffected.

## 9. Additional Information

**Rejected alternatives**
- A commit after every checkpoint or session: too many commits for a crawl that saves every few minutes.
- Folders by topic path: topics are merged and moved, so files would jump between folders.
- A separate branch or worktree for the library: keeps `main` clean but hides the library from the default GitHub view.

**Technical debt**
- Push conflicts are not resolved automatically.

**External dependencies**
- `git` in PATH with push access configured for the repository.

**Sources and questions**
- Open: whether the automatic commits should move to a dedicated branch once code work on `main` becomes frequent.
