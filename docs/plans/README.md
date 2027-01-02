# Project plans

The [roadmap](roadmap.md) sets priorities. Use the [operator guides](../README.md)
for current procedures, [test coverage](testing-coverage.md) for known limits,
and the [release matrix](../release-qualification.md) for publication criteria.

## Active work

| Area | Plan |
| --- | --- |
| Build and CI | [Shared Debian host](cicd-manifest-reuse.md) · [Actions runners](github-runner-support.md) · [Conversion and storage](build-conversion-storage.md) · [Resource use](resource-aware-optimization.md) |
| Deployment and recovery | [Runtime secrets](deploy-secrets.md) · [Security configuration](security-configuration.md) · [Proxmox and storage](vm-management-and-lightweight-git-hosting.md) |
| Agent tooling | [Tool contracts](agent-tool-interface-switch.md) · [PR and review skills](pr-and-review-skills.md) · [Claude Code](claude-code-integration.md) · [Antigravity](antigravity-integration.md) |
| Workstations and media | [Workstation acceptance](workstation-feedback.md) · [Audio and video](audio-video-support.md) · [Visual review](visual-review-recipes.md) |
| Game testing | [Current plan](game-testing-next-cycle.md) · [Capability and coverage](game-testing.md) |
| Networking | [Headscale](headscale.md) |
| Release and compatibility | [Stable qualification](../release-qualification.md) · [Compatibility cut](v2-compatibility-cut.md) |

## Proposed work

| Area | Plan |
| --- | --- |
| Agent tooling | [Workspace housekeeping and cleanup log](agent-housekeeping.md) · [Guided agent VM setup and configuration](agent-vm-guided-setup.md) |
| Enrollment | [Git and SMB clients](storage-enrollment.md) |
| Trust and signing | [Implementation sequence](trust.md) · [Private certificates](private-pki.md) · [Artifact signing](artifact-signing.md) |
| Credentials | [Password management, sync and optional sharing](password-management.md) · [Secret store follow-up](secret-store.md) |
| Platforms | [Ubuntu WSL](ubuntu-wsl-support.md) · [Native Windows builders](windows-support.md) · [Windows security](windows-security.md) · [Mobile](mobile-agent-support.md) |
| Games | [Publishing](game-publishing.md) · [Release communications](game-release-communications.md) |

The [open GitHub issues](https://github.com/bluehexagons/basaltwater/issues?q=is%3Aissue+is%3Aopen)
track individual deliverables, bugs and backlog proposals. Follow the
[documentation conventions](../README.md#documentation-conventions) when
updating a plan.
