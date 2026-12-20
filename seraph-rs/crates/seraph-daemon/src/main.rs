//! `seraph-daemon` CLI entrypoint: static edge daemon (`run`, `check`, `mcp-bridge`).

use std::collections::BTreeSet;
use std::net::IpAddr;
use std::path::PathBuf;
use std::time::{Duration, Instant};

use clap::{Parser, Subcommand};
use seraph_daemon::bridge::run_mcp_bridge;
use seraph_daemon::client::{EdgeBackendClient, UploadOutcome};
use seraph_daemon::platform::{NativePlatformAdapter, PlatformAdapter};
use seraph_protocol::edge::{ObserverContextPayload, PairedEdgeCredentials};
use tracing::{info, warn};

#[derive(Debug, Parser)]
#[command(name = "seraph-daemon", about = "Seraph native edge daemon (macOS + Linux)")]
struct Cli {
    #[command(subcommand)]
    command: Commands,
}

#[derive(Debug, Subcommand)]
enum Commands {
    /// Run the desktop observer, capture uploader, and notification delivery loop.
    Run {
        #[arg(long, env = "SERAPH_BACKEND_URL", default_value = "http://127.0.0.1:7220")]
        url: String,
        #[arg(long, default_value_t = 5)]
        poll_interval: u64,
        #[arg(long)]
        ocr: bool,
        #[arg(long, default_value_t = 60)]
        capture_interval: u64,
        #[arg(long, default_value_t = 300)]
        idle_timeout: u64,
        #[arg(long, env = "SERAPH_EDGE_CREDENTIAL_FILE")]
        edge_credential_file: Option<PathBuf>,
    },
    /// Verify origin validity, paired-edge credentials, and backend connectivity.
    Check {
        #[arg(long, env = "SERAPH_BACKEND_URL", default_value = "http://127.0.0.1:7220")]
        url: String,
        #[arg(long, env = "SERAPH_EDGE_CREDENTIAL_FILE")]
        edge_credential_file: Option<PathBuf>,
    },
    /// Expose local `location: edge` stdio MCP servers over authenticated HTTP.
    McpBridge {
        #[arg(long, env = "SERAPH_PLUGINS_CONFIG")]
        config: PathBuf,
        #[arg(long, default_value = "127.0.0.1")]
        host: IpAddr,
        #[arg(long, env = "SERAPH_EDGE_BRIDGE_PORT", default_value_t = 7223)]
        port: u16,
        #[arg(long, env = "SERAPH_MCP_VAULT_FILE")]
        vault_file: Option<PathBuf>,
        #[arg(long, env = "SERAPH_EDGE_BRIDGE_TOKEN_FILE")]
        token_file: Option<PathBuf>,
    },
}

fn default_worker_id() -> String {
    let host = std::env::var("HOSTNAME")
        .or_else(|_| std::env::var("HOST"))
        .unwrap_or_else(|_| "edge".to_string());
    format!("native-daemon:{host}")
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    tracing_subscriber::fmt()
        .with_env_filter(tracing_subscriber::EnvFilter::from_default_env())
        .init();

    let cli = Cli::parse();
    match cli.command {
        Commands::Check {
            url,
            edge_credential_file,
        } => {
            let creds = PairedEdgeCredentials::load_from_env(edge_credential_file.as_deref())?;
            let client = EdgeBackendClient::new(&url, default_worker_id(), creds)?;
            let summary = client.check().await?;
            println!("{}", serde_json::to_string_pretty(&summary)?);
            if !summary.health_ok {
                return Err("backend health check failed".into());
            }
        }
        Commands::Run {
            url,
            poll_interval,
            ocr,
            capture_interval,
            idle_timeout,
            edge_credential_file,
        } => {
            let creds = PairedEdgeCredentials::load_from_env(edge_credential_file.as_deref())?;
            let mut client = EdgeBackendClient::new(&url, default_worker_id(), creds)?;
            let platform = NativePlatformAdapter;
            run_loop(&mut client, &platform, poll_interval, ocr, capture_interval, idle_timeout).await;
        }
        Commands::McpBridge {
            config,
            host,
            port,
            vault_file,
            token_file,
        } => {
            let token = std::env::var("SERAPH_EDGE_BRIDGE_TOKEN")
                .ok()
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty());
            let token = if let Some(t) = token {
                t
            } else if let Some(path) = token_file {
                let raw = std::fs::read_to_string(path)?.trim().to_string();
                if raw.is_empty() {
                    return Err("SERAPH_EDGE_BRIDGE_TOKEN or --token-file (non-empty) required".into());
                }
                raw
            } else {
                return Err("SERAPH_EDGE_BRIDGE_TOKEN or --token-file required".into());
            };
            run_mcp_bridge(host, port, config, vault_file, token).await?;
        }
    }
    Ok(())
}

async fn run_loop(
    client: &mut EdgeBackendClient,
    platform: &dyn PlatformAdapter,
    poll_interval: u64,
    ocr: bool,
    capture_interval: u64,
    idle_timeout: u64,
) {
    let mut last_window = String::new();
    let mut last_capture: Option<Instant> = None;
    let mut last_settings_refresh: Option<Instant> = None;
    let mut last_heartbeat: Option<Instant> = None;
    let mut extra_blocklist = BTreeSet::new();
    let mut server_screen_enabled = false;

    info!(
        "seraph-daemon started -> origin={} paired={} poll={}s",
        client.origin(),
        client.is_paired(),
        poll_interval
    );

    let tick = Duration::from_secs(poll_interval.max(1));
    loop {
        tokio::select! {
            _ = tokio::signal::ctrl_c() => {
                info!("seraph-daemon shutting down");
                break;
            }
            _ = tokio::time::sleep(tick) => {}
        }

        let settings_due = last_settings_refresh
            .map(|t| t.elapsed() >= Duration::from_secs(30))
            .unwrap_or(true);
        if settings_due && client.is_paired() {
            match client.fetch_screen_analysis_settings().await {
                Ok(settings) => {
                    server_screen_enabled = ocr && settings.enabled;
                    extra_blocklist = settings
                        .blocked_apps
                        .into_iter()
                        .map(|s| s.trim().to_ascii_lowercase())
                        .filter(|s| !s.is_empty())
                        .collect();
                    last_settings_refresh = Some(Instant::now());
                }
                Err(e) => {
                    server_screen_enabled = false;
                    warn!("screen-analysis settings refresh failed (fail-closed): {e}");
                    last_settings_refresh = Some(Instant::now());
                }
            }
        }

        let heartbeat_due = last_heartbeat
            .map(|t| t.elapsed() >= Duration::from_secs(60))
            .unwrap_or(true);
        if heartbeat_due && client.is_paired() {
            if let Err(e) = client.post_heartbeat(&[]).await {
                warn!("edge heartbeat failed: {e}");
            }
            last_heartbeat = Some(Instant::now());
        }

        let win = platform.active_window();
        let formatted = win.formatted();
        let idle = platform.idle_seconds();
        let user_present = idle < idle_timeout;
        let switched = formatted != last_window;

        if switched {
            last_window = formatted.clone();
            let payload = ObserverContextPayload {
                active_window: formatted.clone(),
                user_present,
                switch_timestamp: None,
            };
            if let Err(e) = client.post_context(&payload).await {
                warn!("context post failed: {e}");
            }
        }

        let capture_due = last_capture
            .map(|t| t.elapsed() >= Duration::from_secs(capture_interval.max(10)))
            .unwrap_or(true);
        if client.is_paired() && server_screen_enabled && (switched || capture_due) {
            if seraph_protocol::edge::is_sensitive_app_blocked(&win.app_name, &extra_blocklist)
                || seraph_protocol::edge::is_sensitive_app_blocked(&win.window_title, &extra_blocklist)
            {
                last_capture = Some(Instant::now());
            } else if let Ok(tmp_file) = tempfile::Builder::new()
                .prefix("seraph-cap-")
                .suffix(".png")
                .tempfile()
            {
                if let Ok(bytes) = platform.capture_png(tmp_file.path()) {
                    let outcome = client
                        .upload_capture(&bytes, &win.app_name, &win.window_title, &extra_blocklist)
                        .await;
                    if matches!(outcome, UploadOutcome::Uploaded | UploadOutcome::BlockedSensitiveApp) {
                        last_capture = Some(Instant::now());
                    }
                }
            }
        }

        if client.is_paired() {
            if let Ok(Some(item)) = client.poll_next_notification().await {
                if matches!(
                    client
                        .post_notification_receipt(&item.id, "display-attempted", item.fencing_token, None)
                        .await,
                    Ok(true)
                ) {
                    match platform.show_notification(&item.title, &item.body) {
                        Ok(()) => {
                            let _ = client
                                .post_notification_receipt(&item.id, "ack", item.fencing_token, None)
                                .await;
                        }
                        Err(err) => {
                            let _ = client
                                .post_notification_receipt(&item.id, "fail", item.fencing_token, Some(err))
                                .await;
                        }
                    }
                }
            }
        }
    }
}
