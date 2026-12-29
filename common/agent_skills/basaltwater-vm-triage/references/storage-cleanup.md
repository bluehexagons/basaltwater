# Storage and session review

Start with metadata. Inspect only the largest relevant roots in detail.
Repeat `--path` for multiple targets.

```bash
basaltw agent storage inspect --summary --json
basaltw agent storage inspect --path /exact/directory --json
basaltw agent storage list-artifacts --json
basaltw agent storage lifespan list
```

- Check `inspection_context` before comparing owners. `1000 0 1` alone cannot
  identify host root. With `proc_self_pid_matches=false`, `ps` may fail with
  `lookup self`. Inaccessible processes, Go metadata or Podman leave activity
  unknown. Request host evidence. Avoid chown, reinstall and unchanged retries.
- Use `basaltw agent storage keep-artifact ID --json` before relying on
  [scratch data](https://github.com/bluehexagons/basaltwater/blob/main/docs/reference/cli-agent-diagnostics.md#disposable-output)
  registered for daily removal.
- For each lifespan with status `review`, check its written condition against
  current project evidence. If it is met, record why with `lifespan met`.
  Suggest a [lifespan](https://github.com/bluehexagons/basaltwater/blob/main/docs/reference/cli-agent-diagnostics.md#directory-lifespans)
  for finished trials and review copies that should stay for now.
- Bound file count and bytes. For [authorized workers](../../basaltwater-subagents/references/model-selection.md#current-workload-choices)
  send metadata or redacted excerpts with offsets. Keep transcripts, databases,
  base64 and raw logs private.

## Bounded classification

Use `cleanup_convention` and [cache policy](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/storage-cleanup-caches.md#shared-cache-conventions).
Candidate sizes precede activity checks. Preview first. Apply only within
approval after checking active workloads.

| Target | Preview and retention |
| --- | --- |
| Playwright and NVM | `basaltw agent storage downloads --json`. Review each reason. Keep browsers for unregistered projects too. Verify toolchain locks and checksums. Preserve installed dependencies and export templates. |
| npx, Node compile and Yarn 2+ | The same preview. [Daily rules](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/storage-cleanup-caches.md#npx-entries) keep running tools, installed Node versions and archives a lockfile names. Yarn 1's `~/.cache/yarn` is only labelled. `~/.amplify` is installed software. |
| npm | Inspect `_cacache` metadata. Even offline `npm cache verify` deletes entries. Authorized `npm --cache /exact/cache cache clean --force` evicts content. Preserve config and active `_npx`. On EROFS check partial effects even if size is unchanged. Never bypass the restriction. |
| Go | `basaltw agent storage clean-go-build --json`. Respect activity deferrals. The guard recognizes waiting `go run` wrappers. Preserve modules and toolchains. |
| Rootless Podman | `basaltw agent storage clean-podman --json`. Review [creation age and references](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/storage-cleanup-caches.md#podman-image-cleanup). Old unused tagged images and abandoned unmounted Buildah containers can qualify. Pin with `io.basaltwater.keep`. Preserve ordinary containers, pinned or mounted builders, volumes and persistent caches. Broad pruning can delete cache mounts. |

Go and Podman previews take `--apply` for authorized removal.
For tasks, `storage_operation=review` supplies timestamped host previews.
Propose one [fixed operation](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/storage-cleanup-evidence.md#host-evidence-and-approved-cache-operations)
(`npm-content-cache` for default `~/.npm/_cacache`, `go-build-cache` or
`podman-images`). Use workspace mode, existing directory, fresh persistence,
once, no network, temporary writes or extra grants. These recheck activity
and policy on the host without a model, custom paths or prompt commands.

## Retention decision

- **Sessions** — check active, scheduled, shared and resume dependencies
  in the owner app. Checkpoint or export useful context. Index selected
  media with provenance. Obtain explicit [retention approval](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/session-retention.md).
  Use verified owner removal controls only. T3 archive and settle promise
  no reclamation. Never edit session files or SQLite or call internal helpers.
- **Projects** — `basaltw agent storage project /absolute/repo --json` reads
  `.basaltwater/cleanup.json` or `--policy relative/path.json` without execution.
  Review the [project layout](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/project-cleanup.md) and commands.
  Preview `basaltw agent storage clean-generated /absolute/repo --rule RULE_NAME`.
  Before approved `--apply` stop relevant jobs. Grant writes only to selected
  directories and parents for isolation. Preserve mixed evidence roots.
  Script and agent rules use their own workflows.

Report ranked paths, measured bytes, retention and next action. Propose
one exact cleanup or identify the missing decision. Once authorized,
recheck targets, apply and compare available space before and after.
