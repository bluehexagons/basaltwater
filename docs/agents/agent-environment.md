# Agent environment manifest

Use `basaltw agent context` when you need a general Basaltwater host inventory
or help finding a capability. It works outside Git and reports observed PATH
tools, present Basaltwater skill entrypoints, and a few CLI help routes.
The asset list reuses the manifest's desktop application catalog,
including versioned MuseScore executable aliases, without launching GUI tools.
Text mode checks entrypoint presence without opening skill files. Use
`basaltw agent context --json` for bundle comparison, individual paths and
statuses, and the full set of help routes. In that report, `different` may
indicate an older bundle or local edits. Inspect before refreshing and preserve
personal changes. Unsafe or incomplete bundles are omitted and counted.
Both modes restrict discovery to known skill names and leave installed tools
unexecuted.
Like the manifest, it inventories the effective account's home directory rather
than an overridden `HOME` value. Run it as the intended agent account.
CLI routes describe available command surfaces, not installed services.
CachyOS routes use native desktop tools and its own doctor; Debian routes use
the managed desktop and agent doctor. Other distributions and WSL retain the
general feature routes without assuming Debian service management.

For a known capability, start with the scoped manifest or doctor in the
execution environment. For ordinary repository work, start with the project's
instructions and tools. The context report is live and can be rerun when a
host or PATH change affects the task. Keep saved output private. The report
does not inspect credentials, project declarations, browser tabs, or desktop
contents, and does not verify service readiness or session-loaded skills.

Run `basaltw agent manifest` in a project checkout for a concise discovery
summary, or `basaltw agent manifest /path/to/repo --json` for structured output.
It reports executables on the active session PATH, the current branch/commit
and dirty state, managed workspace conventions, artifact directories, required
tools, named validation recipes, and declared branch-to-deployment mappings.
It performs no installation, cloud
request, deployment, or authentication-file inspection. Tool availability does
not establish health; use the reported doctor command for that separate check.

Use repeatable `--capability` filters for smaller responses, for example
`basaltw agent manifest . --capability web --json` for Node/web work or
`--capability browser --capability skills` for browser guidance. Scopes include
`installation`, `workspace`, `skills`, `browser`, `desktop`, `development`,
`publishing`, `workstation`, and the `web` combination. For one desktop application, use
`basaltw agent manifest . --application blender --json`; repeat `--application`
for additional applications. This implies the desktop scope and limits the
application/tool inventory to those names. Combine it with
`--capability development` when project recipes are also needed. An application
missing from PATH is omitted; an empty inventory does not establish readiness.
Unrelated application and publishing prose is omitted. Scoped reports skip
browser and desktop-development probes unless their capability is selected and
limit PATH lookups to tools associated with the requested capabilities.
The full manifest and the `workspace`, `development`, `workstation` and
`web` scopes read and validate `basaltwater-agent.json` when present.
Only the full manifest and `workspace` or `web` scopes check the project's
branch, commit, dirty state and artifact ignore rules.
Desktop discovery checks only the relevant desktop skill bundles when resolving
their paths. For delivered bundle identities and skill comparison details, request
`skills`, `installation`, or explicit installation context. Other scopes
retain source provenance and omit the per-skill summary.

The full, development and web reports also summarize `basaltwater.json`
under `project_build`. Check `status` for `absent`, `invalid` or `configured`.
A parsed manifest includes component count, explicit stage counts and
declared runtimes (null for automatic selection). Use `check_argv` for the
offline report and `ci_preview_argv` to review explicit steps when available.
Discovery omits command bodies and environment overrides. Combine
`--capability development --capability publishing` to review both files.

For terminal editing, `basaltw agent context` lists `vim` and `rg` in the
development group when it finds them on PATH. From a checkout, this command
shows the executable paths.

```bash
basaltw agent manifest . --capability development --json | jq '.tools | {vim, rg}'
```

Each missing executable has a `null` path. To check which configuration Vim
loaded, use `:scriptnames` inside Vim. See the [Debian Vim defaults and overrides](../workstations/workstation-profiles-and-software.md#terminal-vim).

For a short workstation capability report, use
`basaltw agent manifest . --capability workstation` (add `--json` for individual
observations). This opt-in scope reports PATH presence, bounded terminal-only
system tool versions, rendering prerequisites, Linux DRM PCI GPU/driver identities,
and declared project recipe names. Each version probe has a two-second/8 KiB
bound; user-local wrappers, package-manager shims and GUI applications are never
executed. Their versions remain unknown. Missing sysfs or tools remain observations,
not command failures. The normal manifest does not run these extra probes.

`installed` means PATH presence; `version_probe` describes only terminal startup.
`usable_in_session` and `verified_by_project` always remain null in this inventory;
separate context/recipe reports carry verification evidence. Rerunning the manifest
does not import that evidence or promote prerequisites to verification.
Wayland/X11 environment advertisements and installed EGL/Vulkan/Xvfb
tools do not prove backend availability or GPU access. The report links explicit
GLX display/software context checks, Blender CPU smoke and project recipe checks.
Those checks retain their own evidence and scope; a successful software check does
not qualify the hardware GPU. See the [workflow routes](../workstations/workflows.md)
for the next operation. This scope is implemented for Linux hosts; other-platform
acceptance remains separate.

Every scope retains `basaltwater`, using the same provenance contract as the
support bundle. `setup_snapshot` describes a recorded setup receipt, while
`running_source` describes an observed Git root executing the CLI. Each is
`null` when unavailable. The top-level version/commit/dirty fields prefer the
running source; `evidence_source` states `running-git`, `setup-receipt`, or
`unrecorded`. `installation_type` is respectively `source-checkout`,
`setup-snapshot`, or `unrecorded`. Refresh additionally records observed source
activation in the readable `.basaltwater-refresh.json`. `refresh_receipt` is
separate from `setup_snapshot`; it is written before setup replay and does not
assert that setup completed. If Git metadata is inaccessible, diagnostics use
that receipt with `evidence_source: refresh-receipt` and
`installation_type: managed-checkout`, leaving `running_source` null. Observed
Git remains preferred when available. A checkout revision does not assert that
setup ran. Wheels and non-Git trees without a receipt remain unrecorded, and
`workspace.commit` still describes the separately selected project. No branch,
changed filename or installation path appears in this provenance object.

An existing developer launcher can intentionally invoke a checkout rather than
the managed VM source. Inspect that invocation, then compare the installed
runtime explicitly when diagnosing missing commands or stale guidance:

```bash
basaltw agent manifest . --capability installation --json
/usr/bin/python3 /opt/basaltwater/basaltwater.py agent manifest . --capability installation --json
```

Compare their reported revisions and evidence sources. Setup preserves unmanaged
launchers; keep a development override explicit instead of assuming it follows
managed VM updates. Neither report proves that a long-running service reloaded
its Python modules; verify its service lifetime separately after a source update.

`skills` inventories known Basaltwater entrypoints in both `~/.agents/skills`
(Codex/OpenCode) and `~/.claude/skills` (Claude Code). It compares entrypoints and
supporting files with the running CLI's source, reporting `current`, `different`,
`incomplete`, `unsafe`, or `personal`. A differing bundle may be older or edited;
refresh it through the platform's setup, preserving personal changes. Missing
optional skills are not health failures. The inventory does not include arbitrary
personal, repository, plugin, or system skills and does not inspect provider
configuration or credentials. `session_access` remains `unverified`: check the
active agent's skill list and enabled settings separately. See
[skill access by launch context](agent-skills.md#access-from-different-sessions).
Desktop skill guidance links relevant local entrypoints from either provider
catalog, including Claude-only installations.

Generated Python `__pycache__` directories and `.pyc`/`.pyo` files are excluded
from source bundles and catalog comparisons. Running helpers or repository syntax
checks does not create new skill requirements. Previously recorded bytecode is
retired on managed reinstall only when its contents still match the owned record;
personal changes retain the usual preservation checks.

`basaltw agent manifest . --capability skills --json` includes
`instruction_footprint` per skill, per catalog, and across catalogs. It separates
the installed `SKILL.md` entrypoint from known Markdown `references/` resources,
with exact UTF-8 byte and Unicode code-point counts and measured file counts.
Aggregates sum measured files only, counting each installed copy. Completeness
is explicit: unsafe or personal bundles are unmeasured; missing or invalid UTF-8
files and obsolete recorded references can leave incomplete totals. Unmeasured
groups have null sizes, and empty catalogs do not imply complete zero sizes.
The measurement reuses known bundle reads without scanning personal resources,
configuration, credentials, or session files. It includes no per-reference
contents or paths and estimates no tokens or actual session-loaded context.
See the [footprint contract](agent-skills.md#access-from-different-sessions)
for count, scope, and completeness details.

Installed desktop applications appear with supported workflows and a link to
the [desktop development guide](../workstations/desktop-development.md). Blender also includes
a background-render recipe and guidance on argument order and capture settings.
`desktop_applications` includes only applications found on the active PATH;
their `readiness` remains `unverified`. Discovery never launches a window,
renderer, device probe, or audio session. `desktop_skills` links available local
desktop instructions; it does not establish that a desktop session is attached.

`host_profile` distinguishes `ubuntu-wsl`, the native CachyOS workstation and the
Debian management profile; it does not infer that a Debian host is a VM.
WSL detection uses the running kernel identity, independently of the client
window. WSL reports no managed host health or publishing command; its publishing
readiness is `outside-host-role`. Use the selected distribution's project tools
and platform guidance rather than Debian VM management commands.
`publishing` inventories Butler and SteamCMD on the active PATH and links the
[publishing guide](../workstations/game-publishing.md). Run
`basaltw agent manifest . --capability publishing --json` to inspect
`publishing.plan`. Its status is `absent`, `invalid` or `configured`. When
present, `check_argv` gives the offline check as literal arguments. A parsed
plan lists tracks by stage, edition, providers, channel and depot counts,
and any Steam version policy. Destination identifiers stay in the detailed
`manifest check` report. A configured plan still needs release-specific checks.

Debian `readiness` remains `unverified` because
discovery never reads native session files, opens the publishing database, runs
provider tools or contacts a storefront. Guidance directs human authentication
to a configured Debian HTTPS panel or the owner's interactive terminal. On
CachyOS `publishing.readiness` is `outside-host-role` and `management_command`
is null: this profile supports native development and testing, with
final builds and publication handed to Debian. Installed tools remain inventory;
discovery does not direct provider sign-in or uploads here. CachyOS development
records include `intended_use: development-and-testing` and
`final_build_host: debian`. Development-scoped tool inventory includes native
compiler/debugger, sanitizer-symbolizer, shader and capture prerequisites.
Build preparation can run on a schedule. Use the Publishing panel to approve
storefront uploads. Agents can prepare drafts and translations, while exact public
text approval and confirmation belong to a human. Steam default/public releases
stay manual on Steamworks. Reviewed post exports remain human editor handoffs.
Storefront uploads and VM HTTPS game previews are separate workflows.

`browser` follows the active agent session's browser policy. When browser work
is requested and that policy permits it, T3 Code agents should check
`preview_status`, then `preview_open` when needed. The
manifest cannot verify session tools from a standalone CLI. Its managed
Playwright entry reports only wrapper presence on PATH, without launching it.
`browser.contexts` separates managed Chromium/optional Firefox, project-pinned
Playwright engines, interactive Firefox/Firefox ESR, and collaborative preview.
It records existing runtime versions and leaves startup/rendering unverified;
use the returned engine-specific doctor command when that coverage is requested.
Collaborative preview's `network_origin` remains `null` until the active session's
tab runtime is known: server-hosted tabs use the server's network, while
desktop-hosted tabs use the connected client's network. Confirm automation
support before reusing a listed tab; T3 Code 0.1.3 server tools accept only
`runtime: "server"` targets.
See [engine and context checks](browser-automation.md#engine-and-context-coverage).
`workspace.legacy_browser_artifacts` identifies the older artifact directory
convention; even an existing directory does not establish a browser capability.
The reported health command uses the workstation doctor on CachyOS.

`desktop_backend` distinguishes CachyOS `native-session` from Debian
`shared-xrdp`; `automation_command` is respectively `basaltw desktop --native`
or `basaltw desktop`. Each application's `launch_argv` begins with the active
executable on CachyOS, and with `basaltw desktop exec --` on Debian. Append
literal document arguments; manifest launch guidance uses the same routing.
CachyOS skills cover native application scripts/exports and explicitly started,
user-approved [KDE Wayland automation](../workstations/cachyos-desktop.md). Discovery does not
request consent or query desktop contents.
On WSL, `desktop_backend` is `wslg-unverified`, `automation_command` is null,
and `launch_argv` starts with the Linux executable. Discovery does not establish
that WSLg is available or that a graphical session is attached. Use the project's
isolated test display or intended WSLg session deliberately; Linux GUI results
do not qualify a native Windows build.

Projects can commit an optional `basaltwater-agent.json` at their Git root for
reusable project discovery. Commit deployment mappings only for intentionally
public, project-owned destinations. Keep personal/private deployment inventory
in existing private configuration or [local project memory](agent-memory.md);
omit undeclared mappings and optional fields rather than publishing that state.
This discovery file is separate from the `basaltwater.json` build/deployment and
publishing manifest and does not change CI or deployment behavior. For example:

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
    "dev": {
      "environment": "development",
      "provider": "aws",
      "region": "us-east-1",
      "url": "https://dev.example.com/"
    },
    "staging": {
      "environment": "preproduction",
      "provider": "aws",
      "region": "us-east-1",
      "url": "https://staging.example.com/"
    }
  }
}
```

Use the project's verified mappings rather than assuming what a branch name
means. Each exact branch key requires `environment`; `provider`, `region`, and
`url` are optional. URLs use HTTPS without credentials, query strings, or
fragments. Omit credentials, environment-variable values and private infrastructure
details; credential-free URLs are not automatically safe to publish. Unknown fields,
invalid Git branch names, malformed JSON, unsupported versions, symlinked or
non-regular files, and files larger than 64 KiB fail the command.

Artifact directories are relative to the repository and cannot escape it.
The summary reports whether Git ignores each declared directory; it does not
edit `.gitignore`. Tools missing from PATH appear as `null` in JSON, even if
another shell or Node selector could activate them. The command does not run
package-manager shims to discover versions because those can download tools.

`required_tools` declares executable names, including project-specific tools
outside the built-in inventory. The result reports each as `available` or
`missing`; availability still means PATH presence, not tested readiness.
Missing requirements are discovery findings and do not change the command's
exit status. Tool names contain letters, digits, underscores, plus, dot, or
hyphen and start with a letter or digit; paths and command flags are rejected.

Each recipe requires a short `description` and an `argv` array of literal
arguments. Optional `directory` defaults to the repository root (`.`) and
must stay inside it, including through existing symlinks. Optional `requires`
lists the executable names needed for that recipe; the result's `missing_tools`
identifies absent prerequisites. Commands are displayed with shell quoting,
never executed by the manifest. Arguments do not expand environment variables,
substitutions, or globs. Choose whether to run a recipe according to the user's
task and review project commands before execution.

Optional `version_check` declares a project-selected executable and
expected version line for a visual recipe. Discovery reports the declaration
as unverified. See [recipe version preflight](../workstations/visual-comparison-capture.md#check-a-recipe-tool-version)
for selection, execution and result fields.

`basaltw agent visuals check RECIPE --repository PATH --json` explicitly runs
one declared recipe and retains its output, settings and environment evidence.
This separate command is useful for post-refresh rendering checks; manifest and
doctor remain prerequisite/discovery observations. See
[project visual checks](../workstations/visual-comparisons.md#run-a-project-check) for execution
scope, private artifacts and project-owned verification.

For a Blender project, declare `blender` and a recipe such as
`["blender", "--background", "scenes/validation.blend", "--render-output",
".artifacts/render-", "--render-format", "PNG", "--render-frame", "1"]`.
Record scene, camera, engine, device, frame, and resolution in project capture
settings; the recipe does not prove desktop or GPU readiness. Keep recipes
limited to non-secret commands. Each array/object is limited to 100 entries,
each string to 256 characters, and the entire declaration to 64 KiB.

`project_source` identifies the declaration used; `current_deployment` is the
mapping for the current branch, or `null` when undeclared or detached. Missing
`dev` and `staging` mappings are explicitly reported as unknown. The command
does not infer destinations from CI scripts, AWS credentials, or branch names.
Keep the declaration updated alongside changes to the project's deployment
configuration. Builds, tests, Git, and native rendering retain their existing
toolchains and commands.
