using System;

namespace ComplyAI
{
    // Sessão de administrador. Ver / ler os dados é livre (um "guest", sem login); editar exige um administrador.
    // O token e o papel ficam aqui, válidos para toda a aplicação (como o Idioma). A autenticação é feita no
    // servidor (/auth/login, ver server.py); as palavras-passe são guardadas lá só como hash (Argon2id), nunca em
    // claro. O token é temporário (expira) e some quando a aplicação fecha -> ao reabrir, volta a ser preciso o login.
    public static class Sessao
    {
        public static string Token { get; private set; } = "";
        public static string Utilizador { get; private set; } = "";
        public static string Papel { get; private set; } = "guest";
        public static bool Admin { get { return Papel == "admin" && Token.Length > 0; } }

        // O servidor guarda o utilizador em minúsculas ("rui ferreira"); para mostrar, capitaliza-se ("Rui Ferreira")
        public static string NomeApresentado
        {
            get
            {
                return string.IsNullOrEmpty(Utilizador)
                    ? ""
                    : System.Globalization.CultureInfo.CurrentCulture.TextInfo.ToTitleCase(Utilizador);
            }
        }

        // Avisa as janelas abertas para atualizarem o que o utilizador pode editar
        public static event EventHandler Mudou;

        public static void Entrar(string token, string utilizador, string papel)
        {
            Token = token ?? "";
            Utilizador = utilizador ?? "";
            Papel = papel ?? "guest";
            Mudou?.Invoke(null, EventArgs.Empty);
        }

        public static void Sair()
        {
            Token = "";
            Utilizador = "";
            Papel = "guest";
            Mudou?.Invoke(null, EventArgs.Empty);
        }
    }
}
