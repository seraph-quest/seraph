//! Edge `stdio` MCP bridge exposing `location: edge` servers from `seraph.plugins.yaml` over authenticated HTTP.

use std::net::{IpAddr, SocketAddr};
use std::path::PathBuf;
use std::sync::Arc;

use seraph_mcp_host::{AppState, FileAndEnvVaultResolver, McpPool, build_router};
use seraph_protocol::plugins::SeraphPluginsConfig;
use tokio::sync::oneshot;
use tracing::info;

pub async fn run_mcp_bridge(
    host: IpAddr,
    port: u16,
    config_path: PathBuf,
    vault_file: Option<PathBuf>,
    bearer_token: String,
) -> Result<(), Box<dyn std::error::Error>> {
    let (_tx, rx) = oneshot::channel();
    run_mcp_bridge_until_shutdown(host, port, config_path, vault_file, bearer_token, rx, None).await
}

pub async fn run_mcp_bridge_until_shutdown(
    host: IpAddr,
    port: u16,
    config_path: PathBuf,
    vault_file: Option<PathBuf>,
    bearer_token: String,
    shutdown_rx: oneshot::Receiver<()>,
    ready_tx: Option<oneshot::Sender<Result<(), String>>>,
) -> Result<(), Box<dyn std::error::Error>> {
    let init = async {
        if !host.is_loopback() {
            return Err(format!("refusing to bind mcp-bridge to non-loopback address {host}"));
        }
        if bearer_token.trim().is_empty() {
            return Err("non-empty bearer token is required for mcp-bridge".to_string());
        }

        let raw = std::fs::read_to_string(&config_path).map_err(|e| e.to_string())?;
        SeraphPluginsConfig::from_yaml_str(&raw).map_err(|e| e.to_string())?;

        let vault = Arc::new(FileAndEnvVaultResolver::new(vault_file));
        let pool = Arc::new(McpPool::new_edge_bridge(vault));
        let statuses = pool.load_yaml_file(config_path).await.map_err(|e| e.to_string())?;
        info!("seraph-daemon mcp-bridge initialized {} edge server(s)", statuses.len());

        let addr = SocketAddr::new(host, port);
        let listener = tokio::net::TcpListener::bind(addr).await.map_err(|e| e.to_string())?;
        info!("seraph-daemon mcp-bridge listening on http://{addr}");
        Ok((pool, listener))
    }
    .await;

    let (pool, listener) = match init {
        Ok(pair) => {
            if let Some(tx) = ready_tx {
                let _ = tx.send(Ok(()));
            }
            pair
        }
        Err(msg) => {
            if let Some(tx) = ready_tx {
                let _ = tx.send(Err(msg.clone()));
            }
            return Err(msg.into());
        }
    };

    let app = build_router(AppState {
        pool,
        bearer_token: Arc::new(bearer_token),
    });

    axum::serve(listener, app)
        .with_graceful_shutdown(async move {
            tokio::select! {
                _ = tokio::signal::ctrl_c() => {}
                _ = shutdown_rx => {}
            }
        })
        .await?;

    Ok(())
}
