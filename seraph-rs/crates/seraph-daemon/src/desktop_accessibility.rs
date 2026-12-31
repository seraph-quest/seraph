//! Cross-platform desktop accessibility driver trait, fail-closed policy enforcement,
//! focus-change typing guard, typed RPC dispatcher, and deterministic fake driver (#1315).

use std::collections::{BTreeMap, BTreeSet, VecDeque};
use std::sync::{Mutex, OnceLock};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

use seraph_protocol::edge::{
    AccessibilityTree, DesktopActionCmd, DesktopActionKind, DesktopActionReceipt,
    DesktopRpcRequest, DesktopRpcResponse, default_blocklist, is_sensitive_app_blocked,
};
use thiserror::Error;

pub const MAX_TYPED_TEXT_CHARS: usize = 4096;
pub const MAX_IDEMPOTENCY_KEY_CHARS: usize = 128;
pub const MAX_REPLAY_GUARD_ENTRIES: usize = 512;

#[derive(Debug, Clone, PartialEq, Eq, Error)]
pub enum DesktopError {
    #[error("desktop accessibility adapter unavailable: {0}")]
    AdapterUnavailable(String),
    #[error("accessibility TCC permission denied: {0}")]
    TccPermissionDenied(String),
    #[error("application '{0}' is not in the desktop accessibility allowlist")]
    AppNotAllowlisted(String),
    #[error("application '{0}' is blocked by the sensitive-app policy")]
    SensitiveAppBlocked(String),
    #[error("application '{0}' not found")]
    AppNotFound(String),
    #[error("accessibility element '{0}' not found")]
    ElementNotFound(String),
    #[error("focus changed during desktop action: expected '{expected}', actual '{actual}'")]
    FocusChangedAbort { expected: String, actual: String },
    #[error("desktop accessibility kill-switch is active")]
    KillSwitchRevoked,
    #[error("invalid desktop action command: {0}")]
    InvalidCommand(String),
    #[error("desktop accessibility driver failure: {0}")]
    DriverFailure(String),
}

impl DesktopError {
    pub fn code(&self) -> &'static str {
        match self {
            Self::AdapterUnavailable(_) => "adapter_unavailable",
            Self::TccPermissionDenied(_) => "tcc_permission_denied",
            Self::AppNotAllowlisted(_) => "app_not_allowlisted",
            Self::SensitiveAppBlocked(_) => "sensitive_app_blocked",
            Self::AppNotFound(_) => "app_not_found",
            Self::ElementNotFound(_) => "element_not_found",
            Self::FocusChangedAbort { .. } => "focus_changed_abort",
            Self::KillSwitchRevoked => "kill_switch_revoked",
            Self::InvalidCommand(_) => "invalid_command",
            Self::DriverFailure(_) => "driver_failure",
        }
    }
}

/// Platform desktop accessibility driver contract (macOS AXUIElement, Linux AT-SPI2, or test fake).
pub trait DesktopAccessibilityDriver: Send + Sync {
    fn read_tree(&self, app_id: &str) -> Result<AccessibilityTree, DesktopError>;
    fn perform_action(&self, req: &DesktopActionCmd) -> Result<DesktopActionReceipt, DesktopError>;
    fn active_frontmost_app(&self) -> Result<String, DesktopError>;
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct DesktopDriverPolicy {
    pub opt_in_enabled: bool,
    pub allowlist: BTreeSet<String>,
}

impl DesktopDriverPolicy {
    pub fn new(opt_in_enabled: bool, allowlist: impl IntoIterator<Item = String>) -> Self {
        let cleaned = allowlist
            .into_iter()
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .collect();
        Self {
            opt_in_enabled,
            allowlist: cleaned,
        }
    }

    pub fn check_app(&self, app_id: &str, revoked: &AtomicBool) -> Result<(), DesktopError> {
        if revoked.load(Ordering::SeqCst) {
            return Err(DesktopError::KillSwitchRevoked);
        }
        if !self.opt_in_enabled {
            return Err(DesktopError::AdapterUnavailable(
                "desktop_control capability is not explicitly opted in".to_string(),
            ));
        }
        let trimmed = app_id.trim();
        if trimmed.is_empty()
            || trimmed.len() > 128
            || !trimmed
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b':' | b'-'))
        {
            return Err(DesktopError::InvalidCommand(
                "app_id contains invalid characters".to_string(),
            ));
        }
        let blocklist = default_blocklist();
        if is_sensitive_app_blocked(trimmed, &blocklist) {
            return Err(DesktopError::SensitiveAppBlocked(trimmed.to_string()));
        }
        if !self.allowlist.contains(trimmed) {
            return Err(DesktopError::AppNotAllowlisted(trimmed.to_string()));
        }
        Ok(())
    }
}

fn is_lowercase_hex_64(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// Mirror `backend/src/desktop_control/models.py::MUTATING_ACTIONS`.
pub fn is_mutating_action(action_kind: DesktopActionKind) -> bool {
    matches!(
        action_kind,
        DesktopActionKind::Focus | DesktopActionKind::Click | DesktopActionKind::TypeText
    )
}

pub fn is_valid_approval_token(token: &str) -> bool {
    is_lowercase_hex_64(token)
}

pub fn current_unix_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs_f64()
}

/// Enforce operator approval token format and expiry on mutating or destructive actions.
///
/// SECURITY BOUNDARY: This check validates structural format (64 lowercase hex) and expiry
/// only. It does NOT perform cryptographic authorization — end-to-end authority currently
/// depends on backend-side HMAC verification (`backend/src/desktop_control/service.py`)
/// until daemon-side pairing-key verification ships in a dedicated follow-up.
pub fn validate_action_approval(
    req: &DesktopActionCmd,
    now_unix_secs: f64,
) -> Result<(), DesktopError> {
    if !req.destructive && !is_mutating_action(req.action_kind) {
        return Ok(());
    }
    let token = req
        .approval_token
        .as_deref()
        .ok_or_else(|| DesktopError::InvalidCommand("missing_approval_token".to_string()))?;
    if !is_valid_approval_token(token) {
        return Err(DesktopError::InvalidCommand(
            "invalid_approval_token".to_string(),
        ));
    }
    let expires_at = req
        .approval_expires_at
        .ok_or_else(|| DesktopError::InvalidCommand("missing_approval_expires_at".to_string()))?;
    if !expires_at.is_finite()
        || expires_at <= now_unix_secs
        || expires_at > seraph_protocol::edge::MAX_APPROVAL_UNIX_SECS
    {
        return Err(DesktopError::InvalidCommand(
            "approval_token_expired".to_string(),
        ));
    }
    Ok(())
}

/// Bounded fail-closed replay guard rejecting duplicate `idempotency_key` submissions.
///
/// Tracks `key -> expires_at` for each recorded command. Expired entries (`expires_at <= now`)
/// are pruned before checking capacity; when all `capacity` slots hold unexpired entries,
/// new commands fail closed with `replay_guard_full` rather than evicting live entries.
#[derive(Debug)]
pub struct IdempotencyReplayGuard {
    capacity: usize,
    inner: Mutex<BTreeMap<String, f64>>,
}

impl Default for IdempotencyReplayGuard {
    fn default() -> Self {
        Self::new(MAX_REPLAY_GUARD_ENTRIES)
    }
}

impl IdempotencyReplayGuard {
    pub fn new(capacity: usize) -> Self {
        Self {
            capacity: capacity.max(1),
            inner: Mutex::new(BTreeMap::new()),
        }
    }

    pub fn check_and_record(
        &self,
        raw_key: &str,
        expires_at: f64,
        now_unix_secs: f64,
    ) -> Result<(), DesktopError> {
        let key = raw_key.trim();
        if key.is_empty()
            || key.len() > MAX_IDEMPOTENCY_KEY_CHARS
            || key.chars().any(|c| c.is_control() || c.is_whitespace())
        {
            return Err(DesktopError::InvalidCommand(
                "idempotency_key is required".to_string(),
            ));
        }
        let mut entries = self
            .inner
            .lock()
            .map_err(|_| DesktopError::DriverFailure("replay guard lock poisoned".to_string()))?;
        entries.retain(|_, &mut entry_exp| entry_exp.is_finite() && entry_exp > now_unix_secs);
        if entries.contains_key(key) {
            return Err(DesktopError::InvalidCommand(
                "duplicate_idempotency_key".to_string(),
            ));
        }
        if entries.len() >= self.capacity {
            return Err(DesktopError::InvalidCommand(
                "replay_guard_full".to_string(),
            ));
        }
        let effective_exp = if expires_at.is_finite()
            && expires_at > now_unix_secs
            && expires_at <= seraph_protocol::edge::MAX_APPROVAL_UNIX_SECS
        {
            expires_at
        } else {
            now_unix_secs
        };
        entries.insert(key.to_string(), effective_exp);
        Ok(())
    }

    /// Release a reserved key after a guaranteed pre-execution refusal (policy/allowlist/TCC).
    /// Must NOT be called after `DriverFailure` or `FocusChangedAbort` where execution may have started.
    pub fn release(&self, raw_key: &str) {
        let key = raw_key.trim();
        if let Ok(mut entries) = self.inner.lock() {
            entries.remove(key);
        }
    }
}

static DEFAULT_REPLAY_GUARD: OnceLock<IdempotencyReplayGuard> = OnceLock::new();

fn default_replay_guard() -> &'static IdempotencyReplayGuard {
    DEFAULT_REPLAY_GUARD.get_or_init(IdempotencyReplayGuard::default)
}

pub fn validate_action_cmd(req: &DesktopActionCmd) -> Result<(), DesktopError> {
    if req.action_kind == DesktopActionKind::ReadTree {
        return Err(DesktopError::InvalidCommand(
            "use read_tree for read-only accessibility queries".to_string(),
        ));
    }
    if req.element_id.is_empty()
        || req.element_id.len() > 128
        || req.element_id.chars().any(|c| c.is_control())
    {
        return Err(DesktopError::InvalidCommand(
            "element_id must be non-empty without control characters".to_string(),
        ));
    }
    if matches!(
        req.action_kind,
        DesktopActionKind::Focus | DesktopActionKind::Click
    ) && !req.text.is_empty()
    {
        return Err(DesktopError::InvalidCommand(
            "text must be empty for focus/click actions".to_string(),
        ));
    }
    if req.text.chars().count() > MAX_TYPED_TEXT_CHARS {
        return Err(DesktopError::InvalidCommand(
            "typed text exceeds maximum length".to_string(),
        ));
    }
    if req.destructive {
        let valid_preview = req
            .screenshot_preview_sha256
            .as_deref()
            .is_some_and(is_lowercase_hex_64);
        if !valid_preview {
            return Err(DesktopError::InvalidCommand(
                "destructive desktop actions require a 64-hex screenshot_preview_sha256".to_string(),
            ));
        }
    }
    Ok(())
}

/// Emit text one scalar/chunk at a time, re-verifying kill-switch and frontmost application
/// BEFORE every single keystroke. Halts immediately with `FocusChangedAbort` if the user
/// switches focus to any other window/app.
pub fn type_text_with_focus_guard<FApp, FEmit>(
    expected_app_id: &str,
    text: &str,
    revoked: &AtomicBool,
    mut get_frontmost: FApp,
    mut emit_char: FEmit,
) -> Result<usize, DesktopError>
where
    FApp: FnMut() -> Result<String, DesktopError>,
    FEmit: FnMut(char) -> Result<(), DesktopError>,
{
    // Always verify frontmost focus before emitting even an empty typing action.
    if revoked.load(Ordering::SeqCst) {
        return Err(DesktopError::KillSwitchRevoked);
    }
    let initial_front = get_frontmost()?;
    if initial_front != expected_app_id {
        return Err(DesktopError::FocusChangedAbort {
            expected: expected_app_id.to_string(),
            actual: initial_front,
        });
    }

    let mut typed = 0usize;
    for ch in text.chars() {
        if revoked.load(Ordering::SeqCst) {
            return Err(DesktopError::KillSwitchRevoked);
        }
        let current_front = get_frontmost()?;
        if current_front != expected_app_id {
            return Err(DesktopError::FocusChangedAbort {
                expected: expected_app_id.to_string(),
                actual: current_front,
            });
        }
        emit_char(ch)?;
        typed += 1;
    }
    Ok(typed)
}

/// Dispatch one typed desktop accessibility RPC request against any `DesktopAccessibilityDriver`
/// using the process-scoped 512-entry replay guard and wall clock.
pub fn dispatch_desktop_rpc(
    driver: &dyn DesktopAccessibilityDriver,
    req: DesktopRpcRequest,
) -> DesktopRpcResponse {
    dispatch_desktop_rpc_at(driver, req, default_replay_guard(), current_unix_secs())
}

/// Dispatch one typed desktop accessibility RPC request with an explicit replay guard and clock.
pub fn dispatch_desktop_rpc_at(
    driver: &dyn DesktopAccessibilityDriver,
    req: DesktopRpcRequest,
    replay_guard: &IdempotencyReplayGuard,
    now_unix_secs: f64,
) -> DesktopRpcResponse {
    match req {
        DesktopRpcRequest::ReadTree { app_id } => match driver.read_tree(&app_id) {
            Ok(tree) => match serde_json::to_value(tree) {
                Ok(result) => DesktopRpcResponse::Ok { result },
                Err(e) => DesktopRpcResponse::Error {
                    code: "driver_failure".to_string(),
                    message: e.to_string(),
                },
            },
            Err(err) => DesktopRpcResponse::Error {
                code: err.code().to_string(),
                message: err.to_string(),
            },
        },
        DesktopRpcRequest::PerformAction(mut cmd) => {
            let trimmed_key = cmd.idempotency_key.trim().to_string();
            if trimmed_key.is_empty() {
                return DesktopRpcResponse::Error {
                    code: DesktopError::InvalidCommand("idempotency_key is required".to_string())
                        .code()
                        .to_string(),
                    message: "idempotency_key is required for desktop.perform_action".to_string(),
                };
            }
            cmd.idempotency_key = trimmed_key;
            if let Err(err) = validate_action_cmd(&cmd) {
                return DesktopRpcResponse::Error {
                    code: err.code().to_string(),
                    message: err.to_string(),
                };
            }
            if let Err(err) = validate_action_approval(&cmd, now_unix_secs) {
                return DesktopRpcResponse::Error {
                    code: err.code().to_string(),
                    message: err.to_string(),
                };
            }
            let entry_exp = cmd.approval_expires_at.unwrap_or(now_unix_secs);
            if let Err(err) =
                replay_guard.check_and_record(&cmd.idempotency_key, entry_exp, now_unix_secs)
            {
                return DesktopRpcResponse::Error {
                    code: err.code().to_string(),
                    message: err.to_string(),
                };
            }
            match driver.perform_action(&cmd) {
                Ok(receipt) => match serde_json::to_value(receipt) {
                    Ok(result) => DesktopRpcResponse::Ok { result },
                    Err(e) => DesktopRpcResponse::Error {
                        code: "driver_failure".to_string(),
                        message: e.to_string(),
                    },
                },
                Err(err) => {
                    // Release reservation ONLY on guaranteed pre-execution refusals so
                    // allowlist/policy/TCC probes cannot exhaust replay-guard capacity.
                    // Never release on `KillSwitchRevoked` (it can fire mid-typing or after AXPress).
                    if matches!(
                        err,
                        DesktopError::AdapterUnavailable(_)
                            | DesktopError::TccPermissionDenied(_)
                            | DesktopError::AppNotAllowlisted(_)
                            | DesktopError::SensitiveAppBlocked(_)
                            | DesktopError::AppNotFound(_)
                            | DesktopError::ElementNotFound(_)
                            | DesktopError::InvalidCommand(_)
                    ) {
                        replay_guard.release(&cmd.idempotency_key);
                    }
                    DesktopRpcResponse::Error {
                        code: err.code().to_string(),
                        message: err.to_string(),
                    }
                }
            }
        }
        DesktopRpcRequest::FrontmostApp => match driver.active_frontmost_app() {
            Ok(app_id) => DesktopRpcResponse::Ok {
                result: serde_json::json!({ "app_id": app_id }),
            },
            Err(err) => DesktopRpcResponse::Error {
                code: err.code().to_string(),
                message: err.to_string(),
            },
        },
    }
}

/// Deterministic cross-platform fake driver for unit tests (never performs real OS input).
#[derive(Debug)]
pub struct FakeDesktopDriver {
    policy: DesktopDriverPolicy,
    tcc_trusted: AtomicBool,
    revoked: AtomicBool,
    trees: Mutex<BTreeMap<String, AccessibilityTree>>,
    frontmost_queue: Mutex<VecDeque<String>>,
    current_frontmost: Mutex<String>,
    recorded_actions: Mutex<Vec<(String, DesktopActionKind, String, String)>>,
    typed_chars: Mutex<String>,
}

impl FakeDesktopDriver {
    pub fn new(
        policy: DesktopDriverPolicy,
        tcc_trusted: bool,
        frontmost_app: impl Into<String>,
    ) -> Self {
        Self {
            policy,
            tcc_trusted: AtomicBool::new(tcc_trusted),
            revoked: AtomicBool::new(false),
            trees: Mutex::new(BTreeMap::new()),
            frontmost_queue: Mutex::new(VecDeque::new()),
            current_frontmost: Mutex::new(frontmost_app.into()),
            recorded_actions: Mutex::new(Vec::new()),
            typed_chars: Mutex::new(String::new()),
        }
    }

    pub fn insert_tree(&self, tree: AccessibilityTree) {
        let mut guard = self.trees.lock().expect("fake driver lock poisoned");
        guard.insert(tree.app_id.clone(), tree);
    }

    pub fn set_tcc_trusted(&self, trusted: bool) {
        self.tcc_trusted.store(trusted, Ordering::SeqCst);
    }

    pub fn revoke(&self) {
        self.revoked.store(true, Ordering::SeqCst);
    }

    pub fn reset_revoke(&self) {
        self.revoked.store(false, Ordering::SeqCst);
    }

    /// Push a sequence of frontmost app IDs returned on successive `active_frontmost_app()` checks.
    /// Once exhausted, `current_frontmost` continues to be returned.
    pub fn push_frontmost_sequence(&self, apps: impl IntoIterator<Item = String>) {
        let mut guard = self
            .frontmost_queue
            .lock()
            .expect("fake frontmost queue poisoned");
        for app in apps {
            guard.push_back(app);
        }
    }

    pub fn recorded_actions(&self) -> Vec<(String, DesktopActionKind, String, String)> {
        self.recorded_actions
            .lock()
            .expect("recorded actions poisoned")
            .clone()
    }

    pub fn typed_text(&self) -> String {
        self.typed_chars.lock().expect("typed chars poisoned").clone()
    }

    fn require_trusted(&self) -> Result<(), DesktopError> {
        if !self.tcc_trusted.load(Ordering::SeqCst) {
            return Err(DesktopError::TccPermissionDenied(
                "OS accessibility permission (TCC) is not granted".to_string(),
            ));
        }
        Ok(())
    }
}

impl DesktopAccessibilityDriver for FakeDesktopDriver {
    fn read_tree(&self, app_id: &str) -> Result<AccessibilityTree, DesktopError> {
        self.policy.check_app(app_id, &self.revoked)?;
        self.require_trusted()?;
        let guard = self.trees.lock().expect("trees lock poisoned");
        guard
            .get(app_id)
            .cloned()
            .ok_or_else(|| DesktopError::AppNotFound(app_id.to_string()))
    }

    fn perform_action(&self, req: &DesktopActionCmd) -> Result<DesktopActionReceipt, DesktopError> {
        self.policy.check_app(&req.app_id, &self.revoked)?;
        validate_action_cmd(req)?;
        self.require_trusted()?;

        let has_element = {
            let guard = self.trees.lock().expect("trees lock poisoned");
            let tree = guard
                .get(&req.app_id)
                .ok_or_else(|| DesktopError::AppNotFound(req.app_id.clone()))?;
            tree_contains_element(&tree.nodes, &req.element_id)
        };
        if !has_element {
            return Err(DesktopError::ElementNotFound(req.element_id.clone()));
        }

        match req.action_kind {
            DesktopActionKind::ReadTree => unreachable!("rejected by validate_action_cmd"),
            DesktopActionKind::Focus => {
                *self.current_frontmost.lock().expect("frontmost poisoned") = req.app_id.clone();
                self.recorded_actions
                    .lock()
                    .expect("actions poisoned")
                    .push((
                        req.app_id.clone(),
                        req.action_kind,
                        req.element_id.clone(),
                        String::new(),
                    ));
                Ok(DesktopActionReceipt {
                    app_id: req.app_id.clone(),
                    action_kind: req.action_kind,
                    element_id: req.element_id.clone(),
                    idempotency_key: req.idempotency_key.clone(),
                    executed: true,
                    frontmost_app_verified: req.app_id.clone(),
                    chars_typed: 0,
                })
            }
            DesktopActionKind::Click => {
                let front = self.active_frontmost_app()?;
                if front != req.app_id {
                    return Err(DesktopError::FocusChangedAbort {
                        expected: req.app_id.clone(),
                        actual: front,
                    });
                }
                self.recorded_actions
                    .lock()
                    .expect("actions poisoned")
                    .push((
                        req.app_id.clone(),
                        req.action_kind,
                        req.element_id.clone(),
                        String::new(),
                    ));
                Ok(DesktopActionReceipt {
                    app_id: req.app_id.clone(),
                    action_kind: req.action_kind,
                    element_id: req.element_id.clone(),
                    idempotency_key: req.idempotency_key.clone(),
                    executed: true,
                    frontmost_app_verified: front,
                    chars_typed: 0,
                })
            }
            DesktopActionKind::TypeText => {
                let typed = type_text_with_focus_guard(
                    &req.app_id,
                    &req.text,
                    &self.revoked,
                    || self.active_frontmost_app(),
                    |ch| {
                        self.typed_chars
                            .lock()
                            .expect("typed chars poisoned")
                            .push(ch);
                        Ok(())
                    },
                )?;
                self.recorded_actions
                    .lock()
                    .expect("actions poisoned")
                    .push((
                        req.app_id.clone(),
                        req.action_kind,
                        req.element_id.clone(),
                        req.text.clone(),
                    ));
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
        if self.revoked.load(Ordering::SeqCst) {
            return Err(DesktopError::KillSwitchRevoked);
        }
        let mut queue = self
            .frontmost_queue
            .lock()
            .expect("frontmost queue poisoned");
        if let Some(next) = queue.pop_front() {
            *self.current_frontmost.lock().expect("frontmost poisoned") = next.clone();
            return Ok(next);
        }
        Ok(self
            .current_frontmost
            .lock()
            .expect("frontmost poisoned")
            .clone())
    }
}

pub fn tree_contains_element(
    nodes: &[seraph_protocol::edge::AccessibilityNode],
    element_id: &str,
) -> bool {
    for node in nodes {
        if node.element_id == element_id {
            return true;
        }
        if tree_contains_element(&node.children, element_id) {
            return true;
        }
    }
    false
}

/// Platform capability diagnostic payload (never triggers real OS input).
#[derive(Debug, Clone, serde::Serialize, serde::Deserialize, PartialEq, Eq)]
pub struct DesktopDriverDiagnostic {
    pub platform: String,
    pub driver_kind: String,
    pub opt_in_enabled: bool,
    pub permission_granted: bool,
    pub available: bool,
    pub reason: Option<String>,
}

pub fn native_desktop_driver_diagnostic(opt_in_enabled: bool) -> DesktopDriverDiagnostic {
    #[cfg(target_os = "macos")]
    {
        let trusted = crate::ax_macos::is_accessibility_trusted();
        let available = opt_in_enabled && trusted;
        let reason = if !opt_in_enabled {
            Some("opt_in_disabled".to_string())
        } else if !trusted {
            Some("tcc_permission_denied".to_string())
        } else {
            None
        };
        DesktopDriverDiagnostic {
            platform: "macos".to_string(),
            driver_kind: "ax_macos".to_string(),
            opt_in_enabled,
            permission_granted: trusted,
            available,
            reason,
        }
    }
    #[cfg(target_os = "linux")]
    {
        let bus_ready = crate::atspi_linux::is_atspi_bus_available();
        let available = opt_in_enabled && bus_ready;
        let reason = if !opt_in_enabled {
            Some("opt_in_disabled".to_string())
        } else if !bus_ready {
            Some("adapter_unavailable".to_string())
        } else {
            None
        };
        DesktopDriverDiagnostic {
            platform: "linux".to_string(),
            driver_kind: "atspi_linux".to_string(),
            opt_in_enabled,
            permission_granted: bus_ready,
            available,
            reason,
        }
    }
    #[cfg(not(any(target_os = "macos", target_os = "linux")))]
    {
        DesktopDriverDiagnostic {
            platform: std::env::consts::OS.to_string(),
            driver_kind: "unsupported".to_string(),
            opt_in_enabled,
            permission_granted: false,
            available: false,
            reason: Some("adapter_unavailable".to_string()),
        }
    }
}

#[cfg(test)]
mod tests {
    use seraph_protocol::edge::{AccessibilityNode, ElementBounds};

    use super::*;

    fn sample_tree() -> AccessibilityTree {
        AccessibilityTree {
            app_id: "com.example.notes".to_string(),
            window_title: "Scratchpad".to_string(),
            nodes: vec![
                AccessibilityNode {
                    element_id: "editor-1".to_string(),
                    role: "AXTextArea".to_string(),
                    label: "Body".to_string(),
                    enabled: true,
                    bounds: Some(ElementBounds {
                        x: 12.0,
                        y: 44.0,
                        width: 600.0,
                        height: 400.0,
                    }),
                    children: vec![],
                },
                AccessibilityNode {
                    element_id: "save-1".to_string(),
                    role: "AXButton".to_string(),
                    label: "Save".to_string(),
                    enabled: true,
                    bounds: Some(ElementBounds {
                        x: 520.0,
                        y: 460.0,
                        width: 90.0,
                        height: 28.0,
                    }),
                    children: vec![],
                },
            ],
        }
    }

    #[test]
    fn allowlist_and_sensitive_app_blocklist_enforced() {
        let policy = DesktopDriverPolicy::new(
            true,
            vec!["com.example.notes".to_string(), "1password".to_string()],
        );
        let driver = FakeDesktopDriver::new(policy, true, "com.example.notes");
        driver.insert_tree(sample_tree());

        // Non-allowlisted app refused.
        let err = driver.read_tree("com.apple.Terminal").unwrap_err();
        assert_eq!(err.code(), "app_not_allowlisted");

        // Sensitive app refused even if caller put it in allowlist.
        let sensitive = driver.read_tree("1password").unwrap_err();
        assert_eq!(sensitive.code(), "sensitive_app_blocked");

        // Allowlisted app succeeds with bounds preserved.
        let tree = driver.read_tree("com.example.notes").unwrap();
        assert_eq!(tree.nodes.len(), 2);
        assert_eq!(tree.nodes[0].bounds.unwrap().width, 600.0);
    }

    #[test]
    fn tcc_untrusted_and_opt_in_disabled_fail_closed() {
        let disabled = FakeDesktopDriver::new(
            DesktopDriverPolicy::new(false, vec!["com.example.notes".to_string()]),
            true,
            "com.example.notes",
        );
        disabled.insert_tree(sample_tree());
        assert_eq!(
            disabled.read_tree("com.example.notes").unwrap_err().code(),
            "adapter_unavailable"
        );

        let untrusted = FakeDesktopDriver::new(
            DesktopDriverPolicy::new(true, vec!["com.example.notes".to_string()]),
            false,
            "com.example.notes",
        );
        untrusted.insert_tree(sample_tree());
        assert_eq!(
            untrusted.read_tree("com.example.notes").unwrap_err().code(),
            "tcc_permission_denied"
        );
        let cmd = DesktopActionCmd {
            app_id: "com.example.notes".to_string(),
            action_kind: DesktopActionKind::Click,
            element_id: "save-1".to_string(),
            text: String::new(),
            idempotency_key: "k-tcc".to_string(),
            approval_token: None,
            approval_expires_at: None,
            destructive: false,
            screenshot_preview_sha256: None,
        };
        assert_eq!(
            untrusted.perform_action(&cmd).unwrap_err().code(),
            "tcc_permission_denied"
        );
    }

    #[test]
    fn focus_change_mid_typing_halts_immediately() {
        let policy = DesktopDriverPolicy::new(true, vec!["com.example.notes".to_string()]);
        let driver = FakeDesktopDriver::new(policy, true, "com.example.notes");
        driver.insert_tree(sample_tree());
        // Initial focus check + first 2 chars stay on com.example.notes; char 3 shifts to Terminal!
        driver.push_frontmost_sequence(vec![
            "com.example.notes".to_string(),
            "com.example.notes".to_string(),
            "com.example.notes".to_string(),
            "com.apple.Terminal".to_string(),
        ]);

        let cmd = DesktopActionCmd {
            app_id: "com.example.notes".to_string(),
            action_kind: DesktopActionKind::TypeText,
            element_id: "editor-1".to_string(),
            text: "secret-password".to_string(),
            idempotency_key: "k-focus-halt".to_string(),
            approval_token: None,
            approval_expires_at: None,
            destructive: false,
            screenshot_preview_sha256: None,
        };
        let err = driver.perform_action(&cmd).unwrap_err();
        assert_eq!(
            err,
            DesktopError::FocusChangedAbort {
                expected: "com.example.notes".to_string(),
                actual: "com.apple.Terminal".to_string(),
            }
        );
        assert_eq!(err.code(), "focus_changed_abort");
        // Strictly halted after 2 characters; remaining text was NEVER emitted.
        assert_eq!(driver.typed_text(), "se");
        assert!(driver.recorded_actions().is_empty());
    }

    #[test]
    fn rpc_dispatcher_serializes_tree_and_errors_cleanly() {
        let policy = DesktopDriverPolicy::new(true, vec!["com.example.notes".to_string()]);
        let driver = FakeDesktopDriver::new(policy, true, "com.example.notes");
        driver.insert_tree(sample_tree());

        let resp = dispatch_desktop_rpc(
            &driver,
            DesktopRpcRequest::ReadTree {
                app_id: "com.example.notes".to_string(),
            },
        );
        match resp {
            DesktopRpcResponse::Ok { result } => {
                let parsed: AccessibilityTree = serde_json::from_value(result).unwrap();
                assert_eq!(parsed.app_id, "com.example.notes");
                assert_eq!(parsed.nodes[1].role, "AXButton");
                assert_eq!(parsed.nodes[1].bounds.unwrap().x, 520.0);
            }
            DesktopRpcResponse::Error { .. } => panic!("expected ok response"),
        }

        driver.revoke();
        let revoked_resp = dispatch_desktop_rpc(
            &driver,
            DesktopRpcRequest::ReadTree {
                app_id: "com.example.notes".to_string(),
            },
        );
        match revoked_resp {
            DesktopRpcResponse::Error { code, .. } => assert_eq!(code, "kill_switch_revoked"),
            DesktopRpcResponse::Ok { .. } => panic!("expected revoked error"),
        }
    }

    fn approved_cmd(
        action_kind: DesktopActionKind,
        element_id: &str,
        text: &str,
        idempotency_key: &str,
        token: Option<String>,
        expires_at: Option<f64>,
    ) -> DesktopActionCmd {
        DesktopActionCmd {
            app_id: "com.example.notes".to_string(),
            action_kind,
            element_id: element_id.to_string(),
            text: text.to_string(),
            idempotency_key: idempotency_key.to_string(),
            approval_token: token,
            approval_expires_at: expires_at,
            destructive: false,
            screenshot_preview_sha256: None,
        }
    }

    #[test]
    fn rpc_dispatcher_enforces_approval_token_expiry_and_replay_guard() {
        let policy = DesktopDriverPolicy::new(true, vec!["com.example.notes".to_string()]);
        let driver = FakeDesktopDriver::new(policy, true, "com.example.notes");
        driver.insert_tree(sample_tree());
        let guard = IdempotencyReplayGuard::default();
        let now = 1_800_000_000.0;
        let valid_token = "a".repeat(64);

        // Missing token rejected (and must NOT burn the idempotency_key).
        let missing_tok = dispatch_desktop_rpc_at(
            &driver,
            DesktopRpcRequest::PerformAction(approved_cmd(
                DesktopActionKind::Click,
                "save-1",
                "",
                "k-reuse-after-reject",
                None,
                Some(now + 60.0),
            )),
            &guard,
            now,
        );
        assert!(matches!(
            missing_tok,
            DesktopRpcResponse::Error { ref code, ref message }
                if code == "invalid_command" && message.contains("missing_approval_token")
        ));

        // Malformed tokens rejected (short, uppercase hex, non-hex).
        for bad_tok in ["abc".to_string(), "A".repeat(64), "g".repeat(64)] {
            let bad = dispatch_desktop_rpc_at(
                &driver,
                DesktopRpcRequest::PerformAction(approved_cmd(
                    DesktopActionKind::TypeText,
                    "editor-1",
                    "hi",
                    "k-reuse-after-reject",
                    Some(bad_tok),
                    Some(now + 60.0),
                )),
                &guard,
                now,
            );
            assert!(matches!(
                bad,
                DesktopRpcResponse::Error { ref code, ref message }
                    if code == "invalid_command" && message.contains("invalid_approval_token")
            ));
        }

        // Missing expiry rejected.
        let missing_exp = dispatch_desktop_rpc_at(
            &driver,
            DesktopRpcRequest::PerformAction(approved_cmd(
                DesktopActionKind::Focus,
                "editor-1",
                "",
                "k-reuse-after-reject",
                Some(valid_token.clone()),
                None,
            )),
            &guard,
            now,
        );
        assert!(matches!(
            missing_exp,
            DesktopRpcResponse::Error { ref code, ref message }
                if code == "invalid_command" && message.contains("missing_approval_expires_at")
        ));

        // Expired token rejected (both strictly past and equal to `now`).
        for exp in [now - 1.0, now] {
            let expired = dispatch_desktop_rpc_at(
                &driver,
                DesktopRpcRequest::PerformAction(approved_cmd(
                    DesktopActionKind::Click,
                    "save-1",
                    "",
                    "k-reuse-after-reject",
                    Some(valid_token.clone()),
                    Some(exp),
                )),
                &guard,
                now,
            );
            assert!(matches!(
                expired,
                DesktopRpcResponse::Error { ref code, ref message }
                    if code == "invalid_command" && message.contains("approval_token_expired")
            ));
        }
        assert!(driver.recorded_actions().is_empty());

        // Valid approval with the same idempotency_key succeeds now.
        let ok = dispatch_desktop_rpc_at(
            &driver,
            DesktopRpcRequest::PerformAction(approved_cmd(
                DesktopActionKind::Click,
                "save-1",
                "",
                "k-reuse-after-reject",
                Some(valid_token.clone()),
                Some(now + 30.0),
            )),
            &guard,
            now,
        );
        assert!(matches!(ok, DesktopRpcResponse::Ok { .. }));
        assert_eq!(driver.recorded_actions().len(), 1);

        // Replaying the same idempotency_key is refused with duplicate_idempotency_key.
        let replay = dispatch_desktop_rpc_at(
            &driver,
            DesktopRpcRequest::PerformAction(approved_cmd(
                DesktopActionKind::Click,
                "save-1",
                "",
                "k-reuse-after-reject",
                Some(valid_token),
                Some(now + 30.0),
            )),
            &guard,
            now,
        );
        assert!(matches!(
            replay,
            DesktopRpcResponse::Error { ref code, ref message }
                if code == "invalid_command" && message.contains("duplicate_idempotency_key")
        ));
        assert_eq!(driver.recorded_actions().len(), 1);
    }

    #[test]
    fn replay_guard_fails_closed_at_capacity_and_prunes_expired_entries() {
        let guard = IdempotencyReplayGuard::default();
        let now = 1_800_000_000.0;
        let exp = now + 60.0;
        for i in 0..MAX_REPLAY_GUARD_ENTRIES {
            guard.check_and_record(&format!("k-{i}"), exp, now).unwrap();
        }
        // Key 0 is still blocked while at capacity.
        let dup = guard.check_and_record("k-0", exp, now).unwrap_err();
        assert_eq!(dup.code(), "invalid_command");
        assert!(dup.to_string().contains("duplicate_idempotency_key"));

        // Inserting key 512 while all 512 are unexpired MUST fail closed (no live eviction).
        let full = guard.check_and_record("k-512", exp, now).unwrap_err();
        assert_eq!(full.code(), "invalid_command");
        assert!(full.to_string().contains("replay_guard_full"));
        // k-0 and k-1 remain protected.
        assert!(guard.check_and_record("k-0", exp, now).is_err());
        assert!(guard.check_and_record("k-1", exp, now).is_err());

        // Once the clock advances past `exp`, expired entries prune and free capacity.
        let later = exp + 1.0;
        guard
            .check_and_record("k-512", later + 60.0, later)
            .unwrap();
        // And k-0 can be used again after expiry pruning.
        guard.check_and_record("k-0", later + 60.0, later).unwrap();
    }

    #[test]
    fn policy_rejections_do_not_consume_replay_guard_capacity() {
        let policy = DesktopDriverPolicy::new(true, vec!["com.example.notes".to_string()]);
        let driver = FakeDesktopDriver::new(policy, true, "com.example.notes");
        driver.insert_tree(sample_tree());
        let guard = IdempotencyReplayGuard::new(1);
        let now = 1_800_000_000.0;
        let tok = "a".repeat(64);

        let mut disallowed = approved_cmd(
            DesktopActionKind::Click,
            "save-1",
            "",
            "probe-key",
            Some(tok.clone()),
            Some(now + 60.0),
        );
        disallowed.app_id = "com.apple.Terminal".to_string();
        let resp = dispatch_desktop_rpc_at(
            &driver,
            DesktopRpcRequest::PerformAction(disallowed),
            &guard,
            now,
        );
        assert!(matches!(
            resp,
            DesktopRpcResponse::Error { ref code, .. } if code == "app_not_allowlisted"
        ));

        // The single replay-guard slot must still be free for a real allowlisted action.
        let ok = dispatch_desktop_rpc_at(
            &driver,
            DesktopRpcRequest::PerformAction(approved_cmd(
                DesktopActionKind::Click,
                "save-1",
                "",
                "real-key",
                Some(tok),
                Some(now + 60.0),
            )),
            &guard,
            now,
        );
        assert!(matches!(ok, DesktopRpcResponse::Ok { .. }));
    }

    #[test]
    fn kill_switch_revoked_keeps_idempotency_key_reserved() {
        let policy = DesktopDriverPolicy::new(true, vec!["com.example.notes".to_string()]);
        let driver = FakeDesktopDriver::new(policy, true, "com.example.notes");
        driver.insert_tree(sample_tree());
        driver.revoke();
        let guard = IdempotencyReplayGuard::default();
        let now = 1_800_000_000.0;
        let tok = "a".repeat(64);

        let revoked_resp = dispatch_desktop_rpc_at(
            &driver,
            DesktopRpcRequest::PerformAction(approved_cmd(
                DesktopActionKind::TypeText,
                "editor-1",
                "hello",
                "revoked-key",
                Some(tok.clone()),
                Some(now + 60.0),
            )),
            &guard,
            now,
        );
        assert!(matches!(
            revoked_resp,
            DesktopRpcResponse::Error { ref code, .. } if code == "kill_switch_revoked"
        ));

        // Even after resetting the kill-switch, retrying the same key MUST fail as duplicate
        // because KillSwitchRevoked can fire after partial typing or post-AXPress.
        driver.reset_revoke();
        let retry_resp = dispatch_desktop_rpc_at(
            &driver,
            DesktopRpcRequest::PerformAction(approved_cmd(
                DesktopActionKind::TypeText,
                "editor-1",
                "hello",
                "revoked-key",
                Some(tok),
                Some(now + 60.0),
            )),
            &guard,
            now,
        );
        assert!(matches!(
            retry_resp,
            DesktopRpcResponse::Error { ref code, ref message }
                if code == "invalid_command" && message.contains("duplicate_idempotency_key")
        ));
        assert!(driver.typed_text().is_empty());
    }
}
