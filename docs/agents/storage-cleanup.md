# Storage cleanup reviews

When a disk is full or close to it, run `basaltw agent doctor --capability host --json`
first. Compare home with root and measure before removing anything.

Start a one-time inspection in **Agents → Agent tools → Review disk cleanup**
or use a fresh **Review storage cleanup** template. Saved prompts stay unchanged.

## Host evidence and approved cache operations

[Measure candidates](storage-cleanup-evidence.md#host-evidence-and-approved-cache-operations).
Rank them in the summary with sizes and retention decisions.
[Propose one bounded follow-up](storage-cleanup-follow-up.md).
Removal needs separate approval. Verify reclaimed space afterwards.

## Directories that should go later

Set a [lifespan](../reference/cli-agent-diagnostics.md#directory-lifespans) with
an end date or a written condition. Daily cleanup removes dated directories.
Review written conditions during each storage cleanup.

## Podman image cleanup

[Podman](storage-cleanup-caches.md#podman-image-cleanup) · [Go build cache](storage-cleanup-caches.md#go-build-cache-cleanup)
· [Shared caches](storage-cleanup-caches.md#shared-cache-conventions)
