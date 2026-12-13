# Distribute game builds from a publisher

Open **Publishing → Runners** on the [publishing VM](game-publishing.md).
Each private GitHub project has its own list of runners and workflows.
GitHub schedules the jobs. The publisher records its requests and keeps
storefront credentials and approvals on the publishing VM.

## Connect a runner

1. [Set up a GitHub Actions runner](../services/github-runner.md) for the
   private repository. Give each host a distinct custom label with
   `--ci-label`, for example `export-linux-01` and `export-linux-02`.
   Include the human GitHub account used on the publisher in
   `--ci-allowed-user`. Confirm the runners appear in the repository’s
   **Settings → Actions → Runners**. Keep the unique labels exclusive to
   these runners across all groups accessible to the repository.
2. Install GitHub CLI with `--gh` on the publisher. Sign in under
   **Git & credentials**. GitHub requires repository admin access to
   [list runners](https://docs.github.com/en/rest/actions/self-hosted-runners#list-self-hosted-runners-for-a-repository)
   and Actions write access to
   [dispatch workflows](https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event).
   The publisher reuses this login. No runner registration token goes to it.
3. Import the private repository in **Publishing → Projects**, or link it
   from **Project settings**. Select **Build runners → Find runners**.
4. Choose the runner and its unique label, enter the active workflow filename
   from the default branch and choose **Register runner**. Register additional
   hosts for the same workflow only when they can perform the same build.
   For different platforms, use separate workflows and select the appropriate
   runners for each. **Unregister** removes only that publisher mapping.

## Prepare the build workflow

Use a trusted build-only workflow on the repository’s protected default
branch. The publisher sends the default branch as the workflow ref and
the release version as an input. The version does not select a Git ref.
Review the workflow and its permissions before registering it. GitHub
executes every step it defines, including any side effects.

This example assumes the repository has a script that builds the checked-out
commit and attaches a versioned ZIP to the matching GitHub Release.
Replace the script with the project’s build and release packaging steps.
Keep storefront uploads out of the workflow.

```yaml
name: Package game
run-name: Package ${{ inputs.version }} on ${{ inputs.runner_label }}
on:
  workflow_dispatch:
    inputs:
      runner_label:
        type: string
        required: true
      version:
        type: string
        required: true
permissions:
  contents: write
jobs:
  package:
    runs-on: [self-hosted, "${{ inputs.runner_label }}"]
    steps:
      - uses: actions/checkout@v4
        with:
          persist-credentials: false
      - name: Build and attach release archive
        env:
          VERSION: ${{ inputs.version }}
          GH_TOKEN: ${{ github.token }}
        run: ./scripts/package-release "$VERSION"
```

Use a runner with the project’s toolchain installed. The workflow must honor
`runner_label`. The publisher checks the active filename and current runner
inventory. GitHub controls the actual assignment. A successful run alone
does not verify a release archive.

## Start and monitor builds

Choose a workflow and enter a version such as `v1.2.3`. Select **Start build**.
The publisher checks the repository ID, privacy, default branch, current
runners and recent dispatches again. It picks the least recently assigned
idle runner with a matching ID and unique label. The publisher supports
20 registrations per project and requires a complete inventory of at most
100 repository runners.

### When all matching runners are occupied

**Waiting for runner** means the publisher saved the request locally.
You can close the tab. The panel scheduler checks capacity about once a
minute while requests are waiting and resumes after a restart. The oldest
eligible request goes first. A busy Windows runner, for example, does not
hold up builds that can use an idle Linux runner. Each project can have
30 waiting requests. The publisher blocks duplicate open requests for the
same workflow and version.

**Build requests** shows queue positions and the next scheduled check.
The list refreshes while you wait. Editing a form pauses live updates.
Use **Cancel request** to remove a waiting build. Once GitHub accepts it,
**Queued on GitHub** links to the run. Manage that run in Actions.

- If a capacity check fails, the publisher retries with increasing delays
  of up to 15 minutes. Check GitHub sign-in, repository access and labels.
  **Refresh runners** checks again now.
- Archiving a project suspends waiting builds. Restoring it resumes them.
  Cancel unwanted builds before archiving. Keep at least one registered
  runner per waiting workflow.
- Builds use the branch tip at dispatch time. If the default branch name
  changes, the publisher stops the affected requests. Review the new
  branch and submit a fresh request.
- Automatic retries cover capacity checks only. The publisher never
  replays a dispatch after a lost response or retries a failed workflow.

### Follow dispatched builds

**Build requests** shows the assigned runner and the GitHub run link.
**Refresh runners** checks availability and the latest 100 manual runs.
Use **Check run** to look up one exact run, including an older one. The
publisher retains the latest 30 requests plus older open requests.
**Activity → Build jobs** shows recent workflow runs including builds
started elsewhere. Reservations apply within this publisher and project.
GitHub and the [host capacity gate](../services/build-systems.md#shared-capacity-and-maintenance)
still arbitrate concurrent requests from other projects or publishers.

- **Check dispatch** means a request might have reached GitHub. Inspect
  Actions for the workflow, runner label, version and time. Wait for any
  matching run to finish. Use **Release reservation** only after confirming
  nothing is queued or running. This leaves the receipt and does not cancel
  a job. Inspect existing archives before requesting the version again.
- **Dispatch rejected** means GitHub declined the request. Check workflow
  inputs, account permissions and rate limits.
- **Check label or ID** means the registered runner disappeared or its
  custom label changed or became ambiguous. Fix the label and refresh, or
  unregister the old mapping and register the replacement.

When the workflow publishes its archives, choose **Review release** on a
configured project. Otherwise open the project to finish destination setup.
Review the tag, archives and destinations, then follow the
[normal approval process](game-publishing.md#follow-and-repeat-a-project-release).
