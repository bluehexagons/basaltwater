# Guided agent VM setup and configuration

Deferred proposal. For current controller commands, see [Agentic VMs](../agents/agentic-vms.md)
and [saved configurations](../operations/operations.md).

## Outcome

Help an operator create or change a Debian coding VM without knowing the
profile names or remembering which flags belong together. Keep ordinary
`basaltw setup` commands usable on their own. Every guided choice should
have a command equivalent that the operator can review and reuse.

The proposed entry points are `basaltw agent setup` for a new VM and
`basaltw agent configure HOST` for a saved one. Choose the final names
when integrating the existing interactive commands.

## Proposed flow

1. Start with an existing machine, a new Proxmox VM or a saved setup.
   Offer SSH on a small VM, a headless T3 workspace, a full desktop and
   isolated evaluation. Explain the matching profile and suggest resources
   using the [sizing guide](../../README.md#hardware-sizing).
2. Require an explicit provider selection. Show included tools separately.
   Ask about repositories, Git policy, runtimes, browser automation and
   storage only where relevant. Allow users to go back without losing choices.
3. Ask how the operator will connect and from which devices. Show the
   resulting clients for SSH, RDP, T3, pairing and administration separately.
   Explain the coding account's sudo and approval options independently of
   provider permissions.
4. Review defaults, overrides, estimated disk and download needs, required
   sign-ins, service restarts and changes to any existing setup.
   Offer a copyable, redacted command, a preview or an explicit apply action.
   Collect secrets privately only when required for the chosen action.
5. After applying, use the existing [readiness checks](../agents/t3-setup.md#verify-the-installation)
   to distinguish installed tools, pending login, service startup and client
   enrollment. Give the next applicable step for trust, pairing or recovery.

## Delivery and acceptance

- Share the controller's configuration resolution, validation, redaction and
  preview logic. Route [shell creation](../../lib/interactive_shell.py) and
  [interactive setup](../../lib/interactive_setup.py) through the same choices.
  Keep unattended commands free of new prompts.
- Start with new machines. Then support editing saved machines, comparing
  saved choices with available observations and reusing a setup as a template.
  Require fresh target identity and access choices when copying to another VM.
  Consider a web panel editor later with controller review before applying.
- Test a low-memory SSH VM, a headless T3 VM with a single allowed client,
  a desktop with approvals and an isolated evaluation VM. For each, check
  that guided and direct commands resolve to the same configuration.
  Cancel before applying and verify the saved setup and target are unchanged.
  Check that previews request no secrets and that editing one feature
  preserves unrelated choices.
