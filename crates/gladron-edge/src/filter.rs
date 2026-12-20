//! Lossless `>4 KB` SQLite FTS5 command output filter.
//! Small outputs (`<= 4096` bytes) pass through untouched.

use std::io::{self, Read, Write};
use std::path::Path;

use jiff::Timestamp;
use rusqlite::params;
use sha2::{Digest, Sha256};

use gladron_core::paths::{repo_index_dir, resolve_repo_root};
use gladron_core::sqlite_wal::{connect_wal, init_output_cache_schema, with_immediate_tx};
use gladron_core::Result;

pub const EXTERNALIZE_THRESHOLD_BYTES: usize = 4_096;
const CHUNK_LINES: usize = 40;

pub fn summarize_command_output(label: &str, raw: &str) -> String {
    let low = label.to_ascii_lowercase();
    let lines: Vec<&str> = raw.lines().collect();
    let mut kept: Vec<&str> = Vec::new();
    for line in &lines {
        let s = line.trim();
        if s.is_empty() {
            continue;
        }
        let is_err = s.contains("ERROR")
            || s.contains("FAILED")
            || s.contains("FAIL ")
            || s.contains("error[")
            || s.contains("error:")
            || s.contains("warning:")
            || s.contains("panicked at")
            || s.contains("AssertionError")
            || s.contains("not ok ");
        let is_summary = s.contains(" passed")
            || s.contains(" failed")
            || s.contains("test result:")
            || s.starts_with("Finished ")
            || s.starts_with("Build ")
            || s.starts_with("TOTAL")
            || s.starts_with("diff --git ")
            || s.starts_with("@@ ");

        if is_err || is_summary || (!low.contains("pytest") && !low.contains("cargo") && kept.len() < 12)
        {
            kept.push(*line);
            if kept.len() >= 80 {
                break;
            }
        }
    }
    if kept.is_empty() {
        kept.extend(lines.iter().rev().take(20).rev().copied());
    }
    kept.join("\n")
}

pub fn store_output_and_summarize(index_dir: &Path, label: &str, raw: &str) -> Result<String> {
    let total_bytes = raw.len();
    if total_bytes <= EXTERNALIZE_THRESHOLD_BYTES {
        return Ok(raw.to_string());
    }
    let lines: Vec<&str> = raw.lines().collect();
    let total_lines = lines.len();
    let mut hasher = Sha256::new();
    hasher.update(label.as_bytes());
    hasher.update(raw.as_bytes());
    let output_id = format!("out_{}", hex::encode(&hasher.finalize()[..6]));
    let now = Timestamp::now().to_string();

    let db_path = index_dir.join("output_cache.db");
    let conn = connect_wal(&db_path)?;
    init_output_cache_schema(&conn)?;

    with_immediate_tx(&conn, |tx| {
        tx.execute(
            "INSERT OR REPLACE INTO output_meta (output_id, label, total_bytes, total_lines, raw_text, created_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
            params![
                output_id,
                label,
                total_bytes as i64,
                total_lines as i64,
                raw,
                now
            ],
        )?;
        tx.execute(
            "DELETE FROM outputs_fts WHERE output_id = ?1",
            params![output_id],
        )?;
        for (idx, chunk) in lines.chunks(CHUNK_LINES).enumerate() {
            let start = idx * CHUNK_LINES + 1;
            let end = start + chunk.len().saturating_sub(1);
            let content = chunk.join("\n");
            tx.execute(
                "INSERT INTO outputs_fts (output_id, start_line, end_line, content) VALUES (?1, ?2, ?3, ?4)",
                params![output_id, start as i64, end as i64, content],
            )?;
        }
        Ok(())
    })?;

    let summary = summarize_command_output(label, raw);
    Ok(format!(
        "[gladron-edge externalized: output_id={output_id} bytes={total_bytes} lines={total_lines} — query via gladron_query_output]\n{summary}\n"
    ))
}

pub fn run_filter(label: &str, start_dir: &Path) -> Result<()> {
    let mut raw = String::new();
    io::stdin().read_to_string(&mut raw)?;
    let repo_root = resolve_repo_root(start_dir);
    let index_dir = repo_index_dir(&repo_root);
    let out = store_output_and_summarize(&index_dir, label, &raw)?;
    io::stdout().write_all(out.as_bytes())?;
    io::stdout().flush()?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_filter_passthrough_and_externalize() {
        let small = "ok\n";
        let dir = std::env::temp_dir().join(format!("gladron_filter_test_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        assert_eq!(store_output_and_summarize(&dir, "pytest", small).unwrap(), small);

        let big = (0..300)
            .map(|i| format!("line {i}: noise noise noise ERROR failure_{i}"))
            .collect::<Vec<_>>()
            .join("\n");
        let ext = store_output_and_summarize(&dir, "pytest", &big).unwrap();
        assert!(ext.contains("output_id=out_"));
        assert!(ext.contains("gladron_query_output"));

        let _ = std::fs::remove_dir_all(&dir);
    }
}
