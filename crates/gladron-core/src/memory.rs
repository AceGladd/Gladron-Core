//! Next-gen portable `.devbrain/` memory primitives:
//! Turkish/English normalization, BOM-tolerant `Glossary.md` synonym expansion,
//! hard size-cap validation, bi-temporal lessons, `beads`-style `tasks.jsonl`,
//! append-only index sync queue, and 3-tier progressive recall.

use std::collections::{HashMap, HashSet};
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::Path;

use jiff::Timestamp;
use rusqlite::params;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::fs_safe::{atomic_write_text, read_text_bom_tolerant};
use crate::redact::{redact_text, scan_findings};
use crate::sqlite_wal::{connect_wal, init_index_schema, with_immediate_tx};
use crate::{GladronError, Result};

pub const LAST_SESSION_MAX_CHARS: usize = 3_000;
pub const THREADS_MAX_CHARS: usize = 8_000;
pub const AGENTS_MAX_LINES: usize = 150;
pub const RULE_MAX_BYTES: usize = 24_000;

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

/// Combined OKM freshness, wiki-link integrity, and context token audit report.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BrainHygieneReport {
    pub freshness_warnings: Vec<String>,
    pub broken_links: Vec<String>,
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

/// Parse UTF-8 BOM-tolerant `Glossary.md` (`- term: syn1, syn2` or `term = syn1, syn2`).
pub fn load_glossary_synonyms(brain_root: &Path) -> HashMap<String, Vec<String>> {
    let path = brain_root.join("Glossary.md");
    let Ok(raw) = read_text_bom_tolerant(&path) else {
        return HashMap::new();
    };
    let mut map: HashMap<String, Vec<String>> = HashMap::new();
    for line in raw.lines() {
        let trimmed = line.trim().trim_start_matches('-').trim_start_matches('*').trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        let sep = trimmed.find(':').or_else(|| trimmed.find('='));
        let Some(idx) = sep else { continue };
        let key = normalize_tr_en(&trimmed[..idx]);
        if key.is_empty() {
            continue;
        }
        let vals: Vec<String> = trimmed[idx + 1..]
            .split([',', ';', '|'])
            .map(normalize_tr_en)
            .filter(|s| !s.is_empty())
            .collect();
        if !vals.is_empty() {
            map.entry(key).or_default().extend(vals);
        }
    }
    map
}

/// Expand query tokens using `Glossary.md` synonyms, with single-short-identifier fallback.
pub fn expand_query_tokens(query: &str, glossary: &HashMap<String, Vec<String>>) -> Vec<String> {
    let norm = normalize_tr_en(query);
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    let tokens: Vec<&str> = norm.split_whitespace().collect();
    for tok in &tokens {
        if (tok.len() >= 2 || tokens.len() == 1) && seen.insert((*tok).to_string()) {
            out.push((*tok).to_string());
        }
        if let Some(syns) = glossary.get(*tok) {
            for syn in syns {
                for sub in syn.split_whitespace() {
                    if sub.len() >= 2 && seen.insert(sub.to_string()) {
                        out.push(sub.to_string());
                    }
                }
            }
        }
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

/// Append a lightweight index-refresh event to `<index_dir>/queue/events.jsonl` (<5 ms).
pub fn enqueue_index_sync(index_dir: &Path, client: &str, event: &str) -> Result<()> {
    let qdir = index_dir.join("queue");
    fs::create_dir_all(&qdir)?;
    let qfile = qdir.join("events.jsonl");
    let rec = serde_json::json!({
        "ts": Timestamp::now().to_string(),
        "client": client,
        "event": event,
    });
    let mut file = OpenOptions::new().create(true).append(true).open(&qfile)?;
    writeln!(file, "{rec}")?;
    Ok(())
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

/// Store a bi-temporal lesson in `index.sqlite` and mirror active lessons to `.devbrain/Lessons.md`.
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

/// Mirror non-superseded lessons from `index.sqlite` to portable `.devbrain/Lessons.md`.
fn sync_lessons_markdown(
    repo_root: &Path,
    brain_root: &Path,
    conn: &rusqlite::Connection,
) -> Result<()> {
    let mut stmt = conn.prepare(
        "SELECT slug, text, status, valid_from, evidence_receipt
         FROM lessons WHERE status != 'superseded' ORDER BY slug ASC",
    )?;
    let rows = stmt.query_map([], |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, String>(1)?,
            r.get::<_, String>(2)?,
            r.get::<_, String>(3)?,
            r.get::<_, String>(4)?,
        ))
    })?;

    let mut md = String::from("# Lessons\n\n");
    for row in rows.flatten() {
        let (slug, text, status, valid_from, receipt) = row;
        let receipt_part = if receipt.is_empty() {
            String::new()
        } else {
            format!(" [receipt: {receipt}]")
        };
        md.push_str(&format!(
            "- **[{status}] `{slug}`** ({valid_from}): {}{receipt_part}\n",
            redact_text(&text)
        ));
    }
    fs::create_dir_all(brain_root)?;
    atomic_write_text(Some(repo_root), &brain_root.join("Lessons.md"), &md)?;
    Ok(())
}

/// Re-index `.devbrain/*.md` into `passages` + `passages_fts`, stripping `<private>` blocks.
pub fn refresh_brain_index(brain_root: &Path, index_dir: &Path) -> Result<usize> {
    let db_path = index_dir.join("index.sqlite");
    let conn = connect_wal(&db_path)?;
    init_index_schema(&conn)?;
    let now = Timestamp::now().to_string();

    let mut entries: Vec<(String, String, String, String)> = Vec::new();
    if let Ok(rd) = fs::read_dir(brain_root) {
        for item in rd.flatten() {
            let p = item.path();
            if p.extension().and_then(|s| s.to_str()) != Some("md") {
                continue;
            }
            let Ok(raw) = read_text_bom_tolerant(&p) else {
                continue;
            };
            let cleaned = redact_text(&raw);
            let source = p
                .file_name()
                .and_then(|s| s.to_str())
                .unwrap_or("note.md")
                .to_string();
            let mut heading = source.clone();
            let mut buf = String::new();
            let mut idx = 0usize;
            for line in cleaned.lines() {
                if let Some(h) = line.strip_prefix('#') {
                    if !buf.trim().is_empty() {
                        entries.push((format!("{source}#{idx}"), source.clone(), heading.clone(), buf.trim().to_string()));
                        idx += 1;
                        buf.clear();
                    }
                    heading = h.trim_start_matches('#').trim().to_string();
                } else {
                    buf.push_str(line);
                    buf.push('\n');
                }
            }
            if !buf.trim().is_empty() {
                entries.push((format!("{source}#{idx}"), source, heading, buf.trim().to_string()));
            }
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
        Ok(())
    })?;
    Ok(count)
}

/// 3-tier recall (`mode = "search"`): returns compact scored hits.
pub fn recall_search(
    brain_root: &Path,
    index_dir: &Path,
    query: &str,
    limit: usize,
) -> Result<Vec<RecallHit>> {
    let glossary = load_glossary_synonyms(brain_root);
    let tokens = expand_query_tokens(query, &glossary);
    if tokens.is_empty() {
        return Ok(Vec::new());
    }
    let db_path = index_dir.join("index.sqlite");
    let conn = connect_wal(&db_path)?;
    init_index_schema(&conn)?;

    let fts_query = tokens
        .iter()
        .take(8)
        .map(|t| format!("\"{}\"*", t.replace('"', "")))
        .collect::<Vec<_>>()
        .join(" OR ");

    let mut stmt = conn.prepare(
        "SELECT id, source, heading, snippet(passages_fts, 3, '', '', '...', 16), bm25(passages_fts)
         FROM passages_fts WHERE passages_fts MATCH ?1 ORDER BY bm25(passages_fts) LIMIT ?2",
    )?;
    let lim = limit.clamp(1, 20) as i64;
    let hits = stmt
        .query_map(params![fts_query, lim], |r| {
            Ok(RecallHit {
                id: r.get(0)?,
                source: r.get(1)?,
                heading: r.get(2)?,
                snippet: r.get(3)?,
                score: -r.get::<_, f64>(4)?,
            })
        })?
        .filter_map(|r| r.ok())
        .collect();
    Ok(hits)
}

/// 3-tier recall (`mode = "get"`): returns full body text for requested passage IDs.
pub fn recall_get(index_dir: &Path, ids: &[String]) -> Result<Vec<(String, String, String, String)>> {
    let db_path = index_dir.join("index.sqlite");
    let conn = connect_wal(&db_path)?;
    init_index_schema(&conn)?;
    let mut out = Vec::new();
    for id in ids.iter().take(12) {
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

/// Append a redacted session observation to `observations` (SQLite WAL) and `observations.jsonl`.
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
        tx.execute(
            "INSERT INTO observations_fts (id, tool, target, summary) VALUES (?1, ?2, ?3, ?4)",
            params![id, tool, clean_target, clean_summary],
        )?;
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
    if let Ok(mut file) = OpenOptions::new().create(true).append(true).open(&obs_path) {
        let _ = writeln!(file, "{}", serde_json::to_string(&rec)?);
    }
    Ok(rec)
}

/// 3-tier recall (`mode = "timeline"`): returns recent observations ordered newest first.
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

/// Lint `.devbrain/*.md` for OKM freshness stamps, broken `[[wikilinks]]`, and context token size.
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

    let mut existing_notes: HashSet<String> = HashSet::new();
    if let Ok(rd) = fs::read_dir(brain_root) {
        for entry in rd.flatten() {
            let p = entry.path();
            if p.extension().and_then(|s| s.to_str()) == Some("md") {
                if let Some(stem) = p.file_stem().and_then(|s| s.to_str()) {
                    existing_notes.insert(stem.to_ascii_lowercase());
                }
            }
        }
    }

    let now_secs = Timestamp::now().as_second();
    let max_age_secs = freshness_window_days.max(1) * 86_400;

    if let Ok(rd) = fs::read_dir(brain_root) {
        for entry in rd.flatten() {
            let p = entry.path();
            if p.extension().and_then(|s| s.to_str()) != Some("md") {
                continue;
            }
            let name = p.file_name().and_then(|s| s.to_str()).unwrap_or("note.md");
            let Ok(raw) = read_text_bom_tolerant(&p) else {
                continue;
            };
            let skip_freshness = matches!(name, "Last-Session.md" | "Journal.md");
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
                if !target.is_empty() && !existing_notes.contains(&target.to_ascii_lowercase()) {
                    broken_links.push(format!("{name}: [[{target}]]"));
                }
            }
        }
    }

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
        fs::write(brain.join("Last-Session.md"), "x".repeat(3100)).unwrap();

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

        fs::write(
            brain.join("Notes.md"),
            "Status check (as of 2020-01-01) and link to [[MissingNote]].\n",
        )
        .unwrap();
        let hygiene = lint_brain_hygiene(&root, &brain, 14);
        assert!(!hygiene.freshness_warnings.is_empty());
        assert!(!hygiene.broken_links.is_empty());

        let _ = fs::remove_dir_all(&root);
    }
}
