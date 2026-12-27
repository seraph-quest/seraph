#![cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Sender};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use cpal::SampleFormat;
use cpal::traits::{DeviceTrait, HostTrait, StreamTrait};
use seraph_core::audio::{compute_rms_f32, decode_wav_pcm16, encode_wav_pcm16_mono};
use seraph_core::config::{SttMode, VocabularyConfig, apply_vocabulary_corrections};
use seraph_core::voice_ws::encode_audio_frame;
use tauri::{AppHandle, Emitter, Manager};
use tauri_plugin_global_shortcut::{GlobalShortcutExt, ShortcutState};

use crate::state::{
    AppState, RmsEventPayload, StateEventPayload, VoiceErrorPayload, dispatch_voice_frame,
};

static LINUX_APP: OnceLock<AppHandle> = OnceLock::new();
static LINUX_STATE: OnceLock<Arc<AppState>> = OnceLock::new();
static PLAYBACK_TX: OnceLock<Sender<Vec<u8>>> = OnceLock::new();
static LINUX_VOCABULARY: OnceLock<Mutex<VocabularyConfig>> = OnceLock::new();
static LINUX_VOICE_LANGUAGE: OnceLock<Mutex<String>> = OnceLock::new();
static REGISTERED_HOTKEY: OnceLock<Mutex<Option<String>>> = OnceLock::new();

fn vocabulary_store() -> &'static Mutex<VocabularyConfig> {
    LINUX_VOCABULARY.get_or_init(|| Mutex::new(VocabularyConfig::default()))
}

fn voice_language_store() -> &'static Mutex<String> {
    LINUX_VOICE_LANGUAGE.get_or_init(|| Mutex::new("auto".to_string()))
}

fn registered_hotkey_store() -> &'static Mutex<Option<String>> {
    REGISTERED_HOTKEY.get_or_init(|| Mutex::new(None))
}

fn normalize_voice_language(lang: &str) -> String {
    let cleaned = lang.trim().to_ascii_lowercase();
    if cleaned.is_empty() {
        "auto".to_string()
    } else {
        cleaned
    }
}

pub fn set_voice_language(lang: &str) {
    let normalized = normalize_voice_language(lang);
    if let Ok(mut guard) = voice_language_store().lock() {
        *guard = normalized;
    }
}

pub fn current_voice_language() -> String {
    voice_language_store()
        .lock()
        .map(|guard| guard.clone())
        .unwrap_or_else(|_| "auto".to_string())
}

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

pub fn init_linux_bridge(
    app: &AppHandle,
    state: Arc<AppState>,
    hotkey: &str,
    voice_language: &str,
) {
    let _ = LINUX_APP.set(app.clone());
    if let Ok(vocab) = state.vocabulary.try_read() {
        push_vocabulary(&vocab);
    }
    set_voice_language(voice_language);
    let _ = LINUX_STATE.set(Arc::clone(&state));
    if !register_hotkey(app, hotkey) {
        state.set_hotkey_status(
            false,
            Some(format!(
                "Could not register talk shortcut '{hotkey}'. Another app may already be using it."
            )),
        );
    } else {
        state.set_hotkey_status(true, None);
    }
    if let Some(main_win) = app.get_webview_window("main") {
        let _ = main_win.show();
    }
}

fn bind_hud_shortcut(app: &AppHandle, shortcut_str: &str) -> bool {
    let app_handle = app.clone();
    app.global_shortcut()
        .on_shortcut(shortcut_str, move |_app, _shortcut, event| {
            if event.state == ShortcutState::Pressed {
                let _ = toggle_hud(&app_handle);
            }
        })
        .is_ok()
}

pub fn register_hotkey(app: &AppHandle, hotkey: &str) -> bool {
    let shortcut_str = hotkey.trim();
    if shortcut_str.is_empty() {
        return false;
    }
    let previous = registered_hotkey_store()
        .lock()
        .ok()
        .and_then(|guard| guard.clone());
    if previous.as_deref() == Some(shortcut_str) {
        return true;
    }
    // Unregister only Seraph's previously bound shortcut — never wipe unrelated shortcuts.
    if let Some(prev) = previous.as_deref() {
        let _ = app.global_shortcut().unregister(prev);
    }
    if bind_hud_shortcut(app, shortcut_str) {
        if let Ok(mut guard) = registered_hotkey_store().lock() {
            *guard = Some(shortcut_str.to_string());
        }
        return true;
    }
    if let Some(prev) = previous.as_deref() {
        if !bind_hud_shortcut(app, prev) {
            if let Ok(mut guard) = registered_hotkey_store().lock() {
                *guard = None;
            }
        }
    }
    false
}

pub fn toggle_hud(app: &AppHandle) -> f64 {
    let start = Instant::now();
    if let Some(win) = app.get_webview_window("hud") {
        let visible = win.is_visible().unwrap_or(false);
        if visible {
            let _ = win.hide();
            let _ = app.emit("seraph://hud-visibility", false);
        } else {
            let _ = win.show();
            let _ = win.set_focus();
            let _ = app.emit("seraph://hud-visibility", true);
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

pub fn push_vocabulary(vocab: &VocabularyConfig) {
    if let Ok(mut guard) = vocabulary_store().lock() {
        *guard = vocab.clone();
    }
}

pub fn apply_linux_vocabulary(text: &str) -> String {
    let vocab = vocabulary_store()
        .lock()
        .map(|guard| guard.clone())
        .unwrap_or_default();
    apply_vocabulary_corrections(text, &vocab)
}

fn push_mono_f32(app: &AppHandle, handle: &LinuxAudioHandle, mono: &[f32]) {
    let rms = compute_rms_f32(mono);
    let _ = app.emit("seraph://voice-rms", RmsEventPayload { rms });
    if let Ok(mut buf) = handle.samples.lock() {
        for &s in mono {
            let clamped = s.clamp(-1.0, 1.0);
            buf.push((clamped * 32767.0) as i16);
        }
    }
}

pub fn start_voice_capture(_stt_mode: SttMode) -> bool {
    let handle = audio_handle();
    if handle.capturing.swap(true, Ordering::SeqCst) {
        return true;
    }
    if let Ok(mut buf) = handle.samples.lock() {
        buf.clear();
    }

    let Some(app) = LINUX_APP.get().cloned() else {
        handle.capturing.store(false, Ordering::SeqCst);
        return false;
    };

    std::thread::spawn(move || {
        struct CaptureGuard(&'static LinuxAudioHandle);
        impl Drop for CaptureGuard {
            fn drop(&mut self) {
                self.0.capturing.store(false, Ordering::SeqCst);
            }
        }
        let _guard = CaptureGuard(handle);

        let host = cpal::default_host();
        let Some(device) = host.default_input_device() else {
            let _ = app.emit(
                "seraph://voice-error",
                VoiceErrorPayload {
                    message: "No audio input device available.".to_string(),
                },
            );
            let _ = app.emit(
                "seraph://voice-state",
                StateEventPayload {
                    state: "alert".to_string(),
                },
            );
            return;
        };
        let Ok(config) = device.default_input_config() else {
            let _ = app.emit(
                "seraph://voice-error",
                VoiceErrorPayload {
                    message: "Default audio input configuration unavailable.".to_string(),
                },
            );
            return;
        };
        if let Ok(mut sr) = handle.sample_rate.lock() {
            *sr = config.sample_rate().0;
        }
        let sample_format = config.sample_format();
        let channels = (config.channels() as usize).max(1);
        let stream_config = config.into();
        let err_app = app.clone();
        let app_cb = app.clone();
        let err_fn = move |err: cpal::StreamError| {
            let _ = err_app.emit(
                "seraph://voice-error",
                VoiceErrorPayload {
                    message: format!("Audio capture error: {err}"),
                },
            );
        };

        let stream_result = match sample_format {
            SampleFormat::F32 => device.build_input_stream(
                &stream_config,
                move |data: &[f32], _| {
                    let mono: Vec<f32> = data.chunks(channels).map(|f| f[0]).collect();
                    push_mono_f32(&app_cb, handle, &mono);
                },
                err_fn,
                None,
            ),
            SampleFormat::I16 => device.build_input_stream(
                &stream_config,
                move |data: &[i16], _| {
                    let mono: Vec<f32> = data.chunks(channels).map(|f| f32::from(f[0]) / 32768.0).collect();
                    push_mono_f32(&app_cb, handle, &mono);
                },
                err_fn,
                None,
            ),
            SampleFormat::U16 => device.build_input_stream(
                &stream_config,
                move |data: &[u16], _| {
                    let mono: Vec<f32> = data
                        .chunks(channels)
                        .map(|f| (f32::from(f[0]) - 32768.0) / 32768.0)
                        .collect();
                    push_mono_f32(&app_cb, handle, &mono);
                },
                err_fn,
                None,
            ),
            other => {
                let _ = app.emit(
                    "seraph://voice-error",
                    VoiceErrorPayload {
                        message: format!("Unsupported input sample format: {other:?}"),
                    },
                );
                return;
            }
        };

        let stream = match stream_result {
            Ok(s) => s,
            Err(err) => {
                let _ = app.emit(
                    "seraph://voice-error",
                    VoiceErrorPayload {
                        message: format!("Failed starting audio input stream: {err}"),
                    },
                );
                return;
            }
        };

        if let Err(err) = stream.play() {
            let _ = app.emit(
                "seraph://voice-error",
                VoiceErrorPayload {
                    message: format!("Failed playing audio input stream: {err}"),
                },
            );
            return;
        }

        while handle.capturing.load(Ordering::SeqCst) {
            std::thread::sleep(Duration::from_millis(40));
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
        if let Some(app) = LINUX_APP.get() {
            let _ = app.emit(
                "seraph://voice-state",
                StateEventPayload {
                    state: "idle".to_string(),
                },
            );
        }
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

fn resample_wav_to_mono_f32(samples: &[i16], src_channels: u16, src_rate: u32, dst_rate: u32) -> Vec<f32> {
    let ch = (src_channels as usize).max(1);
    let mono: Vec<f32> = samples
        .chunks(ch)
        .map(|frame| f32::from(frame[0]) / 32768.0)
        .collect();
    if mono.is_empty() || src_rate == 0 || dst_rate == 0 || src_rate == dst_rate {
        return mono;
    }
    let ratio = src_rate as f64 / dst_rate as f64;
    let out_len = ((mono.len() as f64) / ratio).ceil().max(1.0) as usize;
    let mut out = Vec::with_capacity(out_len);
    for i in 0..out_len {
        let pos = (i as f64) * ratio;
        let idx = (pos.floor() as usize).min(mono.len() - 1);
        let next = (idx + 1).min(mono.len() - 1);
        let frac = (pos - (idx as f64)) as f32;
        out.push(mono[idx] * (1.0 - frac) + mono[next] * frac);
    }
    out
}

fn play_chunk_sync(wav: &[u8]) {
    let Ok(decoded) = decode_wav_pcm16(wav) else {
        return;
    };
    let handle = audio_handle();
    if handle.barge_in_flag.load(Ordering::SeqCst) {
        return;
    }
    let host = cpal::default_host();
    let Some(device) = host.default_output_device() else {
        return;
    };
    let Ok(config) = device.default_output_config() else {
        return;
    };
    let dst_rate = config.sample_rate().0;
    let dst_channels = (config.channels() as usize).max(1);
    let sample_format = config.sample_format();
    let samples = resample_wav_to_mono_f32(
        &decoded.samples,
        decoded.channels,
        decoded.sample_rate,
        dst_rate,
    );
    let len = samples.len();
    let cursor = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let stream_config = config.into();

    let stream = match sample_format {
        SampleFormat::F32 => {
            let cur = Arc::clone(&cursor);
            device.build_output_stream(
                &stream_config,
                move |out: &mut [f32], _| {
                    for frame in out.chunks_mut(dst_channels) {
                        let i = cur.fetch_add(1, Ordering::Relaxed);
                        let val = if i < len && !handle.barge_in_flag.load(Ordering::SeqCst) {
                            samples[i]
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
            )
        }
        SampleFormat::I16 => {
            let cur = Arc::clone(&cursor);
            device.build_output_stream(
                &stream_config,
                move |out: &mut [i16], _| {
                    for frame in out.chunks_mut(dst_channels) {
                        let i = cur.fetch_add(1, Ordering::Relaxed);
                        let val = if i < len && !handle.barge_in_flag.load(Ordering::SeqCst) {
                            (samples[i].clamp(-1.0, 1.0) * 32767.0) as i16
                        } else {
                            0
                        };
                        for ch in frame {
                            *ch = val;
                        }
                    }
                },
                |_| {},
                None,
            )
        }
        SampleFormat::U16 => {
            let cur = Arc::clone(&cursor);
            device.build_output_stream(
                &stream_config,
                move |out: &mut [u16], _| {
                    for frame in out.chunks_mut(dst_channels) {
                        let i = cur.fetch_add(1, Ordering::Relaxed);
                        let val = if i < len && !handle.barge_in_flag.load(Ordering::SeqCst) {
                            ((samples[i].clamp(-1.0, 1.0) * 32767.0) + 32768.0) as u16
                        } else {
                            32768
                        };
                        for ch in frame {
                            *ch = val;
                        }
                    }
                },
                |_| {},
                None,
            )
        }
        _ => return,
    };

    if let Ok(stream) = stream {
        let _ = stream.play();
        while cursor.load(Ordering::Relaxed) < len && !handle.barge_in_flag.load(Ordering::SeqCst) {
            std::thread::sleep(Duration::from_millis(25));
        }
    }
}

fn playback_sender() -> &'static Sender<Vec<u8>> {
    PLAYBACK_TX.get_or_init(|| {
        let (tx, rx) = mpsc::channel::<Vec<u8>>();
        std::thread::spawn(move || {
            while let Ok(wav) = rx.recv() {
                play_chunk_sync(&wav);
                if let Some(app) = LINUX_APP.get() {
                    let _ = app.emit(
                        "seraph://voice-state",
                        StateEventPayload {
                            state: "idle".to_string(),
                        },
                    );
                }
            }
        });
        tx
    })
}

pub fn play_wav_bytes(wav: &[u8]) {
    audio_handle().barge_in_flag.store(false, Ordering::SeqCst);
    let _ = playback_sender().send(wav.to_vec());
}

pub fn barge_in_audio() {
    audio_handle().barge_in_flag.store(true, Ordering::SeqCst);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn linux_vocabulary_store_updates_and_applies_replacements() {
        let mut vocab = VocabularyConfig::default();
        vocab.replacements.insert("saraf".to_string(), "Seraph".to_string());
        push_vocabulary(&vocab);
        assert_eq!(apply_linux_vocabulary("hello saraf!"), "hello Seraph!");
    }

    #[test]
    fn linux_voice_language_store_normalizes_and_defaults_to_auto() {
        set_voice_language("  EN-US  ");
        assert_eq!(current_voice_language(), "en-us");
        set_voice_language("   ");
        assert_eq!(current_voice_language(), "auto");
    }
}
