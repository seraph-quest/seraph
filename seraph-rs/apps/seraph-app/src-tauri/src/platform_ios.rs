#![cfg(target_os = "ios")]

use std::ffi::{CStr, CString};
use std::os::raw::c_char;
use std::sync::{Arc, OnceLock};
use std::sync::atomic::Ordering;

use seraph_core::config::{VocabularyConfig, apply_vocabulary_corrections};
use seraph_core::voice_ws::{VoiceClientFrame, encode_audio_frame};
use tauri::{AppHandle, Emitter};
use uuid::Uuid;

use crate::state::{
    AppState, RmsEventPayload, StateEventPayload, TextEventPayload, VoiceErrorPayload,
    dispatch_voice_frame,
};

static IOS_APP: OnceLock<AppHandle> = OnceLock::new();
static IOS_STATE: OnceLock<Arc<AppState>> = OnceLock::new();

extern "C" {
    fn seraph_ios_audio_configure(
        rms: extern "C" fn(f32),
        transcript: extern "C" fn(*const c_char, bool),
        audio_ready: extern "C" fn(*const u8, i32),
        error: extern "C" fn(*const c_char),
        playback: extern "C" fn(bool),
        action_btn: extern "C" fn(),
    );
    fn seraph_ios_consume_pending_action_voice() -> bool;
    fn seraph_ios_apple_speech_available() -> bool;
    fn seraph_ios_audio_start_capture() -> bool;
    fn seraph_ios_audio_stop_capture();
    fn seraph_ios_audio_cancel_capture();
    fn seraph_ios_audio_play_wav(ptr: *const u8, len: i32);
    fn seraph_ios_audio_barge_in();
    fn seraph_ios_set_vocabulary_json(json_ptr: *const c_char);
    fn seraph_ios_set_voice_language(lang_ptr: *const c_char);
    fn seraph_ios_probe_vpn_state() -> i32;
    fn seraph_ios_schedule_local_reminder(hour: i32, minute: i32, enabled: bool) -> bool;
    fn seraph_ios_keychain_save(value_ptr: *const c_char) -> bool;
    fn seraph_ios_keychain_load() -> *mut c_char;
    fn seraph_ios_keychain_free(ptr: *mut c_char);
    fn seraph_ios_keychain_delete() -> bool;
    fn seraph_ios_keychain_save_account(account_ptr: *const c_char, value_ptr: *const c_char) -> bool;
    fn seraph_ios_keychain_load_account(account_ptr: *const c_char) -> *mut c_char;
    fn seraph_ios_keychain_delete_account(account_ptr: *const c_char) -> bool;
    fn seraph_ios_permission_status(kind: i32) -> i32;
    fn seraph_ios_open_app_settings() -> bool;
    fn seraph_ios_set_open_url_callback(cb: Option<extern "C" fn(*const c_char)>);
    fn seraph_ios_scan_qr_code(cb: extern "C" fn(*const c_char));
}

static QR_RESULT_TX: OnceLock<std::sync::Mutex<Option<tokio::sync::oneshot::Sender<Option<String>>>>> =
    OnceLock::new();

fn qr_result_slot() -> &'static std::sync::Mutex<Option<tokio::sync::oneshot::Sender<Option<String>>>> {
    QR_RESULT_TX.get_or_init(|| std::sync::Mutex::new(None))
}

extern "C" fn on_open_pairing_url(url_ptr: *const c_char) {
    if url_ptr.is_null() {
        return;
    }
    let raw = unsafe { CStr::from_ptr(url_ptr) }.to_string_lossy().into_owned();
    if let Some(app) = IOS_APP.get() {
        let _ = app.emit("seraph://pairing-link", raw);
    }
}

extern "C" fn on_qr_scanned(value_ptr: *const c_char) {
    let result = if value_ptr.is_null() {
        None
    } else {
        let raw = unsafe { CStr::from_ptr(value_ptr) }.to_string_lossy().into_owned();
        if raw.trim().is_empty() { None } else { Some(raw) }
    };
    if let Ok(mut guard) = qr_result_slot().lock() {
        if let Some(tx) = guard.take() {
            let _ = tx.send(result);
        }
    }
}

extern "C" fn on_rms(rms: f32) {
    if let Some(app) = IOS_APP.get() {
        let _ = app.emit("seraph://voice-rms", RmsEventPayload { rms });
    }
}

extern "C" fn on_transcript(text_ptr: *const c_char, is_final: bool) {
    if text_ptr.is_null() {
        return;
    }
    let raw = unsafe { CStr::from_ptr(text_ptr) }.to_string_lossy().into_owned();
    let Some(app) = IOS_APP.get().cloned() else {
        return;
    };
    let Some(state) = IOS_STATE.get().cloned() else {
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
    let Some(app) = IOS_APP.get().cloned() else {
        return;
    };
    let Some(state) = IOS_STATE.get().cloned() else {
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
    if let Some(app) = IOS_APP.get() {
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
    if let Some(app) = IOS_APP.get() {
        let _ = app.emit(
            "seraph://voice-state",
            StateEventPayload {
                state: if playing { "speaking" } else { "idle" }.to_string(),
            },
        );
    }
}

extern "C" fn on_action_button_triggered() {
    let started = start_voice_capture();
    if let Some(app) = IOS_APP.get() {
        let _ = app.emit(
            "seraph://voice-state",
            StateEventPayload {
                state: if started { "listening" } else { "alert" }.to_string(),
            },
        );
        let _ = app.emit("seraph://action-button-voice", ());
    }
}

pub fn init_ios_bridge(
    app: &AppHandle,
    state: Arc<AppState>,
    vocab: &VocabularyConfig,
    voice_language: &str,
) {
    let _ = IOS_APP.set(app.clone());
    let _ = IOS_STATE.set(state);
    unsafe {
        seraph_ios_audio_configure(
            on_rms,
            on_transcript,
            on_audio_ready,
            on_voice_error,
            on_playback_state,
            on_action_button_triggered,
        );
    }
    unsafe {
        seraph_ios_set_open_url_callback(Some(on_open_pairing_url));
    }
    push_vocabulary(vocab);
    set_voice_language(voice_language);
    if unsafe { seraph_ios_consume_pending_action_voice() } {
        on_action_button_triggered();
    }
}

pub fn set_voice_language(lang: &str) {
    if let Ok(c_lang) = CString::new(lang.trim()) {
        unsafe { seraph_ios_set_voice_language(c_lang.as_ptr()) };
    }
}

pub fn apple_speech_available() -> bool {
    unsafe { seraph_ios_apple_speech_available() }
}

pub fn start_voice_capture() -> bool {
    unsafe { seraph_ios_audio_start_capture() }
}

pub fn stop_voice_capture() {
    unsafe { seraph_ios_audio_stop_capture() };
}

pub fn cancel_voice_capture() {
    unsafe { seraph_ios_audio_cancel_capture() };
}

pub fn play_wav_bytes(wav: &[u8]) {
    if wav.is_empty() || wav.len() > i32::MAX as usize {
        return;
    }
    unsafe { seraph_ios_audio_play_wav(wav.as_ptr(), wav.len() as i32) };
}

pub fn barge_in_audio() {
    unsafe {
        seraph_ios_audio_cancel_capture();
        seraph_ios_audio_barge_in();
    }
}

pub fn push_vocabulary(vocab: &VocabularyConfig) {
    if let Ok(json) = serde_json::to_string(vocab) {
        if let Ok(c_str) = CString::new(json) {
            unsafe { seraph_ios_set_vocabulary_json(c_str.as_ptr()) };
        }
    }
}

pub fn probe_vpn_interfaces() -> (bool, bool) {
    let mask = unsafe { seraph_ios_probe_vpn_state() };
    ((mask & 1) != 0, (mask & 2) != 0)
}

pub fn schedule_local_reminder(hour: i32, minute: i32, enabled: bool) -> bool {
    unsafe { seraph_ios_schedule_local_reminder(hour, minute, enabled) }
}

pub fn save_pairing_keychain(json: &str) -> bool {
    let Ok(c_str) = CString::new(json) else {
        return false;
    };
    unsafe { seraph_ios_keychain_save(c_str.as_ptr()) }
}

pub fn load_pairing_keychain() -> Option<String> {
    let ptr = unsafe { seraph_ios_keychain_load() };
    if ptr.is_null() {
        return None;
    }
    let out = unsafe { CStr::from_ptr(ptr) }.to_string_lossy().into_owned();
    unsafe { seraph_ios_keychain_free(ptr) };
    Some(out)
}

pub fn delete_pairing_keychain() -> bool {
    unsafe { seraph_ios_keychain_delete() }
}

pub fn save_keychain_account(account: &str, value: &str) -> bool {
    let Ok(c_acc) = CString::new(account) else {
        return false;
    };
    let Ok(c_val) = CString::new(value) else {
        return false;
    };
    unsafe { seraph_ios_keychain_save_account(c_acc.as_ptr(), c_val.as_ptr()) }
}

pub fn load_keychain_account(account: &str) -> Option<String> {
    let c_acc = CString::new(account).ok()?;
    let ptr = unsafe { seraph_ios_keychain_load_account(c_acc.as_ptr()) };
    if ptr.is_null() {
        return None;
    }
    let out = unsafe { CStr::from_ptr(ptr) }.to_string_lossy().into_owned();
    unsafe { seraph_ios_keychain_free(ptr) };
    Some(out)
}

pub fn delete_keychain_account(account: &str) -> bool {
    let Ok(c_acc) = CString::new(account) else {
        return false;
    };
    unsafe { seraph_ios_keychain_delete_account(c_acc.as_ptr()) }
}

pub fn permission_status(kind: i32) -> &'static str {
    match unsafe { seraph_ios_permission_status(kind) } {
        1 => "granted",
        2 => "denied",
        3 => "restricted",
        _ => "not_determined",
    }
}

pub fn open_app_settings() -> bool {
    unsafe { seraph_ios_open_app_settings() }
}

pub async fn scan_qr_code() -> Result<Option<String>, String> {
    let (tx, rx) = tokio::sync::oneshot::channel();
    {
        let mut guard = qr_result_slot()
            .lock()
            .map_err(|_| "QR scanner unavailable.".to_string())?;
        *guard = Some(tx);
    }
    unsafe {
        seraph_ios_scan_qr_code(on_qr_scanned);
    }
    rx.await.map_err(|_| "QR scanner cancelled.".to_string())
}
