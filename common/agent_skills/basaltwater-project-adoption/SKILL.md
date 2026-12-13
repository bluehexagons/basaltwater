---
name: basaltwater-project-adoption
description: Connect native project builds, CI, cleanup or publishing workflows to Basaltwater.
metadata:
  managed-by: basaltwater
---

# Project adoption

Start with the requested outcome and the project's existing commands. Inspect
Git status, applicable instructions, manifests, CI, release scripts, artifact
paths and ignore rules. Read files before editing. Preserve useful automation,
unrelated work and native builds on machines without Basaltwater.

## Choose the integration

| Goal | Procedure |
| --- | --- |
| Build, test pushes or deploy a component | [Rehearse a build](references/build-ci-publishing.md#rehearse-a-build) |
| Map release archives to Testing and Default | [Rehearse publishing](references/build-ci-publishing.md#rehearse-publishing) |
| Add T3 actions or a sparse worktree setup | [Project commands](../basaltwater-project-development/references/t3-workflows.md#project-commands-and-worktree-setup) |
| Classify generated output or add a cleanup adapter | [Artifacts and cleanup](#artifacts-and-cleanup) |

Keep native commands and pins in the project. Record prerequisites, checks
and platform differences once. Point `AGENTS.md` there and to existing preview
build, refresh and verification commands. Use shared skills for environment
procedures. Keep private routes, account details and raw evidence outside Git.
See [project standards](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/project-standards.md).

Run the affected native checks. Distinguish local results from remote worker,
deployment, storefront or native runtime qualification. Report remaining gaps.
A configuration change alone grants no publication or deletion authority.

## Artifacts and cleanup

Keep the project's existing cleanup tools. Separate reproducible output,
private review captures and curated history. When no convention exists,
consider `artifacts/generated`, ignored `artifacts/review` and a sanitized,
indexed `artifacts/archive/YYYY-MM-DD--milestone`. Protect source, media,
sessions and archives.

Inspect optional `.basaltwater/cleanup.json` with
`basaltw agent storage project /absolute/repo --json`. Use `--policy PATH`
for another relative path. Inspection reads metadata only. Review scripts
and preview argv as untrusted code before running them.

When no cleanup tool exists, [define generated rules](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/project-cleanup.md)
for disjoint generated directories. Exclude tracked markers and review
evidence. Preview with
`basaltw agent storage clean-generated /absolute/repo --rule RULE_NAME`.
Removal requires authorized scope and explicit `--apply`.
