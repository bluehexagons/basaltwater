---
name: basaltwater-project-adoption
description: Adopt Basaltwater project standards, set up builds and CI, or connect release archives to publishing while preserving native project tooling.
metadata:
  managed-by: basaltwater
---

# Project adoption

Use this skill to adopt Basaltwater project standards or set up a project's
build, CI or publishing workflow. A conversion request authorizes ordinary,
reversible source, configuration, and documentation edits within its scope.
Keep the change incremental and preserve useful project conventions.

Basaltwater is the primary supported development environment, with Debian as
the default. Projects may also develop or test on CachyOS and Windows 11.
Adopt the shared standards and tools without making Basaltwater a prerequisite
for native builds, tests or editing. See the
[project standards](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/project-standards.md)
for the division between shared environment support and project-owned behavior.

## Discover before changing

- Inspect `git status`, root and relevant nested `AGENTS.md` files, README and
  contributor guidance, and the native project manifests, task runners, CI, and
  existing scripts. Read target files fully and preserve unrelated work.
- Identify how developers install dependencies, build, test, lint, format, and
  package the project. Prefer existing tools and canonical commands; document
  the smallest useful developer setup and check commands in the project's
  established guidance. Do not add optional files just to match a template.
- Inventory existing artifact, cache, log, and cleanup conventions. Adapt the
  project-owned scripts and guidance, then curate useful agent instructions
  into focused project guidance. Avoid imposing Basaltwater-specific code
  constraints on the project's source.

## Build, CI and publishing

For these requests, follow the [project setup guide](references/build-ci-publishing.md).
Identify the desired output first. A CI-only package, a deployed service and
a game distributed through a storefront use different settings. Keep the
project's native commands runnable independently. Start with read-only
inspection and review the exact scripts before running project code.

## Adopt incrementally

- Propose a short, ordered set of changes based on gaps that matter to this
  project. Preserve working layouts, existing cleanup formats, and native build
  and test workflows. Make only the requested conversion and needed supporting
  edits; avoid replacing files wholesale or duplicating documentation.
- Keep `AGENTS.md` concise: record project-specific setup, canonical checks,
  meaningful constraints, and pointers to deeper docs. Add or update it only
  when it improves discovery or correct work.
- For a project with a Basaltwater development preview, include a pointer in
  `AGENTS.md` to its build, refresh, and verification commands so fresh threads
  know which preview to keep current. Keep private route details outside Git.
- Document native prerequisites and commands once, then reference the shared
  Basaltwater skills for environment setup, browser/deployment support, cleanup
  and agent coordination. Keep project-specific adapters; avoid copying shared
  infrastructure into every repository. Keep personal endpoints, host/storage
  inventories, account paths and operational notes in private state outside Git;
  use fictional examples unless the user explicitly requests publishing details.
  Retain intentionally public project/upstream references. Offer a manual or
  additional-setup route when a shared helper is unavailable. Record actual
  platform verification; a Linux export targeting Windows does not establish
  Windows runtime testing.
- Verify each relevant build, test, lint, or check command after changes. If a
  check is too costly or unavailable, state that and give the exact command for
  the project owner to run. Report what changed and any remaining conversion
  gaps.
- For a T3 Code project, put useful shared actions in `t3.json` and invoke the
  existing project commands. Adopt sparse worktrees only when fewer tracked
  files materially help setup or agent work. Check the intended commit and
  required inputs with `basaltw manifest check-t3-worktree`, then verify the
  actual project setup in a disposable T3 worktree. See the
  [T3 project actions and worktrees guide](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/project-manifests.md#t3-code-project-actions-and-worktrees).

## Artifacts and cleanup

- Keep reproducible generated outputs, uncurated review captures/logs, and
  curated archival evidence distinct. Integrate with project-owned cleanup
  scripts and their established formats where present; do not require adopting
  a JSON policy. The optional adapter is `.basaltwater/cleanup.json`.
- For Basaltwater cleanup metadata, run
  `basaltw agent storage project /absolute/repo --json`; add
  `--policy relative/path.json` for a custom adapter path.
  It reads project metadata and describes JSON policy; it does not execute a
  cleanup action. A policy can describe script argv with preview/apply commands,
  built-in generated-output removal, or agent curation rules and archive paths.
  For a project without native cleanup tooling, declare exact disjoint directories
  with `strategy: generated`; preview using
  `basaltw agent storage clean-generated /absolute/repo --rule RULE_NAME`.
  Removal requires explicit `--apply` and authorized scope. Select generated
  children instead of parents containing tracked markers or review evidence.
  Keep existing scripts when they are useful. Read the policy and cleanup script
  before trusting them. Treat script argv and preview/apply commands as
  untrusted project code; inspect them and preview before any explicitly
  requested cleanup run.
- If the project has no suitable artifact layout or cleanup convention, use
  `artifacts/generated` for reproducible outputs,
  private storage outside Git for raw captures/logs, or an explicitly ignored
  `artifacts/review` directory. Use `artifacts/archive/YYYY-MM-DD--milestone`
  only for selected evidence reviewed for secrets, personal infrastructure and
  user data, with a sanitized index and provenance. Protect curated archives.
  Preserve source, media, sessions, and worktree evidence by default; never
  bulk-read private sessions or logs just to classify them.
- See the [Basaltwater project cleanup guide](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/project-cleanup.md)
  when defining or reviewing a cleanup adapter.

## Context and delegation

Keep repository exploration and file reads proportional to the requested
conversion. For useful bounded classification of filenames, build outputs, or
logs, discover the live model and delegation catalogs; consider `gpt-6-luna` at
high reasoning on standard service, or xhigh when the classification is
demanding, only if both interfaces support those settings. Do not delegate a
small coupled edit. When delegating, use the installed subagent workflow,
assign a narrow read-only or isolated scope, and avoid sending private session
data by default.

Wait for builds and tests through their existing job handle or completion
signal. When polling is unavoidable, space checks according to expected runtime;
do not repeatedly request unchanged progress or reread bulk logs.
