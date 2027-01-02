//! `seraph-daemon` CLI entrypoint: static edge daemon (`run`, `check`, `mcp-bridge`).

use std::collections::BTreeSet;
use std::net::IpAddr;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant};

use chrono::{DateTime, Utc};
use clap::{Parser, Subcommand};
use seraph_daemon::bridge::run_mcp_bridge;
use seraph_daemon::client::{EdgeBackendClient, UploadOutcome, is_valid_rpc_request_id};
use seraph_daemon::desktop_accessibility::{
    DesktopAccessibilityDriver, DesktopDriverPolicy, dispatch_desktop_rpc,
    native_desktop_driver_diagnostic,
};
use seraph_daemon::edge_rpc::{
    EdgeRpcConfig, handle_edge_mcp_call_tool, handle_edge_probe_capabilities, probe_bridge_health,
};
use seraph_daemon::platform::{NativePlatformAdapter, PlatformAdapter};
use seraph_protocol::edge::{
    DesktopRpcRequest, DesktopRpcResponse, ObserverContextPayload, PairedEdgeCredentials,
    build_edge_capability_announcements,
};
use seraph_protocol::plugins::enabled_edge_mcp_server_names;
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
        #[arg(long, env = "SERAPH_PLUGINS_CONFIG")]
        plugins_config: Option<PathBuf>,
        #[arg(long, env = "SERAPH_EDGE_BRIDGE_URL", default_value = "http://127.0.0.1:7223")]
        bridge_url: String,
        #[arg(long, env = "SERAPH_EDGE_BRIDGE_TOKEN_FILE")]
        bridge_token_file: Option<PathBuf>,
        #[arg(long, env = "SERAPH_DESKTOP_CONTROL_OPT_IN", default_value_t = false)]
        desktop_control_opt_in: bool,
        #[arg(
            long = "desktop-allow-app",
            env = "SERAPH_DESKTOP_ALLOW_APPS",
            value_delimiter = ','
        )]
        desktop_allow_app: Vec<String>,
    },
    /// Verify origin validity, paired-edge credentials, and backend connectivity.
    Check {
        #[arg(long, env = "SERAPH_BACKEND_URL", default_value = "http://127.0.0.1:7220")]
        url: String,
        #[arg(long, env = "SERAPH_EDGE_CREDENTIAL_FILE")]
        edge_credential_file: Option<PathBuf>,
    },
    /// Inspect platform desktop accessibility driver availability without performing OS input.
    DesktopCheck {
        #[arg(long, default_value_t = false)]
        opt_in: bool,
    },
    /// Execute one typed `DesktopRpcRequest` JSON frame from stdin against the native OS driver.
    DesktopRpc {
        #[arg(long, default_value_t = false)]
        opt_in: bool,
        #[arg(long = "allow-app")]
        allow_app: Vec<String>,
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

fn build_native_desktop_driver(
    policy: DesktopDriverPolicy,
) -> Result<Box<dyn DesktopAccessibilityDriver>, Box<dyn std::error::Error>> {
    #[cfg(target_os = "macos")]
    {
        Ok(Box::new(
            seraph_daemon::ax_macos::MacOsAccessibilityDriver::new(policy),
        ))
    }
    #[cfg(target_os = "linux")]
    {
        Ok(Box::new(
            seraph_daemon::atspi_linux::LinuxAtSpiDriver::new(policy),
        ))
    }
    #[cfg(not(any(target_os = "macos", target_os = "linux")))]
    {
        let _ = policy;
        Err("desktop accessibility driver unsupported on this platform".into())
    }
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
            plugins_config,
            bridge_url,
            bridge_token_file,
            desktop_control_opt_in,
            desktop_allow_app,
        } => {
            let creds = PairedEdgeCredentials::load_from_env(edge_credential_file.as_deref())?;
            let mut client = EdgeBackendClient::new(&url, default_worker_id(), creds)?;
            let platform = NativePlatformAdapter;
            let (shutdown_tx, shutdown_rx) = tokio::sync::watch::channel(false);
            let bridge_token = std::env::var("SERAPH_EDGE_BRIDGE_TOKEN")
                .ok()
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .or_else(|| {
                    bridge_token_file.as_deref().and_then(|p| {
                        std::fs::read_to_string(p)
                            .ok()
                            .map(|s| s.trim().to_string())
                            .filter(|s| !s.is_empty())
                    })
                });
            let edge_rpc_cfg = EdgeRpcConfig {
                plugins_config: plugins_config.clone(),
                bridge_url: bridge_url.clone(),
                bridge_token,
                desktop_control_opt_in,
            };
            let rpc_task = if client.is_paired() {
                let driver: Option<Arc<dyn DesktopAccessibilityDriver>> = if desktop_control_opt_in
                {
                    let policy = DesktopDriverPolicy::new(true, desktop_allow_app);
                    match build_native_desktop_driver(policy) {
                        Ok(drv) => Some(Arc::from(drv)),
                        Err(err) => {
                            warn!("desktop accessibility driver unavailable (fail-closed): {err}");
                            None
                        }
                    }
                } else {
                    None
                };
                let rpc_client = client.clone_for_rpc_poll();
                Some(tokio::spawn(desktop_rpc_poll_loop(
                    rpc_client,
                    driver,
                    edge_rpc_cfg,
                    shutdown_rx,
                )))
            } else {
                None
            };
            run_loop(
                &mut client,
                &platform,
                poll_interval,
                ocr,
                capture_interval,
                idle_timeout,
                plugins_config.as_deref(),
                &bridge_url,
                desktop_control_opt_in,
            )
            .await;
            let _ = shutdown_tx.send(true);
            if let Some(handle) = rpc_task {
                let _ = handle.await;
            }
        }
        Commands::DesktopCheck { opt_in } => {
            let diagnostic = native_desktop_driver_diagnostic(opt_in);
            println!("{}", serde_json::to_string_pretty(&diagnostic)?);
            if opt_in && !diagnostic.available {
                return Err(format!(
                    "desktop accessibility driver unavailable: {}",
                    diagnostic.reason.as_deref().unwrap_or("unknown")
                )
                .into());
            }
        }
        Commands::DesktopRpc { opt_in, allow_app } => {
            const MAX_RPC_STDIN_BYTES: usize = 64 * 1024;
            let mut raw = Vec::new();
            std::io::Read::read_to_end(
                &mut std::io::Read::take(std::io::stdin(), (MAX_RPC_STDIN_BYTES + 1) as u64),
                &mut raw,
            )?;
            if raw.len() > MAX_RPC_STDIN_BYTES {
                return Err(format!(
                    "desktop-rpc stdin payload exceeds {MAX_RPC_STDIN_BYTES} bytes"
                )
                .into());
            }
            let input = String::from_utf8(raw)?;
            let req: DesktopRpcRequest = serde_json::from_str(input.trim())?;
            let policy = DesktopDriverPolicy::new(opt_in, allow_app);
            let driver: Box<dyn DesktopAccessibilityDriver> = build_native_desktop_driver(policy)?;
            let resp = dispatch_desktop_rpc(driver.as_ref(), req);
            println!("{}", serde_json::to_string(&resp)?);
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
    plugins_config: Option<&std::path::Path>,
    bridge_url: &str,
    desktop_control_opt_in: bool,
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
            let edge_servers = plugins_config
                .map(enabled_edge_mcp_server_names)
                .unwrap_or_default();
            // Bounded loopback-only `/health` probe (no redirects, no proxy, zero secrets).
            let bridge_running = probe_bridge_health(bridge_url).await;
            let announcements = build_edge_capability_announcements(
                &edge_servers,
                bridge_running,
                desktop_control_opt_in,
            );
            if let Err(e) = client
                .post_heartbeat_with_capabilities(
                    &edge_servers,
                    &announcements,
                    Some(desktop_control_opt_in),
                )
                .await
            {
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

async fn desktop_rpc_poll_loop(
    client: EdgeBackendClient,
    driver: Option<Arc<dyn DesktopAccessibilityDriver>>,
    edge_rpc_cfg: EdgeRpcConfig,
    mut shutdown: tokio::sync::watch::Receiver<bool>,
) {
    info!("node RPC relay poll loop started -> origin={}", client.origin());
    loop {
        if *shutdown.borrow() {
            break;
        }
        let poll_result = tokio::select! {
            _ = shutdown.changed() => break,
            res = client.poll_desktop_rpc(5) => res,
        };
        match poll_result {
            Ok(Some(envelope)) => {
                let request_id = envelope.request_id.clone();
                if !is_valid_rpc_request_id(&request_id) {
                    warn!("dropping node RPC frame with invalid request_id");
                    continue;
                }
                let expired = DateTime::parse_from_rfc3339(&envelope.expires_at)
                    .map(|dt| dt.with_timezone(&Utc) <= Utc::now())
                    .unwrap_or(true);
                let rpc_response = if expired {
                    DesktopRpcResponse::Error {
                        code: "invalid_command".to_string(),
                        message: "node rpc request expired before dispatch".to_string(),
                    }
                } else if envelope.method == "edge.probe_capabilities" {
                    handle_edge_probe_capabilities(&edge_rpc_cfg).await
                } else if envelope.method == "edge.mcp_call_tool" {
                    handle_edge_mcp_call_tool(&edge_rpc_cfg, &envelope.params).await
                } else if envelope.method.starts_with("desktop.") {
                    match driver.as_ref() {
                        None => DesktopRpcResponse::Error {
                            code: "desktop_control_disabled".to_string(),
                            message: "desktop control opt-in is not enabled on this daemon"
                                .to_string(),
                        },
                        Some(drv_arc) => match envelope.into_rpc_request() {
                            Ok(req) => {
                                let drv = Arc::clone(drv_arc);
                                match tokio::task::spawn_blocking(move || {
                                    dispatch_desktop_rpc(drv.as_ref(), req)
                                })
                                .await
                                {
                                    Ok(resp) => resp,
                                    Err(err) => DesktopRpcResponse::Error {
                                        code: "driver_failure".to_string(),
                                        message: format!("desktop rpc worker panicked: {err}"),
                                    },
                                }
                            }
                            Err(message) => DesktopRpcResponse::Error {
                                code: "invalid_command".to_string(),
                                message,
                            },
                        },
                    }
                } else {
                    DesktopRpcResponse::Error {
                        code: "invalid_command".to_string(),
                        message: "unsupported node rpc method".to_string(),
                    }
                };
                if let Err(err) = client
                    .post_desktop_rpc_result(&request_id, &rpc_response)
                    .await
                {
                    warn!("failed posting node RPC result for {request_id}: {err}");
                }
            }
            Ok(None) => {}
            Err(err) => {
                warn!("node RPC poll failed: {err}");
                tokio::select! {
                    _ = shutdown.changed() => break,
                    _ = tokio::time::sleep(Duration::from_secs(2)) => {}
                }
            }
        }
    }
    info!("node RPC relay poll loop stopped");
}
