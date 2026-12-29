//! Next-gen portable `.devbrain/` memory primitives:
//! Turkish/English normalization, BOM-tolerant `Glossary.md` synonym expansion,
//! hard size-cap validation, bi-temporal lessons, `beads`-style `tasks.jsonl`,
//! append-only index sync queue, and 3-tier progressive recall.

use std::collections::{HashMap, HashSet};
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::time::UNIX_EPOCH;

use jiff::Timestamp;
use rusqlite::params;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::fs_safe::{atomic_write_text, read_text_bom_tolerant};
use crate::redact::{redact_text, scan_findings};
use crate::sqlite_wal::{connect_wal, init_index_schema, with_immediate_tx};
use crate::{GladronError, Result};

pub const LAST_SESSION_MAX_CHARS: usize = 4_500;
pub const THREADS_MAX_CHARS: usize = 8_000;
pub const AGENTS_MAX_LINES: usize = 250;
pub const RULE_MAX_BYTES: usize = 24_000;

/// Recursively collect portable `.md` files inside `.devbrain/` (including `knowledge/*.md`),
/// skipping runtime/cache/migration folders. Returns sorted `(rel_posix, abs_path)` pairs.
pub fn collect_devbrain_markdown_files(brain_root: &Path) -> Vec<(String, PathBuf)> {
    let mut results: Vec<(String, PathBuf)> = Vec::new();
    if !brain_root.is_dir() {
        return results;
    }
    let mut stack = vec![brain_root.to_path_buf()];
    while let Some(dir) = stack.pop() {
        let Ok(rd) = fs::read_dir(&dir) else {
            continue;
        };
        for entry in rd.flatten() {
            let p = entry.path();
            let name = p
                .file_name()
                .and_then(|s| s.to_str())
                .unwrap_or("")
                .to_ascii_lowercase();
            if p.is_dir() {
                if matches!(
                    name.as_str(),
                    ".runtime" | ".legacy_migrated" | ".git" | "scripts" | "node_modules" | "target"
                ) {
                    continue;
                }
                stack.push(p);
            } else if p.is_file() && p.extension().and_then(|s| s.to_str()) == Some("md") {
                let rel = p
                    .strip_prefix(brain_root)
                    .unwrap_or(&p)
                    .to_string_lossy()
                    .replace('\\', "/");
                results.push((rel, p));
            }
        }
    }
    results.sort_by(|a, b| a.0.cmp(&b.0));
    results
}

/// Bi-temporal lesson record stored in `index.sqlite` and mirrored to `.devbrain/Lessons.md`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LessonRecord {
    pub id: String,
    pub slug: String,
    pub text: String,
    /// `confirmed` | `candidate` | `superseded`
    pub status: String,
    pub valid_from: String,
    pub superseded_by: Option<String>,
    pub evidence_receipt: String,
    pub scope_globs: Vec<String>,
    pub updated_at: String,
}

/// `beads`-style task graph entry stored in `.devbrain/tasks.jsonl`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TaskEntry {
    pub id: String,
    pub title: String,
    /// `ready` | `claimed` | `blocked` | `done`
    pub status: String,
    pub blocked_by: Vec<String>,
    pub claimed_by_session: Option<String>,
    pub updated_at: String,
}

/// Size-cap violation returned by `validate_size_caps`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SizeCapViolation {
    pub file: String,
    pub metric: String,
    pub actual: usize,
    pub limit: usize,
}

/// Compact recall hit returned by 3-tier `gladron_brain_recall` (`mode = "search"`).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RecallHit {
    pub id: String,
    pub source: String,
    pub heading: String,
    pub score: f64,
    pub snippet: String,
}

/// Auto-captured session observation record stored in `observations` + `observations.jsonl`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ObservationRecord {
    pub id: String,
    pub ts: String,
    pub client: String,
    pub event: String,
    pub tool: String,
    pub target: String,
    pub summary: String,
}

/// Combined OKM freshness, wiki-link integrity, TR/EN contradiction, CacheLint, and token report.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BrainHygieneReport {
    pub freshness_warnings: Vec<String>,
    pub broken_links: Vec<String>,
    #[serde(default)]
    pub contradictions: Vec<String>,
    #[serde(default)]
    pub cache_lint_warnings: Vec<String>,
    #[serde(default)]
    pub indexed_md_files: usize,
    pub context_tokens_estimate: usize,
}

/// Normalize text with an ASCII fast-path plus Turkish morphological folding (`İ/I/ı/ş/ğ/ü/ö/ç`).
pub fn normalize_tr_en(input: &str) -> String {
    if input.is_ascii() {
        return input
            .chars()
            .map(|c| {
                if c.is_ascii_alphanumeric() {
                    c.to_ascii_lowercase()
                } else {
                    ' '
                }
            })
            .collect::<String>()
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ");
    }

    let mut out = String::with_capacity(input.len());
    for c in input.chars() {
        match c {
            'İ' | 'I' | 'ı' | 'i' => out.push('i'),
            'Ş' | 'ş' => out.push('s'),
            'Ğ' | 'ğ' => out.push('g'),
            'Ü' | 'ü' => out.push('u'),
            'Ö' | 'ö' => out.push('o'),
            'Ç' | 'ç' => out.push('c'),
            '-' | '_' | '/' | '\\' => out.push(' '),
            other if other.is_alphanumeric() => {
                for lc in other.to_lowercase() {
                    out.push(lc);
                }
            }
            _ => out.push(' '),
        }
    }
    out.split_whitespace().collect::<Vec<_>>().join(" ")
}

/// Parse UTF-8 BOM-tolerant `Glossary.md` (both root and `knowledge/Glossary.md`).
/// Supports both `key: val1, val2` and bidirectional `a = b = c` equivalence chains.
pub fn load_glossary_synonyms(brain_root: &Path) -> HashMap<String, Vec<String>> {
    let mut map: HashMap<String, Vec<String>> = HashMap::new();
    let mut add_syn = |k: &str, v: &str| {
        if k.is_empty() || v.is_empty() || k == v {
            return;
        }
        let entry = map.entry(k.to_string()).or_default();
        if entry.len() < 24 && !entry.iter().any(|x| x == v) {
            entry.push(v.to_string());
        }
    };

    for path in [
        brain_root.join("Glossary.md"),
        brain_root.join("knowledge").join("Glossary.md"),
    ] {
        let Ok(raw) = read_text_bom_tolerant(&path) else {
            continue;
        };
        for line in raw.lines() {
            let trimmed = line.trim().trim_start_matches('-').trim_start_matches('*').trim();
            if trimmed.is_empty() || trimmed.starts_with('#') {
                continue;
            }
            let colon_pos = trimmed.find(':');
            let eq_pos = trimmed.find('=');
            match (colon_pos, eq_pos) {
                (Some(c), Some(e)) if c < e => {
                    let key = normalize_tr_en(&trimmed[..c]);
                    let vals: Vec<String> = trimmed[c + 1..]
                        .split([',', ';', '|', '='])
                        .map(normalize_tr_en)
                        .filter(|s| !s.is_empty())
                        .collect();
                    for v in &vals {
                        add_syn(&key, v);
                        if v.split_whitespace().count() == 1 && v.len() >= 3 {
                            add_syn(v, &key);
                        }
                    }
                }
                (Some(c), None) => {
                    let key = normalize_tr_en(&trimmed[..c]);
                    let vals: Vec<String> = trimmed[c + 1..]
                        .split([',', ';', '|'])
                        .map(normalize_tr_en)
                        .filter(|s| !s.is_empty())
                        .collect();
                    for v in &vals {
                        add_syn(&key, v);
                        if v.split_whitespace().count() == 1 && v.len() >= 3 {
                            add_syn(v, &key);
                        }
                    }
                }
                (_, Some(_)) => {
                    let terms: Vec<String> = trimmed
                        .split(['=', ',', ';', '|'])
                        .map(normalize_tr_en)
                        .filter(|s| !s.is_empty())
                        .take(16)
                        .collect();
                    for (i, left) in terms.iter().enumerate() {
                        for (j, right) in terms.iter().enumerate() {
                            if i != j {
                                add_syn(left, right);
                            }
                        }
                    }
                }
                (None, None) => {}
            }
        }
    }
    map
}

/// Expand query tokens using `Glossary.md` synonyms (unigrams + bigrams), with single-short-identifier fallback.
pub fn expand_query_tokens(query: &str, glossary: &HashMap<String, Vec<String>>) -> Vec<String> {
    let norm = normalize_tr_en(query);
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    let tokens: Vec<&str> = norm.split_whitespace().collect();
    let push_syns = |key: &str, out: &mut Vec<String>, seen: &mut HashSet<String>| {
        if let Some(syns) = glossary.get(key) {
            for syn in syns {
                for sub in syn.split_whitespace() {
                    if out.len() >= 24 {
                        return;
                    }
                    if sub.len() >= 2 && seen.insert(sub.to_string()) {
                        out.push(sub.to_string());
                    }
                }
            }
        }
    };

    for tok in &tokens {
        if (tok.len() >= 2 || tokens.len() == 1) && seen.insert((*tok).to_string()) {
            out.push((*tok).to_string());
        }
    }
    if tokens.len() >= 2 {
        for pair in tokens.windows(2) {
            let bigram = format!("{} {}", pair[0], pair[1]);
            push_syns(&bigram, &mut out, &mut seen);
        }
    }
    for tok in &tokens {
        push_syns(tok, &mut out, &mut seen);
    }
    out
}

/// Validate `.devbrain/` and agent-rule hard size caps.
pub fn validate_size_caps(repo_root: &Path, brain_root: &Path) -> Vec<SizeCapViolation> {
    let mut violations = Vec::new();

    let last_session = brain_root.join("Last-Session.md");
    if let Ok(text) = read_text_bom_tolerant(&last_session) {
        let chars = text.chars().count();
        if chars > LAST_SESSION_MAX_CHARS {
            violations.push(SizeCapViolation {
                file: ".devbrain/Last-Session.md".into(),
                metric: "chars".into(),
                actual: chars,
                limit: LAST_SESSION_MAX_CHARS,
            });
        }
    }

    let threads = brain_root.join("Threads.md");
    if let Ok(text) = read_text_bom_tolerant(&threads) {
        let chars = text.chars().count();
        if chars > THREADS_MAX_CHARS {
            violations.push(SizeCapViolation {
                file: ".devbrain/Threads.md".into(),
                metric: "chars".into(),
                actual: chars,
                limit: THREADS_MAX_CHARS,
            });
        }
    }

    let agents = repo_root.join("AGENTS.md");
    if let Ok(text) = read_text_bom_tolerant(&agents) {
        let lines = text.lines().count();
        if lines >= AGENTS_MAX_LINES {
            violations.push(SizeCapViolation {
                file: "AGENTS.md".into(),
                metric: "lines".into(),
                actual: lines,
                limit: AGENTS_MAX_LINES,
            });
        }
    }

    let rules_dir = repo_root.join(".agents").join("rules");
    if let Ok(rd) = fs::read_dir(&rules_dir) {
        for entry in rd.flatten() {
            let p = entry.path();
            if p.extension().and_then(|s| s.to_str()) == Some("md") {
                if let Ok(meta) = fs::metadata(&p) {
                    let bytes = meta.len() as usize;
                    if bytes >= RULE_MAX_BYTES {
                        let name = p
                            .file_name()
                            .and_then(|s| s.to_str())
                            .unwrap_or("rule.md");
                        violations.push(SizeCapViolation {
                            file: format!(".agents/rules/{name}"),
                            metric: "bytes".into(),
                            actual: bytes,
                            limit: RULE_MAX_BYTES,
                        });
                    }
                }
            }
        }
    }

    violations
}

/// Append a single serialized JSON line in one `write_all` syscall to prevent concurrent
/// interleaving across parallel hook processes, with optional bounded tail rotation.
pub fn append_jsonl_line(
    path: &Path,
    line_json: &str,
    max_bytes: u64,
    keep_tail_lines: usize,
) -> Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let clean = line_json.replace(['\r', '\n'], " ");
    let mut buf = Vec::with_capacity(clean.len() + 1);
    buf.extend_from_slice(clean.as_bytes());
    buf.push(b'\n');

    {
        let mut file = OpenOptions::new().create(true).append(true).open(path)?;
        file.write_all(&buf)?;
    }

    if max_bytes > 0 && keep_tail_lines > 0 {
        if let Ok(meta) = fs::metadata(path) {
            if meta.len() > max_bytes {
                let _ = compact_jsonl_tail(path, keep_tail_lines);
            }
        }
    }
    Ok(())
}

fn compact_jsonl_tail(path: &Path, keep_tail_lines: usize) -> Result<()> {
    let raw = read_text_bom_tolerant(path)?;
    let valid_lines: Vec<&str> = raw
        .lines()
        .map(str::trim)
        .filter(|l| !l.is_empty() && serde_json::from_str::<serde_json::Value>(l).is_ok())
        .collect();
    let start = valid_lines.len().saturating_sub(keep_tail_lines);
    let mut compacted = valid_lines[start..].join("\n");
    if !compacted.is_empty() {
        compacted.push('\n');
    }
    let _ = atomic_write_text(None, path, &compacted);
    Ok(())
}

/// Append a lightweight index-refresh event to `<index_dir>/queue/events.jsonl` (<5 ms).
pub fn enqueue_index_sync(index_dir: &Path, client: &str, event: &str) -> Result<()> {
    let qfile = index_dir.join("queue").join("events.jsonl");
    let rec = serde_json::json!({
        "ts": Timestamp::now().to_string(),
        "client": client,
        "event": event,
    });
    append_jsonl_line(&qfile, &serde_json::to_string(&rec)?, 262_144, 500)
}

/// Count pending lines inside `<index_dir>/queue/events.jsonl`.
pub fn queue_depth(index_dir: &Path) -> usize {
    let qfile = index_dir.join("queue").join("events.jsonl");
    read_text_bom_tolerant(&qfile)
        .map(|s| s.lines().filter(|l| !l.trim().is_empty()).count())
        .unwrap_or(0)
}

/// Load `beads`-style task graph from `.devbrain/tasks.jsonl`.
pub fn load_tasks(brain_root: &Path) -> Vec<TaskEntry> {
    let path = brain_root.join("tasks.jsonl");
    let Ok(raw) = read_text_bom_tolerant(&path) else {
        return Vec::new();
    };
    raw.lines()
        .filter(|l| !l.trim().is_empty())
        .filter_map(|l| serde_json::from_str::<TaskEntry>(l).ok())
        .collect()
}

/// Persist `beads`-style task graph atomically to `.devbrain/tasks.jsonl`.
pub fn save_tasks(repo_root: &Path, brain_root: &Path, tasks: &[TaskEntry]) -> Result<()> {
    let path = brain_root.join("tasks.jsonl");
    let mut out = String::new();
    for t in tasks {
        out.push_str(&serde_json::to_string(t)?);
        out.push('\n');
    }
    atomic_write_text(Some(repo_root), &path, &out)?;
    Ok(())
}

/// Parse portable markdown lesson lines from `.devbrain/Lessons.md` and `.devbrain/knowledge/Lessons.md`
/// and seed any missing slugs into SQLite `lessons` (`INSERT OR IGNORE`) so machine-local cache rebuilds
/// or legacy migrations never lose curated lessons.
pub fn hydrate_lessons_from_markdown(
    brain_root: &Path,
    conn: &rusqlite::Connection,
) -> Result<usize> {
    let mut parsed: Vec<(String, String, String, String, String, Vec<String>)> = Vec::new();
    let mut idx_by_slug: HashMap<String, usize> = HashMap::new();
    let now = Timestamp::now().to_string();

    for candidate in [
        brain_root.join("Lessons.md"),
        brain_root.join("knowledge").join("Lessons.md"),
    ] {
        let Ok(raw) = read_text_bom_tolerant(&candidate) else {
            continue;
        };
        let mut section_status = "confirmed";
        for line in raw.lines() {
            let trimmed = line.trim();
            if trimmed.starts_with('#') {
                let low = trimmed.to_ascii_lowercase();
                if low.contains("candidate") {
                    section_status = "candidate";
                } else if low.contains("superseded") {
                    section_status = "superseded";
                } else {
                    section_status = "confirmed";
                }
                continue;
            }
            if !(trimmed.starts_with("- ") || trimmed.starts_with("* ")) {
                continue;
            }
            let body_line = trimmed[2..].trim();
            // Extract backtick-wrapped slug: `- **[status] \`slug\`** ...` or `- **\`slug\`** ...`
            let Some(bt_start) = body_line.find('`') else {
                continue;
            };
            let rest_after_bt = &body_line[bt_start + 1..];
            let Some(bt_end) = rest_after_bt.find('`') else {
                continue;
            };
            let raw_slug = &rest_after_bt[..bt_end];
            let clean_slug = normalize_tr_en(raw_slug).replace(' ', "-");
            if clean_slug.is_empty() {
                continue;
            }
            let prefix = &body_line[..bt_start].to_ascii_lowercase();
            let status = if prefix.contains("[candidate]") {
                "candidate"
            } else if prefix.contains("[superseded]") {
                "superseded"
            } else if prefix.contains("[confirmed]") {
                "confirmed"
            } else {
                section_status
            };
            let after_slug = &rest_after_bt[bt_end + 1..];
            let Some(colon_idx) = after_slug.find(':') else {
                continue;
            };
            let meta_between = after_slug[..colon_idx].trim();
            let valid_from = if let (Some(lp), Some(rp)) = (meta_between.find('('), meta_between.rfind(')')) {
                let inside = meta_between[lp + 1..rp].trim();
                if inside.contains('T') && inside.len() >= 19 {
                    inside.to_string()
                } else {
                    now.clone()
                }
            } else {
                now.clone()
            };

            let mut text = after_slug[colon_idx + 1..].trim().to_string();
            let mut receipt = String::new();
            if let Some(r_idx) = text.rfind(" [receipt: ") {
                if text.ends_with(']') {
                    receipt = text[r_idx + 11..text.len() - 1].trim().to_string();
                    text = text[..r_idx].trim().to_string();
                }
            }
            let mut globs: Vec<String> = Vec::new();
            if let Some(s_idx) = text.rfind("_(scope: ") {
                if text.ends_with(")_") {
                    let scope_raw = &text[s_idx + 9..text.len() - 2];
                    globs = scope_raw
                        .split(',')
                        .map(|s| s.trim().to_string())
                        .filter(|s| !s.is_empty())
                        .collect();
                    text = text[..s_idx].trim().to_string();
                }
            }
            // Also check for `[receipt: ...]` preceding `_(scope: ...)_`
            if receipt.is_empty() {
                if let Some(r_idx) = text.rfind(" [receipt: ") {
                    if text.ends_with(']') {
                        receipt = text[r_idx + 11..text.len() - 1].trim().to_string();
                        text = text[..r_idx].trim().to_string();
                    }
                }
            }
            if text.is_empty() {
                continue;
            }
            if let Some(&existing_idx) = idx_by_slug.get(&clean_slug) {
                // Backfill missing scope_globs or receipt from legacy `knowledge/Lessons.md` without overwriting text.
                if parsed[existing_idx].5.is_empty() && !globs.is_empty() {
                    parsed[existing_idx].5 = globs;
                }
                if parsed[existing_idx].4.is_empty() && !receipt.is_empty() {
                    parsed[existing_idx].4 = receipt;
                }
                continue;
            }
            idx_by_slug.insert(clean_slug.clone(), parsed.len());
            parsed.push((clean_slug, text, status.to_string(), valid_from, receipt, globs));
        }
    }

    if parsed.is_empty() {
        return Ok(0);
    }

    let mut inserted = 0usize;
    with_immediate_tx(conn, |tx| {
        for (slug, text, status, valid_from, receipt, globs) in &parsed {
            let id = {
                let mut h = Sha256::new();
                h.update(slug.as_bytes());
                format!("les_{}", hex::encode(&h.finalize()[..6]))
            };
            let globs_json = serde_json::to_string(globs)?;
            let changed = tx.execute(
                "INSERT OR IGNORE INTO lessons (id, slug, text, status, valid_from, superseded_by, evidence_receipt, scope_globs, updated_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, NULL, ?6, ?7, ?8)",
                params![id, slug, text, status, valid_from, receipt, globs_json, now],
            )?;
            if changed == 0 && !globs.is_empty() {
                let _ = tx.execute(
                    "UPDATE lessons SET scope_globs = ?1 WHERE slug = ?2 AND (scope_globs = '[]' OR scope_globs = '')",
                    params![globs_json, slug],
                );
            }
            inserted += changed;
        }
        Ok(())
    })?;
    Ok(inserted)
}

fn truncate_word_boundary(text: &str, max_chars: usize) -> String {
    if text.chars().count() <= max_chars {
        return text.to_string();
    }
    let slice: String = text.chars().take(max_chars.saturating_sub(3)).collect();
    if let Some(pos) = slice.rfind(' ') {
        if pos > max_chars / 2 {
            return format!("{}...", slice[..pos].trim_end());
        }
    }
    format!("{}...", slice.trim_end())
}

/// Idempotently append a dated, redacted handoff entry to `.devbrain/Journal.md`.
pub fn append_journal_entry(repo_root: &Path, brain_root: &Path, summary: &str) -> Result<()> {
    append_journal_entry_with_tag(repo_root, brain_root, summary, None)
}

/// Idempotently append a dated, tagged, word-boundary-safe handoff entry to `.devbrain/Journal.md`.
pub fn append_journal_entry_with_tag(
    repo_root: &Path,
    brain_root: &Path,
    summary: &str,
    tag: Option<&str>,
) -> Result<()> {
    let clean = redact_text(summary)
        .replace(['\r', '\n'], " ")
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ");
    if clean.is_empty() {
        return Ok(());
    }
    let capped = truncate_word_boundary(&clean, 600);
    let clean_tag = tag
        .map(|t| redact_text(t).replace(['`', '\r', '\n'], "").trim().to_string())
        .filter(|t| !t.is_empty())
        .unwrap_or_else(|| "checkpoint".to_string());
    let date_prefix: String = Timestamp::now().to_string().chars().take(10).collect();
    let entry = format!("- [{date_prefix}] `{clean_tag}`: {capped}");
    let journal_path = brain_root.join("Journal.md");
    let existing = read_text_bom_tolerant(&journal_path).unwrap_or_else(|_| "# Journal\n".to_string());
    let norm = existing.replace("\r\n", "\n");
    if norm
        .lines()
        .rev()
        .find(|l| !l.trim().is_empty())
        .is_some_and(|last| last.trim() == entry)
    {
        return Ok(());
    }
    let mut out = norm.trim_end().to_string();
    if out.is_empty() {
        out = "# Journal".to_string();
    }
    out.push('\n');
    if !out.ends_with("\n\n") && out.lines().count() <= 1 {
        out.push('\n');
    }
    out.push_str(&entry);
    out.push('\n');
    fs::create_dir_all(brain_root)?;
    atomic_write_text(Some(repo_root), &journal_path, &out)?;
    Ok(())
}

/// Store a bi-temporal lesson in `index.sqlite` and mirror active lessons to `.devbrain/Lessons.md`.
#[allow(clippy::too_many_arguments)]
pub fn upsert_lesson(
    repo_root: &Path,
    brain_root: &Path,
    index_dir: &Path,
    slug: &str,
    text: &str,
    evidence_receipt: &str,
    supersedes: Option<&str>,
    status: &str,
    scope_globs: &[String],
) -> Result<LessonRecord> {
    let findings = scan_findings(text);
    if !findings.is_empty() {
        return Err(GladronError::Validation(format!(
            "Lesson rejected due to {} secret/PII/private finding(s)",
            findings.len()
        )));
    }
    let clean_slug = normalize_tr_en(slug).replace(' ', "-");
    if clean_slug.is_empty() {
        return Err(GladronError::Validation("Lesson slug cannot be empty".into()));
    }
    let now = Timestamp::now().to_string();
    let id = {
        let mut h = Sha256::new();
        h.update(clean_slug.as_bytes());
        format!("les_{}", hex::encode(&h.finalize()[..6]))
    };
    let clean_status = match status {
        "confirmed" | "superseded" => status.to_string(),
        _ => "candidate".to_string(),
    };
    let globs_json = serde_json::to_string(scope_globs)?;
    let db_path = index_dir.join("index.sqlite");
    let conn = connect_wal(&db_path)?;
    init_index_schema(&conn)?;
    // Hydrate existing portable lessons before updating & re-mirroring so no prior lessons are ever lost.
    let _ = hydrate_lessons_from_markdown(brain_root, &conn);

    with_immediate_tx(&conn, |tx| {
        if let Some(old_slug) = supersedes {
            let norm_old = normalize_tr_en(old_slug).replace(' ', "-");
            tx.execute(
                "UPDATE lessons SET status = 'superseded', superseded_by = ?1, updated_at = ?2 WHERE slug = ?3",
                params![clean_slug, now, norm_old],
            )?;
        }
        tx.execute(
            "INSERT INTO lessons (id, slug, text, status, valid_from, superseded_by, evidence_receipt, scope_globs, updated_at)
             VALUES (?1, ?2, ?3, ?4, ?5, NULL, ?6, ?7, ?8)
             ON CONFLICT(slug) DO UPDATE SET
               text = excluded.text,
               status = excluded.status,
               evidence_receipt = excluded.evidence_receipt,
               scope_globs = excluded.scope_globs,
               updated_at = excluded.updated_at",
            params![id, clean_slug, text, clean_status, now, evidence_receipt, globs_json, now],
        )?;
        Ok(())
    })?;

    let rec = LessonRecord {
        id,
        slug: clean_slug,
        text: text.to_string(),
        status: clean_status,
        valid_from: now.clone(),
        superseded_by: None,
        evidence_receipt: evidence_receipt.to_string(),
        scope_globs: scope_globs.to_vec(),
        updated_at: now,
    };

    sync_lessons_markdown(repo_root, brain_root, &conn)?;
    Ok(rec)
}

/// Mirror non-superseded lessons from `index.sqlite` to portable `.devbrain/Lessons.md`,
/// preserving `scope_globs` and `evidence_receipt` for lossless round-trips.
pub fn sync_lessons_markdown(
    repo_root: &Path,
    brain_root: &Path,
    conn: &rusqlite::Connection,
) -> Result<()> {
    let mut stmt = conn.prepare(
        "SELECT slug, text, status, valid_from, evidence_receipt, scope_globs
         FROM lessons WHERE status != 'superseded' ORDER BY slug ASC",
    )?;
    let rows = stmt.query_map([], |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, String>(1)?,
            r.get::<_, String>(2)?,
            r.get::<_, String>(3)?,
            r.get::<_, String>(4)?,
            r.get::<_, String>(5)?,
        ))
    })?;

    let mut md = String::from("# Lessons\n\n");
    for row in rows.flatten() {
        let (slug, text, status, valid_from, receipt, globs_raw) = row;
        let globs: Vec<String> = serde_json::from_str(&globs_raw).unwrap_or_default();
        let scope_part = if globs.is_empty() {
            String::new()
        } else {
            format!(" _(scope: {})_", globs.join(", "))
        };
        let receipt_part = if receipt.is_empty() {
            String::new()
        } else {
            format!(" [receipt: {receipt}]")
        };
        md.push_str(&format!(
            "- **[{status}] `{slug}`** ({valid_from}): {}{scope_part}{receipt_part}\n",
            redact_text(&text)
        ));
    }
    fs::create_dir_all(brain_root)?;
    atomic_write_text(Some(repo_root), &brain_root.join("Lessons.md"), &md)?;
    Ok(())
}

/// Push a heading section into `entries`, splitting oversized bullet lists into focused sub-chunks
/// so FTS5 snippets and `recall_get` remain surgical instead of returning a single 15 KB wall.
fn push_chunked_section(
    entries: &mut Vec<(String, String, String, String)>,
    source: &str,
    heading: &str,
    body: &str,
    idx: &mut usize,
) {
    let trimmed = body.trim();
    if trimmed.is_empty() {
        return;
    }
    const MAX_CHUNK_CHARS: usize = 1_200;
    if trimmed.chars().count() <= MAX_CHUNK_CHARS {
        entries.push((
            format!("{source}#{}", *idx),
            source.to_string(),
            heading.to_string(),
            trimmed.to_string(),
        ));
        *idx += 1;
        return;
    }
    let mut cur = String::new();
    for line in trimmed.lines() {
        let line_is_bullet = line.trim_start().starts_with("- ") || line.trim_start().starts_with("* ");
        if !cur.is_empty()
            && cur.chars().count() + line.chars().count() + 1 > MAX_CHUNK_CHARS
            && (line_is_bullet || cur.chars().count() >= MAX_CHUNK_CHARS / 2)
        {
            entries.push((
                format!("{source}#{}", *idx),
                source.to_string(),
                heading.to_string(),
                cur.trim().to_string(),
            ));
            *idx += 1;
            cur.clear();
        }
        cur.push_str(line);
        cur.push('\n');
    }
    if !cur.trim().is_empty() {
        entries.push((
            format!("{source}#{}", *idx),
            source.to_string(),
            heading.to_string(),
            cur.trim().to_string(),
        ));
        *idx += 1;
    }
}

fn compute_brain_fingerprint(md_files: &[(String, PathBuf)]) -> String {
    let mut h = Sha256::new();
    h.update(b"gladron-index-v2.3\n");
    for (rel, path) in md_files {
        h.update(rel.as_bytes());
        h.update(b"\t");
        if let Ok(meta) = fs::metadata(path) {
            h.update(meta.len().to_le_bytes());
            let mtime_ns = meta
                .modified()
                .ok()
                .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                .map(|d| d.as_nanos())
                .unwrap_or(0);
            h.update(mtime_ns.to_le_bytes());
        }
        h.update(b"\n");
    }
    hex::encode(h.finalize())
}

fn extract_line_lesson_slug(line: &str) -> Option<String> {
    let trimmed = line.trim();
    if !(trimmed.starts_with("- ") || trimmed.starts_with("* ")) {
        return None;
    }
    let body = trimmed[2..].trim();
    let bt_start = body.find('`')?;
    let rest = &body[bt_start + 1..];
    let bt_end = rest.find('`')?;
    let slug = normalize_tr_en(&rest[..bt_end]).replace(' ', "-");
    if slug.is_empty() { None } else { Some(slug) }
}

/// Recursively re-index `.devbrain/**/*.md` into `passages` + `passages_fts`, hydrate `lessons`,
/// deduplicate mirrored `knowledge/Lessons.md` slugs, strip `<private>` blocks, and drain pending
/// `<index_dir>/queue/events.jsonl` sync markers. Skips full re-index when fingerprint is unchanged.
pub fn refresh_brain_index(brain_root: &Path, index_dir: &Path) -> Result<usize> {
    let db_path = index_dir.join("index.sqlite");
    let conn = connect_wal(&db_path)?;
    init_index_schema(&conn)?;

    let md_files = collect_devbrain_markdown_files(brain_root);
    let fingerprint = compute_brain_fingerprint(&md_files);
    let prev_fp: Option<String> = conn
        .query_row(
            "SELECT value FROM meta WHERE key = 'brain_fingerprint'",
            [],
            |r| r.get(0),
        )
        .ok();
    let existing_count: i64 = conn
        .query_row("SELECT COUNT(*) FROM passages", [], |r| r.get(0))
        .unwrap_or(0);

    if prev_fp.as_deref() == Some(fingerprint.as_str()) && (existing_count > 0 || md_files.is_empty()) {
        let qfile = index_dir.join("queue").join("events.jsonl");
        if qfile.is_file() && fs::metadata(&qfile).map(|m| m.len() > 0).unwrap_or(false) {
            let _ = fs::write(&qfile, "");
        }
        return Ok(existing_count as usize);
    }

    let _ = hydrate_lessons_from_markdown(brain_root, &conn);
    let now = Timestamp::now().to_string();

    // Collect lesson slugs already present in root `Lessons.md` so mirrored copies in
    // `knowledge/Lessons.md` do not duplicate search passages while unique entries stay indexed.
    let mut root_lesson_slugs: HashSet<String> = HashSet::new();
    if let Ok(root_lessons_raw) = read_text_bom_tolerant(&brain_root.join("Lessons.md")) {
        for ln in root_lessons_raw.lines() {
            if let Some(slug) = extract_line_lesson_slug(ln) {
                root_lesson_slugs.insert(slug);
            }
        }
    }

    let mut entries: Vec<(String, String, String, String)> = Vec::new();
    for (source, p) in md_files {
        let Ok(raw) = read_text_bom_tolerant(&p) else {
            continue;
        };
        let cleaned = redact_text(&raw);
        let dedup_legacy_lessons =
            source == "knowledge/Lessons.md" && !root_lesson_slugs.is_empty();
        let mut heading = source.clone();
        let mut buf = String::new();
        let mut idx = 0usize;
        for line in cleaned.lines() {
            if let Some(h) = line.strip_prefix('#') {
                if !buf.trim().is_empty() {
                    push_chunked_section(&mut entries, &source, &heading, &buf, &mut idx);
                    buf.clear();
                }
                heading = h.trim_start_matches('#').trim().to_string();
            } else {
                if dedup_legacy_lessons {
                    if let Some(slug) = extract_line_lesson_slug(line) {
                        if root_lesson_slugs.contains(&slug) {
                            continue;
                        }
                    }
                }
                buf.push_str(line);
                buf.push('\n');
            }
        }
        if !buf.trim().is_empty() {
            push_chunked_section(&mut entries, &source, &heading, &buf, &mut idx);
        }
    }

    let count = entries.len();
    with_immediate_tx(&conn, |tx| {
        tx.execute("DELETE FROM passages", [])?;
        tx.execute("DELETE FROM passages_fts", [])?;
        for (id, source, heading, body) in &entries {
            tx.execute(
                "INSERT INTO passages (id, source, heading, body, updated_at) VALUES (?1, ?2, ?3, ?4, ?5)",
                params![id, source, heading, body, now],
            )?;
            tx.execute(
                "INSERT INTO passages_fts (id, source, heading, body) VALUES (?1, ?2, ?3, ?4)",
                params![id, source, heading, body],
            )?;
        }
        tx.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_indexed_at', ?1)",
            params![now],
        )?;
        tx.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('brain_fingerprint', ?1)",
            params![fingerprint],
        )?;
        Ok(())
    })?;

    // Drain processed sync queue events now that index.sqlite reflects current disk state.
    let qfile = index_dir.join("queue").join("events.jsonl");
    if qfile.is_file() {
        let _ = fs::write(&qfile, "");
    }
    Ok(count)
}

/// Multi-signal RRF (k=60) recall combining exact identifier match, FTS5 BM25 ASC, and Glossary synonyms.
pub fn recall_search(
    brain_root: &Path,
    index_dir: &Path,
    query: &str,
    limit: usize,
) -> Result<Vec<RecallHit>> {
    let glossary = load_glossary_synonyms(brain_root);
    let norm_raw = normalize_tr_en(query);
    let raw_tokens: Vec<String> = norm_raw
        .split_whitespace()
        .filter(|t| t.len() >= 2)
        .map(str::to_string)
        .collect();
    let expanded_tokens = expand_query_tokens(query, &glossary);
    if expanded_tokens.is_empty() {
        return Ok(Vec::new());
    }
    let db_path = index_dir.join("index.sqlite");
    let conn = connect_wal(&db_path)?;
    init_index_schema(&conn)?;

    let lim = limit.clamp(1, 20);
    let fetch_k = (lim * 4).clamp(16, 60) as i64;

    // Candidate map: id -> (source, heading, snippet, rrf_score)
    let mut rrf: HashMap<String, (String, String, String, f64)> = HashMap::new();
    let mut add_rank = |id: String, src: String, head: String, snip: String, rank1: usize, weight: f64| {
        let contrib = weight / (60.0 + rank1 as f64);
        rrf.entry(id)
            .and_modify(|e| {
                e.3 += contrib;
                if e.2.is_empty() && !snip.is_empty() {
                    e.2 = snip.clone();
                }
            })
            .or_insert((src, head, snip, contrib));
    };

    // Signal 1 (w=1.3): Exact identifier / literal phrase match preserving code tokens
    let trimmed_q = query.trim();
    if trimmed_q.len() >= 2 {
        let like_pat = format!("%{trimmed_q}%");
        if let Ok(mut stmt) = conn.prepare(
            "SELECT id, source, heading, substr(body, 1, 180)
             FROM passages
             WHERE heading LIKE ?1 OR body LIKE ?1
             LIMIT ?2",
        ) {
            if let Ok(rows) = stmt.query_map(params![like_pat, fetch_k], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, String>(3)?,
                ))
            }) {
                for (idx, row) in rows.flatten().enumerate() {
                    add_rank(row.0, row.1, row.2, row.3, idx + 1, 1.3);
                }
            }
        }
    }

    // Signal 2 (w=1.0): FTS5 BM25 ASC on direct normalized query terms
    let direct_tokens = if raw_tokens.is_empty() {
        &expanded_tokens
    } else {
        &raw_tokens
    };
    let direct_fts = direct_tokens
        .iter()
        .take(8)
        .map(|t| format!("\"{}\"*", t.replace('"', "")))
        .collect::<Vec<_>>()
        .join(" OR ");
    if let Ok(mut stmt) = conn.prepare(
        "SELECT id, source, heading, snippet(passages_fts, 3, '', '', '...', 16)
         FROM passages_fts WHERE passages_fts MATCH ?1 ORDER BY bm25(passages_fts) ASC LIMIT ?2",
    ) {
        if let Ok(rows) = stmt.query_map(params![direct_fts, fetch_k], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, String>(3)?,
            ))
        }) {
            for (idx, row) in rows.flatten().enumerate() {
                add_rank(row.0, row.1, row.2, row.3, idx + 1, 1.0);
            }
        }
    }

    // Signal 3 (w=0.8): Glossary TR/EN synonym-expanded FTS5 BM25 ASC (deduplicated)
    let syn_only: Vec<String> = expanded_tokens
        .iter()
        .filter(|t| !raw_tokens.contains(t))
        .take(8)
        .cloned()
        .collect();
    if !syn_only.is_empty() {
        let syn_fts = syn_only
            .iter()
            .map(|t| format!("\"{}\"*", t.replace('"', "")))
            .collect::<Vec<_>>()
            .join(" OR ");
        if let Ok(mut stmt) = conn.prepare(
            "SELECT id, source, heading, snippet(passages_fts, 3, '', '', '...', 16)
             FROM passages_fts WHERE passages_fts MATCH ?1 ORDER BY bm25(passages_fts) ASC LIMIT ?2",
        ) {
            if let Ok(rows) = stmt.query_map(params![syn_fts, fetch_k], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, String>(3)?,
                ))
            }) {
                for (idx, row) in rows.flatten().enumerate() {
                    add_rank(row.0, row.1, row.2, row.3, idx + 1, 0.8);
                }
            }
        }
    }

    // Signal 4 (w=1.2 confirmed / 0.9 candidate): Direct active lessons match for focused single-lesson hits
    if !expanded_tokens.is_empty() {
        if let Ok(mut stmt) = conn.prepare(
            "SELECT slug, status, text, scope_globs FROM lessons WHERE status != 'superseded'",
        ) {
            let mut scored_lessons: Vec<(usize, String, String, String, f64)> = Vec::new();
            if let Ok(rows) = stmt.query_map([], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, String>(3)?,
                ))
            }) {
                for (slug, status, text, globs_raw) in rows.flatten() {
                    let hay = normalize_tr_en(&format!("{slug} {text} {globs_raw}"));
                    let matched = expanded_tokens
                        .iter()
                        .filter(|tok| hay.contains(tok.as_str()))
                        .count();
                    if matched > 0 {
                        let slug_bonus = if !norm_raw.is_empty() && hay.contains(&norm_raw) {
                            2
                        } else {
                            0
                        };
                        let w = if status == "confirmed" { 1.2 } else { 0.9 };
                        let snip: String = format!("[{status}] {text}").chars().take(180).collect();
                        scored_lessons.push((matched + slug_bonus, slug, status, snip, w));
                    }
                }
            }
            scored_lessons.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| a.1.cmp(&b.1)));
            for (idx, (_, slug, status, snip, w)) in
                scored_lessons.into_iter().take(lim * 2).enumerate()
            {
                add_rank(
                    format!("lesson:{slug}"),
                    "lessons".to_string(),
                    format!("[{status}] {slug}"),
                    snip,
                    idx + 1,
                    w,
                );
            }
        }
    }

    let mut ranked: Vec<RecallHit> = rrf
        .into_iter()
        .map(|(id, (source, heading, snippet, score))| RecallHit {
            id,
            source,
            heading,
            score: (score * 10000.0).round() / 10000.0,
            snippet,
        })
        .collect();
    ranked.sort_by(|a, b| {
        b.score
            .partial_cmp(&a.score)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| a.id.cmp(&b.id))
    });

    // Per-source diversity cap (max 2 hits per source file in top results before overflow fill)
    let mut out: Vec<RecallHit> = Vec::with_capacity(lim);
    let mut overflow: Vec<RecallHit> = Vec::new();
    let mut per_source: HashMap<String, usize> = HashMap::new();
    for hit in ranked {
        let cnt = per_source.entry(hit.source.clone()).or_insert(0);
        if *cnt < 2 && out.len() < lim {
            *cnt += 1;
            out.push(hit);
        } else {
            overflow.push(hit);
        }
    }
    for hit in overflow {
        if out.len() >= lim {
            break;
        }
        out.push(hit);
    }
    Ok(out)
}

/// 3-tier recall (`mode = "get"`): returns full body text for requested passage or `lesson:<slug>` IDs.
pub fn recall_get(index_dir: &Path, ids: &[String]) -> Result<Vec<(String, String, String, String)>> {
    let db_path = index_dir.join("index.sqlite");
    let conn = connect_wal(&db_path)?;
    init_index_schema(&conn)?;
    let mut out = Vec::new();
    for id in ids.iter().take(12) {
        if let Some(slug) = id.strip_prefix("lesson:") {
            if let Ok(row) = conn.query_row(
                "SELECT slug, status, text, scope_globs, evidence_receipt FROM lessons WHERE slug = ?1",
                params![slug],
                |r| {
                    let s: String = r.get(0)?;
                    let st: String = r.get(1)?;
                    let txt: String = r.get(2)?;
                    let globs_raw: String = r.get(3)?;
                    let rcpt: String = r.get(4)?;
                    let globs: Vec<String> = serde_json::from_str(&globs_raw).unwrap_or_default();
                    let mut body = txt;
                    if !globs.is_empty() {
                        body.push_str(&format!(" _(scope: {})_", globs.join(", ")));
                    }
                    if !rcpt.is_empty() {
                        body.push_str(&format!(" [receipt: {rcpt}]"));
                    }
                    Ok((format!("lesson:{s}"), "lessons".to_string(), format!("[{st}] {s}"), body))
                },
            ) {
                out.push(row);
            }
            continue;
        }
        if let Ok(row) = conn.query_row(
            "SELECT id, source, heading, body FROM passages WHERE id = ?1",
            params![id],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
        ) {
            out.push(row);
        }
    }
    Ok(out)
}

/// Append a redacted session observation to `observations` (SQLite WAL) and `observations.jsonl`,
/// bounding retention so long-lived repos stay fast and compact.
pub fn append_observation(
    index_dir: &Path,
    client: &str,
    event: &str,
    tool: &str,
    target: &str,
    summary: &str,
) -> Result<ObservationRecord> {
    fs::create_dir_all(index_dir)?;
    let ts = Timestamp::now().to_string();
    let clean_target: String = redact_text(target).chars().take(240).collect();
    let clean_summary: String = redact_text(summary).chars().take(360).collect();
    let id = {
        let mut h = Sha256::new();
        h.update(ts.as_bytes());
        h.update(client.as_bytes());
        h.update(tool.as_bytes());
        h.update(clean_target.as_bytes());
        h.update(clean_summary.as_bytes());
        format!("obs_{}", hex::encode(&h.finalize()[..6]))
    };

    let db_path = index_dir.join("index.sqlite");
    let conn = connect_wal(&db_path)?;
    init_index_schema(&conn)?;
    with_immediate_tx(&conn, |tx| {
        tx.execute(
            "INSERT OR REPLACE INTO observations (id, ts, client, event, tool, target, summary)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
            params![id, ts, client, event, tool, clean_target, clean_summary],
        )?;
        tx.execute("DELETE FROM observations_fts WHERE id = ?1", params![id])?;
        tx.execute(
            "INSERT INTO observations_fts (id, tool, target, summary) VALUES (?1, ?2, ?3, ?4)",
            params![id, tool, clean_target, clean_summary],
        )?;
        let count: i64 = tx
            .query_row("SELECT COUNT(*) FROM observations", [], |r| r.get(0))
            .unwrap_or(0);
        if count > 2_200 {
            tx.execute(
                "DELETE FROM observations_fts WHERE id IN (
                    SELECT id FROM observations ORDER BY ts DESC LIMIT -1 OFFSET 2000
                 )",
                [],
            )?;
            tx.execute(
                "DELETE FROM observations WHERE id IN (
                    SELECT id FROM observations ORDER BY ts DESC LIMIT -1 OFFSET 2000
                 )",
                [],
            )?;
        }
        Ok(())
    })?;

    let rec = ObservationRecord {
        id,
        ts,
        client: client.to_string(),
        event: event.to_string(),
        tool: tool.to_string(),
        target: clean_target,
        summary: clean_summary,
    };
    let obs_path = index_dir.join("observations.jsonl");
    let _ = append_jsonl_line(&obs_path, &serde_json::to_string(&rec)?, 1_048_576, 1_500);
    Ok(rec)
}

/// 3-tier recall (`mode = "timeline"`): returns recent observations ordered newest first,
/// accelerating filtered queries via `observations_fts` with `LIKE` fallback.
pub fn recall_timeline(
    index_dir: &Path,
    query: &str,
    limit: usize,
) -> Result<Vec<ObservationRecord>> {
    let db_path = index_dir.join("index.sqlite");
    let conn = connect_wal(&db_path)?;
    init_index_schema(&conn)?;
    let lim = limit.clamp(1, 50) as i64;
    let trimmed = query.trim();
    if trimmed.is_empty() {
        let mut stmt = conn.prepare(
            "SELECT id, ts, client, event, tool, target, summary
             FROM observations ORDER BY ts DESC LIMIT ?1",
        )?;
        let rows = stmt
            .query_map(params![lim], |r| {
                Ok(ObservationRecord {
                    id: r.get(0)?,
                    ts: r.get(1)?,
                    client: r.get(2)?,
                    event: r.get(3)?,
                    tool: r.get(4)?,
                    target: r.get(5)?,
                    summary: r.get(6)?,
                })
            })?
            .filter_map(|r| r.ok())
            .collect();
        return Ok(rows);
    }

    let fts_terms: Vec<String> = normalize_tr_en(trimmed)
        .split_whitespace()
        .filter(|t| t.len() >= 2)
        .take(8)
        .map(|t| format!("\"{}\"*", t.replace('"', "")))
        .collect();
    if !fts_terms.is_empty() {
        let fts_q = fts_terms.join(" AND ");
        if let Ok(mut stmt) = conn.prepare(
            "SELECT o.id, o.ts, o.client, o.event, o.tool, o.target, o.summary
             FROM observations o
             JOIN observations_fts f ON f.id = o.id
             WHERE observations_fts MATCH ?1
             ORDER BY o.ts DESC LIMIT ?2",
        ) {
            if let Ok(mapped) = stmt.query_map(params![fts_q, lim], |r| {
                Ok(ObservationRecord {
                    id: r.get(0)?,
                    ts: r.get(1)?,
                    client: r.get(2)?,
                    event: r.get(3)?,
                    tool: r.get(4)?,
                    target: r.get(5)?,
                    summary: r.get(6)?,
                })
            }) {
                let rows: Vec<ObservationRecord> = mapped.filter_map(|r| r.ok()).collect();
                if !rows.is_empty() {
                    return Ok(rows);
                }
            }
        }
    }

    let like = format!("%{trimmed}%");
    let mut stmt = conn.prepare(
        "SELECT id, ts, client, event, tool, target, summary
         FROM observations
         WHERE tool LIKE ?1 OR target LIKE ?1 OR summary LIKE ?1
         ORDER BY ts DESC LIMIT ?2",
    )?;
    let rows = stmt
        .query_map(params![like, lim], |r| {
            Ok(ObservationRecord {
                id: r.get(0)?,
                ts: r.get(1)?,
                client: r.get(2)?,
                event: r.get(3)?,
                tool: r.get(4)?,
                target: r.get(5)?,
                summary: r.get(6)?,
            })
        })?
        .filter_map(|r| r.ok())
        .collect();
    Ok(rows)
}

fn detect_tr_en_contradictions(md_files: &[(String, PathBuf)]) -> Vec<String> {
    const POSITIVE: &[&str] = &["calisiyor", "aktif", "enabled", "working", "passed", "yesil"];
    const NEGATIVE: &[&str] = &["bozuk", "calismiyor", "disabled", "broken", "failed", "hatali"];
    const STOP: &[&str] = &[
        "the", "and", "for", "with", "this", "that", "from", "into", "must", "only", "all",
        "are", "not", "ile", "icin", "olan", "veya", "gibi", "daha", "tum", "her",
        "confirmed", "candidate", "superseded", "lesson", "lessons", "rule", "rules", "note",
        "notes", "always", "never", "keep", "use", "when", "after", "before", "without",
        "should", "test", "tests", "file", "files", "check", "verify", "run", "make", "ensure",
        "avoid", "receipt", "scope",
    ];

    let mut polarity_by_subject: HashMap<String, (Option<String>, Option<String>)> = HashMap::new();
    for (rel, path) in md_files {
        if rel.ends_with("Journal.md")
            || rel.ends_with("Last-Session.md")
            || rel.ends_with("REPO_MAP.md")
        {
            continue;
        }
        let Ok(raw) = read_text_bom_tolerant(path) else {
            continue;
        };
        for line in raw.lines() {
            let trimmed = line.trim();
            if !(trimmed.starts_with("- ") || trimmed.starts_with("* ")) {
                continue;
            }
            // Strip receipt and scope trailers before polarity evaluation so `[receipt: ... PASS]`
            // on a failure-prevention lesson does not synthesize false polarity.
            let mut eval_text = trimmed;
            if let Some(r_idx) = eval_text.rfind(" [receipt: ") {
                eval_text = &eval_text[..r_idx];
            }
            if let Some(s_idx) = eval_text.rfind("_(scope: ") {
                eval_text = &eval_text[..s_idx];
            }
            let explicit_slug = extract_line_lesson_slug(trimmed);

            let norm = normalize_tr_en(eval_text);
            let words: Vec<&str> = norm.split_whitespace().collect();
            if words.len() < 2 {
                continue;
            }
            let has_pos = words.iter().any(|w| POSITIVE.contains(w));
            let has_neg = words.iter().any(|w| NEGATIVE.contains(w));
            if has_pos == has_neg {
                continue;
            }
            let subject: String = if let Some(slug) = explicit_slug {
                slug
            } else {
                let Some(subj) = words.iter().copied().find(|w| {
                    w.len() >= 3
                        && !POSITIVE.contains(w)
                        && !NEGATIVE.contains(w)
                        && !STOP.contains(w)
                }) else {
                    continue;
                };
                subj.to_string()
            };
            let entry = polarity_by_subject.entry(subject).or_insert((None, None));
            let snippet = format!("{rel}: {}", trimmed.chars().take(72).collect::<String>());
            if has_pos && entry.0.is_none() {
                entry.0 = Some(snippet);
            } else if has_neg && entry.1.is_none() {
                entry.1 = Some(snippet);
            }
        }
    }

    let mut out: Vec<String> = Vec::new();
    for (subj, (pos, neg)) in polarity_by_subject {
        if let (Some(p), Some(n)) = (pos, neg) {
            out.push(format!("Subject `{subj}` contradiction: [{p}] vs [{n}]"));
        }
    }
    out.sort();
    out.truncate(10);
    out
}

fn lint_prefix_cache_stability(repo_root: &Path, brain_root: &Path) -> Vec<String> {
    use std::sync::OnceLock;
    static ISO_TS_RE: OnceLock<regex::Regex> = OnceLock::new();
    static UUID_RE: OnceLock<regex::Regex> = OnceLock::new();
    let iso_re = ISO_TS_RE.get_or_init(|| {
        regex::Regex::new(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}").expect("valid iso ts regex")
    });
    let uuid_re = UUID_RE.get_or_init(|| {
        regex::Regex::new(
            r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
        )
        .expect("valid uuid regex")
    });

    let mut warnings = Vec::new();
    for (label, candidate) in [
        ("AGENTS.md", repo_root.join("AGENTS.md")),
        (".devbrain/Core.md", brain_root.join("Core.md")),
        (".devbrain/Rules.md", brain_root.join("Rules.md")),
    ] {
        let Ok(raw) = read_text_bom_tolerant(&candidate) else {
            continue;
        };
        if iso_re.is_match(&raw) {
            warnings.push(format!("{label}: volatile ISO timestamp weakens prompt prefix cache"));
        }
        if uuid_re.is_match(&raw) {
            warnings.push(format!("{label}: dynamic UUID weakens prompt prefix cache"));
        }
    }
    warnings
}

/// Lint `.devbrain/**/*.md` for OKM freshness stamps, broken `[[wikilinks]]`, TR/EN contradictions,
/// CacheLint prefix stability, and context token size.
pub fn lint_brain_hygiene(
    repo_root: &Path,
    brain_root: &Path,
    freshness_window_days: i64,
) -> BrainHygieneReport {
    use std::sync::OnceLock;
    static AS_OF_RE: OnceLock<regex::Regex> = OnceLock::new();
    static WIKI_RE: OnceLock<regex::Regex> = OnceLock::new();
    let as_of_re = AS_OF_RE.get_or_init(|| {
        regex::Regex::new(r"(?i)\(\s*as of\s+(\d{4})-(\d{2})-(\d{2})\b")
            .expect("valid as-of regex")
    });
    let wiki_re = WIKI_RE.get_or_init(|| {
        regex::Regex::new(r"\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]").expect("valid wikilink regex")
    });

    let mut freshness_warnings = Vec::new();
    let mut broken_links = Vec::new();

    let md_files = collect_devbrain_markdown_files(brain_root);
    let mut existing_notes: HashSet<String> = HashSet::new();
    for (rel, p) in &md_files {
        existing_notes.insert(rel.trim_end_matches(".md").to_ascii_lowercase());
        if let Some(stem) = p.file_stem().and_then(|s| s.to_str()) {
            existing_notes.insert(stem.to_ascii_lowercase());
        }
    }

    let now_secs = Timestamp::now().as_second();
    let max_age_secs = freshness_window_days.max(1) * 86_400;

    for (name, p) in &md_files {
        let Ok(raw) = read_text_bom_tolerant(p) else {
            continue;
        };
        let skip_freshness = name.ends_with("Last-Session.md") || name.ends_with("Journal.md");
        if !skip_freshness {
            for cap in as_of_re.captures_iter(&raw) {
                let y: i32 = cap[1].parse().unwrap_or(0);
                let m: u32 = cap[2].parse().unwrap_or(0);
                let d: u32 = cap[3].parse().unwrap_or(0);
                if !(1..=12).contains(&m) || !(1..=31).contains(&d) {
                    freshness_warnings.push(format!("{name}: invalid date stamp {y:04}-{m:02}-{d:02}"));
                    continue;
                }
                let iso = format!("{y:04}-{m:02}-{d:02}T00:00:00Z");
                if let Ok(ts) = iso.parse::<Timestamp>() {
                    if now_secs.saturating_sub(ts.as_second()) > max_age_secs {
                        freshness_warnings.push(format!("{name}: stale stamp {y:04}-{m:02}-{d:02}"));
                    }
                }
            }
        }
        for cap in wiki_re.captures_iter(&raw) {
            let target = cap[1].trim();
            let norm_target = target.replace('\\', "/").trim_end_matches(".md").to_ascii_lowercase();
            if !target.is_empty() && !existing_notes.contains(&norm_target) {
                broken_links.push(format!("{name}: [[{target}]]"));
            }
        }
    }

    let contradictions = detect_tr_en_contradictions(&md_files);
    let cache_lint_warnings = lint_prefix_cache_stability(repo_root, brain_root);

    let mut total_chars = 0usize;
    for candidate in [
        repo_root.join("AGENTS.md"),
        brain_root.join("Core.md"),
        brain_root.join("Rules.md"),
        brain_root.join("Last-Session.md"),
        brain_root.join("Threads.md"),
    ] {
        if let Ok(text) = read_text_bom_tolerant(&candidate) {
            total_chars += text.chars().count();
        }
    }

    BrainHygieneReport {
        freshness_warnings,
        broken_links,
        contradictions,
        cache_lint_warnings,
        indexed_md_files: md_files.len(),
        context_tokens_estimate: total_chars / 4,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_turkish_normalization_and_glossary() {
        assert_eq!(normalize_tr_en("İstanbul-Özel_Çözüm!"), "istanbul ozel cozum");
        assert_eq!(normalize_tr_en("API-Key"), "api key");
    }

    #[test]
    fn test_size_caps_and_bitemporal_lessons() {
        let root = std::env::temp_dir().join(format!("gladron_mem_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let brain = root.join(".devbrain");
        let idx = root.join("idx");
        fs::create_dir_all(&brain).unwrap();
        fs::write(brain.join("Last-Session.md"), "x".repeat(4600)).unwrap();

        let caps = validate_size_caps(&root, &brain);
        assert_eq!(caps.len(), 1);
        assert_eq!(caps[0].file, ".devbrain/Last-Session.md");

        let l1 = upsert_lesson(&root, &brain, &idx, "old-rule", "Old guidance", "rcpt1", None, "confirmed", &[]).unwrap();
        assert_eq!(l1.status, "confirmed");
        let l2 = upsert_lesson(&root, &brain, &idx, "new-rule", "New guidance", "rcpt2", Some("old-rule"), "confirmed", &[]).unwrap();
        assert_eq!(l2.status, "confirmed");
        let md = read_text_bom_tolerant(&brain.join("Lessons.md")).unwrap();
        assert!(md.contains("new-rule"));
        assert!(!md.contains("old-rule"));

        enqueue_index_sync(&idx, "claude", "stop").unwrap();
        assert_eq!(queue_depth(&idx), 1);

        let obs = append_observation(&idx, "codex", "post-tool-use", "edit_file", "src/main.rs", "Updated handler").unwrap();
        assert!(obs.id.starts_with("obs_"));
        let timeline = recall_timeline(&idx, "main.rs", 5).unwrap();
        assert_eq!(timeline.len(), 1);
        assert_eq!(timeline[0].tool, "edit_file");

        fs::create_dir_all(brain.join("knowledge")).unwrap();
        fs::write(
            brain.join("knowledge").join("Lessons.md"),
            "# Deep Lessons\n\n- Tailwind v3.4 pin required for Shadow DOM parity.\n",
        )
        .unwrap();
        fs::write(
            brain.join("knowledge").join("Glossary.md"),
            "- shadowdom: tailwind, css\n",
        )
        .unwrap();
        let indexed = refresh_brain_index(&brain, &idx).unwrap();
        assert!(indexed >= 2);
        // Queue should be drained after refresh_brain_index
        assert_eq!(queue_depth(&idx), 0);
        let hits = recall_search(&brain, &idx, "shadowdom", 5).unwrap();
        assert!(hits.iter().any(|h| h.source == "knowledge/Lessons.md"));

        // Hydrating legacy knowledge/Lessons.md + preserving lessons across fresh index cache
        fs::write(
            brain.join("knowledge").join("Lessons.md"),
            "# Lessons\n\n## Confirmed Lessons\n\n- **`legacy-pin`**: Keep Tailwind 3.4 pinned. _(scope: apps/extension/**)_\n\n## Candidate Lessons\n\n- **`cand-one`** (1/3): Verify Edge ZIP digest.\n",
        )
        .unwrap();
        let fresh_idx = root.join("fresh_idx");
        let _ = upsert_lesson(
            &root,
            &brain,
            &fresh_idx,
            "fresh-lesson",
            "Brand new lesson",
            "rcpt3",
            None,
            "confirmed",
            &[],
        )
        .unwrap();
        let merged_md = read_text_bom_tolerant(&brain.join("Lessons.md")).unwrap();
        assert!(merged_md.contains("legacy-pin"), "legacy lesson must not be lost");
        assert!(merged_md.contains("cand-one"), "candidate lesson must not be lost");
        assert!(merged_md.contains("fresh-lesson"));

        // Idempotent Journal.md append
        append_journal_entry(&root, &brain, "Verified dark panels and quotas.").unwrap();
        append_journal_entry(&root, &brain, "Verified dark panels and quotas.").unwrap();
        let j_md = read_text_bom_tolerant(&brain.join("Journal.md")).unwrap();
        assert_eq!(j_md.matches("Verified dark panels and quotas.").count(), 1);

        fs::write(
            brain.join("Notes.md"),
            "Status check (as of 2020-01-01) and link to [[MissingNote]].\n- Auth çalışıyor.\n- Auth bozuk.\n",
        )
        .unwrap();
        fs::write(
            brain.join("Core.md"),
            "# Core\nGenerated at 2026-12-21T12:00:00Z\n",
        )
        .unwrap();
        let hygiene = lint_brain_hygiene(&root, &brain, 14);
        assert!(!hygiene.freshness_warnings.is_empty());
        assert!(!hygiene.broken_links.is_empty());
        assert!(!hygiene.contradictions.is_empty());
        assert!(!hygiene.cache_lint_warnings.is_empty());
        assert!(hygiene.indexed_md_files >= 3);

        // Distinct confirmed lessons mentioning `passed` vs `failed` MUST NOT trigger bogus `confirmed` contradiction
        let clean_root = std::env::temp_dir().join(format!("gladron_contra_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&clean_root);
        let clean_brain = clean_root.join(".devbrain");
        let clean_idx = clean_root.join("idx");
        fs::create_dir_all(clean_brain.join("knowledge")).unwrap();
        let _ = upsert_lesson(
            &clean_root,
            &clean_brain,
            &clean_idx,
            "rule-alpha",
            "Feature enabled and working cleanly.",
            "commit abc123",
            None,
            "confirmed",
            &["crates/core/**".to_string()],
        )
        .unwrap();
        let _ = upsert_lesson(
            &clean_root,
            &clean_brain,
            &clean_idx,
            "rule-beta",
            "Legacy path failed and stays disabled.",
            "commit def456",
            None,
            "confirmed",
            &["apps/ui/**".to_string()],
        )
        .unwrap();
        let synced_md = read_text_bom_tolerant(&clean_brain.join("Lessons.md")).unwrap();
        assert!(synced_md.contains("_(scope: crates/core/**)_"));
        assert!(synced_md.contains("[receipt: commit abc123]"));
        let clean_hygiene = lint_brain_hygiene(&clean_root, &clean_brain, 14);
        assert!(
            clean_hygiene.contradictions.is_empty(),
            "Unexpected contradictions: {:?}",
            clean_hygiene.contradictions
        );

        // Bidirectional `=` equivalence glossary + bigram matching
        fs::write(
            clean_brain.join("knowledge").join("Glossary.md"),
            "- auth = login = oturum = kimlik dogrulama\n- rate limit = throttle = kota\n",
        )
        .unwrap();
        let gloss = load_glossary_synonyms(&clean_brain);
        let exp_auth = expand_query_tokens("oturum", &gloss);
        assert!(exp_auth.contains(&"auth".to_string()));
        let exp_rl = expand_query_tokens("rate limit", &gloss);
        assert!(exp_rl.contains(&"throttle".to_string()));

        // Milestone-tagged Journal entry + word-boundary truncation
        append_journal_entry_with_tag(
            &clean_root,
            &clean_brain,
            &"word ".repeat(160),
            Some("M1.2"),
        )
        .unwrap();
        let j2 = read_text_bom_tolerant(&clean_brain.join("Journal.md")).unwrap();
        assert!(j2.contains("`M1.2`:"));
        assert!(j2.trim_end().ends_with("..."));

        let _ = fs::remove_dir_all(&clean_root);
        let _ = fs::remove_dir_all(&root);
    }
}
