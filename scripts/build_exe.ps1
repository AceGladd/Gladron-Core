[CmdletBinding()]
param(
    [switch]$AutoRestart,
    [switch]$NoLockWait
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$repoRoot = Split-Path -Parent $PSScriptRoot
$pythonExe = Join-Path $repoRoot 'backend\.venv\Scripts\python.exe'
$frontendDir = Join-Path $repoRoot 'frontend'
$distLiveDir = Join-Path $frontendDir 'dist'
$distStagingDir = Join-Path $frontendDir 'dist.staging'
$distBackupDir = Join-Path $frontendDir 'dist.prev'
$tauriDir = Join-Path $repoRoot 'src-tauri'
$iconPath = Join-Path $tauriDir 'icons\icon.ico'
$outputExe = Join-Path $repoRoot 'GladronCore.exe'
$stagingExe = Join-Path $repoRoot 'GladronCore.staging.exe'

if (-not (Test-Path -LiteralPath $pythonExe)) {
    throw "Python virtual environment executable not found: $pythonExe"
}

$buildMutexName = 'Local\GladronCoreBuildExeMutex'
$buildMutex = [System.Threading.Mutex]::new($false, $buildMutexName)
$acquiredBuildMutex = $false
try {
    try {
        $acquiredBuildMutex = $buildMutex.WaitOne(0)
    }
    catch [System.Threading.AbandonedMutexException] {
        $acquiredBuildMutex = $true
    }
    if (-not $acquiredBuildMutex) {
        throw "Another build_exe.ps1 run is already in progress (mutex=$buildMutexName)."
    }

Write-Host '[1/5] Staging Zed assets and generating Windows icon...'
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

Write-Host '[2/5] Building production frontend bundle into dist.staging...'
if (Test-Path -LiteralPath $distStagingDir) {
    Remove-Item -LiteralPath $distStagingDir -Recurse -Force -ErrorAction SilentlyContinue
}
$tscBin = Join-Path $frontendDir 'node_modules\.bin\tsc.cmd'
$viteBin = Join-Path $frontendDir 'node_modules\.bin\vite.cmd'
Push-Location -LiteralPath $frontendDir
try {
    if ((Test-Path -LiteralPath $tscBin) -and (Test-Path -LiteralPath $viteBin)) {
        & $tscBin --noEmit
        if ($LASTEXITCODE -ne 0) { throw "tsc --noEmit failed with exit code $LASTEXITCODE" }
        & $viteBin build --outDir dist.staging --emptyOutDir
        if ($LASTEXITCODE -ne 0) { throw "vite build failed with exit code $LASTEXITCODE" }
    }
    else {
        & npm run build -- --outDir dist.staging --emptyOutDir
        if ($LASTEXITCODE -ne 0) { throw "npm run build failed with exit code $LASTEXITCODE" }
    }
}
finally {
    Pop-Location
}
$distStagingIndex = Join-Path $distStagingDir 'index.html'
if (-not (Test-Path -LiteralPath $distStagingIndex)) { throw "Frontend staged production build missing entrypoint: $distStagingIndex" }

Write-Host '[3/5] Locating WebView2 assemblies and compiling GladronCore.exe...'
function Resolve-WebView2Assemblies {
    param([Parameter(Mandatory = $true)][string]$BaseDir)
    if (-not (Test-Path -LiteralPath $BaseDir)) { return $null }
    # Layout A: flat Visual Studio extension folder
    $flatCore = Join-Path $BaseDir 'Microsoft.Web.WebView2.Core.dll'
    $flatWinForms = Join-Path $BaseDir 'Microsoft.Web.WebView2.WinForms.dll'
    $flatLoader = Join-Path $BaseDir 'runtimes\win-x64\native\WebView2Loader.dll'
    if ((Test-Path -LiteralPath $flatCore) -and (Test-Path -LiteralPath $flatWinForms) -and (Test-Path -LiteralPath $flatLoader)) {
        return @{ Core = $flatCore; WinForms = $flatWinForms; Loader = $flatLoader }
    }
    # Layout B: NuGet package layout (lib/net462|net45 + runtimes/win-x64/native)
    $nugetLoader = Join-Path $BaseDir 'runtimes\win-x64\native\WebView2Loader.dll'
    if (Test-Path -LiteralPath $nugetLoader) {
        foreach ($tfm in @('lib\net462', 'lib\net45', 'lib\net461')) {
            $libDir = Join-Path $BaseDir $tfm
            $c = Join-Path $libDir 'Microsoft.Web.WebView2.Core.dll'
            $w = Join-Path $libDir 'Microsoft.Web.WebView2.WinForms.dll'
            if ((Test-Path -LiteralPath $c) -and (Test-Path -LiteralPath $w)) {
                return @{ Core = $c; WinForms = $w; Loader = $nugetLoader }
            }
        }
    }
    return $null
}

$wv2 = $null
# 1. Explicit override via environment variable (optional)
if ($env:GLADRON_WEBVIEW2_SDK_DIR) {
    $wv2 = Resolve-WebView2Assemblies -BaseDir $env:GLADRON_WEBVIEW2_SDK_DIR
}

# 2. Local NuGet package cache & Gladron build cache (newest version first)
if ($null -eq $wv2) {
    $cacheRoots = @()
    if ($env:USERPROFILE) {
        $cacheRoots += (Join-Path $env:USERPROFILE '.nuget\packages\microsoft.web.webview2')
    }
    if ($env:LOCALAPPDATA) {
        $cacheRoots += (Join-Path $env:LOCALAPPDATA 'Gladron\build-cache\webview2')
    }
    foreach ($cacheRoot in $cacheRoots) {
        if (-not (Test-Path -LiteralPath $cacheRoot)) { continue }
        $verDirs = @(Get-ChildItem -LiteralPath $cacheRoot -Directory -ErrorAction SilentlyContinue | Sort-Object Name -Descending)
        foreach ($vd in $verDirs) {
            $hit = Resolve-WebView2Assemblies -BaseDir $vd.FullName
            if ($null -ne $hit) { $wv2 = $hit; break }
        }
        if ($null -ne $wv2) { break }
    }
}

# 3. Visual Studio installations (both 64-bit and 32-bit Program Files)
if ($null -eq $wv2) {
    $vsRoots = @(
        'C:\Program Files\Microsoft Visual Studio\18\Community\Common7\IDE\CommonExtensions\Microsoft\ModelBuilder',
        'C:\Program Files\Microsoft Visual Studio',
        'C:\Program Files (x86)\Microsoft Visual Studio'
    )
    foreach ($vsRoot in $vsRoots) {
        if (-not (Test-Path -LiteralPath $vsRoot)) { continue }
        $direct = Resolve-WebView2Assemblies -BaseDir $vsRoot
        if ($null -ne $direct) { $wv2 = $direct; break }
        foreach ($hitFile in (Get-ChildItem -Path $vsRoot -Filter 'Microsoft.Web.WebView2.WinForms.dll' -Recurse -ErrorAction SilentlyContinue)) {
            $resolved = Resolve-WebView2Assemblies -BaseDir $hitFile.DirectoryName
            if ($null -ne $resolved) { $wv2 = $resolved; break }
        }
        if ($null -ne $wv2) { break }
    }
}

# 4. Portable fallback: fetch official Microsoft.Web.WebView2 NuGet package into %LOCALAPPDATA%\Gladron\build-cache
if ($null -eq $wv2) {
    $wv2Version = '1.0.2903.40'
    $cacheBase = if ($env:LOCALAPPDATA) {
        Join-Path $env:LOCALAPPDATA "Gladron\build-cache\webview2\$wv2Version"
    } else {
        Join-Path ([System.IO.Path]::GetTempPath()) "gladron-webview2-$wv2Version"
    }
    $nupkgUrl = "https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/$wv2Version/microsoft.web.webview2.$wv2Version.nupkg"
    $nupkgPath = Join-Path ([System.IO.Path]::GetTempPath()) "microsoft.web.webview2.$wv2Version.nupkg"
    Write-Host "WebView2 SDK not found locally; downloading official Microsoft.Web.WebView2 $wv2Version from NuGet..."
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri $nupkgUrl -OutFile $nupkgPath -UseBasicParsing -TimeoutSec 60
        if (Test-Path -LiteralPath $cacheBase) {
            Remove-Item -LiteralPath $cacheBase -Recurse -Force -ErrorAction SilentlyContinue
        }
        New-Item -ItemType Directory -Path $cacheBase -Force | Out-Null
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [System.IO.Compression.ZipFile]::ExtractToDirectory($nupkgPath, $cacheBase)
        $wv2 = Resolve-WebView2Assemblies -BaseDir $cacheBase
    }
    catch {
        throw "Could not locate or download Microsoft.Web.WebView2 SDK ($wv2Version): $($_.Exception.Message). Set GLADRON_WEBVIEW2_SDK_DIR or install Microsoft.Web.WebView2 NuGet package."
    }
    finally {
        if (Test-Path -LiteralPath $nupkgPath) {
            Remove-Item -LiteralPath $nupkgPath -Force -ErrorAction SilentlyContinue
        }
    }
}

if ($null -eq $wv2) {
    throw "Could not locate WebView2 assemblies (checked GLADRON_WEBVIEW2_SDK_DIR, NuGet cache, Visual Studio, and NuGet fallback)."
}

$wv2Core = [string]$wv2.Core
$wv2WinForms = [string]$wv2.WinForms
$wv2Loader = [string]$wv2.Loader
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
using System.Net;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

[assembly: AssemblyTitle("GladronCore")]
[assembly: AssemblyProduct("Gladron Core Desktop")]
[assembly: AssemblyVersion("2.0.0.0")]
[assembly: AssemblyFileVersion("2.0.0.0")]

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

    internal static class DpapiSessionStore {
        internal static string GetSessionPath() {
            string localAppData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            return Path.Combine(localAppData, "gladron_core", "desktop-session.dpapi");
        }

        internal static void Save(ReadyInfo ready, int backendPid, string logPath) {
            if (ready == null || string.IsNullOrEmpty(ready.PanelUrl)) return;
            try {
                string path = GetSessionPath();
                string parent = Path.GetDirectoryName(path);
                if (!string.IsNullOrEmpty(parent) && !Directory.Exists(parent)) Directory.CreateDirectory(parent);
                Dictionary<string, object> payload = new Dictionary<string, object>();
                payload["panel_url"] = ready.PanelUrl;
                payload["health_url"] = ready.HealthUrl ?? "";
                payload["port"] = ready.Port ?? "8420";
                payload["pid"] = backendPid;
                string json = new JavaScriptSerializer().Serialize(payload);
                byte[] encrypted = ProtectedData.Protect(Encoding.UTF8.GetBytes(json), null, DataProtectionScope.CurrentUser);
                File.WriteAllBytes(path, encrypted);
            } catch (Exception ex) {
                LogHelper.Append(logPath, "DPAPI session save skipped: " + ex.Message);
            }
        }

        internal static void Clear() {
            try {
                string path = GetSessionPath();
                if (File.Exists(path)) File.Delete(path);
            } catch (Exception) {
            }
        }

        internal static bool ProbeHealth(int port, out int activeTasks) {
            activeTasks = 0;
            if (port <= 0) return false;
            try {
                HttpWebRequest req = (HttpWebRequest)WebRequest.Create(string.Format("http://127.0.0.1:{0}/api/health?details=1", port));
                req.Method = "GET";
                req.Timeout = 800;
                req.ReadWriteTimeout = 800;
                using (HttpWebResponse resp = (HttpWebResponse)req.GetResponse()) {
                    if (resp.StatusCode != HttpStatusCode.OK) return false;
                    using (Stream stream = resp.GetResponseStream())
                    using (StreamReader reader = new StreamReader(stream, Encoding.UTF8)) {
                        string body = reader.ReadToEnd();
                        Dictionary<string, object> obj = new JavaScriptSerializer().DeserializeObject(body) as Dictionary<string, object>;
                        if (obj == null) return false;
                        object statusObj;
                        if (!obj.TryGetValue("status", out statusObj) || !string.Equals(Convert.ToString(statusObj), "ok", StringComparison.OrdinalIgnoreCase)) return false;
                        object activeObj;
                        if (obj.TryGetValue("active_tasks", out activeObj) && activeObj != null) {
                            int parsed;
                            if (int.TryParse(Convert.ToString(activeObj), out parsed) && parsed >= 0) activeTasks = parsed;
                        }
                        return true;
                    }
                }
            } catch (Exception) {
                return false;
            }
        }

        internal static ReadyInfo TryLoadLiveSession(string logPath, out int backendPid) {
            backendPid = -1;
            string path = GetSessionPath();
            if (!File.Exists(path)) return null;
            try {
                byte[] encrypted = File.ReadAllBytes(path);
                byte[] decrypted = ProtectedData.Unprotect(encrypted, null, DataProtectionScope.CurrentUser);
                string json = Encoding.UTF8.GetString(decrypted);
                Dictionary<string, object> obj = new JavaScriptSerializer().DeserializeObject(json) as Dictionary<string, object>;
                if (obj == null) return null;
                object panelObj, healthObj, portObj, pidObj;
                if (!obj.TryGetValue("panel_url", out panelObj) || panelObj == null) return null;
                string panelUrl = Convert.ToString(panelObj);
                string portStr = obj.TryGetValue("port", out portObj) && portObj != null ? Convert.ToString(portObj) : "8420";
                int portNum;
                if (!int.TryParse(portStr, out portNum) || portNum <= 0) portNum = 8420;
                int activeTasks;
                if (!ProbeHealth(portNum, out activeTasks)) {
                    Clear();
                    return null;
                }
                if (obj.TryGetValue("pid", out pidObj) && pidObj != null) int.TryParse(Convert.ToString(pidObj), out backendPid);
                string healthUrl = obj.TryGetValue("health_url", out healthObj) && healthObj != null ? Convert.ToString(healthObj) : string.Format("http://127.0.0.1:{0}/api/health", portNum);
                LogHelper.Append(logPath, string.Format("Found live detached backend on port {0} (active_tasks={1})", portNum, activeTasks));
                return new ReadyInfo { PanelUrl = panelUrl, HealthUrl = healthUrl, Port = portNum.ToString() };
            } catch (Exception ex) {
                LogHelper.Append(logPath, "Stale DPAPI session ignored: " + ex.Message);
                Clear();
                return null;
            }
        }
    }

    internal sealed class GladronDesktopForm : Form {
        private const int WmNchittest = 0x0084;
        private const int WmNclbuttondown = 0x00A1;
        private const int HtCaption = 2;
        private const int ReadyTimeoutSeconds = 60;
        internal const string RestoreEventName = @"Local\GladronCoreDesktopRestoreEvent";
        internal const string ShutdownEventName = @"Local\GladronCoreDesktopShutdownEvent";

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
            "window.addEventListener('error',function(e){if(window.chrome&&window.chrome.webview){window.chrome.webview.postMessage(JSON.stringify({cmd:'gladron|error',args:{msg:String(e&&e.message||'window.error')}}));}});" +
            "window.addEventListener('unhandledrejection',function(e){if(window.chrome&&window.chrome.webview){window.chrome.webview.postMessage(JSON.stringify({cmd:'gladron|error',args:{msg:String(e&&e.reason||'unhandledrejection')}}));}});" +
            "})();";

        private readonly string _repoRoot;
        private readonly string _logPath;
        private readonly bool _devToolsEnabled;
        private readonly object _backendLock = new object();
        private readonly WebView2 _webView;
        private readonly Panel _bootPanel;
        private readonly Label _statusLabel;
        private readonly NotifyIcon _trayIcon;
        private readonly EventWaitHandle _restoreEvent;
        private readonly EventWaitHandle _shutdownEvent;
        private readonly ManualResetEventSlim _exitSignal = new ManualResetEventSlim(false);

        private Process _backendProc;
        private int _attachedBackendPid = -1;
        private int _activePort = 8420;
        private bool _coreReady;
        private bool _navigatedToPanel;
        private bool _closingStarted;
        private bool _allowWindowClose;
        private bool _forceExit;
        private bool _stopBackendOnQuit = true;
        private bool _trayHintShown;
        private string _pendingUrl;

        internal GladronDesktopForm(string repoRoot, string logPath, bool devToolsEnabled) {
            _repoRoot = repoRoot;
            _logPath = logPath;
            _devToolsEnabled = devToolsEnabled;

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

            TableLayoutPanel splashCenter = new TableLayoutPanel {
                Dock = DockStyle.Fill,
                BackColor = Color.FromArgb(5, 5, 7),
                ColumnCount = 1,
                RowCount = 1,
                Margin = new Padding(0),
                Padding = new Padding(0)
            };
            splashCenter.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100F));
            splashCenter.RowStyles.Add(new RowStyle(SizeType.Percent, 100F));

            PictureBox splashLogoBox = new PictureBox {
                Size = new Size(128, 128),
                SizeMode = PictureBoxSizeMode.Zoom,
                BackColor = Color.Transparent,
                Anchor = AnchorStyles.None,
                Margin = new Padding(0)
            };
            Image loadedLogo = LoadSplashLogoImage(_repoRoot, _logPath);
            if (loadedLogo != null) {
                splashLogoBox.Image = loadedLogo;
            }

            _statusLabel = new Label {
                Dock = DockStyle.Bottom,
                Height = 48,
                BackColor = Color.Transparent,
                ForeColor = Color.FromArgb(244, 63, 94),
                Font = new Font("Segoe UI", 10F, FontStyle.Regular),
                TextAlign = ContentAlignment.MiddleCenter,
                Padding = new Padding(24, 0, 24, 16),
                Text = "",
                Visible = false
            };

            splashCenter.Controls.Add(splashLogoBox, 0, 0);

            MouseEventHandler splashDrag = delegate(object s, MouseEventArgs ev) {
                if (ev.Button == MouseButtons.Left) StartNativeDrag();
            };
            _bootPanel.MouseDown += splashDrag;
            splashCenter.MouseDown += splashDrag;
            splashLogoBox.MouseDown += splashDrag;
            _statusLabel.MouseDown += splashDrag;
            _bootPanel.Controls.Add(splashCenter);
            _bootPanel.Controls.Add(_statusLabel);
            _bootPanel.Controls.Add(accentBar);

            Controls.Add(_webView);
            Controls.Add(_bootPanel);
            _bootPanel.BringToFront();

            Load += delegate { UpdateMaximizedBounds(); };
            Resize += delegate { if (WindowState != FormWindowState.Minimized) UpdateMaximizedBounds(); };

            _restoreEvent = new EventWaitHandle(false, EventResetMode.AutoReset, RestoreEventName);
            _shutdownEvent = new EventWaitHandle(false, EventResetMode.AutoReset, ShutdownEventName);
            try { _shutdownEvent.Reset(); } catch (Exception) { }
            Thread signalThread = new Thread(delegate() {
                try {
                    WaitHandle[] handles = new WaitHandle[] { _restoreEvent, _shutdownEvent, _exitSignal.WaitHandle };
                    while (!_exitSignal.IsSet) {
                        int idx = WaitHandle.WaitAny(handles);
                        if (idx == 0) PostToUi(RestoreFromTray);
                        else if (idx == 1) PostToUi(RequestImmediateSelfUpdateShutdown);
                        else break;
                    }
                } catch (Exception) {
                }
            });
            signalThread.IsBackground = true;
            signalThread.Start();

            ContextMenuStrip trayMenu = new ContextMenuStrip();
            ToolStripMenuItem openItem = new ToolStripMenuItem("Open Gladron Core");
            openItem.Click += delegate { RestoreFromTray(); };
            ToolStripMenuItem quitItem = new ToolStripMenuItem("Quit & Stop Background");
            quitItem.Click += delegate { RequestExplicitQuit(); };
            trayMenu.Items.Add(openItem);
            trayMenu.Items.Add(quitItem);

            _trayIcon = new NotifyIcon {
                Icon = Icon ?? SystemIcons.Application,
                Text = "Gladron Core",
                ContextMenuStrip = trayMenu,
                Visible = true
            };
            _trayIcon.MouseClick += delegate(object sender, MouseEventArgs e) {
                if (e.Button == MouseButtons.Left) RestoreFromTray();
            };
            _trayIcon.DoubleClick += delegate { RestoreFromTray(); };
        }

        private void RestoreFromTray() {
            if (IsDisposed || _closingStarted) return;
            ShowInTaskbar = true;
            if (!Visible) Show();
            if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal;
            BringToFront();
            Activate();
            NativeMethods.SetForegroundWindow(Handle);
        }

        private void RequestExplicitQuit() {
            int activeTasks;
            bool healthy = DpapiSessionStore.ProbeHealth(_activePort, out activeTasks);
            if (healthy && activeTasks > 0) {
                DialogResult res = MessageBox.Show(
                    this,
                    string.Format("Gladron Core has {0} active background task(s) running.\n\nClick YES to stop background automation and quit.\nClick NO to close only the window and keep background tasks alive.", activeTasks),
                    "Gladron Core — Active Automation",
                    MessageBoxButtons.YesNoCancel,
                    MessageBoxIcon.Question
                );
                if (res == DialogResult.Cancel) {
                    RestoreFromTray();
                    return;
                }
                _stopBackendOnQuit = (res == DialogResult.Yes);
                _forceExit = (res == DialogResult.Yes);
            } else {
                _stopBackendOnQuit = true;
                _forceExit = false;
            }
            _allowWindowClose = true;
            Close();
        }

        private void RequestImmediateSelfUpdateShutdown() {
            if (IsDisposed || _closingStarted) return;
            _stopBackendOnQuit = true;
            _forceExit = true;
            _allowWindowClose = true;
            LogHelper.Append(_logPath, "External shutdown signal received; stopping GladronCore.exe and backend gracefully");
            Close();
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
            if (e.CloseReason == CloseReason.UserClosing && !_allowWindowClose && !_forceExit) {
                e.Cancel = true;
                ShowInTaskbar = false;
                Hide();
                if (!_trayHintShown) {
                    _trayHintShown = true;
                    _trayIcon.ShowBalloonTip(3000, "Gladron Core Running", "Running in the background. Click the tray icon to reopen.", ToolTipIcon.Info);
                }
                LogHelper.Append(_logPath, "Window hidden to tray; keeping backend and WebView2 warm in background");
                return;
            }

            if (!_closingStarted) {
                _closingStarted = true;
                _exitSignal.Set();
                DisposeWebViewSafely();
                if (_stopBackendOnQuit) {
                    int remainingTasks;
                    if (!_forceExit && DpapiSessionStore.ProbeHealth(_activePort, out remainingTasks) && remainingTasks > 0) {
                        LogHelper.Append(_logPath, "UI exiting while active_tasks=" + remainingTasks + "; leaving detached backend alive");
                    } else {
                        TerminateBackendProcessTree();
                        DpapiSessionStore.Clear();
                    }
                } else {
                    LogHelper.Append(_logPath, "UI exited by user choice while detached backend remains alive");
                }
                try { _trayIcon.Visible = false; _trayIcon.Dispose(); } catch (Exception) { }
                try { _restoreEvent.Dispose(); } catch (Exception) { }
                try { _shutdownEvent.Dispose(); } catch (Exception) { }
                LogHelper.Append(_logPath, "GladronCore.exe shutdown complete");
            }
            base.OnFormClosing(e);
        }

        private void DisposeWebViewSafely() {
            try {
                if (_webView != null && !_webView.IsDisposed) {
                    try {
                        if (_webView.CoreWebView2 != null) {
                            _webView.CoreWebView2.Stop();
                        }
                    } catch (Exception) { }
                    try { Controls.Remove(_webView); } catch (Exception) { }
                    _webView.Dispose();
                }
            } catch (Exception ex) {
                LogHelper.Append(_logPath, "WebView2 disposal warning: " + ex.Message);
            }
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
            core.Settings.AreDefaultContextMenusEnabled = _devToolsEnabled;
            core.Settings.AreDevToolsEnabled = _devToolsEnabled;
            core.Settings.AreBrowserAcceleratorKeysEnabled = false;
            core.Settings.IsZoomControlEnabled = false;
            core.Settings.IsGeneralAutofillEnabled = false;
            core.Settings.IsPasswordAutosaveEnabled = false;

            core.NewWindowRequested += delegate(object s, CoreWebView2NewWindowRequestedEventArgs ev) { ev.Handled = true; };
            core.ProcessFailed += delegate(object s, CoreWebView2ProcessFailedEventArgs ev) {
                LogHelper.Append(_logPath, "WebView2 ProcessFailed: kind=" + ev.ProcessFailedKind + ", reason=" + ev.Reason);
                PostToUi(delegate { ShowBootError("Embedded Chromium crashed (" + ev.ProcessFailedKind + ")"); });
            };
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
                else if (string.Equals(cmd, "gladron|error", StringComparison.Ordinal)) LogHelper.Append(_logPath, "[webview-error] " + raw);
            } catch (Exception ex) {
                LogHelper.Append(_logPath, "WebMessage dispatch error: " + ex.Message);
            }
        }

        private void OnNavigationCompleted(object sender, CoreWebView2NavigationCompletedEventArgs e) {
            if (!e.IsSuccess) {
                LogHelper.Append(_logPath, "WebView2 navigation failed with status: " + e.WebErrorStatus);
                return;
            }
            if (!_navigatedToPanel || IsDisposed) return;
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

        private static Image LoadSplashLogoImage(string repoRoot, string logPath) {
            try {
                using (Stream resStream = Assembly.GetExecutingAssembly().GetManifestResourceStream("GladronCore.logo.png")) {
                    if (resStream != null) {
                        using (MemoryStream copy = new MemoryStream()) {
                            resStream.CopyTo(copy);
                            copy.Position = 0;
                            using (Image tmp = Image.FromStream(copy)) {
                                return new Bitmap(tmp);
                            }
                        }
                    }
                }
            } catch (Exception ex) {
                LogHelper.Append(logPath, "Splash embedded logo load skipped: " + ex.Message);
            }
            try {
                if (!string.IsNullOrEmpty(repoRoot)) {
                    string diskPath = Path.Combine(repoRoot, "gladron_core_logo.png");
                    if (File.Exists(diskPath)) {
                        using (Image tmp = Image.FromFile(diskPath)) {
                            return new Bitmap(tmp);
                        }
                    }
                }
            } catch (Exception ex) {
                LogHelper.Append(logPath, "Splash disk logo load skipped: " + ex.Message);
            }
            return null;
        }

        private void ShowBootError(string message) {
            LogHelper.Append(_logPath, "ERROR: " + message);
            if (IsDisposed) return;
            _statusLabel.ForeColor = Color.FromArgb(244, 63, 94);
            _statusLabel.Text = LogHelper.SanitizeText(message);
            _statusLabel.Visible = true;
            _bootPanel.Visible = true;
            _bootPanel.BringToFront();
        }

        private void StartBackendSupervisor() {
            Thread worker = new Thread(delegate() {
                try {
                    int existingPid;
                    ReadyInfo liveReady = DpapiSessionStore.TryLoadLiveSession(_logPath, out existingPid);
                    if (liveReady != null) {
                        int parsedPort;
                        if (int.TryParse(liveReady.Port, out parsedPort) && parsedPort > 0) _activePort = parsedPort;
                        _attachedBackendPid = existingPid;
                        LogHelper.Append(_logPath, string.Format("Re-attached to running backend (port={0}, pid={1})", _activePort, existingPid));
                        PostToUi(delegate { _pendingUrl = liveReady.PanelUrl; TryNavigatePending(); });
                        return;
                    }

                    Process proc = Program.SpawnBackendProcess(_repoRoot);
                    lock (_backendLock) {
                        if (_closingStarted) { TerminateSingleProcess(proc, _logPath); return; }
                        _backendProc = proc;
                        _attachedBackendPid = proc.Id;
                    }
                    StdoutState stdoutState = Program.StartPipeReaders(proc, _logPath);
                    string handshakeError;
                    ReadyInfo ready = Program.WaitForReadyHandshake(stdoutState, _logPath, ReadyTimeoutSeconds, out handshakeError);
                    if (_closingStarted) return;
                    if (ready == null) {
                        PostToUi(delegate { ShowBootError(handshakeError ?? "Backend did not emit gladron.ready"); });
                        return;
                    }
                    int readyPort;
                    if (!string.IsNullOrEmpty(ready.Port) && int.TryParse(ready.Port, out readyPort) && readyPort > 0) _activePort = readyPort;
                    DpapiSessionStore.Save(ready, proc.Id, _logPath);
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
            int pidFallback;
            lock (_backendLock) {
                proc = _backendProc;
                _backendProc = null;
                pidFallback = _attachedBackendPid;
                _attachedBackendPid = -1;
            }
            if (proc != null) {
                TerminateSingleProcess(proc, _logPath);
                return;
            }
            if (pidFallback > 0) {
                try {
                    Process detachedProc = Process.GetProcessById(pidFallback);
                    if (detachedProc.ProcessName.StartsWith("python", StringComparison.OrdinalIgnoreCase)) {
                        TerminateSingleProcess(detachedProc, _logPath);
                    } else {
                        detachedProc.Dispose();
                    }
                } catch (Exception) {
                }
            }
        }

        private static void TerminateSingleProcess(Process proc, string logPath) {
            if (proc == null) return;
            try {
                if (proc.HasExited) {
                    LogHelper.Append(logPath, "Backend already exited with exit code " + proc.ExitCode);
                    return;
                }
                int pid = proc.Id;
                LogHelper.Append(logPath, "Requesting graceful shutdown for Python backend (PID=" + pid + ")");
                try { proc.StandardInput.WriteLine("shutdown"); proc.StandardInput.Flush(); } catch (Exception) { }
                try { proc.StandardInput.Close(); } catch (Exception) { }
                if (proc.WaitForExit(15000)) {
                    LogHelper.Append(logPath, "Backend exited gracefully with exit code " + proc.ExitCode);
                    return;
                }
                LogHelper.Append(logPath, "Graceful shutdown timed out; killing process tree (PID=" + pid + ")");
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
        private const string AppVersion = "2.0.0";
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
                bool devToolsEnabled = HasArg(args, "--dev-tools");
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                int exitCode = RunDesktopHost(repoRoot, logPath, devToolsEnabled);
                GC.KeepAlive(instanceMutex);
                return exitCode;
            }
        }

        [MethodImpl(MethodImplOptions.NoInlining)]
        private static int RunDesktopHost(string repoRoot, string logPath, bool devToolsEnabled) {
            LogHelper.Append(logPath, string.Format("GladronCore.exe v{0} starting native WebView2 desktop host (repo_root={1}, dev_tools={2})", AppVersion, repoRoot, devToolsEnabled));
            using (GladronDesktopForm form = new GladronDesktopForm(repoRoot, logPath, devToolsEnabled)) { Application.Run(form); }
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
                try {
                    using (EventWaitHandle restoreEvt = EventWaitHandle.OpenExisting(GladronDesktopForm.RestoreEventName)) {
                        restoreEvt.Set();
                        LogHelper.Append(logPath, "Signalled existing GladronCore window to restore from tray");
                    }
                } catch (Exception) {
                }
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
                Arguments = "-m app.launcher --no-browser --no-tray --emit-ready-json --stdin-control",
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

function Test-ExeUnlocked {
    param([Parameter(Mandatory = $true)][string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) { return $true }
    try {
        $fs = [System.IO.File]::Open(
            $Path,
            [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::ReadWrite,
            [System.IO.FileShare]::None
        )
        $fs.Dispose()
        return $true
    } catch {
        return $false
    }
}

function Get-RepoBackendProcesses {
    param([Parameter(Mandatory = $true)][string]$RepoRoot)
    $prefix = (Join-Path $RepoRoot 'backend').ToLowerInvariant()
    $all = @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'" -ErrorAction SilentlyContinue)
    $hits = @()
    foreach ($p in $all) {
        if ($null -eq $p) { continue }
        $cmdLine = [string]$p.CommandLine
        $exePath = [string]$p.ExecutablePath
        if ($cmdLine -and ($cmdLine.ToLowerInvariant().Contains('app.launcher')) -and $exePath -and ($exePath.ToLowerInvariant().StartsWith($prefix))) {
            $hits += $p
        }
    }
    return $hits
}

function Get-BoundPortsForPids {
    param([AllowEmptyCollection()][int[]]$Pids = @())
    $ports = @()
    if (-not $Pids -or $Pids.Count -eq 0) { return $ports }
    try {
        $conns = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | Where-Object { $Pids -contains [int]$_.OwningProcess })
        foreach ($c in $conns) {
            if ($null -eq $c) { continue }
            if ($c.LocalPort -and ($ports -notcontains [int]$c.LocalPort)) {
                $ports += [int]$c.LocalPort
            }
        }
    } catch {
    }
    return $ports
}

function Test-PortsReleased {
    param([AllowEmptyCollection()][int[]]$Ports = @())
    if (-not $Ports -or $Ports.Count -eq 0) { return $true }
    try {
        $listening = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue)
        foreach ($port in $Ports) {
            foreach ($conn in $listening) {
                if ($null -eq $conn) { continue }
                if ([int]$conn.LocalPort -eq [int]$port) {
                    return $false
                }
            }
        }
        return $true
    } catch {
        return $true
    }
}

function Send-GladronGracefulShutdown {
    param(
        [Parameter(Mandatory = $true)][string]$RepoRoot,
        [AllowEmptyCollection()][System.Diagnostics.Process[]]$RunningProcesses = @()
    )
    try {
        $shutdownEvt = $null
        if ([System.Threading.EventWaitHandle]::TryOpenExisting('Local\GladronCoreDesktopShutdownEvent', [ref]$shutdownEvt)) {
            try {
                $null = $shutdownEvt.Set()
            } finally {
                $shutdownEvt.Dispose()
            }
        }
    } catch {
    }
    foreach ($proc in @($RunningProcesses)) {
        if ($null -eq $proc) { continue }
        try {
            if (-not $proc.HasExited -and $proc.MainWindowHandle -ne [IntPtr]::Zero) {
                $null = $proc.CloseMainWindow()
            }
        } catch {
        }
    }
}

if (Test-Path -LiteralPath $stagingExe) {
    Remove-Item -LiteralPath $stagingExe -Force -ErrorAction SilentlyContinue
}

$logoPath = Join-Path $repoRoot 'gladron_core_logo.png'
$tempCsPath = [System.IO.Path]::Combine([System.IO.Path]::GetTempPath(), "gladron_core_webview2_$([System.Guid]::NewGuid().ToString('N')).cs")
try {
    [System.IO.File]::WriteAllText($tempCsPath, $csSource, (New-Object System.Text.UTF8Encoding($false)))
    $cscArgs = @(
        '/nologo', '/target:winexe', '/optimize+', '/platform:x64',
        "/win32icon:$iconPath",
        '/reference:System.dll', '/reference:System.Core.dll', '/reference:System.Drawing.dll', '/reference:System.Security.dll', '/reference:System.Windows.Forms.dll', '/reference:System.Web.Extensions.dll',
        "/reference:$wv2Core", "/reference:$wv2WinForms",
        "/resource:$wv2Core,GladronCore.Microsoft.Web.WebView2.Core.dll",
        "/resource:$wv2WinForms,GladronCore.Microsoft.Web.WebView2.WinForms.dll",
        "/resource:$wv2Loader,GladronCore.WebView2Loader.dll"
    )
    if (Test-Path -LiteralPath $logoPath) {
        $cscArgs += "/resource:$logoPath,GladronCore.logo.png"
    }
    $cscArgs += @("/out:$stagingExe", $tempCsPath)
    & $cscExe @cscArgs
    if ($LASTEXITCODE -ne 0) { throw "csc.exe compilation failed with exit code $LASTEXITCODE" }
}
finally {
    if (Test-Path -LiteralPath $tempCsPath) { Remove-Item -LiteralPath $tempCsPath -Force -ErrorAction SilentlyContinue }
}

Write-Host '[4/5] Verifying staged binary (GladronCore.staging.exe --verify-exe)...'
if (-not (Test-Path -LiteralPath $stagingExe)) { throw "Expected staged executable missing: $stagingExe" }
$stageVerifyJson = (& $stagingExe --verify-exe | Out-String).Trim()
if ($LASTEXITCODE -ne 0) {
    Remove-Item -LiteralPath $stagingExe -Force -ErrorAction SilentlyContinue
    throw "GladronCore.staging.exe --verify-exe exited with code $LASTEXITCODE"
}
if (-not ($stageVerifyJson -match '"status":"ok"')) {
    Remove-Item -LiteralPath $stagingExe -Force -ErrorAction SilentlyContinue
    throw "Unexpected GladronCore.staging.exe --verify-exe output: $stageVerifyJson"
}
Write-Host ("Verified staging binary (--verify-exe): {0}" -f $stageVerifyJson)

$runningGladron = @(Get-Process -Name 'GladronCore' -ErrorAction SilentlyContinue)
$backendProcs = @(Get-RepoBackendProcesses -RepoRoot $repoRoot)
$wasGladronRunning = ($runningGladron.Count -gt 0)
$wasBackendRunning = ($backendProcs.Count -gt 0)
$backendPids = @()
foreach ($bp in $backendProcs) {
    if ($null -ne $bp) {
        $backendPids += [int]$bp.ProcessId
    }
}
$trackedPorts = @(Get-BoundPortsForPids -Pids $backendPids)

if ($wasGladronRunning -or ($AutoRestart -and $wasBackendRunning) -or (-not (Test-ExeUnlocked -Path $outputExe))) {
    if (-not $AutoRestart) {
        if ($NoLockWait) {
            Remove-Item -LiteralPath $stagingExe -Force -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath $distStagingDir -Recurse -Force -ErrorAction SilentlyContinue
            throw "GladronCore.exe is currently running or locked and -NoLockWait was passed without -AutoRestart. Close GladronCore.exe or re-run with -AutoRestart."
        }
        Write-Host 'Waiting up to 15s for existing GladronCore.exe lock to release...'
        $waitDeadline = [DateTime]::UtcNow.AddSeconds(15)
        while ([DateTime]::UtcNow -lt $waitDeadline) {
            $stillProc = @(Get-Process -Name 'GladronCore' -ErrorAction SilentlyContinue)
            if ($stillProc.Count -eq 0 -and (Test-ExeUnlocked -Path $outputExe)) {
                break
            }
            Start-Sleep -Milliseconds 250
        }
        $stillProc = @(Get-Process -Name 'GladronCore' -ErrorAction SilentlyContinue)
        if ($stillProc.Count -gt 0 -or -not (Test-ExeUnlocked -Path $outputExe)) {
            Remove-Item -LiteralPath $stagingExe -Force -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath $distStagingDir -Recurse -Force -ErrorAction SilentlyContinue
            throw "GladronCore.exe is still running or locked after 15s. Close GladronCore.exe or re-run with -AutoRestart."
        }
    }
    else {
        Write-Host 'Stopping running GladronCore processes gracefully for binary swap...'
        Send-GladronGracefulShutdown -RepoRoot $repoRoot -RunningProcesses $runningGladron

        $graceDeadline = [DateTime]::UtcNow.AddSeconds(15)
        $released = $false
        while ([DateTime]::UtcNow -lt $graceDeadline) {
            $remUi = @(Get-Process -Name 'GladronCore' -ErrorAction SilentlyContinue)
            $remBackend = @(Get-RepoBackendProcesses -RepoRoot $repoRoot)
            $exeFree = Test-ExeUnlocked -Path $outputExe
            $portsFree = Test-PortsReleased -Ports $trackedPorts
            if ($remUi.Count -eq 0 -and $remBackend.Count -eq 0 -and $exeFree -and $portsFree) {
                $released = $true
                break
            }
            Start-Sleep -Milliseconds 250
        }

        if (-not $released) {
            Write-Host 'Graceful 15s timeout elapsed; forcing remaining GladronCore/backend processes closed...'
            foreach ($proc in @(Get-Process -Name 'GladronCore' -ErrorAction SilentlyContinue)) {
                try { Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue } catch {}
            }
            foreach ($bp in @(Get-RepoBackendProcesses -RepoRoot $repoRoot)) {
                try { Stop-Process -Id ([int]$bp.ProcessId) -Force -ErrorAction SilentlyContinue } catch {}
            }
            $forceDeadline = [DateTime]::UtcNow.AddSeconds(5)
            while ([DateTime]::UtcNow -lt $forceDeadline) {
                if ((Test-ExeUnlocked -Path $outputExe) -and (Test-PortsReleased -Ports $trackedPorts)) {
                    $released = $true
                    break
                }
                Start-Sleep -Milliseconds 200
            }
            if (-not (Test-ExeUnlocked -Path $outputExe)) {
                throw "GladronCore.exe file lock remained held after forced termination; staged build preserved at $stagingExe"
            }
        }
    }
}

Write-Host '[5/5] Swapping staged frontend bundle & binary -> GladronCore.exe and verifying...'
if (Test-Path -LiteralPath $distBackupDir) {
    Remove-Item -LiteralPath $distBackupDir -Recurse -Force -ErrorAction SilentlyContinue
}
if (Test-Path -LiteralPath $distLiveDir) {
    Move-Item -LiteralPath $distLiveDir -Destination $distBackupDir -Force
}
try {
    Move-Item -LiteralPath $distStagingDir -Destination $distLiveDir -Force
    if (-not (Test-Path -LiteralPath (Join-Path $distLiveDir 'index.html'))) {
        throw "Swapped frontend dist missing entrypoint: $distLiveDir\index.html"
    }
    if (Test-Path -LiteralPath $distBackupDir) {
        Remove-Item -LiteralPath $distBackupDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
catch {
    if (-not (Test-Path -LiteralPath $distLiveDir) -and (Test-Path -LiteralPath $distBackupDir)) {
        Move-Item -LiteralPath $distBackupDir -Destination $distLiveDir -Force -ErrorAction SilentlyContinue
    }
    throw
}

Move-Item -LiteralPath $stagingExe -Destination $outputExe -Force
if (-not (Test-Path -LiteralPath $outputExe)) { throw "Expected output executable missing: $outputExe" }
$verifyJson = (& $outputExe --verify-exe | Out-String).Trim()
if ($LASTEXITCODE -ne 0) { throw "GladronCore.exe --verify-exe exited with code $LASTEXITCODE" }
if (-not ($verifyJson -match '"status":"ok"')) { throw "Unexpected --verify-exe output: $verifyJson" }
$exeInfo = Get-Item -LiteralPath $outputExe
Write-Host ("Verified --verify-exe: {0}" -f $verifyJson)
Write-Host ("Built GladronCore.exe at {0} ({1} bytes)" -f $exeInfo.FullName, $exeInfo.Length)

if ($AutoRestart -and ($wasGladronRunning -or $wasBackendRunning)) {
    Write-Host 'Relaunching GladronCore.exe...'
    $restarted = Start-Process -FilePath $outputExe -WorkingDirectory $repoRoot -PassThru
    Write-Host ("Relaunched GladronCore.exe (PID={0})" -f $restarted.Id)
}
}
finally {
    if ($acquiredBuildMutex) {
        try { $buildMutex.ReleaseMutex() } catch {}
    }
    $buildMutex.Dispose()
}
