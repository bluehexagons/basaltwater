# Deployments and manifests

`basaltw` deploys a repository with `--deploy DOMAIN GIT_URL`. A repository
can use automatic project-type detection, or place a `basaltwater.json` file at its
root to describe one or more static sites and services explicitly. The manifest
is validated before deployment; an invalid file stops deployment instead of
falling back to automatic detection.

See [build systems](build-systems.md) to choose between target builds, selected
builders, webhooks and Actions runners. [Complete example projects](../examples/builds/README.md)
include ready static, Python static and combined SPA/Go applications with
matching enrollment templates.

Use `basaltw manifest init --dry-run` to propose a manifest from Node, Go,
full-stack, or static project structure, then `basaltw manifest init` to create
it. Existing files are preserved. Review the generated commands, output, and
service settings before deployment; see [project tooling](../agents/project-tooling.md)
for inference limits, CI workflows, and project Node selection.

For ordinary target builds, `--dry-run` performs a shallow clone into disposable
local staging and validates the repository type and `basaltwater.json` without
updating the persistent Git cache before target setup begins. It does not execute
repository build commands; projects should run those commands in CI as a separate
build preflight.
Repositories with the same final name (for example, two different `site.git`
URLs) receive distinct upload paths based on their complete URLs. Deployment
source trees must not contain symlinks or special files; the controller checks
this before reading the manifest or uploading the source.
Git URLs must not contain embedded HTTP credentials or query strings. An optional
`#branch=NAME` or `#tag=NAME` selects an explicit branch or tag. Add
`&public-udp=off` to run a deployment without its
[public UDP listeners](#several-deployments-of-one-server), or use
`#public-udp=off` alone with the default branch. All other fragments are
rejected. Quote URLs with selectors:

```bash
basaltw setup server_web web.example.com deploy \
  --deploy app.example.com 'https://github.com/example/app.git#branch=main' \
  --deploy stable.example.com 'https://github.com/example/app.git#branch=release/stable'
```

Each source selector receives its own cache and upload path. Setup fetches the
selected ref on every run and stops if it is missing, including during dry runs.
Without a selector, every cache refresh checks the repository's current default
branch, including changes to that default since the cache was created. If Git
cannot determine it, setup stops instead of using a stale branch. Empty
repositories and clones without a checked-out HEAD commit are also refused.

For ordinary target builds, cache refresh and staging share a repository lock.
Automatic Git maintenance finishes in the foreground, and staging uses Git's
transfer protocol to create an independent clone with the original remote URL.
This avoids copying object files that maintenance may move or remove. A staging
failure stops setup with a nonzero exit status before the setup payload is sent;
batch summaries record it as a failed command.

Use the [controller's GitHub credential](../agents/git-access.md#github)
for GitHub HTTPS repositories. For other private repositories, ordinary target
builds support the controller's Git credential helper or SSH key. Selected-builder
deployments use HTTPS and can use the controller's global Git credential helper.
Displayed commands also replace sensitive URLs from older saved configurations
with a placeholder that must be filled in before replay.

### Several deployments of one server

Branches of one repository usually carry the same manifest, so each copy claims
the same [public UDP port](deployments-manifests.md#public-udp-listeners), and only
one service on a host can own it. Turn the listener off for the other copies:

```bash
basaltw patch web.example.com \
  --deploy game.example.com 'https://github.com/example/server.git#branch=main' \
  --deploy beta.example.com 'https://github.com/example/server.git#branch=beta&public-udp=off'
```

The manifest must pass the port as `{{udp_PORT}}` so setup can replace it with
`0`. Setup refuses the option when the port is written literally.

The choice is saved with that destination. To undo it, deploy the destination
again without `public-udp=off`. To move a listener, change both destinations in
one command; setup deploys the one releasing the port first. A destination left
out of the command keeps its running service, and on builder-backed targets its
saved grant, so it still owns its listener. On builder-backed targets, add
`--build-target-auto` when the choice changes, because saved grants cover the
listener.

## Choose a topic

<a id="build-on-a-saved-builder"></a>
- [Deploy through a saved builder](deployments-selected-builder.md) Preflight, build/delivery boundaries, retention, and recovery.

<a id="basic-deployment"></a>
<a id="manifest-shape"></a>
<a id="static-site"></a>
<a id="godot-web-application"></a>
<a id="static-site-plus-api-service"></a>
- [Deploy and write application manifests](deployments-manifests.md) Basic deployment, schema, and static, Godot, and API examples.

<a id="service-options"></a>
<a id="runtime-and-update-behavior"></a>
<a id="validation-and-troubleshooting"></a>
- [Configure services and diagnose deployment](deployments-runtime.md) Runtime options, update behavior, validation, and troubleshooting.
