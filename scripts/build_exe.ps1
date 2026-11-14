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
    if ($LASTEXITCODE -ne 0) {
        throw "scripts\stage_zed_assets.py failed with exit code $LASTEXITCODE"
    }

    & $pythonExe 'scripts\generate_ico.py'
    if ($LASTEXITCODE -ne 0) {
        throw "scripts\generate_ico.py failed with exit code $LASTEXITCODE"
    }
}
finally {
    Pop-Location
}

if (-not (Test-Path -LiteralPath $iconPath)) {
    throw "Expected Windows icon file missing: $iconPath"
}

Write-Host '[2/4] Building production frontend bundle...'
Push-Location -LiteralPath $frontendDir
try {
    & npm run build
    if ($LASTEXITCODE -ne 0) {
        throw "npm run build failed with exit code $LASTEXITCODE"
    }
}
finally {
    Pop-Location
}

$distIndex = Join-Path $frontendDir 'dist\index.html'
if (-not (Test-Path -LiteralPath $distIndex)) {
    throw "Frontend production build missing expected entrypoint: $distIndex"
}

Write-Host '[3/4] Compiling native GladronCore.exe desktop executable...'
$cargoCmd = Get-Command cargo -ErrorAction SilentlyContinue
$cargoExe = $null
if ($null -ne $cargoCmd) {
    $cargoExe = $cargoCmd.Source
}
else {
    $userCargo = Join-Path $env:USERPROFILE '.cargo\bin\cargo.exe'
    if (Test-Path -LiteralPath $userCargo) {
        $cargoExe = $userCargo
    }
}

if ($null -ne $cargoExe) {
    Write-Host "Using Cargo toolchain: $cargoExe"
    Push-Location -LiteralPath $tauriDir
    try {
        & $cargoExe build --release
        if ($LASTEXITCODE -ne 0) {
            throw "cargo build --release failed with exit code $LASTEXITCODE"
        }
    }
    finally {
        Pop-Location
    }

    $cargoBuiltExe = Join-Path $tauriDir 'target\release\gladron-core.exe'
    if (-not (Test-Path -LiteralPath $cargoBuiltExe)) {
        throw "Expected Cargo release executable missing: $cargoBuiltExe"
    }
    Copy-Item -LiteralPath $cargoBuiltExe -Destination $outputExe -Force
}
else {
    $cscExe = 'C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe'
    if (-not (Test-Path -LiteralPath $cscExe)) {
        throw "Neither cargo nor Windows .NET Framework csc.exe ($cscExe) is available"
    }
    Write-Host "Cargo unavailable; compiling native Win32 launcher via $cscExe"

    $csSource = @'
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;

[assembly: AssemblyTitle("GladronCore")]
[assembly: AssemblyProduct("Gladron Core Desktop")]
[assembly: AssemblyVersion("0.1.0.0")]
[assembly: AssemblyFileVersion("0.1.0.0")]

namespace GladronCoreLauncher
{
    internal static class Program
    {
        private const string AppVersion = "0.1.0";
        private const string ExeName = "GladronCore.exe";
        private const int ReadyTimeoutSeconds = 60;
        private static readonly object LogLock = new object();

        private sealed class ReadyInfo
        {
            public string PanelUrl { get; set; }
            public string HealthUrl { get; set; }
            public string Port { get; set; }
        }

        private sealed class StdoutState
        {
            public readonly object SyncRoot = new object();
            public readonly Queue<string> Lines = new Queue<string>();
            public bool Closed;
            public bool HandshakeDone;
            public string ErrorMessage;
        }

        [STAThread]
        private static int Main(string[] args)
        {
            if (HasArg(args, "--verify-exe"))
            {
                Console.WriteLine("{\"exe\":\"" + ExeName + "\",\"status\":\"ok\",\"version\":\"" + AppVersion + "\"}");
                return 0;
            }

            string repoRoot = ResolveRepoRoot();
            if (string.IsNullOrEmpty(repoRoot))
            {
                AppendLog(FallbackLogPath(), "ERROR: Could not locate repository root containing backend/.venv/Scripts/python.exe");
                return 1;
            }

            string logPath = Path.Combine(repoRoot, "logs", "native-desktop.log");
            AppendLog(logPath, string.Format("GladronCore.exe v{0} starting (repo_root={1})", AppVersion, repoRoot));

            Process backendProc = null;
            try
            {
                backendProc = SpawnBackendProcess(repoRoot);
            }
            catch (Exception ex)
            {
                AppendLog(logPath, "ERROR: Failed to spawn backend process: " + ex.Message);
                return 1;
            }

            try
            {
                StdoutState stdoutState = StartPipeReaders(backendProc, logPath);
                string handshakeError;
                ReadyInfo ready = WaitForReadyHandshake(stdoutState, logPath, ReadyTimeoutSeconds, out handshakeError);
                if (ready == null)
                {
                    AppendLog(logPath, "ERROR: " + (handshakeError ?? "Failed waiting for gladron.ready"));
                    return 1;
                }

                string safePanel = StripFragment(ready.PanelUrl);
                AppendLog(
                    logPath,
                    string.Format(
                        "Backend ready (port={0}, health={1}, panel={2})",
                        string.IsNullOrEmpty(ready.Port) ? "unknown" : ready.Port,
                        string.IsNullOrEmpty(ready.HealthUrl) ? "unknown" : ready.HealthUrl,
                        safePanel
                    )
                );

                string browserExe = ResolveBrowserExecutable();
                if (string.IsNullOrEmpty(browserExe))
                {
                    AppendLog(logPath, "ERROR: Neither Microsoft Edge (msedge.exe) nor Google Chrome (chrome.exe) was found");
                    return 1;
                }

                AppendLog(logPath, "Launching desktop window via " + browserExe);
                string profileDir = Path.Combine(repoRoot, ".gladron_brain", "webview_profile");
                Process windowProc = null;
                try
                {
                    windowProc = LaunchDesktopWindow(browserExe, ready.PanelUrl, profileDir);
                }
                catch (Exception ex)
                {
                    AppendLog(logPath, "ERROR: Failed to launch desktop window: " + ex.Message);
                    return 1;
                }

                try
                {
                    windowProc.WaitForExit();
                    AppendLog(
                        logPath,
                        string.Format("Desktop window closed with exit code {0}; shutting down backend", windowProc.ExitCode)
                    );
                }
                catch (Exception ex)
                {
                    AppendLog(logPath, "Error waiting for desktop window exit: " + ex.Message);
                }
                finally
                {
                    windowProc.Dispose();
                }

                return 0;
            }
            finally
            {
                TerminateBackend(backendProc, logPath);
                backendProc.Dispose();
                AppendLog(logPath, "GladronCore.exe shutdown complete");
            }
        }

        private static bool HasArg(string[] args, string target)
        {
            if (args == null)
            {
                return false;
            }
            for (int i = 0; i < args.Length; i++)
            {
                if (string.Equals(args[i], target, StringComparison.Ordinal))
                {
                    return true;
                }
            }
            return false;
        }

        private static string SanitizeLogText(string raw)
        {
            if (string.IsNullOrEmpty(raw))
            {
                return "";
            }
            int hashIdx = raw.IndexOf('#');
            if (hashIdx >= 0)
            {
                return raw.Substring(0, hashIdx);
            }
            return raw;
        }

        private static string StripFragment(string url)
        {
            return SanitizeLogText(url);
        }

        private static void AppendLog(string logPath, string message)
        {
            try
            {
                string parent = Path.GetDirectoryName(logPath);
                if (!string.IsNullOrEmpty(parent) && !Directory.Exists(parent))
                {
                    Directory.CreateDirectory(parent);
                }
                string clean = SanitizeLogText(message);
                string stamp = DateTime.UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ");
                string line = "[" + stamp + "] " + clean + Environment.NewLine;
                lock (LogLock)
                {
                    File.AppendAllText(logPath, line, Encoding.UTF8);
                }
            }
            catch (Exception)
            {
            }
        }

        private static string FallbackLogPath()
        {
            string baseDir = AppDomain.CurrentDomain.BaseDirectory;
            if (string.IsNullOrEmpty(baseDir))
            {
                baseDir = Environment.CurrentDirectory;
            }
            if (string.IsNullOrEmpty(baseDir))
            {
                baseDir = ".";
            }
            return Path.Combine(baseDir, "logs", "native-desktop.log");
        }

        private static bool HasBackendVenv(string dir)
        {
            if (string.IsNullOrEmpty(dir))
            {
                return false;
            }
            string candidate = Path.Combine(dir, "backend", ".venv", "Scripts", "python.exe");
            return File.Exists(candidate);
        }

        private static string WalkUpForRoot(string startDir)
        {
            if (string.IsNullOrEmpty(startDir))
            {
                return null;
            }
            try
            {
                DirectoryInfo current = new DirectoryInfo(startDir);
                while (current != null)
                {
                    if (HasBackendVenv(current.FullName))
                    {
                        return current.FullName;
                    }
                    current = current.Parent;
                }
            }
            catch (Exception)
            {
            }
            return null;
        }

        private static string ResolveRepoRoot()
        {
            string fromBase = WalkUpForRoot(AppDomain.CurrentDomain.BaseDirectory);
            if (!string.IsNullOrEmpty(fromBase))
            {
                return fromBase;
            }
            return WalkUpForRoot(Environment.CurrentDirectory);
        }

        private static string FindOnPath(string binaryName)
        {
            string pathEnv = Environment.GetEnvironmentVariable("PATH");
            if (string.IsNullOrEmpty(pathEnv))
            {
                return null;
            }
            string[] dirs = pathEnv.Split(Path.PathSeparator);
            for (int i = 0; i < dirs.Length; i++)
            {
                string dir = dirs[i];
                if (string.IsNullOrEmpty(dir))
                {
                    continue;
                }
                try
                {
                    string candidate = Path.Combine(dir.Trim(), binaryName);
                    if (File.Exists(candidate))
                    {
                        return candidate;
                    }
                }
                catch (Exception)
                {
                }
            }
            return null;
        }

        private static string ResolveBrowserExecutable()
        {
            string[] pfKeys = new string[] { "ProgramFiles(x86)", "ProgramFiles" };
            for (int i = 0; i < pfKeys.Length; i++)
            {
                string baseDir = Environment.GetEnvironmentVariable(pfKeys[i]);
                if (!string.IsNullOrEmpty(baseDir))
                {
                    string edgeCandidate = Path.Combine(baseDir, "Microsoft", "Edge", "Application", "msedge.exe");
                    if (File.Exists(edgeCandidate))
                    {
                        return edgeCandidate;
                    }
                }
            }

            string edgeOnPath = FindOnPath("msedge.exe");
            if (!string.IsNullOrEmpty(edgeOnPath))
            {
                return edgeOnPath;
            }

            string[] chromeKeys = new string[] { "ProgramFiles", "ProgramFiles(x86)", "LocalAppData" };
            for (int i = 0; i < chromeKeys.Length; i++)
            {
                string baseDir = Environment.GetEnvironmentVariable(chromeKeys[i]);
                if (!string.IsNullOrEmpty(baseDir))
                {
                    string chromeCandidate = Path.Combine(baseDir, "Google", "Chrome", "Application", "chrome.exe");
                    if (File.Exists(chromeCandidate))
                    {
                        return chromeCandidate;
                    }
                }
            }

            return FindOnPath("chrome.exe");
        }

        private static Process SpawnBackendProcess(string repoRoot)
        {
            string pythonExe = Path.Combine(repoRoot, "backend", ".venv", "Scripts", "python.exe");
            string backendDir = Path.Combine(repoRoot, "backend");

            ProcessStartInfo psi = new ProcessStartInfo();
            psi.FileName = pythonExe;
            psi.Arguments = "-m app.launcher --no-browser --no-tray --emit-ready-json";
            psi.WorkingDirectory = backendDir;
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            psi.RedirectStandardInput = true;
            psi.RedirectStandardOutput = true;
            psi.RedirectStandardError = true;
            psi.StandardOutputEncoding = Encoding.UTF8;
            psi.StandardErrorEncoding = Encoding.UTF8;
            psi.EnvironmentVariables["PYTHONUNBUFFERED"] = "1";

            Process proc = Process.Start(psi);
            if (proc == null)
            {
                throw new InvalidOperationException("Process.Start returned null for Python backend");
            }
            try
            {
                proc.StandardInput.Close();
            }
            catch (Exception)
            {
            }
            return proc;
        }

        private static StdoutState StartPipeReaders(Process backendProc, string logPath)
        {
            StdoutState state = new StdoutState();

            Thread stdoutThread = new Thread(delegate()
            {
                try
                {
                    string line;
                    while ((line = backendProc.StandardOutput.ReadLine()) != null)
                    {
                        string trimmed = line.Trim();
                        if (trimmed.Length == 0)
                        {
                            continue;
                        }
                        bool directLog;
                        lock (state.SyncRoot)
                        {
                            directLog = state.HandshakeDone;
                            if (!directLog)
                            {
                                state.Lines.Enqueue(trimmed);
                                Monitor.PulseAll(state.SyncRoot);
                            }
                        }
                        if (directLog)
                        {
                            AppendLog(logPath, "[backend-stdout] " + trimmed);
                        }
                    }
                }
                catch (Exception ex)
                {
                    lock (state.SyncRoot)
                    {
                        state.ErrorMessage = "Failed reading backend stdout: " + ex.Message;
                    }
                }
                finally
                {
                    lock (state.SyncRoot)
                    {
                        state.Closed = true;
                        Monitor.PulseAll(state.SyncRoot);
                    }
                }
            });
            stdoutThread.IsBackground = true;
            stdoutThread.Start();

            Thread stderrThread = new Thread(delegate()
            {
                try
                {
                    string line;
                    while ((line = backendProc.StandardError.ReadLine()) != null)
                    {
                        string trimmed = line.Trim();
                        if (trimmed.Length > 0)
                        {
                            AppendLog(logPath, "[backend-stderr] " + trimmed);
                        }
                    }
                }
                catch (Exception ex)
                {
                    AppendLog(logPath, "Backend stderr read error: " + ex.Message);
                }
            });
            stderrThread.IsBackground = true;
            stderrThread.Start();

            return state;
        }

        private static ReadyInfo TryParseReadyLine(string line)
        {
            if (string.IsNullOrEmpty(line) || line[0] != '{')
            {
                return null;
            }
            try
            {
                JavaScriptSerializer serializer = new JavaScriptSerializer();
                Dictionary<string, object> obj = serializer.DeserializeObject(line) as Dictionary<string, object>;
                if (obj == null)
                {
                    return null;
                }
                object eventVal;
                object panelVal;
                if (!obj.TryGetValue("event", out eventVal) || !string.Equals(Convert.ToString(eventVal), "gladron.ready", StringComparison.Ordinal))
                {
                    return null;
                }
                if (!obj.TryGetValue("panel_url", out panelVal))
                {
                    return null;
                }
                string panelUrl = Convert.ToString(panelVal);
                if (string.IsNullOrEmpty(panelUrl))
                {
                    return null;
                }
                Uri parsedUri;
                if (!Uri.TryCreate(panelUrl, UriKind.Absolute, out parsedUri)
                    || (!string.Equals(parsedUri.Scheme, "http", StringComparison.OrdinalIgnoreCase)
                        && !string.Equals(parsedUri.Scheme, "https", StringComparison.OrdinalIgnoreCase)))
                {
                    return null;
                }

                ReadyInfo info = new ReadyInfo();
                info.PanelUrl = panelUrl;
                object healthVal;
                if (obj.TryGetValue("health_url", out healthVal) && healthVal != null)
                {
                    info.HealthUrl = Convert.ToString(healthVal);
                }
                object portVal;
                if (obj.TryGetValue("port", out portVal) && portVal != null)
                {
                    info.Port = Convert.ToString(portVal);
                }
                return info;
            }
            catch (Exception)
            {
                return null;
            }
        }

        private static ReadyInfo WaitForReadyHandshake(StdoutState state, string logPath, int timeoutSeconds, out string errorMessage)
        {
            errorMessage = null;
            DateTime deadlineUtc = DateTime.UtcNow.AddSeconds(timeoutSeconds);

            while (true)
            {
                string nextLine = null;
                lock (state.SyncRoot)
                {
                    while (state.Lines.Count == 0)
                    {
                        if (state.Closed)
                        {
                            errorMessage = state.ErrorMessage ?? "Backend stdout closed before gladron.ready";
                            return null;
                        }
                        double remainingMs = (deadlineUtc - DateTime.UtcNow).TotalMilliseconds;
                        if (remainingMs <= 0)
                        {
                            errorMessage = "Timed out waiting 60s for gladron.ready handshake";
                            return null;
                        }
                        int waitMs = remainingMs > 1000 ? 1000 : (int)Math.Ceiling(remainingMs);
                        Monitor.Wait(state.SyncRoot, waitMs);
                    }
                    nextLine = state.Lines.Dequeue();
                }

                ReadyInfo parsed = TryParseReadyLine(nextLine);
                if (parsed != null)
                {
                    lock (state.SyncRoot)
                    {
                        state.HandshakeDone = true;
                        while (state.Lines.Count > 0)
                        {
                            AppendLog(logPath, "[backend-stdout] " + state.Lines.Dequeue());
                        }
                    }
                    return parsed;
                }
                AppendLog(logPath, "[backend-stdout] " + nextLine);
            }
        }

        private static Process LaunchDesktopWindow(string browserExe, string panelUrl, string profileDir)
        {
            if (!Directory.Exists(profileDir))
            {
                Directory.CreateDirectory(profileDir);
            }

            ProcessStartInfo psi = new ProcessStartInfo();
            psi.FileName = browserExe;
            psi.Arguments = string.Format(
                "\"--app={0}\" \"--user-data-dir={1}\" --window-size=1440,900 --no-first-run --no-default-browser-check",
                panelUrl,
                profileDir
            );
            psi.UseShellExecute = false;

            Process proc = Process.Start(psi);
            if (proc == null)
            {
                throw new InvalidOperationException("Process.Start returned null for browser window");
            }
            return proc;
        }

        private static void TerminateBackend(Process backendProc, string logPath)
        {
            if (backendProc == null)
            {
                return;
            }
            try
            {
                if (backendProc.HasExited)
                {
                    AppendLog(logPath, "Backend already exited with exit code " + backendProc.ExitCode);
                    return;
                }
                AppendLog(logPath, "Terminating Python backend");
                backendProc.Kill();
                backendProc.WaitForExit(5000);
            }
            catch (Exception ex)
            {
                AppendLog(logPath, "Backend termination error: " + ex.Message);
            }
        }
    }
}
'@

    $tempCsPath = [System.IO.Path]::Combine(
        [System.IO.Path]::GetTempPath(),
        "gladron_core_launcher_$([System.Guid]::NewGuid().ToString('N')).cs"
    )
    try {
        [System.IO.File]::WriteAllText($tempCsPath, $csSource, (New-Object System.Text.UTF8Encoding($false)))
        & $cscExe /nologo /target:winexe /optimize+ "/win32icon:$iconPath" /reference:System.Web.Extensions.dll "/out:$outputExe" $tempCsPath
        if ($LASTEXITCODE -ne 0) {
            throw "csc.exe compilation failed with exit code $LASTEXITCODE"
        }
    }
    finally {
        if (Test-Path -LiteralPath $tempCsPath) {
            Remove-Item -LiteralPath $tempCsPath -Force -ErrorAction SilentlyContinue
        }
    }
}

Write-Host '[4/4] Verifying GladronCore.exe (--verify-exe)...'
if (-not (Test-Path -LiteralPath $outputExe)) {
    throw "Expected output executable missing: $outputExe"
}

$verifyJson = (& $outputExe --verify-exe | Out-String).Trim()
if ($LASTEXITCODE -ne 0) {
    throw "GladronCore.exe --verify-exe exited with code $LASTEXITCODE"
}
if (-not ($verifyJson -match '"status":"ok"')) {
    throw "Unexpected --verify-exe output: $verifyJson"
}

$exeInfo = Get-Item -LiteralPath $outputExe
Write-Host ("Verified --verify-exe: {0}" -f $verifyJson)
Write-Host ("Built GladronCore.exe at {0} ({1} bytes)" -f $exeInfo.FullName, $exeInfo.Length)
