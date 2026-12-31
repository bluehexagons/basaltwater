# Artifact signing and release verification

Proposed phases 3 and 4 of the [trust plan](trust.md). Start with a standalone
binary and one Go service delivered through a saved Debian builder. Verify
the same bytes offline, then require the target to check who authorized their
deployment. This work has no dependency on a TLS certificate authority.

## 1. Sign and verify a file

Use [OpenSSH detached signatures](https://manpages.debian.org/trixie/openssh-client/ssh-keygen.1.en.html)
for the first private signing profile. Define proposed `sign` and `verify`
commands in `lib/signing/`. Keep the signer on a separate, operator-controlled
host. Start with an encrypted, manually unlocked release key. Install its
public key and allowed principal through authenticated administration on
each verifier. Never accept trust policy from the artifact.

| Signed document | Required fields | Decision |
| --- | --- | --- |
| Artifact manifest | Schema, project, release ID, platform, byte length and SHA-256 of the final file or bundle | This signer endorses these bytes for this release. |
| Deployment approval | Schema, manifest digest, target identity, application, operation ID, generation, request and bindings digests, policy revision and expiry | This release may be activated for this reservation. |

Use a distinct signature namespace and allowed signer set for each purpose.
Give production approvals their own key. Serialize once with the project's
strict deterministic JSON rules and sign those exact bytes. Bound both
documents and signatures. Reject duplicate fields, unknown versions,
unexpected fields and noncanonical encodings. Use `ssh-keygen -Y verify`
with the expected principal, namespace, allowed signers and revocations.
Recompute size and digest from the protected artifact before accepting it.

Test with throwaway keys and a real offline verifier. Reject a changed byte,
wrong project, wrong purpose, revoked key and an untrusted key shipped beside
the binary. Show the verified signer fingerprint and digest in the receipt.

## 2. Add release approval to selected builds

1. **Set target policy.** Extend [application grants](../agents/contributing/build-target-policy.md)
   with a versioned signing requirement and administrator-owned profile.
   Preserve current behavior for unconfigured applications. A project
   manifest may request stricter checks. It cannot weaken a target requirement
   or select trusted keys. Keep grants across setup reruns and require an
   explicit administrator action to relax policy. Reject incompatible peers
   and unsigned deployment paths for protected applications at preflight.
2. **Bind the build.** Extend the manifest for a [build bundle](../agents/contributing/build-contracts.md)
   with repository identity, source commit, snapshot and project manifest
   digests, canonical request digest and builder identity. Keep commands,
   environment and deployment secrets out. Verify independent provenance
   against expected source, workflow or builder and subject digest when
   required. Label unverified builder claims explicitly. A signed webhook
   authenticates an event and cannot authorize the resulting release.
3. **Review exact inputs.** After verified download, the signer independently
   checks the retained bytes, source and policy. Show those identities and
   the target reservation to the approver over a trusted interface. Bind
   approval to the exact documents above. Give the build account no signing
   key, agent socket or unrestricted signing endpoint. Expired or changed
   requests need fresh review.
4. **Transfer evidence.** Version the target protocol and preflight capabilities.
   Carry bounded sidecar documents and signatures alongside the unchanged
   bundle. Save their digests in the [delivery journal](../agents/contributing/build-delivery.md)
   and [private staging store](../agents/contributing/build-target-artifacts.md).
   Verify all required evidence for every application before the first
   activation. Preserve the existing all-staged, sequential activation order.
5. **Enforce on the target.** Add a bounded, local check inside
   [deployment admission](../agents/contributing/build-admission.md) under the
   generation lock, before writing `activating`. Recheck current signer policy,
   expiry, approval scope, staged evidence and exact artifact digest. Serialize
   policy changes with this decision. Keep network and human waits outside
   the lock. Keep the existing `open_verified_bundle()` checks, runtime
   validation and deployment transaction.

On denial leave the live release untouched. A lost reply must recover the
same operation and evidence. A completed replay returns its receipt, and
uncertain activation still requires reconciliation. A later explicit rollback
needs a new reservation and approval for the retained bytes. Preserve automatic
restoration of the previous working release on a failed health check.

For planned key rotation install new verification keys first, accept both
while migrating, then retire the old key. If a key is compromised, distribute
its revocation to targets, block pending approvals, identify affected deployments
from receipts and reapprove reviewed builds with a replacement key. Report targets
that have not acknowledged the policy change. Offline verification sees only
the installed policy, so enforce a maximum policy age for protected releases.

**Acceptance.** Exercise CLI and typed SSH transport on separate disposable
builder, signer and target machines. Test missing evidence, policy changes
after staging, replay on a different target, stale generations, signer outage,
mixed-version peers, interrupted transfer and a failure in the second staged
application. Confirm zero activations on a staging failure. Verify replay,
key rotation, revoked signer rejection, failed health checks and rollback.

## Release verification

- Start with the [tag-only release workflow](../agents/contributing/ci.md#release-retries)
  and [installer verification](../getting-started/installation-paths.md#verify-a-release-installer).
  Add a trusted controller operation to verify both installers, the wheel
  and checksum manifest with [GitHub CLI](https://cli.github.com/manual/gh_attestation_verify).
  Pin repository, signing workflow, reviewed commit and runner policy. Verify
  before running downloaded code and pin the installed source to that commit.
- Reuse [publishing verification](../../lib/publishing/provenance.py) where
  policies match. Keep first-install trust independent of the download.
  Test a moved tag, swapped wheel, missing evidence and unavailable provider.
  For unattended upgrades evaluate [TUF](https://theupdateframework.io/docs/security/)
  and prove expiry, rollback protection and key recovery before enabling them.
- For public releases evaluate [Cosign bundles](https://docs.sigstore.dev/cosign/signing/signing_with_blobs/)
  and [provenance verification](https://slsa.dev/spec/v1.2/verifying-artifacts).
  Keep private project metadata out of public logs. Bind any software bill
  of materials to the final artifact digest. Qualify Windows Authenticode
  with timestamping, macOS Developer ID with notarization, and APT repository
  signing separately. Apply native signatures before hashing the final
  distribution and verify on the receiving platform before publication.
