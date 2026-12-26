# Debian VM diagnosis

```bash
basaltw agent doctor --capability host --json
```

Add `--capability t3code` for managed T3 and `--tool NAME` for a required
client. Critical disk pressure or failed maintenance makes host unhealthy.
Check memory, swap, agent storage, timers and pending reboot warnings independently.

## Pressure and exits

- Inspect `workload_limits` or `basaltw agent resources --json`. Affinity
  and inherited cgroup quotas can shrink guest capacity. Size concurrency
  using measured CPU, memory and storage demand.
- Check current availability and pressure. Ballooning can shrink RAM below
  a historical peak with unknown time and capacity. T3 totals include builds
  and child agents. Inspect `t3_service.memory_accounting` for anonymous memory,
  cache, limits and cumulative OOM events.
- T3 agents share a memory limit, so builds can stall while the VM has free
  RAM. The reported events cover one agent only. For all of them read
  `memory.events` and `memory.pressure` in
  `/sys/fs/cgroup$(systemctl --user show app-t3code-agents.slice -p ControlGroup --value)`.
  A rising `high` count with `full` pressure means agents are waiting. Run fewer
  builds at once or clear your own files from a memory-backed `/tmp`.
- Compare snapshots within one known service invocation, `counter_epoch` and
  scope (local or hierarchical). Keep missing counters unknown. Neither exit
  137 nor one `oom_kill` attributes a victim or proves a leak. Correlate logs
  with job times.

## Space and storage

When a disk is full or low on space, check root and home independently. Rank [storage candidates](storage-cleanup.md)
by measured size, active use, retention and rebuild cost. Partial results
are lower bounds. Allocated bytes can exceed reclaimable space.

For SDK copies check graph-root space via `--container-storage` on host
doctor or `basaltw agent containers inspect --engine podman --json`.
Estimate uncompressed bytes, copies and reserve with
`basaltw agent containers preflight --engine podman --image-bytes N --json`.
Shared layers can inflate estimates. Preserve SDK caches and referenced
workloads. [Container capacity](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/project-container-builds.md#container-storage-and-sdk-headroom)

## Service and rendering failures

- For T3 check collection issues in
  `basaltw agent diagnostics --service t3code.service --window 24h --priority 4`.
  Doctor `--fix` can configure the GitHub helper, rebuild a runtime and
  enable or restart the service. Reserve it for authorized repair.
- For explicit graphics startup tests use
  `basaltw agent graphics doctor --context xvfb --json`. Software GLX readiness
  leaves frame correctness, real desktop, GPU timing, HDR and latency open.

## Support snapshot

```bash
basaltw agent support-bundle
```

For unattended inspection print the snapshot, omit `--fix` and `--record`
and report blocked probes. Never bypass access limits. Otherwise save to a
new private file with `--output ~/agent-support.json` if needed.

The bundle includes versions, Boolean credential health, doctor results,
service counters, timers and aggregate T3 log metadata. Compare setup
snapshot and running checkout separately. `--container-storage` adds aggregates.
Browser inventory is passive. Use `--browser-smoke` only for relevant,
authorized startup checks on provisioned hosts.

Review before sharing. Keep credential and session files, home paths, logs,
prompts, Git identity, changed names and repository contents private.
