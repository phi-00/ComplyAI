
using System;
using System.IO;
using System.IO.Compression;
using System.Net.Http;
using System.Text.Json;
using System.Collections.Generic;
using System.Threading.Tasks;
using System.Drawing;
using System.Runtime.InteropServices;
using System.Windows.Forms;

namespace ComplyAI
{
    public partial class FormInicio : Form
    {
        private const string SERVER_URL = "http://localhost:9000";

        private static readonly HttpClient httpClient = new HttpClient()
        {
            Timeout = TimeSpan.FromMinutes(5)
        };

        private readonly string PROJECTS_DIR =
            Path.Combine(
                Environment.GetFolderPath(
                    Environment.SpecialFolder.LocalApplicationData), "ComplyAI", "Projects");

        [DllImport("user32.dll")]
        private static extern bool ReleaseCapture();

        [DllImport("user32.dll")]
        private static extern int SendMessage(
            IntPtr hWnd, int Msg, int wParam, int lParam);

        private const int WM_NCLBUTTONDOWN = 0xA1;
        private const int HTCAPTION = 0x2;

        private System.Windows.Forms.Timer timerLigacao;
        private bool verificacaoEmCurso = false;

        public FormInicio()
        {
            InitializeComponent();

            // Língua na barra de cima (ao lado de minimizar): "PT | EN", a língua atual a branco e sublinhada, a outra
            // apagada; um clique muda a aplicação toda (Idioma.cs). A janela do projeto tem o menu "Idioma / Language".
            btnEn = CriarBotaoIdioma("EN", "en", btnMinimizar.Left - 48);
            btnPt = CriarBotaoIdioma("PT", "pt", btnEn.Left - 44);

            AplicarIdioma();
            Idioma.Mudou += Idioma_Mudou;
            FormClosed += (s, e) => Idioma.Mudou -= Idioma_Mudou;

            // O conteúdo da página inicial foi desenhado para 900 x 550: fica centrado quando a janela é maior
            // (maximizada, ou depois de ter mostrado um projeto, que precisa de mais espaço)
            foreach (Control c in Controls)
                if (c != barraSuperior)
                    posicoesInicio[c] = c.Location;
            Resize += (s, e) => CentrarConteudoInicio();
        }

        private readonly Dictionary<Control, Point> posicoesInicio = new Dictionary<Control, Point>();

        private void CentrarConteudoInicio()
        {
            int dx = Math.Max(0, (ClientSize.Width - 900) / 2);
            int dy = Math.Max(0, (ClientSize.Height - 550) / 2);
            foreach (var posicao in posicoesInicio)
                posicao.Key.Location = new Point(posicao.Value.X + dx, posicao.Value.Y + dy);
        }

        // ---- Uma só janela: o projeto abre dentro desta janela, no lugar da página inicial ----------------------
        private Form1 projetoAberto;

        private void MostrarProjeto(string projetoPath)
        {
            FecharProjeto();
            timerLigacao?.Stop();

            var form = new Form1(projetoPath)
            {
                TopLevel = false,
                FormBorderStyle = FormBorderStyle.None,
                Dock = DockStyle.Fill
            };
            form.VoltarAoInicio += (s, e) => MostrarInicio();

            SuspendLayout();
            foreach (Control c in Controls)
                c.Visible = false;
            if (WindowState == FormWindowState.Normal)
            {
                // cresce até ao tamanho da janela do projeto, à volta do mesmo centro, sem sair do ecrã
                Rectangle area = Screen.FromControl(this).WorkingArea;
                int largura = Math.Min(Math.Max(Width, form.Width), area.Width);
                int altura = Math.Min(Math.Max(Height, form.Height), area.Height);
                int x = Left + Width / 2 - largura / 2;
                int y = Top + Height / 2 - altura / 2;
                x = Math.Max(area.Left, Math.Min(x, area.Right - largura));
                y = Math.Max(area.Top, Math.Min(y, area.Bottom - altura));
                Bounds = new Rectangle(x, y, largura, altura);
            }
            Controls.Add(form);
            ResumeLayout();

            projetoAberto = form;
            form.Show();
        }

        private void MostrarInicio()
        {
            FecharProjeto();
            foreach (Control c in Controls)
                c.Visible = true;
            lstProjetos.ClearSelected(); // para se poder voltar a abrir o mesmo projeto
            timerLigacao?.Start();
        }

        private void FecharProjeto()
        {
            if (projetoAberto == null)
                return;
            Form1 form = projetoAberto;
            projetoAberto = null;
            Controls.Remove(form);
            form.Close();
            form.Dispose();
        }

        // Maximizar sem tapar a barra de tarefas (a janela não tem moldura); usado também pela barra do projeto
        public void AlternarMaximizar()
        {
            if (WindowState == FormWindowState.Maximized)
            {
                WindowState = FormWindowState.Normal;
                return;
            }
            MaximizedBounds = Screen.FromControl(this).WorkingArea;
            WindowState = FormWindowState.Maximized;
        }

        private readonly Button btnPt, btnEn;

        private Button CriarBotaoIdioma(string texto, string lingua, int esquerda)
        {
            var botao = new Button
            {
                Anchor = AnchorStyles.Top | AnchorStyles.Right,
                BackColor = barraSuperior.BackColor,
                FlatStyle = FlatStyle.Flat,
                Location = new Point(esquerda, 0),
                Size = new Size(44, 42),
                Cursor = Cursors.Hand,
                Text = texto,
                UseVisualStyleBackColor = false
            };
            botao.FlatAppearance.BorderSize = 0;
            botao.FlatAppearance.MouseOverBackColor = Color.FromArgb(20, 85, 165);
            botao.Click += (s, e) => Idioma.Definir(lingua);
            barraSuperior.Controls.Add(botao);
            return botao;
        }

        private void AplicarIdioma()
        {
            Idioma.Aplicar(this);
            MarcarBotaoIdioma(btnPt, !Idioma.Ingles);
            MarcarBotaoIdioma(btnEn, Idioma.Ingles);
        }

        private static void MarcarBotaoIdioma(Button botao, bool atual)
        {
            botao.Font = new Font("Segoe UI", 9.5F, atual ? FontStyle.Bold | FontStyle.Underline : FontStyle.Regular);
            botao.ForeColor = atual ? Color.White : Color.FromArgb(150, 175, 210);
        }

        private async void Idioma_Mudou(object sender, EventArgs e)
        {
            AplicarIdioma();
            if (!verificacaoEmCurso)
                await VerificarLigacaoServidor();
        }

        private async void FormInicio_Load(object sender, EventArgs e)
        {
            await VerificarLigacaoServidor();
            await ObterProjetosAutomaticamente();

            timerLigacao = new System.Windows.Forms.Timer();
            timerLigacao.Interval = 5000;
            timerLigacao.Tick += TimerLigacao_Tick;
            timerLigacao.Start();
        }

        private async void TimerLigacao_Tick(object sender, EventArgs e)
        {
            if (verificacaoEmCurso)
                return;

            verificacaoEmCurso = true;

            try
            {
                using (var response = await httpClient.GetAsync(SERVER_URL + "/projects"))
                {
                    if (response.IsSuccessStatusCode)
                    {
                        lblEstadoLigacao.Text = Idioma.T("Servidor ligado");
                        lblEstadoLigacao.ForeColor = Color.Green;
                    }
                    else
                    {
                        lblEstadoLigacao.Text = Idioma.T("Servidor indisponível");
                        lblEstadoLigacao.ForeColor = Color.Red;
                    }
                }
            }
            catch
            {
                lblEstadoLigacao.Text = Idioma.T("Ligação ao servidor perdida!");
                lblEstadoLigacao.ForeColor = Color.Red;
            }
            finally
            {
                verificacaoEmCurso = false;
            }
        }

        private async Task VerificarLigacaoServidor()
        {
            try
            {
                lblEstadoLigacao.Text = Idioma.T("A verificar ligação ao servidor...");
                lblEstadoLigacao.ForeColor = Color.DarkOrange;

                btnVerProjetos.Enabled = false;

                using (var response = await httpClient.GetAsync(
                    SERVER_URL + "/projects"))
                {
                    if (response.IsSuccessStatusCode)
                    {
                        lblEstadoLigacao.Text = Idioma.T("Servidor ligado");
                        lblEstadoLigacao.ForeColor = Color.Green;

                        btnVerProjetos.Enabled = true;
                    }
                    else
                    {
                        lblEstadoLigacao.Text = Idioma.T("Servidor indisponível");
                        lblEstadoLigacao.ForeColor = Color.Red;
                    }
                }
            }
            catch
            {
                lblEstadoLigacao.Text = Idioma.T("Sem ligação ao servidor");
                lblEstadoLigacao.ForeColor = Color.Red;
            }
        }

        private async Task ObterProjetosAutomaticamente()
        {
            try
            {
                lstProjetos.Items.Clear();
                using (var response = await httpClient.GetAsync(
                    SERVER_URL + "/projects"))
                {
                    if (!response.IsSuccessStatusCode)
                        return;

                    string json = await response.Content.ReadAsStringAsync();
                    var resultado = JsonSerializer.Deserialize<ProjectsResponse>(
                        json,
                        new JsonSerializerOptions
                        {
                            PropertyNameCaseInsensitive = true
                        });

                    if (resultado == null || resultado.projects == null)
                        return;

                    foreach (string projeto in resultado.projects)
                        lstProjetos.Items.Add(projeto);

                    lblEstadoLigacao.Text =
                        resultado.projects.Count == 0
                            ? Idioma.T("Não existem projetos disponíveis.")
                            : resultado.projects.Count + Idioma.T(" projeto(s) encontrado(s).");
                }
            }
            catch (Exception ex)
            {
                lblEstadoLigacao.Text = Idioma.T("Erro ao obter projetos.");
                MessageBox.Show(
                    Idioma.T("Não foi possível pesquisar os projetos automaticamente:\n\n") + ex.Message,
                    Idioma.T("Erro de comunicação"),
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);
            }
        }

        private void ArrastarFormulario(
            object sender, MouseEventArgs e)
        {
            if (e.Button == MouseButtons.Left)
            {
                ReleaseCapture();
                SendMessage(
                    Handle, WM_NCLBUTTONDOWN, HTCAPTION, 0);
            }
        }

        private void btnMinimizar_Click(object sender, EventArgs e)
        {
            WindowState = FormWindowState.Minimized;
        }

        private void btnMaximizar_Click(object sender, EventArgs e)
        {
            AlternarMaximizar();
        }

        private void btnFechar_Click(object sender, EventArgs e)
        {
            Close();
        }

        private void pbLogo_Click(object sender, EventArgs e)
        {
        }

        private void barraSuperior_Paint(object sender, PaintEventArgs e)
        {

        }

        private async void btnVerProjetos_Click(object sender, EventArgs e)
        {
            try
            {
                btnVerProjetos.Enabled = false;

                lblEstadoLigacao.Text = Idioma.T("A obter projetos...");
                lstProjetos.Items.Clear();

                var response = await httpClient.GetAsync(
                    SERVER_URL + "/projects");

                response.EnsureSuccessStatusCode();

                string json = await response.Content.ReadAsStringAsync();

                var resultado = JsonSerializer.Deserialize<ProjectsResponse>(
                    json,
                    new JsonSerializerOptions
                    {
                        PropertyNameCaseInsensitive = true
                    });

                if (resultado == null ||
                    resultado.projects == null ||
                    resultado.projects.Count == 0)
                {
                    lblEstadoLigacao.Text = Idioma.T("Não existem projetos disponíveis.");
                    return;
                }

                foreach (string projeto in resultado.projects)
                {
                    lstProjetos.Items.Add(projeto);
                }

                lblEstadoLigacao.Text =
                    resultado.projects.Count + Idioma.T(" projeto(s) encontrado(s).");
            }
            catch (Exception ex)
            {
                MessageBox.Show(
                    Idioma.T("Erro ao obter projetos:\n\n") + ex.Message,
                    Idioma.T("Erro de comunicação"),
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);

                lblEstadoLigacao.Text = Idioma.T("Erro de ligação ao servidor.");
            }
            finally
            {
                btnVerProjetos.Enabled = true;
            }
        }

        private async void lstProjetos_SelectedIndexChanged(object sender, EventArgs e)
        {
            if (lstProjetos.SelectedItem == null)
                return;

            string projeto = lstProjetos.SelectedItem.ToString();

            await CarregarProjeto(projeto);
        }

        private async Task CarregarProjeto(string projeto)
        {
            try
            {
                lstProjetos.Enabled = false;
                btnVerProjetos.Enabled = false;

                lblEstadoLigacao.Text = Idioma.T("A descarregar projeto...");

                Directory.CreateDirectory(PROJECTS_DIR);

                string projetoPath = Path.Combine(PROJECTS_DIR, projeto);
                string zipPath = Path.Combine(PROJECTS_DIR, projeto + ".zip");

                string url = SERVER_URL + "/projects/" +
                             Uri.EscapeDataString(projeto) + "/download";

                // Download Zip
                using (var response = await httpClient.GetAsync(url))
                {
                    response.EnsureSuccessStatusCode();

                    using (var stream = await response.Content.ReadAsStreamAsync())
                    using (var fileStream = File.Create(zipPath))
                    {
                        await stream.CopyToAsync(fileStream);
                    }
                }

                lblEstadoLigacao.Text = Idioma.T("A extrair documentos...");

                // Eliminar cópia anterior
                if (Directory.Exists(projetoPath))
                {
                    Directory.Delete(projetoPath, true);
                }

                // Extrair ficheiros
                ZipFile.ExtractToDirectory(zipPath, projetoPath);

                File.Delete(zipPath);

                lblEstadoLigacao.Text = Idioma.T("A comunicar com o servidor...");

                // Informar o servidor
                string loadedUrl = SERVER_URL + "/projects/" +
                                   Uri.EscapeDataString(projeto) + "/loaded";

                using (var response = await httpClient.PostAsync(
                    loadedUrl, null))
                {
                    response.EnsureSuccessStatusCode();
                }

                // Abrir o projeto nesta mesma janela
                MostrarProjeto(projetoPath);
            }
            catch (Exception ex)
            {
                MessageBox.Show(
                    Idioma.T("Não foi possível carregar o projeto:\n\n") + ex.Message,
                    Idioma.T("Erro"),
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);

                lblEstadoLigacao.Text = Idioma.T("Erro ao carregar projeto.");
            }
            finally
            {
                lstProjetos.Enabled = true;
                btnVerProjetos.Enabled = true;
            }
        }

        public class ProjectsResponse
        {
            public List<string> projects { get; set; }
        }
    }
}
