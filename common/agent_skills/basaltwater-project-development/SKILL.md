---
name: basaltwater-project-development
description: Implement and verify project changes, choose a stack, iterate, refresh previews or publish commits.
metadata:
  managed-by: basaltwater
---

# Project development

Follow project and session rules. Preserve unrelated work. Inspect affected
callers, configuration and tests. Verify the outcome through the user path,
run project checks and review the diff for scope and secrets. Report gaps.

Use the dedicated test node, test VMs or CI for disposable container tests.
Reserve development hosts for [critical container checks](references/containers.md#choose-the-test-host).

Keep job handles. Prefer notifications or spaced polls. Check effects before
retrying. Use [bounded reads](references/tool-output.md#capture-and-inspect)
for missing output. Before handoff or context loss,
[checkpoint](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/handoffs.md)
the revision, dirty state, open jobs and next action. Keep evidence private.
Update plans and checkpoints in place. Keep current status, decisions and
acceptance in the plan. Use Git history for prior revisions and private
evidence for individual runs.

## Iterate on the outcome

When asked to iterate, fix and retest material findings. Check adjacent
paths, competing causes and the original request. Respect review scope.
Continue until a fresh pass finds no useful change, a user limit applies
or a blocker prevents progress. Report coverage and why you stopped.

## Keep development previews current

For web apps, sites and browser games, find this checkout's authorized
preview. Trace any forward to its origin. Check hot reload, rebuild and
restart or republish the same snapshot as needed. Preserve access, verify
a changed resource at the actual route and leave it running. Report failures
or missing access.

Use `basaltwater-web-gateway` for managed routes. Share the verified managed
HTTPS URL and review path for another device. Loopback works locally or
via [T3](references/collaborative-preview.md). New exposure or production
deployment requires authorization.

## Publish authorized work

Check earlier commits, index and working tree against the full request.
Review the staged diff. Isolate mixed hunks or use `git commit --only -- PATH ...`
for whole files. Verify the commit and outgoing range against the current
remote. After pushing verify remote inclusion and report work left local.

## Bound optimization work

Set a baseline, quality gates, minimum benefit and [budget](references/optimization.md).

## Specialist procedures

- [Resume work](../basaltwater-catch-up/SKILL.md) · [Review a diff](../basaltwater-code-review/SKILL.md) · [Manage a PR](../basaltwater-pull-requests/SKILL.md)
- [Architecture and stack](references/architecture.md) · [Regression examples](references/guided.md) · [Local project memory](references/project-memory.md)
- [Rootless Podman](references/containers.md) · [Electron testing](references/electron-testing.md)
- T3 [connection](references/t3-workflows.md#establish-the-execution-environment) · [project setup](references/t3-workflows.md#project-commands-and-worktree-setup) · [issue to PR](references/t3-issue-to-pr.md) · [visual replies](references/t3-visual-replies.md)
