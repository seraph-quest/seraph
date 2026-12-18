//! Edge `stdio` MCP bridge exposing `location: edge` servers from `seraph.plugins.yaml` over authenticated HTTP.

use std::net::{IpAddr, SocketAddr};
use std::path::PathBuf;
use std::sync::Arc;

use seraph_mcp_host::{AppState, FileAndEnvVaultResolver, McpPool, build_router};
use seraph_protocol::plugins::SeraphPluginsConfig;
use tracing::info;

pub async fn run_mcp_bridge(
    host: IpAddr,
    port: u16,
    config_path: PathBuf,
    vault_file: Option<PathBuf>,
    bearer_token: String,
) -> Result<(), Box<dyn std::error::Error>> {
    if !host.is_loopback() {
        return Err(format!("refusing to bind mcp-bridge to non-loopback address {host}").into());
    }
    if bearer_token.trim().is_empty() {
        return Err("non-empty bearer token is required for mcp-bridge".into());
    }

    let raw = std::fs::read_to_string(&config_path)?;
    let _ = SeraphPluginsConfig::from_yaml_str(&raw)?;

    let vault = Arc::new(FileAndEnvVaultResolver::new(vault_file));
    let pool = Arc::new(McpPool::new_edge_bridge(vault));
    let statuses = pool.load_yaml_file(config_path).await?;
    info!("seraph-daemon mcp-bridge initialized {} edge server(s)", statuses.len());

    let addr = SocketAddr::new(host, port);
    let listener = tokio::net::TcpListener::bind(addr).await?;
    info!("seraph-daemon mcp-bridge listening on http://{addr}");

    let app = build_router(AppState {
        pool,
        bearer_token: Arc::new(bearer_token),
    });

    axum::serve(listener, app)
        .with_graceful_shutdown(async {
            let _ = tokio::signal::ctrl_c().await;
        })
        .await?;

    Ok(())
}
