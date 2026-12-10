using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Net;
using System.Runtime.InteropServices;
using System.ServiceProcess;
using System.Text;
using System.Threading;
using System.Windows.Forms;

namespace PCAirPlayStudioSetup
{
    internal static class Program
    {
        [STAThread]
        private static void Main()
        {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.Run(new SetupForm());
        }
    }

    internal sealed class SetupForm : Form
    {
        private const string RepoZipUrl = "https://github.com/1mrne/Airplay/archive/refs/heads/main.zip";
        private const string PythonInstallerUrl = "https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe";
        private const string AppleDevicesStoreId = "9NP83LWLPZ9K";

        private static readonly Color BgRoot = Color.FromArgb(20, 20, 21);
        private static readonly Color BgCard = Color.FromArgb(25, 25, 27);
        private static readonly Color BgInput = Color.FromArgb(16, 16, 18);
        private static readonly Color BorderSubtle = Color.FromArgb(46, 46, 50);
        private static readonly Color FgPrimary = Color.FromArgb(237, 237, 237);
        private static readonly Color FgMuted = Color.FromArgb(161, 161, 166);
        private static readonly Color AccentGreen = Color.FromArgb(76, 195, 138);
        private static readonly Color AccentRed = Color.FromArgb(229, 72, 77);

        private TextBox _pathBox;
        private Button _browseBtn;
        private CheckBox _chkSource;
        private CheckBox _chkPython;
        private CheckBox _chkUxPlay;
        private CheckBox _chkFfmpeg;
        private CheckBox _chkAppleDevices;
        private CheckBox _chkShortcuts;
        private CheckBox _chkLaunch;
        private ProgressBar _progressBar;
        private Label _statusLbl;
        private TextBox _logBox;
        private Button _installBtn;
        private Button _closeBtn;

        private volatile bool _isRunning;

        [DllImport("dwmapi.dll")]
        private static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int attrValue, int attrSize);

        public SetupForm()
        {
            Text = "PC AirPlay Studio \u2014 Setup";
            FormBorderStyle = FormBorderStyle.FixedDialog;
            MaximizeBox = false;
            StartPosition = FormStartPosition.CenterScreen;
            ClientSize = new Size(640, 626);
            BackColor = BgRoot;
            ForeColor = FgPrimary;
            Font = new Font("Segoe UI", 9.5f, FontStyle.Regular);

            try
            {
                Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
            }
            catch
            {
            }

            BuildUi();
        }

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            try
            {
                int dark = 1;
                if (DwmSetWindowAttribute(Handle, 20, ref dark, sizeof(int)) != 0)
                {
                    DwmSetWindowAttribute(Handle, 19, ref dark, sizeof(int));
                }
            }
            catch
            {
            }
        }

        private void BuildUi()
        {
            var titleLbl = new Label();
            titleLbl.Text = "PC AirPlay Studio";
            titleLbl.Font = new Font("Segoe UI Semibold", 15f, FontStyle.Bold);
            titleLbl.ForeColor = FgPrimary;
            titleLbl.Location = new Point(22, 16);
            titleLbl.AutoSize = true;
            Controls.Add(titleLbl);

            var subLbl = new Label();
            subLbl.UseMnemonic = false;
            subLbl.Text = "One-click installer & updater (downloads app, Python 3.12, UxPlay, GStreamer, FFmpeg)";
            subLbl.Font = new Font("Segoe UI", 9f);
            subLbl.ForeColor = FgMuted;
            subLbl.Location = new Point(23, 46);
            subLbl.AutoSize = true;
            Controls.Add(subLbl);

            // Install Location Card
            var dirCard = CreateCard(new Point(22, 76), new Size(596, 70));
            Controls.Add(dirCard);

            var dirTitle = new Label();
            dirTitle.Text = "Install Folder";
            dirTitle.Font = new Font("Segoe UI Semibold", 9.5f, FontStyle.Bold);
            dirTitle.ForeColor = FgPrimary;
            dirTitle.Location = new Point(14, 10);
            dirTitle.AutoSize = true;
            dirCard.Controls.Add(dirTitle);

            string defaultDir = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                "PCAirPlayStudio",
                "app"
            );

            _pathBox = new TextBox();
            _pathBox.Text = defaultDir;
            _pathBox.BackColor = BgInput;
            _pathBox.ForeColor = FgPrimary;
            _pathBox.BorderStyle = BorderStyle.FixedSingle;
            _pathBox.Location = new Point(14, 34);
            _pathBox.Size = new Size(478, 24);
            dirCard.Controls.Add(_pathBox);

            _browseBtn = CreateSecondaryButton("Browse...", new Point(500, 32), new Size(82, 26));
            _browseBtn.Click += OnBrowseClicked;
            dirCard.Controls.Add(_browseBtn);

            // Components Card
            var compCard = CreateCard(new Point(22, 158), new Size(596, 212));
            Controls.Add(compCard);

            var compTitle = new Label();
            compTitle.Text = "Components to Install / Verify";
            compTitle.Font = new Font("Segoe UI Semibold", 9.5f, FontStyle.Bold);
            compTitle.ForeColor = FgPrimary;
            compTitle.Location = new Point(14, 10);
            compTitle.AutoSize = true;
            compCard.Controls.Add(compTitle);

            _chkSource = AddCheck(compCard, "Download latest PC AirPlay Studio from GitHub (1mrne/Airplay)", 34, true);
            _chkPython = AddCheck(compCard, "Install Python 3.12 (if missing) & Python dependencies (.venv)", 58, true);
            _chkUxPlay = AddCheck(compCard, "Pre-download UxPlay + GStreamer hardware decoder runtime", 82, true);
            _chkFfmpeg = AddCheck(compCard, "Install FFmpeg via winget (for MP4 Recording & 20s Replay)", 106, true);
            _chkAppleDevices = AddCheck(compCard, "Install Apple Devices USB driver (usbmuxd) if missing", 130, true);
            _chkShortcuts = AddCheck(compCard, "Create Desktop (AirPlay) & Start Menu shortcuts", 154, true);
            _chkLaunch = AddCheck(compCard, "Launch PC AirPlay Studio after installation", 178, true);

            // Status + Progress
            _statusLbl = new Label();
            _statusLbl.Text = "Ready to install.";
            _statusLbl.ForeColor = FgMuted;
            _statusLbl.Location = new Point(22, 380);
            _statusLbl.Size = new Size(596, 20);
            Controls.Add(_statusLbl);

            _progressBar = new ProgressBar();
            _progressBar.Location = new Point(22, 404);
            _progressBar.Size = new Size(596, 14);
            _progressBar.Minimum = 0;
            _progressBar.Maximum = 100;
            _progressBar.Value = 0;
            Controls.Add(_progressBar);

            // Live Log Box
            _logBox = new TextBox();
            _logBox.Multiline = true;
            _logBox.ReadOnly = true;
            _logBox.ScrollBars = ScrollBars.Vertical;
            _logBox.BackColor = BgInput;
            _logBox.ForeColor = Color.FromArgb(212, 212, 216);
            _logBox.BorderStyle = BorderStyle.FixedSingle;
            _logBox.Font = new Font("Consolas", 8.5f);
            _logBox.Location = new Point(22, 428);
            _logBox.Size = new Size(596, 134);
            Controls.Add(_logBox);

            // Action Buttons
            _installBtn = new Button();
            _installBtn.Text = "Install / Update";
            _installBtn.FlatStyle = FlatStyle.Flat;
            _installBtn.FlatAppearance.BorderSize = 0;
            _installBtn.BackColor = FgPrimary;
            _installBtn.ForeColor = Color.FromArgb(18, 18, 20);
            _installBtn.Font = new Font("Segoe UI Semibold", 9.5f, FontStyle.Bold);
            _installBtn.Location = new Point(404, 574);
            _installBtn.Size = new Size(134, 34);
            _installBtn.Cursor = Cursors.Hand;
            _installBtn.Click += OnInstallClicked;
            Controls.Add(_installBtn);

            _closeBtn = CreateSecondaryButton("Close", new Point(546, 574), new Size(72, 34));
            _closeBtn.Click += delegate { Close(); };
            Controls.Add(_closeBtn);
        }

        private Panel CreateCard(Point loc, Size size)
        {
            var panel = new Panel();
            panel.Location = loc;
            panel.Size = size;
            panel.BackColor = BgCard;
            panel.Paint += delegate(object sender, PaintEventArgs e)
            {
                using (var pen = new Pen(BorderSubtle, 1))
                {
                    e.Graphics.DrawRectangle(pen, 0, 0, panel.Width - 1, panel.Height - 1);
                }
            };
            return panel;
        }

        private Button CreateSecondaryButton(string text, Point loc, Size size)
        {
            var btn = new Button();
            btn.Text = text;
            btn.FlatStyle = FlatStyle.Flat;
            btn.FlatAppearance.BorderColor = BorderSubtle;
            btn.FlatAppearance.BorderSize = 1;
            btn.BackColor = Color.FromArgb(35, 35, 38);
            btn.ForeColor = FgPrimary;
            btn.Location = loc;
            btn.Size = size;
            btn.Cursor = Cursors.Hand;
            return btn;
        }

        private CheckBox AddCheck(Panel parent, string text, int y, bool isChecked)
        {
            var cb = new CheckBox();
            cb.UseMnemonic = false;
            cb.Text = text;
            cb.Checked = isChecked;
            cb.ForeColor = FgPrimary;
            cb.BackColor = BgCard;
            cb.Location = new Point(16, y);
            cb.AutoSize = true;
            parent.Controls.Add(cb);
            return cb;
        }

        private void OnBrowseClicked(object sender, EventArgs e)
        {
            using (var dlg = new FolderBrowserDialog())
            {
                dlg.Description = "Choose installation folder for PC AirPlay Studio";
                dlg.SelectedPath = _pathBox.Text;
                if (dlg.ShowDialog(this) == DialogResult.OK && !string.IsNullOrWhiteSpace(dlg.SelectedPath))
                {
                    _pathBox.Text = dlg.SelectedPath;
                }
            }
        }

        private void SetUiLocked(bool locked)
        {
            if (InvokeRequired)
            {
                BeginInvoke(new Action<bool>(SetUiLocked), locked);
                return;
            }
            _pathBox.Enabled = !locked;
            _browseBtn.Enabled = !locked;
            _chkSource.Enabled = !locked;
            _chkPython.Enabled = !locked;
            _chkUxPlay.Enabled = !locked;
            _chkFfmpeg.Enabled = !locked;
            _chkAppleDevices.Enabled = !locked;
            _chkShortcuts.Enabled = !locked;
            _chkLaunch.Enabled = !locked;
            _installBtn.Enabled = !locked;
            _closeBtn.Enabled = !locked;
        }

        private void SetStatus(string text, Color color)
        {
            if (InvokeRequired)
            {
                BeginInvoke(new Action<string, Color>(SetStatus), text, color);
                return;
            }
            _statusLbl.Text = text;
            _statusLbl.ForeColor = color;
        }

        private void SetProgress(int value)
        {
            if (InvokeRequired)
            {
                BeginInvoke(new Action<int>(SetProgress), value);
                return;
            }
            int clamped = Math.Max(0, Math.Min(100, value));
            _progressBar.Value = clamped;
        }

        private void AppendLog(string line)
        {
            if (string.IsNullOrEmpty(line))
            {
                return;
            }
            if (InvokeRequired)
            {
                BeginInvoke(new Action<string>(AppendLog), line);
                return;
            }
            _logBox.AppendText(line + Environment.NewLine);
        }

        protected override void OnFormClosing(FormClosingEventArgs e)
        {
            if (_isRunning)
            {
                e.Cancel = true;
                MessageBox.Show(
                    this,
                    "Installation is currently in progress. Please wait for it to finish.",
                    "Setup Running",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Information
                );
                return;
            }
            base.OnFormClosing(e);
        }

        private void OnInstallClicked(object sender, EventArgs e)
        {
            if (_isRunning)
            {
                return;
            }
            string installDir = (_pathBox.Text ?? string.Empty).Trim();
            if (string.IsNullOrWhiteSpace(installDir))
            {
                MessageBox.Show(this, "Please select a valid install folder.", "Invalid Folder", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return;
            }

            bool doSource = _chkSource.Checked;
            bool doPython = _chkPython.Checked;
            bool doUxPlay = _chkUxPlay.Checked;
            bool doFfmpeg = _chkFfmpeg.Checked;
            bool doApple = _chkAppleDevices.Checked;
            bool doShortcuts = _chkShortcuts.Checked;
            bool doLaunch = _chkLaunch.Checked;

            _logBox.Clear();
            _isRunning = true;
            SetUiLocked(true);
            SetProgress(2);

            var worker = new Thread(delegate()
            {
                RunInstallPipeline(installDir, doSource, doPython, doUxPlay, doFfmpeg, doApple, doShortcuts, doLaunch);
            });
            worker.IsBackground = true;
            worker.Start();
        }

        private void RunInstallPipeline(
            string installDir,
            bool doSource,
            bool doPython,
            bool doUxPlay,
            bool doFfmpeg,
            bool doApple,
            bool doShortcuts,
            bool doLaunch
        )
        {
            try
            {
                // Force TLS 1.2 for GitHub and python.org downloads on .NET Framework 4.x
                ServicePointManager.SecurityProtocol =
                    (SecurityProtocolType)3072 | SecurityProtocolType.Tls11 | SecurityProtocolType.Tls;

                Directory.CreateDirectory(installDir);
                AppendLog(string.Format("[Setup] Install directory: {0}", installDir));

                // 1. Download & Extract GitHub Source
                if (doSource)
                {
                    SetStatus("Downloading PC AirPlay Studio from GitHub...", FgPrimary);
                    DownloadAndExtractRepo(installDir);
                    SetProgress(18);
                }

                string venvPython = Path.Combine(installDir, ".venv", "Scripts", "python.exe");
                string venvPythonw = Path.Combine(installDir, ".venv", "Scripts", "pythonw.exe");

                // 2. Python 3.12 + Virtual Environment + Dependencies
                if (doPython)
                {
                    SetStatus("Checking Python 3.11+ installation...", FgPrimary);
                    string sysPython = FindInstalledPython();
                    if (string.IsNullOrEmpty(sysPython))
                    {
                        SetStatus("Installing Python 3.12...", FgPrimary);
                        sysPython = InstallPython312();
                    }
                    if (string.IsNullOrEmpty(sysPython))
                    {
                        throw new Exception("Could not install or locate Python 3.12. Please install Python 3.12 from python.org and re-run Setup.");
                    }
                    AppendLog(string.Format("[Python] Using: {0}", sysPython));
                    SetProgress(30);

                    if (!File.Exists(venvPython))
                    {
                        SetStatus("Creating virtual environment (.venv)...", FgPrimary);
                        AppendLog("[Venv] Creating .venv...");
                        int rcVenv = RunProcess(sysPython, string.Format("-m venv \"{0}\"", Path.Combine(installDir, ".venv")), installDir, true);
                        if (rcVenv != 0 || !File.Exists(venvPython))
                        {
                            throw new Exception("Failed to create Python virtual environment (.venv).");
                        }
                    }
                    else
                    {
                        AppendLog("[Venv] Existing .venv detected (preserving).");
                    }
                    SetProgress(38);

                    string reqFile = Path.Combine(installDir, "requirements.txt");
                    if (File.Exists(reqFile))
                    {
                        SetStatus("Installing Python packages (PySide6, pymobiledevice3, etc.)...", FgPrimary);
                        AppendLog("[Pip] Upgrading pip...");
                        RunProcess(venvPython, "-m pip install --upgrade pip", installDir, true);
                        AppendLog("[Pip] Installing requirements.txt...");
                        int rcPip = RunProcess(venvPython, string.Format("-m pip install -r \"{0}\"", reqFile), installDir, true);
                        if (rcPip != 0)
                        {
                            throw new Exception("pip install -r requirements.txt failed. Check your internet connection and log above.");
                        }
                    }
                    SetProgress(62);
                }

                // 3. Pre-download UxPlay + GStreamer Runtime
                if (doUxPlay && File.Exists(venvPython))
                {
                    SetStatus("Downloading UxPlay + GStreamer runtime...", FgPrimary);
                    AppendLog("[Engine] Checking / downloading UxPlay + GStreamer...");
                    string pyCode = "from pathlib import Path; from engine_installer import ensure_uxplay_engine; exe = ensure_uxplay_engine(Path('.'), log_cb=print); print('UXPLAY_EXE=' + str(exe or ''))";
                    int rcUx = RunProcess(venvPython, string.Format("-c \"{0}\"", pyCode), installDir, true);
                    if (rcUx != 0)
                    {
                        AppendLog("[Engine] Warning: UxPlay pre-download returned non-zero (the app will retry automatically on launch).");
                    }
                    SetProgress(76);
                }

                // 4. FFmpeg via winget
                if (doFfmpeg)
                {
                    SetStatus("Checking FFmpeg installation...", FgPrimary);
                    bool hasFfmpeg = false;
                    if (File.Exists(venvPython))
                    {
                        string ffOut = RunProcessCapture(venvPython, "-c \"from capture_manager import find_ffmpeg; print(find_ffmpeg() or '')\"", installDir);
                        if (!string.IsNullOrWhiteSpace(ffOut))
                        {
                            hasFfmpeg = true;
                            AppendLog(string.Format("[FFmpeg] Already installed: {0}", ffOut.Trim()));
                        }
                    }
                    if (!hasFfmpeg)
                    {
                        AppendLog("[FFmpeg] Installing Gyan.FFmpeg via winget...");
                        SetStatus("Installing FFmpeg via winget...", FgPrimary);
                        int rcFf = RunProcess(
                            "winget",
                            "install --id Gyan.FFmpeg -e --source winget --accept-package-agreements --accept-source-agreements --silent",
                            installDir,
                            true
                        );
                        if (rcFf != 0)
                        {
                            AppendLog("[FFmpeg] Warning: winget could not install FFmpeg automatically (you can install Gyan.FFmpeg later or click Record MP4 inside the app).");
                        }
                    }
                    SetProgress(86);
                }

                // 5. Apple Devices / usbmuxd check
                if (doApple)
                {
                    SetStatus("Checking Apple USB driver (Apple Devices / usbmuxd)...", FgPrimary);
                    if (IsWindowsServiceInstalled("Apple Mobile Device Service"))
                    {
                        AppendLog("[Apple] Apple Mobile Device Service (usbmuxd) is already installed.");
                    }
                    else
                    {
                        AppendLog("[Apple] Apple Mobile Device Service not found. Attempting install of Apple Devices via Microsoft Store / winget...");
                        int rcApple = RunProcess(
                            "winget",
                            string.Format("install --id {0} --source msstore --accept-package-agreements --accept-source-agreements", AppleDevicesStoreId),
                            installDir,
                            true
                        );
                        if (rcApple != 0)
                        {
                            AppendLog("[Apple] Note: Could not auto-install Apple Devices via winget. Open Microsoft Store and install 'Apple Devices' (needed for USB Direct & USB Snapshot).");
                        }
                        else
                        {
                            AppendLog("[Apple] Apple Devices installed. Open it once after setup to initialize Apple's USB service.");
                        }
                    }
                    SetProgress(92);
                }

                // 6. Desktop & Start Menu shortcuts
                if (doShortcuts && File.Exists(venvPythonw))
                {
                    SetStatus("Creating Desktop & Start Menu shortcuts...", FgPrimary);
                    CreateShortcuts(installDir, venvPythonw);
                    SetProgress(97);
                }

                // 7. Launch PC AirPlay Studio
                if (doLaunch && File.Exists(venvPythonw))
                {
                    string entryPyw = Path.Combine(installDir, "AirPlay.pyw");
                    if (File.Exists(entryPyw))
                    {
                        AppendLog("[Launch] Starting PC AirPlay Studio...");
                        var psi = new ProcessStartInfo();
                        psi.FileName = venvPythonw;
                        psi.Arguments = "\"AirPlay.pyw\"";
                        psi.WorkingDirectory = installDir;
                        psi.UseShellExecute = false;
                        Process.Start(psi);
                    }
                }

                SetProgress(100);
                SetStatus("Installation complete! Use the 'AirPlay' Desktop shortcut anytime.", AccentGreen);
                AppendLog("[Done] PC AirPlay Studio is ready.");
            }
            catch (Exception ex)
            {
                SetStatus("Setup encountered an error (see log below).", AccentRed);
                AppendLog(string.Format("[ERROR] {0}", ex.Message));
                BeginInvoke(new Action(delegate()
                {
                    MessageBox.Show(
                        this,
                        ex.Message,
                        "PC AirPlay Studio Setup Error",
                        MessageBoxButtons.OK,
                        MessageBoxIcon.Error
                    );
                }));
            }
            finally
            {
                _isRunning = false;
                SetUiLocked(false);
            }
        }

        private void DownloadAndExtractRepo(string installDir)
        {
            string tempZip = Path.Combine(Path.GetTempPath(), "pc_airplay_studio_main.zip");
            try
            {
                if (File.Exists(tempZip))
                {
                    File.Delete(tempZip);
                }
                AppendLog(string.Format("[GitHub] Downloading {0} ...", RepoZipUrl));
                DownloadFileWithProgress(RepoZipUrl, tempZip, 2, 14);

                AppendLog("[GitHub] Extracting files...");
                string fullBase = Path.GetFullPath(installDir);
                if (!fullBase.EndsWith(Path.DirectorySeparatorChar.ToString()))
                {
                    fullBase += Path.DirectorySeparatorChar;
                }

                int extracted = 0;
                using (var archive = ZipFile.OpenRead(tempZip))
                {
                    foreach (ZipArchiveEntry entry in archive.Entries)
                    {
                        string rel = entry.FullName.Replace('/', Path.DirectorySeparatorChar);
                        int slashIdx = rel.IndexOf(Path.DirectorySeparatorChar);
                        if (slashIdx < 0)
                        {
                            continue;
                        }
                        rel = rel.Substring(slashIdx + 1);
                        if (string.IsNullOrEmpty(rel))
                        {
                            continue;
                        }

                        string destPath = Path.Combine(installDir, rel);
                        string fullDest = Path.GetFullPath(destPath);
                        if (!fullDest.StartsWith(fullBase, StringComparison.OrdinalIgnoreCase))
                        {
                            continue;
                        }

                        if (rel.EndsWith(Path.DirectorySeparatorChar.ToString()))
                        {
                            Directory.CreateDirectory(fullDest);
                            continue;
                        }

                        string parentDir = Path.GetDirectoryName(fullDest);
                        if (!string.IsNullOrEmpty(parentDir))
                        {
                            Directory.CreateDirectory(parentDir);
                        }
                        entry.ExtractToFile(fullDest, true);
                        extracted++;
                    }
                }
                AppendLog(string.Format("[GitHub] Extracted {0} files cleanly.", extracted));
            }
            finally
            {
                try
                {
                    if (File.Exists(tempZip))
                    {
                        File.Delete(tempZip);
                    }
                }
                catch
                {
                }
            }
        }

        private void DownloadFileWithProgress(string url, string destFile, int startPct, int endPct)
        {
            using (var wc = new WebClient())
            using (var doneEvent = new ManualResetEventSlim(false))
            {
                wc.Headers.Add("User-Agent", "PC-AirPlay-Studio-Setup/1.0");
                Exception downloadError = null;

                wc.DownloadProgressChanged += delegate(object sender, DownloadProgressChangedEventArgs e)
                {
                    if (e.ProgressPercentage >= 0 && e.ProgressPercentage <= 100)
                    {
                        int mapped = startPct + ((endPct - startPct) * e.ProgressPercentage) / 100;
                        SetProgress(mapped);
                    }
                };
                wc.DownloadFileCompleted += delegate(object sender, System.ComponentModel.AsyncCompletedEventArgs e)
                {
                    downloadError = e.Error;
                    try
                    {
                        doneEvent.Set();
                    }
                    catch (ObjectDisposedException)
                    {
                    }
                };

                wc.DownloadFileAsync(new Uri(url), destFile);
                if (!doneEvent.Wait(300000))
                {
                    wc.CancelAsync();
                    doneEvent.Wait(5000);
                    throw new Exception(string.Format("Download timed out after 5 minutes ({0}).", url));
                }

                if (downloadError != null)
                {
                    throw new Exception(string.Format("Download failed ({0}): {1}", url, downloadError.Message));
                }
            }
        }

        private string FindInstalledPython()
        {
            string checkScript = "-c \"import sys; assert sys.version_info >= (3, 11); print(sys.executable)\"";
            string[][] launcherProbes = new string[][]
            {
                new string[] { "py", "-3.12 " + checkScript },
                new string[] { "py", "-3.13 " + checkScript },
                new string[] { "py", "-3 " + checkScript },
                new string[] { "python", checkScript }
            };

            foreach (string[] probe in launcherProbes)
            {
                string found = RunProcessCapture(probe[0], probe[1], null);
                if (!string.IsNullOrWhiteSpace(found))
                {
                    string exe = found.Trim();
                    if (File.Exists(exe) && exe.IndexOf("WindowsApps", StringComparison.OrdinalIgnoreCase) < 0)
                    {
                        return exe;
                    }
                }
            }

            string localApp = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            string progFiles = Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles);
            string[] candidates = new string[]
            {
                Path.Combine(localApp, "Programs", "Python", "Python312", "python.exe"),
                Path.Combine(localApp, "Programs", "Python", "Python313", "python.exe"),
                Path.Combine(localApp, "Programs", "Python", "Python311", "python.exe"),
                Path.Combine(progFiles, "Python312", "python.exe"),
                Path.Combine(progFiles, "Python313", "python.exe"),
                Path.Combine(progFiles, "Python311", "python.exe")
            };

            foreach (string cand in candidates)
            {
                if (File.Exists(cand))
                {
                    string verified = RunProcessCapture(cand, checkScript, null);
                    if (!string.IsNullOrWhiteSpace(verified))
                    {
                        return cand;
                    }
                }
            }
            return null;
        }

        private string InstallPython312()
        {
            AppendLog("[Python] Python 3.11+ not found. Trying winget install Python.Python.3.12...");
            int rcWinget = RunProcess(
                "winget",
                "install --id Python.Python.3.12 -e --source winget --accept-package-agreements --accept-source-agreements --silent",
                null,
                true
            );
            string found = FindInstalledPython();
            if (rcWinget == 0 && !string.IsNullOrEmpty(found))
            {
                return found;
            }

            AppendLog("[Python] Falling back to official python.org 3.12.10 installer...");
            string installerPath = Path.Combine(Path.GetTempPath(), "python-3.12.10-amd64.exe");
            try
            {
                DownloadFileWithProgress(PythonInstallerUrl, installerPath, 20, 27);
                AppendLog("[Python] Running silent Python 3.12.10 install (user-local)...");
                int rcPy = RunProcess(installerPath, "/quiet InstallAllUsers=0 PrependPath=1 Include_test=0", null, true);
                if (rcPy != 0)
                {
                    AppendLog(string.Format("[Python] Installer exited with code {0}.", rcPy));
                }
            }
            finally
            {
                try
                {
                    if (File.Exists(installerPath))
                    {
                        File.Delete(installerPath);
                    }
                }
                catch
                {
                }
            }
            return FindInstalledPython();
        }

        private bool IsWindowsServiceInstalled(string serviceDisplayOrName)
        {
            try
            {
                ServiceController[] services = ServiceController.GetServices();
                foreach (ServiceController svc in services)
                {
                    if (string.Equals(svc.ServiceName, serviceDisplayOrName, StringComparison.OrdinalIgnoreCase) ||
                        string.Equals(svc.DisplayName, serviceDisplayOrName, StringComparison.OrdinalIgnoreCase))
                    {
                        return true;
                    }
                }
            }
            catch
            {
            }
            return false;
        }

        private void CreateShortcuts(string installDir, string venvPythonw)
        {
            string psScript = Path.Combine(installDir, "update_desktop_shortcut.ps1");
            if (File.Exists(psScript))
            {
                RunProcess(
                    "powershell.exe",
                    string.Format("-NoProfile -ExecutionPolicy Bypass -File \"{0}\"", psScript),
                    installDir,
                    true
                );
            }

            // Also create Start Menu shortcut
            string startPrograms = Environment.GetFolderPath(Environment.SpecialFolder.Programs);
            string startLnk = Path.Combine(startPrograms, "PC AirPlay Studio.lnk");
            string iconPath = Path.Combine(installDir, "bin", "uxplay", "icon.ico");

            string psCmd = string.Format(
                "$ws = New-Object -ComObject WScript.Shell; " +
                "$s = $ws.CreateShortcut('{0}'); " +
                "$s.TargetPath = '{1}'; " +
                "$s.Arguments = '\"AirPlay.pyw\"'; " +
                "$s.WorkingDirectory = '{2}'; " +
                "$s.Description = 'PC AirPlay Studio'; " +
                "if (Test-Path -LiteralPath '{3}') {{ $s.IconLocation = '{3},0' }}; " +
                "$s.Save()",
                EscapePsSingle(startLnk),
                EscapePsSingle(venvPythonw),
                EscapePsSingle(installDir),
                EscapePsSingle(iconPath)
            );
            string encoded = Convert.ToBase64String(Encoding.Unicode.GetBytes(psCmd));
            int rc = RunProcess("powershell.exe", "-NoProfile -EncodedCommand " + encoded, installDir, false);
            if (rc == 0)
            {
                AppendLog(string.Format("[Shortcut] Start Menu OK: {0}", startLnk));
            }
        }

        private static string EscapePsSingle(string value)
        {
            return (value ?? string.Empty).Replace("'", "''");
        }

        private int RunProcess(string fileName, string arguments, string workingDir, bool streamOutput)
        {
            try
            {
                var psi = new ProcessStartInfo();
                psi.FileName = fileName;
                psi.Arguments = arguments;
                psi.UseShellExecute = false;
                psi.CreateNoWindow = true;
                psi.RedirectStandardOutput = true;
                psi.RedirectStandardError = true;
                psi.StandardOutputEncoding = Encoding.UTF8;
                psi.StandardErrorEncoding = Encoding.UTF8;
                if (!string.IsNullOrEmpty(workingDir) && Directory.Exists(workingDir))
                {
                    psi.WorkingDirectory = workingDir;
                }

                using (var proc = new Process())
                {
                    proc.StartInfo = psi;
                    if (streamOutput)
                    {
                        proc.OutputDataReceived += delegate(object sender, DataReceivedEventArgs e)
                        {
                            if (!string.IsNullOrWhiteSpace(e.Data))
                            {
                                AppendLog("  " + e.Data);
                            }
                        };
                        proc.ErrorDataReceived += delegate(object sender, DataReceivedEventArgs e)
                        {
                            if (!string.IsNullOrWhiteSpace(e.Data))
                            {
                                AppendLog("  " + e.Data);
                            }
                        };
                    }

                    proc.Start();
                    proc.BeginOutputReadLine();
                    proc.BeginErrorReadLine();
                    proc.WaitForExit();
                    proc.WaitForExit(1000);
                    return proc.ExitCode;
                }
            }
            catch (Exception ex)
            {
                if (streamOutput)
                {
                    AppendLog(string.Format("  [Exec] {0} failed: {1}", fileName, ex.Message));
                }
                return -1;
            }
        }

        private static string RunProcessCapture(string fileName, string arguments, string workingDir)
        {
            try
            {
                var psi = new ProcessStartInfo();
                psi.FileName = fileName;
                psi.Arguments = arguments;
                psi.UseShellExecute = false;
                psi.CreateNoWindow = true;
                psi.RedirectStandardOutput = true;
                psi.RedirectStandardError = true;
                psi.StandardOutputEncoding = Encoding.UTF8;
                psi.StandardErrorEncoding = Encoding.UTF8;
                if (!string.IsNullOrEmpty(workingDir) && Directory.Exists(workingDir))
                {
                    psi.WorkingDirectory = workingDir;
                }

                var stdoutBuf = new StringBuilder();
                using (var proc = new Process())
                {
                    proc.StartInfo = psi;
                    proc.OutputDataReceived += delegate(object sender, DataReceivedEventArgs e)
                    {
                        if (e.Data != null)
                        {
                            stdoutBuf.AppendLine(e.Data);
                        }
                    };
                    // Drain stderr asynchronously so >4 KB stderr output can never deadlock the pipe.
                    proc.ErrorDataReceived += delegate(object sender, DataReceivedEventArgs e)
                    {
                    };

                    proc.Start();
                    proc.BeginOutputReadLine();
                    proc.BeginErrorReadLine();
                    bool exited = proc.WaitForExit(10000);
                    if (!exited)
                    {
                        try
                        {
                            proc.Kill();
                        }
                        catch
                        {
                        }
                        return null;
                    }
                    proc.WaitForExit();
                    return proc.ExitCode == 0 ? stdoutBuf.ToString() : null;
                }
            }
            catch
            {
                return null;
            }
        }
    }
}
