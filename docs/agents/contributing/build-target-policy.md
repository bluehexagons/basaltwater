# Target deployment policy

`lib.builds.target_policy` supplies pure authorization and projection helpers to
the [typed target service](build-target-service.md). The installed SSH
entrypoint composes that service with admission, artifact verification, runtime
validation and activation. These helpers perform no I/O themselves. Ordinary
local deployments keep their existing build-on-target behavior.

## Administrator policy

`parse_target_policy()` accepts a decoded mapping or raw UTF-8 JSON bytes and
returns a detached, sorted schema-1 policy. Pass raw bytes to reject duplicate
JSON keys. The document is limited to 4 MiB, 256 applications, 128 distinct
principals and projects, 128 applications per principal, 4096 principal to
application grants, and 100 named components per application. Every grant is
explicit; there are no wildcard or ambient grants.

```json
{
  "schema": 1,
  "applications": {
    "shop": {
      "project": "shop-source",
      "principals": ["deploy"],
      "deployment_root": "/srv/basaltwater/apps/shop",
      "platform": {"os": "linux", "architecture": "x86_64", "baseline": "debian-13"},
      "limits": {"artifact_bytes": 2147483648, "artifact_entries": 100000},
      "components": {
        "web": {"type": "static", "domain": "shop.example", "path": "/"}
      }
    }
  }
}
```

Each application binds one build project, allowed authenticated principal
labels, an administrator-selected absolute deployment root, Debian 13 x86-64,
artifact byte and entry ceilings, and exact component route owners. Roots must
use safe canonical absolute path characters, cannot overlap another
application's root, and must have distinct target-generated service identity
basenames. The reserved `.basaltwater_shared` state path is not a deployment
root.

Domains are normalized to lowercase without a terminal dot; URL paths are
normalized by removing a trailing slash except for `/`. Conflicting normalized
domain/path routes are rejected across the policy. These checks are lexical;
the [managed installer](build-target-setup.md) provisions safe deployment
parents, and activation owns creation and verification of the application root.

This is a policy document, not an enrollment envelope. Managed enrollment also
requires public keys and record/byte limits, with lowercase principal slugs of
at most 32 characters. See the [complete target template](../../examples/builds/build-target.example.json)
and [operator instructions](../../examples/builds/README.md#enrollment-templates).

## Typed deployment projection

`parse_target_deployment(value, request=...)` requires exactly `schema`,
`application`, `project`, `platform` and `components`. Each component must match
the build request by name, type and exact artifact exports. The complete set of
component names must match. Routes must then match the application's named
policy routes exactly.

Every component contains `name`, `type`, `domain`, `path` and `artifacts`.
Static components also require a relative `output` covered by the exports,
using the manifest and Nginx character set `[A-Za-z0-9_./-]+`, and a boolean
`spa`. Nested output paths are allowed when an export covers them. Services
require a literal relative `binary` covered by the exports and may include a
safe `health` URL path. Services may include a `runtime` mapping, also supported
on the administrator's named service route. Its canonical value must match the
grant exactly; an existing route without `runtime` grants no runtime overrides.
Mismatches raise `RuntimeNotApprovedError` with the changed setting names, never
their values.
The wire `binary` remains the safe executable export, including for exec services.
Top-level execution, environment, secret and identity override fields are rejected.

`lib.manifest_serving.parse_runtime()` validates this mapping through the ordinary
manifest parser. Supported fields are `exec`, `port` (`auto` or 1024–65535),
`runtime_env` (string values), `working_dir`, `sqlite_backup`, `backup_retention`
(1–100), and `public_udp` (ordinary port/optional hostname records). Missing
settings canonicalize to auto port, empty environment/listeners, null working
directory/SQLite path, and retention 10. `exec` is optional and must identify the
same release-root executable as `binary`. Commands and environment values reject
systemd expansion. Working directories may be canonical release-relative paths
(including `.`), or use exact `{{release_dir}}`,
`{{shared_dir}}` or `{{data_dir}}` roots with literal safe suffixes; SQLite paths
must use `{{data_dir}}`. `runtime_binding` accepts one literal binding ID and
participates in exact runtime authorization and the admission digest. Literal
`env_file` paths remain unsupported. The target-local root-owned registry supplies
file paths and exact release-root/component scope; see
[runtime bindings](../../services/runtime-bindings.md). Pure policy parsing does
not load that registry; target admission and activation revalidate it locally.
Each runtime mapping is bounded to 64 KiB. Duplicate UDP listeners and fixed
service ports are rejected across policy applications, and activation checks
retained applications before changing releases. Delivery plans without UDP listeners
run first, so one deployment can release a port before another claims it.
`{{udp_PORT}}` templates must be resolved before a runtime reaches a policy.
Runtime values enter canonical binding digests but never build requests or
capability responses.

The projection contains no build commands or build environment. The service
binary is checked for safe relative syntax, templates, systemd expansion and
export coverage, but this helper does not inspect whether the artifact exists
or is executable.

## Authorization and capabilities

Call `authorize_target_deployment(policy, principal=..., application=...,
request=..., deployment=...)` with `principal` from authenticated transport
state. It revalidates the policy and build request, checks principal, project,
platform, artifact ceilings, full component set and exact routes, then returns
`{"bindings": ..., "bindings_sha256": ...}`. Bindings are detached private
data and include the fixed deployment root. Hashing uses canonical compact
UTF-8 JSON with sorted keys and SHA-256. The caller should pass the digest to
`DeploymentAdmissionStore.reserve()` and keep the private bindings outside the
ledger. The build admission store persists only the digest.

`capabilities_for_principal()` returns only that principal's application and
project IDs, routes, platform, and artifact ceilings. It excludes deployment
roots, artifact paths, executable paths, build commands, environments, secrets,
and service identities. Unknown principals get an empty application map.

These functions do not authenticate, load policy, reserve a generation, read or
verify artifact files, check ELF compatibility, or activate anything. A target
transport must reserve intent before submitting a builder job, and a later
activation caller must recheck current policy, admission identity, artifact
integrity, and runtime compatibility. Standard local deployment behavior is
not changed by this module.
