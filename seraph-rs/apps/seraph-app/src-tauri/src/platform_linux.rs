#![cfg(not(target_os = "macos"))]

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use cpal::traits::{DeviceTrait, HostTrait, StreamTrait};
use seraph_core::audio::{compute_rms_f32, decode_wav_pcm16, encode_wav_pcm16_mono};
use seraph_core::config::{SttMode, VocabularyConfig};
use seraph_core::voice_ws::encode_audio_frame;
use tauri::{AppHandle, Emitter, Manager};
use tauri_plugin_global_shortcut::{GlobalShortcutExt, ShortcutState};

use crate::state::{
    AppState, RmsEventPayload, StateEventPayload, VoiceErrorPayload, dispatch_voice_frame,
};

static LINUX_APP: OnceLock<AppHandle> = OnceLock::new();
static LINUX_STATE: OnceLock<Arc<AppState>> = OnceLock::new();

struct LinuxAudioHandle {
    capturing: AtomicBool,
    barge_in_flag: AtomicBool,
    samples: Mutex<Vec<i16>>,
    sample_rate: Mutex<u32>,
}

static AUDIO_HANDLE: OnceLock<LinuxAudioHandle> = OnceLock::new();

fn audio_handle() -> &'static LinuxAudioHandle {
    AUDIO_HANDLE.get_or_init(|| LinuxAudioHandle {
        capturing: AtomicBool::new(false),
        barge_in_flag: AtomicBool::new(false),
        samples: Mutex::new(Vec::new()),
        sample_rate: Mutex::new(16000),
    })
}

pub fn init_linux_bridge(app: &AppHandle, state: Arc<AppState>, hotkey: &str) {
    let _ = LINUX_APP.set(app.clone());
    let _ = LINUX_STATE.set(Arc::clone(&state));
    let _ = register_hotkey(app, hotkey);
    if let Some(main_win) = app.get_webview_window("main") {
        let _ = main_win.show();
    }
}

pub fn register_hotkey(app: &AppHandle, hotkey: &str) -> bool {
    let shortcut_str = hotkey.trim();
    let _ = app.global_shortcut().unregister_all();
    let app_handle = app.clone();
    app.global_shortcut()
        .on_shortcut(shortcut_str, move |_app, _shortcut, event| {
            if event.state == ShortcutState::Pressed {
                let _ = toggle_hud(&app_handle);
            }
        })
        .is_ok()
}

pub fn toggle_hud(app: &AppHandle) -> f64 {
    let start = Instant::now();
    if let Some(win) = app.get_webview_window("hud") {
        let visible = win.is_visible().unwrap_or(false);
        if visible {
            let _ = win.hide();
        } else {
            let _ = win.show();
            let _ = win.set_focus();
        }
    }
    start.elapsed().as_secs_f64() * 1000.0
}

pub fn hide_hud(app: &AppHandle) {
    if let Some(win) = app.get_webview_window("hud") {
        let _ = win.hide();
    }
}

pub fn expand_to_console(app: &AppHandle) {
    hide_hud(app);
    if let Some(main_win) = app.get_webview_window("main") {
        let _ = main_win.show();
        let _ = main_win.set_focus();
    }
}

pub fn push_vocabulary(_vocab: &VocabularyConfig) {}

pub fn start_voice_capture(_stt_mode: SttMode) -> bool {
    let handle = audio_handle();
    if handle.capturing.swap(true, Ordering::SeqCst) {
        return true;
    }
    if let Ok(mut buf) = handle.samples.lock() {
        buf.clear();
    }

    let Some(app) = LINUX_APP.get().cloned() else {
        return false;
    };

    std::thread::spawn(move || {
        let host = cpal::default_host();
        let Some(device) = host.default_input_device() else {
            let _ = app.emit(
                "seraph://voice-error",
                VoiceErrorPayload {
                    message: "No audio input device available.".to_string(),
                },
            );
            handle.capturing.store(false, Ordering::SeqCst);
            return;
        };
        let Ok(config) = device.default_input_config() else {
            handle.capturing.store(false, Ordering::SeqCst);
            return;
        };
        if let Ok(mut sr) = handle.sample_rate.lock() {
            *sr = config.sample_rate().0;
        }
        let channels = config.channels() as usize;
        let err_app = app.clone();
        let stream = device.build_input_stream(
            &config.into(),
            move |data: &[f32], _| {
                let mut mono = Vec::with_capacity(data.len() / channels.max(1));
                for frame in data.chunks(channels.max(1)) {
                    let s = frame[0];
                    mono.push(s);
                }
                let rms = compute_rms_f32(&mono);
                let _ = app.emit("seraph://voice-rms", RmsEventPayload { rms });
                if let Ok(mut buf) = handle.samples.lock() {
                    for s in mono {
                        let clamped = s.clamp(-1.0, 1.0);
                        buf.push((clamped * 32767.0) as i16);
                    }
                }
            },
            move |err| {
                let _ = err_app.emit(
                    "seraph://voice-error",
                    VoiceErrorPayload {
                        message: format!("Audio capture error: {err}"),
                    },
                );
            },
            None,
        );
        if let Ok(stream) = stream {
            let _ = stream.play();
            while handle.capturing.load(Ordering::SeqCst) {
                std::thread::sleep(Duration::from_millis(40));
            }
        }
    });

    true
}

pub fn stop_voice_capture() {
    let handle = audio_handle();
    if !handle.capturing.swap(false, Ordering::SeqCst) {
        return;
    }
    let samples = handle.samples.lock().map(|b| b.clone()).unwrap_or_default();
    let sample_rate = handle.sample_rate.lock().map(|r| *r).unwrap_or(16000);
    if samples.is_empty() {
        return;
    }
    let wav = encode_wav_pcm16_mono(&samples, sample_rate);
    if let (Some(app), Some(state)) = (LINUX_APP.get().cloned(), LINUX_STATE.get().cloned()) {
        tauri::async_runtime::spawn(async move {
            let session_id = state.active_session_id.read().await.clone();
            let speak = state.speak_enabled.load(Ordering::Relaxed);
            let frame = encode_audio_frame(&wav, session_id, speak);
            dispatch_voice_frame(app, state, frame, play_wav_bytes);
        });
    }
}

pub fn play_wav_bytes(wav: &[u8]) {
    let Ok(decoded) = decode_wav_pcm16(wav) else {
        return;
    };
    let handle = audio_handle();
    handle.barge_in_flag.store(false, Ordering::SeqCst);
    let samples = decoded.samples;
    std::thread::spawn(move || {
        let host = cpal::default_host();
        let Some(device) = host.default_output_device() else {
            return;
        };
        let Ok(config) = device.default_output_config() else {
            return;
        };
        let channels = config.channels() as usize;
        let mut cursor = 0usize;
        let len = samples.len();
        let stream = device.build_output_stream(
            &config.into(),
            move |out: &mut [f32], _| {
                for frame in out.chunks_mut(channels.max(1)) {
                    let val = if cursor < len && !handle.barge_in_flag.load(Ordering::SeqCst) {
                        let s = f32::from(samples[cursor]) / 32768.0;
                        cursor += 1;
                        s
                    } else {
                        0.0
                    };
                    for ch in frame {
                        *ch = val;
                    }
                }
            },
            |_| {},
            None,
        );
        if let Ok(stream) = stream {
            let _ = stream.play();
            while cursor < len && !handle.barge_in_flag.load(Ordering::SeqCst) {
                std::thread::sleep(Duration::from_millis(30));
            }
        }
        if let Some(app) = LINUX_APP.get() {
            let _ = app.emit(
                "seraph://voice-state",
                StateEventPayload {
                    state: "idle".to_string(),
                },
            );
        }
    });
}

pub fn barge_in_audio() {
    audio_handle().barge_in_flag.store(true, Ordering::SeqCst);
}
