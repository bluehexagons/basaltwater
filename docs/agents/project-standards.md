# Project development standards

These standards describe optional Basaltwater integration for software projects.
Debian is the default managed environment; CachyOS and Windows 11 provide
additional development/testing profiles. Basaltwater supplies shared tooling,
skills and reference workflows. Projects retain their native toolchains and adapt the
standards to their own needs. Installing Basaltwater is not a prerequisite for
editing, building or testing a project.

## Shared environment, native project behavior

Keep project-specific commands, dependency pins, export presets, tests, fixtures
and release requirements in the project. Document the canonical commands once in
its README or contributor guide. Keep `AGENTS.md` focused on local constraints
and links to those commands and relevant shared skills.

Claude Code 2.1.277 and later read `AGENTS.md` when no `CLAUDE.md`,
`.claude/CLAUDE.md` or `CLAUDE.local.md` is in the working directory or above
it. Adding any of those makes Claude read only the `CLAUDE.md` files, including
a personal `CLAUDE.local.md`. Import `@AGENTS.md` from that file or keep one
instruction file. Check **Memory files** in `/context all` from a new session.
[Claude Code AGENTS.md](https://code.claude.com/docs/en/memory#agents-md)

Antigravity loads rules cumulatively from the workspace folder up to the
repository root (`<dir>/{AGENTS,GEMINI}.md`, `<dir>/.agents/{AGENTS,GEMINI}.md`,
and immediate `.md` files in `<dir>/.agents/rules/` or legacy `.agent/rules/`,
not subfolders below the workspace), plus global `~/.gemini/{AGENTS,GEMINI}.md`,
`~/.gemini/config/{AGENTS,GEMINI}.md`, and `~/.gemini/config/rules/*.md`.
Single rule files truncate at 24,000 bytes after expanding `@[label](path)`
includes, and global plus `always_on` rules share a 20,000-token aggregate
budget; once exceeded, the largest files demote to `- <path>: <description>`
pointers. [Antigravity rules](https://antigravity.google/docs/rules)

Use Basaltwater for environment preparation, runtime selection, browser and
desktop access, development gateways, agent coordination and guarded cleanup.
Prefer small adapters describing project paths and commands over copies of
shared infrastructure. A native bootstrap or wrapper is useful when it performs
project-specific work; it should not silently install or configure Basaltwater.

On another environment, install the documented native prerequisites and run the
same project commands. Optional integration features may require additional setup
or manual steps. Describe that route next to the integration, including its
limits; do not maintain a second implementation solely to hide the absence of
Basaltwater. Keep ordinary CI and native build/test commands independent of
optional panel, gateway, broker or agent services.

## Select supported components

Start with [architecture and stack choices](../../common/agent_skills/basaltwater-project-development/references/architecture.md)
for a new project. Recheck upstream support, the target platform, project
pins and the actual artifact before adopting a version. These examples were
checked **2026-12-13**. They describe options for projects using Basaltwater.

- [Node.js](https://nodejs.org/en/about/previous-releases) lists 26 as LTS.
  Starting with 27 the release cycle changes. Use the published status and
  [project runtime selector](project-runtimes.md) instead of assuming that
  odd versions always skip LTS. Check the lockfile's package manager too.
- [Python](https://devguide.python.org/versions/) lists 3.15 and 3.14 in
  bugfix support. Check wheels, the oldest supported interpreter and the
  deployment distribution before adopting new syntax or native dependencies.
- [Vite](https://vite.dev/guide/build) chooses a Baseline target per major.
  Check the actual minimum browser, embedded webview and required web APIs.
  Run the built result at its deployed base path and exercise deep links.
- [SQLite](https://www.sqlite.org/whentouse.html) fits many local workloads.
  Keep [WAL](https://sqlite.org/wal.html) on one host. Check the linked
  library for the March 2026 WAL reset fix or a vendor backport before
  relying on concurrent writes and checkpoints. Use a [consistent backup](https://www.sqlite.org/backup.html)
  and test a restore.
- [PostgreSQL](https://www.postgresql.org/support/versioning/) 19 reached
  general availability on November 19. Verify hosting, extensions, backup
  tooling and upgrade paths before selecting a major. Use a current patch
  release on the supported branch the project can operate.

## Documentation and private operational state

Repository documentation contains reusable procedures, project contracts and
sanitized verification summaries. Use fictional hosts, storage names, accounts
and repository URLs, with reserved example domains. Keep intentionally public
project and upstream URLs when they identify the software being documented.

Personal infrastructure is private even when it contains no credentials. Keep
actual host/IP mappings, deployment inventories, storage layouts, account paths,
raw logs and captures in private state outside Git, such as
[local project memory](agent-memory.md). A request to operate or test a user's
infrastructure does not authorize publishing its details. Include specific
personal details in tracked files only when the user explicitly requests it.
Apply the same rule to private business information: customer identities,
nonpublic repository inventories, internal workflows and unpublished release
plans. Use synthetic data in tests as well as documentation.

Keep product-specific setup and examples in a dedicated integration guide,
linked from the general capability documentation. An integration must not make
one project's repository layout, tools, host assignments or release process a
requirement for other projects. Keep runtime support and public upstream
attribution where they document an actual supported capability.

Apply this boundary to examples, manifests, plans, handoffs and evidence archives.
Summarize tested behavior and limits without identifying the operator's systems;
retain exact endpoints, paths and job handles in the private evidence record.
Review selected evidence for infrastructure details and user data before moving
it into Git. Redacting passwords or labeling an artifact curated is insufficient.

Keep each active plan to the current outcome, constraints, remaining work and
acceptance. Update it in place as scope or status changes. Move durable
procedures to the owning guide. When a project finishes, retain the decisions
and operating details people still need, then remove redundant plans and
reports. Use Git history for changes over time and private work records for
raw evidence and handoffs.

## Platforms and verification

Name each project's intended development and runtime targets. Document meaningful
differences, such as shell requirements, toolchain versions, graphics support and
export templates. Avoid hardcoded Debian home paths in portable project config.
A shell script can remain a Linux workflow with a documented equivalent editor
or native command on Windows; it need not grow a second framework.

Report the platform and checks actually exercised. A successful Debian build or
cross-platform export does not establish a native Windows 11 or CachyOS runtime
test. Keep costly platform qualification separate from fast developer checks
unless the project requires it for every change. Preserve existing useful CI.

## Adopt only what helps

Start with a read-only report. Run it again after changing scripts, CI or
output paths to find files that no longer match the project.

```bash
basaltw manifest survey
```

The [project adoption skill](../../common/agent_skills/basaltwater-project-adoption/SKILL.md)
covers each file it lists, with examples. The
[project development skill](../../common/agent_skills/basaltwater-project-development/SKILL.md)
covers scoped changes, checks and waiting for jobs. Projects do not need every
manifest, standard directory or optional service.

For reusable rootless Podman test images and task container cleanup, follow the
[container lifecycle reference](../../common/agent_skills/basaltwater-project-development/references/containers.md).

For artifacts, distinguish reproducible output from review evidence and curated
history. Follow [project cleanup conventions](project-cleanup.md), preserving
existing layouts when useful. Reuse the shared generated-output remover instead
of copying deletion logic; existing native cleanup tools remain valid. Policies
and guidance describe scope rather than granting standing deletion permission.
Use the [Linux temporary storage policy](../operations/linux-temporary-storage.md)
when selecting scratch, cache and retained output paths.

When a project exposes a recurring environment gap, improve the owning shared
Basaltwater tool or skill and keep only the project-specific configuration in
that repository. Document the native fallback and any verification still needed.
