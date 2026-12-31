# Certificate management and software signing

Proposed. Start with a read-only report for one saved Debian gateway. No new
commands, setup options or release requirements are in effect. Track delivery
here and move shipped procedures into the [operator guides](../README.md).

An operator should be able to explain which certificate a service presents,
who may replace it, and who approved the exact software running behind it.
Keep standalone setups working without a central service. A site can manage
certificates without signing builds, or require signatures without running a
certificate authority (CA).

## Delivery order

| Phase | First usable outcome | Ready to expand when |
| --- | --- | --- |
| 1. Inventory | Compare a gateway's configured and live certificates from the CLI and panel. | A stale listener is distinguishable from a missing file or an unreachable host. |
| 2. [Private PKI](private-pki.md) | Enroll one gateway under a shared root and renew without the controller. | A second host cannot claim its name. Rotation and off-host recovery preserve client access. |
| 3. [Artifact signing](artifact-signing.md) | Verify a signed binary offline, then enforce approval for one selected-builder application. | An unauthorized release stops before activation and a valid retry uses the original deployment identity. |
| 4. [Release verification](artifact-signing.md#release-verification) | Verify Basaltwater release assets before use on a trusted controller. | Installer, selected source and attested commit agree. An older signed release cannot silently replace a newer one. |
| 5. Service and SSH identities | Enroll a service pair and a separate SSH host CA on test machines. | Wrong principals and retired credentials are refused without losing independent administrator access. |
| 6. External key storage | Move one signing profile to a protected provider. | Rotation, outage and recovery pass the same signing tests without exporting the key to a worker. |

Phases 2 and 3 can proceed independently after defining ownership and audit
records. Release verification can reuse the existing GitHub attestations
before private signing is deployed. Treat every phase as opt-in.

## First implementation

1. Add a small observation model in `lib/trust/`. Start with the
   [live gateway check](../../common/service_tools/basaltwater_web.py) behind
   `basaltwater-web ca --json`. Preserve its response and the
   [client enrollment flow](../services/client-ca-trust.md). Collect only
   configured endpoints on explicitly selected hosts over existing SSH trust.
2. Return the host, service, endpoint and expected name, provider, managed
   owner, issuer, serial, names, validity, renewal source and last observation
   time. Report configured and served leaf SHA-256 fingerprints over DER
   separately from the existing CA **file** hash used for installation.
   Report chain and name verification, key match where locally authorized,
   and whether the listener serves the expected leaf. Unknown checks carry
   a reason. A successful VM probe says nothing about a phone's trust store.
3. Expose proposed `basaltw cert list` and `basaltw cert inspect` operations with
   [bounded JSON results](../agents/contributing/tool-interface-contracts.md).
   Reuse the same records for the authenticated panel's **Trust & Security**
   view. Limit each panel to its authorized hosts. Keep fleet inventory and
   administration off the public `/trust` page.
4. Add adapters for Certbot, [Headscale](../services/headscale-hosting.md#public-certificates-for-machines)
   and [xRDP](../../lib/xrdp_certificate.py). Identify each certificate's
   renewal owner before scheduling any work. Use [notifications](../services/notifications.md)
   for missed renewal, expiry and recovery, deduplicated per service.

Test with a fixed clock and temporary certificate fixtures. Cover mixed
public and private names on one listener, expiry, wrong name, stale reload,
missing CA and partial inventory. On a disposable VM compare CLI and panel
results with the served certificate before and after reload. Confirm that
inspection leaves keys, trust stores, services and enrollment unchanged.

## Shared implementation rules

- Keep validation and records in the owning library. Follow the
  [command and setup checklist](../agents/contributing/common-changes.md)
  for dispatch, saved arguments, plugin ordering and documentation. Omission
  preserves prior choices. Dry runs show owners, changes and unmet
  prerequisites without contacting a signer or creating credentials.
- Store public fingerprints, purpose, provider reference, key version,
  permitted consumers and lifecycle state. Keep TLS issuers, SSH host and
  user CAs, release signers and backup keys separate. A certificate or
  signature from one purpose conveys no rights in another.
- Put mutations behind typed, authenticated operations. Show the exact
  identity, scope and revision for approval and check them again at execution.
  Follow the [broker's isolation model](../agents/privilege-broker-policy.md#trust-boundaries)
  for privileged review. The ordinary panel and build jobs receive no signing
  credentials. A root administrator of the enforcing host remains trusted.
- Add authority, enrollment, signing profile and release views as the
  corresponding CLI operations ship. Link each certificate to its renewal
  owner and each deployed digest to its approvals. Test that read-only users
  can inspect status without being able to issue, sign or change trust.
- Record a private, bounded audit event for each request and outcome with
  actor, operation ID, time, policy revision, key ID, serial or artifact
  digest and safe reason. Exclude private keys, tokens and raw requests
  from logs, saved arguments and receipts. Retain unresolved operations
  across restarts and reconcile them before retrying.

## Later integrations

1. **SSH access.** Extend [brokered SSH user certificates](../agents/secrets.md#use-secrets-as-an-agent)
   with managed server trust and account-specific principals. Pilot a separate
   host CA with exact hostnames. Validate the SSH configuration and open a
   second verified session before retiring any pins. Retain independent
   administrator access. Test expired grants, wrong accounts and host renames.
2. **Mutual TLS.** Use a separate workload issuer. Give each service its own
   identity, restrict client and server uses and map the authenticated peer
   to application permissions. Test renewal on both ends and deny another
   valid service identity that lacks the required permission.
3. **Key providers.** Define operations to fetch public key versions, sign
   approved documents and rotate keys. Qualify one [OpenBao Transit](https://openbao.org/docs/secrets/transit/)
   profile against the offline verifier before adding a hardware token or
   HSM. Require explicit format compatibility, disable local fallback and
   rehearse provider loss with a separately authorized replacement key.

Evaluate signed backup inventories, VM images and configuration only after
defining who verifies them before restore or apply.
