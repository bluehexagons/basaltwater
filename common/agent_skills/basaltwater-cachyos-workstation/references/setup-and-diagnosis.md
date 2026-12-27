# CachyOS workstation setup and diagnosis

[Skill entrypoint](../SKILL.md)

## Install and refresh tools

Work as the existing desktop user. For a saved setup, preview the change
with `refresh`. For example, to add Godot and Node while retaining other tools,
providers and access settings, run the first command and review the plan
before applying the second.

```fish
basaltw refresh --godot --node --dry-run
basaltw refresh --godot --node
```

Without extra flags, `basaltw refresh` updates Basaltwater on its selected
channel and replays the last successful local setup. Finish active work
before updates that can restart services. If a change fails, repeat the
added flags when retrying. See [refresh and recovery](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos-refresh.md).

For first setup or an intentional replacement, supply the **complete** selection.
For example, preview a workstation with Codex, Godot and Node.

```fish
basaltw setup agent_cachyos localhost --codex --godot --node --dry-run
```

Remove `--dry-run` to apply. A successful full setup replaces the private
selection used by refresh. Omitted software stays installed. This profile
does not populate the generic saved-host `patch` or `deploy` workflow.

For remote setup, use `basaltw setup agent_cachyos HOST USER --claude` (or
another requested provider flag); the target must
already accept SSH for its existing non-root desktop account. Review the
[remote development guide](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos-development.md)
for controller setup, desktop-session limits, and service commissioning.

Setup and refresh upgrade enabled repository packages with `sudo pacman -Syu`
before installing missing tools. If `pacman -Syu` fails with a recognized mirror
signature or network error, setup verifies other configured mirrors read-only
and retries once via a temporary `pacman --config <tmp> -Syyu` without modifying
`/etc/pacman.conf` or `/etc/pacman.d/*`. If no healthy fallback is available
or a conflict or lock blocks the upgrade, setup warns and defers the upgrade.
Independent updates can continue with installed packages. Missing repository
or AUR packages stop setup. T3 desktop keeps its verified package and skips
the AUR update check until a full upgrade succeeds.
Use `basaltw local cachyos-update` (or `python3 scripts/cachyos_update.py`
from a fresh checkout without installing Basaltwater) to run the same
mirror-checked upgrade standalone. Update externally managed tools with their
original package manager. Bounded cleanup runs during setup and refresh.
See the [CachyOS maintenance guide](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos-maintenance.md)
for cleanup and diagnostics.

GitHub CLI is included by default. Select at least one coding provider explicitly
with `--codex`, `--claude`, `--opencode`, or `--antigravity`. Antigravity's
executable is `agy`. Setup retains an existing installation and requires a
recognizable version. See [provider and tool options](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos-install-options.md).
Keep existing credentials and provider configuration. Use normal
provider login for authentication. `--node` retains existing Node and pnpm
commands and requests the native npm package.
`basaltw node install` prepares user-local NVM and applies a project's committed
Node pin without rerunning full setup. Do not change a project's runtime merely
because a newer host version is installed. When Codex is selected, keep its
default `CODEX_HOME`; custom locations are outside this profile.

Use the [software guide](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos-software.md)
for supported flags and package mappings. Most applications use native
repository packages; Material Maker, Butler, SteamCMD, and T3 desktop are
explicit AUR exceptions. Preserve package-review prompts and the selected AUR
helper's policy. Do not launch SteamCMD as a readiness probe because it can
update itself and initialize personal Steam state.

## Diagnose and report

Start with the unprivileged workstation inventory.

```fish
basaltw local cachyos-doctor --attention --json
```

Read `summary.failed` and the individual reasons even when the command exits
successfully. Deferred observations can be expected. Omit `--attention` for
versions and successes. If `configuration.saved-setup` fails, resolve that
before interpreting missing selection-specific checks. The doctor does not activate
services, launch applications, capture content, or prove
that a listed socket, package, or permission works. For project-specific
Godot prerequisites use `basaltw desktop --native develop doctor --project
PATH --json`; then run only the project's declared checks. Keep observed
renderer, device, runtime, and actual project outcome separate from installed
package inventory. The GLX graphics doctor is an isolated context probe; it does
not qualify native Wayland, a project's renderer, HDR, input, or latency.
Follow the project capture recipe in the
[game development guide](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos-game-development.md).

If `software.*` succeeds and `tool.*` fails for Material Maker, butler or
SteamCMD, check executable ownership and PATH. Setup and doctor search
`~/.local/bin` and `~/.opencode/bin` first. Compare the selected package with
`pacman -Qqo -- /absolute/path/to/executable`. Preserve personal overrides.

The workstation doctor does not verify effective UFW rules. For an authorized
privileged check, use KDE's existing polkit agent when available or the owner's
terminal. Explain the command before requesting authentication; never ask for
a password in chat or tool input. Keep diagnosis read-only and unprivileged.
See the [privileged-check procedure](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos-diagnostics.md#privileged-checks-from-an-agent).

`notifications.webhook` describes the last matching delivery receipt.
Diagnosis and previews send nothing. For a TLS failure, verify the receiver
hostname, chain and private CA before changing trust. Follow the
[webhook recovery guide](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos-refresh.md#webhook-notifications).
Keep URLs, setup records and reports private. They can contain credentials.

## Check installed skills

In the provider account, run `basaltw agent context --json` from any directory.
In a Git checkout, inspect the detailed catalog and invoked source with
`basaltw agent manifest . --capability skills --json`.

- Codex and OpenCode share `~/.agents/skills`. Claude uses `~/.claude/skills`.
  Setup and refresh install Antigravity skills in `~/.gemini/config/skills`.
- `different` compares installed files with the invoked source. Check for
  local edits, then run `basaltw agent skills refresh`. Preserve personal files and investigate
  `unsafe` or `incomplete` entries using the [ownership guide](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-skill-maintenance.md#reconciliation-and-ownership).
- `current` describes files on disk. Check the active session's advertised
  skills separately. In T3, confirm the connection and provider account.
  For an authorized reload of one thread, use **Restart agent session** after
  the turn ends. Updating a provider executable alone leaves skills unchanged.
