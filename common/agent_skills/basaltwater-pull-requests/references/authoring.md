# File a PR or reply to feedback

## Publish the tested change

Check the [outgoing range](../../basaltwater-project-development/SKILL.md#publish-authorized-work)
and existing PRs for the head branch. Verify the destination, including
fork ownership and the base of each stack layer. Keep unrelated commits out.
Check [automatic merge settings](readiness.md) before updating an open PR.
Preserve contributor text and credit.

Lead with the user-visible failure. Replace “Update queue handler” with
“Keep a retried upload from creating two jobs”. Explain when it happened,
why this change fixes it and any rollout risk. Under **Verification** give
the scenario, observed result, permanent coverage and untested paths.
Check the returned URL, base, head, draft state and rendered body.

## Post an authorized comment

Read the current thread and check the claim against the latest head.
Replace “Fixed” with the change, commit and evidence, for example
“Retrying the same upload now returns the existing job. The lost-response
test passed.” Cite a specific counterexample when disagreeing.

Follow repository and user attribution preferences. By default add a short
disclosure to agent-written comments using the human-readable model name
reported by the session. If unknown, identify the coding agent without
guessing a model. Keep verbatim user text, commits and PR descriptions
free of added signatures. Verify the posted URL and content before resolving
a thread within scope. After an uncertain send, look for the reply before retrying.
