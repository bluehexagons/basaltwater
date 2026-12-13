# Agent environment manifest

For ordinary edits, start with the project's instructions and tools. For
machine-specific questions, run the smallest matching check on the execution
host as the intended account. Keep reports private.

| Question | Start here |
| --- | --- |
| What's available outside a checkout? | `basaltw agent context` |
| Which recipes can I run in this project? | `basaltw agent manifest . --capability development --json` |
| Where does this branch deploy? | `basaltw agent manifest . --capability workspace --json` |
| How do I launch one application? | `basaltw agent manifest . --application blender --json` |
| Which skills are installed? | `basaltw agent manifest . --capability skills --json` and [session access](agent-skill-access.md) |
| Why do two launchers disagree? | `basaltw agent manifest . --capability installation --installation-context --json` |
| Does this Debian host pass its checks? | `basaltw agent doctor --capability host --json` and [other health checks](README.md#day-two-checks) |

## Host discovery

`agent context` looks up tools on PATH and known skill entrypoints in the
effective account's home, even with an overridden `HOME`. It works outside Git.
Text mode checks presence without reading skill contents. Add `--json` for
paths, bundle comparisons and all CLI routes. Unsafe or incomplete bundles are
counted and omitted. Preserve personal changes before refreshing a differing
bundle. Neither mode runs the listed tools or inspects credentials, project
declarations, tabs or desktop contents.

CLI routes describe commands a host supports. For readiness, check the
reported `health_command`. Debian doctor accepts `host`, `browser`,
`development` and `t3code`. It has its own selectors. On CachyOS use
`basaltw local cachyos-doctor --json`. WSL has no managed host check.

## Scope a project report

`basaltw agent manifest [REPOSITORY]` defaults to the current checkout and a
human summary. Add `--json` for structured fields. Repeat `--capability` to
combine rows. Omitting selectors includes all standard scopes. The extra
workstation, project runtime and installation context probes are opt-in.

| Manifest scope | What to look for |
| --- | --- |
| `workspace` | Branch, commit, dirty state, worktree root, artifact ignore checks and declared deployments. |
| `development` | Required tools, recipes, missing prerequisites, development commands and `project_build`. Add `--project-runtime` to probe project-selected Node/npm. |
| `browser` | Available [engines and contexts](browser-readiness.md#engine-and-context-coverage). Confirm tool exposure and tab runtime in the active session. |
| `web` | Combines `workspace`, `browser` and `development`. |
| `desktop` | Installed applications, literal `launch_argv` and relevant local skill paths. Repeat `--application NAME` to imply desktop and narrow the list. |
| `workstation` | Linux hardware, rendering prerequisites, bounded version probes, project recipe names and container engine commands. |
| `publishing` | Butler and SteamCMD paths, `publishing.plan` and host role. |
| `skills` | Known provider catalogs, [comparison status and instruction sizes](agent-skill-access.md#linux-inventory). |
| `installation` | Source revisions, receipts and delivered skill identities. Add `--installation-context` to compare installations. |

Only `workspace` and its combinations inspect branch state and artifact
ignore rules. The full report and the `workspace`, `development`, `web` and
`workstation` scopes validate [project declarations](#declare-project-workflows).
Use a narrower scope to diagnose a separate issue if that file is invalid.

### Tools and rendering

A path means the executable was found. Missing tools can have a null path,
and absent desktop applications are omitted. For example, look for
`tools.vim` and `tools.rg` under `development`. Use `:scriptnames` inside
Vim to check [loaded configuration](../workstations/workstation-profiles-and-software.md#terminal-vim).

The workstation scope bounds terminal version checks to two seconds and
8 KiB each. It skips user-local wrappers, package-manager shims and GUI
applications. Missing sysfs data and unknown versions remain observations.
`usable_in_session` and `verified_by_project` stay null. Display variables,
DRM devices, driver names and software rendering each provide different
evidence. Run the [specific context or project check](../workstations/workflows.md)
for the backend and hardware in scope.

Use each application's returned `launch_argv` literally. Browser entries can
use a supervised launcher on Debian and CachyOS. For other applications the
normal routes are as follows.

| Host profile | Desktop route |
| --- | --- |
| `debian-managed` | `shared-xrdp` uses `basaltw desktop exec --` followed by the executable. The profile alone says nothing about virtualization. |
| `cachyos-workstation` | `native-session` launches the executable directly. [KDE automation](../workstations/cachyos-desktop.md) uses `basaltw desktop --native` with consent. |
| `ubuntu-wsl` | `wslg-unverified` uses the Linux executable, with no automation command. The running kernel identifies WSL. Verify WSLg separately and test native Windows builds on Windows. |

Discovery leaves session attachment and rendering unverified. A browser
probe covers its own network origin. Confirm where the selected tab runs
before using a loopback URL. Follow the session's browser policy.

### Build and publishing plans

Combine `--capability development --capability publishing` to inspect both
views of [basaltwater.json](project-manifests.md). Check `project_build.status`
and `publishing.plan.status` for `absent`, `invalid` or `configured`. Use the
returned `check_argv` for an offline check and `ci_preview_argv` when present
to review explicit steps. The summaries omit command bodies, environment
overrides and detailed destination identifiers.

The publishing role belongs to the designated Debian host. CachyOS and WSL
report `outside-host-role` even when provider tools are installed. Discovery
does not authenticate or upload. See [game publishing](../workstations/game-publishing.md)
for human approvals and release checks. HTTPS game previews have a separate
workflow.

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
