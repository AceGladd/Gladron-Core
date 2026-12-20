//! PII, OS-username path, secret, and `<private>...</private>` block redaction.

use std::sync::OnceLock;

use regex::Regex;
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct RedactionFinding {
    pub kind: String,
    pub snippet: String,
}

struct Patterns {
    private_block: Regex,
    pem: Regex,
    sb_secret: Regex,
    openai_sk: Regex,
    ghp: Regex,
    google_aiza: Regex,
    aws_akia: Regex,
    assign_secret: Regex,
    user_path: Regex,
}

fn patterns() -> &'static Patterns {
    static LOCK: OnceLock<Patterns> = OnceLock::new();
    LOCK.get_or_init(|| Patterns {
        private_block: Regex::new(r"(?is)<private>.*?</private>")
            .expect("valid private_block regex"),
        pem: Regex::new(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")
            .expect("valid pem regex"),
        sb_secret: Regex::new(r"\bsb_secret_[A-Za-z0-9_-]{10,}")
            .expect("valid sb_secret regex"),
        openai_sk: Regex::new(r"\bsk-[A-Za-z0-9_-]{20,}").expect("valid openai_sk regex"),
        ghp: Regex::new(r"\bghp_[A-Za-z0-9]{20,}").expect("valid ghp regex"),
        google_aiza: Regex::new(r"\bAIza[0-9A-Za-z_-]{20,}").expect("valid google_aiza regex"),
        aws_akia: Regex::new(r"\bAKIA[0-9A-Z]{16}\b").expect("valid aws_akia regex"),
        assign_secret: Regex::new(r#"(?i)\b(api_key|apikey|secret|token|password)\s*[:=]\s*["']?([A-Za-z0-9_\-./+=]{12,})["']?"#)
            .expect("valid assign_secret regex"),
        user_path: Regex::new(r#"(?i)(?:[A-Z]:[/\\]Users[/\\][^/\\\s"']+|/Users/[^/\s"']+|/home/[^/\s"']+)"#)
            .expect("valid user_path regex"),
    })
}

/// Strip `<private>...</private>` blocks before indexing or committing.
pub fn strip_private_blocks(text: &str) -> String {
    patterns()
        .private_block
        .replace_all(text, "[REDACTED_PRIVATE]")
        .into_owned()
}

/// Redact `<private>` blocks, API keys/tokens, PEM keys, and local OS-user paths.
pub fn redact_text(text: &str) -> String {
    let p = patterns();
    let s = p.private_block.replace_all(text, "[REDACTED_PRIVATE]");
    let s = p.pem.replace_all(&s, "[REDACTED_PEM_KEY]");
    let s = p.sb_secret.replace_all(&s, "[REDACTED_SB_SECRET]");
    let s = p.openai_sk.replace_all(&s, "[REDACTED_API_KEY]");
    let s = p.ghp.replace_all(&s, "[REDACTED_GH_TOKEN]");
    let s = p.google_aiza.replace_all(&s, "[REDACTED_GOOGLE_KEY]");
    let s = p.aws_akia.replace_all(&s, "[REDACTED_AWS_KEY]");
    let s = p.assign_secret.replace_all(&s, "$1=[REDACTED]");
    p.user_path
        .replace_all(&s, "[REDACTED_USER_PATH]")
        .into_owned()
}

/// Scan text for portable-file hazards (`<private>` blocks, secrets, or local OS user paths).
pub fn scan_findings(text: &str) -> Vec<RedactionFinding> {
    let p = patterns();
    let checks: [(&str, &Regex); 8] = [
        ("private_block", &p.private_block),
        ("pem_key", &p.pem),
        ("sb_secret", &p.sb_secret),
        ("openai_key", &p.openai_sk),
        ("github_token", &p.ghp),
        ("google_key", &p.google_aiza),
        ("aws_key", &p.aws_akia),
        ("local_user_path", &p.user_path),
    ];
    let mut findings = Vec::new();
    for (kind, re) in checks {
        for m in re.find_iter(text).take(5) {
            findings.push(RedactionFinding {
                kind: kind.to_string(),
                snippet: format!("len={}", m.as_str().len()),
            });
        }
    }
    findings
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_redact_private_and_secrets() {
        let sample = "hello <private>my secret notes</private> sk-1234567890abcdefghijklmnop";
        let cleaned = redact_text(sample);
        assert!(!cleaned.contains("my secret notes"));
        assert!(!cleaned.contains("sk-1234567890"));
        assert!(cleaned.contains("[REDACTED_PRIVATE]"));
        assert!(cleaned.contains("[REDACTED_API_KEY]"));
        assert_eq!(scan_findings(sample).len(), 2);
    }
}
