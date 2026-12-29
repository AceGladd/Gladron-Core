//! Dual-era MCP (`2026-07-28` stateless + `2025-11-25`) stdio server with `SEP-2640`
//! (`skill://gladron/...`) skills resources and compact tool schemas (`<1,200` tokens).
//! Uses zero stdout logging; every line on stdout is a valid JSON-RPC 2.0 response.

use std::fs;
use std::io::{self, BufRead, Write};
use std::path::{Path, PathBuf};

use jiff::Timestamp;
use rusqlite::params;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use gladron_core::fs_safe::{atomic_write_text, ensure_within_repo, read_text_bom_tolerant};
use gladron_core::memory::{
    append_journal_entry_with_tag, hydrate_lessons_from_markdown, load_tasks, queue_depth,
    recall_get, recall_search, recall_timeline, refresh_brain_index, upsert_lesson,
};
use gladron_core::paths::{repo_index_dir, resolve_repo_root, to_forward_slashes};
use gladron_core::redact::redact_text;
use gladron_core::sqlite_wal::{connect_readonly, connect_wal, init_index_schema};
use gladron_core::Result;

const PROTOCOL_LATEST: &str = "2026-07-28";
const PROTOCOL_LEGACY: &str = "2025-11-25";

struct SkillMeta {
    name: String,
    uri: String,
    description: String,
    size_bytes: usize,
    sha256: String,
    frontmatter_keys: usize,
    content: String,
}

fn list_skills(repo_root: &Path) -> Vec<SkillMeta> {
    let skills_dir = repo_root.join(".agents").join("skills");
    let Ok(rd) = fs::read_dir(&skills_dir) else {
        return Vec::new();
    };
    let mut out = Vec::new();
    for entry in rd.flatten() {
        let p = entry.path();
        if !p.is_dir() {
            continue;
        }
        let skill_md = p.join("SKILL.md");
        if !skill_md.is_file() {
            continue;
        }
        let Ok(content) = read_text_bom_tolerant(&skill_md) else {
            continue;
        };
        let name = p
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or("skill")
            .to_string();
        let (description, fm_keys) = parse_skill_frontmatter(&content);
        let mut h = Sha256::new();
        h.update(content.as_bytes());
        let sha256 = hex::encode(h.finalize());
        out.push(SkillMeta {
            uri: format!("skill://gladron/{name}"),
            name,
            description,
            size_bytes: content.len(),
            sha256,
            frontmatter_keys: fm_keys,
            content,
        });
    }
    out.sort_by(|a, b| a.name.cmp(&b.name));
    out
}

fn parse_skill_frontmatter(content: &str) -> (String, usize) {
    let norm = content.replace("\r\n", "\n");
    let Some(rest) = norm.strip_prefix("---\n") else {
        return (String::new(), 0);
    };
    let Some(end) = rest.find("\n---") else {
        return (String::new(), 0);
    };
    let fm = &rest[..end];
    let mut keys = 0usize;
    let mut desc = String::new();
    for line in fm.lines() {
        if line.starts_with(' ') || line.starts_with('\t') || line.trim().is_empty() {
            continue;
        }
        if let Some((k, v)) = line.split_once(':') {
            keys += 1;
            if k.trim() == "description" {
                desc = v.trim().trim_matches('"').trim_matches('\'').to_string();
            }
        }
    }
    (desc, keys)
}

fn tools_schema(disable_code_search: bool) -> Vec<Value> {
    let mut tools = vec![
        json!({
            "name": "gladron_brain_recall",
            "description": "Progressive recall over .devbrain/ memory & code map (search, timeline, get, map).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["search", "timeline", "get", "map"]},
                    "query": {"type": "string"},
                    "ids": {"type": "array", "items": {"type": "string"}},
                    "limit": {"type": "integer"}
                }
            },
            "annotations": {"readOnlyHint": true, "destructiveHint": false, "idempotentHint": true, "openWorldHint": false}
        }),
        json!({
            "name": "gladron_brain_learn",
            "description": "Record a receipt-backed bi-temporal lesson with PII/secret validation.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "slug": {"type": "string"},
                    "text": {"type": "string"},
                    "evidence_receipt": {"type": "string"},
                    "supersedes": {"type": "string"},
                    "status": {"type": "string", "enum": ["candidate", "confirmed"]},
                    "scope_globs": {"type": "array", "items": {"type": "string"}}
                },
                "required": ["slug", "text"]
            },
            "annotations": {"readOnlyHint": false, "destructiveHint": false, "idempotentHint": true, "openWorldHint": false}
        }),
        json!({
            "name": "gladron_brain_checkpoint",
            "description": "Idempotent handoff updating Last-Session.md, Threads.md, and Journal.md.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "milestone": {"type": "string"},
                    "summary": {"type": "string"},
                    "next_step": {"type": "string"},
                    "open_threads": {"type": "array", "items": {"type": "string"}}
                },
                "required": ["summary"]
            },
            "annotations": {"readOnlyHint": false, "destructiveHint": false, "idempotentHint": true, "openWorldHint": false}
        }),
        json!({
            "name": "gladron_brain_status",
            "description": "Return compact Dev Brain health, WAL status, lesson counts, and queue depth.",
            "inputSchema": {"type": "object", "properties": {}},
            "annotations": {"readOnlyHint": true, "destructiveHint": false, "idempotentHint": true, "openWorldHint": false}
        }),
        json!({
            "name": "gladron_query_output",
            "description": "Paged FTS5 search over externalized >4 KB command outputs by output_id.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "output_id": {"type": "string"},
                    "query": {"type": "string"},
                    "offset": {"type": "integer"},
                    "limit": {"type": "integer"}
                },
                "required": ["output_id", "query"]
            },
            "annotations": {"readOnlyHint": true, "destructiveHint": false, "idempotentHint": true, "openWorldHint": false}
        }),
    ];

    if !disable_code_search {
        tools.push(json!({
            "name": "gladron_search_code",
            "description": "Lightweight local text search (disabled when codebase-memory-mcp is active).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer"}
                },
                "required": ["query"]
            },
            "annotations": {"readOnlyHint": true, "destructiveHint": false, "idempotentHint": true, "openWorldHint": false}
        }));
        tools.push(json!({
            "name": "gladron_read_outline",
            "description": "Extract top-level symbol declarations from a repository file.",
            "inputSchema": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"]
            },
            "annotations": {"readOnlyHint": true, "destructiveHint": false, "idempotentHint": true, "openWorldHint": false}
        }));
    }

    tools
}

fn load_forbidden_paths(brain_root: &Path) -> Vec<String> {
    let policy_path = brain_root.join("policy.json");
    let Ok(raw) = read_text_bom_tolerant(&policy_path) else {
        return vec!["archive_refs/".to_string()];
    };
    let Ok(val) = serde_json::from_str::<Value>(&raw) else {
        return vec!["archive_refs/".to_string()];
    };
    let Some(arr) = val.get("forbidden_paths").and_then(Value::as_array) else {
        return vec!["archive_refs/".to_string()];
    };
    arr.iter()
        .filter_map(Value::as_str)
        .map(|s| s.trim().replace('\\', "/").to_ascii_lowercase())
        .filter(|s| !s.is_empty())
        .collect()
}

fn is_forbidden_rel_path(rel_posix: &str, forbidden: &[String]) -> bool {
    let low = rel_posix.replace('\\', "/").to_ascii_lowercase();
    forbidden.iter().any(|pat| {
        let trimmed = pat.trim_end_matches('/');
        !trimmed.is_empty()
            && (low == trimmed
                || low.starts_with(&format!("{trimmed}/"))
                || low.contains(&format!("/{trimmed}/"))
                || low.ends_with(&format!("/{trimmed}"))
                || low.contains(pat.as_str()))
    })
}

fn call_tool(
    repo_root: &Path,
    brain_root: &Path,
    index_dir: &Path,
    disable_code_search: bool,
    name: &str,
    args: &Value,
) -> (Value, bool) {
    match name {
        "gladron_brain_recall" => {
            let mode = args.get("mode").and_then(Value::as_str).unwrap_or("search");
            let _ = refresh_brain_index(brain_root, index_dir);
            let res = if mode == "map" {
                let repomap = read_text_bom_tolerant(&brain_root.join("REPO_MAP.md")).unwrap_or_default();
                let suites = read_text_bom_tolerant(&brain_root.join("VERIFY_SUITES.json")).unwrap_or_default();
                let arch = read_text_bom_tolerant(&brain_root.join("knowledge").join("architecture.md"))
                    .unwrap_or_default();
                json!({
                    "mode": "map",
                    "repo_map": repomap.chars().take(4800).collect::<String>(),
                    "verify_suites": suites.chars().take(2400).collect::<String>(),
                    "architecture": arch.chars().take(2400).collect::<String>(),
                })
            } else if mode == "get" {
                let ids: Vec<String> = args
                    .get("ids")
                    .and_then(Value::as_array)
                    .map(|a| a.iter().filter_map(Value::as_str).map(String::from).collect())
                    .unwrap_or_default();
                let rows = recall_get(index_dir, &ids).unwrap_or_default();
                json!({
                    "mode": "get",
                    "items": rows.into_iter().map(|(id, src, h, b)| json!({"id": id, "source": src, "heading": h, "body": b})).collect::<Vec<_>>()
                })
            } else if mode == "timeline" {
                let query = args.get("query").and_then(Value::as_str).unwrap_or("");
                let limit = args.get("limit").and_then(Value::as_u64).unwrap_or(10) as usize;
                let observations = recall_timeline(index_dir, query, limit).unwrap_or_default();
                let hits = recall_search(brain_root, index_dir, query, limit).unwrap_or_default();
                let last_session = read_text_bom_tolerant(&brain_root.join("Last-Session.md")).unwrap_or_default();
                json!({
                    "mode": "timeline",
                    "observations": observations,
                    "hits": hits,
                    "last_session": last_session.chars().take(900).collect::<String>(),
                })
            } else {
                let query = args.get("query").and_then(Value::as_str).unwrap_or("");
                let limit = args.get("limit").and_then(Value::as_u64).unwrap_or(6) as usize;
                let hits = recall_search(brain_root, index_dir, query, limit).unwrap_or_default();
                let last_session = read_text_bom_tolerant(&brain_root.join("Last-Session.md")).unwrap_or_default();
                let tasks = load_tasks(brain_root);
                let ready_tasks: Vec<_> = tasks.into_iter().filter(|t| t.status == "ready").collect();
                json!({
                    "mode": mode,
                    "hits": hits,
                    "last_session": last_session.chars().take(900).collect::<String>(),
                    "ready_tasks": ready_tasks,
                })
            };
            (res, false)
        }
        "gladron_brain_learn" => {
            let slug = args.get("slug").and_then(Value::as_str).unwrap_or("");
            let text = args.get("text").and_then(Value::as_str).unwrap_or("");
            let receipt = args
                .get("evidence_receipt")
                .and_then(Value::as_str)
                .unwrap_or("");
            let supersedes = args.get("supersedes").and_then(Value::as_str);
            let status = args
                .get("status")
                .and_then(Value::as_str)
                .unwrap_or("candidate");
            let globs: Vec<String> = args
                .get("scope_globs")
                .and_then(Value::as_array)
                .map(|a| a.iter().filter_map(Value::as_str).map(String::from).collect())
                .unwrap_or_default();
            match upsert_lesson(
                repo_root, brain_root, index_dir, slug, text, receipt, supersedes, status, &globs,
            ) {
                Ok(rec) => (json!({"ok": true, "lesson": rec}), false),
                Err(err) => (json!({"ok": false, "error": err.to_string()}), true),
            }
        }
        "gladron_brain_checkpoint" => {
            let milestone = args
                .get("milestone")
                .and_then(Value::as_str)
                .map(|s| redact_text(s).trim().to_string())
                .filter(|s| !s.is_empty());
            let summary = redact_text(args.get("summary").and_then(Value::as_str).unwrap_or(""));
            let next_step = redact_text(args.get("next_step").and_then(Value::as_str).unwrap_or(""));
            let now = Timestamp::now().to_string();
            let milestone_line = milestone
                .as_deref()
                .map(|m| format!("- **Milestone:** `{m}`\n"))
                .unwrap_or_default();
            let ls_body = format!(
                "# Last Session\n\n- **Updated:** {now}\n{milestone_line}- **Summary:** {summary}\n- **Next:** {next_step}\n"
            );
            let _ = fs::create_dir_all(brain_root);
            match atomic_write_text(Some(repo_root), &brain_root.join("Last-Session.md"), &ls_body) {
                Ok(_) => {
                    if let Some(threads) = args.get("open_threads").and_then(Value::as_array) {
                        let mut t_md = String::from("# Threads\n\n");
                        for t in threads.iter().filter_map(Value::as_str) {
                            t_md.push_str(&format!("- {}\n", redact_text(t)));
                        }
                        let _ = atomic_write_text(Some(repo_root), &brain_root.join("Threads.md"), &t_md);
                    }
                    let _ = append_journal_entry_with_tag(
                        repo_root,
                        brain_root,
                        &summary,
                        milestone.as_deref(),
                    );
                    let _ = refresh_brain_index(brain_root, index_dir);
                    (json!({"ok": true, "updated_at": now, "milestone": milestone}), false)
                }
                Err(err) => (json!({"ok": false, "error": err.to_string()}), true),
            }
        }
        "gladron_brain_status" => {
            let db_path = index_dir.join("index.sqlite");
            let mut lesson_count = 0i64;
            let mut observation_count = 0i64;
            let mut wal_ok = false;
            if let Ok(conn) = connect_wal(&db_path) {
                let _ = init_index_schema(&conn);
                let _ = hydrate_lessons_from_markdown(brain_root, &conn);
                wal_ok = conn
                    .query_row("PRAGMA journal_mode", [], |r| r.get::<_, String>(0))
                    .map(|m| m.eq_ignore_ascii_case("wal"))
                    .unwrap_or(false);
                lesson_count = conn
                    .query_row(
                        "SELECT COUNT(*) FROM lessons WHERE status != 'superseded'",
                        [],
                        |r| r.get(0),
                    )
                    .unwrap_or(0);
                observation_count = conn
                    .query_row("SELECT COUNT(*) FROM observations", [], |r| r.get(0))
                    .unwrap_or(0);
            }
            let enforcement_mode = read_text_bom_tolerant(&brain_root.join("policy.json"))
                .ok()
                .and_then(|raw| serde_json::from_str::<Value>(&raw).ok())
                .and_then(|v| v.get("enforcement_mode").and_then(Value::as_str).map(str::to_string))
                .unwrap_or_else(|| "strict".to_string());
            (
                json!({
                    "ok": true,
                    "repo_root": to_forward_slashes(repo_root),
                    "index_db": to_forward_slashes(&db_path),
                    "wal_mode": wal_ok,
                    "lesson_count": lesson_count,
                    "observation_count": observation_count,
                    "enforcement_mode": enforcement_mode,
                    "has_repo_map": brain_root.join("REPO_MAP.md").is_file(),
                    "has_verify_suites": brain_root.join("VERIFY_SUITES.json").is_file(),
                    "queue_depth": queue_depth(index_dir),
                    "companion_disabled_code_search": disable_code_search,
                }),
                false,
            )
        }
        "gladron_query_output" => {
            let output_id = args.get("output_id").and_then(Value::as_str).unwrap_or("");
            let query = args.get("query").and_then(Value::as_str).unwrap_or("");
            let offset = args.get("offset").and_then(Value::as_u64).unwrap_or(0) as i64;
            let limit = args.get("limit").and_then(Value::as_u64).unwrap_or(10).clamp(1, 25) as i64;
            let db_path = index_dir.join("output_cache.db");
            let Ok(conn) = connect_readonly(&db_path) else {
                return (json!({"ok": true, "hits": [], "more": false}), false);
            };
            let fts_q = format!("\"{}\"", query.replace('"', ""));
            let mut hits = Vec::new();
            let fetch_lim = limit + 1;
            if let Ok(mut stmt) = conn.prepare(
                "SELECT start_line, end_line, content FROM outputs_fts
                 WHERE output_id = ?1 AND outputs_fts MATCH ?2 LIMIT ?3 OFFSET ?4",
            ) {
                if let Ok(rows) = stmt.query_map(params![output_id, fts_q, fetch_lim, offset], |r| {
                    Ok(json!({
                        "start_line": r.get::<_, i64>(0)?,
                        "end_line": r.get::<_, i64>(1)?,
                        "content": r.get::<_, String>(2)?
                    }))
                }) {
                    for r in rows.flatten() {
                        hits.push(r);
                    }
                }
            }
            let more = (hits.len() as i64) > limit;
            if more {
                hits.truncate(limit as usize);
            }
            (
                json!({
                    "ok": true,
                    "output_id": output_id,
                    "offset": offset,
                    "limit": limit,
                    "more": more,
                    "hits": hits
                }),
                false,
            )
        }
        "gladron_search_code" if !disable_code_search => {
            let query = args.get("query").and_then(Value::as_str).unwrap_or("");
            let limit = args.get("limit").and_then(Value::as_u64).unwrap_or(20) as usize;
            let forbidden = load_forbidden_paths(brain_root);
            let hits = simple_code_search(repo_root, query, limit, &forbidden);
            (json!({"hits": hits}), false)
        }
        "gladron_read_outline" if !disable_code_search => {
            let rel = args.get("path").and_then(Value::as_str).unwrap_or("").trim();
            if rel.is_empty() {
                return (json!({"error": "Missing path argument"}), true);
            }
            let forbidden = load_forbidden_paths(brain_root);
            if is_forbidden_rel_path(rel, &forbidden) {
                return (json!({"error": format!("Access denied by policy.json forbidden_paths: {rel}")}), true);
            }
            let canon_root = dunce::canonicalize(repo_root).unwrap_or_else(|_| repo_root.to_path_buf());
            let target = PathBuf::from(repo_root).join(rel);
            let Ok(canon_target) = ensure_within_repo(&canon_root, &target) else {
                return (json!({"error": "Path escapes repository root"}), true);
            };
            if !canon_target.is_file() {
                return (json!({"error": format!("Cannot read {rel}")}), true);
            }
            let rel_canon = canon_target
                .strip_prefix(&canon_root)
                .map(to_forward_slashes)
                .unwrap_or_else(|_| rel.replace('\\', "/"));
            if is_forbidden_rel_path(&rel_canon, &forbidden) {
                return (json!({"error": format!("Access denied by policy.json forbidden_paths: {rel_canon}")}), true);
            }
            let Ok(text) = read_text_bom_tolerant(&canon_target) else {
                return (json!({"error": format!("Cannot read {rel}")}), true);
            };
            let outline: Vec<String> = text
                .lines()
                .enumerate()
                .filter_map(|(idx, line)| {
                    let t = line.trim_start();
                    let up = t.to_ascii_uppercase();
                    let is_rust_vis = t.starts_with("pub ")
                        || t.starts_with("pub(crate) ")
                        || t.starts_with("pub(super) ");
                    let is_cs_decl = (t.starts_with("public ")
                        || t.starts_with("internal ")
                        || t.starts_with("private ")
                        || t.starts_with("protected "))
                        && (t.contains(" class ")
                            || t.contains(" interface ")
                            || t.contains(" record ")
                            || t.contains(" struct ")
                            || t.contains(" enum "));
                    let is_decl = t.starts_with("def ")
                        || t.starts_with("async def ")
                        || t.starts_with("class ")
                        || (is_rust_vis
                            && (t.contains(" fn ")
                                || t.contains(" struct ")
                                || t.contains(" enum ")
                                || t.contains(" trait ")
                                || t.contains(" type ")
                                || t.contains(" const ")
                                || t.contains(" mod ")))
                        || t.starts_with("fn ")
                        || t.starts_with("async fn ")
                        || t.starts_with("unsafe fn ")
                        || t.starts_with("struct ")
                        || t.starts_with("enum ")
                        || t.starts_with("trait ")
                        || t.starts_with("impl ")
                        || t.starts_with("impl<")
                        || t.starts_with("export ")
                        || t.starts_with("interface ")
                        || t.starts_with("type ")
                        || t.starts_with("func ")
                        || t.starts_with("namespace ")
                        || t.starts_with("message ")
                        || t.starts_with("service ")
                        || t.starts_with("rpc ")
                        || is_cs_decl
                        || up.starts_with("CREATE TABLE ")
                        || up.starts_with("CREATE POLICY ")
                        || up.starts_with("CREATE OR REPLACE FUNCTION ")
                        || up.starts_with("CREATE FUNCTION ")
                        || up.starts_with("CREATE OR REPLACE TRIGGER ")
                        || up.starts_with("CREATE TRIGGER ")
                        || up.starts_with("CREATE VIEW ")
                        || up.starts_with("CREATE OR REPLACE VIEW ")
                        || up.starts_with("CREATE INDEX ")
                        || up.starts_with("CREATE UNIQUE INDEX ");
                    if is_decl {
                        Some(format!("{}: {}", idx + 1, redact_text(t)))
                    } else {
                        None
                    }
                })
                .take(120)
                .collect();
            (json!({"path": rel_canon, "outline": outline}), false)
        }
        _ => (json!({"error": format!("Unknown tool: {name}")}), true),
    }
}

fn simple_code_search(
    repo_root: &Path,
    query: &str,
    limit: usize,
    forbidden: &[String],
) -> Vec<Value> {
    if query.trim().is_empty() {
        return Vec::new();
    }
    let query_low = query.to_ascii_lowercase();
    let mut hits = Vec::new();
    let mut stack = vec![repo_root.to_path_buf()];
    while let Some(dir) = stack.pop() {
        if hits.len() >= limit {
            break;
        }
        let Ok(rd) = fs::read_dir(&dir) else { continue };
        for entry in rd.flatten() {
            let p = entry.path();
            let name = p.file_name().and_then(|s| s.to_str()).unwrap_or("");
            if matches!(
                name,
                ".git"
                    | "node_modules"
                    | "target"
                    | ".venv"
                    | "venv"
                    | "dist"
                    | "build"
                    | "bin"
                    | "obj"
                    | ".output"
                    | ".wxt"
                    | ".devbrain"
                    | ".runtime"
                    | ".legacy_migrated"
                    | "archive_refs"
                    | "playwright-report"
                    | "test-results"
                    | "coverage"
                    | ".vs"
                    | ".cargo"
                    | "logs"
                    | "__pycache__"
                    | ".mypy_cache"
                    | ".ruff_cache"
                    | ".pytest_cache"
                    | ".hypothesis"
            ) {
                continue;
            }
            let rel_posix = p
                .strip_prefix(repo_root)
                .map(to_forward_slashes)
                .unwrap_or_default();
            if is_forbidden_rel_path(&rel_posix, forbidden) {
                continue;
            }
            if p.is_dir() {
                stack.push(p);
            } else if p.is_file() {
                let ext = p
                    .extension()
                    .and_then(|s| s.to_str())
                    .unwrap_or("")
                    .to_ascii_lowercase();
                if matches!(
                    ext.as_str(),
                    "exe" | "dll" | "pdb" | "png" | "jpg" | "jpeg" | "gif" | "ico" | "woff"
                        | "woff2" | "zip" | "pdf" | "docx" | "sqlite" | "sqlite3" | "db" | "lock"
                        | "wasm" | "node" | "so" | "a" | "rlib" | "o" | "bin" | "map" | "ttf"
                        | "otf" | "eot" | "mp4" | "webm" | "wav" | "mp3" | "dat" | "snk"
                ) {
                    continue;
                }
                if let Ok(meta) = fs::metadata(&p) {
                    if meta.len() > 512_000 {
                        continue;
                    }
                }
                if let Ok(text) = read_text_bom_tolerant(&p) {
                    for (idx, line) in text.lines().enumerate() {
                        if line.contains(query) || line.to_ascii_lowercase().contains(&query_low) {
                            let safe_snip: String = redact_text(line).chars().take(160).collect();
                            hits.push(json!({
                                "file": rel_posix,
                                "line": idx + 1,
                                "text": safe_snip,
                            }));
                            if hits.len() >= limit {
                                break;
                            }
                        }
                    }
                }
            }
        }
    }
    hits
}

pub fn handle_rpc_request(
    req: &Value,
    repo_root: &Path,
    brain_root: &Path,
    index_dir: &Path,
    disable_code_search: bool,
) -> Option<Value> {
    let method = req.get("method").and_then(Value::as_str).unwrap_or("");
    let id = req.get("id").cloned();
    if method.starts_with("notifications/") {
        return None;
    }
    let params = req.get("params").cloned().unwrap_or_else(|| json!({}));

    let result = match method {
        "initialize" => {
            let requested = params
                .get("protocolVersion")
                .and_then(Value::as_str)
                .unwrap_or(PROTOCOL_LATEST);
            let negotiated = if requested == PROTOCOL_LEGACY {
                PROTOCOL_LEGACY
            } else {
                PROTOCOL_LATEST
            };
            json!({
                "protocolVersion": negotiated,
                "capabilities": {
                    "tools": {"listChanged": false},
                    "resources": {"listChanged": false},
                    "skills": {"listChanged": false}
                },
                "serverInfo": {
                    "name": "gladron-edge",
                    "version": env!("CARGO_PKG_VERSION")
                }
            })
        }
        "server/discover" => json!({
            "resultType": "complete",
            "supportedVersions": [PROTOCOL_LATEST, PROTOCOL_LEGACY],
            "capabilities": {
                "tools": {"listChanged": false},
                "resources": {"listChanged": false},
                "skills": {"listChanged": false}
            },
            "_meta": {
                "io.modelcontextprotocol/serverInfo": {
                    "name": "gladron-edge",
                    "version": env!("CARGO_PKG_VERSION")
                }
            },
            "ttlMs": 0,
            "cacheScope": "private"
        }),
        "ping" => json!({"resultType": "complete"}),
        "tools/list" => json!({
            "tools": tools_schema(disable_code_search),
            "resultType": "complete",
            "ttlMs": 0,
            "cacheScope": "private"
        }),
        "tools/call" => {
            let name = params.get("name").and_then(Value::as_str).unwrap_or("");
            let args = params.get("arguments").cloned().unwrap_or_else(|| json!({}));
            let (payload, is_err) =
                call_tool(repo_root, brain_root, index_dir, disable_code_search, name, &args);
            json!({
                "content": [{"type": "text", "text": payload.to_string()}],
                "isError": is_err,
                "resultType": "complete"
            })
        }
        "skills/list" => {
            let skills = list_skills(repo_root);
            json!({
                "skills": skills.iter().map(|s| json!({
                    "name": s.name,
                    "uri": s.uri,
                    "description": s.description,
                    "sizeBytes": s.size_bytes,
                    "sha256": s.sha256,
                    "frontmatterKeys": s.frontmatter_keys,
                    "validFrontmatter": s.frontmatter_keys <= 6
                })).collect::<Vec<_>>(),
                "resultType": "complete",
                "ttlMs": 0,
                "cacheScope": "private"
            })
        }
        "skills/get" => {
            let uri = params
                .get("uri")
                .or_else(|| params.get("name"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let skills = list_skills(repo_root);
            match skills.iter().find(|s| s.uri == uri || s.name == uri) {
                Some(s) => json!({
                    "name": s.name,
                    "uri": s.uri,
                    "sizeBytes": s.size_bytes,
                    "sha256": s.sha256,
                    "content": s.content,
                    "resultType": "complete"
                }),
                None => return Some(json!({
                    "jsonrpc": "2.0",
                    "id": id,
                    "error": {"code": -32602, "message": format!("Skill not found: {uri}")}
                })),
            }
        }
        "resources/list" => {
            let skills = list_skills(repo_root);
            json!({
                "resources": skills.iter().map(|s| json!({
                    "uri": s.uri,
                    "name": s.name,
                    "mimeType": "text/markdown",
                    "size": s.size_bytes
                })).collect::<Vec<_>>(),
                "resultType": "complete",
                "ttlMs": 0,
                "cacheScope": "private"
            })
        }
        "resources/templates/list" => json!({
            "resourceTemplates": [],
            "resultType": "complete",
            "ttlMs": 0,
            "cacheScope": "private"
        }),
        "resources/read" => {
            let uri = params.get("uri").and_then(Value::as_str).unwrap_or("");
            let skills = list_skills(repo_root);
            match skills.iter().find(|s| s.uri == uri) {
                Some(s) => json!({
                    "contents": [{"uri": s.uri, "mimeType": "text/markdown", "text": s.content}],
                    "resultType": "complete"
                }),
                None => json!({"contents": [], "resultType": "complete"}),
            }
        }
        _ => {
            return Some(json!({
                "jsonrpc": "2.0",
                "id": id,
                "error": {"code": -32601, "message": format!("Method not found: {method}")}
            }));
        }
    };

    Some(json!({
        "jsonrpc": "2.0",
        "id": id,
        "result": result
    }))
}

pub fn run_mcp_stdio(start_dir: &Path, disable_code_search: bool) -> Result<()> {
    let repo_root = resolve_repo_root(start_dir);
    let brain_root = repo_root.join(".devbrain");
    let index_dir = repo_index_dir(&repo_root);

    let stdin = io::stdin();
    let mut stdout = io::stdout();
    for line in stdin.lock().lines() {
        let line = line?;
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let Ok(req) = serde_json::from_str::<Value>(trimmed) else {
            continue;
        };
        if let Some(resp) =
            handle_rpc_request(&req, &repo_root, &brain_root, &index_dir, disable_code_search)
        {
            writeln!(stdout, "{resp}")?;
            stdout.flush()?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_tools_schema_compact_and_disable_flag() {
        let full = tools_schema(false);
        assert_eq!(full.len(), 7);
        let lean = tools_schema(true);
        assert_eq!(lean.len(), 5);
        let full_json = serde_json::to_string(&full).unwrap();
        assert!(full_json.len() < 4800, "Schema too large: {}", full_json.len());
    }

    #[test]
    fn test_mcp_2026_07_28_discover_and_forbidden_path_isolation() {
        let root = std::env::temp_dir().join(format!("gladron_mcp_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let brain = root.join(".devbrain");
        let idx = root.join("idx");
        fs::create_dir_all(&brain).unwrap();
        fs::write(
            brain.join("policy.json"),
            r#"{"forbidden_paths":["Secret Arch.md","archive_refs/"]}"#,
        )
        .unwrap();
        fs::write(root.join("Secret Arch.md"), "export function forbiddenToken() {}\n").unwrap();
        fs::write(root.join("app.ts"), "export function safeToken() {}\n").unwrap();

        let disc = handle_rpc_request(
            &json!({"jsonrpc":"2.0","id":1,"method":"server/discover","params":{}}),
            &root,
            &brain,
            &idx,
            false,
        )
        .unwrap();
        let res = &disc["result"];
        assert_eq!(res["resultType"], "complete");
        assert!(res["supportedVersions"].as_array().unwrap().contains(&json!("2026-07-28")));
        assert!(res["capabilities"].is_object());
        assert_eq!(res["_meta"]["io.modelcontextprotocol/serverInfo"]["name"], "gladron-edge");
        assert_eq!(res["ttlMs"], 0);
        assert_eq!(res["cacheScope"], "private");

        // Forbidden path blocked in both search and outline
        let search = handle_rpc_request(
            &json!({"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"gladron_search_code","arguments":{"query":"Token"}}}),
            &root,
            &brain,
            &idx,
            false,
        )
        .unwrap();
        let search_txt = search["result"]["content"][0]["text"].as_str().unwrap();
        assert!(search_txt.contains("app.ts"));
        assert!(!search_txt.contains("Secret Arch.md"));

        let outline_forb = handle_rpc_request(
            &json!({"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"gladron_read_outline","arguments":{"path":"Secret Arch.md"}}}),
            &root,
            &brain,
            &idx,
            false,
        )
        .unwrap();
        assert_eq!(outline_forb["result"]["isError"], true);

        let outline_trav = handle_rpc_request(
            &json!({"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"gladron_read_outline","arguments":{"path":"../../Windows/win.ini"}}}),
            &root,
            &brain,
            &idx,
            false,
        )
        .unwrap();
        assert_eq!(outline_trav["result"]["isError"], true);

        // Checkpoint with milestone updates Last-Session.md AND tags Journal.md
        let cp = handle_rpc_request(
            &json!({"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"gladron_brain_checkpoint","arguments":{"milestone":"M1.2","summary":"MCP 2026-07-28 verified"}}}),
            &root,
            &brain,
            &idx,
            false,
        )
        .unwrap();
        assert_eq!(cp["result"]["resultType"], "complete");
        assert_eq!(cp["result"]["isError"], false);
        let j_txt = read_text_bom_tolerant(&brain.join("Journal.md")).unwrap();
        assert!(j_txt.contains("`M1.2`:"));
        assert!(j_txt.contains("MCP 2026-07-28 verified"));
        let ls_txt = read_text_bom_tolerant(&brain.join("Last-Session.md")).unwrap();
        assert!(ls_txt.contains("`M1.2`"));

        // Polyglot outline covers Rust pub(crate), C# sealed partial class, and Protobuf message/rpc
        fs::write(
            root.join("broker.rs"),
            "pub(crate) struct Broker;\npub async fn run_broker() {}\n",
        )
        .unwrap();
        fs::write(
            root.join("MainWindow.cs"),
            "namespace SampleApp.Ui;\npublic sealed partial class MainWindow {}\n",
        )
        .unwrap();
        let rs_out = handle_rpc_request(
            &json!({"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"gladron_read_outline","arguments":{"path":"broker.rs"}}}),
            &root,
            &brain,
            &idx,
            false,
        )
        .unwrap();
        let rs_txt = rs_out["result"]["content"][0]["text"].as_str().unwrap();
        assert!(rs_txt.contains("pub(crate) struct Broker"));
        let cs_out = handle_rpc_request(
            &json!({"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"gladron_read_outline","arguments":{"path":"MainWindow.cs"}}}),
            &root,
            &brain,
            &idx,
            false,
        )
        .unwrap();
        let cs_txt = cs_out["result"]["content"][0]["text"].as_str().unwrap();
        assert!(cs_txt.contains("public sealed partial class MainWindow"));

        let _ = fs::remove_dir_all(&root);
    }
}
