//! Managed `# >>> GLADRON-LOCAL-START` / `# <<< GLADRON-LOCAL-END` block writer
//! targeting `<git-common-dir>/info/exclude` (never pollutes shared `.gitignore`).

use std::collections::BTreeMap;
use std::fs;
use std::path::Path;
use std::process::{Command, Stdio};

use crate::fs_safe::{atomic_write_text, is_symlink_or_reparse, read_text_bom_tolerant};
use crate::paths::resolve_git_common_dir;
use crate::{GladronError, Result};

#[cfg(windows)]
use std::os::windows::process::CommandExt;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

pub const EXCLUDE_START_MARKER: &str = "# >>> GLADRON-LOCAL-START";
pub const EXCLUDE_END_MARKER: &str = "# <<< GLADRON-LOCAL-END";

/// Update the managed block inside `<git-common-dir>/info/exclude` atomically, then verify
/// each entry with `git check-ignore`.
pub fn update_local_exclude(
    repo_root: &Path,
    entries: &[String],
) -> Result<(String, BTreeMap<String, bool>)> {
    let common_dir = resolve_git_common_dir(repo_root).ok_or_else(|| {
        GladronError::Validation(format!(
            "Not a git repository (cannot resolve git-common-dir): {}",
            repo_root.display()
        ))
    })?;
    let info_dir = common_dir.join("info");
    fs::create_dir_all(&info_dir)?;
    let exclude_path = info_dir.join("exclude");
    if is_symlink_or_reparse(&exclude_path) {
        return Err(GladronError::PathEscape(format!(
            "Refusing to modify symlinked exclude file: {}",
            exclude_path.display()
        )));
    }

    let existing = if exclude_path.is_file() {
        read_text_bom_tolerant(&exclude_path)?
    } else {
        String::new()
    };

    let mut clean_entries: Vec<String> = Vec::new();
    for raw in entries {
        let norm = raw.trim().replace('\\', "/");
        if norm.is_empty() || norm.contains('\n') || norm.contains('\r') {
            continue;
        }
        if !clean_entries.iter().any(|e| e == &norm) {
            clean_entries.push(norm);
        }
    }

    let mut block = String::new();
    block.push_str(EXCLUDE_START_MARKER);
    block.push('\n');
    for e in &clean_entries {
        block.push_str(e);
        block.push('\n');
    }
    block.push_str(EXCLUDE_END_MARKER);
    block.push('\n');

    let updated = replace_managed_block(&existing, &block);
    atomic_write_text(None, &exclude_path, &updated)?;

    let mut verified = BTreeMap::new();
    for e in &clean_entries {
        let probe = if e.ends_with('/') {
            format!("{e}.gladron_probe")
        } else {
            e.clone()
        };
        verified.insert(e.clone(), is_git_ignored(repo_root, &probe));
    }

    Ok((exclude_path.to_string_lossy().replace('\\', "/"), verified))
}

fn replace_managed_block(existing: &str, block: &str) -> String {
    let norm = existing.replace("\r\n", "\n").replace('\r', "\n");
    if let (Some(start), Some(end)) = (norm.find(EXCLUDE_START_MARKER), norm.find(EXCLUDE_END_MARKER))
    {
        if start < end {
            let after_end = norm[end..]
                .find('\n')
                .map(|idx| end + idx + 1)
                .unwrap_or(norm.len());
            let mut out = String::new();
            out.push_str(&norm[..start]);
            out.push_str(block);
            out.push_str(&norm[after_end..]);
            return out;
        }
    }
    let mut out = norm;
    if !out.is_empty() && !out.ends_with('\n') {
        out.push('\n');
    }
    if !out.is_empty() {
        out.push('\n');
    }
    out.push_str(block);
    out
}

/// Check whether `rel_path` is ignored by git (`git check-ignore -q`).
pub fn is_git_ignored(repo_root: &Path, rel_path: &str) -> bool {
    let mut cmd = Command::new("git");
    cmd.args(["check-ignore", "-q", "--", rel_path])
        .current_dir(repo_root)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);
    cmd.status().map(|s| s.success()).unwrap_or(false)
}
