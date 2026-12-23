# Debian readiness and updates

Choose a scope. Add `HOST USER` after `doctor` or `update` for a remote check.
Explicit tools are required. Default inventory requires only installed clients.
Use `--all-capabilities` only for full coverage including T3 and browser.

```bash
basaltw agent doctor --capability host --json
basaltw agent doctor --capability development --tool codex --json
```

## Review a refresh

1. Compare a fresh check with `basaltw agent doctor --last-record --json`
   including timestamp, `current_boot` and `trigger`. After Debian T3 setup,
   look for `t3_setup` covering the final service and all selected tools.
   An earlier `agent_update` report may cover fewer tools and temporary disk
   pressure. Recheck live before acting on it.
2. For skill drift run `basaltw agent manifest . --capability skills --installation-context --json`
   in the checkout. Compare invoked source, saved setup, [expected bundles](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-skill-catalog.md),
   installed files and active session. A newer checkout can differ after
   successful setup. For `t3_agent_skill` alone check references and browser variant.
3. Check home and root even on a healthy host. Preview a large Playwright cache
   with `basaltw agent storage downloads --json`. Retain protected builds.
   [Storage review](../../basaltwater-vm-triage/references/storage-cleanup.md)

## Interpret capability checks

| Finding | Action |
| --- | --- |
| Browser | Check [Playwright](playwright.md) only where configured. |
| T3 cannot prevent sleep | Compare `t3 policy show` with the environment's Maintenance setting and [VM defaults](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/t3-service.md#sleep-inhibition-on-headless-hosts). Preserve host permissions. |
| Antigravity reports file fallback or overrides | Check the intended storage before login. Graphical Debian setup provisions [Secret Service](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-authentication.md#linux-keyring-for-antigravity) only with `--antigravity-keyring`. Doctor checks the binary and warns about settings, environment, admin-settings, BYOK-secrets, and T3 instance overrides by name. Check `antigravity_manifest_present` in skill inventory if managed skills appear shadowed. |
| `node_pnpm_missing` or direct pnpm 12 `Exec format error` despite a Bash version | Update Basaltwater and rerun authorized saved setup. Verify Node, npm and pnpm together. Setup allows pnpm's own install scripts and checks direct launch. |
| Optional Go, Godot, Node or native toolchain | Only a broken selected baseline fails readiness. `--game-dev` selects compilers, tools and headers without desktop or SDL. For `native.project_bootstrap_required` [build project versions](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/project-native-builds.md) of SDL3, SDL3_image and SDL3_mixer. |

## Update terminal agents

Preview a CLI upgrade first. Apply only on request as the installation owner.

```bash
basaltw agent update --tool codex --dry-run
basaltw agent update --tool codex
basaltw agent doctor --last-record --json
```

The updater covers Codex, Claude Code and OpenCode. It verifies, retains
one prior executable, rolls back breakage and records redacted readiness.
Preserve the installer unless asked to switch. GitHub CLI, T3, system
packages and Basaltwater have separate owners. Update installed skills with
`basaltw agent skills refresh`. Preview with `--dry-run`. For a blocked or
missing skill see [refresh and setup](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-skill-maintenance.md#reconciliation-and-ownership).
