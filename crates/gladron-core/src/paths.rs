//! Repository root, git common-dir, Windows path normalization, and storage-hazard detection.

use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

use sha2::{Digest, Sha256};

#[cfg(windows)]
use std::os::windows::process::CommandExt;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

/// Run a git command without spawning a console window or inheriting stdin.
fn run_git_quiet(cwd: &Path, args: &[&str]) -> Option<String> {
    let mut cmd = Command::new("git");
    cmd.args(args)
        .current_dir(cwd)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);

    let out = cmd.output().ok()?;
    if !out.status.success() {
        return None;
    }
    let text = String::from_utf8_lossy(&out.stdout).trim().to_string();
    if text.is_empty() {
        None
    } else {
        Some(text)
    }
}

/// Fast repo-root resolver walking `.git` ancestors with zero subprocess spawns (for `<15 ms` hooks).
pub fn resolve_repo_root_fast(start: &Path) -> PathBuf {
    let base = dunce::canonicalize(start).unwrap_or_else(|_| start.to_path_buf());
    for ancestor in base.ancestors() {
        if ancestor.join(".git").exists() {
            return ancestor.to_path_buf();
        }
    }
    base
}

/// Resolve the repository root via `git rev-parse --show-toplevel`, falling back to `.git` walk
/// or `dunce::canonicalize(start)`.
pub fn resolve_repo_root(start: &Path) -> PathBuf {
    let base = dunce::canonicalize(start).unwrap_or_else(|_| start.to_path_buf());
    if let Some(top) = run_git_quiet(&base, &["rev-parse", "--show-toplevel"]) {
        let p = PathBuf::from(top);
        return dunce::canonicalize(&p).unwrap_or(p);
    }
    for ancestor in base.ancestors() {
        if ancestor.join(".git").exists() {
            return ancestor.to_path_buf();
        }
    }
    base
}

/// Resolve the shared git common directory (safe for linked worktrees).
pub fn resolve_git_common_dir(repo_root: &Path) -> Option<PathBuf> {
    let raw = run_git_quiet(repo_root, &["rev-parse", "--git-common-dir"])?;
    let p = PathBuf::from(raw);
    let full = if p.is_absolute() {
        p
    } else {
        repo_root.join(p)
    };
    Some(dunce::canonicalize(&full).unwrap_or(full))
}

/// Format a path with forward slashes and without Windows extended-length `\\?\` prefix.
pub fn to_forward_slashes(path: &Path) -> String {
    let simplified = dunce::simplified(path);
    simplified.to_string_lossy().replace('\\', "/")
}

/// Return true if the path points to a WSL UNC share (`\\wsl.localhost\...` or `\\wsl$\...`).
pub fn is_wsl_unc(path: &Path) -> bool {
    let lower = path.to_string_lossy().to_ascii_lowercase();
    lower.starts_with(r"\\wsl.localhost\")
        || lower.starts_with(r"\\wsl$\")
        || lower.starts_with("//wsl.localhost/")
        || lower.starts_with("//wsl$/")
}

/// Warn when a repository resides inside cloud-synced or network/SMB storage where SQLite WAL
/// files risk corruption or locking stalls.
pub fn detect_storage_hazard(path: &Path) -> Option<String> {
    let raw = path.to_string_lossy();
    let lower = raw.to_ascii_lowercase();
    if is_wsl_unc(path) {
        return Some("WSL UNC share detected; keep derived SQLite indexes on local SSD.".into());
    }
    if raw.starts_with(r"\\") || raw.starts_with("//") {
        return Some("Network/SMB share detected; keep derived SQLite indexes on local SSD.".into());
    }
    for marker in ["onedrive", "dropbox", "google drive", "googledrive", "icloud"] {
        if lower.contains(marker) {
            return Some(format!(
                "Cloud-synced folder ({marker}) detected; derived SQLite indexes are stored under machine-local %LOCALAPPDATA%."
            ));
        }
    }
    None
}

/// Return the machine-local space-free install directory for `gladron-edge.exe`.
pub fn default_edge_install_dir() -> PathBuf {
    if let Ok(local) = std::env::var("LOCALAPPDATA") {
        if !local.is_empty() && !local.contains(' ') {
            return PathBuf::from(local).join("Gladron").join("bin");
        }
    }
    if cfg!(windows) {
        PathBuf::from(r"C:\ProgramData\Gladron\bin")
    } else {
        std::env::temp_dir().join("gladron-bin")
    }
}

/// Compute a stable 16-hex-char SHA-256 hash for a canonical repository root.
pub fn repo_hash_16(repo_root: &Path) -> String {
    let canon = dunce::canonicalize(repo_root).unwrap_or_else(|_| repo_root.to_path_buf());
    let key = to_forward_slashes(&canon).to_ascii_lowercase();
    let mut hasher = Sha256::new();
    hasher.update(key.as_bytes());
    hex::encode(&hasher.finalize()[..8])
}

/// Resolve machine-local SSD index directory: `%LOCALAPPDATA%\Gladron\indexes\<sha256_16(repo)>`.
pub fn repo_index_dir(repo_root: &Path) -> PathBuf {
    let base = std::env::var("LOCALAPPDATA")
        .ok()
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| std::env::temp_dir().join("gladron-local"));
    base.join("Gladron")
        .join("indexes")
        .join(repo_hash_16(repo_root))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_storage_hazards_and_wsl_detection() {
        assert!(is_wsl_unc(Path::new(r"\\wsl.localhost\Ubuntu\home\dev")));
        assert!(is_wsl_unc(Path::new(r"\\wsl$\Debian\src")));
        assert!(!is_wsl_unc(Path::new(r"C:\src\project")));

        assert!(detect_storage_hazard(Path::new(r"C:\Users\demo\OneDrive\repo")).is_some());
        assert!(detect_storage_hazard(Path::new(r"C:\Users\demo\Dropbox\repo")).is_some());
        assert!(detect_storage_hazard(Path::new(r"\\server\share\repo")).is_some());
        assert!(detect_storage_hazard(Path::new(r"C:\dev\local_repo")).is_none());
    }

    #[test]
    fn test_repo_hash_and_forward_slashes() {
        let p = Path::new(r"C:\dev\gladron_core");
        assert_eq!(to_forward_slashes(p), "C:/dev/gladron_core");
        let h1 = repo_hash_16(p);
        assert_eq!(h1.len(), 16);
        assert!(h1.chars().all(|c| c.is_ascii_hexdigit()));
    }
}
