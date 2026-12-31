# Private certificate issuance and renewal

Proposed phase 2 of the [trust plan](trust.md). Pilot one Debian issuer,
two internal web gateways and a separate client. The client enrolls a shared
root once. Each gateway keeps its own private key and can renew while the
controller is offline.

## 1. Establish the authority

- Implement a managed [step-ca](https://smallstep.com/docs/step-ca/certificate-authority-server-production/)
  backend in `lib/pki/`. Qualify a pinned distribution and its verification
  procedure on Debian first. Separate authority initialization from routine
  setup. The operator creates and backs up the root offline, signs an
  intermediate request, then supplies the public chain and independently
  verified root fingerprint. Only the issuer holds the intermediate key.
- Install a dedicated service account, private state, a loopback CA endpoint
  and an issuer-local enrollment service. Check the chain, key pairing,
  lifetime and service health before enabling issuance. On rerun compare the
  recorded authority ID and fingerprint. Missing, partial or foreign state
  requires explicit recovery. Never regenerate an established authority.
- Use one server TLS profile for the pilot. Restrict DNS suffixes and private
  IP ranges at the CA. Self-hosted [name policies](https://smallstep.com/docs/step-ca/policies/)
  apply across the authority. Enforce the exact per-machine grant at the
  enrollment service. Restrict provisioner credentials to that service and
  [disable direct renewal](https://smallstep.com/docs/step-ca/configuration/)
  so every replacement goes through the same grant check.

Prove that setup, reboot and a repeated setup keep the same identity. Check
that an ordinary gateway cannot use the CA directly. Stop here if the chosen
provider configuration cannot enforce the profile or renewal boundary.

## 2. Enroll a gateway

1. Add explicit authority and gateway selections through setup plugins.
   Proposed `pki status` and `pki enroll` operations use existing authenticated
   SSH to both hosts. Show the trust fingerprint and proposed names before
   enrollment. Keep [VM-local](../services/internal-web-security.md#certificate-trust),
   Certbot and [Headscale](../services/headscale-hosting.md#public-certificates-for-machines)
   behavior for unselected endpoints. Refuse two renewal owners for one binding.
   Inventory imported or externally issued pairs without taking ownership.
2. On the issuer, bind a stable enrollment ID to the authenticated machine,
   service, exact DNS and IP subject alternative names, allowed purpose,
   validity limit, grant revision and enabled state. Require explicit approval
   to change a name, key or owner. Prevent conflicting assignments.
3. Generate a private service key and certificate signing request (CSR) on
   the gateway. Follow the [machine certificate flow](../../lib/headscale/machine_certificate.py)
   for key locality. Validate the CSR signature and exact authorized names,
   reject wildcards and CA requests, and derive extensions from issuer policy.
   Record the approved CSR and public key fingerprint on the issuer.
4. Issue a server certificate for the approved request. Verify its chain
   against the pinned private root, key, names, purpose and validity on both
   hosts. Keep public trust checks separate. A managed private root in the
   system store must never cause a public-trust result.
5. Enroll the root on selected clients through authenticated transfer or
   independent fingerprint comparison. Prefer an application trust bundle
   where feasible. Explain the scope of system-wide trust before installing.
   Track the exact installed fingerprint and store for later removal.

## 3. Activate and renew

Stage the matching key and chain as one version. Use the existing
[Nginx and unit transactions](../agents/contributing/transaction-safety.md)
to test configuration, switch the active version and reload. Probe every
affected name using the expected trust bundle and compare the served leaf.
Restore the previous usable version on failure and report failed recovery.
Keep the old trust path through migration. Require explicit approval to
change providers or remove a managed anchor still serving clients.

Pilot seven-day certificates. Have an issuer timer reissue the approved CSR
when one third of the lifetime remains, after rechecking the active grant
under lock. A separate gateway timer fetches the latest chain over pinned
SSH using a dedicated forced-command key restricted to that enrollment.
Stagger hourly checks and bound retries. This credential can only fetch a
chain. Changing the service key requires a fresh authorized CSR.

Record issuance intent before calling the CA. Recheck the grant revision
before publishing. Withhold and revoke a result if the grant changed.
After a lost response, reconcile the request, serial and published chain
before issuing again. If the provider cannot establish the outcome, pause
that enrollment for operator review.
Alert on missed renewal or collection and show remaining validity. Preserve
the working pair during an outage and report expiry explicitly. A returning
gateway can fetch a valid replacement without presenting its expired leaf.

## 4. Withdraw, rotate and recover

- **Retire a machine.** Disable its grant and retrieval key, stop outstanding
  publication and revoke affected serials. [Passive revocation](https://smallstep.com/docs/step-ca/revocation/)
  leaves already issued certificates usable until expiry on clients without
  active checks. Record that deadline and isolate a compromised host promptly.
- **Rotate trust.** For a planned root change, enroll both roots, switch
  issuance, verify every managed consumer and remove only the old managed
  anchor. For compromise, stop issuance, withdraw affected trust through
  independent administration and re-enroll with new keys. Report unreachable
  clients and any continuing exposure separately.
- **Restore.** Encrypt backups of issuer state, database, policy, registrations,
  revocations and key material separately from the offline root.
  Isolate the old issuer. Restore offline, reconcile withdrawals since
  the backup and verify identity and issuance history before enabling timers.
  Keep uncertain grants disabled.

## Acceptance

Mock provider calls and clocks for grant, CSR, timer and rollback tests.
On disposable hosts exercise both names, deny a cross-host request, renew
with the controller down, interrupt publication, fail the Nginx reload and
recover after reboot. Test removal during renewal, a full disk, a missed
collection, root overlap and restoration to another issuer host. Verify
from a separate client that the intended service works, revoked grants
cannot reissue and unrelated trust entries survive migration and removal.
