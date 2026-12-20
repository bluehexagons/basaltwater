# Windows workstation security

Proposed for the existing native Windows 11 x64 workstation. Extend the
[PowerShell workstation](../workstations/windows.md) with a bounded read-only
report and up to two opt-in fixes. Use Windows facilities and preserve
organization-managed policy, existing user state and provider approvals.
This scope is independent of [Windows build hosts](windows-support.md) and
WSL security.

## Read-only report

Add an explicit doctor selector while retaining ordinary tool-health behavior.
Start with current account/elevation, effective firewall profiles and active
antivirus/Defender state. Inspect only relevant managed paths and selected
service configuration if needed. Each observation reports applicability,
effective state, uncertainty and a manual next action. Distinguish unsupported
features, unreadable state and known external policy. Bound each native query
and allow independent checks to continue when one fails. The report must work
without elevation and keep credential contents, recovery keys and unrelated
user data out of output.

## Optional fixes

Start with enabling disabled firewall profiles and enabling Defender unwanted
application blocking where supported and locally configurable. Preserve
existing rules, third-party antivirus and tamper protection.

1. Preview exact settings, effective values, elevation needs and implications.
   Dry run changes no state and requests no elevation.
2. Validate inputs before the existing UAC boundary. Elevate only the fixed
   machine operation through trusted helper paths. Persist prior value/type
   and change intent in private ACL-protected state under existing setup
   ownership.
3. Read back effective policy. Preserve partial outcomes and stop on uncertainty.
   Explicit restore applies only to settings whose value and ownership still
   match the receipt. Ordinary refresh can report drift; intentional
   reapplication must be separately selected.

If coverage requires general policy management, keep the operation manual.
Keep broader SMB, Secure Boot, BitLocker, ASR and application control changes
deferred to specific workflows with compatibility evidence.

## Acceptance

Use native mocked tests for unsupported contexts, policy overrides, query
failures, cancelled elevation, interruption and restore conflict. On an
authorized disposable Windows target verify effective settings, permitted and
denied connections, and ordinary native coding workflows after changes. Check
selected WSL and Sunshine scenarios only when affected. Document the shipped
selectors and manual alternatives in the operator guides.
[Native qualification](../workstations/windows-qualification.md) · [Microsoft security baselines](https://learn.microsoft.com/windows/security/threat-protection/windows-security-configuration-framework/security-compliance-toolkit-10)
