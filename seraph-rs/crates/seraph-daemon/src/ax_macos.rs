//! Real macOS Accessibility driver via Apple `ApplicationServices` (`AXUIElement`) and
//! `CoreGraphics` (`CGEvent`) FFI (#1315).
//!
//! Fail-closed invariants:
//! - Disabled by default (`opt_in_enabled: false`) until explicitly enabled.
//! - Calls `AXIsProcessTrusted()` before any AX/CGEvent operation; refuses with
//!   `DesktopError::TccPermissionDenied` when TCC Accessibility trust is absent.
//! - Verifies `CFGetTypeID` against `AXValueGetTypeID()` and finite coordinates before decoding
//!   `CGPoint`/`CGSize` bounds.
//! - Enforces sensitive-app blocklist (including bundle IDs), explicit app allowlist, and instant
//!   kill-switch re-checked before and after every AX mutation and subprocess lookup.
//! - Verifies `req.element_id` exists and holds keyboard focus (`AXFocused == true`) before
//!   emitting any keystroke during `TypeText`.
//! - Re-verifies frontmost focus via native in-process `AXUIElementCreateSystemWide()` ->
//!   `AXFocusedApplication` -> `AXUIElementGetPid` BEFORE every keystroke during `TypeText`,
//!   halting immediately with `DesktopError::FocusChangedAbort` if focus shifts (zero subprocess
//!   spawns per character).

#![cfg(target_os = "macos")]

use std::ffi::{CStr, c_char, c_void};
use std::ptr;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};

use seraph_protocol::edge::{
    AccessibilityNode, AccessibilityTree, DesktopActionCmd, DesktopActionKind,
    DesktopActionReceipt, ElementBounds,
};

use crate::desktop_accessibility::{
    DesktopAccessibilityDriver, DesktopDriverPolicy, DesktopError, type_text_with_focus_guard,
    validate_action_cmd,
};

type CFTypeRef = *const c_void;
type CFStringRef = *const c_void;
type CFArrayRef = *const c_void;
type CFBooleanRef = *const c_void;
type AXUIElementRef = *const c_void;
type AXValueRef = *const c_void;
type CGEventRef = *mut c_void;
type CGEventSourceRef = *const c_void;
type CFIndex = isize;
type CFTypeID = usize;
type ObjCId = *mut c_void;
type ObjCClass = *mut c_void;
type ObjCSel = *const c_void;

const K_CF_STRING_ENCODING_UTF8: u32 = 0x0800_0100;
const K_AX_VALUE_CGPOINT_TYPE: u32 = 1;
const K_AX_VALUE_CGSIZE_TYPE: u32 = 2;
const K_AX_ERROR_SUCCESS: i32 = 0;

const MAX_TREE_DEPTH: usize = 6;
const MAX_TREE_NODES: usize = 256;

#[repr(C)]
#[derive(Debug, Clone, Copy, Default)]
struct CGPoint {
    x: f64,
    y: f64,
}

#[repr(C)]
#[derive(Debug, Clone, Copy, Default)]
struct CGSize {
    width: f64,
    height: f64,
}

#[link(name = "ApplicationServices", kind = "framework")]
unsafe extern "C" {
    fn AXIsProcessTrusted() -> bool;
    fn AXUIElementCreateSystemWide() -> AXUIElementRef;
    fn AXUIElementCreateApplication(pid: i32) -> AXUIElementRef;
    fn AXUIElementGetPid(element: AXUIElementRef, pid: *mut i32) -> i32;
    fn AXUIElementCopyAttributeValue(
        element: AXUIElementRef,
        attribute: CFStringRef,
        value: *mut CFTypeRef,
    ) -> i32;
    fn AXUIElementPerformAction(element: AXUIElementRef, action: CFStringRef) -> i32;
    fn AXUIElementSetAttributeValue(
        element: AXUIElementRef,
        attribute: CFStringRef,
        value: CFTypeRef,
    ) -> i32;
    fn AXValueGetTypeID() -> CFTypeID;
    fn AXValueGetValue(value: AXValueRef, value_type: u32, value_ptr: *mut c_void) -> bool;
}

#[link(name = "CoreFoundation", kind = "framework")]
unsafe extern "C" {
    static kCFBooleanTrue: CFBooleanRef;
    fn CFRelease(cf: CFTypeRef);
    fn CFRetain(cf: CFTypeRef) -> CFTypeRef;
    fn CFGetTypeID(cf: CFTypeRef) -> CFTypeID;
    fn CFStringGetTypeID() -> CFTypeID;
    fn CFArrayGetTypeID() -> CFTypeID;
    fn CFBooleanGetTypeID() -> CFTypeID;
    fn CFStringCreateWithBytes(
        alloc: CFTypeRef,
        bytes: *const u8,
        num_bytes: CFIndex,
        encoding: u32,
        is_external_representation: bool,
    ) -> CFStringRef;
    fn CFStringGetLength(the_string: CFStringRef) -> CFIndex;
    fn CFStringGetMaximumSizeForEncoding(length: CFIndex, encoding: u32) -> CFIndex;
    fn CFStringGetCString(
        the_string: CFStringRef,
        buffer: *mut c_char,
        buffer_size: CFIndex,
        encoding: u32,
    ) -> bool;
    fn CFArrayGetCount(the_array: CFArrayRef) -> CFIndex;
    fn CFArrayGetValueAtIndex(the_array: CFArrayRef, idx: CFIndex) -> CFTypeRef;
    fn CFBooleanGetValue(boolean: CFBooleanRef) -> bool;
}

#[link(name = "CoreGraphics", kind = "framework")]
unsafe extern "C" {
    fn CGEventCreateKeyboardEvent(
        source: CGEventSourceRef,
        virtual_key: u16,
        key_down: bool,
    ) -> CGEventRef;
    fn CGEventKeyboardSetUnicodeString(
        event: CGEventRef,
        string_length: usize,
        unicode_string: *const u16,
    );
    fn CGEventPostToPid(pid: i32, event: CGEventRef);
}

#[link(name = "AppKit", kind = "framework")]
unsafe extern "C" {}

#[link(name = "objc", kind = "dylib")]
unsafe extern "C" {
    fn objc_getClass(name: *const c_char) -> ObjCClass;
    fn sel_registerName(name: *const c_char) -> ObjCSel;
    fn objc_msgSend();
    fn objc_autoreleasePoolPush() -> *mut c_void;
    fn objc_autoreleasePoolPop(pool: *mut c_void);
}

/// RAII Objective-C autorelease pool for worker-thread AppKit lookups.
struct AutoreleasePool(*mut c_void);

impl AutoreleasePool {
    fn new() -> Self {
        // SAFETY: Balances with `objc_autoreleasePoolPop` in `Drop` on the same thread.
        Self(unsafe { objc_autoreleasePoolPush() })
    }
}

impl Drop for AutoreleasePool {
    fn drop(&mut self) {
        if !self.0.is_null() {
            // SAFETY: Pops the exact pool token pushed by `AutoreleasePool::new`.
            unsafe { objc_autoreleasePoolPop(self.0) };
        }
    }
}

#[inline]
unsafe fn msg_send_0_id(target: ObjCId, sel: ObjCSel) -> ObjCId {
    let f: unsafe extern "C" fn(ObjCId, ObjCSel) -> ObjCId =
        unsafe { std::mem::transmute(objc_msgSend as *const ()) };
    unsafe { f(target, sel) }
}

#[inline]
unsafe fn msg_send_1_cf_array(target: ObjCId, sel: ObjCSel, arg: CFStringRef) -> CFArrayRef {
    let f: unsafe extern "C" fn(ObjCId, ObjCSel, CFStringRef) -> CFArrayRef =
        unsafe { std::mem::transmute(objc_msgSend as *const ()) };
    unsafe { f(target, sel, arg) }
}

#[inline]
unsafe fn msg_send_0_i32(target: ObjCId, sel: ObjCSel) -> i32 {
    let f: unsafe extern "C" fn(ObjCId, ObjCSel) -> i32 =
        unsafe { std::mem::transmute(objc_msgSend as *const ()) };
    unsafe { f(target, sel) }
}

#[inline]
unsafe fn msg_send_0_i8(target: ObjCId, sel: ObjCSel) -> i8 {
    let f: unsafe extern "C" fn(ObjCId, ObjCSel) -> i8 =
        unsafe { std::mem::transmute(objc_msgSend as *const ()) };
    unsafe { f(target, sel) }
}

/// RAII wrapper owning a CoreFoundation / AXUIElement reference.
struct CfOwned(CFTypeRef);

impl CfOwned {
    fn from_owned(raw: CFTypeRef) -> Option<Self> {
        if raw.is_null() {
            None
        } else {
            Some(Self(raw))
        }
    }

    fn from_borrowed(raw: CFTypeRef) -> Option<Self> {
        if raw.is_null() {
            None
        } else {
            // SAFETY: `raw` is a non-null CoreFoundation object borrowed from a parent collection.
            unsafe {
                CFRetain(raw);
            }
            Some(Self(raw))
        }
    }

    fn as_ptr(&self) -> CFTypeRef {
        self.0
    }
}

impl Drop for CfOwned {
    fn drop(&mut self) {
        if !self.0.is_null() {
            // SAFETY: `self.0` is an owned CoreFoundation reference retained for this wrapper.
            unsafe {
                CFRelease(self.0);
            }
        }
    }
}

fn cf_string(text: &str) -> Option<CfOwned> {
    let bytes = text.as_bytes();
    // SAFETY: Passing valid UTF-8 byte slice pointer and exact byte length to CoreFoundation.
    let raw = unsafe {
        CFStringCreateWithBytes(
            ptr::null(),
            bytes.as_ptr(),
            bytes.len() as CFIndex,
            K_CF_STRING_ENCODING_UTF8,
            false,
        )
    };
    CfOwned::from_owned(raw)
}

fn cf_to_string(value: CFTypeRef) -> Option<String> {
    if value.is_null() {
        return None;
    }
    // SAFETY: `value` is non-null; verify its runtime CFTypeID matches CFString before reading.
    unsafe {
        if CFGetTypeID(value) != CFStringGetTypeID() {
            return None;
        }
        let len = CFStringGetLength(value);
        let max_size =
            CFStringGetMaximumSizeForEncoding(len, K_CF_STRING_ENCODING_UTF8).checked_add(1)?;
        if max_size <= 0 || max_size > 65_536 {
            return None;
        }
        let mut buf = vec![0u8; max_size as usize];
        let ok = CFStringGetCString(
            value,
            buf.as_mut_ptr().cast::<c_char>(),
            max_size,
            K_CF_STRING_ENCODING_UTF8,
        );
        if !ok {
            return None;
        }
        CStr::from_ptr(buf.as_ptr().cast::<c_char>())
            .to_str()
            .ok()
            .map(ToOwned::to_owned)
    }
}

fn cf_to_bool(value: CFTypeRef) -> Option<bool> {
    if value.is_null() {
        return None;
    }
    // SAFETY: `value` is non-null; verify its runtime CFTypeID matches CFBoolean before reading.
    unsafe {
        if CFGetTypeID(value) != CFBooleanGetTypeID() {
            return None;
        }
        Some(CFBooleanGetValue(value))
    }
}

fn ax_copy_attr(element: AXUIElementRef, attr_name: &str) -> Option<CfOwned> {
    let attr = cf_string(attr_name)?;
    let mut out: CFTypeRef = ptr::null();
    // SAFETY: `element` and `attr` are valid CoreFoundation references; `out` receives owned ref on success.
    let err = unsafe { AXUIElementCopyAttributeValue(element, attr.as_ptr(), &mut out) };
    if err != K_AX_ERROR_SUCCESS {
        return None;
    }
    CfOwned::from_owned(out)
}

fn ax_bounds(element: AXUIElementRef) -> Option<ElementBounds> {
    let pos_val = ax_copy_attr(element, "AXPosition")?;
    let size_val = ax_copy_attr(element, "AXSize")?;
    let mut pt = CGPoint::default();
    let mut sz = CGSize::default();
    // SAFETY: Verify both CFTypeRef values have runtime type AXValue before calling AXValueGetValue.
    let (ok_pos, ok_size) = unsafe {
        let ax_value_type = AXValueGetTypeID();
        if CFGetTypeID(pos_val.as_ptr()) != ax_value_type
            || CFGetTypeID(size_val.as_ptr()) != ax_value_type
        {
            return None;
        }
        let ok_p = AXValueGetValue(
            pos_val.as_ptr(),
            K_AX_VALUE_CGPOINT_TYPE,
            ptr::addr_of_mut!(pt).cast::<c_void>(),
        );
        let ok_s = AXValueGetValue(
            size_val.as_ptr(),
            K_AX_VALUE_CGSIZE_TYPE,
            ptr::addr_of_mut!(sz).cast::<c_void>(),
        );
        (ok_p, ok_s)
    };
    if ok_pos
        && ok_size
        && pt.x.is_finite()
        && pt.y.is_finite()
        && sz.width.is_finite()
        && sz.height.is_finite()
        && sz.width >= 0.0
        && sz.height >= 0.0
    {
        Some(ElementBounds {
            x: pt.x,
            y: pt.y,
            width: sz.width,
            height: sz.height,
        })
    } else {
        None
    }
}

fn ax_children(element: AXUIElementRef) -> Vec<CfOwned> {
    let Some(arr) = ax_copy_attr(element, "AXChildren") else {
        return Vec::new();
    };
    // SAFETY: Check CFArray runtime type before indexing; retain each borrowed element.
    unsafe {
        if CFGetTypeID(arr.as_ptr()) != CFArrayGetTypeID() {
            return Vec::new();
        }
        let count = CFArrayGetCount(arr.as_ptr()).clamp(0, 64);
        let mut out = Vec::with_capacity(count as usize);
        for idx in 0..count {
            let item = CFArrayGetValueAtIndex(arr.as_ptr(), idx);
            if let Some(owned) = CfOwned::from_borrowed(item) {
                out.push(owned);
            }
        }
        out
    }
}

fn validated_ax_identifier(element: AXUIElementRef, fallback: &str) -> String {
    ax_copy_attr(element, "AXIdentifier")
        .and_then(|v| cf_to_string(v.as_ptr()))
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty() && s.len() <= 128 && !s.chars().any(|c| c.is_control()))
        .unwrap_or_else(|| fallback.to_string())
}

fn walk_ax_node(
    element: AXUIElementRef,
    path_id: &str,
    depth: usize,
    budget: &mut usize,
) -> Option<AccessibilityNode> {
    if depth > MAX_TREE_DEPTH || *budget == 0 {
        return None;
    }
    *budget -= 1;

    let identifier = validated_ax_identifier(element, path_id);
    let role = ax_copy_attr(element, "AXRole")
        .and_then(|v| cf_to_string(v.as_ptr()))
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "AXUnknown".to_string());

    let label = ax_copy_attr(element, "AXTitle")
        .and_then(|v| cf_to_string(v.as_ptr()))
        .filter(|s| !s.is_empty())
        .or_else(|| {
            ax_copy_attr(element, "AXDescription").and_then(|v| cf_to_string(v.as_ptr()))
        })
        .unwrap_or_default()
        .chars()
        .take(256)
        .collect();

    let enabled = ax_copy_attr(element, "AXEnabled")
        .and_then(|v| cf_to_bool(v.as_ptr()))
        .unwrap_or(true);
    let bounds = ax_bounds(element);

    let mut children = Vec::new();
    if depth < MAX_TREE_DEPTH && *budget > 0 {
        for (idx, child) in ax_children(element).into_iter().enumerate() {
            if *budget == 0 {
                break;
            }
            let child_path = format!("{path_id}.{idx}");
            if let Some(node) = walk_ax_node(child.as_ptr(), &child_path, depth + 1, budget) {
                children.push(node);
            }
        }
    }

    Some(AccessibilityNode {
        element_id: identifier,
        role,
        label,
        enabled,
        bounds,
        children,
    })
}

fn find_ax_element(
    element: AXUIElementRef,
    path_id: &str,
    target_id: &str,
    depth: usize,
    budget: &mut usize,
) -> Option<CfOwned> {
    if depth > MAX_TREE_DEPTH || *budget == 0 {
        return None;
    }
    *budget -= 1;

    let identifier = validated_ax_identifier(element, path_id);
    if identifier == target_id || path_id == target_id {
        return CfOwned::from_borrowed(element);
    }

    if depth < MAX_TREE_DEPTH {
        for (idx, child) in ax_children(element).into_iter().enumerate() {
            if *budget == 0 {
                break;
            }
            let child_path = format!("{path_id}.{idx}");
            if let Some(found) =
                find_ax_element(child.as_ptr(), &child_path, target_id, depth + 1, budget)
            {
                return Some(found);
            }
        }
    }
    None
}

/// Pure in-process native FFI query for the currently focused application PID (zero subprocesses).
fn focused_ax_application_pid() -> Result<i32, DesktopError> {
    // SAFETY: `AXUIElementCreateSystemWide` returns an owned AXUIElementRef; `CfOwned` releases it.
    let sys = CfOwned::from_owned(unsafe { AXUIElementCreateSystemWide() }).ok_or_else(|| {
        DesktopError::DriverFailure("AXUIElementCreateSystemWide returned null".to_string())
    })?;
    let focused_app = ax_copy_attr(sys.as_ptr(), "AXFocusedApplication").ok_or_else(|| {
        DesktopError::DriverFailure("AXFocusedApplication attribute unavailable".to_string())
    })?;
    let mut pid: i32 = 0;
    // SAFETY: `focused_app` is an owned AXUIElementRef and `pid` is a valid out-pointer.
    let err = unsafe { AXUIElementGetPid(focused_app.as_ptr(), &mut pid) };
    if err != K_AX_ERROR_SUCCESS || pid <= 0 {
        return Err(DesktopError::DriverFailure(format!(
            "AXUIElementGetPid failed with code {err}"
        )));
    }
    Ok(pid)
}

fn post_unicode_char(target_pid: i32, ch: char) -> Result<(), DesktopError> {
    if target_pid <= 0 {
        return Err(DesktopError::DriverFailure(
            "invalid target_pid for CGEventPostToPid".to_string(),
        ));
    }
    let mut utf16 = [0u16; 2];
    let encoded = ch.encode_utf16(&mut utf16);
    // SAFETY: CoreGraphics creates owned keyboard events; we set valid UTF-16 buffer,
    // post strictly to the verified `target_pid` (never global HID tap), and release.
    unsafe {
        let down = CGEventCreateKeyboardEvent(ptr::null(), 0, true);
        if down.is_null() {
            return Err(DesktopError::DriverFailure(
                "CGEventCreateKeyboardEvent(down) returned null".to_string(),
            ));
        }
        let down_guard = CfOwned::from_owned(down.cast::<c_void>());
        CGEventKeyboardSetUnicodeString(down, encoded.len(), encoded.as_ptr());
        CGEventPostToPid(target_pid, down);
        drop(down_guard);

        let up = CGEventCreateKeyboardEvent(ptr::null(), 0, false);
        if up.is_null() {
            return Err(DesktopError::DriverFailure(
                "CGEventCreateKeyboardEvent(up) returned null".to_string(),
            ));
        }
        let up_guard = CfOwned::from_owned(up.cast::<c_void>());
        CGEventKeyboardSetUnicodeString(up, encoded.len(), encoded.as_ptr());
        CGEventPostToPid(target_pid, up);
        drop(up_guard);
    }
    Ok(())
}

/// Safe wrapper over `AXIsProcessTrusted()` (read-only TCC check; never prompts or injects input).
pub fn is_accessibility_trusted() -> bool {
    // SAFETY: `AXIsProcessTrusted` is a pure read-only TCC status query in ApplicationServices.
    unsafe { AXIsProcessTrusted() }
}

/// Pure in-process `NSWorkspace.sharedWorkspace.frontmostApplication.bundleIdentifier` lookup.
fn query_frontmost_bundle_id() -> Result<String, DesktopError> {
    let _pool = AutoreleasePool::new();
    // SAFETY: Standard AppKit `NSWorkspace` / `NSRunningApplication` selectors via ObjC runtime.
    let bundle_id = unsafe {
        let ws_cls = objc_getClass(c"NSWorkspace".as_ptr());
        if ws_cls.is_null() {
            return Err(DesktopError::DriverFailure(
                "NSWorkspace class unavailable".to_string(),
            ));
        }
        let ws = msg_send_0_id(ws_cls, sel_registerName(c"sharedWorkspace".as_ptr()));
        if ws.is_null() {
            return Err(DesktopError::DriverFailure(
                "NSWorkspace.sharedWorkspace returned nil".to_string(),
            ));
        }
        let app = msg_send_0_id(ws, sel_registerName(c"frontmostApplication".as_ptr()));
        if app.is_null() {
            return Err(DesktopError::DriverFailure(
                "no frontmost NSRunningApplication".to_string(),
            ));
        }
        let ns_bundle_id = msg_send_0_id(app, sel_registerName(c"bundleIdentifier".as_ptr()));
        cf_to_string(ns_bundle_id.cast_const())
    };
    match bundle_id.filter(|s| !s.is_empty()) {
        Some(id) => Ok(id),
        None => Err(DesktopError::DriverFailure(
            "frontmost application has no bundle identifier".to_string(),
        )),
    }
}

/// Pure in-process `NSRunningApplication.runningApplicationsWithBundleIdentifier:` lookup.
fn resolve_bundle_pid(app_id: &str) -> Result<i32, DesktopError> {
    let _pool = AutoreleasePool::new();
    let cf_bundle_id =
        cf_string(app_id).ok_or_else(|| DesktopError::AppNotFound(app_id.to_string()))?;
    // SAFETY: Standard AppKit `NSRunningApplication` class/instance selectors; returned NSArray is
    // toll-free bridged to `CFArrayRef` and verified via `CFGetTypeID` before indexing.
    unsafe {
        let app_cls = objc_getClass(c"NSRunningApplication".as_ptr());
        if app_cls.is_null() {
            return Err(DesktopError::DriverFailure(
                "NSRunningApplication class unavailable".to_string(),
            ));
        }
        let apps = msg_send_1_cf_array(
            app_cls,
            sel_registerName(c"runningApplicationsWithBundleIdentifier:".as_ptr()),
            cf_bundle_id.as_ptr(),
        );
        if apps.is_null() || CFGetTypeID(apps) != CFArrayGetTypeID() {
            return Err(DesktopError::AppNotFound(app_id.to_string()));
        }
        let sel_terminated = sel_registerName(c"isTerminated".as_ptr());
        let sel_pid = sel_registerName(c"processIdentifier".as_ptr());
        let count = CFArrayGetCount(apps).max(0);
        for idx in 0..count {
            let item = CFArrayGetValueAtIndex(apps, idx).cast_mut();
            if item.is_null() {
                continue;
            }
            if msg_send_0_i8(item, sel_terminated) != 0 {
                continue;
            }
            let pid = msg_send_0_i32(item, sel_pid);
            if pid > 0 {
                return Ok(pid);
            }
        }
    }
    Err(DesktopError::AppNotFound(app_id.to_string()))
}

fn verify_and_focus_native_element(
    app_id: &str,
    element_id: &str,
    revoked: &AtomicBool,
) -> Result<i32, DesktopError> {
    if revoked.load(Ordering::SeqCst) {
        return Err(DesktopError::KillSwitchRevoked);
    }
    let pid = resolve_bundle_pid(app_id)?;
    if revoked.load(Ordering::SeqCst) {
        return Err(DesktopError::KillSwitchRevoked);
    }
    let current_pid = focused_ax_application_pid()?;
    if current_pid != pid {
        return Err(DesktopError::FocusChangedAbort {
            expected: app_id.to_string(),
            actual: format!("pid:{current_pid}"),
        });
    }
    // SAFETY: `pid` is a valid running process ID; returned AXUIElement is released via `CfOwned`.
    let app_ref = CfOwned::from_owned(unsafe { AXUIElementCreateApplication(pid) })
        .ok_or_else(|| DesktopError::AppNotFound(app_id.to_string()))?;
    let mut budget = MAX_TREE_NODES;
    let target = find_ax_element(app_ref.as_ptr(), "ax:0", element_id, 0, &mut budget)
        .ok_or_else(|| DesktopError::ElementNotFound(element_id.to_string()))?;
    if revoked.load(Ordering::SeqCst) {
        return Err(DesktopError::KillSwitchRevoked);
    }

    let already_focused = ax_copy_attr(target.as_ptr(), "AXFocused")
        .and_then(|v| cf_to_bool(v.as_ptr()))
        .unwrap_or(false);
    if !already_focused {
        let attr = cf_string("AXFocused")
            .ok_or_else(|| DesktopError::DriverFailure("CFString failed".to_string()))?;
        // SAFETY: `target`, `attr`, and `kCFBooleanTrue` are valid CoreFoundation objects.
        let err =
            unsafe { AXUIElementSetAttributeValue(target.as_ptr(), attr.as_ptr(), kCFBooleanTrue) };
        if err != K_AX_ERROR_SUCCESS {
            return Err(DesktopError::FocusChangedAbort {
                expected: format!("{app_id}:{element_id}"),
                actual: "unfocused_element".to_string(),
            });
        }
        let confirmed = ax_copy_attr(target.as_ptr(), "AXFocused")
            .and_then(|v| cf_to_bool(v.as_ptr()))
            .unwrap_or(false);
        if !confirmed {
            return Err(DesktopError::FocusChangedAbort {
                expected: format!("{app_id}:{element_id}"),
                actual: "unfocused_element".to_string(),
            });
        }
    }
    if revoked.load(Ordering::SeqCst) {
        return Err(DesktopError::KillSwitchRevoked);
    }
    Ok(pid)
}

type TrustChecker = Arc<dyn Fn() -> bool + Send + Sync>;
type FrontmostProvider = Arc<dyn Fn() -> Result<String, DesktopError> + Send + Sync>;
type KeystrokeEmitter = Arc<dyn Fn(char) -> Result<(), DesktopError> + Send + Sync>;
type PidKeystrokeEmitter = Arc<dyn Fn(i32, char) -> Result<(), DesktopError> + Send + Sync>;
type ElementFocusVerifier = Arc<dyn Fn(&str, &str) -> Result<Option<i32>, DesktopError> + Send + Sync>;

pub struct MacOsAccessibilityDriver {
    policy: DesktopDriverPolicy,
    revoked: Arc<AtomicBool>,
    trust_checker: TrustChecker,
    frontmost_provider: FrontmostProvider,
    keystroke_emitter: PidKeystrokeEmitter,
    element_focus_verifier: ElementFocusVerifier,
    use_native_pid_guard: bool,
}

impl MacOsAccessibilityDriver {
    pub fn new(policy: DesktopDriverPolicy) -> Self {
        let revoked = Arc::new(AtomicBool::new(false));
        let rev_clone = Arc::clone(&revoked);
        Self {
            policy,
            revoked,
            trust_checker: Arc::new(is_accessibility_trusted),
            frontmost_provider: Arc::new(query_frontmost_bundle_id),
            keystroke_emitter: Arc::new(post_unicode_char),
            element_focus_verifier: Arc::new(move |app_id, element_id| {
                verify_and_focus_native_element(app_id, element_id, &rev_clone).map(Some)
            }),
            use_native_pid_guard: true,
        }
    }

    /// Construct with injected TCC/frontmost/keystroke/element hooks for OS-free unit tests.
    pub fn with_hooks(
        policy: DesktopDriverPolicy,
        trust_checker: TrustChecker,
        frontmost_provider: FrontmostProvider,
        keystroke_emitter: KeystrokeEmitter,
    ) -> Self {
        Self::with_all_hooks(
            policy,
            trust_checker,
            frontmost_provider,
            keystroke_emitter,
            Arc::new(|_app_id, _element_id| Ok(None)),
        )
    }

    /// Construct with explicit element-focus verifier hook for testing `TypeText` element binding.
    pub fn with_all_hooks(
        policy: DesktopDriverPolicy,
        trust_checker: TrustChecker,
        frontmost_provider: FrontmostProvider,
        keystroke_emitter: KeystrokeEmitter,
        element_focus_verifier: ElementFocusVerifier,
    ) -> Self {
        Self {
            policy,
            revoked: Arc::new(AtomicBool::new(false)),
            trust_checker,
            frontmost_provider,
            keystroke_emitter: Arc::new(move |_pid, ch| keystroke_emitter(ch)),
            element_focus_verifier,
            use_native_pid_guard: false,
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

    fn require_trusted(&self) -> Result<(), DesktopError> {
        self.check_not_revoked()?;
        if !(self.trust_checker)() {
            return Err(DesktopError::TccPermissionDenied(
                "macOS Accessibility TCC permission (AXIsProcessTrusted) is not granted"
                    .to_string(),
            ));
        }
        Ok(())
    }

    fn perform_native_ax_focus_or_click(
        &self,
        req: &DesktopActionCmd,
    ) -> Result<DesktopActionReceipt, DesktopError> {
        self.check_not_revoked()?;
        let pid = resolve_bundle_pid(&req.app_id)?;
        self.check_not_revoked()?;
        // SAFETY: `pid` is a validated running process ID; returned AXUIElement is owned by us.
        let app_ref = CfOwned::from_owned(unsafe { AXUIElementCreateApplication(pid) })
            .ok_or_else(|| DesktopError::AppNotFound(req.app_id.clone()))?;
        let mut budget = MAX_TREE_NODES;
        let target = find_ax_element(app_ref.as_ptr(), "ax:0", &req.element_id, 0, &mut budget)
            .ok_or_else(|| DesktopError::ElementNotFound(req.element_id.clone()))?;
        self.check_not_revoked()?;

        match req.action_kind {
            DesktopActionKind::Focus => {
                let attr = cf_string("AXFocused")
                    .ok_or_else(|| DesktopError::DriverFailure("CFString failed".to_string()))?;
                self.check_not_revoked()?;
                // SAFETY: `target`, `attr`, and `kCFBooleanTrue` are valid CoreFoundation objects.
                let err = unsafe {
                    AXUIElementSetAttributeValue(target.as_ptr(), attr.as_ptr(), kCFBooleanTrue)
                };
                if err != K_AX_ERROR_SUCCESS {
                    let raise_act = cf_string("AXRaise").ok_or_else(|| {
                        DesktopError::DriverFailure("CFString failed".to_string())
                    })?;
                    self.check_not_revoked()?;
                    // SAFETY: Performing standard AXRaise action on owned target element.
                    let raise_err =
                        unsafe { AXUIElementPerformAction(target.as_ptr(), raise_act.as_ptr()) };
                    if raise_err != K_AX_ERROR_SUCCESS {
                        return Err(DesktopError::DriverFailure(format!(
                            "AX focus/raise failed with code {raise_err}"
                        )));
                    }
                }
            }
            DesktopActionKind::Click => {
                let front = self.active_frontmost_app()?;
                if front != req.app_id {
                    return Err(DesktopError::FocusChangedAbort {
                        expected: req.app_id.clone(),
                        actual: front,
                    });
                }
                let press_act = cf_string("AXPress")
                    .ok_or_else(|| DesktopError::DriverFailure("CFString failed".to_string()))?;
                self.check_not_revoked()?;
                // SAFETY: Performing standard AXPress action on owned target element.
                let err = unsafe { AXUIElementPerformAction(target.as_ptr(), press_act.as_ptr()) };
                if err != K_AX_ERROR_SUCCESS {
                    return Err(DesktopError::DriverFailure(format!(
                        "AXPress failed with code {err}"
                    )));
                }
            }
            _ => unreachable!("handled elsewhere"),
        }

        self.check_not_revoked()?;
        // Never fabricate frontmost_app_verified on error or revocation: propagate `?` strictly.
        let verified = self.active_frontmost_app()?;
        if verified != req.app_id {
            return Err(DesktopError::FocusChangedAbort {
                expected: req.app_id.clone(),
                actual: verified,
            });
        }
        Ok(DesktopActionReceipt {
            app_id: req.app_id.clone(),
            action_kind: req.action_kind,
            element_id: req.element_id.clone(),
            idempotency_key: req.idempotency_key.clone(),
            executed: true,
            frontmost_app_verified: verified,
            chars_typed: 0,
        })
    }
}

impl DesktopAccessibilityDriver for MacOsAccessibilityDriver {
    fn read_tree(&self, app_id: &str) -> Result<AccessibilityTree, DesktopError> {
        self.policy.check_app(app_id, &self.revoked)?;
        self.require_trusted()?;
        let pid = resolve_bundle_pid(app_id)?;
        self.check_not_revoked()?;
        // SAFETY: `pid` is a valid process ID; returned AXUIElement is released via `CfOwned`.
        let app_ref = CfOwned::from_owned(unsafe { AXUIElementCreateApplication(pid) })
            .ok_or_else(|| DesktopError::AppNotFound(app_id.to_string()))?;

        let window_title = ax_copy_attr(app_ref.as_ptr(), "AXFocusedWindow")
            .and_then(|win| ax_copy_attr(win.as_ptr(), "AXTitle"))
            .and_then(|title| cf_to_string(title.as_ptr()))
            .unwrap_or_default()
            .chars()
            .take(256)
            .collect();

        let mut budget = MAX_TREE_NODES;
        let mut nodes = Vec::new();
        for (idx, child) in ax_children(app_ref.as_ptr()).into_iter().enumerate() {
            self.check_not_revoked()?;
            if budget == 0 {
                break;
            }
            let path = format!("ax:{idx}");
            if let Some(node) = walk_ax_node(child.as_ptr(), &path, 0, &mut budget) {
                nodes.push(node);
            }
        }
        self.check_not_revoked()?;
        Ok(AccessibilityTree {
            app_id: app_id.to_string(),
            window_title,
            nodes,
        })
    }

    fn perform_action(&self, req: &DesktopActionCmd) -> Result<DesktopActionReceipt, DesktopError> {
        self.policy.check_app(&req.app_id, &self.revoked)?;
        validate_action_cmd(req)?;
        self.require_trusted()?;

        match req.action_kind {
            DesktopActionKind::ReadTree => unreachable!("rejected by validate_action_cmd"),
            DesktopActionKind::Focus | DesktopActionKind::Click => {
                self.perform_native_ax_focus_or_click(req)
            }
            DesktopActionKind::TypeText => {
                // Verify target element exists and holds keyboard focus BEFORE emitting keystrokes.
                let target_pid = (self.element_focus_verifier)(&req.app_id, &req.element_id)?;
                self.check_not_revoked()?;

                let emitter = Arc::clone(&self.keystroke_emitter);
                let typed = if self.use_native_pid_guard {
                    let expected_pid = target_pid.ok_or_else(|| {
                        DesktopError::AppNotFound(req.app_id.clone())
                    })?;
                    type_text_with_focus_guard(
                        &req.app_id,
                        &req.text,
                        &self.revoked,
                        || {
                            let active_pid = focused_ax_application_pid()?;
                            if active_pid == expected_pid {
                                Ok(req.app_id.clone())
                            } else {
                                Ok(format!("pid:{active_pid}"))
                            }
                        },
                        |ch| emitter(expected_pid, ch),
                    )?
                } else {
                    type_text_with_focus_guard(
                        &req.app_id,
                        &req.text,
                        &self.revoked,
                        || self.active_frontmost_app(),
                        |ch| emitter(target_pid.unwrap_or(0), ch),
                    )?
                };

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
    fn macos_driver_fails_closed_without_opt_in_or_tcc_trust() {
        let disabled = MacOsAccessibilityDriver::with_hooks(
            DesktopDriverPolicy::new(false, vec!["com.example.notes".to_string()]),
            Arc::new(|| true),
            Arc::new(|| Ok("com.example.notes".to_string())),
            Arc::new(|_| panic!("keystroke emitter must never run when disabled")),
        );
        assert_eq!(
            disabled.read_tree("com.example.notes").unwrap_err().code(),
            "adapter_unavailable"
        );

        let untrusted = MacOsAccessibilityDriver::with_hooks(
            DesktopDriverPolicy::new(true, vec!["com.example.notes".to_string()]),
            Arc::new(|| false),
            Arc::new(|| Ok("com.example.notes".to_string())),
            Arc::new(|_| panic!("keystroke emitter must never run without TCC trust")),
        );
        assert_eq!(
            untrusted.read_tree("com.example.notes").unwrap_err().code(),
            "tcc_permission_denied"
        );
    }

    #[test]
    fn macos_driver_verifies_target_element_before_typing() {
        let driver = MacOsAccessibilityDriver::with_all_hooks(
            DesktopDriverPolicy::new(true, vec!["com.example.notes".to_string()]),
            Arc::new(|| true),
            Arc::new(|| Ok("com.example.notes".to_string())),
            Arc::new(|_| panic!("keystroke emitter must never run when target element is missing")),
            Arc::new(|_app, elem| Err(DesktopError::ElementNotFound(elem.to_string()))),
        );
        let cmd = DesktopActionCmd {
            app_id: "com.example.notes".to_string(),
            action_kind: DesktopActionKind::TypeText,
            element_id: "missing-input".to_string(),
            text: "secret".to_string(),
            idempotency_key: "mac-elem-1".to_string(),
            approval_token: None,
            approval_expires_at: None,
            destructive: false,
            screenshot_preview_sha256: None,
        };
        assert_eq!(
            driver.perform_action(&cmd).unwrap_err().code(),
            "element_not_found"
        );
    }

    #[test]
    fn macos_driver_blocks_sensitive_bundle_ids_even_if_allowlisted() {
        let sensitive_ids = [
            "com.apple.keychainaccess",
            "com.apple.systempreferences",
            "org.torproject.torbrowser",
            "com.agilebits.onepassword7",
            "me.proton.pass.electron",
        ];
        let driver = MacOsAccessibilityDriver::with_hooks(
            DesktopDriverPolicy::new(true, sensitive_ids.iter().map(|s| (*s).to_string())),
            Arc::new(|| true),
            Arc::new(|| Ok("com.apple.keychainaccess".to_string())),
            Arc::new(|_| panic!("keystroke emitter must never run for sensitive bundle IDs")),
        );
        for bundle_id in sensitive_ids {
            assert_eq!(
                driver.read_tree(bundle_id).unwrap_err().code(),
                "sensitive_app_blocked",
                "expected sensitive bundle id blocked: {bundle_id}"
            );
        }
    }

    #[test]
    fn macos_driver_halts_typing_immediately_on_frontmost_app_focus_change() {
        let front_seq = Arc::new(Mutex::new(VecDeque::from([
            "com.example.notes".to_string(),
            "com.example.notes".to_string(),
            "com.example.notes".to_string(),
            "com.apple.Safari".to_string(),
        ])));
        let emitted = Arc::new(Mutex::new(String::new()));

        let front_clone = Arc::clone(&front_seq);
        let emit_clone = Arc::clone(&emitted);
        let driver = MacOsAccessibilityDriver::with_hooks(
            DesktopDriverPolicy::new(true, vec!["com.example.notes".to_string()]),
            Arc::new(|| true),
            Arc::new(move || {
                let mut q = front_clone.lock().expect("queue lock");
                Ok(q.pop_front()
                    .unwrap_or_else(|| "com.apple.Safari".to_string()))
            }),
            Arc::new(move |ch| {
                emit_clone.lock().expect("emitted lock").push(ch);
                Ok(())
            }),
        );

        let cmd = DesktopActionCmd {
            app_id: "com.example.notes".to_string(),
            action_kind: DesktopActionKind::TypeText,
            element_id: "editor-1".to_string(),
            text: "hello-world".to_string(),
            idempotency_key: "mac-focus-1".to_string(),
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
                actual: "com.apple.Safari".to_string(),
            }
        );
        // Only the first 2 characters before focus changed were emitted; zero real OS input occurred.
        assert_eq!(emitted.lock().expect("emitted lock").as_str(), "he");
    }

    #[test]
    fn macos_driver_enforces_allowlist_and_kill_switch() {
        let driver = MacOsAccessibilityDriver::with_hooks(
            DesktopDriverPolicy::new(true, vec!["com.example.notes".to_string()]),
            Arc::new(|| true),
            Arc::new(|| Ok("com.example.notes".to_string())),
            Arc::new(|_| Ok(())),
        );
        let disallowed = DesktopActionCmd {
            app_id: "com.apple.Terminal".to_string(),
            action_kind: DesktopActionKind::TypeText,
            element_id: "term-1".to_string(),
            text: "ls".to_string(),
            idempotency_key: "mac-allow-1".to_string(),
            approval_token: None,
            approval_expires_at: None,
            destructive: false,
            screenshot_preview_sha256: None,
        };
        assert_eq!(
            driver.perform_action(&disallowed).unwrap_err().code(),
            "app_not_allowlisted"
        );

        driver.revoke();
        let revoked_cmd = DesktopActionCmd {
            app_id: "com.example.notes".to_string(),
            action_kind: DesktopActionKind::TypeText,
            element_id: "editor-1".to_string(),
            text: "abc".to_string(),
            idempotency_key: "mac-rev-1".to_string(),
            approval_token: None,
            approval_expires_at: None,
            destructive: false,
            screenshot_preview_sha256: None,
        };
        assert_eq!(
            driver.perform_action(&revoked_cmd).unwrap_err().code(),
            "kill_switch_revoked"
        );
    }

    #[test]
    fn native_bundle_lookup_returns_app_not_found_for_missing_bundle_and_rejects_bad_pid() {
        let err = resolve_bundle_pid("quest.seraph.nonexistent.bundle.id.test").unwrap_err();
        assert_eq!(err.code(), "app_not_found");

        let pid_err = post_unicode_char(0, 'x').unwrap_err();
        assert_eq!(pid_err.code(), "driver_failure");
    }
}
