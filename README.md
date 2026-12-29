# rex-history

Durable session, tab, and pane history + interactive `fzf` picker for [Rex](https://www.superlogical.com/rex).

Rex's built-in Undo Close only keeps closed tabs alive for ~1 minute. `rex-history` polls live Rex sessions every 5 minutes into a bounded SQLite WAL database (`~/.local/state/rex-history/history.db`) and lets you jump to or reopen any **session**, **tab**, or **pane** — complete with split layouts, labels, working directories, and resumed `claude`, `agy` (Antigravity), `codex`, or `pi` sessions.

## Usage

Three symmetric pickers matching Rex's hierarchy:

```sh
rex-history session             # pick a session -> focus live, or restore whole session from last snapshot before close (Ctrl-H: earlier snapshots)
rex-history tab                 # pick a tab (default for bare `rex-history`) -> focus live, or restore whole tab with all splits + agents
rex-history pane                # pick a pane -> focus live, or restore single pane (Ctrl-V: open as right-split in current tab)
```

Helpers:

```sh
rex-history save                # record a snapshot right now
rex-history list [session|tab|pane] [--closed|--live] [-s SESSION] [--json]
rex-history restore <name|id|suffix|#snap> [--no-resume] [--dry-run]
rex-history status              # DB size, retention limits, counts, LaunchAgent status
```

### Keys inside `fzf`

| Key | Action |
|---|---|
| `Enter` | Focus live item, or reopen closed item **and resume its agents** |
| `Ctrl-H` | *(in `session`)* Browse that session's earlier snapshots and restore missing tabs |
| `Ctrl-V` | *(in `pane`)* Reopen closed pane as a right-split beside your current pane |
| `Ctrl-S` | Reopen as **plain shells only** (skip agent resume) |
| `Ctrl-R` | Take a fresh snapshot right now and reload the list |
| `Esc` | Quit |

## Efficiency & OOM Guardrails

- **Per-session snapshots:** changes in one session never trigger snapshots for unrelated sessions, and `agent-usage` ticker updates are deduplicated.
- **No blob loading in lists:** `list` and `fzf` queries select metadata columns only with bounded `LIMIT`; `layout_json`/`state_json` is only loaded for a single previewed or restored item.
- **O(1) bounded transcript reads:** topic extraction reads at most 64 KB head + 64 KB tail (128 KB max RAM) even on 500 MB+ transcripts, and reuses topics already stored in `panes`.
- **Fast `lsof -nP`:** skips DNS/port lookups (~25 ms per fresh `agy` PID) and skips `lsof` completely for non-`agy` panes.
- **Bounded disk + WAL hygiene:** caps at 50 snapshots/session (`REX_HISTORY_MAX_SNAPSHOTS`, always pinning `sessions.last_snapshot_id`), prunes closed items after 90 days (`REX_HISTORY_RETENTION_DAYS`, `0` = forever), and runs incremental vacuum + `wal_checkpoint(TRUNCATE)` on changes.
- **Lockfile guard:** non-blocking `flock` prevents overlapping 5-min `launchd` runs from piling up.

## Native Rex Command Palette UI (`rex.ui.pick`)

Drop [`rex/history.lua`](rex/history.lua) into `~/.config/rex/history.lua` and add `require("history")` to `~/.config/rex/init.lua`, then reload (`rex config reload`).

This registers native Rex command-palette actions (`Cmd+K`) + `ctrl+a shift+h`:
- **History: Session…** — focus live or restore a whole closed session from its last snapshot
- **History: Restore Session Snapshot…** — pick a session, then pick any earlier snapshot to recover missing tabs
- **History: Tab…** (`ctrl+a shift+h`) — focus live or restore a whole closed tab
- **History: Reopen Closed Tabs…** — multi-select (`Cmd+Return`) to reopen several closed tabs at once
- **History: Pane…** — focus live or restore a single pane
- **History: Save Snapshot Now** — take an immediate checkpoint

## Install & Test

```sh
./install.sh                                          # symlink ~/.local/bin/rex-history + load 5-min LaunchAgent
PYTHONPATH=src python3 -m unittest discover -s tests -v
```
