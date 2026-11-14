$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$repoRoot = Split-Path -Parent $PSScriptRoot
$pythonExe = Join-Path $repoRoot 'backend\.venv\Scripts\python.exe'
$frontendDir = Join-Path $repoRoot 'frontend'
$tauriDir = Join-Path $repoRoot 'src-tauri'
$iconPath = Join-Path $tauriDir 'icons\icon.ico'
$outputExe = Join-Path $repoRoot 'GladronCore.exe'

if (-not (Test-Path -LiteralPath $pythonExe)) {
    throw "Python virtual environment executable not found: $pythonExe"
}

Write-Host '[1/4] Staging Zed assets and generating Windows icon...'
Push-Location -LiteralPath $repoRoot
try {
    & $pythonExe 'scripts\stage_zed_assets.py'
    if ($LASTEXITCODE -ne 0) { throw "scripts\stage_zed_assets.py failed with exit code $LASTEXITCODE" }
    & $pythonExe 'scripts\generate_ico.py'
    if ($LASTEXITCODE -ne 0) { throw "scripts\generate_ico.py failed with exit code $LASTEXITCODE" }
}
finally {
    Pop-Location
}
if (-not (Test-Path -LiteralPath $iconPath)) { throw "Expected Windows icon file missing: $iconPath" }

Write-Host '[2/4] Building production frontend bundle...'
Push-Location -LiteralPath $frontendDir
try {
    & npm run build
    if ($LASTEXITCODE -ne 0) { throw "npm run build failed with exit code $LASTEXITCODE" }
}
finally {
    Pop-Location
}
$distIndex = Join-Path $frontendDir 'dist\index.html'
if (-not (Test-Path -LiteralPath $distIndex)) { throw "Frontend production build missing entrypoint: $distIndex" }

Write-Host '[3/4] Locating WebView2 assemblies and compiling GladronCore.exe...'
$primaryWv2Dir = 'C:\Program Files\Microsoft Visual Studio\18\Community\Common7\IDE\CommonExtensions\Microsoft\ModelBuilder'
$wv2Dir = $null
foreach ($candidate in @($primaryWv2Dir)) {
    if (Test-Path -LiteralPath $candidate) {
        $ok = (Test-Path -LiteralPath (Join-Path $candidate 'Microsoft.Web.WebView2.Core.dll')) `
            -and (Test-Path -LiteralPath (Join-Path $candidate 'Microsoft.Web.WebView2.WinForms.dll')) `
            -and (Test-Path -LiteralPath (Join-Path $candidate 'runtimes\win-x64\native\WebView2Loader.dll'))
        if ($ok) { $wv2Dir = $candidate; break }
    }
}
if ($null -eq $wv2Dir) {
    $vsRoot = 'C:\Program Files\Microsoft Visual Studio'
    if (Test-Path -LiteralPath $vsRoot) {
        foreach ($hit in (Get-ChildItem -Path $vsRoot -Filter 'Microsoft.Web.WebView2.WinForms.dll' -Recurse -ErrorAction SilentlyContinue)) {
            $dir = $hit.DirectoryName
            if ((Test-Path -LiteralPath (Join-Path $dir 'Microsoft.Web.WebView2.Core.dll')) `
                -and (Test-Path -LiteralPath (Join-Path $dir 'runtimes\win-x64\native\WebView2Loader.dll'))) {
                $wv2Dir = $dir; break
            }
        }
    }
}
if ($null -eq $wv2Dir) {
    throw "Could not locate WebView2 assemblies under $primaryWv2Dir or C:\Program Files\Microsoft Visual Studio"
}

$wv2Core = Join-Path $wv2Dir 'Microsoft.Web.WebView2.Core.dll'
$wv2WinForms = Join-Path $wv2Dir 'Microsoft.Web.WebView2.WinForms.dll'
$wv2Loader = Join-Path $wv2Dir 'runtimes\win-x64\native\WebView2Loader.dll'
foreach ($reqFile in @($wv2Core, $wv2WinForms, $wv2Loader)) {
    if (-not (Test-Path -LiteralPath $reqFile)) { throw "Required WebView2 binary missing: $reqFile" }
}

$cscExe = 'C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (-not (Test-Path -LiteralPath $cscExe)) { throw "Windows .NET Framework csc.exe not found: $cscExe" }

$csSource = @'
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

[assembly: AssemblyTitle("GladronCore")]
[assembly: AssemblyProduct("Gladron Core Desktop")]
[assembly: AssemblyVersion("0.1.0.0")]
[assembly: AssemblyFileVersion("0.1.0.0")]

namespace GladronCoreDesktop {
    internal static class NativeMethods {
        internal delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
        [DllImport("user32.dll")] internal static extern bool SetProcessDpiAwarenessContext(IntPtr value);
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)] internal static extern bool SetDllDirectory(string lpPathName);
        [DllImport("user32.dll")] internal static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);
        [DllImport("user32.dll")] internal static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint processId);
        [DllImport("user32.dll", CharSet = CharSet.Unicode)] internal static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);
        [DllImport("user32.dll")] internal static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
        [DllImport("user32.dll")] internal static extern bool SetForegroundWindow(IntPtr hWnd);
        [DllImport("user32.dll")] internal static extern bool ReleaseCapture();
        [DllImport("user32.dll")] internal static extern IntPtr SendMessage(IntPtr hWnd, int msg, IntPtr wParam, IntPtr lParam);
        [DllImport("dwmapi.dll")] internal static extern int DwmSetWindowAttribute(IntPtr hwnd, int dwAttribute, ref int pvAttribute, int cbAttribute);
    }

    internal sealed class ReadyInfo {
        public string PanelUrl { get; set; }
        public string HealthUrl { get; set; }
        public string Port { get; set; }
    }

    internal sealed class StdoutState {
        public readonly object SyncRoot = new object();
        public readonly Queue<string> Lines = new Queue<string>();
        public bool Closed;
        public bool HandshakeDone;
        public string ErrorMessage;
    }

    internal static class LogHelper {
        private static readonly object LogLock = new object();

        internal static string SanitizeText(string raw) {
            if (string.IsNullOrEmpty(raw)) return "";
            int hashIdx = raw.IndexOf('#');
            return hashIdx >= 0 ? raw.Substring(0, hashIdx) : raw;
        }

        internal static void Append(string logPath, string message) {
            try {
                string parent = Path.GetDirectoryName(logPath);
                if (!string.IsNullOrEmpty(parent) && !Directory.Exists(parent)) Directory.CreateDirectory(parent);
                string line = "[" + DateTime.UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ") + "] " + SanitizeText(message) + Environment.NewLine;
                lock (LogLock) { File.AppendAllText(logPath, line, Encoding.UTF8); }
            } catch (Exception) {
            }
        }
    }

    internal sealed class GladronDesktopForm : Form {
        private const int WmNchittest = 0x0084;
        private const int WmNclbuttondown = 0x00A1;
        private const int HtCaption = 2;
        private const int ReadyTimeoutSeconds = 60;

        private const string BridgeScript =
            "(function(){" +
            "if(!window.__TAURI_INTERNALS__){" +
            "window.__TAURI_INTERNALS__={invoke:function(cmd,args){" +
            "if(window.chrome&&window.chrome.webview){window.chrome.webview.postMessage(JSON.stringify({cmd:String(cmd||''),args:args||{}}));}" +
            "return Promise.resolve(null);" +
            "}};}" +
            "function resolveEl(t){return t?(t.nodeType===1?t:(t.parentElement||null)):null;}" +
            "function isDragHit(t){var el=resolveEl(t);if(!el||!el.closest)return false;" +
            "if(!el.closest('[data-tauri-drag-region], .agy-titlebar-drag'))return false;" +
            "if(el.closest('.agy-titlebar-nodrag, button, a, input, select, textarea, [role=\"button\"], [role=\"tab\"]'))return false;return true;}" +
            "document.addEventListener('mousedown',function(e){if(e.button!==0)return;" +
            "if(isDragHit(e.target)&&window.chrome&&window.chrome.webview){e.preventDefault();window.chrome.webview.postMessage(JSON.stringify({cmd:'plugin:window|start_dragging'}));}},true);" +
            "document.addEventListener('dblclick',function(e){" +
            "if(isDragHit(e.target)&&window.chrome&&window.chrome.webview){e.preventDefault();window.chrome.webview.postMessage(JSON.stringify({cmd:'plugin:window|toggle_maximize'}));}},true);" +
            "})();";

        private readonly string _repoRoot;
        private readonly string _logPath;
        private readonly object _backendLock = new object();
        private readonly WebView2 _webView;
        private readonly Panel _bootPanel;
        private readonly Label _statusLabel;

        private Process _backendProc;
        private bool _coreReady;
        private bool _navigatedToPanel;
        private bool _closingStarted;
        private string _pendingUrl;

        internal GladronDesktopForm(string repoRoot, string logPath) {
            _repoRoot = repoRoot;
            _logPath = logPath;

            Text = "Gladron Core";
            FormBorderStyle = FormBorderStyle.None;
            StartPosition = FormStartPosition.CenterScreen;
            Size = new Size(1440, 900);
            MinimumSize = new Size(1280, 800);
            BackColor = Color.FromArgb(5, 5, 7);
            ForeColor = Color.FromArgb(244, 244, 246);
            Padding = new Padding(4);

            try {
                Icon appIcon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
                if (appIcon != null) Icon = appIcon;
            } catch (Exception ex) {
                LogHelper.Append(_logPath, "Window icon load skipped: " + ex.Message);
            }

            _webView = new WebView2();
            _webView.Dock = DockStyle.Fill;
            _webView.DefaultBackgroundColor = Color.FromArgb(5, 5, 7);
            _webView.CoreWebView2InitializationCompleted += OnCoreWebView2InitializationCompleted;

            _bootPanel = new Panel { Dock = DockStyle.Fill, BackColor = Color.FromArgb(5, 5, 7) };
            Panel accentBar = new Panel { Dock = DockStyle.Top, Height = 2, BackColor = Color.FromArgb(225, 29, 72) };
            _statusLabel = new Label {
                Dock = DockStyle.Fill,
                BackColor = Color.FromArgb(5, 5, 7),
                ForeColor = Color.FromArgb(244, 244, 246),
                Font = new Font("Segoe UI", 11F, FontStyle.Regular),
                TextAlign = ContentAlignment.MiddleCenter,
                Text = "GLADRON CORE \u2014 Starting native desktop runtime..."
            };

            MouseEventHandler splashDrag = delegate(object s, MouseEventArgs ev) {
                if (ev.Button == MouseButtons.Left) StartNativeDrag();
            };
            _bootPanel.MouseDown += splashDrag;
            _statusLabel.MouseDown += splashDrag;
            _bootPanel.Controls.Add(_statusLabel);
            _bootPanel.Controls.Add(accentBar);

            Controls.Add(_webView);
            Controls.Add(_bootPanel);
            _bootPanel.BringToFront();

            Load += delegate { UpdateMaximizedBounds(); };
            Resize += delegate { if (WindowState != FormWindowState.Minimized) UpdateMaximizedBounds(); };
        }

        protected override void OnHandleCreated(EventArgs e) {
            base.OnHandleCreated(e);
            try {
                int darkMode = 1;
                NativeMethods.DwmSetWindowAttribute(Handle, 20, ref darkMode, sizeof(int));
                int cornerPref = 2;
                NativeMethods.DwmSetWindowAttribute(Handle, 33, ref cornerPref, sizeof(int));
            } catch (Exception ex) {
                LogHelper.Append(_logPath, "DWM attribute setup skipped: " + ex.Message);
            }
        }

        protected override void OnShown(EventArgs e) {
            base.OnShown(e);
            UpdateMaximizedBounds();
            InitializeWebViewAsync();
            StartBackendSupervisor();
        }

        protected override void OnFormClosing(FormClosingEventArgs e) {
            if (!_closingStarted) {
                _closingStarted = true;
                TerminateBackendProcessTree();
                LogHelper.Append(_logPath, "GladronCore.exe shutdown complete");
            }
            base.OnFormClosing(e);
        }

        protected override void WndProc(ref Message m) {
            if (m.Msg == WmNchittest && WindowState == FormWindowState.Normal) {
                base.WndProc(ref m);
                if ((int)m.Result == 1) {
                    long lp = m.LParam.ToInt64();
                    Point pt = PointToClient(new Point(unchecked((short)(lp & 0xFFFF)), unchecked((short)((lp >> 16) & 0xFFFF))));
                    const int grip = 6;
                    bool left = pt.X <= grip, right = pt.X >= ClientSize.Width - grip;
                    bool top = pt.Y <= grip, bottom = pt.Y >= ClientSize.Height - grip;
                    if (top && left) { m.Result = (IntPtr)13; return; }
                    if (top && right) { m.Result = (IntPtr)14; return; }
                    if (bottom && left) { m.Result = (IntPtr)16; return; }
                    if (bottom && right) { m.Result = (IntPtr)17; return; }
                    if (left) { m.Result = (IntPtr)10; return; }
                    if (right) { m.Result = (IntPtr)11; return; }
                    if (top) { m.Result = (IntPtr)12; return; }
                    if (bottom) { m.Result = (IntPtr)15; return; }
                }
                return;
            }
            base.WndProc(ref m);
        }

        private void UpdateMaximizedBounds() {
            try {
                Rectangle wa = Screen.FromHandle(Handle).WorkingArea;
                if (MaximizedBounds != wa) MaximizedBounds = wa;
            } catch (Exception ex) {
                LogHelper.Append(_logPath, "MaximizedBounds update skipped: " + ex.Message);
            }
        }

        private void StartNativeDrag() {
            try {
                NativeMethods.ReleaseCapture();
                NativeMethods.SendMessage(Handle, WmNclbuttondown, (IntPtr)HtCaption, IntPtr.Zero);
            } catch (Exception ex) {
                LogHelper.Append(_logPath, "Window drag failed: " + ex.Message);
            }
        }

        private void ToggleMaximizeWindow() {
            WindowState = WindowState == FormWindowState.Maximized ? FormWindowState.Normal : FormWindowState.Maximized;
        }

        private void InitializeWebViewAsync() {
            string profileDir = Path.Combine(_repoRoot, ".gladron_brain", "webview_profile");
            try {
                if (!Directory.Exists(profileDir)) Directory.CreateDirectory(profileDir);
                TaskScheduler uiScheduler = TaskScheduler.FromCurrentSynchronizationContext();
                CoreWebView2Environment.CreateAsync(null, profileDir, null).ContinueWith(
                    delegate(Task<CoreWebView2Environment> envTask) {
                        if (IsDisposed || _closingStarted) return;
                        if (envTask.IsFaulted || envTask.IsCanceled) {
                            string msg = envTask.Exception != null ? envTask.Exception.GetBaseException().Message : "WebView2 environment creation canceled";
                            ShowBootError("Embedded Chromium failed to start: " + msg);
                            return;
                        }
                        _webView.EnsureCoreWebView2Async(envTask.Result);
                    },
                    uiScheduler
                );
            } catch (Exception ex) {
                ShowBootError("Embedded Chromium initialization error: " + ex.Message);
            }
        }

        private void OnCoreWebView2InitializationCompleted(object sender, CoreWebView2InitializationCompletedEventArgs e) {
            if (IsDisposed || _closingStarted) return;
            if (!e.IsSuccess || _webView.CoreWebView2 == null) {
                ShowBootError("Embedded Chromium init failed: " + (e.InitializationException != null ? e.InitializationException.Message : "unknown error"));
                return;
            }

            CoreWebView2 core = _webView.CoreWebView2;
            core.Settings.IsStatusBarEnabled = false;
            core.Settings.AreDefaultContextMenusEnabled = false;
            core.Settings.AreBrowserAcceleratorKeysEnabled = false;
            core.Settings.IsZoomControlEnabled = false;

            core.NewWindowRequested += delegate(object s, CoreWebView2NewWindowRequestedEventArgs ev) { ev.Handled = true; };
            core.WebMessageReceived += OnWebMessageReceived;
            core.NavigationCompleted += OnNavigationCompleted;

            TaskScheduler uiScheduler = TaskScheduler.FromCurrentSynchronizationContext();
            core.AddScriptToExecuteOnDocumentCreatedAsync(BridgeScript).ContinueWith(
                delegate(Task<string> scriptTask) {
                    if (IsDisposed || _closingStarted) return;
                    if (scriptTask.IsFaulted && scriptTask.Exception != null) {
                        LogHelper.Append(_logPath, "Bridge script error: " + scriptTask.Exception.GetBaseException().Message);
                    }
                    _coreReady = true;
                    TryNavigatePending();
                },
                uiScheduler
            );
        }

        private void OnWebMessageReceived(object sender, CoreWebView2WebMessageReceivedEventArgs e) {
            if (IsDisposed || _closingStarted) return;
            try {
                string raw = e.TryGetWebMessageAsString();
                if (string.IsNullOrEmpty(raw)) return;
                Dictionary<string, object> obj = new JavaScriptSerializer().DeserializeObject(raw) as Dictionary<string, object>;
                object cmdObj;
                if (obj == null || !obj.TryGetValue("cmd", out cmdObj)) return;
                string cmd = Convert.ToString(cmdObj);
                if (string.Equals(cmd, "plugin:window|minimize", StringComparison.Ordinal)) WindowState = FormWindowState.Minimized;
                else if (string.Equals(cmd, "plugin:window|toggle_maximize", StringComparison.Ordinal)) ToggleMaximizeWindow();
                else if (string.Equals(cmd, "plugin:window|close", StringComparison.Ordinal)) Close();
                else if (string.Equals(cmd, "plugin:window|start_dragging", StringComparison.Ordinal)) StartNativeDrag();
            } catch (Exception ex) {
                LogHelper.Append(_logPath, "WebMessage dispatch error: " + ex.Message);
            }
        }

        private void OnNavigationCompleted(object sender, CoreWebView2NavigationCompletedEventArgs e) {
            if (!_navigatedToPanel || IsDisposed) return;
            if (!e.IsSuccess) {
                LogHelper.Append(_logPath, "WebView2 navigation failed with status: " + e.WebErrorStatus);
                return;
            }
            _bootPanel.Visible = false;
            _webView.BringToFront();
            _webView.Focus();
        }

        private void TryNavigatePending() {
            if (!_coreReady || string.IsNullOrEmpty(_pendingUrl) || _navigatedToPanel || IsDisposed || _closingStarted || _webView.CoreWebView2 == null) return;
            _navigatedToPanel = true;
            LogHelper.Append(_logPath, "Navigating embedded WebView2 to " + LogHelper.SanitizeText(_pendingUrl));
            _webView.CoreWebView2.Navigate(_pendingUrl);
        }

        private void ShowBootError(string message) {
            LogHelper.Append(_logPath, "ERROR: " + message);
            if (IsDisposed) return;
            _statusLabel.ForeColor = Color.FromArgb(244, 63, 94);
            _statusLabel.Text = "GLADRON CORE \u2014 " + LogHelper.SanitizeText(message);
            _bootPanel.Visible = true;
            _bootPanel.BringToFront();
        }

        private void StartBackendSupervisor() {
            Thread worker = new Thread(delegate() {
                try {
                    Process proc = Program.SpawnBackendProcess(_repoRoot);
                    lock (_backendLock) {
                        if (_closingStarted) { TerminateSingleProcess(proc, _logPath); return; }
                        _backendProc = proc;
                    }
                    StdoutState stdoutState = Program.StartPipeReaders(proc, _logPath);
                    string handshakeError;
                    ReadyInfo ready = Program.WaitForReadyHandshake(stdoutState, _logPath, ReadyTimeoutSeconds, out handshakeError);
                    if (ready == null) {
                        PostToUi(delegate { ShowBootError(handshakeError ?? "Backend did not emit gladron.ready"); });
                        return;
                    }
                    LogHelper.Append(_logPath, string.Format(
                        "Backend ready (port={0}, health={1}, panel={2})",
                        string.IsNullOrEmpty(ready.Port) ? "unknown" : ready.Port,
                        string.IsNullOrEmpty(ready.HealthUrl) ? "unknown" : ready.HealthUrl,
                        LogHelper.SanitizeText(ready.PanelUrl)));
                    PostToUi(delegate { _pendingUrl = ready.PanelUrl; TryNavigatePending(); });
                } catch (Exception ex) {
                    PostToUi(delegate { ShowBootError("Failed starting Python backend: " + ex.Message); });
                }
            });
            worker.IsBackground = true;
            worker.Start();
        }

        private void PostToUi(Action action) {
            try {
                if (!IsDisposed && IsHandleCreated && !_closingStarted) BeginInvoke(action);
            } catch (Exception) {
            }
        }

        private void TerminateBackendProcessTree() {
            Process proc;
            lock (_backendLock) { proc = _backendProc; _backendProc = null; }
            TerminateSingleProcess(proc, _logPath);
        }

        private static void TerminateSingleProcess(Process proc, string logPath) {
            if (proc == null) return;
            try {
                if (proc.HasExited) {
                    LogHelper.Append(logPath, "Backend already exited with exit code " + proc.ExitCode);
                    return;
                }
                int pid = proc.Id;
                LogHelper.Append(logPath, "Stopping Python backend process tree (PID=" + pid + ")");
                try {
                    ProcessStartInfo tkPsi = new ProcessStartInfo {
                        FileName = "taskkill.exe",
                        Arguments = string.Format("/PID {0} /T /F", pid),
                        UseShellExecute = false,
                        CreateNoWindow = true
                    };
                    using (Process tk = Process.Start(tkPsi)) { if (tk != null) tk.WaitForExit(3000); }
                } catch (Exception ex) {
                    LogHelper.Append(logPath, "taskkill fallback: " + ex.Message);
                }
                if (!proc.HasExited) { proc.Kill(); proc.WaitForExit(3000); }
            } catch (Exception ex) {
                LogHelper.Append(logPath, "Backend termination error: " + ex.Message);
            } finally {
                proc.Dispose();
            }
        }
    }

    internal static class Program {
        private const string AppVersion = "0.1.0";
        private const string ExeName = "GladronCore.exe";
        private const string MutexName = @"Local\GladronCoreDesktopAppMutex";

        [STAThread]
        private static int Main(string[] args) {
            if (HasArg(args, "--verify-exe")) {
                Console.WriteLine("{\"exe\":\"" + ExeName + "\",\"status\":\"ok\",\"version\":\"" + AppVersion + "\"}");
                return 0;
            }
            try { NativeMethods.SetProcessDpiAwarenessContext((IntPtr)(-4)); } catch (Exception) { }
            AppDomain.CurrentDomain.AssemblyResolve += ResolveEmbeddedAssembly;

            string repoRoot = ResolveRepoRoot();
            if (string.IsNullOrEmpty(repoRoot)) {
                LogHelper.Append(FallbackLogPath(), "ERROR: Could not locate repository root containing backend/.venv/Scripts/python.exe");
                return 1;
            }

            string logPath = Path.Combine(repoRoot, "logs", "native-desktop.log");
            bool createdNew;
            using (Mutex instanceMutex = new Mutex(true, MutexName, out createdNew)) {
                if (!createdNew) { ActivateExistingWindow(logPath); return 0; }
                try {
                    EnsureWebView2LoaderDirectory(repoRoot);
                } catch (Exception ex) {
                    LogHelper.Append(logPath, "ERROR: Failed preparing WebView2Loader.dll: " + ex.Message);
                    return 1;
                }
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                int exitCode = RunDesktopHost(repoRoot, logPath);
                GC.KeepAlive(instanceMutex);
                return exitCode;
            }
        }

        [MethodImpl(MethodImplOptions.NoInlining)]
        private static int RunDesktopHost(string repoRoot, string logPath) {
            LogHelper.Append(logPath, string.Format("GladronCore.exe v{0} starting native WebView2 desktop host (repo_root={1})", AppVersion, repoRoot));
            using (GladronDesktopForm form = new GladronDesktopForm(repoRoot, logPath)) { Application.Run(form); }
            return 0;
        }

        private static Assembly ResolveEmbeddedAssembly(object sender, ResolveEventArgs args) {
            string simpleName = new AssemblyName(args.Name).Name;
            string resourceName = null;
            if (string.Equals(simpleName, "Microsoft.Web.WebView2.Core", StringComparison.OrdinalIgnoreCase)) {
                resourceName = "GladronCore.Microsoft.Web.WebView2.Core.dll";
            } else if (string.Equals(simpleName, "Microsoft.Web.WebView2.WinForms", StringComparison.OrdinalIgnoreCase)) {
                resourceName = "GladronCore.Microsoft.Web.WebView2.WinForms.dll";
            }
            if (resourceName == null) return null;
            byte[] raw = ReadEmbeddedResource(resourceName);
            return raw == null ? null : Assembly.Load(raw);
        }

        private static byte[] ReadEmbeddedResource(string resourceName) {
            using (Stream stream = Assembly.GetExecutingAssembly().GetManifestResourceStream(resourceName)) {
                if (stream == null) return null;
                using (MemoryStream ms = new MemoryStream()) { stream.CopyTo(ms); return ms.ToArray(); }
            }
        }

        private static void EnsureWebView2LoaderDirectory(string repoRoot) {
            string runtimeDir = Path.Combine(repoRoot, ".gladron_brain", "webview_runtime", "x64");
            if (!Directory.Exists(runtimeDir)) Directory.CreateDirectory(runtimeDir);
            string loaderPath = Path.Combine(runtimeDir, "WebView2Loader.dll");
            byte[] embedded = ReadEmbeddedResource("GladronCore.WebView2Loader.dll");
            if (embedded == null) throw new InvalidOperationException("Embedded resource GladronCore.WebView2Loader.dll missing");
            if (!File.Exists(loaderPath) || new FileInfo(loaderPath).Length != embedded.Length) File.WriteAllBytes(loaderPath, embedded);
            NativeMethods.SetDllDirectory(runtimeDir);
        }

        private static IntPtr FindPrimaryFormHandle(int targetPid) {
            IntPtr matched = IntPtr.Zero;
            NativeMethods.EnumWindows(delegate(IntPtr hWnd, IntPtr lParam) {
                uint pid;
                NativeMethods.GetWindowThreadProcessId(hWnd, out pid);
                if (pid == (uint)targetPid) {
                    StringBuilder sb = new StringBuilder(128);
                    NativeMethods.GetWindowText(hWnd, sb, sb.Capacity);
                    if (string.Equals(sb.ToString(), "Gladron Core", StringComparison.Ordinal)) {
                        matched = hWnd;
                        return false;
                    }
                }
                return true;
            }, IntPtr.Zero);
            return matched;
        }

        private static void ActivateExistingWindow(string logPath) {
            try {
                int currentPid = Process.GetCurrentProcess().Id;
                Process[] peers = Process.GetProcessesByName(Path.GetFileNameWithoutExtension(Application.ExecutablePath));
                for (int i = 0; i < peers.Length; i++) {
                    Process peer = peers[i];
                    try {
                        if (peer.Id == currentPid) continue;
                        IntPtr targetHwnd = FindPrimaryFormHandle(peer.Id);
                        if (targetHwnd == IntPtr.Zero) targetHwnd = peer.MainWindowHandle;
                        if (targetHwnd != IntPtr.Zero) {
                            NativeMethods.ShowWindow(targetHwnd, 9);
                            NativeMethods.SetForegroundWindow(targetHwnd);
                            LogHelper.Append(logPath, "Focused existing GladronCore desktop window");
                            break;
                        }
                    } finally { peer.Dispose(); }
                }
            } catch (Exception ex) {
                LogHelper.Append(logPath, "Single-instance focus failed: " + ex.Message);
            }
        }

        private static bool HasArg(string[] args, string target) {
            if (args == null) return false;
            for (int i = 0; i < args.Length; i++) if (string.Equals(args[i], target, StringComparison.Ordinal)) return true;
            return false;
        }

        private static string FallbackLogPath() {
            string baseDir = AppDomain.CurrentDomain.BaseDirectory;
            if (string.IsNullOrEmpty(baseDir)) baseDir = Environment.CurrentDirectory;
            return Path.Combine(string.IsNullOrEmpty(baseDir) ? "." : baseDir, "logs", "native-desktop.log");
        }

        private static string WalkUpForRoot(string startDir) {
            if (string.IsNullOrEmpty(startDir)) return null;
            try {
                DirectoryInfo current = new DirectoryInfo(startDir);
                while (current != null) {
                    if (File.Exists(Path.Combine(current.FullName, "backend", ".venv", "Scripts", "python.exe"))) return current.FullName;
                    current = current.Parent;
                }
            } catch (Exception) { }
            return null;
        }

        private static string ResolveRepoRoot() {
            string fromBase = WalkUpForRoot(AppDomain.CurrentDomain.BaseDirectory);
            return !string.IsNullOrEmpty(fromBase) ? fromBase : WalkUpForRoot(Environment.CurrentDirectory);
        }

        internal static Process SpawnBackendProcess(string repoRoot) {
            ProcessStartInfo psi = new ProcessStartInfo {
                FileName = Path.Combine(repoRoot, "backend", ".venv", "Scripts", "python.exe"),
                Arguments = "-m app.launcher --no-browser --no-tray --emit-ready-json",
                WorkingDirectory = Path.Combine(repoRoot, "backend"),
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardInput = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8,
                StandardErrorEncoding = Encoding.UTF8
            };
            psi.EnvironmentVariables["PYTHONUNBUFFERED"] = "1";
            Process proc = Process.Start(psi);
            if (proc == null) throw new InvalidOperationException("Process.Start returned null for Python backend");
            try { proc.StandardInput.Close(); } catch (Exception) { }
            return proc;
        }

        internal static StdoutState StartPipeReaders(Process backendProc, string logPath) {
            StdoutState state = new StdoutState();
            Thread stdoutThread = new Thread(delegate() {
                try {
                    string line;
                    while ((line = backendProc.StandardOutput.ReadLine()) != null) {
                        string trimmed = line.Trim();
                        if (trimmed.Length == 0) continue;
                        bool directLog;
                        lock (state.SyncRoot) {
                            directLog = state.HandshakeDone;
                            if (!directLog) { state.Lines.Enqueue(trimmed); Monitor.PulseAll(state.SyncRoot); }
                        }
                        if (directLog) LogHelper.Append(logPath, "[backend-stdout] " + trimmed);
                    }
                } catch (Exception ex) {
                    lock (state.SyncRoot) { state.ErrorMessage = "Failed reading backend stdout: " + ex.Message; }
                } finally {
                    lock (state.SyncRoot) { state.Closed = true; Monitor.PulseAll(state.SyncRoot); }
                }
            });
            stdoutThread.IsBackground = true;
            stdoutThread.Start();

            Thread stderrThread = new Thread(delegate() {
                try {
                    string line;
                    while ((line = backendProc.StandardError.ReadLine()) != null) {
                        string trimmed = line.Trim();
                        if (trimmed.Length > 0) LogHelper.Append(logPath, "[backend-stderr] " + trimmed);
                    }
                } catch (Exception ex) { LogHelper.Append(logPath, "Backend stderr read error: " + ex.Message); }
            });
            stderrThread.IsBackground = true;
            stderrThread.Start();
            return state;
        }

        private static ReadyInfo TryParseReadyLine(string line) {
            if (string.IsNullOrEmpty(line) || line[0] != '{') return null;
            try {
                Dictionary<string, object> obj = new JavaScriptSerializer().DeserializeObject(line) as Dictionary<string, object>;
                object eventVal, panelVal, healthVal, portVal;
                if (obj == null || !obj.TryGetValue("event", out eventVal) || !string.Equals(Convert.ToString(eventVal), "gladron.ready", StringComparison.Ordinal)) return null;
                if (!obj.TryGetValue("panel_url", out panelVal)) return null;
                string panelUrl = Convert.ToString(panelVal);
                Uri parsedUri;
                if (string.IsNullOrEmpty(panelUrl) || !Uri.TryCreate(panelUrl, UriKind.Absolute, out parsedUri)
                    || (!string.Equals(parsedUri.Scheme, "http", StringComparison.OrdinalIgnoreCase) && !string.Equals(parsedUri.Scheme, "https", StringComparison.OrdinalIgnoreCase))) return null;
                return new ReadyInfo {
                    PanelUrl = panelUrl,
                    HealthUrl = obj.TryGetValue("health_url", out healthVal) && healthVal != null ? Convert.ToString(healthVal) : null,
                    Port = obj.TryGetValue("port", out portVal) && portVal != null ? Convert.ToString(portVal) : null
                };
            } catch (Exception) { return null; }
        }

        internal static ReadyInfo WaitForReadyHandshake(StdoutState state, string logPath, int timeoutSeconds, out string errorMessage) {
            errorMessage = null;
            DateTime deadlineUtc = DateTime.UtcNow.AddSeconds(timeoutSeconds);
            while (true) {
                string nextLine;
                lock (state.SyncRoot) {
                    while (state.Lines.Count == 0) {
                        if (state.Closed) { errorMessage = state.ErrorMessage ?? "Backend stdout closed before gladron.ready"; return null; }
                        double remainingMs = (deadlineUtc - DateTime.UtcNow).TotalMilliseconds;
                        if (remainingMs <= 0) { errorMessage = "Timed out waiting 60s for gladron.ready handshake"; return null; }
                        Monitor.Wait(state.SyncRoot, remainingMs > 1000 ? 1000 : (int)Math.Ceiling(remainingMs));
                    }
                    nextLine = state.Lines.Dequeue();
                }
                ReadyInfo parsed = TryParseReadyLine(nextLine);
                if (parsed != null) {
                    lock (state.SyncRoot) {
                        state.HandshakeDone = true;
                        while (state.Lines.Count > 0) LogHelper.Append(logPath, "[backend-stdout] " + state.Lines.Dequeue());
                    }
                    return parsed;
                }
                LogHelper.Append(logPath, "[backend-stdout] " + nextLine);
            }
        }
    }
}
'@

$tempCsPath = [System.IO.Path]::Combine([System.IO.Path]::GetTempPath(), "gladron_core_webview2_$([System.Guid]::NewGuid().ToString('N')).cs")
try {
    [System.IO.File]::WriteAllText($tempCsPath, $csSource, (New-Object System.Text.UTF8Encoding($false)))
    & $cscExe `
        /nologo /target:winexe /optimize+ /platform:x64 `
        "/win32icon:$iconPath" `
        /reference:System.dll /reference:System.Core.dll /reference:System.Drawing.dll /reference:System.Windows.Forms.dll /reference:System.Web.Extensions.dll `
        "/reference:$wv2Core" "/reference:$wv2WinForms" `
        "/resource:$wv2Core,GladronCore.Microsoft.Web.WebView2.Core.dll" `
        "/resource:$wv2WinForms,GladronCore.Microsoft.Web.WebView2.WinForms.dll" `
        "/resource:$wv2Loader,GladronCore.WebView2Loader.dll" `
        "/out:$outputExe" `
        $tempCsPath
    if ($LASTEXITCODE -ne 0) { throw "csc.exe compilation failed with exit code $LASTEXITCODE" }
}
finally {
    if (Test-Path -LiteralPath $tempCsPath) { Remove-Item -LiteralPath $tempCsPath -Force -ErrorAction SilentlyContinue }
}

Write-Host '[4/4] Verifying GladronCore.exe (--verify-exe)...'
if (-not (Test-Path -LiteralPath $outputExe)) { throw "Expected output executable missing: $outputExe" }
$verifyJson = (& $outputExe --verify-exe | Out-String).Trim()
if ($LASTEXITCODE -ne 0) { throw "GladronCore.exe --verify-exe exited with code $LASTEXITCODE" }
if (-not ($verifyJson -match '"status":"ok"')) { throw "Unexpected --verify-exe output: $verifyJson" }
$exeInfo = Get-Item -LiteralPath $outputExe
Write-Host ("Verified --verify-exe: {0}" -f $verifyJson)
Write-Host ("Built GladronCore.exe at {0} ({1} bytes)" -f $exeInfo.FullName, $exeInfo.Length)
