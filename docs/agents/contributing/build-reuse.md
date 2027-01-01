# Build reuse

`lib.builds.reuse` lets one finished `--build-on` build serve several deployments
of a commit. The operator view is
[Reuse one build on several servers](../../services/deployments-selected-builder.md#reuse-one-build-on-several-servers).

It works because a build never learns its destination: requests carry commands
and environment from the committed manifest without rendering them. Keep it that
way, or add the new input to the reuse key.

Reuse stays on the controller. Builder and target protocols are unchanged. A
target already trusts the bundles that its enrolled controller principal stages,
and it checks a copy's request digest, descriptor, files and runtime like those
of any other bundle.

## Reuse key

`reuse_key()` returns `INPUTS-TAGS`, two SHA-256 digests, or `None` for a plan
that must build.

- `INPUTS` covers the builder host, observed versions of the required tools,
  commit, manifest digest, platform and the request's components.
- `TAGS` covers the tag names and object IDs verified in the snapshot's Git
  bundle. It is all zeros when the manifest sets `build_reuse` to `ignore-tags`.
  Keeping it apart lets delivery explain a build that differs in nothing else.

The source snapshot digest is left out because separate clones of one commit pack
their Git history differently. The repository URL is left out because the commit
ID already identifies the content. Request limits are left out because they
decide whether a build finishes, not what it produces.

The builder reports one version for each tool. If it changes another installed
Node version that a project selects, the key stays the same until the kept build
expires. `--rebuild` covers that case.

## Delivery

For each reserved application, delivery looks for a build with the same key:
first an earlier application of the same delivery, then the cache. It writes a
copy with `readdress_artifact()` and compares its recorded toolchains with the
builder's latest report. After the ordinary unpack verification it saves
`staging` with `reused_from` as the first durable phase of reuse. An interrupted
copy leaves the application `reserved`. A retry removes that copy and starts
over. A verification failure discards the copy and falls back to building
even when the cache entry cannot be removed.

`--rebuild` skips the cache. Applications of one delivery still share its build.
The setup journal retains this choice during recovery. Saved profiles omit it.

## Cache

`BuildCache` keeps `KEY.bundle` and `KEY.json` as private files in
`<workspace>/build-cache`. Setup adds builds after it succeeds, so an interrupted
or rejected deployment never supplies one. A reused build keeps its original age.

`setup_retention.prune_build_cache()` enforces seven days, 4 GiB in total and
8 GiB of remaining free space. The free-space limit stays above what source
preparation needs, so kept builds do not cause a storage refusal. It runs before
each new attempt, when a build is added, and in daily user cache maintenance.
Pruning and publication hold a lock on the directory. Readers hold none: they
verify the bytes they copy, and a vanished entry means a build.
