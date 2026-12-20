#![cfg(target_os = "macos")]

use std::ffi::{CStr, CString};
use std::os::raw::c_char;
use std::sync::{Arc, Mutex, OnceLock};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::time::{Duration, Instant};

use seraph_core::config::{SttMode, VocabularyConfig, apply_vocabulary_corrections};
use seraph_core::voice_ws::{VoiceClientFrame, encode_audio_frame};
use tauri::{AppHandle, Emitter, Manager};
use uuid::Uuid;

use crate::state::{
    AppState, RmsEventPayload, StateEventPayload, TextEventPayload, VoiceErrorPayload,
    code_to_stt_mode, dispatch_voice_frame,
};

static STATUS_BAR_ICON_PNG: &[u8] = include_bytes!("../icons/statusbar-template@2x.png");
static APP_HANDLE: OnceLock<AppHandle> = OnceLock::new();
static APP_STATE: OnceLock<Arc<AppState>> = OnceLock::new();
static HOTKEY_PRESS_AT: Mutex<Option<Instant>> = Mutex::new(None);
static HUD_WAS_VISIBLE_ON_PRESS: AtomicBool = AtomicBool::new(false);
static HOTKEY_PRESS_GEN: AtomicU64 = AtomicU64::new(0);
static HOTKEY_CAPTURE_GEN: AtomicU64 = AtomicU64::new(0);

extern "C" {
    fn seraph_mac_prepare_hud_panel(hud_window_ptr: *mut std::ffi::c_void) -> bool;
    fn seraph_mac_show_hud_panel() -> f64;
    fn seraph_mac_show_hud_after_launch();
    fn seraph_mac_focus_hud_panel();
    fn seraph_mac_hide_hud_panel();
    fn seraph_mac_hide_hud_panel_immediate();
    fn seraph_mac_set_hud_height(height: f64);
    fn seraph_mac_is_hud_visible() -> bool;
    fn seraph_mac_last_hud_pop_ms() -> f64;
    fn seraph_mac_expand_main_window(main_window_ptr: *mut std::ffi::c_void);
    fn seraph_mac_hide_main_window(main_window_ptr: *mut std::ffi::c_void);
    fn seraph_mac_register_main_window(main_window_ptr: *mut std::ffi::c_void);

    fn seraph_mac_register_hotkey(spec: *const c_char, callback: extern "C" fn(bool)) -> i32;
    fn seraph_mac_unregister_hotkey();

    fn seraph_mac_setup_status_bar(
        hotkey_ptr: *const c_char,
        icon_ptr: *const u8,
        icon_len: i32,
        callback: extern "C" fn(i32, *const c_char),
    );
    fn seraph_mac_update_status_bar_hotkey(hotkey_ptr: *const c_char);
    fn seraph_mac_update_status_bar_hotkey_status(
        hotkey_ptr: *const c_char,
        conflict_ptr: *const c_char,
    );
    fn seraph_mac_update_status_bar_theme(theme_ptr: *const c_char);
    fn seraph_mac_ensure_status_bar_visible();
    fn seraph_mac_teardown_status_bar();

    fn seraph_mac_audio_configure(
        rms: extern "C" fn(f32),
        transcript: extern "C" fn(*const c_char, bool),
        audio_ready: extern "C" fn(*const u8, i32),
        error: extern "C" fn(*const c_char),
        playback: extern "C" fn(bool),
    );
    fn seraph_mac_set_vocabulary_json(json_ptr: *const c_char);
    fn seraph_mac_set_voice_language(lang_ptr: *const c_char);
    fn seraph_mac_whisperkit_available() -> bool;
    fn seraph_mac_apple_speech_available() -> bool;
    fn seraph_mac_permission_status(kind: i32) -> i32;
    fn seraph_mac_open_system_settings(pane_id: i32) -> bool;
    fn seraph_mac_audio_start_capture(stt_mode: *const c_char) -> bool;
    fn seraph_mac_audio_stop_capture();
    fn seraph_mac_audio_cancel_capture();
    fn seraph_mac_audio_play_wav(ptr: *const u8, len: i32);
    fn seraph_mac_audio_barge_in();

    fn seraph_mac_keychain_save(value_ptr: *const c_char) -> bool;
    fn seraph_mac_keychain_load() -> *mut c_char;
    fn seraph_mac_keychain_free(ptr: *mut c_char);
    fn seraph_mac_keychain_delete() -> bool;
    fn seraph_mac_keychain_save_account(account_ptr: *const c_char, value_ptr: *const c_char) -> bool;
    fn seraph_mac_keychain_load_account(account_ptr: *const c_char) -> *mut c_char;
    fn seraph_mac_keychain_delete_account(account_ptr: *const c_char) -> bool;

    fn seraph_mac_notify_set_click_callback(cb: Option<extern "C" fn(*const c_char)>);
    fn seraph_mac_notify_show(
        id_ptr: *const c_char,
        title_ptr: *const c_char,
        body_ptr: *const c_char,
        deep_link_ptr: *const c_char,
    ) -> i32;
}

extern "C" fn on_notification_clicked(deep_link_ptr: *const c_char) {
    if deep_link_ptr.is_null() {
        return;
    }
    let Some(app) = APP_HANDLE.get().cloned() else {
        return;
    };
    let raw = unsafe { CStr::from_ptr(deep_link_ptr) }.to_string_lossy();
    if let Ok(validated) = seraph_protocol::edge::validate_notification_deep_link(&raw) {
        expand_to_console(&app);
        let _ = app.emit("seraph://notification-clicked", validated);
    }
}

extern "C" fn on_hotkey_triggered(pressed: bool) {
    let Some(app) = APP_HANDLE.get().cloned() else {
        return;
    };
    let Some(state) = APP_STATE.get().cloned() else {
        return;
    };

    if pressed {
        let gen = HOTKEY_PRESS_GEN.fetch_add(1, Ordering::SeqCst) + 1;
        // Cancel any lingering active capture owned by an earlier press so AVAudioEngine cannot leak.
        if HOTKEY_CAPTURE_GEN.swap(0, Ordering::SeqCst) != 0 {
            unsafe { seraph_mac_audio_cancel_capture() };
        }

        if let Ok(mut guard) = HOTKEY_PRESS_AT.lock() {
            *guard = Some(Instant::now());
        }
        // Quick tap always toggles the floating HUD cleanly (even when Main is open);
        // hold >=200ms starts Push-to-Talk capture.
        let was_visible = unsafe { seraph_mac_is_hud_visible() };
        HUD_WAS_VISIBLE_ON_PRESS.store(was_visible, Ordering::SeqCst);

        if !was_visible {
            let elapsed_ms = unsafe { seraph_mac_show_hud_panel() };
            if elapsed_ms >= 0.0 {
                let state_ms = Arc::clone(&state);
                tauri::async_runtime::spawn(async move {
                    *state_ms.last_hud_pop_ms.write().await = Some(elapsed_ms);
                });
            }
            let _ = app.emit("seraph://hud-visibility", true);
        }

        // Utter-style push-to-talk: wait 140ms before opening AVAudioEngine so quick taps toggle HUD without flickering the orange mic indicator.
        tauri::async_runtime::spawn(async move {
            tokio::time::sleep(Duration::from_millis(140)).await;
            if HOTKEY_PRESS_GEN.load(Ordering::SeqCst) != gen {
                return;
            }
            let stt_mode = code_to_stt_mode(state.stt_mode_code.load(Ordering::Acquire));
            if start_voice_capture(stt_mode) {
                // Claim capture ownership strictly for this generation; cancel immediately if superseded or released.
                if HOTKEY_PRESS_GEN.load(Ordering::SeqCst) != gen
                    || HOTKEY_CAPTURE_GEN
                        .compare_exchange(0, gen, Ordering::SeqCst, Ordering::SeqCst)
                        .is_err()
                {
                    unsafe { seraph_mac_audio_cancel_capture() };
                    return;
                }
                if HOTKEY_PRESS_GEN.load(Ordering::SeqCst) != gen {
                    if HOTKEY_CAPTURE_GEN
                        .compare_exchange(gen, 0, Ordering::SeqCst, Ordering::SeqCst)
                        .is_ok()
                    {
                        unsafe { seraph_mac_audio_cancel_capture() };
                    }
                    return;
                }
                let _ = app.emit(
                    "seraph://voice-state",
                    StateEventPayload {
                        state: "listening".to_string(),
                    },
                );
            }
        });
        return;
    }

    let release_gen = HOTKEY_PRESS_GEN.load(Ordering::SeqCst);
    HOTKEY_PRESS_GEN.fetch_add(1, Ordering::SeqCst);
    let held = HOTKEY_PRESS_AT
        .lock()
        .ok()
        .and_then(|mut g| g.take())
        .map(|start| start.elapsed())
        .unwrap_or_default();
    let was_visible = HUD_WAS_VISIBLE_ON_PRESS.load(Ordering::SeqCst);
    let did_start_capture = HOTKEY_CAPTURE_GEN
        .compare_exchange(release_gen, 0, Ordering::SeqCst, Ordering::SeqCst)
        .is_ok();

    if did_start_capture && held >= Duration::from_millis(200) {
        stop_voice_capture();
        let _ = app.emit(
            "seraph://voice-state",
            StateEventPayload {
                state: "thinking".to_string(),
            },
        );
    } else {
        if did_start_capture {
            unsafe { seraph_mac_audio_cancel_capture() };
            let _ = app.emit(
                "seraph://voice-state",
                StateEventPayload {
                    state: "idle".to_string(),
                },
            );
        }
        if was_visible {
            barge_in_audio();
            hide_hud();
        }
    }
}

extern "C" fn on_rms(rms: f32) {
    if let Some(app) = APP_HANDLE.get() {
        let _ = app.emit("seraph://voice-rms", RmsEventPayload { rms });
    }
}

extern "C" fn on_transcript(text_ptr: *const c_char, is_final: bool) {
    if text_ptr.is_null() {
        return;
    }
    let raw = unsafe { CStr::from_ptr(text_ptr) }.to_string_lossy().into_owned();
    let Some(app) = APP_HANDLE.get().cloned() else {
        return;
    };
    let Some(state) = APP_STATE.get().cloned() else {
        return;
    };
    if !is_final {
        let _ = app.emit(
            "seraph://voice-partial",
            TextEventPayload {
                text: raw,
                client_msg_id: None,
                session_id: None,
            },
        );
        return;
    }

    tauri::async_runtime::spawn(async move {
        let vocab = state.vocabulary.read().await.clone();
        let corrected = apply_vocabulary_corrections(&raw, &vocab);
        if corrected.trim().is_empty() {
            let _ = app.emit(
                "seraph://voice-state",
                StateEventPayload {
                    state: "idle".to_string(),
                },
            );
            return;
        }
        let session_id = state.active_session_id.read().await.clone();
        let client_msg_id = Uuid::new_v4().to_string();
        let _ = app.emit(
            "seraph://voice-transcript",
            TextEventPayload {
                text: corrected.clone(),
                client_msg_id: Some(client_msg_id.clone()),
                session_id: session_id.clone(),
            },
        );
        let speak = state.speak_enabled.load(Ordering::Relaxed);
        dispatch_voice_frame(
            app,
            state,
            VoiceClientFrame::Turn {
                text: corrected,
                session_id,
                client_msg_id: Some(client_msg_id),
                speak,
                voice: None,
                speed: 1.0,
                language: None,
            },
            play_wav_bytes,
        );
    });
}

extern "C" fn on_audio_ready(ptr: *const u8, len: i32) {
    if ptr.is_null() || len <= 0 {
        return;
    }
    let wav = unsafe { std::slice::from_raw_parts(ptr, len as usize) }.to_vec();
    let Some(app) = APP_HANDLE.get().cloned() else {
        return;
    };
    let Some(state) = APP_STATE.get().cloned() else {
        return;
    };
    tauri::async_runtime::spawn(async move {
        let session_id = state.active_session_id.read().await.clone();
        let speak = state.speak_enabled.load(Ordering::Relaxed);
        let frame = encode_audio_frame(&wav, session_id, speak);
        dispatch_voice_frame(app, state, frame, play_wav_bytes);
    });
}

extern "C" fn on_voice_error(msg_ptr: *const c_char) {
    if msg_ptr.is_null() {
        return;
    }
    let msg = unsafe { CStr::from_ptr(msg_ptr) }.to_string_lossy().into_owned();
    if let Some(app) = APP_HANDLE.get() {
        let _ = app.emit("seraph://voice-error", VoiceErrorPayload { message: msg });
        let _ = app.emit(
            "seraph://voice-state",
            StateEventPayload {
                state: "alert".to_string(),
            },
        );
    }
}

extern "C" fn on_playback_state(playing: bool) {
    if let Some(app) = APP_HANDLE.get() {
        let _ = app.emit(
            "seraph://voice-state",
            StateEventPayload {
                state: if playing { "speaking" } else { "idle" }.to_string(),
            },
        );
    }
}

extern "C" fn on_status_bar_action(action_code: i32, arg_ptr: *const c_char) {
    let Some(app) = APP_HANDLE.get().cloned() else {
        return;
    };
    let Some(state) = APP_STATE.get().cloned() else {
        return;
    };
    let arg = if arg_ptr.is_null() {
        None
    } else {
        Some(unsafe { CStr::from_ptr(arg_ptr) }.to_string_lossy().into_owned())
    };

    match action_code {
        0 => {
            let _ = toggle_hud();
        }
        1 => {
            expand_to_console(&app);
        }
        2 => {
            expand_to_console(&app);
            let _ = app.emit("seraph://navigate-view", "armory");
        }
        3 => {
            let Some(spec) = arg.map(|s| s.trim().to_string()).filter(|s| !s.is_empty()) else {
                return;
            };
            tauri::async_runtime::spawn(async move {
                let mut cfg_guard = state.config.write().await;
                let prev = cfg_guard.clone();
                let mut candidate = prev.clone();
                candidate.hotkey = spec;
                let Ok(validated) = candidate.validated() else {
                    return;
                };
                let changed = validated.hotkey != prev.hotkey;
                if changed {
                    if let Err(msg) = register_hotkey_result(&validated.hotkey) {
                        state.set_hotkey_status(false, Some(msg.clone()));
                        // Keep prev.hotkey marked active in menu bar since Carbon left it registered.
                        update_status_bar_hotkey_status(&prev.hotkey, Some(&msg));
                        let _ = app.emit("seraph://config-changed", ());
                        return;
                    }
                    state.set_hotkey_status(true, None);
                    update_status_bar_hotkey_status(&validated.hotkey, None);
                }
                if let Err(err) = validated.save_to_path(&state.config_path()) {
                    eprintln!("seraph: failed saving preset hotkey: {err}");
                    if changed {
                        let _ = register_hotkey_result(&prev.hotkey);
                        update_status_bar_hotkey_status(&prev.hotkey, None);
                    }
                    return;
                }
                let saved_hotkey = validated.hotkey.clone();
                *cfg_guard = validated;
                drop(cfg_guard);

                update_status_bar_hotkey_status(&saved_hotkey, None);
                let _ = app.emit("seraph://config-changed", ());
            });
        }
        4 => {
            let Some(theme) = arg else {
                return;
            };
            if let Ok(parsed) = crate::commands::ThemePreference::parse(&theme) {
                let value = parsed.as_str();
                update_status_bar_theme(value);
                let _ = app.emit("seraph://theme-changed", value);
            }
        }
        _ => {}
    }
}

pub fn init_macos_bridge(
    app: &AppHandle,
    state: Arc<AppState>,
    hotkey: &str,
    vocab: &VocabularyConfig,
    voice_language: &str,
    open_main_on_start: bool,
) {
    let _ = APP_HANDLE.set(app.clone());
    let _ = APP_STATE.set(Arc::clone(&state));

    unsafe {
        seraph_mac_audio_configure(
            on_rms,
            on_transcript,
            on_audio_ready,
            on_voice_error,
            on_playback_state,
        );
    }
    push_vocabulary(vocab);
    set_voice_language(voice_language);

    if let Some(hud_win) = app.get_webview_window("hud") {
        if let Ok(ns_win) = hud_win.ns_window() {
            let prepared = unsafe { seraph_mac_prepare_hud_panel(ns_win) };
            if !prepared {
                eprintln!("seraph: failed preparing NSPanel HUD container");
            }
        }
    }
    if let Some(main_win) = app.get_webview_window("main") {
        if let Ok(ns_win) = main_win.ns_window() {
            unsafe {
                seraph_mac_register_main_window(ns_win);
            }
        }
    }

    let initial_hotkey_error = match register_hotkey_result(hotkey) {
        Ok(()) => {
            state.set_hotkey_status(true, None);
            None
        }
        Err(msg) => {
            eprintln!("seraph: {msg}");
            state.set_hotkey_status(false, Some(msg.clone()));
            Some(msg)
        }
    };
    setup_status_bar(hotkey);
    update_status_bar_hotkey_status(hotkey, initial_hotkey_error.as_deref());
    unsafe { seraph_mac_ensure_status_bar_visible() };
    if open_main_on_start {
        if let Some(main_win) = app.get_webview_window("main") {
            if let Ok(ns_win) = main_win.ns_window() {
                unsafe {
                    seraph_mac_expand_main_window(ns_win);
                }
            }
        }
        let _ = app.emit("seraph://hud-visibility", false);
    } else {
        unsafe {
            seraph_mac_show_hud_after_launch();
        }
        let _ = app.emit("seraph://hud-visibility", true);
    }
}

pub fn permission_status(kind: i32) -> &'static str {
    match unsafe { seraph_mac_permission_status(kind) } {
        1 => "granted",
        2 => "denied",
        3 => "restricted",
        _ => "not_determined",
    }
}

pub fn open_system_settings(pane_id: i32) -> bool {
    unsafe { seraph_mac_open_system_settings(pane_id) }
}

pub fn hotkey_status_error_message(hotkey: &str, status: i32) -> Option<String> {
    match status {
        0 => None,
        -9878 => Some(format!(
            "Shortcut {hotkey} is already used by another app (for example Spotlight or Raycast). Pick another shortcut below."
        )),
        -50 => Some(format!(
            "Shortcut {hotkey} is not a valid key combination. Try Ctrl+Shift+Space, Option+Shift+S, or Cmd+Shift+K."
        )),
        code => Some(format!(
            "Could not register shortcut {hotkey} (macOS status {code}). Try picking another shortcut below."
        )),
    }
}

pub fn register_hotkey_result(spec: &str) -> Result<(), String> {
    let Ok(c_spec) = CString::new(spec) else {
        return Err(format!("Shortcut {spec} contains an invalid character."));
    };
    let status = unsafe { seraph_mac_register_hotkey(c_spec.as_ptr(), on_hotkey_triggered) };
    match hotkey_status_error_message(spec, status) {
        None => Ok(()),
        Some(msg) => Err(msg),
    }
}

pub fn register_hotkey(spec: &str) -> bool {
    register_hotkey_result(spec).is_ok()
}

pub fn setup_status_bar(hotkey: &str) {
    if let Ok(c_spec) = CString::new(hotkey) {
        unsafe {
            seraph_mac_setup_status_bar(
                c_spec.as_ptr(),
                STATUS_BAR_ICON_PNG.as_ptr(),
                STATUS_BAR_ICON_PNG.len() as i32,
                on_status_bar_action,
            )
        }
    }
}

pub fn update_status_bar_hotkey(hotkey: &str) {
    if let Ok(c_spec) = CString::new(hotkey) {
        unsafe { seraph_mac_update_status_bar_hotkey(c_spec.as_ptr()) }
    }
}

pub fn update_status_bar_hotkey_status(hotkey: &str, conflict: Option<&str>) {
    let Ok(c_spec) = CString::new(hotkey) else {
        return;
    };
    let c_conflict = conflict.and_then(|msg| CString::new(msg).ok());
    let conflict_ptr = c_conflict.as_ref().map(|c| c.as_ptr()).unwrap_or(std::ptr::null());
    unsafe { seraph_mac_update_status_bar_hotkey_status(c_spec.as_ptr(), conflict_ptr) }
}

pub fn update_status_bar_theme(theme: &str) {
    if let Ok(c_theme) = CString::new(theme.trim()) {
        unsafe { seraph_mac_update_status_bar_theme(c_theme.as_ptr()) }
    }
}

pub fn focus_hud_panel() {
    unsafe { seraph_mac_focus_hud_panel() };
}

pub fn hide_main_window(main_win: &tauri::Window) {
    if let Ok(ns_win) = main_win.ns_window() {
        unsafe {
            seraph_mac_hide_main_window(ns_win);
        }
        return;
    }
    let _ = main_win.hide();
}

pub fn shutdown_macos_bridge() {
    unsafe {
        seraph_mac_unregister_hotkey();
        seraph_mac_teardown_status_bar();
        seraph_mac_audio_barge_in();
    }
}

pub fn toggle_hud() -> f64 {
    if unsafe { seraph_mac_is_hud_visible() } {
        hide_hud();
        if let Some(app) = APP_HANDLE.get() {
            let _ = app.emit(
                "seraph://voice-state",
                StateEventPayload {
                    state: "idle".to_string(),
                },
            );
        }
        0.0
    } else {
        show_hud()
    }
}

pub fn show_hud() -> f64 {
    let ms = unsafe { seraph_mac_show_hud_panel() };
    if let Some(app) = APP_HANDLE.get() {
        let _ = app.emit("seraph://hud-visibility", true);
    }
    ms
}

pub fn hide_hud() {
    HOTKEY_PRESS_GEN.fetch_add(1, Ordering::SeqCst);
    HOTKEY_CAPTURE_GEN.store(0, Ordering::SeqCst);
    unsafe {
        seraph_mac_audio_cancel_capture();
        seraph_mac_hide_hud_panel();
    }
    if let Some(app) = APP_HANDLE.get() {
        let _ = app.emit("seraph://hud-visibility", false);
    }
}

pub fn hide_hud_if_visible(app: &AppHandle) {
    if unsafe { seraph_mac_is_hud_visible() } {
        HOTKEY_PRESS_GEN.fetch_add(1, Ordering::SeqCst);
        HOTKEY_CAPTURE_GEN.store(0, Ordering::SeqCst);
        unsafe {
            seraph_mac_audio_cancel_capture();
            seraph_mac_hide_hud_panel_immediate();
        }
        let _ = app.emit("seraph://hud-visibility", false);
    }
}

pub fn set_hud_height(height: f64) {
    unsafe { seraph_mac_set_hud_height(height) };
}

pub fn save_operator_cookie_keychain(json: &str) -> bool {
    let Ok(c_str) = CString::new(json) else {
        return false;
    };
    unsafe { seraph_mac_keychain_save(c_str.as_ptr()) }
}

pub fn load_operator_cookie_keychain() -> Option<String> {
    let ptr = unsafe { seraph_mac_keychain_load() };
    if ptr.is_null() {
        return None;
    }
    let out = unsafe { CStr::from_ptr(ptr) }.to_string_lossy().into_owned();
    unsafe { seraph_mac_keychain_free(ptr) };
    Some(out)
}

pub fn delete_operator_cookie_keychain() -> bool {
    unsafe { seraph_mac_keychain_delete() }
}

pub fn last_hud_pop_ms() -> Option<f64> {
    let ms = unsafe { seraph_mac_last_hud_pop_ms() };
    if ms > 0.0 { Some(ms) } else { None }
}

pub fn expand_to_console(app: &AppHandle) {
    HOTKEY_PRESS_GEN.fetch_add(1, Ordering::SeqCst);
    HOTKEY_CAPTURE_GEN.store(0, Ordering::SeqCst);
    unsafe {
        seraph_mac_audio_cancel_capture();
    }
    if let Some(main_win) = app.get_webview_window("main") {
        if let Ok(ns_win) = main_win.ns_window() {
            unsafe {
                seraph_mac_expand_main_window(ns_win);
            }
            let _ = app.emit("seraph://hud-visibility", false);
            return;
        }
        let _ = main_win.show();
        let _ = main_win.set_focus();
    }
    hide_hud();
    let _ = app.emit("seraph://hud-visibility", false);
}

pub fn push_vocabulary(vocab: &VocabularyConfig) {
    if let Ok(json) = serde_json::to_string(vocab) {
        if let Ok(c_json) = CString::new(json) {
            unsafe {
                seraph_mac_set_vocabulary_json(c_json.as_ptr());
            }
        }
    }
}

pub fn set_voice_language(lang: &str) {
    if let Ok(c_lang) = CString::new(lang.trim()) {
        unsafe {
            seraph_mac_set_voice_language(c_lang.as_ptr());
        }
    }
}

pub fn whisperkit_available() -> bool {
    unsafe { seraph_mac_whisperkit_available() }
}

pub fn apple_speech_available() -> bool {
    unsafe { seraph_mac_apple_speech_available() }
}

pub fn start_voice_capture(stt_mode: SttMode) -> bool {
    let mode_str = match stt_mode {
        SttMode::WhisperkitAne => "whisperkit_ane",
        SttMode::AppleSpeechOnDevice => "apple_speech_on_device",
        SttMode::JupyterRemoteWs => "jupyter_remote_ws",
    };
    let Ok(c_mode) = CString::new(mode_str) else {
        return false;
    };
    unsafe { seraph_mac_audio_start_capture(c_mode.as_ptr()) }
}

pub fn stop_voice_capture() {
    unsafe { seraph_mac_audio_stop_capture() }
}

pub fn play_wav_bytes(wav: &[u8]) {
    if wav.is_empty() {
        return;
    }
    unsafe {
        seraph_mac_audio_play_wav(wav.as_ptr(), wav.len() as i32);
    }
}

pub fn barge_in_audio() {
    unsafe { seraph_mac_audio_barge_in() }
}

pub fn install_notification_delegate() {
    unsafe {
        seraph_mac_notify_set_click_callback(Some(on_notification_clicked));
    }
}

pub fn show_native_notification(
    id: &str,
    title: &str,
    body: &str,
    deep_link: Option<&str>,
) -> Result<(), String> {
    let c_id = CString::new(id.replace('\0', "")).map_err(|_| "invalid notification id".to_string())?;
    let c_title = CString::new(title.replace('\0', "")).map_err(|_| "invalid notification title".to_string())?;
    let c_body = CString::new(body.replace('\0', "")).map_err(|_| "invalid notification body".to_string())?;
    let c_link = match deep_link.and_then(|raw| seraph_protocol::edge::validate_notification_deep_link(raw).ok()) {
        Some(link) => Some(CString::new(link).map_err(|_| "invalid deep link".to_string())?),
        None => None,
    };
    let link_ptr = c_link.as_ref().map(|c| c.as_ptr()).unwrap_or(std::ptr::null());
    let code = unsafe {
        seraph_mac_notify_show(c_id.as_ptr(), c_title.as_ptr(), c_body.as_ptr(), link_ptr)
    };
    match code {
        0 => Ok(()),
        1 => seraph_core::edge::show_edge_notification(title, body),
        2 => Err("notification_permission_denied".to_string()),
        _ => Err("notification_delivery_failed".to_string()),
    }
}

pub fn save_keychain_account(account: &str, value: &str) -> bool {
    let Ok(c_acc) = CString::new(account) else {
        return false;
    };
    let Ok(c_val) = CString::new(value) else {
        return false;
    };
    unsafe { seraph_mac_keychain_save_account(c_acc.as_ptr(), c_val.as_ptr()) }
}

pub fn load_keychain_account(account: &str) -> Option<String> {
    let c_acc = CString::new(account).ok()?;
    let ptr = unsafe { seraph_mac_keychain_load_account(c_acc.as_ptr()) };
    if ptr.is_null() {
        return None;
    }
    let val = unsafe { CStr::from_ptr(ptr) }.to_string_lossy().into_owned();
    unsafe { seraph_mac_keychain_free(ptr) };
    Some(val)
}

pub fn delete_keychain_account(account: &str) -> bool {
    let Ok(c_acc) = CString::new(account) else {
        return false;
    };
    unsafe { seraph_mac_keychain_delete_account(c_acc.as_ptr()) }
}

#[cfg(test)]
mod tests {
    use super::hotkey_status_error_message;

    #[test]
    fn hotkey_status_error_message_maps_osstatus_codes() {
        assert_eq!(hotkey_status_error_message("Option+Space", 0), None);
        let conflict = hotkey_status_error_message("Option+Space", -9878).unwrap();
        assert!(conflict.contains("already used"));
        assert!(conflict.contains("Option+Space"));
        let invalid = hotkey_status_error_message("Bad+Key", -50).unwrap();
        assert!(invalid.contains("not a valid"));
        let other = hotkey_status_error_message("F5", -1234).unwrap();
        assert!(other.contains("-1234"));
    }
}
