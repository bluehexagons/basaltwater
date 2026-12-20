# Self-hosted SSO for Headscale

Deferred. [Native enrollment](headscale-enrollment.md) remains the supported
path. If demand warrants SSO, first support an administrator-managed provider
through [Headscale OIDC](https://headscale.net/stable/ref/oidc/). Keep OIDC
integration provider-independent and leave network policy with Headscale.

For optional managed hosting, evaluate [Pocket ID](https://pocket-id.org/docs/client-examples/headscale)
for a focused passkey service, [Authelia](https://www.authelia.com/integration/deployment/bare-metal/)
for file or LDAP accounts, and [Authentik](https://docs.goauthentik.io/install-config/install/docker-compose/)
when a broader application integration justifies the service footprint.
Recheck platform, license and deployment requirements for the exact release.

Before adopting a provider, qualify first-account setup, passkeys and recovery
on intended clients, exact HTTPS callbacks, restricted enrollment, deactivation,
upgrade and restore to a replacement host. Preserve issuer and subject
identities and keep the sign-in service reachable before enrollment. Measure
idle and enrollment load; keep SSH administration and the native registration
option. Use a maintained provider for identity protocols and credentials.
