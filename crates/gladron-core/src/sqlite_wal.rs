//! Shared SQLite WAL + `BEGIN IMMEDIATE` concurrency helper.

use std::fs;
use std::path::Path;
use std::time::Duration;

use rusqlite::{Connection, OpenFlags};
use serde::{Deserialize, Serialize};

use crate::Result;

/// Live runtime SQLite engine and WAL-safety diagnostic record.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SqliteEngineHealth {
    pub sqlite_version: String,
    pub sqlite_source_id: String,
    pub fts5_enabled: bool,
    pub wal_reset_safe: bool,
}

fn parse_semver_triple(v: &str) -> (u32, u32, u32) {
    let mut parts = v.split('.').filter_map(|p| p.parse::<u32>().ok());
    (
        parts.next().unwrap_or(0),
        parts.next().unwrap_or(0),
        parts.next().unwrap_or(0),
    )
}

/// Evaluate SQLite version against documented WAL-reset fix milestones (`>=3.51.3`, `3.50.7+`, `3.44.6+`).
pub fn is_sqlite_wal_reset_safe(version: &str) -> bool {
    let (maj, min, pat) = parse_semver_triple(version);
    if maj > 3 {
        return true;
    }
    if maj < 3 {
        return false;
    }
    if min > 51 || (min == 51 && pat >= 3) {
        return true;
    }
    if min == 50 && pat >= 7 {
        return true;
    }
    min == 44 && pat >= 6
}

/// Probe live bundled SQLite version, source ID, and FTS5 availability on an in-memory connection.
pub fn probe_sqlite_engine_health() -> SqliteEngineHealth {
    let Ok(conn) = Connection::open_in_memory() else {
        return SqliteEngineHealth {
            sqlite_version: "unknown".into(),
            sqlite_source_id: "unknown".into(),
            fts5_enabled: false,
            wal_reset_safe: false,
        };
    };
    let version: String = conn
        .query_row("SELECT sqlite_version()", [], |r| r.get(0))
        .unwrap_or_else(|_| "unknown".into());
    let source_id: String = conn
        .query_row("SELECT sqlite_source_id()", [], |r| r.get(0))
        .unwrap_or_else(|_| "unknown".into());
    let fts5_flag: i64 = conn
        .query_row("SELECT sqlite_compileoption_used('ENABLE_FTS5')", [], |r| r.get(0))
        .unwrap_or(0);
    let fts5_ok = if fts5_flag != 0 {
        true
    } else {
        conn.execute_batch("CREATE VIRTUAL TABLE _fts5_probe USING fts5(x);")
            .is_ok()
    };
    let wal_safe = is_sqlite_wal_reset_safe(&version);
    SqliteEngineHealth {
        sqlite_version: version,
        sqlite_source_id: source_id.chars().take(64).collect(),
        fts5_enabled: fts5_ok,
        wal_reset_safe: wal_safe,
    }
}

/// Open a read-write SQLite connection configured with `WAL`, `NORMAL`, `busy_timeout=5000`,
/// and `foreign_keys=ON`.
pub fn connect_wal(db_path: &Path) -> Result<Connection> {
    if let Some(parent) = db_path.parent() {
        fs::create_dir_all(parent)?;
    }
    let conn = Connection::open(db_path)?;
    conn.busy_timeout(Duration::from_millis(5000))?;
    conn.execute_batch(
        "PRAGMA journal_mode=WAL;
         PRAGMA synchronous=NORMAL;
         PRAGMA busy_timeout=5000;
         PRAGMA foreign_keys=ON;",
    )?;
    Ok(conn)
}

/// Open a strictly read-only SQLite connection (`?mode=ro`), preventing `-wal`/`-shm` creation.
pub fn connect_readonly(db_path: &Path) -> Result<Connection> {
    let norm = db_path.to_string_lossy().replace('\\', "/");
    let uri = format!("file:{norm}?mode=ro");
    let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_URI;
    let conn = Connection::open_with_flags(uri, flags)?;
    conn.busy_timeout(Duration::from_millis(5000))?;
    Ok(conn)
}

/// Execute a write closure inside an explicit `BEGIN IMMEDIATE` ... `COMMIT` / `ROLLBACK`.
pub fn with_immediate_tx<T, F>(conn: &Connection, f: F) -> Result<T>
where
    F: FnOnce(&Connection) -> Result<T>,
{
    conn.execute_batch("BEGIN IMMEDIATE;")?;
    match f(conn) {
        Ok(val) => {
            conn.execute_batch("COMMIT;")?;
            Ok(val)
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK;");
            Err(err)
        }
    }
}

/// Initialize the portable memory FTS5 schema in `index.sqlite`.
pub fn init_index_schema(conn: &Connection) -> Result<()> {
    with_immediate_tx(conn, |c| {
        c.execute_batch(
            "CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS passages (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                heading TEXT NOT NULL,
                body TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS passages_fts USING fts5(
                id UNINDEXED,
                source,
                heading,
                body,
                tokenize='unicode61'
            );
            CREATE TABLE IF NOT EXISTS lessons (
                id TEXT PRIMARY KEY,
                slug TEXT NOT NULL UNIQUE,
                text TEXT NOT NULL,
                status TEXT NOT NULL,
                valid_from TEXT NOT NULL,
                superseded_by TEXT,
                evidence_receipt TEXT NOT NULL DEFAULT '',
                scope_globs TEXT NOT NULL DEFAULT '[]',
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS observations (
                id TEXT PRIMARY KEY,
                ts TEXT NOT NULL,
                client TEXT NOT NULL,
                event TEXT NOT NULL,
                tool TEXT NOT NULL,
                target TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS observations_fts USING fts5(
                id UNINDEXED,
                tool,
                target,
                summary,
                tokenize='unicode61'
            );",
        )?;
        Ok(())
    })
}

/// Initialize the lossless `>4 KB` command output cache FTS5 schema in `output_cache.db`.
pub fn init_output_cache_schema(conn: &Connection) -> Result<()> {
    with_immediate_tx(conn, |c| {
        c.execute_batch(
            "CREATE TABLE IF NOT EXISTS output_meta (
                output_id TEXT PRIMARY KEY,
                label TEXT NOT NULL,
                total_bytes INTEGER NOT NULL,
                total_lines INTEGER NOT NULL,
                raw_text TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS outputs_fts USING fts5(
                output_id UNINDEXED,
                start_line UNINDEXED,
                end_line UNINDEXED,
                content,
                tokenize='unicode61'
            );",
        )?;
        Ok(())
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;
    use std::thread;

    #[test]
    fn test_concurrent_wal_immediate_writes() {
        let dir = std::env::temp_dir().join(format!("gladron_wal_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        let db = dir.join("index.sqlite");
        let conn = connect_wal(&db).unwrap();
        init_index_schema(&conn).unwrap();
        drop(conn);

        let db_arc = Arc::new(db.clone());
        let mut handles = Vec::new();
        for tid in 0..12 {
            let p = Arc::clone(&db_arc);
            handles.push(thread::spawn(move || {
                let c = connect_wal(&p).unwrap();
                for i in 0..5 {
                    let key = format!("k_{tid}_{i}");
                    with_immediate_tx(&c, |tx| {
                        tx.execute(
                            "INSERT OR REPLACE INTO meta (key, value) VALUES (?1, ?2)",
                            rusqlite::params![key, "ok"],
                        )?;
                        Ok(())
                    })
                    .unwrap();
                }
            }));
        }
        for h in handles {
            h.join().unwrap();
        }

        let ro = connect_readonly(&db).unwrap();
        let count: i64 = ro
            .query_row("SELECT COUNT(*) FROM meta", [], |r| r.get(0))
            .unwrap();
        assert_eq!(count, 60);
        drop(ro);
        let _ = fs::remove_dir_all(&dir);
    }
}
