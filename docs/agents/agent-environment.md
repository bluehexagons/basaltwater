# Agent environment manifest

Use project tools for routine edits. For machine questions inspect the
execution host as the intended account. Keep reports private.

## Host discovery

Outside Git use `basaltw agent context`. Text mode reports PATH tools,
read-only compute resource limits and serial-vs-parallel concurrency guidance,
and entrypoint presence in the effective account's home even with `HOME`
overridden. On a VM set up with `--storage-use` it also names the directory for
[large files](../storage/ssd-and-hdd.md#keep-downloads-and-captures-on-the-hard-drive).
`--json` adds structured `compute_resources`, skill paths, bundle
comparisons and CLI routes. Unsafe or incomplete bundles are counted and
omitted. Preserve personal edits before refresh. Neither mode executes listed
tools or reads credentials, project declarations, tabs or desktop contents.

Check `health_command` separately. Debian doctor accepts `host`, `browser`,
`development` and `t3code`. [Host checks](README.md#day-two-checks)
use `basaltw agent doctor --capability host --json`. On CachyOS use
`basaltw local cachyos-doctor --json`. WSL has no managed host check.

## Scope a project report

```bash
basaltw agent manifest . --capability development --json
basaltw agent manifest . --application blender --json
basaltw agent manifest . --capability installation --installation-context --json
```

Default is a human summary for the current checkout. Combine scopes by
repeating `--capability`. Without selectors get standard scopes. Workstation,
project runtime and installation context probes are opt-in.

| Scope | Result |
| --- | --- |
| `workspace` | Branch, commit, worktree, dirty state, ignored artifacts and deployment |
| `development` | Tools, missing prerequisites, recipes, commands and `project_build`. Add `--project-runtime` for project Node/npm. |
| `browser` | [Engines and contexts](browser-readiness.md#engine-and-context-coverage). Confirm exposed tools, policy and tab origin before loopback access. |
| `web` | Workspace, browser, development and managed web-gateway route discovery commands when `basaltwater-web` is installed |
| `desktop` | Installed apps, literal `launch_argv` and local skills. Repeat `--application NAME` to select only those apps. |
| `workstation` | Linux hardware, rendering prerequisites, bounded versions, recipes and container commands |
| `publishing` | Butler, SteamCMD, `publishing.plan` and host role |
| `skills` | [Provider files and sizes](agent-skill-access.md#linux-inventory). Verify the session separately. |
| `installation` | Source, receipts and skill identities. Add `--installation-context` to compare launchers. |

Only workspace and combinations inspect branch and ignore state. Full,
workspace, development, web and workstation reports validate
[project declarations](#declare-project-workflows). For unrelated issues
choose another scope if declarations fail.

### Tools and rendering

Executable paths establish discovery only. A missing tool can have a null
path. Missing apps are omitted. Check `tools.vim` and `tools.rg` in development
and `:scriptnames` for [Vim config](../workstations/workstation-profiles-and-software.md#terminal-vim).

Workstation probes cap each version check at two seconds and 8 KiB,
skipping local wrappers, shims and GUI apps. Missing sysfs data stays unknown.
`usable_in_session` and `verified_by_project` stay null. Verify display, DRM,
driver and software rendering with a [backend check](../workstations/workflows.md).

Use returned `launch_argv` literally. Browsers may use supervised launchers.

- `debian-managed` — `shared-xrdp` via `basaltw desktop exec --`. Virtualization is independent.
- `cachyos-workstation` — `native-session` launches directly. [KDE automation](../workstations/cachyos-desktop.md) needs `--native` and consent.
- `ubuntu-wsl` — kernel detection, `wslg-unverified`. Run the Linux executable. Check WSLg separately. Use Windows for native tests.

### Build and publishing plans

Combine development and publishing for [basaltwater.json](project-manifests.md).
Check `project_build.status` and `publishing.plan.status` for `absent`,
`invalid` or `configured`. Review `check_argv` and `ci_preview_argv` before
use. Summaries omit command bodies, environment overrides and destination
details. Discovery neither authenticates nor uploads. [Publishing](../workstations/game-publishing.md)
belongs to the designated Debian host. CachyOS and WSL report
`outside-host-role`. HTTPS previews are separate.

## Identify the running source

Every scope includes `basaltwater`. Read `evidence_source` before interpreting
the reported commit. `workspace.commit` belongs to the selected project.

| Evidence source, in order of preference | Installation type | Meaning |
| --- | --- | --- |
| `running-git` | `source-checkout` | `running_source` describes the Git root executing this CLI. |
| `refresh-receipt` | `managed-checkout` | `refresh_receipt` records source activation before setup replay. |
| `setup-receipt` | `setup-snapshot` | `setup_snapshot` describes a recorded setup. |
| `unrecorded` | `unrecorded` | No usable receipt or running Git metadata. |

Unavailable records are null. Developer launchers can intentionally point
at another tree. Use [installation context](project-manifests.md#installed-cli-and-source-context)
or `--managed-source PATH` for a custom source. Check dirty state, setup
completion and service lifetime separately. Agreement on a revision cannot
confirm that a running service or agent reloaded its code or skills.

## Declare project workflows

An optional `basaltwater-agent.json` at the Git root supplies discovery
metadata. It does not change CI or deploy anything. Use a regular, non-symlink
file up to 64 KiB. Keep secrets, environment values and private destinations
out of source control. Use [local memory](agent-memory.md) or private config
for account-specific information.

```json
{
  "version": 1,
  "required_tools": ["node", "yarn"],
  "recipes": {
    "test": {
      "description": "Run the project test suite",
      "argv": ["yarn", "test"],
      "requires": ["node", "yarn"]
    }
  },
  "artifact_directories": [".artifacts", "dist"],
  "deployments": {
    "dev": {"environment": "development", "url": "https://dev.example.com/"}
  }
}
```

Version 1 rejects unknown fields. Only `version` is required at the top
level. Limit tool, argument and artifact lists, recipes and branch mappings
to 100 entries each. Use nonempty strings up to 256 characters for those
declarations.

- **Required tools** are executable names matching `[A-Za-z0-9][A-Za-z0-9_+.-]*`.
  Missing tools appear in the result without failing discovery.
- **Recipes** require a description and nonempty literal `argv`. Optional
  `directory` defaults to `.` and must resolve inside the checkout. Optional
  `requires` drives each recipe's `missing_tools`. Review commands before
  execution. Discovery performs no shell expansion or recipe execution.
- **Visual recipes** can include a [version_check](../workstations/visual-comparison-capture.md#check-a-recipe-tool-version)
  and [godot_prepare](../workstations/cachyos-development-session.md#prepare-assets-in-a-fresh-worktree).
  To run a [project visual check](../workstations/visual-comparisons.md#run-a-project-check)
  explicitly, use `basaltw agent visuals check RECIPE --repository PATH --json`.
- **Container engines** use `container_engines` to map `podman` or `docker`
  to an existing recipe name. Inspect `workstation.container_engines` for the
  selected command and directory.
- **Playtests** name launch profiles. See [recorded playtests](../workstations/cachyos-development-session.md#launch-a-recorded-playtest-profile)
  for the separate `playtests` schema.
- **Artifact directories** are repository-relative paths below the root.
  The workspace report checks Git ignore status without editing ignore files.
- **Deployments** map exact Git branches to a required `environment` and
  optional `provider`, `region` and public HTTPS `url` without credentials,
  query or fragment. `current_deployment` is null on a detached or undeclared
  branch. Missing `dev` and `staging` entries remain unknown.
