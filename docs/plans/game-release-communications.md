# Game releases, posts and translations

VM-local release records, explicit Steam beta promotion, human-reviewed drafts
and translations, and provider-editor handoffs are available. See
[publishing status](game-publishing.md) and the
[operator guide](../workstations/game-publishing.md). Live provider behavior,
destination rendering and automatic publication remain unqualified.

## Review and delivery contract

- Steam default/public release and rollback are human Steamworks actions.
  Beta promotion requires a separate explicit grant and exact BuildID.
  Treat beta visibility as public or unknown until verified.
- Bind human approval to final content, author, project, locale, destination,
  assets, formatting, visibility, scheduled window and release dependency.
  Recheck that approval under dispatch ownership. Payload changes invalidate
  the affected approval and queued submission. Require independent review for
  every translation.
- Record approvals only through the authenticated, CSRF-protected human panel
  action. Keep credentials and sessions VM-local. Preserve the exact build and
  content identities, per-destination results and media digests. Inspect unknown
  submissions before any retry.
- Distinguish uploads, beta promotion, editor handoffs, drafts and verified
  publication. Record operator-reported vs provider-observed completion.
  Treat external edits as new revisions that require review.

## Remaining work

1. **Qualify the existing paths.** Use authorized test projects to verify upload
   and explicit beta promotion, stale-target refusal, provider readback, and
   English/Spanish Steam announcement and itch.io devlog handoffs. Human review
   checks final rendering and translation, including edits.
2. **Add media and final-format preview.** Bind assets, captions and alt text
   by digest. Validate terminology, placeholders, links, size, Unicode and
   provider locale mapping. Recheck affected approvals on change. Maintain a
   reviewed editor handoff for destinations without an accepted mapping.
3. **Qualify one publication adapter.** Verify supported authentication,
   idempotency, inspect/write calls and limits against provider documentation.
   Require exact revision, account and project binding, remote identity, and
   explicit draft/live results. Pause on UI challenges, edits, revoked approval,
   ambiguous responses and partial outcomes.
4. **Extend schedules and destinations.** Give each post one scheduler owner.
   Pin UTC, display timezone, allowed lateness and release dependency. Require
   fresh review for changes and explicit provider cancellation for remote
   commitments. Verify released pages and reconcile partial multi-destination
   submissions before continuing.

Exercise approval, cancellation, staleness, duplicate and interrupted delivery in
temporary fixtures first. Live claims require authorized destinations and
reviewed test posts.
