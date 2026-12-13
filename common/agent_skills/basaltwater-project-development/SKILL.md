---
name: basaltwater-project-development
description: Implement, verify and iterate on project changes, including refreshing existing development previews.
metadata:
  managed-by: basaltwater
---

# Project development

Read applicable project instructions, then inspect the checkout, relevant
callers, tests and configuration. Follow local full-file rules. Preserve
unrelated work. Use native project commands and acceptance checks. The active
session governs tools, browser access and delegation.

## Work and verify

- Reproduce the issue or identify an observable outcome. Verify the change
  through the affected workflow and review the diff for scope and secrets.
- Keep verbose logs private. Return status, actionable failures and evidence
  paths. Recover missing output after truncation. For noisy commands use
  [capture and bounded reads](references/tool-output.md#capture-and-inspect).
- Keep the job handle. Prefer completion notifications, otherwise space polls.
  After a timeout check the same job and reconcile effects before retrying.
- Report what changed, what passed and gaps. Before handoff or context loss,
  [checkpoint](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/handoffs.md)
  the tested revision, dirty state, decisions, open jobs and next action.
  Keep personal infrastructure, business details and raw evidence outside Git.

## Iterate on the outcome

For “keep improving” requests, map the main workflows, sample representative
cases and prioritize by impact. Fix and verify each material finding, then
check adjacent paths or alternative causes. Revisit the original brief after
each pass. Continue until a fresh pass finds no worthwhile in-scope change,
the user’s limit is reached or a concrete blocker prevents further progress.
Report coverage and why you stopped. Respect review-only and planning requests.

## Keep development previews current

For web apps, sites and browser games, check for an authorized preview of this
checkout. Distinguish a live server, forward and copied snapshot even when
names match. Follow project commands to check hot reload, rebuild and restart,
or republish the same development snapshot. Keep its access settings and
leave it running. Verify a changed resource at the exact route.

Use `basaltwater-web-gateway` for managed routes. Loopback works on the VM or
through [T3 preview](references/collaborative-preview.md). For another device,
share the verified managed HTTPS URL including the review path. Report refresh
failures or missing access. Create exposure or deploy to production only within
the requested scope.

## Publish authorized work

Reconcile the full request with local commits, index and working tree, including
earlier passes. Review the entire staged diff. Isolate mixed hunks or use
`git commit --only -- PATH ...` for whole paths to preserve unrelated staging.
Verify the resulting patch. Before pushing, review the outgoing range against
the current remote branch. Verify remote inclusion after pushing, recheck local
state and account for any requested work still local.

## Bound optimization work

Set a baseline, quality gates, minimum useful benefit and finite
[experiment budget](references/optimization.md).

## Specialist procedures

| Need | Open |
| --- | --- |
| Project setup, UI design or authorized delegation | The corresponding project-adoption, frontend-design or subagents skill |
| Shared decisions, todos or secret-file references on managed Linux | [Account-local project memory](references/project-memory.md) |
| Disposable test environment | [Rootless Podman](references/containers.md) or [Electron by platform](references/electron-testing.md) |
| T3 | [Connection and skills](references/t3-workflows.md#establish-the-execution-environment), [project actions](references/t3-workflows.md#project-commands-and-worktree-setup), [issue to PR](references/t3-issue-to-pr.md) or [visual replies](references/t3-visual-replies.md) |
