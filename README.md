# Codex-Helper

`v1.0`

Author: `Codex/TCG`

Codex-Helper is a first-draft Linux dashboard for visually tracking a machine while Codex is running. It now uses Python `curses` so it behaves like a real terminal dashboard instead of printing frame after frame into scrollback.

## What it does

- Live CPU, memory, load, disk, network, and process activity
- Machine details now include uptime, swap usage, top non-Codex load, alerts, and an activity score
- A mini bandwidth history chart for `IN` and `OUT` traffic on wider terminal panes
- A Codex-focused activity panel that tracks processes matching `codex|openai|chatgpt`
- A session-oriented Codex view built from matched root process families, plus a raw process view when you want detail
- Codex roots and helpers are shown separately, with `R` for a root and `.` for a child worker
- A live activity/change footer and simple alert badges like `DIRTY`, `SWAP`, or `CONFLICT`
- A stable in-place dashboard layout sized for a normal SSH or VS Code terminal pane
- CPU, memory, and activity history hints so the dashboard feels alive while work is happening
- A persistent `Jotpad` where each line you enter is saved immediately
- A persistent `Todo` list with quick add, priority tags, pinning, and today flags
- A full-size `Workpad` with an always-visible Git status strip
- `g` expands the full `Gitpad` when you want more git detail
- `Gitpad` shows repo, branch, upstream, ahead/behind, type summary, commit scratch notes, and changed files
- Focus modes let you give more room to `Machine`, `Codex`, `Workpad`, or `Gitpad`

## Launch

```bash
./bin/codex-helper
```

For a single snapshot instead of the live dashboard:

```bash
./bin/codex-helper --once
```

## Controls

- `q`/`Esc`: return to the start view; press again from the start view to quit
- `Tab`: switch the active scroll panel between `Codex` and the lower pane
- `1` `2` `3` `4`: focus `Machine`, `Codex`, `Workpad`, or `Gitpad`
- `v`: cycle Codex view between `sessions` and `processes`
- `f`: cycle Codex filter between `all`, `active`, `roots`, and `helpers`
- `u`: toggle Codex process scope between current user and all users
- `[` `]`: move the selected Codex session
- `Enter`: focus or unfocus the selected Codex session
- `j`: add a jotpad line
- `t`: add a todo
- `x`: toggle a todo by number
- `d`: delete a todo by number with confirmation
- `p`: pin or unpin a todo by number
- `y`: toggle a todo's `today` flag
- `r`: cycle a todo's priority
- `c`: cycle todo view: open, all, completed, today, pinned
- `g`: toggle between Workpad and full Gitpad
- `m`: add a Git scratch line for commit ideas or notes
- `Up`/`Down`: scroll the active list
- `Page Up`/`Page Down`: scroll faster through the active list

## Notes

- The Codex panel is heuristic-based. It cannot see model token progress directly, so it infers activity from matching processes and their CPU usage.
- `roots` means top-level matched Codex process families, and `helpers` means child worker processes under those roots.
- The session view uses those root process families as the dashboard's best approximation of separate Codex runs.
- By default, the Codex panel only tracks processes owned by the current user. Override with `CODEX_HELPER_USER_SCOPE=all` if you want to see every user's matching processes.
- The curses UI needs a terminal around `60x18` or larger. If your VS Code pane is smaller than that, it will ask you to enlarge it.
- If your Codex process uses a different name, override the matcher:

```bash
CODEX_HELPER_MATCH='codex|my-runner-name' ./bin/codex-helper
```

To compare all Codex-like sessions on the box:

```bash
CODEX_HELPER_USER_SCOPE=all ./bin/codex-helper
```

- By default, state is stored per user in `~/.local/state/codex-helper/<repo>/` when possible.
- If that location cannot be created, Codex-Helper falls back to repo-local `state/`.
- State files include:
  - `jotpad.txt`
  - `todo.txt`
  - `git_scratch.txt`
- Existing repo-local state is imported into the per-user directory the first time the new location is available.
- Todo tags in the add prompt:
  - start with `!! ` for urgent
  - start with `! ` for high
  - start with `later ` for low
  - start with `today ` or `today:` to mark it for today

## Next Good Upgrades

- GPU charts when `nvidia-smi` is available
- Better Codex root matching to reduce wrapper-shell false positives
- Per-session actions or richer Codex drill-down views
- A dedicated Jotpad editing mode
- Optional web or GTK frontend once the information model feels right
# codex-helper
