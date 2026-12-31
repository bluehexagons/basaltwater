# Check releases and live services

[Documentation index](deployments.md)

A project declares both kinds of check in `basaltwater.json`. Basaltwater runs
them, so a project needs no scheduled CI jobs or manual release checklist.

| Check | Runs | On failure |
| --- | --- | --- |
| `release_check` | On the server, once for each new release, before it receives traffic | The previous release stays in service |
| `live_checks` | From another machine, on request or on an interval | You get a notification |

Use a release check for anything the new build can prove by itself. Use a live
check for what a visitor depends on, such as DNS, certificates, the tunnel, a
stale deployment or a site that Basaltwater does not host.

## Release checks

`health` only proves that a service answers. Add `release_check` to a `service`
component to run a real request through it:

```json
{
  "name": "api",
  "type": "service",
  "build": "CGO_ENABLED=0 go build -o bin/api ./cmd/api",
  "binary": "bin/api",
  "artifacts": ["bin/api"],
  "port": "auto",
  "health": "/health",
  "release_check": "{{release_dir}}/bin/api -check http://127.0.0.1:{{port}}"
}
```

The program must be part of the release and its path must start with
`{{release_dir}}/`. The simplest choice is a check mode in the service itself.
It runs directly, without a shell, so `$`, `%` and interpreters are refused.
It accepts the same [templates](deployments-runtime.md#service-options) as
`exec`.

The check starts once `health` passes. It runs as the service's user in the
same sandbox and receives `runtime_env`. It has no access to `env_file`,
`runtime_binding` secrets or writable paths. A nonzero exit status or a run
longer than two minutes rejects the release. Read its output on the server:

```bash
sudo journalctl -u 'basaltwater-release-check-*' -n 60 --no-pager
```

### With `--build-on`

The check works the same way. Its program must be a self-contained x86-64
executable covered by the component's exports. It is part of the target's
[runtime grant](deployments-selected-builder.md), so the first deployment after
you add or change it needs updated authority:

```bash
basaltw patch app.example.com --build-target-auto
```

A rejected release leaves the target ready for the next one. Fix the project,
push it, then add `--retry-build-setup` to the command that failed:

```bash
basaltw deploy app.example.com --retry-build-setup
```

## Live checks

Name each check and give it a command:

```json
{
  "version": 1,
  "components": [],
  "live_checks": {
    "public": {
      "argv": ["node", "scripts/check-live.mjs"],
      "every": "1h",
      "timeout": 300
    }
  }
}
```

- `argv` is one command, run without a shell. `directory` and `env` work as they
  do in [`ci` steps](../agents/project-manifests.md#repository-owned-ci-workflows).
- `every` is an interval from `15m` to `7d`, such as `1h` or `1d`. A check
  without it only runs on request.
- `timeout` is in seconds, up to 3600. The default is 600.

A check passes when it exits with status 0. Print the reason for a failure last:
that line becomes the notification. Save screenshots and other evidence in
`BASALTWATER_EVIDENCE_DIR`, which scheduled runs set.

For a static site, [`check-site`](../reference/cli-project-workflows.md#prepare-and-check-a-manifest)
is often enough. It fails if a page or a file that it loads is missing. One check
covers up to 20 pages, including sites of other projects:

```json
"live_checks": {
  "site": {
    "argv": ["basaltw", "manifest", "check-site", "https://example.com/", "https://example.com/guide/"],
    "every": "1d"
  }
}
```

Run the checks from a checkout with:

```bash
basaltw manifest live-checks
basaltw manifest live-checks --check public
```

### Run them automatically

Choose a machine that stays on and is not the server being checked. An agent VM
works well. Turn them on once:

```bash
basaltw patch agents.example.com --live-checks
```

This installs `basaltwater-live-checks.timer`, which looks for due checks every
15 minutes. It finds the projects checked out in `~/repos`, or in the directory
set with `--agent-workspace`, that:

- have `live_checks` with an interval on their default branch, as last fetched
  or pushed there; and
- belong to the GitHub account that `gh` is logged in to on that machine.

A new project is picked up on the next run. The checks themselves come from a
separate copy of the default branch on GitHub, so you can add, change or remove
them by pushing. Deleting a project's last checkout there stops its checks.

If the search fails, such as after the GitHub login is lost, known projects stay
watched and you are notified.

To check another repository, such as one that belongs to an organization or is
hosted elsewhere, give its URL. Combine it with the search or use it alone:

```bash
basaltw patch agents.example.com --live-checks --live-checks https://github.com/example-team/game
```

The checks run the repository's code as the setup account, with its files and
credentials. That is why projects of other owners are only listed by
`--scheduled` until you select them by URL. The machine needs the
tools the checks use. Node is chosen from the project's `.nvmrc` or `engines`.
A private GitHub repository uses the account's GitHub credential.

Results go to the machine's [notification targets](notifications.md):

- A failed check runs again after 90 seconds before it is reported.
- A lasting failure is repeated once a day. Recovery is reported once.
- If the machine itself is offline, nothing is reported and the check is
  repeated on the next run.
- You also hear about a repository that cannot be cloned, a copy that is a day
  out of date and a manifest that is not valid.

See the last results on that machine, with the path of each failure's output:

```bash
basaltw manifest live-checks --scheduled
```

Using `--live-checks` again replaces the selection. `--no-live-checks` removes the
timer. Copies and results stay in `~/.local/state/basaltwater/live-checks`.
