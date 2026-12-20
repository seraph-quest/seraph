//! Native Rust MCP host (`rmcp`) for canonical `seraph.plugins.yaml`.

pub mod egress_proxy;
pub mod mcp_pool;
pub mod mcp_serve;
pub mod server;
pub mod vault;

pub use egress_proxy::{
    AllowedDestination, CreateEgressSessionRequest, EgressProxyError, EgressProxyServer,
    EgressProxyState, EgressSchemePolicy, EgressSessionBinding, EgressSessionHandle,
    EgressSessionSummary, build_egress_admin_router, build_egress_proxy_router,
};
pub use mcp_pool::{McpHostError, McpPool, McpToolSpec, ServerRuntimeStatus, ToolCallOutcome};
pub use server::{AppState, build_router};
pub use vault::{FileAndEnvVaultResolver, InMemoryVaultResolver, VaultResolver};
