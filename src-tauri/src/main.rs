#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde::{Deserialize, Serialize};
use std::env;
use std::fs::{self, OpenOptions};
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitCode, Stdio};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const APP_VERSION: &str = "0.1.0";
const EXE_NAME: &str = "GladronCore.exe";
const READY_TIMEOUT_SECS: u64 = 60;

#[derive(Serialize)]
struct VerifyExePayload<'a> {
    exe: &'a str,
    status: &'a str,
    version: &'a str,
}

#[derive(Debug, Deserialize)]
struct ReadyHandshake {
    event: String,
    panel_url: String,
    #[serde(default)]
    health_url: Option<String>,
    #[serde(default)]
    port: Option<u16>,
}

struct BackendGuard {
    child: Option<Child>,
    log_path: PathBuf,
    detached: bool,
}

fn query_active_tasks(port: u16) -> u64 {
    use std::io::{Read, Write};
    use std::net::{SocketAddr, TcpStream};

    let addr: SocketAddr = ([127, 0, 0, 1], port).into();
    let mut stream = match TcpStream::connect_timeout(&addr, Duration::from_millis(600)) {
        Ok(s) => s,
        Err(_) => return 0,
    };
    let _ = stream.set_read_timeout(Some(Duration::from_millis(800)));
    let _ = stream.set_write_timeout(Some(Duration::from_millis(600)));
    let req = format!(
        "GET /api/health?details=1 HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
    );
    if stream.write_all(req.as_bytes()).is_err() {
        return 0;
    }
    let mut buf = String::new();
    if stream.read_to_string(&mut buf).is_err() {
        return 0;
    }
    let Some(body) = buf.split("\r\n\r\n").nth(1) else {
        return 0;
    };
    if let Ok(val) = serde_json::from_str::<serde_json::Value>(body.trim()) {
        return val.get("active_tasks").and_then(|v| v.as_u64()).unwrap_or(0);
    }
    0
}

impl BackendGuard {
    fn new(child: Child, log_path: PathBuf) -> Self {
        Self {
            child: Some(child),
            log_path,
            detached: false,
        }
    }

    fn detach(&mut self, reason: &str) {
        self.detached = true;
        if let Some(child) = self.child.take() {
            append_log(
                &self.log_path,
                &format!("Detaching backend process (PID={}) cleanly: {reason}", child.id()),
            );
            drop(child);
        }
    }

    fn shutdown(&mut self, reason: &str) {
        if self.detached {
            return;
        }
        if let Some(mut child) = self.child.take() {
            match child.try_wait() {
                Ok(Some(status)) => {
                    append_log(
                        &self.log_path,
                        &format!("Backend already exited during {reason} with status {status}"),
                    );
                }
                Ok(None) => {
                    append_log(
                        &self.log_path,
                        &format!("Terminating Python backend ({reason})"),
                    );
                    if let Err(err) = child.kill() {
                        append_log(
                            &self.log_path,
                            &format!("Backend kill returned error: {err}"),
                        );
                    }
                    let _ = child.wait();
                }
                Err(err) => {
                    append_log(
                        &self.log_path,
                        &format!("Backend try_wait error during {reason}: {err}"),
                    );
                    let _ = child.kill();
                    let _ = child.wait();
                }
            }
        }
    }
}

impl Drop for BackendGuard {
    fn drop(&mut self) {
        if self.child.is_some() {
            self.shutdown("drop_cleanup");
        }
    }
}

fn utc_timestamp_iso() -> String {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0);
    let days = secs.div_euclid(86_400);
    let sod = secs.rem_euclid(86_400);
    let hour = sod / 3_600;
    let minute = (sod % 3_600) / 60;
    let second = sod % 60;

    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let y = (yoe as i64) + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = y + if m <= 2 { 1 } else { 0 };

    format!("{year:04}-{m:02}-{d:02}T{hour:02}:{minute:02}:{second:02}Z")
}

fn strip_fragment(url: &str) -> &str {
    url.split('#').next().unwrap_or(url)
}

fn sanitize_log_text(raw: &str) -> String {
    match raw.find('#') {
        Some(idx) => raw[..idx].to_string(),
        None => raw.to_string(),
    }
}

fn append_log(log_path: &Path, message: &str) {
    if let Some(parent) = log_path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let clean = sanitize_log_text(message);
    if let Ok(mut file) = OpenOptions::new().create(true).append(true).open(log_path) {
        let _ = writeln!(file, "[{}] {}", utc_timestamp_iso(), clean);
    }
}

fn has_backend_venv(dir: &Path) -> bool {
    dir.join("backend")
        .join(".venv")
        .join("Scripts")
        .join("python.exe")
        .is_file()
}

fn resolve_repo_root() -> Option<PathBuf> {
    if let Ok(exe_path) = env::current_exe() {
        for ancestor in exe_path.ancestors() {
            if has_backend_venv(ancestor) {
                return Some(ancestor.to_path_buf());
            }
        }
    }
    if let Ok(cwd) = env::current_dir() {
        for ancestor in cwd.ancestors() {
            if has_backend_venv(ancestor) {
                return Some(ancestor.to_path_buf());
            }
        }
    }
    None
}

fn find_on_path(binary: &str) -> Option<PathBuf> {
    let path_var = env::var_os("PATH")?;
    for dir in env::split_paths(&path_var) {
        let candidate = dir.join(binary);
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    None
}

fn resolve_browser_executable() -> Option<PathBuf> {
    let edge_rel = Path::new("Microsoft").join("Edge").join("Application").join("msedge.exe");
    for env_key in ["ProgramFiles(x86)", "ProgramFiles"] {
        if let Some(base) = env::var_os(env_key) {
            let candidate = PathBuf::from(base).join(&edge_rel);
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    if let Some(found) = find_on_path("msedge.exe") {
        return Some(found);
    }

    let chrome_rel = Path::new("Google").join("Chrome").join("Application").join("chrome.exe");
    for env_key in ["ProgramFiles", "ProgramFiles(x86)", "LocalAppData"] {
        if let Some(base) = env::var_os(env_key) {
            let candidate = PathBuf::from(base).join(&chrome_rel);
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    find_on_path("chrome.exe")
}

fn spawn_backend_process(repo_root: &Path) -> std::io::Result<Child> {
    let python_exe = repo_root
        .join("backend")
        .join(".venv")
        .join("Scripts")
        .join("python.exe");
    let backend_dir = repo_root.join("backend");

    let mut cmd = Command::new(&python_exe);
    cmd.arg("-m")
        .arg("app.launcher")
        .arg("--no-browser")
        .arg("--no-tray")
        .arg("--emit-ready-json")
        .arg("--stdin-control")
        .current_dir(&backend_dir)
        .env("PYTHONUNBUFFERED", "1")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    cmd.spawn()
}

fn spawn_pipe_drainers(child: &mut Child, log_path: PathBuf) -> mpsc::Receiver<Result<String, String>> {
    let (tx, rx) = mpsc::channel::<Result<String, String>>();

    if let Some(stdout) = child.stdout.take() {
        let log_out = log_path.clone();
        thread::spawn(move || {
            let mut reader = BufReader::new(stdout);
            let mut line = String::new();
            loop {
                line.clear();
                match reader.read_line(&mut line) {
                    Ok(0) => {
                        let _ = tx.send(Err("Backend stdout closed unexpectedly".to_string()));
                        break;
                    }
                    Ok(_) => {
                        let trimmed = line.trim().to_string();
                        if !trimmed.is_empty() {
                            let _ = tx.send(Ok(trimmed));
                        }
                    }
                    Err(err) => {
                        let _ = tx.send(Err(format!("Failed reading backend stdout: {err}")));
                        break;
                    }
                }
            }
            append_log(&log_out, "Backend stdout reader finished");
        });
    } else {
        let _ = tx.send(Err("Backend stdout pipe was unavailable".to_string()));
    }

    if let Some(stderr) = child.stderr.take() {
        thread::spawn(move || {
            let reader = BufReader::new(stderr);
            for line_res in reader.lines() {
                match line_res {
                    Ok(line) => {
                        let trimmed = line.trim();
                        if !trimmed.is_empty() {
                            append_log(&log_path, &format!("[backend-stderr] {trimmed}"));
                        }
                    }
                    Err(err) => {
                        append_log(&log_path, &format!("Backend stderr read error: {err}"));
                        break;
                    }
                }
            }
        });
    }

    rx
}

fn wait_for_ready_handshake(
    rx: &mpsc::Receiver<Result<String, String>>,
    log_path: &Path,
    timeout: Duration,
) -> Result<ReadyHandshake, String> {
    let deadline = Instant::now() + timeout;
    loop {
        let now = Instant::now();
        if now >= deadline {
            return Err("Timed out waiting 60s for gladron.ready handshake".to_string());
        }
        let remaining = deadline - now;
        match rx.recv_timeout(remaining) {
            Ok(Ok(line)) => {
                if let Ok(parsed) = serde_json::from_str::<ReadyHandshake>(&line) {
                    if parsed.event == "gladron.ready" {
                        return Ok(parsed);
                    }
                }
                append_log(log_path, &format!("[backend-stdout] {line}"));
            }
            Ok(Err(err_msg)) => return Err(err_msg),
            Err(mpsc::RecvTimeoutError::Timeout) => {
                return Err("Timed out waiting 60s for gladron.ready handshake".to_string());
            }
            Err(mpsc::RecvTimeoutError::Disconnected) => {
                return Err("Backend stdout channel disconnected before gladron.ready".to_string());
            }
        }
    }
}

fn launch_desktop_window(browser: &Path, panel_url: &str, profile_dir: &Path) -> std::io::Result<Child> {
    if let Some(parent) = profile_dir.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let _ = fs::create_dir_all(profile_dir);

    let mut cmd = Command::new(browser);
    cmd.arg(format!("--app={panel_url}"))
        .arg(format!("--user-data-dir={}", profile_dir.display()))
        .arg("--window-size=1440,900")
        .arg("--no-first-run")
        .arg("--no-default-browser-check");
    cmd.spawn()
}

fn fallback_log_path() -> PathBuf {
    env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|d| d.to_path_buf()))
        .or_else(|| env::current_dir().ok())
        .unwrap_or_else(|| PathBuf::from("."))
        .join("logs")
        .join("native-desktop.log")
}

fn main() -> ExitCode {
    if env::args().any(|arg| arg == "--verify-exe") {
        let payload = VerifyExePayload {
            exe: EXE_NAME,
            status: "ok",
            version: APP_VERSION,
        };
        match serde_json::to_string(&payload) {
            Ok(serialized) => {
                println!("{serialized}");
                return ExitCode::SUCCESS;
            }
            Err(_) => return ExitCode::from(1),
        }
    }

    let Some(repo_root) = resolve_repo_root() else {
        append_log(
            &fallback_log_path(),
            "ERROR: Could not locate repository root with backend/.venv/Scripts/python.exe",
        );
        return ExitCode::from(1);
    };

    let log_path = repo_root.join("logs").join("native-desktop.log");
    append_log(
        &log_path,
        &format!("GladronCore.exe v{APP_VERSION} starting (repo_root={})", repo_root.display()),
    );

    let child = match spawn_backend_process(&repo_root) {
        Ok(proc_child) => proc_child,
        Err(err) => {
            append_log(&log_path, &format!("ERROR: Failed to spawn backend process: {err}"));
            return ExitCode::from(1);
        }
    };

    let mut backend_guard = BackendGuard::new(child, log_path.clone());
    let rx = match backend_guard.child.as_mut() {
        Some(proc_child) => spawn_pipe_drainers(proc_child, log_path.clone()),
        None => {
            append_log(&log_path, "ERROR: Backend child handle missing after spawn");
            return ExitCode::from(1);
        }
    };

    let ready = match wait_for_ready_handshake(
        &rx,
        &log_path,
        Duration::from_secs(READY_TIMEOUT_SECS),
    ) {
        Ok(handshake) => handshake,
        Err(err) => {
            append_log(&log_path, &format!("ERROR: {err}"));
            backend_guard.shutdown("handshake_failure");
            return ExitCode::from(1);
        }
    };
    drop(rx);

    let safe_panel = strip_fragment(&ready.panel_url);
    let health_info = ready.health_url.as_deref().unwrap_or("unknown");
    let port_info = ready.port.map(|p| p.to_string()).unwrap_or_else(|| "unknown".to_string());
    append_log(
        &log_path,
        &format!("Backend ready (port={port_info}, health={health_info}, panel={safe_panel})"),
    );

    let Some(browser_exe) = resolve_browser_executable() else {
        append_log(
            &log_path,
            "ERROR: Neither Microsoft Edge (msedge.exe) nor Google Chrome (chrome.exe) was found",
        );
        backend_guard.shutdown("missing_browser");
        return ExitCode::from(1);
    };
    append_log(
        &log_path,
        &format!("Launching desktop window via {}", browser_exe.display()),
    );

    let profile_dir = repo_root.join(".gladron_brain").join("webview_profile");
    let mut window_child = match launch_desktop_window(&browser_exe, &ready.panel_url, &profile_dir) {
        Ok(proc_child) => proc_child,
        Err(err) => {
            append_log(&log_path, &format!("ERROR: Failed to launch desktop window: {err}"));
            backend_guard.shutdown("window_spawn_failure");
            return ExitCode::from(1);
        }
    };

    match window_child.wait() {
        Ok(status) => {
            append_log(
                &log_path,
                &format!("Desktop window closed with status {status}"),
            );
        }
        Err(err) => {
            append_log(
                &log_path,
                &format!("Error waiting for desktop window exit: {err}"),
            );
        }
    }

    let active_tasks = ready.port.map(query_active_tasks).unwrap_or(0);
    if active_tasks > 0 {
        backend_guard.detach("active_background_automation");
    } else {
        backend_guard.shutdown("window_closed_idle");
    }
    append_log(&log_path, "GladronCore.exe shutdown complete");
    ExitCode::SUCCESS
}
