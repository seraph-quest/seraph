//! Cross-platform OS adapters for active window detection, idle time, capture, and notifications.

use std::path::Path;
use std::process::Command;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ActiveWindowInfo {
    pub app_name: String,
    pub window_title: String,
}

impl ActiveWindowInfo {
    pub fn formatted(&self) -> String {
        if self.window_title.is_empty() {
            self.app_name.clone()
        } else {
            format!("{} - {}", self.app_name, self.window_title)
        }
    }
}

pub trait PlatformAdapter: Send + Sync {
    fn active_window(&self) -> ActiveWindowInfo;
    fn idle_seconds(&self) -> u64;
    fn capture_png(&self, dest: &Path) -> Result<Vec<u8>, String>;
    fn show_notification(&self, title: &str, body: &str) -> Result<(), String>;
}

#[derive(Debug, Default)]
pub struct NativePlatformAdapter;

impl PlatformAdapter for NativePlatformAdapter {
    fn active_window(&self) -> ActiveWindowInfo {
        detect_active_window()
    }

    fn idle_seconds(&self) -> u64 {
        detect_idle_seconds()
    }

    fn capture_png(&self, dest: &Path) -> Result<Vec<u8>, String> {
        capture_screen_png(dest)
    }

    fn show_notification(&self, title: &str, body: &str) -> Result<(), String> {
        send_native_notification(title, body)
    }
}

#[cfg(target_os = "macos")]
fn detect_active_window() -> ActiveWindowInfo {
    let app = run_stdout(
        "osascript",
        &[
            "-e",
            "tell application \"System Events\" to get name of first application process whose frontmost is true",
        ],
    )
    .unwrap_or_else(|| "Unknown".to_string());
    let title = run_stdout(
        "osascript",
        &[
            "-e",
            "tell application \"System Events\" to tell (first application process whose frontmost is true) to get value of attribute \"AXTitle\" of front window",
        ],
    )
    .unwrap_or_default();
    ActiveWindowInfo {
        app_name: app,
        window_title: title,
    }
}

#[cfg(target_os = "macos")]
fn detect_idle_seconds() -> u64 {
    let out = run_stdout(
        "sh",
        &[
            "-c",
            "ioreg -c IOHIDSystem | awk '/HIDIdleTime/ {print int($NF/1000000000); exit}'",
        ],
    );
    out.and_then(|s| s.parse::<u64>().ok()).unwrap_or(0)
}

#[cfg(target_os = "macos")]
fn capture_screen_png(dest: &Path) -> Result<Vec<u8>, String> {
    let status = Command::new("screencapture")
        .args(["-x", "-C", "-t", "png"])
        .arg(dest)
        .status()
        .map_err(|e| format!("screencapture failed: {e}"))?;
    if !status.success() {
        return Err(format!("screencapture exited with {status}"));
    }
    std::fs::read(dest).map_err(|e| format!("read capture failed: {e}"))
}

fn sanitize_notification_text(raw: &str, max_chars: usize) -> String {
    let cleaned: String = raw
        .chars()
        .map(|c| if c.is_control() { ' ' } else { c })
        .collect();
    cleaned.trim().chars().take(max_chars).collect()
}

#[cfg(target_os = "macos")]
pub fn capture_region_png(dest: &Path) -> Result<bool, String> {
    let _ = std::fs::remove_file(dest);
    let status = Command::new("screencapture")
        .args(["-i", "-x", "-t", "png"])
        .arg(dest)
        .status()
        .map_err(|e| format!("screencapture region failed: {e}"))?;
    if !status.success() {
        return Ok(false);
    }
    match std::fs::metadata(dest) {
        Ok(meta) if meta.len() > 0 => Ok(true),
        _ => Ok(false),
    }
}

#[cfg(target_os = "macos")]
fn send_native_notification(title: &str, body: &str) -> Result<(), String> {
    let safe_title = sanitize_notification_text(title, 120);
    let safe_body = sanitize_notification_text(body, 280);
    let status = Command::new("osascript")
        .args([
            "-e",
            "on run argv",
            "-e",
            "display notification (item 2 of argv) with title (item 1 of argv)",
            "-e",
            "end run",
            "--",
        ])
        .arg(&safe_title)
        .arg(&safe_body)
        .status()
        .map_err(|e| format!("osascript notification failed: {e}"))?;
    if status.success() {
        Ok(())
    } else {
        Err(format!("osascript notification exited with {status}"))
    }
}

#[cfg(not(target_os = "macos"))]
fn detect_active_window() -> ActiveWindowInfo {
    if let Some(json_str) = run_stdout("hyprctl", &["activewindow", "-j"]) {
        if let Ok(val) = serde_json::from_str::<serde_json::Value>(&json_str) {
            let app = val["class"].as_str().unwrap_or("Unknown").trim().to_string();
            let title = val["title"].as_str().unwrap_or("").trim().to_string();
            if !app.is_empty() {
                return ActiveWindowInfo {
                    app_name: app,
                    window_title: title,
                };
            }
        }
    }
    if let Some(title) = run_stdout("xdotool", &["getactivewindow", "getwindowname"]) {
        return ActiveWindowInfo {
            app_name: "X11".to_string(),
            window_title: title,
        };
    }
    ActiveWindowInfo {
        app_name: "Unknown".to_string(),
        window_title: String::new(),
    }
}

#[cfg(not(target_os = "macos"))]
fn detect_idle_seconds() -> u64 {
    if let Some(ms) = run_stdout("xprintidle", &[]) {
        if let Ok(val) = ms.parse::<u64>() {
            return val / 1000;
        }
    }
    0
}

#[cfg(not(target_os = "macos"))]
fn capture_screen_png(dest: &Path) -> Result<Vec<u8>, String> {
    if let Ok(status) = Command::new("grim").arg(dest).status() {
        if status.success() {
            return std::fs::read(dest).map_err(|e| format!("read capture failed: {e}"));
        }
    }
    if let Ok(status) = Command::new("scrot").arg("--overwrite").arg(dest).status() {
        if status.success() {
            return std::fs::read(dest).map_err(|e| format!("read capture failed: {e}"));
        }
    }
    Err("no screen capture utility succeeded (tried grim, scrot)".to_string())
}

#[cfg(not(target_os = "macos"))]
fn send_native_notification(title: &str, body: &str) -> Result<(), String> {
    let status = Command::new("notify-send")
        .args(["--", title, body])
        .status()
        .map_err(|e| format!("notify-send failed: {e}"))?;
    if status.success() {
        Ok(())
    } else {
        Err(format!("notify-send exited with {status}"))
    }
}

fn run_stdout(bin: &str, args: &[&str]) -> Option<String> {
    let output = Command::new(bin).args(args).output().ok()?;
    if !output.status.success() {
        return None;
    }
    let text = String::from_utf8_lossy(&output.stdout).trim().to_string();
    if text.is_empty() {
        None
    } else {
        Some(text)
    }
}
