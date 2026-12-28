---
name: basaltwater-project-development
description: Implement and verify project changes, run Electron or container tests, iterate, refresh previews or publish commits.
metadata:
  managed-by: basaltwater
---

# Project development

Check project and session rules, callers, configuration and tests. Preserve
unrelated work. Verify the user path, run project checks and review the diff
for scope and secrets. Report gaps. [Find local guidance](../basaltwater-docs/SKILL.md)
when the procedure is unclear.

Before running parallel tests, builds or concurrent verification jobs, check
the host's CPU budget, available RAM and cgroup memory limits
(`basaltw agent context` or `basaltw agent resources --json`). Default to
serial runs (`JOBS=1`, no `make -j`) on small, shared or memory-constrained
VMs (`<= 4` CPUs, `<= 8 GiB` effective memory limit, or active memory/swap
pressure).

Use the dedicated test node, test VMs or CI for disposable container tests.
Reserve development hosts for [critical container checks](references/containers.md#choose-the-test-host).

Keep job handles. [Recover lost output](references/tool-output.md#keep-the-original-run)
and check effects before retrying. Before handoff or context loss,
[checkpoint](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/handoffs.md)
the revision, dirty state, open jobs and next action. Update plans in place.
Use Git for prior versions and keep individual run evidence private.
Give trial copies and builds you leave behind a [lifespan](references/tool-output.md#give-finished-work-a-lifespan).

## Iterate on the outcome

When asked to iterate, fix and retest material findings. Check adjacent
paths, competing causes and the original request. Respect review scope.
Continue until a fresh pass finds no useful change, a user limit applies
or a blocker prevents progress. Report coverage and why you stopped.

## Finish multi-part assignments

Keep each requested outcome and its verification check visible while working.
After a progress update, preview, or checkpoint, continue with the next
authorized action. Reconcile prior effects before retrying. If one item is
blocked, finish the independent items and record the specific blocker and
resume point for the affected item. Before the final response, check every
requested outcome against the latest evidence and identify any work that
still needs attention.

## Keep development previews current

For web apps, sites and browser games, check `basaltwater-web routes --project . --json`
for managed LAN sites, previews and linked forwards on this host (and
`basaltwater-web routes --json` plus `basaltw agent memory list --project . --json`
when working in a worktree, checking older unlinked routes or looking for an
external LAN host). Trace any forward to its origin. Check hot reload, rebuild
and restart or run `basaltwater-web site refresh NAME --json` as needed.
Preserve access, verify a changed resource at the actual route and leave it
running. Report failures, missing access or hosts outside this VM clearly.

Use `basaltwater-web-gateway` for managed routes. Share the verified managed
HTTPS URL and review path for another device. Loopback works locally or
via [T3](references/collaborative-preview.md). New exposure or production
deployment requires authorization.

## Publish authorized work

Compare the full request with earlier commits, index and working tree.
[Isolate unrelated edits and verify the outgoing range](references/publishing.md).
After a push confirm remote inclusion and report work left local.

## Bound optimization work

Set a baseline, quality gates, minimum benefit and [budget](references/optimization.md).

## Specialist procedures

- [Resume work](../basaltwater-catch-up/SKILL.md) · [Review a diff](../basaltwater-code-review/SKILL.md) · [Manage a PR](../basaltwater-pull-requests/SKILL.md)
- [Architecture and stack](references/architecture.md) · [Regression examples](references/guided.md) · [Local project memory](references/project-memory.md)
- [Rootless Podman](references/containers.md) · [Electron testing](references/electron-testing.md)
- T3 [connection](references/t3-workflows.md#establish-the-execution-environment) · [project setup](references/t3-workflows.md#project-commands-and-worktree-setup) · [issue to PR](references/t3-issue-to-pr.md) · [visual replies](references/t3-visual-replies.md)
