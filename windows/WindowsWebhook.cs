// Windows setup sends one bounded request with certificate trust scoped to this receiver.
using System;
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

        public static int Send(string url, string token, string caHash, string eventId, string json) {
            var receiver = new Uri(url);
            using (var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(10)))
            using (var root = caHash.Length == 0 ? null : FindPanelCa(receiver, caHash, deadline.Token))
            using (var handler = new HttpClientHandler { AllowAutoRedirect = false, UseCookies = false })
            using (var client = new HttpClient(handler))
            using (var request = new HttpRequestMessage(HttpMethod.Post, receiver)) {
                handler.ServerCertificateCustomValidationCallback = (_, certificate, chain, errors) =>
                    ValidateCertificate(certificate, chain, errors, root);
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

        private static X509Certificate2 ReadPanelCa(Uri receiver, string hash, CancellationToken cancellation) {
            var caUrl = new UriBuilder("http", receiver.Host, 8442, "/basaltwater-ca.crt").Uri;
            using (var handler = new HttpClientHandler { AllowAutoRedirect = false, UseCookies = false })
            using (var client = new HttpClient(handler) { MaxResponseContentBufferSize = 64 * 1024 })
            using (var response = client.GetAsync(caUrl, cancellation).GetAwaiter().GetResult()) {
                response.EnsureSuccessStatusCode();
                var bytes = response.Content.ReadAsByteArrayAsync().GetAwaiter().GetResult();
                if (!string.Equals(Convert.ToHexString(SHA256.HashData(bytes)), hash, StringComparison.OrdinalIgnoreCase))
                    throw new CryptographicException("Panel CA hash mismatch.");
                return X509Certificate2.CreateFromPem(Encoding.ASCII.GetString(bytes));
            }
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
