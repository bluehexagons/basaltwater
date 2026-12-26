# Review a game release

Use these checks alongside the [publishing workflow](game-publishing.md).

## Rehearse a launch

Open a project's release picker, choose a version and edition, then select
**Rehearse launch**. The publisher reads the selected release again and
checks its archive mappings, storage, local account state and unresolved
uploads. A changed selection sends you back to review the current files.
For a Git build it checks the completed version on disk.

Walk through each step, from itch.io or Testing to Default. Check the audience
for each itch.io channel and the order of the Steam branch switches.
Scheduled writing is listed by destination, so check which posts apply
to this release. Times are in UTC. A rehearsal never starts preparation,
uploads, approves text or changes a storefront.

Return to the release picker when you intend to upload. **Publish to
itch.io** and **Upload to Testing** start their release step immediately.
Each fetches the selected files and queues the upload when preparation
finishes. Check the destination and visibility before clicking.

## Play a prepared browser build

To test **before** uploading, open the individual web destination over
HTTPS. Select **Choose GitHub release**, select the exact archive, then
**Prepare build**. For an existing preparation, open it from **Prepared
builds**. Check the version and archive digest. Select **Play this build**
and use **Open game** or copy the displayed HTTPS link to your phone.

The publishing account needs a [managed HTTPS gateway](../services/internal-web-publishing.md)
with a client-accessible preview route and space for a temporary copy.
The panel verifies the prepared digest, including when it has to unpack a
retained archive. It starts one supervised preview per owner on a separate
port with the gateway's existing access restrictions. It never runs the
game on the server or sends it to a storefront.

Keep the URL private. Anyone who can reach the gateway and has the link
can play for one hour. The URL can appear in browser history and proxy
logs. **Stop playtest** removes the route and temporary files. After one
hour the server refuses game requests and discards its payload. Stop the
expired playtest to release the listener before starting another.

Check launch, sizing, controls and sound in the frame. Its sandbox blocks
persistent storage and service workers. Threaded exports can need additional
isolation headers. Use a restricted itch.io testing page to confirm host
behavior. Return to the same prepared build to upload when ready.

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
