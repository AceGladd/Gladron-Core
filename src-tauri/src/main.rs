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

const APP_VERSION: &str = "2.0.0";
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

fn bytes_to_hex(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        out.push_str(&format!("{b:02x}"));
    }
    out
}

#[cfg(windows)]
fn generate_session_token() -> Result<String, String> {
    #[link(name = "bcrypt")]
    extern "system" {
        fn BCryptGenRandom(
            h_algorithm: *mut core::ffi::c_void,
            pb_buffer: *mut u8,
            cb_buffer: u32,
            dw_flags: u32,
        ) -> i32;
    }

    const BCRYPT_USE_SYSTEM_PREFERRED_RNG: u32 = 0x0000_0002;
    let mut buf = [0u8; 32];
    let status = unsafe {
        BCryptGenRandom(
            core::ptr::null_mut(),
            buf.as_mut_ptr(),
            buf.len() as u32,
            BCRYPT_USE_SYSTEM_PREFERRED_RNG,
        )
    };
    if status != 0 {
        return Err(format!("BCryptGenRandom failed with NTSTATUS 0x{status:08x}"));
    }
    Ok(bytes_to_hex(&buf))
}

#[cfg(not(windows))]
fn generate_session_token() -> Result<String, String> {
    use std::io::Read;
    let mut file = fs::File::open("/dev/urandom")
        .map_err(|err| format!("Failed opening /dev/urandom: {err}"))?;
    let mut buf = [0u8; 32];
    file.read_exact(&mut buf)
        .map_err(|err| format!("Failed reading /dev/urandom: {err}"))?;
    Ok(bytes_to_hex(&buf))
}

#[cfg(windows)]
fn read_registry_env_path(is_machine: bool) -> Option<String> {
    use std::ffi::OsString;
    use std::os::windows::ffi::{OsStrExt, OsStringExt};

    #[link(name = "advapi32")]
    extern "system" {
        fn RegGetValueW(
            hkey: isize,
            lp_sub_key: *const u16,
            lp_value: *const u16,
            dw_flags: u32,
            pdw_type: *mut u32,
            pv_data: *mut core::ffi::c_void,
            pcb_data: *mut u32,
        ) -> i32;
    }

    const HKEY_CURRENT_USER: isize = 0x8000_0001u32 as isize;
    const HKEY_LOCAL_MACHINE: isize = 0x8000_0002u32 as isize;
    const RRF_RT_REG_SZ: u32 = 0x0000_0002;
    const RRF_RT_REG_EXPAND_SZ: u32 = 0x0000_0004;

    let hkey = if is_machine {
        HKEY_LOCAL_MACHINE
    } else {
        HKEY_CURRENT_USER
    };
    let subkey = if is_machine {
        r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
    } else {
        r"Environment"
    };
    let subkey_w: Vec<u16> = std::ffi::OsStr::new(subkey)
        .encode_wide()
        .chain(core::iter::once(0))
        .collect();
    let val_w: Vec<u16> = std::ffi::OsStr::new("Path")
        .encode_wide()
        .chain(core::iter::once(0))
        .collect();

    let mut size: u32 = 0;
    let status = unsafe {
        RegGetValueW(
            hkey,
            subkey_w.as_ptr(),
            val_w.as_ptr(),
            RRF_RT_REG_SZ | RRF_RT_REG_EXPAND_SZ,
            core::ptr::null_mut(),
            core::ptr::null_mut(),
            &mut size,
        )
    };
    if status != 0 || size < 2 {
        return None;
    }
    let word_len = (size as usize + 1) / 2;
    let mut buf = vec![0u16; word_len];
    let status2 = unsafe {
        RegGetValueW(
            hkey,
            subkey_w.as_ptr(),
            val_w.as_ptr(),
            RRF_RT_REG_SZ | RRF_RT_REG_EXPAND_SZ,
            core::ptr::null_mut(),
            buf.as_mut_ptr() as *mut core::ffi::c_void,
            &mut size,
        )
    };
    if status2 != 0 {
        return None;
    }
    let end = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
    Some(OsString::from_wide(&buf[..end]).to_string_lossy().into_owned())
}

#[cfg(not(windows))]
fn read_registry_env_path(_is_machine: bool) -> Option<String> {
    None
}

fn push_unique_dir(dirs: &mut Vec<PathBuf>, seen: &mut Vec<String>, candidate: PathBuf) {
    let raw = candidate.to_string_lossy().trim().to_string();
    if raw.is_empty() {
        return;
    }
    let key = raw.to_ascii_lowercase();
    if !seen.iter().any(|existing| existing == &key) {
        seen.push(key);
        dirs.push(candidate);
    }
}

fn standard_tool_dirs() -> Vec<PathBuf> {
    let mut out = Vec::new();
    if let Some(local_app) = env::var_os("LOCALAPPDATA") {
        let base = PathBuf::from(local_app);
        out.push(base.join("Gladron").join("bin"));
        out.push(base.join("Programs").join("Ollama"));
    }
    out.push(PathBuf::from(r"C:\ProgramData\Gladron\bin"));
    if let Some(appdata) = env::var_os("APPDATA") {
        out.push(PathBuf::from(appdata).join("npm"));
    }
    if let Some(profile) = env::var_os("USERPROFILE") {
        let home = PathBuf::from(profile);
        out.push(home.join(".local").join("bin"));
        out.push(home.join(".cargo").join("bin"));
    }
    out.push(PathBuf::from(r"C:\Program Files\Git\cmd"));
    out
}

fn resolve_enriched_path() -> String {
    let mut dirs: Vec<PathBuf> = Vec::new();
    let mut seen: Vec<String> = Vec::new();

    if let Some(current) = env::var_os("PATH") {
        for p in env::split_paths(&current) {
            push_unique_dir(&mut dirs, &mut seen, p);
        }
    }
    for is_machine in [true, false] {
        if let Some(reg_path) = read_registry_env_path(is_machine) {
            for p in env::split_paths(&reg_path) {
                push_unique_dir(&mut dirs, &mut seen, p);
            }
        }
    }
    for std_dir in standard_tool_dirs() {
        push_unique_dir(&mut dirs, &mut seen, std_dir);
    }

    env::join_paths(dirs)
        .map(|joined| joined.to_string_lossy().into_owned())
        .unwrap_or_else(|_| env::var("PATH").unwrap_or_default())
}

fn locate_tool_binary(enriched_path: &str, candidates: &[&str]) -> Option<PathBuf> {
    for dir in env::split_paths(enriched_path) {
        for name in candidates {
            let path = dir.join(name);
            if path.is_file() {
                return Some(path);
            }
        }
    }
    for dir in standard_tool_dirs() {
        for name in candidates {
            let path = dir.join(name);
            if path.is_file() {
                return Some(path);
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

fn spawn_backend_process(repo_root: &Path, log_path: &Path) -> std::io::Result<Child> {
    let python_exe = repo_root
        .join("backend")
        .join(".venv")
        .join("Scripts")
        .join("python.exe");
    let backend_dir = repo_root.join("backend");
    let enriched_path = resolve_enriched_path();
    let session_token = generate_session_token()
        .map_err(|msg| std::io::Error::new(std::io::ErrorKind::Other, msg))?;

    let mut cmd = Command::new(&python_exe);
    cmd.arg("-m")
        .arg("app.launcher")
        .arg("--port")
        .arg("0")
        .arg("--no-browser")
        .arg("--no-tray")
        .arg("--emit-ready-json")
        .arg("--stdin-control")
        .current_dir(&backend_dir)
        .env("PYTHONUNBUFFERED", "1")
        .env("PATH", &enriched_path)
        .env("GLADRON_SESSION_TOKEN", &session_token)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    let tool_specs: &[(&str, &[&str])] = &[
        ("GLADRON_BIN_CODEX", &["codex.exe", "codex.cmd"]),
        ("GLADRON_BIN_CLAUDE", &["claude.exe", "claude.cmd"]),
        ("GLADRON_BIN_OLLAMA", &["ollama.exe"]),
        ("GLADRON_BIN_GIT", &["git.exe"]),
        ("GLADRON_BIN_EDGE", &["gladron-edge.exe"]),
    ];
    for (env_key, names) in tool_specs {
        if let Some(found) = locate_tool_binary(&enriched_path, names) {
            cmd.env(env_key, &found);
            append_log(log_path, &format!("Discovered {env_key}={}", found.display()));
        }
    }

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

    let child = match spawn_backend_process(&repo_root, &log_path) {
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
