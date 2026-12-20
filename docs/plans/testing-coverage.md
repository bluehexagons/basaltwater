# Test coverage and next checks

[Testing](../testing/README.md) explains the test environments and evidence
levels. Each topic below summarizes selected checks and remaining gaps. Use
the [release matrix](../release-qualification.md) for exact-candidate acceptance.

<a id="current-coverage"></a>

- [Build, delivery and panel](testing-coverage-delivery-and-panels.md)
- [Host and storage](testing-coverage-hosts-and-storage.md)
- [Network, workstations and agents](testing-coverage-workstations.md)

## Surface

Selected live work covers Debian QEMU, unprivileged LXC and physical Proxmox,
plus bounded CachyOS and Windows workflows. Profiles and optional combinations
need separate acceptance. To inventory the command surface, run
`python3 scripts/inventory_test_surface.py`. To select automated tests, run
`python3 run_tests.py --list-suites` and see the
[contributor checks](../agents/contributing/README.md#standard-checks).

## Next useful checks

1. Extend shared-host qualification to broader GitHub actors, repository scopes,
   event types, public ingress and remaining crash and storage boundaries.
2. Exercise off-host restore, hard-mounted network storage and faulted native
   filesystem observations on disposable fixtures.
3. Qualify longer provider-backed agent runs, interruption recovery and approved
   distribution package upgrades.
4. Extend panel and exporter qualification to the production lifecycle,
   interrupted setup/removal and power loss.

Use [live-test workflows](../testing/continuing.md) to select a bounded run.
Update the affected row in place. Retain exact revisions and raw proof in the
owning evidence records.
