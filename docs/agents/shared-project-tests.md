# Shared project tests

Run from a trusted, prepared Antistatic checkout on Linux. Install the pinned
Node versions and locked dependencies in each selected checkout first.
The pilot runs project code as the caller. It requires Linux process and
file locking support and a local account home shared by the calling threads.

## Check the worktrees

```bash
basaltw manifest check-t3-worktree --antistatic --json
basaltw manifest check-t3-worktree /work/game --animator /work/editor --translations /work/catalogs --json
```

The game defaults to the current directory. The other defaults are
`antistatic-animator` and `antistatic-translations` beside the **primary**
game checkout from Git's worktree list. Explicit paths are relative to the
caller. Grouped checks resolve HEAD, check committed sparse rules and required
files, verify package roles and inspect installed Node and npm for each root.
They report dirty state, package versions and the installed catalog version
(null if absent). Equal versions alone cannot establish equal draft contents.
Use the [single-repository check](project-manifests.md#t3-code-project-actions-and-worktrees)
for other refs. Neither preflight installs packages or runs project scripts.

## Run or follow a gate

```bash
basaltw manifest tests changed --path app/src/os/terminal.ts
basaltw manifest tests status
basaltw manifest tests wait RUN_ID --timeout 300 --json
basaltw manifest tests status RUN_ID --json
basaltw manifest tests changed --base origin/main --reuse
```

Each local foreground request prints its ID and report path to stderr. Leave the
owner running. Other threads can follow the ID from any directory. Status
reports a successful observation even for a failed test. Wait returns the
test outcome. A caller wait timeout exits 124 and leaves the run alone.
Queue timeout defaults to 7200 seconds, wait to 3600, both accept 1–86400.
Use `--json` for one result on stdout. Read the project exit code separately.

One account runs one managed gate or encounter suite at a time in submission
order. The runner checks memory and evidence space, limits Antistatic playback
and lint to one worker and sets serial build hints.
A known memory or disk shortage below 512 MiB leaves the first request
queued. Status shows the blocking ID or reason in `waiting_for`.
It takes the game's existing common Git lock so standalone VM gates also
exclude managed work in linked trees. Separate users and unsupervised npm
commands do not participate in the account queue. A standalone lock holder
has no managed run ID.

The runner saves the project's `test:changed -- --list` plan, then runs the
same selection with an aggregate report. Without repeated `--path` arguments
it pins the upstream or `origin/main` fallback, or the requested `--base`.
A plan with no applicable tests has a gate log and no aggregate JSON.
Matching requests that overlapped can share a pass. Add `--reuse` to also
accept earlier passes up to one hour old on this boot. The inputs include
HEAD, index, tracked and nonignored untracked bytes, names, links, deletions,
owner modes, argv, plan, selected runtime, child environment, project npm
configuration, installed modules and native addon. The runner rechecks inputs
and evidence before reuse.
Ignored build outputs, external services and other host changes can still
affect behavior. Use `--fresh` after such changes to bypass all reuse. Reuse
supplies evidence only and does not populate another worktree's build directories.

Reports and logs stay under `~/.local/state/basaltwater/project-tests`.
Submissions retain the newest 20 settled runs plus active work. Keep important
evidence separately in private storage. The Linux owner drains adopted
descendants. Losing a queued owner interrupts that request. Losing a running
owner blocks the queue with `cleanup-uncertain` until a verified new boot.
Inspect surviving processes and logs before recovery. Never delete active locks.

## Replay challenges and preview translations

```bash
basaltw manifest tests encounters --json
basaltw manifest tests encounters --case boot --draft-locale de --animator /work/editor --translations /work/catalogs
```

The game owns `basaltwater-encounters.json` (UTF-8, up to 1 MiB).
Version 1 maps 1–32 unique names to Animator encounter inputs in `cases`.
Repeat `--case` to filter. Use one or two fighters and an explicit difficulty,
input steps and expected outcome (`active`, `lost` or `won`). For example,

```json
{
  "version": 1,
  "cases": {
    "opening": {
      "encounter": "practice",
      "difficulty": "normal",
      "players": ["Scout"],
      "steps": [{"frames": 30, "port": 0, "input": {"hmove": 1}}],
      "expect": "active",
      "capture": true
    }
  }
}
```

The runner passes the selected absolute game path to Animator, prepares the
game once and records the actual agent-play reproduction data, transcript,
outcome, engine logs, PNG and renderer in the run directory. Each case needs
Animator's `play encounter --out` support. Captures default on and require a
working renderer. A failed assertion fails the suite and keeps its evidence.
Set `--draft-locale` to a catalog basename such as `de` or `pt-br` to redirect
the game worker's translation import to temporary copies of that Fluent file
and English. The installed dependency, lockfile and tags stay untouched.
Review the images and run the game's normal catalog audits separately.

## Hand off to Windows

Use a configured, trusted OpenSSH alias with a verified host key, noninteractive
authentication and a signed-in interactive Windows account with hardware GL.
The worker needs Python 3.11+ as `python.exe`, Git, the native `basaltw.exe`,
the project's fnm runtime and a clean prepared game checkout at the requested
full commit. No source is pulled or reset. Paths below refer to that worker.

```bash
basaltw manifest tests windows --worker qa-win --project 'F:\Repos\game' --commit "$COMMIT" --json
basaltw manifest tests windows --worker qa-win --project 'F:\Repos\game' --commit "$COMMIT" \
  --artifact 'F:\CI\game.zip' --sha256 "$ZIP_SHA256" --json
```

The controller sends the bundled Python adapter over SSH. It submits
`test:windows`, then the [supervised smoke](../workstations/windows-test-sessions.md).
It checks the clean commit between phases, waits for terminal receipts,
checks readiness and profile removal, and records the renderer and captures
from both launches. Optional package checks require the trusted SHA-256 of
the exact downloaded Windows CI ZIP. Supply a flat package or a ZIP with
one wrapping directory. The adapter checks the digest, package version,
commit and DLL, then runs the existing engine smoke against that extraction.
It never rebuilds the package.

The local result is under `~/.local/state/basaltwater/windows-tests`. Native
task logs, receipts and images remain on the worker. Use the printed IDs with
`basaltw desktop develop status`, `logs` or `wait` there. If SSH disconnects,
inspect `desktop develop list --project PATH` before any retry. Desktop smoke
does not qualify physical controllers, real audio or a clean installation.
