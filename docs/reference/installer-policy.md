# Third-party installer policy

Selecting a tool or setup profile that installs these tools accepts the
vendor-managed channel below, including additional payloads fetched by its
installer. These channels are maintained by the vendor and can change without
a Basaltwater release. Sites requiring independently pinned payloads should
preinstall their approved tool versions and omit the corresponding installer
and update options.

| Tool | First-stage source | Accepted channel |
| --- | --- | --- |
| Codex | `https://chatgpt.com/codex/install.sh` | Vendor rolling |
| Claude | `https://claude.ai/install.sh` | Vendor rolling |
| OpenCode | `https://opencode.ai/v2/install` | Vendor stable 2.x (`@opencode/cli`) |
| Google Antigravity CLI | `https://antigravity.google/cli/install.sh` (Linux), `https://antigravity.google/cli/install.ps1` (Windows) | Vendor rolling |
| uv | `https://astral.sh/uv/install.sh` | Vendor rolling |
| nvm / Node.js | `https://api.github.com/repos/nvm-sh/nvm/releases/latest` | Vendor stable NVM release; vendor rolling Node LTS |

The policy applies to Debian and CachyOS agent setup, Python/Node setup, and
explicit agent updates. The shared installer entry point requires
`--accept-vendor-channel`; selecting these setup steps supplies that acceptance.
Claude and OpenCode use native commands for routine updates. Full Linux setup
switches a vendor OpenCode 1.x install to the [2.x channel](cli-setup-services.md#opencode-upgrade).
It stages the release in a temporary home, verifies the stable version,
and replaces only `~/.opencode/bin/opencode`. Basaltwater manages the shell
path and leaves any existing `opencode2` shim alone.

For a new NVM installation, Basaltwater resolves the latest stable tag and
downloads that tag's installer. Provenance records the actual installer URL.

If the Codex first-stage URL returns an HTTP error, Basaltwater retries once
using the standalone installer in OpenAI's repository at
`https://raw.githubusercontent.com/openai/codex/main/scripts/install/install.sh`.
This fallback applies to setup and explicit updates. Transport or TLS failures,
invalid payloads, and provenance failures do not trigger it. The recorded source
remains the primary URL; the effective URL identifies the downloaded fallback.

Setup launches the shared helper with `/usr/bin/python3 -I` and its absolute
path. Python's isolated mode prevents `lib/types.py`, user site packages, or
`PYTHONPATH` from shadowing the standard library. The helper then adds the
trusted source root for its package imports, independently of the working
directory.

First-stage downloads require HTTPS, including redirects, and are limited to
4 MiB and 120 seconds per attempt. Shared installer execution has a one-hour deadline;
the Codex updater retains its shorter update deadline. Before execution,
Basaltwater records the source, effective URL when available, selected policy,
observed SHA-256, size, executing UID, and time. A provenance write failure
prevents execution.

### Optional first-stage pins

On Linux an administrator can put the independently reviewed script's
64-character hexadecimal SHA-256 digest in
`/etc/basaltwater/installer-pins/TOOL.sha256`. Use `codex`, `claude`,
`opencode`, `antigravity`, `uv` or `nvm` for `TOOL`. Keep the directory
and all ancestors root-owned and writable only by root. Make the regular
root-owned file readable by the installing account, typically mode `0644`.
A missing pin retains the vendor channel. An invalid or mismatched pin stops
execution, including for the Codex fallback URL. Review a new hash on a
test system before changing the approved digest.

The pin covers only the script handled by the shared download helper.
Later downloads and native updaters still depend on the vendor. If these
must also be pinned, preinstall approved versions and omit rolling updates.

The latest installer record per tool is private (mode 0600) under
`/var/lib/basaltwater/installer-provenance` for root, or
`~/.local/state/basaltwater/installers` for an ordinary user. Shared installer
runs also record success, failure, or interruption. uv setup and Codex updates
retain the download record; agent update outcomes, channel policy and version
checks live separately in `~/.local/state/basaltwater/agent-tools.json`.
Downloaded scripts are temporary and removed on normal completion or failure.
Native updater provenance records the command and version outcome; it cannot
attest to the vendor updater's internal downloads.

Native Windows Antigravity setup downloads Google's PowerShell script over
HTTPS with the same first-stage size and download-time limits. Before execution
it records the observed hash, source, size, and time in the current user's
`%LOCALAPPDATA%\Basaltwater\installer-provenance\antigravity.json`. The script
runs in a separate PowerShell process under the account's execution policy.
