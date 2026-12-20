//! Fast (`<500 ms`) deterministic repository doctor probe returning compact JSON.

use std::fs;
use std::path::Path;
use std::time::Instant;

use serde_json::{json, Value};

use gladron_core::fs_safe::{is_symlink_or_reparse, read_text_bom_tolerant};
use gladron_core::memory::{lint_brain_hygiene, queue_depth, validate_size_caps};
use gladron_core::paths::{detect_storage_hazard, repo_index_dir, resolve_repo_root, to_forward_slashes};
use gladron_core::redact::scan_findings;
use gladron_core::sqlite_wal::connect_readonly;

pub fn run_doctor_fast(start_dir: &Path) -> Value {
    let started = Instant::now();
    let repo_root = resolve_repo_root(start_dir);
    let brain_root = repo_root.join(".devbrain");
    let index_dir = repo_index_dir(&repo_root);

    let storage_hazard = detect_storage_hazard(&repo_root);
    let agents_override_shadow = repo_root.join("AGENTS.override.md").is_file();
    let size_caps = validate_size_caps(&repo_root, &brain_root);

    let mut pii_secret_findings = 0usize;
    if brain_root.is_dir() {
        if let Ok(rd) = fs::read_dir(&brain_root) {
            for entry in rd.flatten() {
                let p = entry.path();
                if p.extension().and_then(|s| s.to_str()) == Some("md") {
                    if let Ok(text) = read_text_bom_tolerant(&p) {
                        pii_secret_findings += scan_findings(&text).len();
                    }
                }
            }
        }
    }

    let symlink_gitignore = is_symlink_or_reparse(&repo_root.join(".gitignore"));
    let symlink_devbrain = is_symlink_or_reparse(&brain_root);

    let index_db = index_dir.join("index.sqlite");
    let wal_status = if index_db.is_file() {
        connect_readonly(&index_db)
            .and_then(|c| {
                c.query_row("PRAGMA journal_mode", [], |r| r.get::<_, String>(0))
                    .map_err(Into::into)
            })
            .unwrap_or_else(|_| "error".into())
    } else {
        "uninitialized".into()
    };

    let brain_hygiene = lint_brain_hygiene(&repo_root, &brain_root, 14);
    let duration_ms = (started.elapsed().as_secs_f64() * 1000.0 * 100.0).round() / 100.0;

    json!({
        "ok": !symlink_gitignore && !symlink_devbrain && size_caps.is_empty(),
        "repo_root": to_forward_slashes(&repo_root),
        "storage_hazard": storage_hazard,
        "agents_override_shadow": agents_override_shadow,
        "size_caps": size_caps,
        "pii_secret_findings": pii_secret_findings,
        "symlink_safety": {
            "gitignore_is_symlink": symlink_gitignore,
            "devbrain_is_symlink": symlink_devbrain,
        },
        "sqlite_wal_status": wal_status,
        "queue_depth": queue_depth(&index_dir),
        "brain_hygiene": brain_hygiene,
        "duration_ms": duration_ms,
    })
}
