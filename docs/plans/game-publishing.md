# Game publishing status

Status: VM-local publishing controls and upload workflows are available through
the panel and CLI. The [operator guide](../workstations/game-publishing.md)
defines the current contract and limits. Provider account behavior, real uploads,
and destination rendering remain unqualified on live test destinations.

## Current boundary

| Area | Current status | Qualification needed |
| --- | --- | --- |
| Tools and authentication | Butler and SteamCMD are managed per owner; login stays VM-local and secrets do not pass through the controller. | Verify supported CLI versions, remote login prompts, session reuse, and local logout on disposable accounts. |
| Builds and jobs | Scheduled jobs prepare and retain completed artifacts for approval; explicit uploads have durable dispatch and reconciliation state. | Exercise receipts, interruption, duplicate prevention, cancellation, and recovery against private test destinations. |
| Build intake | The panel imports GitHub release ZIPs and completed directories, including a mounted builder share. | Exercise a complete private GitHub import and a builder export on the publishing VM. |
| Build runners | [Publisher registrations](../workstations/publishing-runners.md) route builds to idle private Actions runners and queue requests while capacity is occupied. | Verify queue recovery, label routing, lost responses and the release handoff with a disposable private repository. |
| Promotion | itch.io channel uploads and non-default Steam beta promotion have explicit controls; Steam default release remains manual. | Verify provider readback, stale-target refusal, and manual Steamworks handoff with an authorized test app. |
| Public writing | Drafts and translations require exact human review; editor handoffs are supported. | Verify provider rendering and language round trips; automatic post adapters remain unavailable until separately qualified. |

## Safety boundaries

- Build uploads do not authorize public writing or default-branch release.
- Build requests dispatch a trusted build workflow on GitHub. Preparation
  and upload use completed artifacts and saved destinations. The publisher
  never executes repository build commands.
- A beta channel is not assumed private. An itch.io channel upload can affect
  players immediately.
- Unknown provider outcomes require inspection or explicit reconciliation;
  they are not retried as if nothing happened.
- Credentials and provider sessions remain on the VM. A same-user agent still
  has the authority of that account and is not sandboxed by this workflow.

Use [release communications](game-release-communications.md) for the current
review, translation, promotion, and human-publication boundaries. Keep live
qualification on operator-selected private projects and test apps.

## Ideas for the next publishing improvements

1. **Release timeline.** Bring preparation, playtesting, approvals, uploads
   and storefront confirmations together by version. Link each event to
   its receipt and show the next unresolved step. Start with partial
   rollouts where one destination succeeded and another needs attention.
2. **Storage planner.** Show how much space a cleanup would recover and
   which builds must stay for release history, pending reviews or rollback.
   Count shared archives once. Preview the selection before any removal.
3. **Translation review.** Group drafts by source revision and storefront.
   Show which languages need review, highlight edits since the previous
   source revision and flag missing links or placeholders. Keep each
   language approval independent.
4. **Launch rehearsal.** Let an operator walk through a planned release
   without uploading. Combine existing readiness checks with archive
   selection, destination audiences, scheduled writing windows and manual
   Steamworks steps. Report unknowns and rerun the checks at approval.
