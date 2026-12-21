//! Binary entrypoint for `seraph-mcp-host`.

use std::net::{IpAddr, SocketAddr};
use std::path::PathBuf;
use std::sync::Arc;

use clap::Parser;
use seraph_mcp_host::{AppState, FileAndEnvVaultResolver, McpPool, build_router};
use tracing::info;

#[derive(Debug, Parser)]
#[command(name = "seraph-mcp-host", about = "Seraph native Rust MCP host (stdio + streamable-http)")]
struct Cli {
    #[arg(long, env = "SERAPH_MCP_HOST_HOST", default_value = "127.0.0.1")]
    host: IpAddr,
    #[arg(long, env = "SERAPH_MCP_HOST_PORT", default_value_t = 7222)]
    port: u16,
    #[arg(long, env = "SERAPH_PLUGINS_CONFIG")]
    config: Option<PathBuf>,
    #[arg(long, env = "SERAPH_MCP_VAULT_FILE")]
    vault_file: Option<PathBuf>,
    #[arg(long, env = "SERAPH_MCP_HOST_TOKEN_FILE")]
    token_file: Option<PathBuf>,
}

fn load_bearer_token(token_file: Option<PathBuf>) -> Result<String, Box<dyn std::error::Error>> {
    if let Ok(raw) = std::env::var("SERAPH_MCP_HOST_TOKEN") {
        let trimmed = raw.trim().to_string();
        if !trimmed.is_empty() {
            return Ok(trimmed);
        }
    }
    if let Some(path) = token_file {
        let raw = std::fs::read_to_string(&path)?;
        let trimmed = raw.trim().to_string();
        if !trimmed.is_empty() {
            return Ok(trimmed);
        }
    }
    Err("SERAPH_MCP_HOST_TOKEN or --token-file (non-empty) is required".into())
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    tracing_subscriber::fmt()
        .with_env_filter(tracing_subscriber::EnvFilter::from_default_env())
        .init();

    let cli = Cli::parse();
    if !cli.host.is_loopback() {
        return Err(format!(
            "refusing to bind seraph-mcp-host to non-loopback address {}",
            cli.host
        )
        .into());
    }
    let token = load_bearer_token(cli.token_file)?;

    let vault = Arc::new(FileAndEnvVaultResolver::new(cli.vault_file));
    let pool = Arc::new(McpPool::new(vault));

    if let Some(cfg_path) = cli.config {
        pool.set_config_path(cfg_path.clone()).await;
        if cfg_path.exists() {
            let statuses = pool.load_yaml_file(cfg_path.clone()).await?;
            info!(
                "Loaded {} MCP server(s) from {}",
                statuses.len(),
                cfg_path.display()
            );
        } else {
            info!(
                "Config {} does not exist yet; starting with 0 MCP servers",
                cfg_path.display()
            );
        }
    }

    let addr = SocketAddr::new(cli.host, cli.port);
    let listener = tokio::net::TcpListener::bind(addr).await?;
    info!("seraph-mcp-host listening on http://{addr}");

    let bearer_token = Arc::new(token);
    let app = build_router(AppState {
        pool,
        bearer_token,
    });

    axum::serve(listener, app)
        .with_graceful_shutdown(async {
            let _ = tokio::signal::ctrl_c().await;
        })
        .await?;

    Ok(())
}
