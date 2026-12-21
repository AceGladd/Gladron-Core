//! Redaction-first lossless `>4 KB` SQLite FTS5 command output filter.
//! Small outputs (`<= 4096` bytes) are redacted for secrets and passed through cleanly.
//! Large outputs store full permitted text in SQLite FTS5 and return a compact first-error +
//! distinct-error-cluster + pass/fail count summary with a paged `gladron_query_output` handle.

use std::collections::HashSet;
use std::io::{self, Read, Write};
use std::path::Path;

use jiff::Timestamp;
use rusqlite::params;
use sha2::{Digest, Sha256};

use gladron_core::paths::{repo_index_dir, resolve_repo_root};
use gladron_core::redact::{redact_text, scan_secret_findings};
use gladron_core::sqlite_wal::{connect_wal, init_output_cache_schema, with_immediate_tx};
use gladron_core::Result;

pub const EXTERNALIZE_THRESHOLD_BYTES: usize = 4_096;
const CHUNK_LINES: usize = 40;

fn normalize_error_cluster_key(line: &str) -> String {
    line.chars()
        .map(|c| if c.is_ascii_digit() { '#' } else { c })
        .take(64)
        .collect()
}

pub fn summarize_command_output(label: &str, cleaned_raw: &str) -> String {
    let low = label.to_ascii_lowercase();
    let lines: Vec<&str> = cleaned_raw.lines().collect();
    let mut first_error: Option<(usize, &str)> = None;
    let mut distinct_errors: Vec<String> = Vec::new();
    let mut seen_clusters: HashSet<String> = HashSet::new();
    let mut summaries: Vec<&str> = Vec::new();
    let mut total_error_lines = 0usize;

    for (idx, line) in lines.iter().enumerate() {
        let s = line.trim();
        if s.is_empty() {
            continue;
        }
        let is_err = s.contains("ERROR")
            || s.contains("FAILED")
            || s.contains("FAIL ")
            || s.starts_with("FAIL:")
            || s.contains("error[")
            || s.contains("error:")
            || s.contains("panicked at")
            || s.contains("AssertionError")
            || s.contains("Traceback (most recent")
            || s.contains("not ok ");
        let is_summary = s.contains(" passed")
            || s.contains(" failed")
            || s.contains("test result:")
            || s.starts_with("Finished ")
            || s.starts_with("Build ")
            || s.starts_with("TOTAL")
            || s.starts_with("Test Files ")
            || s.starts_with("Tests ")
            || s.starts_with("diff --git ")
            || s.starts_with("@@ ");

        if is_err {
            total_error_lines += 1;
            if first_error.is_none() {
                first_error = Some((idx + 1, *line));
            }
            let key = normalize_error_cluster_key(s);
            if seen_clusters.insert(key) && distinct_errors.len() < 12 {
                distinct_errors.push(format!("L{}: {}", idx + 1, line.chars().take(200).collect::<String>()));
            }
        } else if is_summary && summaries.len() < 20 {
            summaries.push(*line);
        }
    }

    let mut out: Vec<String> = Vec::new();
    if let Some((ln, text)) = first_error {
        out.push(format!(
            "FIRST_ERROR (line {ln}, total_error_lines={total_error_lines}): {}",
            text.chars().take(200).collect::<String>()
        ));
    }
    if distinct_errors.len() > 1 {
        out.push("DISTINCT_ERROR_CLUSTERS:".to_string());
        for err in &distinct_errors[1..] {
            out.push(format!("  {err}"));
        }
    }
    if !summaries.is_empty() {
        out.push("SUMMARY:".to_string());
        for s in summaries {
            out.push(format!("  {}", s.chars().take(200).collect::<String>()));
        }
    }
    if out.is_empty() {
        let tail_limit = if low.contains("pytest") || low.contains("cargo") { 12 } else { 20 };
        out.extend(
            lines
                .iter()
                .rev()
                .take(tail_limit)
                .rev()
                .map(|l| l.chars().take(200).collect::<String>()),
        );
    }
    out.join("\n")
}

pub fn store_output_and_summarize(index_dir: &Path, label: &str, raw: &str) -> Result<String> {
    // Redact secrets, <private> blocks, and hidden Unicode BEFORE any SQLite FTS5 storage or output.
    let secret_hits = scan_secret_findings(raw).len();
    let cleaned = redact_text(raw);
    let raw_recoverable = secret_hits == 0;

    let total_bytes = cleaned.len();
    if total_bytes <= EXTERNALIZE_THRESHOLD_BYTES {
        return Ok(cleaned);
    }
    let lines: Vec<&str> = cleaned.lines().collect();
    let total_lines = lines.len();
    let mut hasher = Sha256::new();
    hasher.update(label.as_bytes());
    hasher.update(cleaned.as_bytes());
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
                cleaned,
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

    let summary = summarize_command_output(label, &cleaned);
    Ok(format!(
        "[gladron-edge externalized: output_id={output_id} bytes={total_bytes} lines={total_lines} redactions={secret_hits} raw_recoverable={raw_recoverable} — query via gladron_query_output]\n{summary}\n"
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

        let mut lines: Vec<String> = (0..300)
            .map(|i| format!("line {i}: noise noise noise status=ok"))
            .collect();
        lines[120] = "ERROR first_root_cause key=sk-ant-1234567890abcdefghijklmnop".to_string();
        lines[240] = "FAILED tests/test_auth.py::test_login".to_string();
        let big = lines.join("\n");
        let ext = store_output_and_summarize(&dir, "pytest", &big).unwrap();
        assert!(ext.contains("output_id=out_"));
        assert!(ext.contains("gladron_query_output"));
        assert!(ext.contains("FIRST_ERROR (line 121"));
        assert!(ext.contains("redactions=1"));
        assert!(ext.contains("raw_recoverable=false"));
        assert!(!ext.contains("sk-ant-1234567890"));

        let _ = std::fs::remove_dir_all(&dir);
    }
}
