//! Gladron v2 static Windows edge binary (`gladron-edge.exe`).
//! All diagnostics go strictly to `stderr` or JSONL log files — never pollute `stdout`.

mod doctor;
mod filter;
mod hook;
mod install;
mod mcp;

use std::path::PathBuf;
use std::process::ExitCode;

use clap::{Parser, Subcommand};
use gladron_core::exclude::update_local_exclude;
use gladron_core::fs_safe::create_ntfs_junction;
use gladron_core::paths::{default_edge_install_dir, resolve_repo_root, to_forward_slashes};

#[derive(Parser)]
#[command(name = "gladron-edge", version, about = "Gladron v2 Rust edge runtime")]
struct Cli {
    #[command(subcommand)]
    command: Commands,
}

#[derive(Subcommand)]
enum Commands {
    /// Handle an IDE lifecycle hook event with strict fail-closed intent parsing.
    Hook {
        #[arg(long)]
        client: String,
        #[arg(long)]
        event: String,
        #[arg(long)]
        repo_root: Option<PathBuf>,
    },
    /// Lossless >4 KB SQLite FTS5 command output filter (reads stdin).
    Filter {
        #[arg(long, default_value = "cmd")]
        cmd: String,
        #[arg(long)]
        repo_root: Option<PathBuf>,
    },
    /// Run dual-era MCP (2026-07-28 + 2025-11-25) stdio server with SEP-2640 skills.
    Mcp {
        #[arg(long)]
        repo_root: PathBuf,
        #[arg(long, default_value_t = false)]
        disable_code_search: bool,
    },
    /// Fast (<500 ms) deterministic repository health check JSON.
    Doctor {
        #[arg(long)]
        repo_root: PathBuf,
        #[arg(long, default_value_t = false)]
        fast: bool,
    },
    /// Atomically install self to a space-free machine-local directory.
    Install {
        #[arg(long)]
        dest: Option<PathBuf>,
    },
    /// Atomically update managed GLADRON-LOCAL block in `<git-common-dir>/info/exclude`.
    Exclude {
        #[arg(long)]
        repo_root: PathBuf,
        #[arg(long)]
        paths_json: String,
    },
    /// Create an admin-free Windows NTFS Directory Junction (`FSCTL_SET_REPARSE_POINT`).
    Junction {
        #[arg(long)]
        link: PathBuf,
        #[arg(long)]
        target: PathBuf,
        #[arg(long)]
        repo_root: Option<PathBuf>,
    },
}

fn main() -> ExitCode {
    let cli = Cli::parse();
    match cli.command {
        Commands::Hook {
            client,
            event,
            repo_root,
        } => {
            let root = repo_root
                .unwrap_or_else(|| std::env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));
            let code = hook::run_hook(&client, &event, &root);
            ExitCode::from(code)
        }
        Commands::Filter { cmd, repo_root } => {
            let root = repo_root
                .unwrap_or_else(|| std::env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));
            match filter::run_filter(&cmd, &root) {
                Ok(()) => ExitCode::SUCCESS,
                Err(err) => {
                    eprintln!("gladron-edge filter error: {err}");
                    ExitCode::FAILURE
                }
            }
        }
        Commands::Mcp {
            repo_root,
            disable_code_search,
        } => match mcp::run_mcp_stdio(&repo_root, disable_code_search) {
            Ok(()) => ExitCode::SUCCESS,
            Err(err) => {
                eprintln!("gladron-edge mcp error: {err}");
                ExitCode::FAILURE
            }
        },
        Commands::Doctor { repo_root, fast: _ } => {
            let payload = doctor::run_doctor_fast(&repo_root);
            println!("{payload}");
            ExitCode::SUCCESS
        }
        Commands::Install { dest } => {
            let dir = dest.unwrap_or_else(default_edge_install_dir);
            match install::run_install(&dir) {
                Ok(json) => {
                    println!("{json}");
                    ExitCode::SUCCESS
                }
                Err(err) => {
                    eprintln!("gladron-edge install error: {err}");
                    ExitCode::FAILURE
                }
            }
        }
        Commands::Exclude {
            repo_root,
            paths_json,
        } => {
            let resolved = resolve_repo_root(&repo_root);
            let entries: Vec<String> = match serde_json::from_str(&paths_json) {
                Ok(v) => v,
                Err(err) => {
                    eprintln!("gladron-edge exclude invalid paths_json: {err}");
                    return ExitCode::FAILURE;
                }
            };
            match update_local_exclude(&resolved, &entries) {
                Ok((exclude_file, verified)) => {
                    let out = serde_json::json!({
                        "ok": true,
                        "exclude_file": exclude_file,
                        "verified": verified,
                    });
                    println!("{out}");
                    ExitCode::SUCCESS
                }
                Err(err) => {
                    eprintln!("gladron-edge exclude error: {err}");
                    ExitCode::FAILURE
                }
            }
        }
        Commands::Junction {
            link,
            target,
            repo_root,
        } => match create_ntfs_junction(repo_root.as_deref(), &link, &target) {
            Ok(()) => {
                let out = serde_json::json!({
                    "ok": true,
                    "link": to_forward_slashes(&link),
                    "target": to_forward_slashes(&target),
                });
                println!("{out}");
                ExitCode::SUCCESS
            }
            Err(err) => {
                eprintln!("gladron-edge junction error: {err}");
                ExitCode::FAILURE
            }
        },
    }
}
