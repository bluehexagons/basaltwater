# Trust the Basaltwater CA on a client

A Basaltwater internal web gateway can use a VM-local certificate authority
(CA) when a publicly trusted certificate is not available for its private IP
address or internal hostname. The VM enrolls that CA for its own tools, but a
T3 Code preview or browser running on another device uses that device's trust
store.

Install the CA only on devices that should access this VM. A trusted root CA
can authenticate any HTTPS name, so confirm the source and fingerprint before
enrolling it and remove it when the VM is retired or no longer trusted.

Client enrollment is optional. If a T3 Code preview reports a certificate
error, use managed Playwright on the VM when it is installed, because setup
already enrolls the managed browser there. Otherwise continue server-side and
non-browser checks, skip the client-origin browser coverage, and report that
gap. Follow the enrollment steps below only when the user wants the client to
open the private HTTPS origin. Never use an insecure TLS bypass as a
workaround.

## Confirm that trust is the problem

On the host running the shared web gateway, run:

```bash
basaltwater-web ca
```

On a Proxmox host with the Basaltwater HTTPS panel, run
`sha256sum /srv/basaltwater/web/basaltwater-ca.crt` over SSH or on the host
console to get the expected public certificate file hash.

If `basaltwater-web ca` says that the endpoint uses a publicly trusted certificate,
client enrollment is not required. If it says trust could not be verified,
check the gateway certificate, CA file, and live HTTPS endpoint on the VM;
do not install a CA based on that result. For a verified VM-local CA, it
prints three values:

```text
/srv/basaltwater/web/basaltwater-ca.crt
https://VM:8443/basaltwater-ca.crt
SHA-256 EXPECTED_FILE_SHA256
```

For a VM-local CA, the host checks its local HTTPS listener against the
configured name and CA before reporting the certificate.

Use this process only for an explicit certificate-authority error such as
`ERR_CERT_AUTHORITY_INVALID`. A timeout, refused connection, DNS failure, or
unreachable private address is a routing or access-policy problem that CA
installation will not fix.

For a T3 Code collaborative preview, a failed navigation call does not
necessarily mean that the preview detached. If preview status still works,
inspect a snapshot and its network error. A `chrome-error://chromewebdata/`
document with `net::ERR_CERT_AUTHORITY_INVALID` is the certificate case.

### Repair a missing gateway CA file

If `basaltwater-web ca --json` reports
`{"reason": "configured CA certificate is missing", "status": "unknown"}`,
the configured public CA file is absent or inaccessible to the calling
account. Client enrollment cannot repair this VM-side problem. The panel
shows the diagnostic and withholds download and installation instructions
until the live gateway can be verified.

Shared gateway setup publishes the public CA for panel, T3 Code, and other
gateway users before recording its path in the policy. Repeating setup restores
that copy from the existing VM-local CA and repairs its file permissions. It
does not rotate the CA or require previously enrolled clients to trust a new
root.

On a Debian VM with a saved setup, use SSH or the VM console to review and run:

```bash
sudo /opt/basaltwater/basaltwater.py refresh --dry-run
sudo /opt/basaltwater/basaltwater.py refresh
basaltwater-web ca --json
```

[Refresh](../reference/command-line.md#refresh-this-machine) updates the installed source
on its selected channel and repeats the saved setup, including its normal
package and service reconciliation. The selected channel must include the
fix. Reload the panel after the command reports `local_ca` or `public`.

If the diagnostic persists, compare the `ca_certificate` path in
`/etc/basaltwater/internal-web/policy.json` with the public copy and check
read/traversal permissions as the panel's service account. The original
public CA is `/var/lib/basaltwater/internal-web-pki/ca.crt`; its directory is
intentionally private. Keep that directory private and never expose or copy
`ca.key`. If the original CA is also missing, investigate the VM's PKI state
before generating a replacement, because replacing the CA invalidates
existing client enrollment.

## Install over SSH

If the client can already SSH to the VM, one command enrolls it. Run it in a
terminal on the client. Replace `USER@VM` with your SSH login and `debian`
with the client's platform: `debian`, `arch`, `fedora` or `macos`.

```bash
ssh -n USER@VM basaltwater-web ca --install-script debian | sh
```

In Windows PowerShell, run:

```powershell
ssh -n USER@VM basaltwater-web ca --install-script windows | Out-String | Invoke-Expression
```

On a Linux client, add `--browser chromium` or `--browser firefox` before the
`|` to enroll that browser's store as well. The
[browser notes](#install-with-a-web-panel-script) below apply. `--browser`
is rejected without `--install-script`.

SSH authenticates the VM with its host key, so you do not need to check a
fingerprint yourself. Confirm that `USER@VM` names the machine you set up and
that SSH reported no changed host key. The VM prints an installer that embeds
its public CA and the file's SHA-256. The installer writes the file, checks
the hash and installs it with the same commands as the web panel scripts.

- Linux and macOS installers prompt for your `sudo` password.
- On Windows, the installer adds the CA to the current user's **Trusted Root
  Certification Authorities** store and Windows asks you to confirm.
- The installer is a single block, so a connection that drops partway runs
  nothing.
- `-n` stops `ssh` reading the terminal, which leaves the terminal free for
  the `sudo` prompt.
- `| sh` also works in fish.

To read the installer before running it, save it first:

```bash
ssh -n USER@VM basaltwater-web ca --install-script debian > basaltwater-ca-install.sh
sh basaltwater-ca-install.sh
```

If the VM's HTTPS certificate is publicly trusted, the command says that no
installation is needed and prints no script.

A Proxmox host with the HTTPS panel has no `basaltwater-web` command. Run the
installed module as `root` instead:

```bash
ssh -n root@PVE python3 -I /opt/basaltwater/common/service_tools/web_panel_ca_install.py --install-script debian | sh
```

When setup from a controller enables the HTTPS web panel with a VM-local CA,
the access summary lists three entries:

- **Certificate trust**: the public trust page.
- **Web panel CA**: the CA file's SHA-256.
- **Trust this computer**: the SSH command for the controller's platform.

Setup output arrives over the setup SSH connection, so these values are
already authenticated.

## Open the public trust page

An HTTPS web panel serves enrollment instructions at `/trust` on its own port,
for example `https://VM/trust` or `https://VM:9443/trust`, without sign-in.
A cancelled or failed sign-in returns the same page as the body of its `401`
response. A device that cannot sign in yet still sees how to trust the
machine. Under **Certificate trust**, the signed-in panel links to this page so
you can open it on another device.

The page shows:

- the host name
- the CA file's SHA-256
- the SSH command, with `USER` in place of your SSH user name (`root` on
  Proxmox)
- the HTTP, HTTPS and local-file scripts

It shows no account names or other panel data.

On a device that does not trust the CA yet, you reach the page past a
certificate warning, so its contents do not prove authenticity. Use the SSH
command, or confirm the fingerprint over SSH or the host console before you
run another script.

When the host's certificate checks fail, the page shows no instructions and
directs you to the administrator. Port 8442 continues to serve only the
certificate file. An HTTP panel has no public trust page.

## Obtain and verify the public certificate

On a device that already trusts the server, use the HTTPS URL from
`basaltwater-web ca` or **Download VM CA certificate** in the panel. If the
name does not resolve, use **Download via server IP** when it is available.
For a new device, [install over SSH](#install-over-ssh) or copy the
certificate over your existing SSH connection. To copy it, run this on the
client and replace `USER@VM` with the SSH login you already use. Use the VM's
IP if the client cannot resolve its name.

```bash
scp USER@VM:/srv/basaltwater/web/basaltwater-ca.crt .
```

If SSH uses a custom port, add `-P PORT` after `scp`. Transfer only the
public `basaltwater-ca.crt` file.

Compare the certificate file's SHA-256 with the value from the host console
or your SSH session. A certificate viewer may display a different fingerprint
for the certificate data itself. Verify the file hash before installing it.

| Client | Check the downloaded file |
| --- | --- |
| Linux | `sha256sum basaltwater-ca.crt` |
| macOS | `shasum -a 256 basaltwater-ca.crt` |
| Windows PowerShell | `(Get-FileHash -LiteralPath .\basaltwater-ca.crt -Algorithm SHA256).Hash` |

On a phone or tablet, transfer the verified file from a trusted computer.

## Install with a web panel script

In **Certificate trust**, select the operating system and shell where you
will run the script. On Linux, select the browser if it uses a separate trust
store. Common setup buttons select those options together and keep the
certificate source you chose.

| Certificate source | When to use it |
| --- | --- |
| Over SSH · recommended | The client can SSH to the machine. The panel shows the [SSH command](#install-over-ssh). It names the setup user when you are signed in and `USER` on the public page; on Proxmox both use `root`. |
| First enrollment · HTTP + SHA-256 | The client can reach TCP port 8442 and you have independently confirmed the script's expected hash. |
| Already trusted · HTTPS | The client's terminal already trusts the HTTPS endpoint, for example after installing system trust on a Linux client that still needs browser trust. |
| Local certificate file | You already have the public file. Run the script in its folder or set `certificate_file` in Bash or `$CertificateFile` in PowerShell to its path. |

Use **Copy command** or **Copy script** and paste it into the selected shell.
The fish examples invoke Bash. With JavaScript disabled, **Install over SSH
(recommended)** is open. You can also expand **First enrollment over HTTP** or
**Install from a local certificate file** and select your platform. If you
used the HTTPS link to get the file, use the local file script.

**First enrollment · HTTP + SHA-256** downloads only the public CA through
`http://VM:8442/basaltwater-ca.crt`. HTTPS panel setup installs this
certificate-only listener and includes TCP 8442 in the managed web firewall
policy, using the configured access sources. It does not serve the panel,
login forms, scripts, directories, or private keys. Other paths return 404.
It leaves existing port-80 sites alone. An upstream firewall must also allow
8442 from the enrolling client. Removing the panel removes this listener;
publicly trusted gateway configurations have no local CA file to download.

If a download through the hostname fails, the generated script retries using
the server IP recorded during setup. Setup prefers an IP supplied as the setup
target, then an active static address from `--ip` or `--ipv6`, then the first
usable interface address it finds. To refresh an existing panel's fallback,
rerun setup or refresh, then copy a fresh script.

The copied script contains the expected SHA-256 of the **certificate file**
and verifies it before any trust-store change. HTTP does not authenticate the
download, so confirm the expected hash through SSH or the VM console before
running the script. A matching hash obtained only from the same unverified
page is not independent verification. No certificate-check bypass is needed.
Each download attempt rejects redirects. If all attempts fail or the downloaded
file fails the SHA-256 check, the script stops before installing it. The script
removes its temporary file and preserves any certificate in the working directory.

Generated Linux installers use an anchor filename containing the verified file
SHA-256, so enrolling another VM does not overwrite an earlier VM's root. Keep
each VM's root enrolled while that VM is trusted. Older scripts used the same
`basaltwater-ca.crt` anchor filename for every VM; rerun the current installer
for each affected VM if installing a second VM made the first stop working.

For Chrome / Chromium on Linux, run the installer as the desktop browser user
without wrapping the whole script in `sudo`. It imports the verified root with
website-authority trust into that user's NSS shared database, as well as system
trust. Install NSS tools first (`sudo pacman -S nss` on CachyOS/Arch,
`sudo apt install libnss3-tools` on Debian, or `sudo dnf install nss-tools` on
Fedora). Missing tools and failed imports stop the script. Chromium M146 and
later default to `~/.local/share/pki/nssdb`, but use `~/.pki/nssdb` when that
legacy directory exists; the generated script follows that selection. See
[Chromium's certificate management documentation](https://chromium.googlesource.com/chromium/src/+/master/docs/linux/cert_management.md).

Firefox on Linux may require importing the installed anchor through
**Settings > Privacy & Security > Certificates > View Certificates > Authorities
> Import**, with website identification enabled. The Firefox script prints
the installed file path and this next step; it does not claim that system
trust alone completes Firefox enrollment. An administrator can instead
configure the p11-kit trust module using
[Mozilla's documented policy](https://support.mozilla.org/en-US/kb/setting-certificate-authorities-firefox).
Sandboxed browsers may use different stores and still require manual import.

Server setup preserves the VM CA and private key across refreshes. Renewing a
leaf certificate or adding DNS/IP subject alternative names does not rotate
that CA. Leaf reuse checks its remaining lifetime, key, requested names, and
chain against the current VM CA. A mismatched chain causes leaf reissuance.
An incomplete or mismatched CA pair is an error requiring investigation,
rather than automatic rotation. Enrollment cannot repair an expired CA, a
hostname mismatch, or a server still serving an old certificate; inspect the
exact failing URL and live chain before reinstalling client trust.

**Already trusted · HTTPS** requires valid TLS for every download attempt.
Fully restart the client after installation. Obtain first-enrollment
instructions and the expected hash through a trusted channel; do not trust
a script or checksum from a page opened past a certificate warning.

By default, webhook delivery checks the system certificate store first and
trusts valid self-signed certificates after sanity checks (valid signature,
dates, matching hostname/IP SAN, and `serverAuth` purpose). Directly self-signed
renewals work automatically with the remembered public key. Fallback delivery
stops on an unfamiliar key and warns on non-private hosts. For a private CA (such as a managed
VM CA), independently verify its fingerprint and install the CA in the sender's
trust store, use automatic LAN enrollment for a private-IP panel, or pass its
absolute PEM path with `--notification-ca-file` for strict verification.
[Notification delivery](notifications.md)

## Linux

Run the following examples in Bash from the folder containing
`basaltwater-ca.crt`. Replace `PASTE_HOST_SHA256_HERE` with the lowercase
64-character hash obtained from the host console or over SSH. Run the block
for your distribution. It checks the file before installing it system-wide
and uses the hash in the filename to keep different servers' roots separate.

### Debian, Ubuntu, and derivatives

```bash
expected_sha256='PASTE_HOST_SHA256_HERE'
printf '%s  %s\n' "$expected_sha256" basaltwater-ca.crt | sha256sum --check --strict &&
  sudo install -Dm0644 basaltwater-ca.crt \
    "/usr/local/share/ca-certificates/basaltwater-ca-$expected_sha256.crt" &&
  sudo update-ca-certificates
```

`update-ca-certificates` requires a PEM certificate with a `.crt` extension;
the file emitted by Basaltwater has that format.

### Arch Linux, CachyOS, Manjaro, and derivatives

```bash
expected_sha256='PASTE_HOST_SHA256_HERE'
printf '%s  %s\n' "$expected_sha256" basaltwater-ca.crt | sha256sum --check --strict &&
  sudo install -Dm0644 basaltwater-ca.crt \
    "/etc/ca-certificates/trust-source/anchors/basaltwater-ca-$expected_sha256.crt" &&
  sudo update-ca-trust extract
```

### Fedora, RHEL, and derivatives

```bash
expected_sha256='PASTE_HOST_SHA256_HERE'
printf '%s  %s\n' "$expected_sha256" basaltwater-ca.crt | sha256sum --check --strict &&
  sudo install -Dm0644 basaltwater-ca.crt \
    "/etc/pki/ca-trust/source/anchors/basaltwater-ca-$expected_sha256.crt" &&
  sudo update-ca-trust extract
```

Fully exit and restart T3 Code or the browser after changing Linux trust.
Some sandboxed applications and browsers use a separate certificate store. If
normal system tools trust the URL but the application still reports an unknown
authority, import the same verified file through that application's
certificate settings as a trusted website authority. Do not import it as a
personal/client certificate, and do not guess or modify an application's
private profile database.

The platform procedures follow the Debian
[`update-ca-certificates`](https://manpages.debian.org/unstable/ca-certificates/update-ca-certificates.8.en.html),
Arch Linux [TLS trust-management](https://wiki.archlinux.org/title/Transport_Layer_Security#Trust_management),
[`update-ca-trust`](https://man.archlinux.org/man/update-ca-trust.8),
and Red Hat [shared system certificate](https://docs.redhat.com/en/documentation/red_hat_enterprise_linux/10/html/securing_networks/using-shared-system-certificates)
guidance.

## macOS

1. Open Keychain Access and select the **System** keychain.
2. Choose **File → Import Items** and select the verified `basaltwater-ca.crt`.
3. Open the imported certificate, expand **Trust**, and set
   **Secure Sockets Layer (SSL)** to **Always Trust**.
4. Authenticate when macOS requests administrator approval, then quit and
   reopen T3 Code or the browser.

Apple documents importing certificate files through Keychain Access and
[changing certificate trust settings](https://support.apple.com/guide/keychain-access/change-the-trust-settings-of-a-certificate-kyca11871/mac).

## Windows

For one Windows account, open PowerShell as that user in the folder with
`basaltwater-ca.crt`. Replace `PASTE_HOST_SHA256_HERE` with the hash from the
host, then run the block.

```powershell
& {
  $ExpectedSha256 = 'PASTE_HOST_SHA256_HERE'
  $CertificateFile = '.\basaltwater-ca.crt'
  $ActualSha256 = (Get-FileHash -LiteralPath $CertificateFile -Algorithm SHA256 -ErrorAction Stop).Hash
  if ($ActualSha256 -ne $ExpectedSha256) {
    throw 'SHA-256 mismatch. Certificate was not installed.'
  }
  certutil.exe -user -addstore -f Root $CertificateFile
}
```

For every account on a managed computer, an administrator can omit `-user` to
install into the local-machine `Root` store instead. Prefer the current-user
store unless machine-wide trust is intentional.

The graphical equivalent is:

1. Open the verified certificate file and select **Install Certificate**.
2. Select **Current User**. Select **Local Machine** only when an administrator
   intends to trust the CA for all users.
3. Choose **Place all certificates in the following store**, then select
   **Trusted Root Certification Authorities**.
4. Finish the import and acknowledge the trust warning only after checking the
   SHA-256 file fingerprint.

Fully exit and reopen T3 Code or the browser afterward. Microsoft documents
the [`certutil -addstore`](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/certutil#-addstore)
command and the distinction between
[current-user and local-machine stores](https://learn.microsoft.com/en-us/windows/win32/seccrypto/system-store-locations).

## ChromeOS

On a personally managed Chromebook:

1. Transfer the verified `basaltwater-ca.crt` file to the Chromebook.
2. Open `chrome://certificate-manager` in Chrome.
3. Open **Authorities**, select **Import**, and choose the certificate.
4. Enable trust for identifying websites, then finish the import.
5. Fully close and reopen the T3 Code tab or browser window before retrying
   the Basaltwater URL.

If certificate import controls are unavailable, check whether the Chromebook
is managed. A school administrator can disable user CA management, and users
should not try to evade that policy. For a managed school fleet, an authorized
Google Workspace administrator should instead:

1. Verify the certificate file against the SHA-256 value from `basaltwater-web ca`.
2. In the Google Admin console, open **Devices > Networks > Certificates**.
3. Select the appropriate organizational unit, create a certificate, upload
   the single PEM/CRT file, and mark it as a CA for **Chromebook**.
4. Let policy synchronize, sign in with an account in the device's enrollment
   domain, and verify the CA at `chrome://settings` under **Privacy and
   security > Security > Advanced > Manage certificates**.

For educational deployments, distribute the CA only to the organizational
units that need the internal site, and remove it when that access is retired.
The client must also have a route to the VM's private address and be allowed by
the gateway's source policy; certificate deployment does not provide network
access. See Google's guidance for
[manual ChromeOS certificate import](https://support.google.com/chrome/a/answer/7014689#certificates)
and [managed ChromeOS CA deployment](https://support.google.com/chrome/a/answer/3505249).

## iPhone and iPad

1. Transfer the verified `basaltwater-ca.crt` through a trusted channel and open it.
2. In Settings, tap **Profile Downloaded** and install the certificate.
3. Go to **Settings → General → About → Certificate Trust Settings**. Under
   **Enable Full Trust for Root Certificates**, turn on trust for this CA.
4. Close and reopen T3 Code or the browser and retry the server URL.

On managed devices, prefer the administrator's approved Apple Configurator or
mobile-device-management policy rather than asking the user to override
organizational controls. Apple documents the additional
[profile installation](https://support.apple.com/en-us/102400) and
[manual root trust](https://support.apple.com/en-ie/102390) steps.

## Android

Android menu names vary by manufacturer and release. On current Pixel devices,
download or transfer the verified file, then open:

**Settings > Security & privacy > More security settings > Encryption &
credentials > Install a certificate > CA certificate**

Select `basaltwater-ca.crt`, confirm the device warning, and authenticate with
the device screen lock when prompted. Samsung and other devices commonly put
the same action under **Security and privacy > More security settings >
Install from device storage > CA certificate**.

Close and reopen T3 Code or the browser before retrying the URL. Android 7 and
newer do not make user-installed CAs available to every app by default; the app
must opt into user trust or provide its own CA configuration. T3's Android
mobile build from the 0.1.4 source explicitly trusts both system and
user-installed CAs; update the mobile app as well as the server to receive
that change. This preserves certificate and hostname validation and does not
enroll a CA automatically. See T3's
[Android trust configuration](https://github.com/pingdotgg/t3code/blob/v0.1.4/apps/mobile/plugins/withAndroidNetworkSecurityConfig.cjs).
If a normal browser trusts the URL but a specific app or embedded preview does not, report
that as a client-app trust limitation. Do not root the device or disable
certificate validation to work around it. See Android's
[network security configuration](https://developer.android.com/privacy-and-security/security-config)
documentation for the application-side behavior.

## Verify and troubleshoot

After restarting the client, reopen the exact URL printed by `basaltwater-web` and
confirm that it renders without a certificate warning. To check system trust
from a terminal, substitute your exact HTTPS URL and port. In Windows
PowerShell use `curl.exe` to invoke the executable.

```bash
curl https://VM:8443/
```

Then retry the T3 preview and confirm rendered content or a snapshot. If the
certificate error is gone but the client times out, continue with client/VM
route and gateway source-policy diagnosis. If `curl` succeeds but only one
application fails, use that application's documented certificate store or
report its trust limitation.

To remove trust later, delete the installed anchor and refresh the Linux trust
store, delete it from the macOS System keychain, remove it from **Trusted Root
Certification Authorities** on Windows, remove the imported authority or its
managed policy on ChromeOS, disable full trust and remove its profile on
iPhone/iPad, or remove it from **Trusted credentials > User** on Android.
Restart affected applications after removal.

## Check hybrid TLS key exchange

Use OpenSSL 3.5 or newer to test a TLS endpoint with certificate and hostname
verification and require the X25519 plus ML-KEM-768 hybrid group:

```bash
openssl s_client -connect app.example.com:443 -servername app.example.com \
  -verify_hostname app.example.com -verify_return_error -tls1_3 \
  -groups X25519MLKEM768 -brief </dev/null
```

Check for `Verification: OK` and `Negotiated TLS1.3 group: X25519MLKEM768`.
Omit `-groups X25519MLKEM768` to see what this client negotiates with its
normal group list. The group describes key exchange. The peer certificate and
signature report describe authentication separately.
[OpenSSL client options](https://docs.openssl.org/3.5/man1/openssl-s_client/)

For a direct origin or internal gateway, change `-connect` to the origin
address and port. Keep SNI and hostname verification pointed at the name on
the certificate. For an IP-only certificate, use `-verify_ip` with its IP in
place of `-verify_hostname` and omit `-servername`. If the CA is private,
add `-CAfile /path/to/verified-ca.pem` with the verified public CA.
