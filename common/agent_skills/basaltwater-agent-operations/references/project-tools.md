# Project tools

From the checkout, use `basaltw agent manifest . --capability development --json`
to find requirements, recipes and build checks. Add `--capability workspace`
for branch mappings and artifacts. Review the literal recipe arguments before
running them. Missing tools and undeclared destinations remain open questions.
See [manifest selectors and project declarations](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-environment.md).

## Terminal editing

Run `basaltw agent context` to see whether Vim and ripgrep are on PATH.
In a checkout, `basaltw agent manifest . --capability development --json`
reports their paths in `tools.vim` and `tools.rg`.
On Debian, use `:scriptnames` inside Vim to see which vimrc files loaded and
`:verbose set grepprg?` to see which file last set the search command.
With the managed defaults, `:grep pattern .` searches the current directory
tree and `:copen` opens the results. See the
[terminal Vim guide](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/workstation-profiles-and-software.md#terminal-vim)
for site and user overrides.

## Project checks and evidence

For shared GPU profiling or build outputs, use `basaltw agent reservations run`
with an agreed `--resource gpu:all`, `--build-output PATH`, `--owner` and optional
`--run-id` before the command after `--`. Inspect the same keys with
`agent reservations status --json`. These advisory locks coordinate cooperating
agents under one Linux account; the foreground command owns their lifetime.
Read [workstation measurement coordination](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/performance-sessions.md)
for cleanup, output-root agreement and scope limits.
Declared recipe checks can opt into `--performance-session` or
`--power-profile performance|power-saver` to retain CPU power preferences,
GPU clocks, temperatures and competing-process snapshots. Profile holds use
`powerprofilesctl launch` for the command's lifetime; project performance and
rendering acceptance remain project-owned.

Blender is optional on Debian agent hosts: setup `--blender` installs the
latest official release, including on headless `agent_vm`. The weekly
`auto-update-blender.timer` updates it. Check `blender --version`
and use the manifest's background-render recipe for repeatable scene output;
installation does not establish GPU or interactive desktop readiness. Native
editing uses the shared desktop skill when that capability is installed.
See [desktop software support and flags](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/workstation-profiles-and-software.md#desktop-software-support-and-flags),
[updates and rollback](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/blender.md)
and [Blender workflows](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/desktop-development.md#blender).

For image evidence, `basaltw agent visuals compare BEFORE.png AFTER.png --json`
creates a private standalone viewer with synchronized zoom/scroll, overlays,
pixel differences, and optional per-image settings. `agent visuals capture`
replays a project capture command and settings in two managed Git worktrees;
it retains worktrees and evidence rather than swapping primary assets. Read the
[visual comparison guide](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/visual-comparisons.md)
or `docs/workstations/visual-comparisons.md` before running revision captures.
