//! Multi-IDE lifecycle hook handler (`antigravity`, `codex`, `claude`, `gemini`, `cursor`, `opencode`).
//! Runs synchronously with zero Tokio overhead for `<15 ms` P95 latency on Windows.

use std::fs::{self, OpenOptions};
use std::io::{self, Read, Write};
use std::path::Path;
use std::sync::OnceLock;
use std::time::Instant;

use jiff::Timestamp;
use regex::Regex;
use serde_json::{json, Value};

use gladron_core::fs_safe::read_text_bom_tolerant;
use gladron_core::memory::enqueue_index_sync;
use gladron_core::paths::{repo_index_dir, resolve_repo_root_fast};
use gladron_core::redact::{redact_text, scan_findings};

fn git_push_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)\bgit\b(?:\s+(?:-[A-Za-z]|--[A-Za-z0-9-]+(?:=\S+)?)(?:\s+[^-|;&\s]\S*)?)*\s+push\b")
            .expect("valid git push regex")
    })
}

fn env_exfil_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)(?:\bcat\b|\btype\b|\bget-content\b|\bcurl\b|\bwget\b|\binvoke-webrequest\b).*\.env\b")
            .expect("valid env exfil regex")
    })
}

fn read_stdin_json() -> Value {
    let mut raw = String::new();
    let _ = io::stdin().read_to_string(&mut raw);
    let cleaned = raw.trim_start_matches('\u{FEFF}').trim();
    if cleaned.is_empty() {
        return json!({});
    }
    serde_json::from_str::<Value>(cleaned).unwrap_or_else(|_| json!({}))
}

fn load_forbidden_paths(brain_root: &Path) -> Vec<String> {
    let policy = brain_root.join("policy.json");
    let Ok(raw) = read_text_bom_tolerant(&policy) else {
        return Vec::new();
    };
    let Ok(val) = serde_json::from_str::<Value>(&raw) else {
        return Vec::new();
    };
    val.get("forbidden_paths")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(|s| s.trim().replace('\\', "/").to_ascii_lowercase())
                .filter(|s| !s.is_empty())
                .collect()
        })
        .unwrap_or_default()
}

fn extract_tool_info(payload: &Value) -> (String, String) {
    let tool = payload
        .get("tool_name")
        .or_else(|| payload.get("tool"))
        .or_else(|| payload.get("toolCall").and_then(|tc| tc.get("name")))
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_ascii_lowercase();

    let input_val = payload
        .get("tool_input")
        .or_else(|| payload.get("input"))
        .or_else(|| payload.get("toolCall").and_then(|tc| tc.get("args")));

    let input_str = match input_val {
        Some(Value::String(s)) => s.clone(),
        Some(other) => other.to_string(),
        None => String::new(),
    };
    (tool, input_str)
}

fn build_startup_delta(brain_root: &Path) -> String {
    let mut parts = Vec::new();
    let ls = brain_root.join("Last-Session.md");
    if let Ok(text) = read_text_bom_tolerant(&ls) {
        let trimmed = text.trim();
        if !trimmed.is_empty() {
            let cap: String = trimmed.chars().take(1200).collect();
            parts.push(format!("## Last Session\n{cap}"));
        }
    }
    let threads = brain_root.join("Threads.md");
    if let Ok(text) = read_text_bom_tolerant(&threads) {
        let trimmed = text.trim();
        if !trimmed.is_empty() {
            let cap: String = trimmed.chars().take(900).collect();
            parts.push(format!("## Active Threads\n{cap}"));
        }
    }
    if parts.is_empty() {
        return String::new();
    }
    format!("[GLADRON DEVBRAIN DELTA]\n\n{}", parts.join("\n\n"))
}

fn emit_allow(client: &str, event: &str) -> (String, u8) {
    let c = client.to_ascii_lowercase();
    let e = event.to_ascii_lowercase();
    let val = match c.as_str() {
        "antigravity" => {
            if e.contains("start") || e.contains("invocation") {
                json!({})
            } else {
                json!({"decision":"allow"})
            }
        }
        "codex" | "claude" => {
            json!({
                "hookSpecificOutput": {
                    "hookEventName": if e.contains("start") { "SessionStart" } else { "PreToolUse" },
                    "permissionDecision": "allow"
                }
            })
        }
        "gemini" => json!({"decision":"allow"}),
        "cursor" => json!({"permission":"allow"}),
        _ => json!({"decision":"allow"}),
    };
    (val.to_string(), 0)
}

fn emit_deny(client: &str, event: &str, reason: &str) -> (String, u8) {
    let c = client.to_ascii_lowercase();
    let e = event.to_ascii_lowercase();
    let (val, code) = match c.as_str() {
        "antigravity" => (json!({"decision":"deny","reason":reason}), 0),
        "codex" => (
            json!({
                "hookSpecificOutput": {
                    "hookEventName": if e.contains("start") { "SessionStart" } else { "PreToolUse" },
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason
                }
            }),
            0,
        ),
        "claude" => (
            json!({
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason
                }
            }),
            2,
        ),
        "gemini" => (json!({"decision":"deny","reason":reason}), 0),
        "cursor" => (json!({"permission":"deny","user_message":reason}), 0),
        _ => (json!({"decision":"deny","reason":reason}), 0),
    };
    (val.to_string(), code)
}

fn emit_session_start(client: &str, delta: &str) -> (String, u8) {
    if delta.is_empty() {
        return emit_allow(client, "session-start");
    }
    let val = match client.to_ascii_lowercase().as_str() {
        "antigravity" => json!({"injectSteps":[{"systemMessage":{"systemMessage":delta}}]}),
        "codex" | "claude" => json!({
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": delta
            }
        }),
        "cursor" => json!({"additional_context": delta}),
        _ => json!({"decision":"allow","additionalContext": delta}),
    };
    (val.to_string(), 0)
}

fn append_decision_log(
    index_dir: &Path,
    client: &str,
    event: &str,
    tool: &str,
    decision: &str,
    reason: &str,
    duration_ms: f64,
) {
    let _ = fs::create_dir_all(index_dir);
    let log_path = index_dir.join("hook_decisions.jsonl");
    let rec = json!({
        "ts": Timestamp::now().to_string(),
        "client": client,
        "event": event,
        "tool": tool,
        "decision": decision,
        "reason": redact_text(reason),
        "duration_ms": (duration_ms * 100.0).round() / 100.0,
    });
    if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(&log_path) {
        let _ = writeln!(f, "{rec}");
    }
}

/// Execute a hook invocation and print strictly single-line JSON to `stdout`.
pub fn run_hook(client: &str, event: &str, start_dir: &Path) -> u8 {
    let started = Instant::now();
    if std::env::var("GLADRON_INTERNAL_AUDIT").as_deref() == Ok("1")
        || std::env::var("DEVBRAIN_HOOK_DISABLED").as_deref() == Ok("1")
    {
        let (out, code) = emit_allow(client, event);
        println!("{out}");
        return code;
    }

    let payload = read_stdin_json();
    let repo_root = resolve_repo_root_fast(start_dir);
    let brain_root = repo_root.join(".devbrain");
    let index_dir = repo_index_dir(&repo_root);
    let ev_low = event.to_ascii_lowercase();

    let (tool, input_str) = extract_tool_info(&payload);

    let (output, exit_code, decision, reason) = if ev_low.contains("start")
        || ev_low.contains("invocation")
    {
        let delta = build_startup_delta(&brain_root);
        let (o, c) = emit_session_start(client, &delta);
        (o, c, "allow", "session_start")
    } else if ev_low.contains("stop") || ev_low.contains("end") {
        let _ = enqueue_index_sync(&index_dir, client, event);
        let (o, c) = emit_allow(client, event);
        (o, c, "allow", "enqueued_index_sync")
    } else if ev_low.contains("pre") || ev_low.contains("before") {
        let input_low = input_str.to_ascii_lowercase().replace('\\', "/");
        if git_push_re().is_match(&input_str) {
            let msg = "Blocked by Gladron policy: `git push` is not allowed from automated hooks.";
            let (o, c) = emit_deny(client, event, msg);
            (o, c, "deny", msg)
        } else if env_exfil_re().is_match(&input_str) {
            let msg = "Blocked by Gladron policy: reading or exfiltrating `.env` via shell is forbidden.";
            let (o, c) = emit_deny(client, event, msg);
            (o, c, "deny", msg)
        } else if (tool.contains("patch") || tool.contains("write") || tool.contains("edit"))
            && !scan_findings(&input_str).is_empty()
        {
            let msg = "Blocked by Gladron policy: secret, <private> block, or local user path detected in edit payload.";
            let (o, c) = emit_deny(client, event, msg);
            (o, c, "deny", msg)
        } else {
            let forbidden = load_forbidden_paths(&brain_root);
            if let Some(hit) = forbidden.iter().find(|pat| input_low.contains(pat.as_str())) {
                let msg = format!("Blocked by Gladron policy: forbidden path `{hit}`.");
                let (o, c) = emit_deny(client, event, &msg);
                (o, c, "deny", "forbidden_path")
            } else {
                let (o, c) = emit_allow(client, event);
                (o, c, "allow", "ok")
            }
        }
    } else {
        let (o, c) = emit_allow(client, event);
        (o, c, "allow", "ok")
    };

    let elapsed_ms = started.elapsed().as_secs_f64() * 1000.0;
    append_decision_log(&index_dir, client, event, &tool, decision, reason, elapsed_ms);
    println!("{output}");
    exit_code
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_git_push_obfuscation_detection() {
        assert!(git_push_re().is_match("git push origin main"));
        assert!(git_push_re().is_match("git -C repo push"));
        assert!(git_push_re().is_match("git --work-tree=sub push --force"));
        assert!(git_push_re().is_match("echo ok; git push"));
        assert!(!git_push_re().is_match("git status"));
    }

    #[test]
    fn test_client_deny_exit_codes() {
        let (_, claude_code) = emit_deny("claude", "pre-tool-use", "blocked");
        assert_eq!(claude_code, 2);
        let (gem_out, gem_code) = emit_deny("gemini", "BeforeTool", "blocked");
        assert_eq!(gem_code, 0);
        assert!(gem_out.contains("\"decision\":\"deny\""));
        let (cur_out, _) = emit_deny("cursor", "beforeShellExecution", "blocked");
        assert!(cur_out.contains("\"permission\":\"deny\""));
    }
}
