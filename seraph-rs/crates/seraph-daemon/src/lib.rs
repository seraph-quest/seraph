//! Native static Seraph edge daemon (macOS + Linux) and local edge MCP bridge.

#[cfg(target_os = "linux")]
pub mod atspi_linux;
#[cfg(target_os = "macos")]
pub mod ax_macos;
pub mod bridge;
pub mod client;
pub mod desktop_accessibility;
pub mod edge_rpc;
pub mod platform;
