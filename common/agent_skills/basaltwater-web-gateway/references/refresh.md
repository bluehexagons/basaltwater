# Keep an existing development site current

When editing a project whose local development site is already set up and
authorized, refresh that site as part of the work. Do the required build,
publication, or restart yourself instead of asking the user to run it. A
read-only review does not authorize a refresh, and this does not authorize
production deployment or exposing another project.

Use `basaltwater-web routes --project . --json` to find supervised previews
for the exact checkout, or `basaltwater-web routes --json` for the whole
account inventory. On older installations use `preview list --json`,
`forward list --json`, and `site list --json`. Check the project's instructions
and service configuration to confirm the route belongs
to the checkout you are editing. For a static snapshot, confirm its site name,
profile, and build or export settings from the project and site record. A
matching name alone is insufficient, especially with multiple worktrees.
Preserve its URL, ports, upload limit, environment, database, and other runtime
data. Follow the project's development instructions:

- With working hot reload, verify the changed page or resource through the
  existing HTTPS route; source edits alone do not prove it refreshed.
- For a managed preview that needs rebuilding or reloading, run
  `basaltwater-web preview restart NAME --wait 60 --json`. This reruns its
  saved launch command and checks HTTP readiness without replacing the route.
  If the command executes a compiled binary, build it first.
- For a forward whose process belongs to an existing user service, inspect
  `systemctl --user show UNIT -p WorkingDirectory -p ExecStart -p Environment`
  locally to confirm it runs this project, then restart that service yourself.
  For example, a verified `go run ./cmd/server` service needs its own user
  unit restarted after Go or embedded frontend edits; substitute the observed
  unit name rather than assuming one from another installation.
  Keep environment output private. Do not restart the gateway, T3 Code, or
  another project's service to refresh this application.
- For a copied static publication, rebuild and publish the same site after the
  final source edits. Reuse the exact site name, profile, and build or export
  settings from the project. Verify the updated snapshot and its served files
  with `site verify` as described in [static publications](static-sites.md).

After a restart, check service activity and use `basaltwater-web preview url NAME`
or `basaltwater-web forward url NAME` for the exact live HTTPS address. Verify
a changed resource or behavior there. A Godot snapshot can share the same name
on a different URL. Use [forward checks](forwards.md) for listener readiness
and `basaltwater-web site doctor NAME` for snapshot readiness.
Inspect the scoped service logs on failure and repair the cause within the
development task. Check the route's `client_url` when the user will open it
from another device. For a forwarded service, use the
[exact page resolver](forwards.md) with `--client`. Report the verified client
link or any unresolved refresh or access failure.
Leave a working development site running.
