//! Atomic self-installer copying `gladron-edge.exe` to a space-free machine-local path.

use std::fs;
use std::path::Path;

use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use gladron_core::paths::to_forward_slashes;
use gladron_core::Result;

pub fn run_install(dest_dir: &Path) -> Result<Value> {
    let exe = std::env::current_exe()?;
    fs::create_dir_all(dest_dir)?;
    let file_name = exe
        .file_name()
        .unwrap_or_else(|| std::ffi::OsStr::new("gladron-edge.exe"));
    let target = dest_dir.join(file_name);
    let tmp = dest_dir.join(format!(".gladron-edge.tmp.{}", std::process::id()));

    let bytes = fs::read(&exe)?;
    fs::write(&tmp, &bytes)?;
    let stale_old = dest_dir.join(format!("{}.old", file_name.to_string_lossy()));
    let _ = fs::remove_file(&stale_old);
    if target.exists() && fs::remove_file(&target).is_err() {
        // Windows allows renaming a currently running executable out of the way before hot-swap.
        let _ = fs::rename(&target, &stale_old);
    }
    fs::rename(&tmp, &target)?;

    let mut hasher = Sha256::new();
    hasher.update(&bytes);
    let sha256 = hex::encode(hasher.finalize());

    Ok(json!({
        "ok": true,
        "installed_path": to_forward_slashes(&target),
        "size_bytes": bytes.len(),
        "sha256": sha256,
    }))
}
