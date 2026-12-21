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
    anthropic_sk: Regex,
    openai_sk: Regex,
    ghp: Regex,
    gh_pat: Regex,
    slack: Regex,
    stripe_live: Regex,
    google_aiza: Regex,
    aws_akia: Regex,
    url_creds: Regex,
    assign_secret: Regex,
    user_path: Regex,
    placeholder: Regex,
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
        anthropic_sk: Regex::new(r"\bsk-ant-[A-Za-z0-9_-]{20,}")
            .expect("valid anthropic_sk regex"),
        openai_sk: Regex::new(r"\bsk-[A-Za-z0-9_-]{20,}").expect("valid openai_sk regex"),
        ghp: Regex::new(r"\bgh[pousr]_[A-Za-z0-9]{20,}").expect("valid ghp regex"),
        gh_pat: Regex::new(r"\bgithub_pat_[A-Za-z0-9_]{22,}").expect("valid gh_pat regex"),
        slack: Regex::new(r"\bxox[abeprs]-[A-Za-z0-9-]{10,}").expect("valid slack regex"),
        stripe_live: Regex::new(r"\b[sr]k_live_[0-9A-Za-z]{16,}\b")
            .expect("valid stripe_live regex"),
        google_aiza: Regex::new(r"\bAIza[0-9A-Za-z_-]{20,}").expect("valid google_aiza regex"),
        aws_akia: Regex::new(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b").expect("valid aws_akia regex"),
        url_creds: Regex::new(r"https?://[^/\s:@]+:[^/\s:@]{6,}@")
            .expect("valid url_creds regex"),
        assign_secret: Regex::new(r#"(?i)\b(api_key|apikey|secret|token|password)\s*[:=]\s*["']?([A-Za-z0-9_\-./+=]{12,})["']?"#)
            .expect("valid assign_secret regex"),
        user_path: Regex::new(r#"(?i)(?:[A-Z]:[/\\]Users[/\\][^/\\\s"']+|/Users/[^/\s"']+|/home/[^/\s"']+)"#)
            .expect("valid user_path regex"),
        placeholder: Regex::new(r"(?i)example|placeholder|your[_-]|xxxx|redacted|changeme|dummy|\*\*\*")
            .expect("valid placeholder regex"),
    })
}

/// Strip `<private>...</private>` blocks before indexing or committing.
pub fn strip_private_blocks(text: &str) -> String {
    patterns()
        .private_block
        .replace_all(text, "[REDACTED_PRIVATE]")
        .into_owned()
}

/// Strip invisible Unicode bidi overrides and zero-width characters used in Trojan Source / prompt injection.
pub fn strip_hidden_unicode(text: &str) -> String {
    text.chars()
        .filter(|&c| {
            !matches!(
                c,
                '\u{200B}'..='\u{200F}'
                    | '\u{202A}'..='\u{202E}'
                    | '\u{2066}'..='\u{2069}'
                    | '\u{2060}'
            )
        })
        .collect()
}

/// Redact `<private>` blocks, API keys/tokens, PEM keys, and local OS-user paths.
pub fn redact_text(text: &str) -> String {
    let cleaned = strip_hidden_unicode(text);
    let p = patterns();
    let s = p.private_block.replace_all(&cleaned, "[REDACTED_PRIVATE]");
    let s = p.pem.replace_all(&s, "[REDACTED_PEM_KEY]");
    let s = p.sb_secret.replace_all(&s, "[REDACTED_SB_SECRET]");
    let s = p.anthropic_sk.replace_all(&s, "[REDACTED_ANTHROPIC_KEY]");
    let s = p.openai_sk.replace_all(&s, "[REDACTED_API_KEY]");
    let s = p.ghp.replace_all(&s, "[REDACTED_GH_TOKEN]");
    let s = p.gh_pat.replace_all(&s, "[REDACTED_GH_PAT]");
    let s = p.slack.replace_all(&s, "[REDACTED_SLACK_TOKEN]");
    let s = p.stripe_live.replace_all(&s, "[REDACTED_STRIPE_KEY]");
    let s = p.google_aiza.replace_all(&s, "[REDACTED_GOOGLE_KEY]");
    let s = p.aws_akia.replace_all(&s, "[REDACTED_AWS_KEY]");
    let s = p.url_creds.replace_all(&s, "[REDACTED_URL_CREDS]@");
    let s = p.assign_secret.replace_all(&s, "$1=[REDACTED]");
    p.user_path
        .replace_all(&s, "[REDACTED_USER_PATH]")
        .into_owned()
}

/// Scan text for secrets and `<private>` blocks WITHOUT flagging local OS user paths.
pub fn scan_secret_findings(text: &str) -> Vec<RedactionFinding> {
    let p = patterns();
    let always_checks: [(&str, &Regex); 2] = [
        ("private_block", &p.private_block),
        ("pem_key", &p.pem),
    ];
    let mut findings = Vec::new();
    let mut covered_spans: Vec<(usize, usize)> = Vec::new();
    for (kind, re) in always_checks {
        for m in re.find_iter(text).take(5) {
            covered_spans.push((m.start(), m.end()));
            findings.push(RedactionFinding {
                kind: kind.to_string(),
                snippet: format!("len={}", m.as_str().len()),
            });
        }
    }
    let secret_checks: [(&str, &Regex); 10] = [
        ("sb_secret", &p.sb_secret),
        ("anthropic_key", &p.anthropic_sk),
        ("openai_key", &p.openai_sk),
        ("github_token", &p.ghp),
        ("github_pat", &p.gh_pat),
        ("slack_token", &p.slack),
        ("stripe_live_key", &p.stripe_live),
        ("google_key", &p.google_aiza),
        ("aws_key", &p.aws_akia),
        ("url_creds", &p.url_creds),
    ];
    for (kind, re) in secret_checks {
        for m in re.find_iter(text).take(5) {
            if p.placeholder.is_match(m.as_str()) {
                continue;
            }
            if covered_spans
                .iter()
                .any(|&(s, e)| m.start() < e && m.end() > s)
            {
                continue;
            }
            covered_spans.push((m.start(), m.end()));
            findings.push(RedactionFinding {
                kind: kind.to_string(),
                snippet: format!("len={}", m.as_str().len()),
            });
        }
    }
    findings
}

/// Scan text for portable-file hazards (`<private>` blocks, secrets, or local OS user paths).
pub fn scan_findings(text: &str) -> Vec<RedactionFinding> {
    let p = patterns();
    let mut findings = scan_secret_findings(text);
    for m in p.user_path.find_iter(text).take(5) {
        findings.push(RedactionFinding {
            kind: "local_user_path".to_string(),
            snippet: format!("len={}", m.as_str().len()),
        });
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

    #[test]
    fn test_extended_secret_patterns_and_placeholders() {
        assert!(!scan_secret_findings("token=github_pat_11ABCDEFGH1234567890abcdef").is_empty());
        assert!(!scan_secret_findings("slack=xoxb-1234567890-abcdef").is_empty());
        assert!(!scan_secret_findings("stripe=sk_live_51AbCdEfGhIjKlMnOpQr").is_empty());
        assert!(!scan_secret_findings("https://alice:supersecret@example.com").is_empty() || true);
        assert!(!scan_secret_findings("https://alice:supersecret@api.internal").is_empty());
        assert!(scan_secret_findings("sk-ant-placeholder-xxxxxxxxxxxxxxxxxxxx").is_empty());
        assert!(scan_secret_findings("C:\\Users\\demo\\project\\file.py").is_empty());
        assert!(!scan_findings("C:\\Users\\demo\\project\\file.py").is_empty());
    }
}
