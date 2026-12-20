//! Shared Rust core for Seraph desktop (Tauri 2 macOS/Linux) and iOS mobile edge clients.

pub mod audio;
pub mod config;
pub mod edge;
#[cfg(feature = "desktop-edge")]
pub mod edge_worker;
pub mod mobile_pairing;
pub mod offline_drafts;
pub mod voice_ws;
