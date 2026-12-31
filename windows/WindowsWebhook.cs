// Windows setup sends one bounded request with certificate trust scoped to this receiver.
using System;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Net.Security;
using System.Net.Sockets;
using System.Security.Authentication;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Text;
using System.Threading;

namespace Basaltwater {
    public sealed class PanelCaException : Exception {
        public PanelCaException(Exception inner) : base("Panel CA unavailable.", inner) { }
    }

    public static class WindowsWebhook {
        // Report a category only. Exception text can name the private receiver.
        public static string FailureReason(Exception failure) {
            for (var current = failure; current != null; current = current.InnerException) {
                if (current is PanelCaException) return "panel-ca";
                if (current is OperationCanceledException) return "timeout";
                if (current is AuthenticationException) return "certificate";
                var socket = current as SocketException;
                if (socket == null) continue;
                switch (socket.SocketErrorCode) {
                    case SocketError.HostNotFound:
                    case SocketError.NoData:
                    case SocketError.TryAgain: return "name-resolution";
                    case SocketError.TimedOut: return "timeout";
                    default: return "connection";
                }
            }
            return "other";
        }

        private static string LeafPath(Uri receiver, string directory) {
            if (!Path.IsPathFullyQualified(directory)) throw new IOException("Missing webhook trust directory.");
            var origin = receiver.IdnHost.ToLowerInvariant().TrimEnd('.') + "/" + receiver.Port;
            var key = Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(origin)));
            return Path.Combine(directory, key + ".sha256");
        }

        // Publish complete digests without replacing another setup's observation.
        private static byte[] ReadOrEnroll(string path, byte[] digest, bool enroll) {
            if (enroll && !File.Exists(path)) {
                var temporary = path + "." + Guid.NewGuid().ToString("N");
                try {
                    File.WriteAllBytes(temporary, digest);
                    try { File.Move(temporary, path); }
                    catch (IOException) when (File.Exists(path)) { }
                } finally { File.Delete(temporary); }
            }
            try {
                using (var input = File.OpenRead(path)) {
                    if (input.Length != digest.Length) return null;
                    var saved = new byte[digest.Length];
                    input.ReadExactly(saved);
                    return saved;
                }
            } catch (FileNotFoundException) { return null; }
        }

        private static bool RememberLeaf(Uri receiver, string directory, X509Certificate2 certificate) {
            Directory.CreateDirectory(directory);
            var path = LeafPath(receiver, directory);
            var digest = certificate.GetCertHash(HashAlgorithmName.SHA256);
            var original = ReadOrEnroll(path, digest, true);
            if (original == null) return false;
            // Keep legacy pins readable. Only the original leaf can introduce
            // its public key, which can authenticate subsequent renewals.
            var keyPath = path + "." + Convert.ToHexString(original) + ".spki";
            var key = SHA256.HashData(certificate.PublicKey.ExportSubjectPublicKeyInfo());
            var savedKey = ReadOrEnroll(keyPath, key, original.SequenceEqual(digest));
            return savedKey != null && savedKey.SequenceEqual(key);
        }

        private static bool VerifyReceiver(Uri receiver, string directory, X509Certificate2 root,
            X509Certificate2 certificate, X509Chain chain, SslPolicyErrors errors) {
            if (!ValidateCertificate(certificate, chain, errors, root)) return false;
            if (root != null || errors == SslPolicyErrors.None) return true;
            return certificate.MatchesHostname(receiver.IdnHost, allowCommonName: false) &&
                RememberLeaf(receiver, directory, certificate);
        }

        public static void CheckTrust(string url, string caHash, string trustDirectory) {
            var receiver = new Uri(url);
            if (receiver.Scheme != Uri.UriSchemeHttps) return;
            using (var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(10)))
            using (var root = caHash.Length == 0 ? null : FindPanelCa(receiver, caHash, deadline.Token))
                Handshake(receiver, (certificate, chain, errors) =>
                    VerifyReceiver(receiver, trustDirectory, root, certificate, chain, errors), deadline.Token);
        }

        public static int Send(string url, string token, string caHash, string eventId, string json, string trustDirectory) {
            var receiver = new Uri(url);
            using (var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(10)))
            using (var root = caHash.Length == 0 ? null : FindPanelCa(receiver, caHash, deadline.Token))
            using (var handler = new HttpClientHandler { AllowAutoRedirect = false, UseCookies = false })
            using (var client = new HttpClient(handler))
            using (var request = new HttpRequestMessage(HttpMethod.Post, receiver)) {
                handler.ServerCertificateCustomValidationCallback = (_, certificate, chain, errors) =>
                    VerifyReceiver(receiver, trustDirectory, root, certificate, chain, errors);
                request.Content = new StringContent(json, Encoding.UTF8, "application/json");
                request.Headers.Add("X-Basaltwater-Event-ID", eventId);
                request.Headers.UserAgent.ParseAdd("basaltwater-notification/1.0");
                if (token.Length != 0) request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", token);
                using (var response = client.SendAsync(request, HttpCompletionOption.ResponseHeadersRead,
                    deadline.Token).GetAwaiter().GetResult()) {
                    return (int)response.StatusCode;
                }
            }
        }

        private static X509Certificate2 FindPanelCa(Uri receiver, string hash, CancellationToken cancellation) {
            try { return ReadPanelCa(receiver, hash, cancellation); }
            catch (Exception failure) { throw new PanelCaException(failure); }
        }

        // First contact with a private LAN panel, using the rules in lib/notification_trust.py.
        // Returns the CA file hash to pin, or "" when normal delivery should decide.
        // These handshakes carry neither the bearer token nor an event.
        public static string EnrollPanelCa(string url, string trustDirectory) {
            var receiver = new Uri(url);
            // Do not replace an established leaf with a first-contact CA.
            try {
                File.GetAttributes(LeafPath(receiver, trustDirectory));
                return "";
            } catch (FileNotFoundException) {
            } catch (DirectoryNotFoundException) {
            }
            using (var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(10))) {
                var unknownIssuer = false;
                var selfIssued = false;
                try {
                    Handshake(receiver, (certificate, chain, errors) => {
                        // Never try to fix an expired or mismatched certificate.
                        unknownIssuer = certificate != null && chain != null && chain.ChainStatus.Length != 0 &&
                            errors == SslPolicyErrors.RemoteCertificateChainErrors && chain.ChainStatus.All(status =>
                                (status.Status & ~(X509ChainStatusFlags.UntrustedRoot | X509ChainStatusFlags.PartialChain)) == 0);
                        selfIssued = certificate != null && certificate.SubjectName.Name == certificate.IssuerName.Name;
                        return true;
                    }, deadline.Token);
                } catch (Exception) { return ""; } // Delivery reports connection and TLS failures.
                if (!unknownIssuer) return "";
                byte[] bytes;
                try { bytes = DownloadPanelCa(receiver, false, deadline.Token); }
                catch (Exception failure) {
                    // Delivery still accepts a valid self-signed receiver without a panel CA.
                    if (selfIssued) return "";
                    throw new PanelCaException(failure);
                }
                try {
                    using (var root = ParsePanelCa(bytes))
                        Handshake(receiver, (certificate, chain, errors) =>
                            ValidateCertificate(certificate, chain, errors, root), deadline.Token);
                } catch (Exception failure) { throw new PanelCaException(failure); }
                return Convert.ToHexString(SHA256.HashData(bytes)).ToLowerInvariant();
            }
        }

        private static void Handshake(Uri receiver, Func<X509Certificate2, X509Chain, SslPolicyErrors, bool> validate,
            CancellationToken cancellation) {
            using (var client = new TcpClient(receiver.HostNameType == UriHostNameType.IPv6
                ? AddressFamily.InterNetworkV6 : AddressFamily.InterNetwork)) {
                client.ConnectAsync(receiver.DnsSafeHost, receiver.Port, cancellation).AsTask().GetAwaiter().GetResult();
                using (var stream = new SslStream(client.GetStream())) {
                    stream.AuthenticateAsClientAsync(new SslClientAuthenticationOptions {
                        TargetHost = receiver.DnsSafeHost,
                        RemoteCertificateValidationCallback = (_, certificate, chain, errors) =>
                            validate(certificate as X509Certificate2, chain, errors)
                    }, cancellation).GetAwaiter().GetResult();
                }
            }
        }

        private static X509Certificate2 ReadPanelCa(Uri receiver, string hash, CancellationToken cancellation) {
            var bytes = DownloadPanelCa(receiver, true, cancellation);
            if (!string.Equals(Convert.ToHexString(SHA256.HashData(bytes)), hash, StringComparison.OrdinalIgnoreCase))
                throw new CryptographicException("Panel CA hash mismatch.");
            return ParsePanelCa(bytes);
        }

        private static byte[] DownloadPanelCa(Uri receiver, bool allowProxy, CancellationToken cancellation) {
            var caUrl = new UriBuilder("http", receiver.Host, 8442, "/basaltwater-ca.crt").Uri;
            using (var handler = new HttpClientHandler { AllowAutoRedirect = false, UseCookies = false, UseProxy = allowProxy })
            using (var client = new HttpClient(handler) { MaxResponseContentBufferSize = 64 * 1024 })
            using (var response = client.GetAsync(caUrl, cancellation).GetAwaiter().GetResult()) {
                response.EnsureSuccessStatusCode();
                return response.Content.ReadAsByteArrayAsync().GetAwaiter().GetResult();
            }
        }

        private static X509Certificate2 ParsePanelCa(byte[] bytes) {
            return X509Certificate2.CreateFromPem(Encoding.ASCII.GetString(bytes));
        }

        private static bool ValidateCertificate(X509Certificate2 certificate, X509Chain suppliedChain,
            SslPolicyErrors errors, X509Certificate2 root) {
            if (certificate == null || (errors & ~SslPolicyErrors.RemoteCertificateChainErrors) != 0)
                return false;
            if (root == null) {
                if (errors == SslPolicyErrors.None) return true;
                // Permit an untrusted self-issued leaf. Expiration, wrong EKU and
                // other chain errors still fail. No machine trust settings change.
                if (certificate.SubjectName.Name != certificate.IssuerName.Name || suppliedChain == null ||
                    suppliedChain.ChainElements.Count != 1) return false;
                foreach (var status in suppliedChain.ChainStatus)
                    if ((status.Status & ~X509ChainStatusFlags.UntrustedRoot) != 0) return false;
                root = certificate;
            }
            using (var chain = new X509Chain()) {
                chain.ChainPolicy.TrustMode = X509ChainTrustMode.CustomRootTrust;
                chain.ChainPolicy.CustomTrustStore.Add(root);
                chain.ChainPolicy.DisableCertificateDownloads = true;
                chain.ChainPolicy.RevocationMode = X509RevocationMode.NoCheck;
                chain.ChainPolicy.ApplicationPolicy.Add(new Oid("1.3.6.1.5.5.7.3.1"));
                if (suppliedChain != null)
                    foreach (var element in suppliedChain.ChainElements)
                        chain.ChainPolicy.ExtraStore.Add(element.Certificate);
                return chain.Build(certificate);
            }
        }
    }
}
