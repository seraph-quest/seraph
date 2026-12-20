//! Linux AT-SPI2 D-Bus desktop accessibility driver (#1315).
//!
//! Fail-closed invariants:
//! - Disabled by default (`opt_in_enabled: false`) until explicitly enabled.
//! - Verifies D-Bus session + `org.a11y.Bus` AT-SPI2 accessibility bus availability using absolute
//!   binary paths and bounded child timeouts (kill + reap on expiry); fails closed with
//!   `DesktopError::AdapterUnavailable` in headless / Wayland / non-AT-SPI2 environments (NEVER
//!   fabricates empty trees or untargeted keystroke success).
//! - Enforces sensitive-app blocklist, explicit app allowlist, target element focus verification,
//!   instant kill-switch, and per-character frontmost-app focus-change halt
//!   (`DesktopError::FocusChangedAbort`).

#![cfg(target_os = "linux")]

use std::io::Read;
use std::process::{Command, Stdio};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use seraph_protocol::edge::{
    AccessibilityTree, DesktopActionCmd, DesktopActionKind, DesktopActionReceipt,
};

use crate::desktop_accessibility::{
    DesktopAccessibilityDriver, DesktopDriverPolicy, DesktopError, type_text_with_focus_guard,
    validate_action_cmd,
};

const SUBPROCESS_TIMEOUT: Duration = Duration::from_secs(3);
const GDBUS_ABS_PATH: &str = "/usr/bin/gdbus";

fn run_command_with_timeout(
    bin_abs_path: &str,
    args: &[&str],
    timeout: Duration,
) -> Result<String, DesktopError> {
    let mut child = Command::new(bin_abs_path)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| {
            DesktopError::AdapterUnavailable(format!("failed spawning {bin_abs_path}: {e}"))
        })?;

    let deadline = Instant::now() + timeout;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                let mut stdout_buf = Vec::new();
                if let Some(out) = child.stdout.take() {
                    let _ = out.take(16_384).read_to_end(&mut stdout_buf);
                }
                if !status.success() {
                    return Err(DesktopError::AdapterUnavailable(format!(
                        "{bin_abs_path} exited with {status}"
                    )));
                }
                return Ok(String::from_utf8_lossy(&stdout_buf).trim().to_string());
            }
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(DesktopError::AdapterUnavailable(format!(
                        "{bin_abs_path} timed out after {}ms",
                        timeout.as_millis()
                    )));
                }
                std::thread::sleep(Duration::from_millis(10));
            }
            Err(e) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(DesktopError::AdapterUnavailable(format!(
                    "waiting on {bin_abs_path} failed: {e}"
                )));
            }
        }
    }
}

/// Probe whether a live Linux AT-SPI2 D-Bus accessibility bus is reachable (never fakes success).
pub fn is_atspi_bus_available() -> bool {
    if std::env::var("DBUS_SESSION_BUS_ADDRESS")
        .map(|s| s.trim().is_empty())
        .unwrap_or(true)
    {
        return false;
    }
    match run_command_with_timeout(
        GDBUS_ABS_PATH,
        &[
            "call",
            "--session",
            "--dest",
            "org.a11y.Bus",
            "--object-path",
            "/org/a11y/bus",
            "--method",
            "org.a11y.Bus.GetAddress",
        ],
        SUBPROCESS_TIMEOUT,
    ) {
        Ok(stdout) => stdout.contains("unix:") || stdout.contains("atspi"),
        Err(_) => false,
    }
}

fn query_linux_frontmost_app() -> Result<String, DesktopError> {
    if let Ok(out) = run_command_with_timeout(
        "/usr/bin/hyprctl",
        &["activewindow", "-j"],
        SUBPROCESS_TIMEOUT,
    ) {
        if let Ok(val) = serde_json::from_str::<serde_json::Value>(&out) {
            if let Some(cls) = val.get("class").and_then(|v| v.as_str()) {
                let trimmed = cls.trim();
                if !trimmed.is_empty() {
                    return Ok(trimmed.to_string());
                }
            }
        }
    }
    if let Ok(cls) = run_command_with_timeout(
        "/usr/bin/xdotool",
        &["getactivewindow", "getwindowclassname"],
        SUBPROCESS_TIMEOUT,
    ) {
        if !cls.is_empty() {
            return Ok(cls);
        }
    }
    Err(DesktopError::AdapterUnavailable(
        "could not determine active desktop application via AT-SPI2/window manager".to_string(),
    ))
}

fn fail_closed_native_tree(_app_id: &str) -> Result<AccessibilityTree, DesktopError> {
    // Honest fail-closed posture: never discard D-Bus output and fabricate an empty `nodes: []`
    // tree; full AT-SPI2 Accessible child-tree traversal requires a native AT-SPI2 D-Bus client.
    Err(DesktopError::AdapterUnavailable(
        "AT-SPI2 accessible tree traversal is not available on this host".to_string(),
    ))
}

fn fail_closed_native_element_focus(_app_id: &str, _element_id: &str) -> Result<(), DesktopError> {
    // Never blindly inject untargeted keystrokes without verifying the target accessible element
    // exists and holds focus on AT-SPI2.
    Err(DesktopError::AdapterUnavailable(
        "AT-SPI2 target element focus verification is not available on this host".to_string(),
    ))
}

fn fail_closed_native_keystroke(_ch: char) -> Result<(), DesktopError> {
    Err(DesktopError::AdapterUnavailable(
        "AT-SPI2 native keyboard dispatch is not available on this host".to_string(),
    ))
}

type BusChecker = Arc<dyn Fn() -> bool + Send + Sync>;
type FrontmostProvider = Arc<dyn Fn() -> Result<String, DesktopError> + Send + Sync>;
type KeystrokeEmitter = Arc<dyn Fn(char) -> Result<(), DesktopError> + Send + Sync>;
type ElementFocusVerifier = Arc<dyn Fn(&str, &str) -> Result<(), DesktopError> + Send + Sync>;
type TreeReader = Arc<dyn Fn(&str) -> Result<AccessibilityTree, DesktopError> + Send + Sync>;

pub struct LinuxAtSpiDriver {
    policy: DesktopDriverPolicy,
    revoked: AtomicBool,
    bus_checker: BusChecker,
    frontmost_provider: FrontmostProvider,
    keystroke_emitter: KeystrokeEmitter,
    element_focus_verifier: ElementFocusVerifier,
    tree_reader: TreeReader,
}

impl LinuxAtSpiDriver {
    pub fn new(policy: DesktopDriverPolicy) -> Self {
        Self {
            policy,
            revoked: AtomicBool::new(false),
            bus_checker: Arc::new(is_atspi_bus_available),
            frontmost_provider: Arc::new(query_linux_frontmost_app),
            keystroke_emitter: Arc::new(fail_closed_native_keystroke),
            element_focus_verifier: Arc::new(fail_closed_native_element_focus),
            tree_reader: Arc::new(fail_closed_native_tree),
        }
    }

    pub fn with_hooks(
        policy: DesktopDriverPolicy,
        bus_checker: BusChecker,
        frontmost_provider: FrontmostProvider,
        keystroke_emitter: KeystrokeEmitter,
    ) -> Self {
        Self {
            policy,
            revoked: AtomicBool::new(false),
            bus_checker,
            frontmost_provider,
            keystroke_emitter,
            element_focus_verifier: Arc::new(|_app, _elem| Ok(())),
            tree_reader: Arc::new(fail_closed_native_tree),
        }
    }

    pub fn revoke(&self) {
        self.revoked.store(true, Ordering::SeqCst);
    }

    pub fn reset_revoke(&self) {
        self.revoked.store(false, Ordering::SeqCst);
    }

    fn check_not_revoked(&self) -> Result<(), DesktopError> {
        if self.revoked.load(Ordering::SeqCst) {
            return Err(DesktopError::KillSwitchRevoked);
        }
        Ok(())
    }

    fn require_atspi_bus(&self) -> Result<(), DesktopError> {
        self.check_not_revoked()?;
        if !(self.bus_checker)() {
            return Err(DesktopError::AdapterUnavailable(
                "AT-SPI2 D-Bus accessibility bus (org.a11y.Bus) is unavailable".to_string(),
            ));
        }
        Ok(())
    }
}

impl DesktopAccessibilityDriver for LinuxAtSpiDriver {
    fn read_tree(&self, app_id: &str) -> Result<AccessibilityTree, DesktopError> {
        self.policy.check_app(app_id, &self.revoked)?;
        self.require_atspi_bus()?;
        let tree = (self.tree_reader)(app_id)?;
        self.check_not_revoked()?;
        Ok(tree)
    }

    fn perform_action(&self, req: &DesktopActionCmd) -> Result<DesktopActionReceipt, DesktopError> {
        self.policy.check_app(&req.app_id, &self.revoked)?;
        validate_action_cmd(req)?;
        self.require_atspi_bus()?;

        match req.action_kind {
            DesktopActionKind::ReadTree => unreachable!("rejected by validate_action_cmd"),
            DesktopActionKind::Focus | DesktopActionKind::Click => {
                let front = self.active_frontmost_app()?;
                if front != req.app_id {
                    return Err(DesktopError::FocusChangedAbort {
                        expected: req.app_id.clone(),
                        actual: front,
                    });
                }
                Err(DesktopError::AdapterUnavailable(
                    "AT-SPI2 direct widget click/focus requires an active accessible object handle"
                        .to_string(),
                ))
            }
            DesktopActionKind::TypeText => {
                (self.element_focus_verifier)(&req.app_id, &req.element_id)?;
                self.check_not_revoked()?;
                let emitter = Arc::clone(&self.keystroke_emitter);
                let typed = type_text_with_focus_guard(
                    &req.app_id,
                    &req.text,
                    &self.revoked,
                    || self.active_frontmost_app(),
                    |ch| emitter(ch),
                )?;
                self.check_not_revoked()?;
                Ok(DesktopActionReceipt {
                    app_id: req.app_id.clone(),
                    action_kind: req.action_kind,
                    element_id: req.element_id.clone(),
                    idempotency_key: req.idempotency_key.clone(),
                    executed: true,
                    frontmost_app_verified: req.app_id.clone(),
                    chars_typed: typed,
                })
            }
        }
    }

    fn active_frontmost_app(&self) -> Result<String, DesktopError> {
        self.check_not_revoked()?;
        self.require_atspi_bus()?;
        let front = (self.frontmost_provider)()?;
        self.check_not_revoked()?;
        Ok(front)
    }
}

#[cfg(test)]
mod tests {
    use std::collections::VecDeque;
    use std::sync::Mutex;

    use super::*;

    #[test]
    fn linux_atspi_fails_closed_when_dbus_absent_or_unimplemented() {
        let driver = LinuxAtSpiDriver::with_hooks(
            DesktopDriverPolicy::new(true, vec!["org.gnome.TextEditor".to_string()]),
            Arc::new(|| false),
            Arc::new(|| Ok("org.gnome.TextEditor".to_string())),
            Arc::new(|_| panic!("emitter must not run without AT-SPI2 bus")),
        );
        assert_eq!(
            driver.read_tree("org.gnome.TextEditor").unwrap_err().code(),
            "adapter_unavailable"
        );
        assert_eq!(
            driver.active_frontmost_app().unwrap_err().code(),
            "adapter_unavailable"
        );

        // Even if bus probe succeeds, native read_tree never fabricates an empty tree.
        let native_like = LinuxAtSpiDriver::with_hooks(
            DesktopDriverPolicy::new(true, vec!["org.gnome.TextEditor".to_string()]),
            Arc::new(|| true),
            Arc::new(|| Ok("org.gnome.TextEditor".to_string())),
            Arc::new(|_| Ok(())),
        );
        assert_eq!(
            native_like
                .read_tree("org.gnome.TextEditor")
                .unwrap_err()
                .code(),
            "adapter_unavailable"
        );
    }

    #[test]
    fn linux_atspi_halts_typing_on_focus_change() {
        let seq = Arc::new(Mutex::new(VecDeque::from([
            "org.gnome.TextEditor".to_string(),
            "org.gnome.TextEditor".to_string(),
            "org.gnome.Terminal".to_string(),
        ])));
        let emitted = Arc::new(Mutex::new(String::new()));
        let seq_clone = Arc::clone(&seq);
        let emit_clone = Arc::clone(&emitted);

        let driver = LinuxAtSpiDriver::with_hooks(
            DesktopDriverPolicy::new(true, vec!["org.gnome.TextEditor".to_string()]),
            Arc::new(|| true),
            Arc::new(move || {
                Ok(seq_clone
                    .lock()
                    .expect("seq lock")
                    .pop_front()
                    .unwrap_or_else(|| "org.gnome.Terminal".to_string()))
            }),
            Arc::new(move |ch| {
                emit_clone.lock().expect("emit lock").push(ch);
                Ok(())
            }),
        );

        let cmd = DesktopActionCmd {
            app_id: "org.gnome.TextEditor".to_string(),
            action_kind: DesktopActionKind::TypeText,
            element_id: "text-1".to_string(),
            text: "abcd".to_string(),
            idempotency_key: "lin-focus-1".to_string(),
            approval_token: None,
            approval_expires_at: None,
            destructive: false,
            screenshot_preview_sha256: None,
        };
        let err = driver.perform_action(&cmd).unwrap_err();
        assert_eq!(err.code(), "focus_changed_abort");
        assert_eq!(emitted.lock().expect("emit lock").as_str(), "a");
    }
}
