//! Native Rust MCP host (`rmcp`) for canonical `seraph.plugins.yaml`.

pub mod mcp_pool;
pub mod mcp_serve;
pub mod server;
pub mod vault;

pub use mcp_pool::{McpHostError, McpPool, McpToolSpec, ServerRuntimeStatus, ToolCallOutcome};
pub use server::{AppState, build_router};
pub use vault::{FileAndEnvVaultResolver, InMemoryVaultResolver, VaultResolver};
