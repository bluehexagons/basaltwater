# Testing status

| Scope | Current evidence |
| --- | --- |
| [Debian and Proxmox](debian.md) | Selected server, storage, build and host workflows passed. A recorded live LXC suspend failed. |
| [CachyOS](cachyos.md) | Selected workstation, T3/Codex, Godot, graphics and desktop operations passed. Fresh installation and broader native recovery remain open. |
| [Windows and WSL](windows.md) | Selected native tasks, diagnostics, desktop and build workflows passed. Fresh installation, physical QA and WSL integration remain open. |
| [Current preview](../release-candidate-current.md) | RC 6 has selected native results. The [stable qualification matrix](../release-stable-matrix.md) governs publication. |

## Status legend

| Label | Meaning |
| --- | --- |
| **Planning only** | Proposed capability |
| **In progress** | Implementation or qualification underway |
| **Untested** | No applicable qualifying test |
| **Partial** | Automated, component or limited evidence |
| **Labbed** | The stated workflow ran on a real disposable test system |
| **Failed** | The recorded case failed and remains unqualified |
| **Deployed** | The owner reports actual use |
| **Verified** | Broader reviewed evidence supports dependable use in the stated scope |

Use [feature availability](features.md), [workflow examples](workflows.md) and
[methodology](methodology.md) to pick a test. The
[coverage map](../plans/testing-coverage.md) and [evidence by topic](evidence.md)
identify scoped observations and gaps. Use [model and skill trials](skill-trials.md)
for delegation guidance comparisons and [continuing qualification](continuing.md)
for bounded Proxmox work. Record exact revisions and raw evidence privately.
