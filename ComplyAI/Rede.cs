using System;
using System.Net.Http;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Net.Security;

namespace ComplyAI
{
    // Ligação ao servidor. O servidor fala HTTPS quando tem um certificado (server.py / tools/make_dev_cert.py),
    // para que a palavra-passe e o token de sessão viajem cifrados e um intermediário na rede não os possa ler nem
    // alterar. Como o certificado de desenvolvimento é auto-assinado, não é validável por uma autoridade (CA): a
    // aplicação confia nele comparando a sua impressão digital SHA-256 com a fixada aqui (CERT_FINGERPRINT), e
    // continua a confiar normalmente num certificado assinado por uma CA (o caminho de produção na LEONI).
    public static class Rede
    {
        public const string SERVER_URL = "https://localhost:9000";

        // Impressão digital SHA-256 (sobre o DER) do certificado de desenvolvimento. Impressa por
        // tools/make_dev_cert.py; trocar aqui se o certificado for gerado de novo. Sem dois pontos, maiúsculas.
        private const string CERT_FINGERPRINT =
            "048D6D8793DA1C5B5FCD331DB26600BFF8032E264078FA93B939AC0B14B90C22";

        public static HttpClient CriarHttpClient(TimeSpan timeout)
        {
            var handler = new HttpClientHandler
            {
                ServerCertificateCustomValidationCallback = ValidarCertificado
            };
            return new HttpClient(handler) { Timeout = timeout };
        }

        // Confia se: (a) o certificado é válido para uma CA de confiança (produção), ou (b) é exatamente o nosso
        // certificado de desenvolvimento fixado. Qualquer outro certificado não fiável é recusado.
        private static bool ValidarCertificado(
            HttpRequestMessage pedido, X509Certificate2 cert, X509Chain cadeia, SslPolicyErrors erros)
        {
            if (erros == SslPolicyErrors.None)
                return true;
            if (cert == null)
                return false;
            using (var sha = SHA256.Create())
            {
                string impressao = BitConverter.ToString(sha.ComputeHash(cert.RawData)).Replace("-", "");
                return string.Equals(impressao, CERT_FINGERPRINT, StringComparison.OrdinalIgnoreCase);
            }
        }
    }
}
