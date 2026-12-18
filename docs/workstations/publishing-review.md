# Review a game release

Use these checks alongside the [publishing workflow](game-publishing.md).

## Rehearse a launch

Open a project's release picker, choose a version and edition, then select
**Rehearse launch**. The publisher reads the selected release again and
checks its archive mappings, storage, local account state and unresolved
uploads. A changed selection sends you back to review the current files.
For a Git build it checks the completed version on disk.

Walk through Testing and Default. Check the audience for each itch.io
channel and the order of the previous-release, version and Default switches in Steamworks.
Scheduled writing is listed by destination, so check which posts apply
to this release. Times are in UTC. A rehearsal never starts preparation,
uploads, approves text or changes a storefront.

Return to the release picker to prepare files. At upload approval the
panel checks the prepared destinations again. If local warnings or
scheduled writing have changed since the form was shown, review the
updated information before submitting again. Actual provider access and
archive contents still need verification during the release.

## Trace a release

In the release review expand **Release timeline**. The timeline brings
the saved Testing and Default records for that review together in time
order. Follow a build, rollout or upload link to inspect its evidence.
For a partial rollout, check the suggested next step and the individual
destinations below it before retrying. Reconciliation requires checking
the storefront first.

The timeline reflects the retained records, including the latest linked
attempt and observation for each destination. It is not a log of every
poll. A recorded Steam switch and a switch verified by Steamworks are
labelled separately.

## Plan storage cleanup

Open **Publishing → Tools → Storage planner**, or follow the link from
**Prepared builds**. The estimate uses recorded file sizes, including
compressed GitHub archives on each mount. It excludes unknown sizes and
externally supplied ZIPs. A shared archive counts once and only when the
selection includes every build using it.

Select up to 15 builds, choose **Preview cleanup** and check the versions,
destinations and estimated savings. **Preview removal** on a single build
opens the same review. Confirm only after checking the selection. The
publisher validates it again, keeps upload receipts and queues file
removal for the preparation worker. Offline storage is retried later.

Protected builds show the reason, such as a pending text review, active
upload, unresolved result, Steam release or version branch. Finish
pending work before planning cleanup again.

## Review translations

Open **Publishing → Tools → Writing and translations**. Each destination
and source revision has a group. Choose a language to open its exact draft
or use **Import a draft or translation** for a missing language. Select
the matching destination and source revision. A language marked missing
has no current translation for that source.

When revising a source, select **Replaces revision** to preserve the link.
**Changes since previous source** shows removed and added text. Older
revisions saved without this link cannot be compared automatically.
Replacing a source invalidates its translations and approvals.

Compare the source and final text. The panel flags differences in the
number and spelling of HTTP links and common placeholders such as
`{player}`, `{{title}}` and `%1$s`. These checks are advisory. Verify
localized links, punctuation and any project-specific formatting by hand.
Each language and destination still needs its own review.
