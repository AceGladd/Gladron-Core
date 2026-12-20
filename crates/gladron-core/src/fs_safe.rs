//! Safe filesystem primitives: symlink/reparse-point boundary checks, UTF-8 BOM-tolerant reads,
//! atomic EOL-preserving writes, and admin-free Windows NTFS Directory Junction creation.

use std::fs;
use std::path::{Component, Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use crate::{GladronError, Result};

#[cfg(windows)]
use std::os::windows::fs::MetadataExt;

#[cfg(windows)]
const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x0400;

/// Return true if `path` exists as a symlink or Windows reparse point.
pub fn is_symlink_or_reparse(path: &Path) -> bool {
    let Ok(meta) = fs::symlink_metadata(path) else {
        return false;
    };
    if meta.file_type().is_symlink() {
        return true;
    }
    #[cfg(windows)]
    {
        if (meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0 {
            return true;
        }
    }
    false
}

/// Reject any `..` traversal or symlink/reparse-point escape outside `repo_root`.
pub fn ensure_within_repo(repo_root: &Path, target: &Path) -> Result<PathBuf> {
    let root = dunce::canonicalize(repo_root).unwrap_or_else(|_| repo_root.to_path_buf());
    let candidate = if target.is_absolute() {
        target.to_path_buf()
    } else {
        root.join(target)
    };

    for comp in candidate.components() {
        if matches!(comp, Component::ParentDir) {
            return Err(GladronError::PathEscape(format!(
                "Parent traversal rejected: {}",
                target.display()
            )));
        }
    }

    if is_symlink_or_reparse(&candidate) {
        return Err(GladronError::PathEscape(format!(
            "Symlink or reparse point rejected: {}",
            candidate.display()
        )));
    }

    // Check existing ancestors inside candidate relative to root for symlink escapes.
    if let Ok(rel) = candidate.strip_prefix(&root) {
        let mut cursor = root.clone();
        for seg in rel.components() {
            cursor.push(seg);
            if cursor.exists() && is_symlink_or_reparse(&cursor) {
                return Err(GladronError::PathEscape(format!(
                    "Intermediate symlink/reparse point rejected: {}",
                    cursor.display()
                )));
            }
        }
    }

    let check_path = if candidate.exists() {
        dunce::canonicalize(&candidate)?
    } else if let Some(parent) = candidate.parent() {
        if parent.exists() {
            let p_canon = dunce::canonicalize(parent)?;
            let name = candidate
                .file_name()
                .ok_or_else(|| GladronError::PathEscape("Missing filename".into()))?;
            p_canon.join(name)
        } else {
            candidate.clone()
        }
    } else {
        candidate.clone()
    };

    let root_norm = dunce::simplified(&root).to_string_lossy().to_ascii_lowercase();
    let check_norm = dunce::simplified(&check_path)
        .to_string_lossy()
        .to_ascii_lowercase();
    let prefix = if root_norm.ends_with('\\') || root_norm.ends_with('/') {
        root_norm.clone()
    } else {
        format!("{root_norm}{}", std::path::MAIN_SEPARATOR)
    };
    if check_norm != root_norm && !check_norm.starts_with(&prefix) {
        return Err(GladronError::PathEscape(format!(
            "Path escapes repository root: {}",
            target.display()
        )));
    }

    Ok(check_path)
}

/// Read a UTF-8 file tolerating an optional leading BOM (`\u{FEFF}`).
pub fn read_text_bom_tolerant(path: &Path) -> Result<String> {
    let raw = fs::read_to_string(path)?;
    Ok(raw.strip_prefix('\u{FEFF}').unwrap_or(&raw).to_string())
}

/// Atomically write text via temp sibling + rename while preserving existing CRLF/LF line endings.
pub fn atomic_write_text(repo_root: Option<&Path>, target: &Path, content: &str) -> Result<PathBuf> {
    let safe_target = match repo_root {
        Some(root) => ensure_within_repo(root, target)?,
        None => target.to_path_buf(),
    };
    if let Some(parent) = safe_target.parent() {
        fs::create_dir_all(parent)?;
    }

    let use_crlf = safe_target
        .exists()
        .then(|| fs::read(&safe_target).ok())
        .flatten()
        .map(|bytes| bytes.windows(2).any(|w| w == b"\r\n"))
        .unwrap_or(false);

    let normalized = content.replace("\r\n", "\n").replace('\r', "\n");
    let final_content = if use_crlf {
        normalized.replace('\n', "\r\n")
    } else {
        normalized
    };

    let nonce = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let file_name = safe_target
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("file");
    let tmp_path = safe_target
        .parent()
        .unwrap_or_else(|| Path::new("."))
        .join(format!(".{file_name}.tmp.{}.{nonce}", std::process::id()));

    fs::write(&tmp_path, final_content.as_bytes())?;
    if let Err(err) = fs::rename(&tmp_path, &safe_target) {
        let _ = fs::remove_file(&tmp_path);
        return Err(GladronError::Io(err));
    }
    Ok(safe_target)
}

/// Create an admin-free Windows NTFS Directory Junction (`FSCTL_SET_REPARSE_POINT`).
/// Zero `cmd.exe mklink` invocations; validates both paths stay within `repo_root` when provided.
#[cfg(windows)]
pub fn create_ntfs_junction(
    repo_root: Option<&Path>,
    link_path: &Path,
    target_path: &Path,
) -> Result<()> {
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;
    use std::ptr;
    use windows_sys::Win32::Foundation::{CloseHandle, INVALID_HANDLE_VALUE};
    use windows_sys::Win32::Storage::FileSystem::{
        CreateFileW, FILE_FLAG_BACKUP_SEMANTICS, FILE_FLAG_OPEN_REPARSE_POINT, FILE_SHARE_DELETE,
        FILE_SHARE_READ, FILE_SHARE_WRITE, OPEN_EXISTING,
    };
    use windows_sys::Win32::System::IO::DeviceIoControl;
    use windows_sys::Win32::System::Ioctl::FSCTL_SET_REPARSE_POINT;

    const IO_REPARSE_TAG_MOUNT_POINT: u32 = 0xA000_0003;
    const GENERIC_WRITE_FLAG: u32 = 0x4000_0000;

    let safe_link = match repo_root {
        Some(root) => {
            if link_path.exists() && is_symlink_or_reparse(link_path) {
                link_path.to_path_buf()
            } else {
                ensure_within_repo(root, link_path)?
            }
        }
        None => link_path.to_path_buf(),
    };
    let safe_target = match repo_root {
        Some(root) => ensure_within_repo(root, target_path)?,
        None => dunce::canonicalize(target_path)?,
    };
    if !safe_target.is_dir() {
        return Err(GladronError::Validation(format!(
            "Junction target is not a directory: {}",
            safe_target.display()
        )));
    }

    let canon_target = dunce::canonicalize(&safe_target)?;
    if let Some(parent) = safe_link.parent() {
        fs::create_dir_all(parent)?;
    }
    if safe_link.exists() {
        if is_symlink_or_reparse(&safe_link) {
            let _ = fs::remove_dir(&safe_link);
        } else {
            return Err(GladronError::Validation(format!(
                "Junction link path already exists as a real entry: {}",
                safe_link.display()
            )));
        }
    }
    fs::create_dir(&safe_link)?;

    let print_name = dunce::simplified(&canon_target).to_string_lossy().to_string();
    let sub_name = format!(r"\??\{print_name}");
    let sub_utf16: Vec<u16> = OsStr::new(&sub_name).encode_wide().collect();
    let print_utf16: Vec<u16> = OsStr::new(&print_name).encode_wide().collect();

    let sub_bytes = (sub_utf16.len() * 2) as u16;
    let print_bytes = (print_utf16.len() * 2) as u16;
    let path_buf_len = (sub_bytes + 2 + print_bytes + 2) as usize;
    let total_len = 16 + path_buf_len;

    let mut buf = vec![0u8; total_len];
    buf[0..4].copy_from_slice(&IO_REPARSE_TAG_MOUNT_POINT.to_le_bytes());
    let reparse_data_len = (8 + path_buf_len) as u16;
    buf[4..6].copy_from_slice(&reparse_data_len.to_le_bytes());
    // buf[6..8] reserved = 0
    buf[8..10].copy_from_slice(&0u16.to_le_bytes()); // SubstituteNameOffset
    buf[10..12].copy_from_slice(&sub_bytes.to_le_bytes()); // SubstituteNameLength
    let print_offset = sub_bytes + 2;
    buf[12..14].copy_from_slice(&print_offset.to_le_bytes()); // PrintNameOffset
    buf[14..16].copy_from_slice(&print_bytes.to_le_bytes()); // PrintNameLength

    let mut cursor = 16usize;
    for unit in &sub_utf16 {
        buf[cursor..cursor + 2].copy_from_slice(&unit.to_le_bytes());
        cursor += 2;
    }
    cursor += 2; // null terminator
    for unit in &print_utf16 {
        buf[cursor..cursor + 2].copy_from_slice(&unit.to_le_bytes());
        cursor += 2;
    }

    let link_wide: Vec<u16> = safe_link
        .as_os_str()
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();

    let handle = unsafe {
        CreateFileW(
            link_wide.as_ptr(),
            GENERIC_WRITE_FLAG,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            ptr::null(),
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
            std::ptr::null_mut(),
        )
    };
    if handle == INVALID_HANDLE_VALUE {
        let err = std::io::Error::last_os_error();
        let _ = fs::remove_dir(&safe_link);
        return Err(GladronError::Io(err));
    }

    let mut bytes_returned: u32 = 0;
    let ok = unsafe {
        DeviceIoControl(
            handle,
            FSCTL_SET_REPARSE_POINT,
            buf.as_ptr() as *const _,
            buf.len() as u32,
            ptr::null_mut(),
            0,
            &mut bytes_returned,
            ptr::null_mut(),
        )
    };
    unsafe {
        CloseHandle(handle);
    }
    if ok == 0 {
        let err = std::io::Error::last_os_error();
        let _ = fs::remove_dir(&safe_link);
        return Err(GladronError::Io(err));
    }
    Ok(())
}

/// Non-Windows fallback using standard directory symlinks.
#[cfg(not(windows))]
pub fn create_ntfs_junction(
    repo_root: Option<&Path>,
    link_path: &Path,
    target_path: &Path,
) -> Result<()> {
    let safe_link = match repo_root {
        Some(root) => ensure_within_repo(root, link_path)?,
        None => link_path.to_path_buf(),
    };
    let safe_target = match repo_root {
        Some(root) => ensure_within_repo(root, target_path)?,
        None => dunce::canonicalize(target_path)?,
    };
    if let Some(parent) = safe_link.parent() {
        fs::create_dir_all(parent)?;
    }
    std::os::unix::fs::symlink(safe_target, safe_link)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_atomic_write_bom_and_traversal_guard() {
        let tmp = std::env::temp_dir().join(format!("gladron_fs_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(&tmp).unwrap();

        let target = tmp.join("note.md");
        atomic_write_text(Some(&tmp), &target, "\u{FEFF}hello\nworld\n").unwrap();
        assert_eq!(read_text_bom_tolerant(&target).unwrap(), "hello\nworld\n");

        let esc = tmp.join("..").join("escape.md");
        assert!(ensure_within_repo(&tmp, &esc).is_err());

        let _ = fs::remove_dir_all(&tmp);
    }

    #[test]
    fn test_ntfs_junction_roundtrip() {
        let tmp = std::env::temp_dir().join(format!("gladron_junc_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&tmp);
        let target = tmp.join(".agents").join("skills");
        fs::create_dir_all(&target).unwrap();
        fs::write(target.join("SKILL.md"), "# Skill\n").unwrap();

        let link = tmp.join(".claude").join("skills");
        create_ntfs_junction(Some(&tmp), &link, &target).unwrap();
        assert!(link.join("SKILL.md").is_file());
        assert!(is_symlink_or_reparse(&link));

        let _ = fs::remove_dir_all(&tmp);
    }
}
