//! Gladron v2 core library: Windows-safe paths, atomic filesystem + NTFS junctions,
//! local git exclude management, secret/PII redaction, SQLite WAL helpers, and
//! portable `.devbrain/` memory primitives.

pub mod exclude;
pub mod fs_safe;
pub mod memory;
pub mod paths;
pub mod redact;
pub mod sqlite_wal;

use thiserror::Error;

/// Unified error type returned by `gladron-core` primitives.
#[derive(Debug, Error)]
pub enum GladronError {
    #[error("I/O error: {0}")]
    Io(#[from] std::io::Error),

    #[error("JSON error: {0}")]
    Json(#[from] serde_json::Error),

    #[error("SQLite error: {0}")]
    Sqlite(#[from] rusqlite::Error),

    #[error("Path escape rejected: {0}")]
    PathEscape(String),

    #[error("Validation error: {0}")]
    Validation(String),

    #[error("Command failed: {0}")]
    Command(String),
}

pub type Result<T> = std::result::Result<T, GladronError>;
