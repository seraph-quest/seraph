//! Binary entrypoint for `seraph-mcp-serve` (bidirectional scoped MCP server).

use std::net::{IpAddr, SocketAddr};
use std::path::PathBuf;
use std::sync::Arc;

use clap::{Parser, ValueEnum};
use seraph_mcp_host::mcp_serve::{
    McpServeConfig, McpServeEngine, build_mcp_http_router, load_scoped_token,
    resolve_granted_scopes, serve_stdio, validate_http_bind_ip,
};
use tracing::info;

#[derive(Debug, Clone, Copy, PartialEq, Eq, ValueEnum)]
enum ServeTransport {
    Stdio,
    Http,
}

#[derive(Debug, Parser)]
#[command(
    name = "seraph-mcp-serve",
    about = "Seraph fail-closed bidirectional MCP server (stdio + loopback-only HTTP)"
)]
struct Cli {
    #[arg(long, env = "SERAPH_MCP_SERVE_TRANSPORT", value_enum, default_value_t = ServeTransport::Stdio)]
    transport: ServeTransport,

    #[arg(long, env = "SERAPH_MCP_SERVE_HOST", default_value = "127.0.0.1")]
    host: IpAddr,

    #[arg(long, env = "SERAPH_MCP_SERVE_PORT", default_value_t = 7224)]
    port: u16,

    #[arg(
        long,
        env = "SERAPH_MCP_SERVE_BACKEND_URL",
        default_value = "http://127.0.0.1:8004"
    )]
    backend_url: String,

    #[arg(long, env = "SERAPH_MCP_SERVE_ALLOW_TAILSCALE_URL", default_value_t = false)]
    allow_tailscale_url: bool,

    /// File holding the inbound MCP bearer token (or JSON `{token, scopes}`).
    /// Mutually exclusive with `SERAPH_MCP_SERVE_TOKEN`.
    #[arg(long, env = "SERAPH_MCP_SERVE_TOKEN_FILE")]
    token_file: Option<PathBuf>,

    /// File holding the Seraph backend scoped bearer token (or JSON `{token, scopes}`).
    /// Mutually exclusive with `SERAPH_MCP_SERVE_BACKEND_TOKEN`.
    /// Required (and must differ from inbound token) when `--transport http` is active.
    #[arg(long, env = "SERAPH_MCP_SERVE_BACKEND_TOKEN_FILE")]
    backend_token_file: Option<PathBuf>,

    #[arg(long, env = "SERAPH_MCP_SERVE_SCOPES")]
    scopes: Option<String>,
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    // Always log to stderr so stdout remains pristine JSON-RPC 2.0 in stdio mode.
    tracing_subscriber::fmt()
        .with_writer(std::io::stderr)
        .with_env_filter(tracing_subscriber::EnvFilter::from_default_env())
        .init();

    let cli = Cli::parse();
    let env_inbound = std::env::var("SERAPH_MCP_SERVE_TOKEN").ok();
    let env_backend = std::env::var("SERAPH_MCP_SERVE_BACKEND_TOKEN").ok();
    let has_explicit_backend =
        env_backend.as_deref().is_some_and(|v| !v.trim().is_empty())
            || cli.backend_token_file.is_some();

    let (inbound_token, backend_token, file_scopes) = match cli.transport {
        ServeTransport::Http => {
            let inbound = load_scoped_token(env_inbound.as_deref(), cli.token_file.as_deref())?;
            let backend = load_scoped_token(
                env_backend.as_deref(),
                cli.backend_token_file.as_deref(),
            )?;
            let merged_file_scopes = match (inbound.scopes, backend.scopes) {
                (Some(a), Some(b)) => Some(a.intersection(&b).copied().collect()),
                (Some(a), None) => Some(a),
                (None, Some(b)) => Some(b),
                (None, None) => None,
            };
            (inbound.token, backend.token, merged_file_scopes)
        }
        ServeTransport::Stdio => {
            if has_explicit_backend {
                let backend = load_scoped_token(
                    env_backend.as_deref(),
                    cli.backend_token_file.as_deref(),
                )?;
                let inbound_tok = if env_inbound.as_deref().is_some_and(|v| !v.trim().is_empty())
                    || cli.token_file.is_some()
                {
                    load_scoped_token(env_inbound.as_deref(), cli.token_file.as_deref())?.token
                } else {
                    backend.token.clone()
                };
                (inbound_tok, backend.token, backend.scopes)
            } else {
                let loaded = load_scoped_token(env_inbound.as_deref(), cli.token_file.as_deref())?;
                (loaded.token.clone(), loaded.token, loaded.scopes)
            }
        }
    };

    let granted_scopes = resolve_granted_scopes(cli.scopes.as_deref(), file_scopes)?;
    let config = McpServeConfig::new(
        &cli.backend_url,
        cli.allow_tailscale_url,
        inbound_token,
        backend_token,
        granted_scopes,
    )?;

    match cli.transport {
        ServeTransport::Stdio => {
            let engine = Arc::new(McpServeEngine::new(config)?);
            let stdin = tokio::io::BufReader::new(tokio::io::stdin());
            let stdout = tokio::io::stdout();
            serve_stdio(engine, stdin, stdout).await?;
        }
        ServeTransport::Http => {
            config.ensure_distinct_http_tokens()?;
            let bind_ip = validate_http_bind_ip(cli.host)?;
            let engine = Arc::new(McpServeEngine::new(config)?);
            let app = build_mcp_http_router(engine)?;
            let addr = SocketAddr::new(bind_ip, cli.port);
            let listener = tokio::net::TcpListener::bind(addr).await?;
            info!("seraph-mcp-serve listening on http://{addr}/mcp");
            axum::serve(listener, app)
                .with_graceful_shutdown(async {
                    let _ = tokio::signal::ctrl_c().await;
                })
                .await?;
        }
    }

    Ok(())
}
