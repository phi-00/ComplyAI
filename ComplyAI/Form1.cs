using System;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Runtime.InteropServices;
using System.Collections.Generic;
using System.Text.Json;
using System.Threading.Tasks;
using System.Windows.Forms;

namespace ComplyAI
{
    public partial class Form1 : Form
    {
        private static readonly string SERVER_URL = Rede.SERVER_URL;
        private static readonly HttpClient httpClient = Rede.CriarHttpClient(TimeSpan.FromMinutes(10));

        private const int WmNclButtonDown = 0x00A1;
        private const int HtCaption = 0x2;
        private readonly string projetoNome;
        private int? activeDocumentId;

        // Escolha do documento do projeto (à direita de "Titulo:"): a matriz, os requisitos, as ITs e os conflitos
        // mostrados são os do documento escolhido. A escolha mantém-se ao atualizar / mudar de língua.
        private ComboBox documentoCombo;
        private bool preenchendoDocumentos;

        private class DocumentoItem
        {
            public int Id;
            public string Titulo;
            public string Caminho;
            public string Ficheiro;
            public override string ToString() { return Titulo; }
        }
        private readonly Dictionary<int, string> alteracoesRequisitos =
            new Dictionary<int, string>();
        private readonly List<Dictionary<string, string>> chatHistory =
            new List<Dictionary<string, string>>();
        private readonly Dictionary<string, string> etiquetasValores =
            new Dictionary<string, string>();
        private readonly List<Action<float>> alvosFonte = new List<Action<float>>();
        private readonly List<Font> fontesAplicadas = new List<Font>();
        private ToolStripMenuItem textoMenu;
        private ToolStripMenuItem aumentarFonteMenu;
        private ToolStripMenuItem diminuirFonteMenu;
        private ToolStripMenuItem restaurarFonteMenu;
        private int escalaFontePercentual = 100;

        // Cada carregamento (abrir, Atualizar, mudar de língua, fim de uma procura) tem um número; uma resposta que
        // chega depois de um carregamento mais recente já ter começado é ignorada. Sem isto, ao mudar de língua logo a
        // seguir a outro carregamento, a resposta antiga (na outra língua) podia chegar por último e ficar nas tabelas.
        private int cargaAtual;
        private bool recarregarAoMostrar;

        // Caminhos dos ficheiros no servidor, para o rato: código de IT tal como está escrito ("WI 3196-11") ou nome
        // de ficheiro -> caminho completo ("" = o servidor não tem o ficheiro). Vêm com a matriz, os documentos e as
        // respostas do chat.
        private readonly Dictionary<string, string> caminhosFicheiros =
            new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        private string caminhoDocumento = "";
        private readonly ToolTip dicaFicheiro = new ToolTip { AutoPopDelay = 30000, InitialDelay = 300, ReshowDelay = 100 };
        private readonly ToolTip dicaChat = new ToolTip();
        private string dicaChatAtual = "";
        // o mesmo padrão que o servidor usa (LocalLLM/complyai/chat.py, _IT_RE)
        private static readonly System.Text.RegularExpressions.Regex CodigoIt =
            new System.Text.RegularExpressions.Regex(
                @"\b(WI|IC|VA|PI|IT)\s*-?\s*(\d{4})(?:\s*-\s*(\d{2}))?(?:\s*(?:A|Anexo|Annex)\s*(\d{1,2}))?\b",
                System.Text.RegularExpressions.RegexOptions.IgnoreCase);

        // Procura de ficheiros novos no servidor (botão e verificação periódica)
        private readonly Timer timerProcura = new Timer { Interval = 60000 };
        private string ultimaAlteracaoServidor;
        private bool procuraEmCurso;

        // "Fontes" debaixo de cada resposta do chat: uma linha "▸ Fontes (n)" que abre / fecha a lista
        private class BlocoFontes
        {
            public int Inicio;          // posição do "▸" no histórico
            public int Comprimento;     // comprimento da linha "▸ Fontes (n)"
            public bool Aberto;
            public int ComprimentoLista;
            public readonly List<KeyValuePair<string, string>> Itens = new List<KeyValuePair<string, string>>();
        }
        private readonly List<BlocoFontes> blocosFontes = new List<BlocoFontes>();

        [DllImport("user32.dll")]
        private static extern bool ReleaseCapture();

        [DllImport("user32.dll")]
        private static extern IntPtr SendMessage(IntPtr hWnd, int msg, int wParam, int lParam);

        public string ProjetoPath { get; private set; }

        public Form1()
            : this(string.Empty)
        {
        }

        public Form1(string projetoPath)
        {
            InitializeComponent();
            KeyPreview = true;
            KeyDown += Form1_KeyDown;

            ProjetoPath = projetoPath ?? string.Empty;
            projetoNome = string.IsNullOrWhiteSpace(ProjetoPath)
                ? string.Empty
                : new DirectoryInfo(ProjetoPath).Name;
            Text = "ComplyAI";
            TitleBar.MouseDown += TitleBar_MouseDown;
            menuStrip1.MouseDown += TitleBar_MouseDown;
            button1.BringToFront();
            button2.BringToFront();
            button3.BringToFront();
            sairToolStripMenuItem.Click += sairToolStripMenuItem_Click;
            abrirOutroProjetoToolStripMenuItem.Click += abrirOutroProjetoToolStripMenuItem_Click;
            pedirCookiesToolStripMenuItem.Click += pedirCookiesToolStripMenuItem_Click;
            procurarFicheirosToolStripMenuItem.Click += procurarFicheirosToolStripMenuItem_Click;
            atualizarToolStripMenuItem.Click += atualizarToolStripMenuItem_Click;
            descarregarMatrizToolStripMenuItem.Click += descarregarMatrizToolStripMenuItem_Click;
            enviarAlteracoesToolStripMenuItem.Click += enviarAlteracoesToolStripMenuItem_Click;
            chatbotToolStripMenuItem.Click += chatbotToolStripMenuItem_Click;
            chatEntrada.KeyDown += chatEntrada_KeyDown;
            enviarResolucaoConflitos.Click += enviarResolucaoConflitos_Click;
            requisitosGrid.CellDoubleClick += requisitosGrid_CellDoubleClick;
            dataGridView1.CellEndEdit += dataGridView1_CellEndEdit;
            requisitosGrid.CellEndEdit += requisitosGrid_CellEndEdit;
            Load += Form1_Load;

            CriarMenuAdmin();
            CriarMenuIdioma();
            CriarMenuVerificarIts();
            CriarOrdenacaoConflitos();
            CriarMenuTexto();
            CriarSeletorDocumento();
            CapturarFontes(this);
            AplicarEscalaFonte();
            Idioma.Aplicar(this);
            Idioma.Mudou += Idioma_Mudou;
            Sessao.Mudou += Sessao_Mudou;
            AplicarSessao();
            FormClosed += (s, e) =>
            {
                Idioma.Mudou -= Idioma_Mudou;
                Sessao.Mudou -= Sessao_Mudou;
                foreach (Font fonte in fontesAplicadas)
                    fonte.Dispose();
                fontesAplicadas.Clear();
                if (TopLevel) // dentro da janela inicial, fechar o projeto só volta à lista de projetos
                    Application.Exit();
            };

            // Uma janela de projeto escondida ("Abrir outro projeto" esconde-a) só recarrega quando volta a aparecer
            VisibleChanged += async (s, e) =>
            {
                if (Visible && recarregarAoMostrar)
                {
                    recarregarAoMostrar = false;
                    await ObterDocumentosAtivos();
                }
            };

            chatHistorico.MouseUp += chatHistorico_MouseUp;
            chatHistorico.MouseMove += chatHistorico_MouseMove;
            timerProcura.Tick += timerProcura_Tick;
            timerProcura.Start();
            FormClosed += (s, e) => timerProcura.Stop();
        }

        // Menu "Idioma / Language" com Português e English. A escolha vale para a aplicação toda (Idioma.cs): os
        // textos fixos mudam logo e o conteúdo (matriz, requisitos, ITs) volta a ser pedido ao servidor na outra
        // língua; o chat responde na língua escolhida.
        private ToolStripMenuItem idiomaMenu, idiomaPt, idiomaEn;

        private void CriarMenuIdioma()
        {
            idiomaPt = new ToolStripMenuItem("Português") { Tag = "idioma" };
            idiomaEn = new ToolStripMenuItem("English") { Tag = "idioma" };
            idiomaPt.Click += (s, e) => Idioma.Definir("pt");
            idiomaEn.Click += (s, e) => Idioma.Definir("en");
            idiomaMenu = new ToolStripMenuItem("Idioma");
            idiomaMenu.DropDownItems.Add(idiomaPt);
            idiomaMenu.DropDownItems.Add(idiomaEn);
            idiomaMenu.ForeColor = cooToolStripMenuItem.ForeColor;
            idiomaMenu.Font = cooToolStripMenuItem.Font;
            menuStrip1.Items.Add(idiomaMenu);
            MarcarIdioma();
        }

        private void CriarMenuTexto()
        {
            textoMenu = new ToolStripMenuItem("Texto");
            aumentarFonteMenu = new ToolStripMenuItem("Aumentar fonte");
            diminuirFonteMenu = new ToolStripMenuItem("Diminuir fonte");
            restaurarFonteMenu = new ToolStripMenuItem("Restaurar fonte");
            aumentarFonteMenu.Click += (s, e) => AlterarEscalaFonte(10);
            diminuirFonteMenu.Click += (s, e) => AlterarEscalaFonte(-10);
            restaurarFonteMenu.Click += (s, e) => DefinirEscalaFonte(100);
            textoMenu.DropDownItems.Add(aumentarFonteMenu);
            textoMenu.DropDownItems.Add(diminuirFonteMenu);
            textoMenu.DropDownItems.Add(restaurarFonteMenu);
            textoMenu.ForeColor = cooToolStripMenuItem.ForeColor;
            textoMenu.Font = cooToolStripMenuItem.Font;
            menuStrip1.Items.Add(textoMenu);
        }

        private void CapturarFontes(Control controlo)
        {
            // Scaling the form font triggers AutoScaleMode.Font and resizes the entire layout.
            if (controlo != this && controlo != chatHistorico)
                AdicionarAlvoFonte(controlo.Font, fonte => controlo.Font = fonte);

            var grelha = controlo as DataGridView;
            if (grelha != null)
            {
                CapturarFonte(grelha.DefaultCellStyle);
                CapturarFonte(grelha.ColumnHeadersDefaultCellStyle);
                CapturarFonte(grelha.RowHeadersDefaultCellStyle);
                CapturarFonte(grelha.RowsDefaultCellStyle);
                CapturarFonte(grelha.AlternatingRowsDefaultCellStyle);
                foreach (DataGridViewColumn coluna in grelha.Columns)
                {
                    CapturarFonte(coluna.DefaultCellStyle);
                    CapturarFonte(coluna.HeaderCell.Style);
                }
            }

            var strip = controlo as ToolStrip;
            if (strip != null)
                CapturarFontes(strip.Items);

            foreach (Control filho in controlo.Controls)
                CapturarFontes(filho);
        }

        private void CapturarFontes(ToolStripItemCollection itens)
        {
            foreach (ToolStripItem item in itens)
            {
                AdicionarAlvoFonte(item.Font, fonte => item.Font = fonte);
                var submenu = item as ToolStripDropDownItem;
                if (submenu != null && submenu.HasDropDownItems)
                    CapturarFontes(submenu.DropDownItems);
            }
        }

        private void CapturarFonte(DataGridViewCellStyle estilo)
        {
            if (estilo.Font != null)
                AdicionarAlvoFonte(estilo.Font, fonte => estilo.Font = fonte);
        }

        private void AdicionarAlvoFonte(Font fonteOriginal, Action<Font> definirFonte)
        {
            if (fonteOriginal == null)
                return;

            alvosFonte.Add(escala =>
            {
                var fonteEscalada = new Font(
                    fonteOriginal.FontFamily,
                    fonteOriginal.Size * escala,
                    fonteOriginal.Style,
                    fonteOriginal.Unit,
                    fonteOriginal.GdiCharSet,
                    fonteOriginal.GdiVerticalFont);
                fontesAplicadas.Add(fonteEscalada);
                definirFonte(fonteEscalada);
            });
        }

        private void AlterarEscalaFonte(int variacao)
        {
            DefinirEscalaFonte(escalaFontePercentual + variacao);
        }

        private void Form1_KeyDown(object sender, KeyEventArgs e)
        {
            if (!e.Control)
                return;

            if (e.KeyCode == Keys.Oemplus || e.KeyCode == Keys.Add)
                AlterarEscalaFonte(10);
            else if (e.KeyCode == Keys.OemMinus || e.KeyCode == Keys.Subtract)
                AlterarEscalaFonte(-10);
            else
                return;

            e.Handled = true;
            e.SuppressKeyPress = true;
        }

        private void DefinirEscalaFonte(int percentual)
        {
            escalaFontePercentual = Math.Max(80, Math.Min(150, percentual));
            AplicarEscalaFonte();
        }

        private void AplicarEscalaFonte()
        {
            foreach (Font fonte in fontesAplicadas)
                fonte.Dispose();
            fontesAplicadas.Clear();

            float escala = escalaFontePercentual / 100f;
            foreach (Action<float> aplicarFonte in alvosFonte)
                aplicarFonte(escala);

            chatHistorico.ZoomFactor = escala;
            aumentarFonteMenu.Enabled = escalaFontePercentual < 150;
            diminuirFonteMenu.Enabled = escalaFontePercentual > 80;
            restaurarFonteMenu.Enabled = escalaFontePercentual != 100;
            AtualizarLayoutEscalaFonte();
            Matriz.Invalidate();
        }

        private void AtualizarLayoutEscalaFonte()
        {
            int topoEtiquetas = TitleBar.Top + menuStrip1.Bottom + 2;
            label1.Top = topoEtiquetas;
            label2.Top = topoEtiquetas;
            PosicionarSeletorDocumento();

            int alturaEtiquetas = Math.Max(label1.Height, label2.Height);
            if (documentoCombo.Visible)
                alturaEtiquetas = Math.Max(alturaEtiquetas, documentoCombo.Height);
            TitleBar.Height = menuStrip1.Bottom + alturaEtiquetas + 2;
            Matriz.Top = TitleBar.Bottom + 6;
        }

        private void CriarSeletorDocumento()
        {
            documentoCombo = new ComboBox
            {
                DropDownStyle = ComboBoxStyle.DropDownList,
                Font = new Font("Segoe UI Semibold", 11F, FontStyle.Bold),
                FlatStyle = FlatStyle.Flat,
                Visible = false,
                TabStop = false,
            };
            documentoCombo.SelectedIndexChanged += documentoCombo_SelectedIndexChanged;
            Controls.Add(documentoCombo);
            documentoCombo.BringToFront();
            label2.SizeChanged += (s, e) => PosicionarSeletorDocumento();
            Resize += (s, e) => PosicionarSeletorDocumento();
        }

        private void PosicionarSeletorDocumento()
        {
            if (documentoCombo == null)
                return;
            documentoCombo.Left = label2.Right + 6;
            documentoCombo.Top = label2.Top + Math.Max(0, (label2.Height - documentoCombo.Height) / 2);
            int disponivel = ClientSize.Width - documentoCombo.Left - 20;
            documentoCombo.Width = Math.Max(200, Math.Min(700, disponivel));
            documentoCombo.DropDownWidth = Math.Max(documentoCombo.Width, 500);
        }

        private int? documentoMostrado; // o documento cujos dados estão nas tabelas (para voltar atrás ao cancelar)

        private async void documentoCombo_SelectedIndexChanged(object sender, EventArgs e)
        {
            if (preenchendoDocumentos)
                return;
            var item = documentoCombo.SelectedItem as DocumentoItem;
            if (item == null || item.Id == documentoMostrado)
                return;

            // as alterações por enviar são do documento mostrado: enviadas depois iriam para o outro documento
            if (alteracoesRequisitos.Count > 0)
            {
                var r = MessageBox.Show(
                    Idioma.T("Há alterações por enviar neste documento. Mudar de documento descarta-as.\n\nMudar mesmo assim?"),
                    Idioma.T("Mudar de documento"), MessageBoxButtons.YesNo, MessageBoxIcon.Warning);
                if (r != DialogResult.Yes)
                {
                    SelecionarDocumentoNoCombo(documentoMostrado);
                    return;
                }
                alteracoesRequisitos.Clear();
            }

            int carga = ++cargaAtual;
            try
            {
                await MostrarDocumento(item, carga);
            }
            catch (Exception ex)
            {
                MessageBox.Show(
                    Idioma.T("Não foi possível obter os documentos do projeto:\n\n") + ex.Message,
                    Idioma.T("Erro de comunicação"),
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);
            }
        }

        private void SelecionarDocumentoNoCombo(int? id)
        {
            preenchendoDocumentos = true;
            try
            {
                foreach (object o in documentoCombo.Items)
                    if (((DocumentoItem)o).Id == id)
                    {
                        documentoCombo.SelectedItem = o;
                        break;
                    }
            }
            finally
            {
                preenchendoDocumentos = false;
            }
        }

        private async Task MostrarDocumento(DocumentoItem item, int carga)
        {
            activeDocumentId = item.Id;
            documentoMostrado = item.Id;
            caminhoDocumento = item.Caminho;
            if (!string.IsNullOrEmpty(item.Ficheiro) && !string.IsNullOrEmpty(caminhoDocumento))
                caminhosFicheiros[item.Ficheiro] = caminhoDocumento;
            dicaFicheiro.SetToolTip(label2, TextoCaminho(caminhoDocumento));
            dicaFicheiro.SetToolTip(documentoCombo, TextoCaminho(caminhoDocumento));
            await CarregarMatrizJson(item.Id, carga);
        }

        private void EsconderSeletorDocumento()
        {
            preenchendoDocumentos = true;
            documentoCombo.Items.Clear();
            preenchendoDocumentos = false;
            documentoCombo.Visible = false;
            documentoMostrado = null;
            AtualizarLayoutEscalaFonte();
        }

        private void MarcarIdioma()
        {
            idiomaPt.Checked = !Idioma.Ingles;
            idiomaEn.Checked = Idioma.Ingles;
        }

        // Menu "Acesso de administrador": ver / ler é livre; editar os dados exige um administrador autenticado.
        // Depois do login, o token vai no cabeçalho Authorization de todos os pedidos e as grelhas ficam editáveis.
        private ToolStripMenuItem adminMenu;

        private void CriarMenuAdmin()
        {
            adminMenu = new ToolStripMenuItem { Tag = "idioma" };   // texto gerido em AtualizarMenuAdmin (tem o nome do utilizador)
            adminMenu.ForeColor = cooToolStripMenuItem.ForeColor;
            adminMenu.Font = cooToolStripMenuItem.Font;
            menuStrip1.Items.Add(adminMenu);
            AtualizarMenuAdmin();
        }

        private void AtualizarMenuAdmin()
        {
            if (adminMenu == null)
                return;
            adminMenu.DropDownItems.Clear();
            if (Sessao.Admin)
            {
                adminMenu.Text = Idioma.T("Administrador: ") + Sessao.NomeApresentado;
                var sair = new ToolStripMenuItem(Idioma.T("Terminar sessão"));
                sair.Click += (s, e) => Sessao.Sair();
                adminMenu.DropDownItems.Add(sair);
            }
            else
            {
                adminMenu.Text = Idioma.T("Acesso de administrador");
                var entrar = new ToolStripMenuItem(Idioma.T("Iniciar sessão"));
                entrar.Click += async (s, e) => await MostrarLogin();
                adminMenu.DropDownItems.Add(entrar);
            }
        }

        private void Sessao_Mudou(object sender, EventArgs e)
        {
            AplicarSessao();
        }

        // Aplica o estado da sessão: o token em todos os pedidos e o que o utilizador pode editar.
        private void AplicarSessao()
        {
            bool admin = Sessao.Admin;
            httpClient.DefaultRequestHeaders.Authorization =
                admin ? new AuthenticationHeaderValue("Bearer", Sessao.Token) : null;

            dataGridView1.ReadOnly = !admin;
            foreach (DataGridViewColumn column in dataGridView1.Columns)
                column.ReadOnly = !admin;
            requisitosGrid.ReadOnly = !admin;

            enviarAlteracoesToolStripMenuItem.Enabled = admin;
            enviarResolucaoConflitos.Enabled = admin;

            AtualizarMenuAdmin();
        }

        // Pequena caixa de login; em caso de sucesso guarda o token na sessão (Sessao.Entrar).
        private async Task MostrarLogin()
        {
            string user, pass;
            using (var dialog = new Form())
            {
                dialog.Text = Idioma.T("Acesso de administrador");
                dialog.FormBorderStyle = FormBorderStyle.FixedDialog;
                dialog.StartPosition = FormStartPosition.CenterParent;
                dialog.MinimizeBox = false;
                dialog.MaximizeBox = false;
                dialog.ClientSize = new Size(320, 170);

                var lblUser = new Label { Text = Idioma.T("Utilizador"), Left = 16, Top = 16, Width = 288 };
                var txtUser = new TextBox { Left = 16, Top = 38, Width = 288 };
                var lblPass = new Label { Text = Idioma.T("Palavra-passe"), Left = 16, Top = 70, Width = 288 };
                var txtPass = new TextBox { Left = 16, Top = 92, Width = 288, UseSystemPasswordChar = true };
                var ok = new Button { Text = Idioma.T("Entrar"), DialogResult = DialogResult.OK, Left = 148, Top = 128, Width = 75 };
                var cancel = new Button { Text = Idioma.T("Cancelar"), DialogResult = DialogResult.Cancel, Left = 229, Top = 128, Width = 75 };
                dialog.Controls.AddRange(new Control[] { lblUser, txtUser, lblPass, txtPass, ok, cancel });
                dialog.AcceptButton = ok;
                dialog.CancelButton = cancel;

                if (dialog.ShowDialog(this) != DialogResult.OK)
                    return;
                user = txtUser.Text.Trim();
                pass = txtPass.Text;
            }
            if (user.Length == 0 || pass.Length == 0)
                return;

            try
            {
                string payload = JsonSerializer.Serialize(new { username = user, password = pass });
                using (var content = new StringContent(payload, System.Text.Encoding.UTF8, "application/json"))
                using (var response = await httpClient.PostAsync(SERVER_URL + "/auth/login", content))
                {
                    string body = await response.Content.ReadAsStringAsync();
                    if (!response.IsSuccessStatusCode)
                    {
                        string msg = Idioma.T("Credenciais inválidas");
                        try
                        {
                            using (var erro = JsonDocument.Parse(body))
                                if (erro.RootElement.TryGetProperty("error", out var er))
                                    msg = er.GetString();
                        }
                        catch { }
                        MessageBox.Show(msg, Idioma.T("Acesso de administrador"),
                            MessageBoxButtons.OK, MessageBoxIcon.Warning);
                        return;
                    }
                    using (var doc = JsonDocument.Parse(body))
                    {
                        var r = doc.RootElement;
                        Sessao.Entrar(r.GetProperty("token").GetString(),
                                      r.GetProperty("username").GetString(),
                                      r.GetProperty("role").GetString());
                    }
                }
            }
            catch (Exception ex)
            {
                MessageBox.Show(Idioma.T("Não foi possível iniciar sessão:\n\n") + ex.Message,
                    Idioma.T("Erro"), MessageBoxButtons.OK, MessageBoxIcon.Error);
            }
        }

        // Para ações iniciadas pelo utilizador: se não for administrador, oferece o login e devolve o estado final.
        private async Task<bool> ExigirAdmin()
        {
            if (Sessao.Admin)
                return true;
            var r = MessageBox.Show(
                Idioma.T("Esta ação precisa de acesso de administrador. Iniciar sessão agora?"),
                Idioma.T("Acesso de administrador"),
                MessageBoxButtons.OKCancel, MessageBoxIcon.Information);
            if (r != DialogResult.OK)
                return false;
            await MostrarLogin();
            return Sessao.Admin;
        }

        private async void Idioma_Mudou(object sender, EventArgs e)
        {
            MarcarIdioma();
            AtualizarMenuAdmin();
            Idioma.Aplicar(this);
            if (!Visible)
            {
                recarregarAoMostrar = true;
                return;
            }
            await ObterDocumentosAtivos();
        }

        private async void atualizarToolStripMenuItem_Click(object sender, EventArgs e)
        {
            await ObterDocumentosAtivos();
        }

        private async void Form1_Load(object sender, EventArgs e)
        {
            await ObterDocumentosAtivos();
        }

        private async Task ObterDocumentosAtivos()
        {
            if (string.IsNullOrWhiteSpace(projetoNome))
                return;

            int carga = ++cargaAtual;
            try
            {
                string url = SERVER_URL + "/projects/" +
                             Uri.EscapeDataString(projetoNome) + "/documents?" + Idioma.Query;
                using (var response = await httpClient.GetAsync(url))
                {
                    if (carga != cargaAtual)
                        return; // entretanto começou outro carregamento (p. ex. outra língua)
                    if (!response.IsSuccessStatusCode)
                    {
                        label1.Text = Idioma.T("Cliente: ") + projetoNome;
                        label2.Text = Idioma.T("Titulo: Sem documentos processados");
                        EsconderSeletorDocumento();
                        return;
                    }

                    string json = await response.Content.ReadAsStringAsync();
                    if (carga != cargaAtual)
                        return;
                    using (var document = JsonDocument.Parse(json))
                    {
                        JsonElement root = document.RootElement;
                        JsonElement documentsElement;
                        if (!root.TryGetProperty("documents", out documentsElement) ||
                            documentsElement.GetArrayLength() == 0)
                        {
                            label1.Text = Idioma.T("Cliente: ") + projetoNome;
                            label2.Text = Idioma.T("Titulo: Sem documentos processados");
                            activeDocumentId = null;
                            EsconderSeletorDocumento();
                            return;
                        }

                        var itens = new List<DocumentoItem>();
                        foreach (JsonElement documentRow in documentsElement.EnumerateArray())
                        {
                            string ficheiro = LerPropriedade(documentRow, "source_file");
                            string titulo = LerPropriedade(documentRow, "title");
                            itens.Add(new DocumentoItem
                            {
                                Id = documentRow.GetProperty("id").GetInt32(),
                                Titulo = string.IsNullOrWhiteSpace(titulo) ? ficheiro : titulo,
                                Caminho = LerPropriedade(documentRow, "path"),
                                Ficheiro = ficheiro,
                            });
                        }

                        // o documento escolhido antes (Atualizar, mudar de língua) continua escolhido; senão o
                        // que o servidor indica (o mais recente)
                        DocumentoItem escolhido = itens.FirstOrDefault(i => i.Id == documentoMostrado);
                        if (escolhido == null &&
                            root.TryGetProperty("active_document_id", out JsonElement activeIdElement) &&
                            activeIdElement.ValueKind == JsonValueKind.Number)
                        {
                            int idServidor = activeIdElement.GetInt32();
                            escolhido = itens.FirstOrDefault(i => i.Id == idServidor);
                        }
                        if (escolhido == null)
                            escolhido = itens[0];

                        label1.Text = Idioma.T("Cliente: ") + projetoNome;
                        label2.Text = Idioma.T("Titulo:");
                        preenchendoDocumentos = true;
                        try
                        {
                            documentoCombo.Items.Clear();
                            foreach (DocumentoItem item in itens)
                                documentoCombo.Items.Add(item);
                            documentoCombo.SelectedItem = escolhido;
                        }
                        finally
                        {
                            preenchendoDocumentos = false;
                        }
                        documentoCombo.Visible = true;
                        AtualizarLayoutEscalaFonte();

                        await MostrarDocumento(escolhido, carga);
                    }
                }
            }
            catch (Exception ex)
            {
                label1.Text = Idioma.T("Cliente: ") + projetoNome;
                label2.Text = Idioma.T("Titulo: Erro ao obter documentos");
                EsconderSeletorDocumento();
                MessageBox.Show(
                    Idioma.T("Não foi possível obter os documentos do projeto:\n\n") + ex.Message,
                    Idioma.T("Erro de comunicação"),
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);
            }
        }

        // "Procurar ficheiros novos": o servidor procura PDF novos ou alterados em files/ITs/ (ITs do LEONI) e na pasta
        // do projeto (files/<projeto>/) e analisa-os (server.py, /projects/<projeto>/scan). Os ficheiros são postos
        // nessas pastas do servidor; a aplicação não envia PDF. A análise de um documento novo pode demorar (minutos a
        // perto de uma hora): a aplicação continua a funcionar e o menu mostra o progresso.
        private async void procurarFicheirosToolStripMenuItem_Click(object sender, EventArgs e)
        {
            if (procuraEmCurso)
                return;
            procuraEmCurso = true;
            procurarFicheirosToolStripMenuItem.Enabled = false;
            verificarItsMenu.Enabled = false;
            procurarFicheirosToolStripMenuItem.Text = Idioma.T("A procurar ficheiros novos...");
            try
            {
                string jobId = await ComecarTrabalho(
                    SERVER_URL + "/projects/" + Uri.EscapeDataString(projetoNome) + "/scan");
                var resultados = new List<string[]>();
                int itsPorVerificar = 0;
                using (JsonDocument fim = JsonDocument.Parse(
                    await AcompanharTrabalho(jobId, procurarFicheirosToolStripMenuItem)))
                {
                    JsonElement root = fim.RootElement;
                    if (root.TryGetProperty("results", out JsonElement lista) && lista.ValueKind == JsonValueKind.Array)
                        foreach (JsonElement r in lista.EnumerateArray())
                        {
                            resultados.Add(new[]
                            {
                                LerPropriedade(r, "file"),
                                LerPropriedade(r, "result"),
                                r.TryGetProperty("error", out JsonElement erro) &&
                                erro.ValueKind == JsonValueKind.String ? erro.GetString() : ""
                            });
                            string caminho = LerPropriedade(r, "path");
                            if (!string.IsNullOrEmpty(caminho))
                                caminhosFicheiros[Path.GetFileName(caminho)] = caminho;
                        }
                    int.TryParse(LerPropriedade(root, "its_pending"), out itsPorVerificar);
                }
                await ObterDocumentosAtivos();
                ultimaAlteracaoServidor = null; // a verificação periódica volta a ler o estado do servidor

                string notaIts = itsPorVerificar > 0
                    ? "\n\n" + itsPorVerificar + Idioma.T(" IT(s) nova(s) ou atualizada(s) ainda não verificada(s) " +
                      "com os requisitos: a verificação corre de noite ou em \"Verificar documentos com ITs novas\".")
                    : "";
                if (resultados.Count == 0)
                {
                    MessageBox.Show(
                        Idioma.T("Não há ficheiros novos ou alterados na pasta do projeto nem na pasta das ITs no servidor.") +
                        notaIts,
                        Idioma.T("Procurar ficheiros novos"),
                        MessageBoxButtons.OK,
                        MessageBoxIcon.Information);
                    return;
                }

                var linhas = new List<string>();
                foreach (string[] r in resultados)
                    linhas.Add("• " + r[0] + " — " + TextoResultado(r[1]) +
                               (string.IsNullOrEmpty(r[2]) ? "" : ": " + r[2]));
                MessageBox.Show(
                    Idioma.T("Ficheiros lidos no servidor:") + "\n\n" + string.Join("\n", linhas) + notaIts,
                    Idioma.T("Procurar ficheiros novos"),
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Information);
            }
            catch (Exception ex)
            {
                MessageBox.Show(
                    Idioma.T("Não foi possível procurar ficheiros novos:\n\n") + ex.Message,
                    Idioma.T("Erro"),
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);
            }
            finally
            {
                procuraEmCurso = false;
                procurarFicheirosToolStripMenuItem.Enabled = true;
                verificarItsMenu.Enabled = true;
                procurarFicheirosToolStripMenuItem.Text = Idioma.T("Procurar ficheiros novos");
            }
        }

        // "Verificar documentos com ITs novas": as ITs novas / atualizadas que a procura carregou ainda não foram
        // comparadas com os requisitos (isso pode demorar mais de uma hora, por isso não começa sozinho a meio do dia).
        // Este menu começa agora essa comparação, em todos os projetos; senão corre de noite no servidor.
        private ToolStripMenuItem verificarItsMenu;

        private void CriarMenuVerificarIts()
        {
            verificarItsMenu = new ToolStripMenuItem("Verificar documentos com ITs novas");
            verificarItsMenu.Click += verificarIts_Click;
            int posicao = projectsToolStripMenuItem.DropDownItems.IndexOf(procurarFicheirosToolStripMenuItem) + 1;
            projectsToolStripMenuItem.DropDownItems.Insert(posicao, verificarItsMenu);
        }

        private async void verificarIts_Click(object sender, EventArgs e)
        {
            if (!await ExigirAdmin())
                return;
            if (procuraEmCurso)
                return;
            procuraEmCurso = true;
            verificarItsMenu.Enabled = false;
            procurarFicheirosToolStripMenuItem.Enabled = false;
            try
            {
                var pendentes = new List<string>();
                string hora = "";
                using (var estado = JsonDocument.Parse(await httpClient.GetStringAsync(SERVER_URL + "/its")))
                {
                    JsonElement root = estado.RootElement;
                    hora = LerPropriedade(root, "recheck_at");
                    if (root.TryGetProperty("pending", out JsonElement lista) && lista.ValueKind == JsonValueKind.Array)
                        foreach (JsonElement p in lista.EnumerateArray())
                            pendentes.Add("• " + LerPropriedade(p, "code") + " (" +
                                          (LerPropriedade(p, "kind") == "updated" ? Idioma.T("atualizada") : Idioma.T("nova")) +
                                          ", " + LerPropriedade(p, "file") + ")");
                }
                if (pendentes.Count == 0)
                {
                    MessageBox.Show(
                        Idioma.T("Não há ITs novas ou atualizadas por verificar: os documentos já foram comparados com " +
                                 "todas as ITs do servidor."),
                        Idioma.T("Verificar documentos com ITs novas"),
                        MessageBoxButtons.OK,
                        MessageBoxIcon.Information);
                    return;
                }
                string pergunta =
                    Idioma.T("ITs por verificar:") + "\n" + string.Join("\n", pendentes) + "\n\n" +
                    Idioma.T("Os requisitos de todos os projetos são comparados de novo com estas ITs. Pode demorar de " +
                             "alguns minutos a mais de uma hora e usa a placa gráfica do servidor.") +
                    (string.IsNullOrEmpty(hora) ? "" : "\n" + Idioma.T("Se não começar agora, corre sozinha às ") + hora + ".") +
                    "\n\n" + Idioma.T("Começar agora?");
                if (MessageBox.Show(pergunta, Idioma.T("Verificar documentos com ITs novas"),
                        MessageBoxButtons.YesNo, MessageBoxIcon.Question) != DialogResult.Yes)
                    return;

                string jobId = await ComecarTrabalho(SERVER_URL + "/its/recheck");
                int requisitos = 0;
                using (JsonDocument fim = JsonDocument.Parse(await AcompanharTrabalho(jobId, verificarItsMenu)))
                    int.TryParse(LerPropriedade(fim.RootElement, "requirements"), out requisitos);
                await ObterDocumentosAtivos();
                ultimaAlteracaoServidor = null;
                MessageBox.Show(
                    Idioma.T("Verificação concluída: ") + requisitos + Idioma.T(" requisito(s) comparado(s) de novo com as ITs."),
                    Idioma.T("Verificar documentos com ITs novas"),
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Information);
            }
            catch (Exception ex)
            {
                MessageBox.Show(
                    Idioma.T("Não foi possível verificar os documentos:\n\n") + ex.Message,
                    Idioma.T("Erro"),
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);
            }
            finally
            {
                procuraEmCurso = false;
                verificarItsMenu.Enabled = true;
                procurarFicheirosToolStripMenuItem.Enabled = true;
                verificarItsMenu.Text = Idioma.T("Verificar documentos com ITs novas");
            }
        }

        // POST que começa um trabalho no servidor; devolve o id para o acompanhar (o de um trabalho que já esteja a
        // correr, se for o caso)
        private static async Task<string> ComecarTrabalho(string url)
        {
            using (var response = await httpClient.PostAsync(url, null))
            {
                string json = await response.Content.ReadAsStringAsync();
                if (!response.IsSuccessStatusCode)
                    throw new InvalidOperationException(json);
                using (var result = JsonDocument.Parse(json))
                {
                    string jobId = LerPropriedade(result.RootElement, "job_id");
                    if (string.IsNullOrEmpty(jobId))
                        throw new InvalidOperationException(Idioma.T("O servidor não iniciou a procura."));
                    return jobId;
                }
            }
        }

        // Acompanha um trabalho do servidor até acabar, com o progresso no texto do menu; devolve o JSON final
        private async Task<string> AcompanharTrabalho(string jobId, ToolStripMenuItem menu)
        {
            for (int tentativa = 0; tentativa < 4 * 3600 / 3; tentativa++)
            {
                using (var response = await httpClient.GetAsync(
                    SERVER_URL + "/jobs/" + Uri.EscapeDataString(jobId)))
                {
                    if (!response.IsSuccessStatusCode)
                        throw new InvalidOperationException(
                            Idioma.T("Não foi possível consultar o estado do processamento."));

                    string json = await response.Content.ReadAsStringAsync();
                    using (var result = JsonDocument.Parse(json))
                    {
                        JsonElement root = result.RootElement;
                        string status = LerPropriedade(root, "status");
                        if (status == "failed")
                            throw new InvalidOperationException(LerPropriedade(root, "error"));
                        if (status == "completed")
                            return json;

                        string atual = LerPropriedade(root, "current");
                        menu.Text = Idioma.T("A analisar") + " " +
                            (string.IsNullOrEmpty(atual) ? "" : atual + " ") +
                            "(" + LerPropriedade(root, "progress") + "%)";
                    }
                }
                await Task.Delay(3000);
            }
            throw new TimeoutException(Idioma.T("O processamento excedeu o tempo máximo."));
        }

        private static string TextoResultado(string resultado)
        {
            switch (resultado)
            {
                case "new": return Idioma.T("documento novo analisado");
                case "new version": return Idioma.T("nova versão analisada (substitui a anterior)");
                case "resumed": return Idioma.T("análise interrompida concluída");
                case "already analysed": return Idioma.T("já estava analisado (mesmo conteúdo)");
                case "failed": return Idioma.T("falhou");
                default: return resultado;
            }
        }

        // O servidor também procura sozinho, de tempos a tempos: a cada minuto a aplicação pergunta se algum
        // documento deste projeto foi analisado entretanto e, se sim, recarrega a matriz
        private async void timerProcura_Tick(object sender, EventArgs e)
        {
            if (procuraEmCurso || !Visible)
                return;
            try
            {
                using (var response = await httpClient.GetAsync(
                    SERVER_URL + "/projects/" + Uri.EscapeDataString(projetoNome) + "/scan"))
                {
                    if (!response.IsSuccessStatusCode)
                        return;
                    using (var result = JsonDocument.Parse(await response.Content.ReadAsStringAsync()))
                    {
                        string ultima = LerPropriedade(result.RootElement, "last_change");
                        bool mudou = ultimaAlteracaoServidor != null && ultima != ultimaAlteracaoServidor;
                        ultimaAlteracaoServidor = ultima;
                        if (mudou && !procuraEmCurso)
                            await ObterDocumentosAtivos();
                    }
                }
            }
            catch
            {
                // servidor em baixo: tenta no minuto seguinte
            }
        }

        // ---------------------------------------------------------------------------------------------------------
        // Caminhos dos ficheiros no servidor ao passar o rato (título do documento, ITs nas tabelas e no chat,
        // fontes do chat)
        // ---------------------------------------------------------------------------------------------------------
        private void LerCaminhos(JsonElement root, string propriedade)
        {
            if (!root.TryGetProperty(propriedade, out JsonElement mapa) || mapa.ValueKind != JsonValueKind.Object)
                return;
            foreach (JsonProperty item in mapa.EnumerateObject())
            {
                string caminho = item.Value.ValueKind == JsonValueKind.String ? item.Value.GetString() ?? "" : "";
                caminhosFicheiros[NormalizarCodigo(item.Name)] = caminho;
                if (!string.IsNullOrEmpty(caminho))
                    caminhosFicheiros[Path.GetFileName(caminho)] = caminho;
            }
        }

        private static string NormalizarCodigo(string texto)
        {
            return System.Text.RegularExpressions.Regex.Replace((texto ?? "").Trim(), @"\s+", " ");
        }

        private static string TextoCaminho(string caminho)
        {
            return string.IsNullOrEmpty(caminho)
                ? Idioma.T("Ficheiro não disponível no servidor")
                : Idioma.T("Ficheiro no servidor: ") + caminho;
        }

        // Uma linha por IT mencionada no texto: "WI 3196-11: C:\...\WI-3196-11.pdf"; "" se o texto não menciona
        // nenhuma IT conhecida
        private string CaminhosNoTexto(string texto)
        {
            if (string.IsNullOrEmpty(texto))
                return "";
            var linhas = new List<string>();
            var vistos = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (System.Text.RegularExpressions.Match m in CodigoIt.Matches(texto))
            {
                string codigo = NormalizarCodigo(m.Value);
                if (!vistos.Add(codigo) || !caminhosFicheiros.TryGetValue(codigo, out string caminho))
                    continue;
                linhas.Add(codigo + ": " + (string.IsNullOrEmpty(caminho)
                    ? Idioma.T("sem ficheiro no servidor (só o título está no índice de ITs)")
                    : caminho));
            }
            foreach (KeyValuePair<string, string> ficheiro in caminhosFicheiros)
                if (ficheiro.Key.EndsWith(".pdf", StringComparison.OrdinalIgnoreCase) &&
                    texto.IndexOf(ficheiro.Key, StringComparison.OrdinalIgnoreCase) >= 0 && vistos.Add(ficheiro.Key))
                    linhas.Add(ficheiro.Key + ": " + ficheiro.Value);
            return string.Join("\n", linhas);
        }

        // Dica de cada célula que menciona uma IT ou um ficheiro (o texto da célula, se for longo, e os caminhos)
        private void AplicarDicasFicheiros()
        {
            foreach (DataGridView grelha in new[] { dataGridView1, normasGrid, requisitosGrid, instrucoesGrid, conflitosGrid })
                foreach (DataGridViewRow linha in grelha.Rows)
                    foreach (DataGridViewCell celula in linha.Cells)
                    {
                        string texto = celula.Value as string;
                        string caminhos = CaminhosNoTexto(texto);
                        if (caminhos.Length == 0)
                            continue;
                        celula.ToolTipText = (texto.Length > 60
                            ? (texto.Length > 400 ? texto.Substring(0, 400) + "…" : texto) + "\n\n"
                            : "") + caminhos;
                    }
        }

        private async Task CarregarMatrizJson(int docId, int carga)
        {
            string url = SERVER_URL + "/files/" +
                         Uri.EscapeDataString(projetoNome) + "/matrix/" +
                         docId + "?format=json&" + Idioma.Query;

            using (var response = await httpClient.GetAsync(url))
            {
                if (!response.IsSuccessStatusCode || carga != cargaAtual)
                {
                    return;
                }

                string json = await response.Content.ReadAsStringAsync();
                if (carga != cargaAtual)
                    return; // resposta de um carregamento antigo: não substitui o mais recente
                using (var document = JsonDocument.Parse(json))
                {
                    JsonElement root = document.RootElement;
                    JsonElement matrix;
                    if (!root.TryGetProperty("matrix", out matrix))
                        return;

                    // Estados / gravidades / tipos vêm em inglês no JSON (são lidos pelo nome); em português
                    // mostram-se com as etiquetas que o servidor envia em "value_labels"
                    etiquetasValores.Clear();
                    if (root.TryGetProperty("value_labels", out JsonElement etiquetas) &&
                        etiquetas.ValueKind == JsonValueKind.Object)
                        foreach (JsonProperty etiqueta in etiquetas.EnumerateObject())
                            etiquetasValores[etiqueta.Name] = etiqueta.Value.GetString() ?? etiqueta.Name;

                    // caminhos no servidor dos ficheiros das ITs escritas na matriz, e do próprio documento
                    LerCaminhos(root, "file_paths");
                    string caminho = LerPropriedade(root, "document_path");
                    if (!string.IsNullOrEmpty(caminho))
                        caminhoDocumento = caminho;

                    PreencherMatriz(matrix);
                    PreencherRequisitos(matrix);
                    PreencherInstrucoes(matrix);
                    PreencherConflitos(matrix);
                    AplicarDicasFicheiros();
                }
            }
        }

        private void PreencherMatriz(JsonElement matrix)
        {
            dataGridView1.Rows.Clear();
            PreencherNormas(matrix);

            JsonElement rows;
            if (!matrix.TryGetProperty("Matrix", out rows) ||
                rows.ValueKind != JsonValueKind.Array)
                return;

            foreach (JsonElement row in rows.EnumerateArray())
            {
                if (row.ValueKind != JsonValueKind.Array)
                    continue;

                var values = row.EnumerateArray();
                var cells = new System.Collections.Generic.List<JsonElement>();
                cells.AddRange(values);
                if (cells.Count < 10)
                    continue;

                string conteudo = LerCelula(cells, 1);
                if (string.IsNullOrWhiteSpace(conteudo) ||
                    conteudo.Equals("Conteudo", StringComparison.OrdinalIgnoreCase) ||
                    conteudo.Equals("Conteúdo", StringComparison.OrdinalIgnoreCase) ||
                    conteudo.Equals("Secção", StringComparison.OrdinalIgnoreCase) ||
                    conteudo.Equals("Seção", StringComparison.OrdinalIgnoreCase) ||
                    conteudo.Equals("Section", StringComparison.OrdinalIgnoreCase))
                    continue;

                dataGridView1.Rows.Add(
                    conteudo,
                    LerCelula(cells, 2),
                    LerCelula(cells, 4),
                    LerCelula(cells, 6),
                    LerCelula(cells, 9));
            }
        }

        private void PreencherNormas(JsonElement matrix)
        {
            normasGrid.Rows.Clear();

            JsonElement rows;
            if (!matrix.TryGetProperty("Matrix", out rows) ||
                rows.ValueKind != JsonValueKind.Array)
                return;

            var normas = new HashSet<string>(StringComparer.OrdinalIgnoreCase);

            foreach (JsonElement row in rows.EnumerateArray())
            {
                if (row.ValueKind != JsonValueKind.Array)
                    continue;

                var values = row.EnumerateArray();
                var cells = new List<JsonElement>();
                cells.AddRange(values);

                AdicionarNormas(cells, 6, "PROC. WSD", normas);
                AdicionarNormas(cells, 9, "PROC. WPTGU", normas);
            }
        }

        private void AdicionarNormas(
            IList<JsonElement> cells,
            int columnIndex,
            string origem,
            HashSet<string> normas)
        {
            string valor = LerCelula(cells, columnIndex);
            if (string.IsNullOrWhiteSpace(valor))
                return;

            foreach (string linha in valor.Split(
                new[] { "\r\n", "\n", "\r" },
                StringSplitOptions.RemoveEmptyEntries))
            {
                string norma = linha.Trim().TrimStart('•', '-', ' ');
                if (string.IsNullOrWhiteSpace(norma))
                    continue;

                string chave = origem + "|" + norma;
                if (!normas.Add(chave))
                    continue;

                string codigo;
                string descricao;
                SepararCodigoDescricao(norma, out codigo, out descricao);
                normasGrid.Rows.Add(codigo, descricao + " (" + origem + ")");
            }
        }

        private static void SepararCodigoDescricao(
            string norma,
            out string codigo,
            out string descricao)
        {
            codigo = "";
            descricao = "";
            if (string.IsNullOrWhiteSpace(norma))
                return;

            string texto = norma.Trim();
            var correspondencia = System.Text.RegularExpressions.Regex.Match(
                texto,
                @"^(IT|WI|VA|PI|IC)\s+([\dA-Z.-]+(?:\s+A\d+)*)\s*(.*)$",
                System.Text.RegularExpressions.RegexOptions.IgnoreCase);
            if (correspondencia.Success)
            {
                codigo = (correspondencia.Groups[1].Value + " " +
                          correspondencia.Groups[2].Value).Trim();
                descricao = correspondencia.Groups[3].Value.Trim();
            }
            else
            {
                int separador = texto.IndexOf(' ');
                if (separador > 0)
                {
                    codigo = texto.Substring(0, separador).Trim();
                    descricao = texto.Substring(separador + 1).Trim();
                }
                else
                {
                    codigo = texto;
                }
            }
        }

        private static string ExtrairCodigoProcesso(string texto)
        {
            if (string.IsNullOrWhiteSpace(texto))
                return "";

            int separador = texto.IndexOf(' ');
            return separador > 0 ? texto.Substring(0, separador) : texto;
        }

        private void PreencherRequisitos(JsonElement matrix)
        {
            requisitosGrid.Rows.Clear();
            JsonElement rows;
            if (!matrix.TryGetProperty("Requirements", out rows) ||
                rows.ValueKind != JsonValueKind.Array)
                return;

            foreach (JsonElement row in rows.EnumerateArray())
            {
                if (row.ValueKind != JsonValueKind.Object)
                    continue;

                int rowIndex = requisitosGrid.Rows.Add(
                    LerPropriedade(row, "ID"),
                    LerPropriedade(row, "Requirement"));
                string requirementId = LerPropriedade(row, "ID");
                requisitosGrid.Rows[rowIndex].Tag = requirementId;
            }
        }

        private void PreencherConflitos(JsonElement matrix)
        {
            conflitosGrid.Rows.Clear();
            JsonElement requirements;
            if (!matrix.TryGetProperty("Requirements", out requirements) ||
                requirements.ValueKind != JsonValueKind.Array)
                return;

            foreach (JsonElement requirement in requirements.EnumerateArray())
            {
                if (requirement.ValueKind != JsonValueKind.Object)
                    continue;

                // Só o que pede atenção: conflitos, lacunas e ITs mais exigentes que o cliente
                string estado = LerPropriedade(requirement, "Status");
                if (estado != "Conflict" && estado != "Partial – review IT" && estado != "IT stricter than required")
                    continue;
                string its = LerPropriedade(requirement, "IT assessed");

                int linhaConflito = conflitosGrid.Rows.Add(
                    LerPropriedade(requirement, "Section"),
                    LerPropriedade(requirement, "Page"),
                    LerPropriedade(requirement, "ID"),
                    LerPropriedade(requirement, "Requirement"),
                    its,
                    TraduzirTipoConflito(estado),
                    LerPropriedade(requirement, "Recommended action"),
                    "");
                // Mantém o valor original para registrar a resolução sem a tradução da interface.
                conflitosGrid.Rows[linhaConflito].Cells[5].Tag = estado;
                conflitosGrid.Rows[linhaConflito].Tag = linhaConflito; // ordem do documento (por secção)
                // Mesmas cores da matriz Excel: conflito vermelho, lacuna amarelo, IT mais exigente verde
                conflitosGrid.Rows[linhaConflito].DefaultCellStyle.BackColor =
                    estado == "Conflict" ? Color.FromArgb(0xF8, 0xCB, 0xAD)
                    : estado == "Partial – review IT" ? Color.FromArgb(0xFF, 0xE6, 0x99)
                    : Color.FromArgb(0xE2, 0xEF, 0xDA);
            }
            OrdenarConflitos();
        }

        // Separador Conflitos: abre ordenado por tipo (conflitos, lacunas, ITs mais exigentes, cada grupo pela ordem
        // do documento). Clicar nos cabeçalhos ordena como habitual, mas "Secção" segue a ordem do documento (e não
        // a alfabética, que poria "10." antes de "2.") e o tipo segue a gravidade.
        private void CriarOrdenacaoConflitos()
        {
            conflitosGrid.SortCompare += (s, e) =>
            {
                if (e.Column.Index != 0 && e.Column.Index != 5)
                    return;
                var a = conflitosGrid.Rows[e.RowIndex1];
                var b = conflitosGrid.Rows[e.RowIndex2];
                e.SortResult = e.Column.Index == 5
                    ? RankConflito(a.Cells[5].Tag as string).CompareTo(RankConflito(b.Cells[5].Tag as string))
                    : 0;
                if (e.SortResult == 0)
                    e.SortResult = ((int)a.Tag).CompareTo((int)b.Tag);
                e.Handled = true;
            };
        }

        private static int RankConflito(string estado)
        {
            return estado == "Conflict" ? 0 : estado == "Partial – review IT" ? 1 : 2;
        }

        private void OrdenarConflitos()
        {
            if (conflitosGrid.Rows.Count > 0)
                conflitosGrid.Sort(conflitosGrid.Columns[5], System.ComponentModel.ListSortDirection.Ascending);
        }

        private string TraduzirTipoConflito(string estado)
        {
            switch (estado)
            {
                case "Compliant":
                    return Idioma.T("Conforme");
                case "Partial – review IT":
                    return Idioma.T("Lacuna");
                case "Conflict":
                    return Idioma.T("Conflito");
                case "IT stricter than required":
                    return Idioma.T("IT mais exigente");
                case "No related IT":
                    return Idioma.T("Não relacionado");
                default:
                    return Idioma.Valor(estado, etiquetasValores);
            }
        }

        private void chatbotToolStripMenuItem_Click(object sender, EventArgs e)
        {
            Matriz.SelectedTab = CentralServidor;
            chatEntrada.Focus();
        }

        private void PreencherInstrucoes(JsonElement matrix)
        {
            instrucoesGrid.Rows.Clear();
            JsonElement rows;
            if (!matrix.TryGetProperty("Requirements", out rows) ||
                rows.ValueKind != JsonValueKind.Array)
                return;

            foreach (JsonElement row in rows.EnumerateArray())
            {
                if (row.ValueKind != JsonValueKind.Object)
                    continue;

                string itsAvaliadas = LerPropriedade(row, "IT assessed");
                if (string.IsNullOrWhiteSpace(itsAvaliadas))
                    continue;

                instrucoesGrid.Rows.Add(
                    LerPropriedade(row, "ID"),
                    itsAvaliadas);
            }
        }

        private static string LerCelula(
            System.Collections.Generic.IList<JsonElement> cells,
            int index)
        {
            if (index >= cells.Count)
                return "";
            JsonElement value = cells[index];
            return value.ValueKind == JsonValueKind.String
                ? value.GetString() ?? ""
                : value.ToString();
        }

        private static string LerPropriedade(JsonElement row, string property)
        {
            JsonElement value;
            return row.TryGetProperty(property, out value)
                ? (value.ValueKind == JsonValueKind.String
                    ? value.GetString() ?? ""
                    : value.ToString())
                : "";
        }

        // O projeto abre dentro da janela inicial (FormInicio.MostrarProjeto): a barra de cima deste ecrã atua sobre
        // essa janela. Aberto sozinho (TopLevel) continua a funcionar como antes.
        private Form Janela => TopLevel ? this : (TopLevelControl as Form ?? this);

        // "Abrir outro projeto" quando o projeto está dentro da janela inicial
        public event EventHandler VoltarAoInicio;

        private void button1_Click(object sender, EventArgs e) { Janela.Close(); }
        private void button2_Click(object sender, EventArgs e) { Janela.WindowState = FormWindowState.Minimized; }
        private void button3_Click(object sender, EventArgs e)
        {
            var inicio = Janela as FormInicio;
            if (inicio != null)
            {
                inicio.AlternarMaximizar();
                return;
            }
            if (WindowState == FormWindowState.Maximized)
            {
                WindowState = FormWindowState.Normal;
                return;
            }

            MaximizedBounds = Screen.FromControl(this).WorkingArea;
            WindowState = FormWindowState.Maximized;
        }

        private void TitleBar_MouseDown(object sender, MouseEventArgs e)
        {
            if (e.Button != MouseButtons.Left) return;
            ReleaseCapture();
            SendMessage(Janela.Handle, WmNclButtonDown, HtCaption, 0);
        }

        private void menuStrip1_ItemClicked(object sender, ToolStripItemClickedEventArgs e) { }
        private void dataGridView1_CellContentClick(object sender, DataGridViewCellEventArgs e) { }
        private void label1_Click(object sender, EventArgs e) { }
        private void sairToolStripMenuItem_Click(object sender, EventArgs e) { Janela.Close(); }
        private void abrirOutroProjetoToolStripMenuItem_Click(object sender, EventArgs e)
        {
            if (VoltarAoInicio != null)
            {
                VoltarAoInicio(this, EventArgs.Empty);
                return;
            }
            foreach (Form openForm in Application.OpenForms)
            {
                if (openForm is FormInicio)
                {
                    openForm.Show();
                    openForm.WindowState = FormWindowState.Normal;
                    Hide();
                    return;
                }
            }

            var formInicio = new FormInicio();
            formInicio.Show();
            Hide();
        }
        // "Solicitar atualização": pergunta já ao servidor o que a verificação de cada minuto (timerProcura_Tick) pergunta
        // sozinha: se está a analisar ficheiros agora e quando mudou pela última vez algum documento deste projeto
        // (procura periódica, "Procurar ficheiros novos" ou verificação das ITs); recarrega os documentos e a matriz.
        private async void pedirCookiesToolStripMenuItem_Click(object sender, EventArgs e)
        {
            pedirCookiesToolStripMenuItem.Enabled = false;
            try
            {
                bool aCorrer;
                string ultima;
                int minutos;
                using (var response = await httpClient.GetAsync(
                    SERVER_URL + "/projects/" + Uri.EscapeDataString(projetoNome) + "/scan"))
                {
                    string json = await response.Content.ReadAsStringAsync();
                    if (!response.IsSuccessStatusCode)
                        throw new InvalidOperationException(json);
                    using (var result = JsonDocument.Parse(json))
                    {
                        JsonElement root = result.RootElement;
                        aCorrer = root.TryGetProperty("running", out JsonElement r) &&
                                  r.ValueKind == JsonValueKind.True;
                        ultima = root.TryGetProperty("last_change", out JsonElement u) &&
                                 u.ValueKind == JsonValueKind.String ? u.GetString() : null;
                        double.TryParse(LerPropriedade(root, "scan_minutes"),
                            System.Globalization.NumberStyles.Float,
                            System.Globalization.CultureInfo.InvariantCulture, out double m);
                        minutos = (int)Math.Round(m);
                    }
                }

                bool mudou = ultima != null && ultima != ultimaAlteracaoServidor;
                ultimaAlteracaoServidor = ultima;
                if (!procuraEmCurso)
                    await ObterDocumentosAtivos();

                string quando = string.IsNullOrEmpty(ultima)
                    ? Idioma.T("nenhuma alteração registada")
                    : (DateTime.TryParse(ultima, out DateTime data) ? data.ToString("dd/MM/yyyy HH:mm") : ultima);
                string texto =
                    (aCorrer
                        ? Idioma.T("O servidor está a analisar ficheiros agora. A matriz recarrega sozinha quando a " +
                                   "análise terminar.")
                        : Idioma.T("O servidor não está a analisar ficheiros neste momento.")) +
                    "\n\n" + Idioma.T("Última alteração aos documentos deste projeto: ") + quando +
                    (mudou ? "\n" + Idioma.T("Houve alterações desde a última verificação: a matriz foi recarregada.") : "") +
                    (minutos > 0
                        ? "\n\n" + Idioma.T("O servidor procura ficheiros novos sozinho a cada ") + minutos +
                          Idioma.T(" minutos.")
                        : "");
                MessageBox.Show(texto, Idioma.T("Solicitar atualização"),
                    MessageBoxButtons.OK, MessageBoxIcon.Information);
            }
            catch (Exception ex)
            {
                MessageBox.Show(
                    Idioma.T("Não foi possível obter o estado do servidor:\n\n") + ex.Message,
                    Idioma.T("Erro de comunicação"),
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);
            }
            finally
            {
                pedirCookiesToolStripMenuItem.Enabled = true;
            }
        }



        private void TitleBar_Paint(object sender, PaintEventArgs e)
        {

        }

        private void chatEnviar_Click(object sender, EventArgs e)
        {
            _ = EnviarChatAsync();
        }

        private async Task EnviarChatAsync()
        {
            string message = chatEntrada.Text.Trim();
            if (string.IsNullOrWhiteSpace(message))
                return;

            AdicionarMensagem(true, message);
            chatHistory.Add(new Dictionary<string, string>
            {
                { "role", "user" },
                { "content", message }
            });
            chatEntrada.Clear();
            chatEnviar.Enabled = false;

            // A pergunta aparece logo (com um aviso enquanto o servidor responde): antes só se fazia scroll no fim,
            // por isso a pergunta ficava fora do ecrã até chegar a resposta
            // "A escrever." com as reticências a mudar (. .. ...) para se ver que está a funcionar
            AdicionarMensagem(false, AvisoFases[0]);
            int corpoAviso = chatHistorico.TextLength - AvisoFases[0].Length;
            chatHistorico.Refresh();
            var pararAviso = new System.Threading.CancellationTokenSource();
            Task animacao = AnimarAviso(corpoAviso, pararAviso.Token);

            try
            {
                var payload = JsonSerializer.Serialize(new
                {
                    message = message,
                    history = chatHistory,
                    lang = Idioma.Atual
                });
                using (var content = new StringContent(
                    payload,
                    System.Text.Encoding.UTF8,
                    "application/json"))
                using (var response = await httpClient.PostAsync(
                    SERVER_URL + "/projects/" +
                    Uri.EscapeDataString(projetoNome) +
                    "/chat",
                    content))
                {
                    string json = await response.Content.ReadAsStringAsync();
                    if (!response.IsSuccessStatusCode)
                        throw new InvalidOperationException(json);

                    using (var result = JsonDocument.Parse(json))
                    {
                        string answer = result.RootElement.TryGetProperty("answer", out JsonElement answerElement)
                            ? answerElement.GetString() ?? ""
                            : "";
                        pararAviso.Cancel();
                        await animacao;
                        // A resposta é escrita no lugar do texto do aviso (o cabeçalho "ComplyAI • hora" fica). Não se
                        // apaga a mensagem do aviso: apagar a quebra de linha antes dela punha o último parágrafo da
                        // pergunta com o alinhamento do aviso (à esquerda).
                        SubstituirFim(corpoAviso, "");
                        await EscreverResposta(answer);
                        // caminhos das ITs citadas na resposta (rato) e as fontes, fechadas, debaixo da resposta
                        LerCaminhos(result.RootElement, "file_paths");
                        AdicionarFontes(result.RootElement);
                        chatHistory.Add(new Dictionary<string, string>
                        {
                            { "role", "assistant" },
                            { "content", answer }
                        });
                    }
                }
            }
            catch (Exception ex)
            {
                pararAviso.Cancel();
                await animacao;
                SubstituirFim(corpoAviso, Idioma.T("Não foi possível responder: ") + ex.Message);
            }
            finally
            {
                chatEnviar.Enabled = true;
                chatHistorico.SelectionStart = chatHistorico.Text.Length;
                chatHistorico.ScrollToCaret();
            }
        }

        // Escreve uma mensagem no histórico do chat: cabeçalho a negrito (autor • hora), mensagens do utilizador à
        // direita e do ComplyAI à esquerda. Devolve onde a mensagem começa.
        // O histórico é só de leitura para o utilizador; o código tira essa proteção enquanto escreve (com ReadOnly
        // ligado o RichTextBox ignora alterações ao texto selecionado, por isso o aviso não saía).
        private int AdicionarMensagem(bool utilizador, string texto)
        {
            string cabecalho = (utilizador ? Idioma.T("Você") : "ComplyAI") + "  •  " + DateTime.Now.ToString("HH:mm");
            bool soLeitura = chatHistorico.ReadOnly;
            chatHistorico.ReadOnly = false;
            int inicio = chatHistorico.TextLength;
            string separador = inicio > 0 ? "\n\n" : "";
            chatHistorico.Select(inicio, 0);
            chatHistorico.SelectedText = separador + cabecalho + "\n" + (texto ?? "").Replace("\r\n", "\n");
            // alinhamento e letra só nos parágrafos da nova mensagem (depois do separador)
            int corpo = inicio + separador.Length;
            chatHistorico.Select(corpo, chatHistorico.TextLength - corpo);
            chatHistorico.SelectionAlignment = utilizador ? HorizontalAlignment.Right : HorizontalAlignment.Left;
            chatHistorico.SelectionFont = new Font(chatHistorico.Font, FontStyle.Regular);
            chatHistorico.Select(corpo, cabecalho.Length);
            chatHistorico.SelectionFont = new Font(chatHistorico.Font, FontStyle.Bold);
            chatHistorico.Select(chatHistorico.TextLength, 0);
            chatHistorico.ReadOnly = soLeitura;
            chatHistorico.ScrollToCaret();
            return inicio;
        }

        private static string[] AvisoFases
        {
            get { return new[] { Idioma.T("A escrever."), Idioma.T("A escrever.."), Idioma.T("A escrever...") }; }
        }

        // Muda as reticências do aviso a cada 400 ms até a resposta chegar (o aviso é sempre o fim do texto)
        private async Task AnimarAviso(int corpo, System.Threading.CancellationToken parar)
        {
            int fase = 0;
            try
            {
                while (!parar.IsCancellationRequested)
                {
                    await Task.Delay(400, parar);
                    fase = (fase + 1) % AvisoFases.Length;
                    SubstituirFim(corpo, AvisoFases[fase]);
                }
            }
            catch (TaskCanceledException) { }
        }

        // Escreve a resposta no fim do histórico letra a letra, depressa: ~120 passos de 15 ms (cerca de 2 s), seja
        // qual for o tamanho
        private async Task EscreverResposta(string texto)
        {
            texto = (texto ?? "").Replace("\r\n", "\n");
            int passo = Math.Max(2, texto.Length / 120);
            for (int i = 0; i < texto.Length; i += passo)
            {
                SubstituirFim(chatHistorico.TextLength, texto.Substring(i, Math.Min(passo, texto.Length - i)));
                await Task.Delay(15);
            }
        }

        // Linha "▸ Fontes (n)" debaixo da resposta; um clique abre / fecha a lista (requisitos, alertas, ITs e páginas
        // e documentos que a resposta cita; o servidor monta-a, não o modelo). Com o rato
        // sobre uma fonte aparece o caminho do ficheiro no servidor.
        private void AdicionarFontes(JsonElement root)
        {
            if (!root.TryGetProperty("sources", out JsonElement lista) || lista.ValueKind != JsonValueKind.Array)
                return;
            var bloco = new BlocoFontes();
            foreach (JsonElement fonte in lista.EnumerateArray())
            {
                if (fonte.ValueKind != JsonValueKind.Object)
                    continue;
                string texto = LerPropriedade(fonte, "label");
                if (string.IsNullOrWhiteSpace(texto))
                    continue;
                string caminho = LerPropriedade(fonte, "path");
                bloco.Itens.Add(new KeyValuePair<string, string>(texto, caminho));
                if (!string.IsNullOrEmpty(caminho))
                    caminhosFicheiros[Path.GetFileName(caminho)] = caminho;
            }
            if (bloco.Itens.Count == 0)
                return;

            string cabecalho = "▸ " + Idioma.T("Fontes") + " (" + bloco.Itens.Count + ")";
            bool soLeitura = chatHistorico.ReadOnly;
            chatHistorico.ReadOnly = false;
            chatHistorico.Select(chatHistorico.TextLength, 0);
            chatHistorico.SelectedText = "\n";
            bloco.Inicio = chatHistorico.TextLength;
            bloco.Comprimento = cabecalho.Length;
            chatHistorico.SelectedText = cabecalho;
            chatHistorico.Select(bloco.Inicio, cabecalho.Length);
            chatHistorico.SelectionColor = Color.FromArgb(0, 84, 166);
            chatHistorico.SelectionFont = new Font(chatHistorico.Font, FontStyle.Bold);
            chatHistorico.Select(chatHistorico.TextLength, 0);
            chatHistorico.SelectionColor = chatHistorico.ForeColor;
            chatHistorico.ReadOnly = soLeitura;
            chatHistorico.ScrollToCaret();
            blocosFontes.Add(bloco);
        }

        private BlocoFontes BlocoEm(int indice)
        {
            foreach (BlocoFontes bloco in blocosFontes)
                if (indice >= bloco.Inicio && indice < bloco.Inicio + bloco.Comprimento)
                    return bloco;
            return null;
        }

        // Caminho da fonte na posição `indice` de uma lista aberta (null = não é uma fonte)
        private string FonteEm(int indice)
        {
            foreach (BlocoFontes bloco in blocosFontes)
            {
                if (!bloco.Aberto)
                    continue;
                int pos = bloco.Inicio + bloco.Comprimento;
                if (indice < pos || indice >= pos + bloco.ComprimentoLista)
                    continue;
                foreach (KeyValuePair<string, string> item in bloco.Itens)
                {
                    int tamanho = LinhaFonte(item.Key).Length;
                    if (indice < pos + tamanho)
                        return item.Value ?? "";
                    pos += tamanho;
                }
            }
            return null;
        }

        private static string LinhaFonte(string texto)
        {
            return "\n      • " + texto;
        }

        private void AlternarFontes(BlocoFontes bloco)
        {
            bool soLeitura = chatHistorico.ReadOnly;
            chatHistorico.ReadOnly = false;
            int fimCabecalho = bloco.Inicio + bloco.Comprimento;
            int diferenca;
            if (bloco.Aberto)
            {
                chatHistorico.Select(fimCabecalho, bloco.ComprimentoLista);
                chatHistorico.SelectedText = "";
                diferenca = -bloco.ComprimentoLista;
                bloco.ComprimentoLista = 0;
            }
            else
            {
                var texto = new System.Text.StringBuilder();
                foreach (KeyValuePair<string, string> item in bloco.Itens)
                    texto.Append(LinhaFonte(item.Key));
                chatHistorico.Select(fimCabecalho, 0);
                chatHistorico.SelectedText = texto.ToString();
                chatHistorico.Select(fimCabecalho, texto.Length);
                chatHistorico.SelectionColor = Color.FromArgb(80, 80, 80);
                chatHistorico.SelectionFont = new Font(chatHistorico.Font, FontStyle.Regular);
                bloco.ComprimentoLista = texto.Length;
                diferenca = texto.Length;
            }
            bloco.Aberto = !bloco.Aberto;
            // seta: ▸ fechado, ▾ aberto
            chatHistorico.Select(bloco.Inicio, 1);
            chatHistorico.SelectedText = bloco.Aberto ? "▾" : "▸";
            chatHistorico.Select(bloco.Inicio, 1);
            chatHistorico.SelectionColor = Color.FromArgb(0, 84, 166);
            chatHistorico.SelectionFont = new Font(chatHistorico.Font, FontStyle.Bold);
            // os blocos de respostas seguintes mudaram de posição
            foreach (BlocoFontes outro in blocosFontes)
                if (outro.Inicio > bloco.Inicio)
                    outro.Inicio += diferenca;
            chatHistorico.Select(fimCabecalho, 0);
            chatHistorico.ReadOnly = soLeitura;
        }

        private void chatHistorico_MouseUp(object sender, MouseEventArgs e)
        {
            // enquanto se espera por uma resposta o fim do texto está a ser escrito: abrir uma lista mudava-o de sítio
            if (e.Button != MouseButtons.Left || !chatEnviar.Enabled || chatHistorico.SelectionLength > 0)
                return;
            BlocoFontes bloco = BlocoEm(chatHistorico.GetCharIndexFromPosition(e.Location));
            if (bloco != null)
                AlternarFontes(bloco);
        }

        private void chatHistorico_MouseMove(object sender, MouseEventArgs e)
        {
            int indice = chatHistorico.GetCharIndexFromPosition(e.Location);
            // o índice é o do carácter mais próximo: longe dele (à direita de uma linha curta) não há dica
            Point ponto = chatHistorico.GetPositionFromCharIndex(indice);
            bool sobreTexto = e.Y >= ponto.Y - 2 && e.Y < ponto.Y + chatHistorico.Font.Height + 4 &&
                              Math.Abs(e.X - ponto.X) < 30;

            BlocoFontes bloco = sobreTexto ? BlocoEm(indice) : null;
            chatHistorico.Cursor = bloco != null ? Cursors.Hand : Cursors.IBeam;

            string dica = "";
            if (sobreTexto && bloco == null)
            {
                string fonte = FonteEm(indice);
                dica = fonte != null ? TextoCaminho(fonte) : CaminhoNaPosicao(indice);
            }
            if (dica == dicaChatAtual)
                return;
            dicaChatAtual = dica;
            if (dica.Length == 0)
                dicaChat.Hide(chatHistorico);
            else
                dicaChat.Show(dica, chatHistorico, e.X + 14, e.Y + 20, 30000);
        }

        // IT ou nome de ficheiro escrito na posição `indice` do chat -> caminho no servidor ("" = nada a mostrar)
        private string CaminhoNaPosicao(int indice)
        {
            // o parágrafo à volta da posição (as "linhas" do RichTextBox são as do ecrã, com quebra automática)
            string tudo = chatHistorico.Text;
            if (indice < 0 || indice >= tudo.Length)
                return "";
            int inicio = indice > 0 ? tudo.LastIndexOf('\n', indice - 1) + 1 : 0;
            int fim = tudo.IndexOf('\n', indice);
            string texto = tudo.Substring(inicio, (fim < 0 ? tudo.Length : fim) - inicio);
            int coluna = indice - inicio;
            foreach (System.Text.RegularExpressions.Match m in CodigoIt.Matches(texto))
                if (coluna >= m.Index && coluna < m.Index + m.Length &&
                    caminhosFicheiros.TryGetValue(NormalizarCodigo(m.Value), out string caminho))
                    return NormalizarCodigo(m.Value) + ": " + (string.IsNullOrEmpty(caminho)
                        ? Idioma.T("sem ficheiro no servidor (só o título está no índice de ITs)")
                        : caminho);
            foreach (KeyValuePair<string, string> ficheiro in caminhosFicheiros)
            {
                if (!ficheiro.Key.EndsWith(".pdf", StringComparison.OrdinalIgnoreCase))
                    continue;
                int pos = texto.IndexOf(ficheiro.Key, StringComparison.OrdinalIgnoreCase);
                if (pos >= 0 && coluna >= pos && coluna < pos + ficheiro.Key.Length)
                    return TextoCaminho(ficheiro.Value);
            }
            return "";
        }

        // Troca o texto desde `desde` até ao fim (desde = fim: acrescenta), com letra normal
        private void SubstituirFim(int desde, string texto)
        {
            if (desde < 0 || desde > chatHistorico.TextLength)
                return;
            bool soLeitura = chatHistorico.ReadOnly;
            chatHistorico.ReadOnly = false;
            chatHistorico.Select(desde, chatHistorico.TextLength - desde);
            chatHistorico.SelectionFont = new Font(chatHistorico.Font, FontStyle.Regular);
            chatHistorico.SelectedText = texto;
            chatHistorico.ReadOnly = soLeitura;
            chatHistorico.ScrollToCaret();
        }


        private async void descarregarMatrizToolStripMenuItem_Click(object sender, EventArgs e)
        {
            if (!activeDocumentId.HasValue)
            {
                MessageBox.Show(
                    Idioma.T("Não existe um documento ativo para exportar."),
                    Idioma.T("Matriz"),
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Information);
                return;
            }

            using (var dialog = new SaveFileDialog())
            {
                dialog.Title = Idioma.T("Guardar matriz");
                dialog.Filter = "Excel (*.xlsx)|*.xlsx";
                dialog.FileName = "Matriz_" + projetoNome + "_" +
                                  activeDocumentId.Value + (Idioma.Ingles ? "" : "_PT") + ".xlsx";
                if (dialog.ShowDialog(this) != DialogResult.OK)
                    return;

                try
                {
                    Cursor = Cursors.WaitCursor;
                    using (var response = await httpClient.GetAsync(
                        SERVER_URL + "/files/" +
                        Uri.EscapeDataString(projetoNome) + "/matrix/" +
                        activeDocumentId.Value + "?" + Idioma.Query))
                    {
                        response.EnsureSuccessStatusCode();
                        using (var stream = await response.Content.ReadAsStreamAsync())
                        using (var fileStream = File.Create(dialog.FileName))
                            await stream.CopyToAsync(fileStream);
                    }

                    MessageBox.Show(
                        Idioma.T("Matriz guardada com sucesso."),
                        Idioma.T("Exportação"),
                        MessageBoxButtons.OK,
                        MessageBoxIcon.Information);
                }
                catch (Exception ex)
                {
                    MessageBox.Show(
                        Idioma.T("Não foi possível descarregar a matriz:\n\n") + ex.Message,
                        Idioma.T("Erro"),
                        MessageBoxButtons.OK,
                        MessageBoxIcon.Error);
                }
                finally
                {
                    Cursor = Cursors.Default;
                }
            }
        }


        private async void dataGridView1_CellEndEdit(object sender, DataGridViewCellEventArgs e)
        {
            if (!Sessao.Admin)        // editar exige administrador (a grelha também está bloqueada)
                return;
            if (!activeDocumentId.HasValue ||
                e.RowIndex < 0 ||
                dataGridView1.Rows[e.RowIndex].Cells.Count < 5)
                return;

            DataGridViewRow row = dataGridView1.Rows[e.RowIndex];
            string section = row.Cells[0].Value as string;
            if (string.IsNullOrWhiteSpace(section))
                return;

            var payload = JsonSerializer.Serialize(new
            {
                section = section,
                process = row.Cells[2].Value as string,
                wsd = row.Cells[3].Value as string,
                wptgu = row.Cells[4].Value as string,
                updated_by = Environment.UserName
            });

            try
            {
                using (var content = new StringContent(
                    payload,
                    System.Text.Encoding.UTF8,
                    "application/json"))
                using (var request = new HttpRequestMessage(
                    new HttpMethod("PATCH"),
                    SERVER_URL + "/projects/" +
                    Uri.EscapeDataString(projetoNome) +
                    "/documents/" + activeDocumentId.Value + "/matrix")
                {
                    Content = content
                })
                using (var response = await httpClient.SendAsync(request))
                {
                    if (!response.IsSuccessStatusCode)
                        throw new InvalidOperationException(
                            await response.Content.ReadAsStringAsync());
                }
            }
            catch (Exception ex)
            {
                MessageBox.Show(
                    Idioma.T("Não foi possível guardar a alteração:\n\n") + ex.Message,
                    Idioma.T("Erro"),
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);
            }
        }

        private async void requisitosGrid_CellDoubleClick(
            object sender,
            DataGridViewCellEventArgs e)
        {
            if (!Sessao.Admin)
                return;
            if (e.RowIndex < 0 ||
                requisitosGrid.Rows[e.RowIndex].Tag == null ||
                !activeDocumentId.HasValue)
                return;

            using (var dialog = new Form())
            {
                dialog.Text = Idioma.T("Confirmar requisito");
                dialog.FormBorderStyle = FormBorderStyle.FixedDialog;
                dialog.StartPosition = FormStartPosition.CenterParent;
                dialog.Width = 380;
                dialog.Height = 180;

                var approve = new Button
                {
                    Text = Idioma.T("Aprovar"),
                    DialogResult = DialogResult.Yes,
                    Location = new Point(30, 70),
                    Size = new Size(90, 30)
                };
                var reject = new Button
                {
                    Text = Idioma.T("Rejeitar"),
                    DialogResult = DialogResult.No,
                    Location = new Point(145, 70),
                    Size = new Size(90, 30)
                };
                var pending = new Button
                {
                    Text = Idioma.T("Pendente"),
                    DialogResult = DialogResult.Retry,
                    Location = new Point(260, 70),
                    Size = new Size(90, 30)
                };

                dialog.Controls.Add(approve);
                dialog.Controls.Add(reject);
                dialog.Controls.Add(pending);

                DialogResult choice = dialog.ShowDialog(this);
                string status =
                    choice == DialogResult.Yes ? "approved" :
                    choice == DialogResult.No ? "rejected" :
                    choice == DialogResult.Retry ? "pending" : "";
                if (string.IsNullOrEmpty(status))
                    return;

                int requirementId;
                if (!int.TryParse(
                    requisitosGrid.Rows[e.RowIndex].Tag.ToString(),
                    out requirementId))
                    return;

                var payload = JsonSerializer.Serialize(new
                {
                    status = status,
                    reviewed_by = Environment.UserName
                });
                using (var content = new StringContent(
                    payload,
                    System.Text.Encoding.UTF8,
                    "application/json"))
                using (var request = new HttpRequestMessage(
                    new HttpMethod("PATCH"),
                    SERVER_URL + "/projects/" +
                    Uri.EscapeDataString(projetoNome) +
                    "/documents/" + activeDocumentId.Value +
                    "/requirements/" + requirementId)
                {
                    Content = content
                })
                using (var response = await httpClient.SendAsync(request))
                {
                    if (!response.IsSuccessStatusCode)
                        throw new InvalidOperationException(
                            await response.Content.ReadAsStringAsync());
                }

            }
        }

        private void chatEntrada_TextChanged(object sender, EventArgs e)
        {

        }

        private void chatEntrada_KeyDown(object sender, KeyEventArgs e)
        {
            if (e.KeyCode == Keys.Enter)
            {
                e.SuppressKeyPress = true;
                if (chatEnviar.Enabled)
                    chatEnviar.PerformClick();
            }
        }

        private async void enviarResolucaoConflitos_Click(
            object sender,
            EventArgs e)
        {
            if (!await ExigirAdmin())
                return;
            if (!activeDocumentId.HasValue)
            {
                MessageBox.Show(
                    Idioma.T("Não existe um documento ativo."),
                    Idioma.T("Resolução de conflitos"),
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Information);
                return;
            }

            conflitosGrid.EndEdit();
            var resolutions = new List<object>();
            foreach (DataGridViewRow row in conflitosGrid.Rows)
            {
                string resolution = row.Cells[7].Value as string ?? "";
                if (string.IsNullOrWhiteSpace(resolution))
                    continue;

                resolutions.Add(new
                {
                    section = row.Cells[0].Value as string,
                    page = row.Cells[1].Value as string,
                    requirement_id = row.Cells[2].Value as string,
                    requirements = row.Cells[3].Value as string,
                    it_assessed = row.Cells[4].Value as string,
                    status = row.Cells[5].Tag as string ?? row.Cells[5].Value as string,
                    resolution = resolution
                });
            }

            if (resolutions.Count == 0)
            {
                MessageBox.Show(
                    Idioma.T("Escreva pelo menos uma resolução na coluna Alterações."),
                    Idioma.T("Resolução de conflitos"),
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Information);
                return;
            }

            var payload = JsonSerializer.Serialize(new
            {
                updated_by = Environment.UserName,
                resolutions = resolutions
            });

            try
            {
                enviarResolucaoConflitos.Enabled = false;
                using (var content = new StringContent(
                    payload,
                    System.Text.Encoding.UTF8,
                    "application/json"))
                using (var request = new HttpRequestMessage(
                    new HttpMethod("PATCH"),
                    SERVER_URL + "/projects/" +
                    Uri.EscapeDataString(projetoNome) +
                    "/documents/" + activeDocumentId.Value +
                    "/conflict-resolutions")
                {
                    Content = content
                })
                using (var response = await httpClient.SendAsync(request))
                {
                    if (!response.IsSuccessStatusCode)
                        throw new InvalidOperationException(
                            await response.Content.ReadAsStringAsync());

                    using (JsonDocument result = JsonDocument.Parse(
                        await response.Content.ReadAsStringAsync()))
                    {
                        int saved = result.RootElement.GetProperty("resolutions_saved").GetInt32();
                        if (saved != resolutions.Count)
                            throw new InvalidOperationException(
                                String.Format(
                                    Idioma.T("O servidor salvou {0} de {1} resoluções."),
                                    saved,
                                    resolutions.Count));

                        MessageBox.Show(
                            saved + Idioma.T(" resolução(ões) enviada(s) ao servidor."),
                            Idioma.T("Resolução de conflitos"),
                            MessageBoxButtons.OK,
                            MessageBoxIcon.Information);
                    }
                }
            }
            catch (Exception ex)
            {
                MessageBox.Show(
                    Idioma.T("Não foi possível enviar as resoluções:\n\n") + ex.Message,
                    Idioma.T("Erro"),
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);
            }
            finally
            {
                enviarResolucaoConflitos.Enabled = true;
            }
        }

        private void requisitosGrid_CellEndEdit(
            object sender,
            DataGridViewCellEventArgs e)
        {
            if (!Sessao.Admin)
                return;
            if (e.RowIndex < 0 || e.ColumnIndex < 0)
                return;

            DataGridViewRow row = requisitosGrid.Rows[e.RowIndex];
            if (row.Tag == null)
                return;

            int requirementId;
            if (!int.TryParse(row.Tag.ToString(), out requirementId))
                return;

            string requirementDescription = row.Cells[1].Value as string ?? "";
            alteracoesRequisitos[requirementId] =
                JsonSerializer.Serialize(new
                {
                    requirement = requirementDescription,
                    status = "edited"
                });
        }

        private async void enviarAlteracoesToolStripMenuItem_Click(
            object sender,
            EventArgs e)
        {
            if (!await ExigirAdmin())
                return;
            if (!activeDocumentId.HasValue)
            {
                MessageBox.Show(
                    Idioma.T("Não existe um documento ativo."),
                    Idioma.T("Alterações"),
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Information);
                return;
            }

            if (alteracoesRequisitos.Count == 0)
            {
                MessageBox.Show(
                    Idioma.T("Não existem alterações pendentes."),
                    Idioma.T("Alterações"),
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Information);
                return;
            }

            var payload = JsonSerializer.Serialize(new
            {
                updated_by = Environment.UserName,
                requirements = alteracoesRequisitos
            });

            try
            {
                using (var content = new StringContent(
                    payload,
                    System.Text.Encoding.UTF8,
                    "application/json"))
                using (var request = new HttpRequestMessage(
                    new HttpMethod("PATCH"),
                    SERVER_URL + "/projects/" +
                    Uri.EscapeDataString(projetoNome) +
                    "/documents/" + activeDocumentId.Value + "/changes")
                {
                    Content = content
                })
                using (var response = await httpClient.SendAsync(request))
                {
                    if (!response.IsSuccessStatusCode)
                        throw new InvalidOperationException(
                            await response.Content.ReadAsStringAsync());
                }

                alteracoesRequisitos.Clear();
                MessageBox.Show(
                    Idioma.T("Alterações enviadas ao servidor."),
                    Idioma.T("Alterações"),
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Information);
            }
            catch (Exception ex)
            {
                MessageBox.Show(
                    Idioma.T("Não foi possível enviar as alterações:\n\n") + ex.Message,
                    Idioma.T("Erro"),
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);
            }
        }
    }
}
