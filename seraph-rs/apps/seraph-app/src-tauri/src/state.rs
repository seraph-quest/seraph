use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU8, AtomicU64, Ordering};
use std::time::Duration;

use serde::{Deserialize, Serialize};
use seraph_core::config::{
    DesktopConfig, SttMode, VocabularyConfig, apply_vocabulary_corrections, default_config_dir,
};
#[cfg(not(any(target_os = "ios", target_os = "android")))]
use seraph_core::edge::EdgeMcpBridgeHandle;
use seraph_core::edge::resolve_desktop_request_origin;
use seraph_core::mobile_pairing::{MobilePairing, parse_mobile_pairing_json};
use seraph_core::voice_ws::{VoiceAuthMode, VoiceClientFrame, VoiceWireEvent, send_single_voice_frame};
use seraph_protocol::edge::PairedEdgeCredentials;
use tauri::{AppHandle, Emitter};
use tokio::sync::{RwLock, mpsc, oneshot};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DesktopStatusPayload {
    pub platform: String,
    pub stt_mode: SttMode,
    pub whisperkit_available: bool,
    pub apple_speech_available: bool,
    pub edge_paired: bool,
    pub edge_daemon_running: bool,
    pub mcp_bridge_running: bool,
    pub backend_origin: String,
    pub hotkey: String,
    pub last_hud_pop_ms: Option<f64>,
    pub auto_speak: bool,
    pub tts_voice: String,
    pub tts_speed: f32,
    pub voice_language: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct RmsEventPayload {
    pub rms: f32,
}

#[derive(Debug, Clone, Serialize)]
pub struct StateEventPayload {
    pub state: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct TextEventPayload {
    pub text: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub client_msg_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub session_id: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct SessionChangedPayload {
    pub session_id: Option<String>,
    pub seq: u64,
}

#[derive(Debug, Clone, Serialize)]
pub struct VoiceContentPayload {
    pub content: String,
    pub session_id: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct VoiceErrorPayload {
    pub message: String,
}

pub struct ActiveVoiceTurn {
    pub turn_seq: u64,
    pub barge_in_tx: Option<oneshot::Sender<()>>,
    pub task: tokio::task::JoinHandle<()>,
}

pub fn stt_mode_to_code(mode: SttMode) -> u8 {
    match mode {
        SttMode::WhisperkitAne => 0,
        SttMode::AppleSpeechOnDevice => 1,
        SttMode::JupyterRemoteWs => 2,
    }
}

pub fn code_to_stt_mode(code: u8) -> SttMode {
    match code {
        1 => SttMode::AppleSpeechOnDevice,
        2 => SttMode::JupyterRemoteWs,
        _ => SttMode::WhisperkitAne,
    }
}

pub struct AppState {
    pub config_dir: PathBuf,
    pub config: RwLock<DesktopConfig>,
    pub vocabulary: RwLock<VocabularyConfig>,
    pub credentials: RwLock<Option<PairedEdgeCredentials>>,
    pub mobile_pairing: RwLock<Option<MobilePairing>>,
    pub operator_cookie: RwLock<Option<String>>,
    pub active_session_id: RwLock<Option<String>>,
    pub session_seq: AtomicU64,
    pub speak_enabled: AtomicBool,
    pub stt_mode_code: AtomicU8,
    pub last_hud_pop_ms: RwLock<Option<f64>>,
    pub edge_daemon_running: AtomicBool,
    pub mcp_bridge_running: AtomicBool,
    #[cfg(not(any(target_os = "ios", target_os = "android")))]
    pub mcp_bridge_task: tokio::sync::Mutex<Option<EdgeMcpBridgeHandle>>,
    pub active_voice_turn: tokio::sync::Mutex<Option<ActiveVoiceTurn>>,
    pub voice_turn_seq: AtomicU64,
    pub http: reqwest::Client,
}

fn load_initial_mobile_pairing(config_dir: &Path) -> Option<MobilePairing> {
    #[cfg(target_os = "ios")]
    {
        let _ = config_dir;
        if let Some(raw) = crate::platform_ios::load_pairing_keychain() {
            if let Ok(parsed) = parse_mobile_pairing_json(&raw) {
                return Some(parsed);
            }
        }
        None
    }
    #[cfg(not(target_os = "ios"))]
    {
        let path = config_dir.join("mobile_pairing.json");
        if let Ok(raw) = std::fs::read_to_string(path) {
            if let Ok(parsed) = parse_mobile_pairing_json(&raw) {
                return Some(parsed);
            }
        }
        None
    }
}

#[cfg(not(target_os = "ios"))]
#[derive(Serialize, Deserialize)]
struct PersistedOperatorCookie {
    origin: String,
    cookie: String,
}

#[cfg(not(target_os = "ios"))]
fn normalize_cookie_origin(origin: &str) -> String {
    origin.trim().trim_end_matches('/').to_ascii_lowercase()
}

#[cfg(not(target_os = "ios"))]
fn parse_persisted_cookie_for_origin(raw: &str, expected_origin: &str) -> Option<String> {
    let parsed = serde_json::from_str::<PersistedOperatorCookie>(raw.trim()).ok()?;
    let expected = normalize_cookie_origin(expected_origin);
    let stored = normalize_cookie_origin(&parsed.origin);
    let cookie = parsed.cookie.trim();
    if expected.is_empty() || stored != expected || cookie.is_empty() {
        return None;
    }
    Some(cookie.to_string())
}

fn load_initial_operator_cookie(config_dir: &Path, expected_origin: &str) -> Option<String> {
    #[cfg(target_os = "ios")]
    {
        let _ = (config_dir, expected_origin);
        None
    }
    #[cfg(target_os = "macos")]
    {
        let legacy_path = config_dir.join("operator_session.cookie");
        if let Some(raw) = crate::platform_macos::load_operator_cookie_keychain() {
            if let Some(cookie) = parse_persisted_cookie_for_origin(&raw, expected_origin) {
                let _ = std::fs::remove_file(&legacy_path);
                return Some(cookie);
            }
            let _ = crate::platform_macos::delete_operator_cookie_keychain();
        }
        if let Ok(raw) = std::fs::read_to_string(&legacy_path) {
            if let Some(cookie) = parse_persisted_cookie_for_origin(&raw, expected_origin) {
                if let Ok(serialized) = serde_json::to_string(&PersistedOperatorCookie {
                    origin: normalize_cookie_origin(expected_origin),
                    cookie: cookie.clone(),
                }) {
                    if crate::platform_macos::save_operator_cookie_keychain(&serialized) {
                        let _ = std::fs::remove_file(&legacy_path);
                    }
                }
                return Some(cookie);
            }
            let _ = std::fs::remove_file(&legacy_path);
        }
        None
    }
    #[cfg(all(not(target_os = "macos"), not(target_os = "ios")))]
    {
        let path = config_dir.join("operator_session.cookie");
        let Ok(raw) = std::fs::read_to_string(&path) else {
            return None;
        };
        if let Some(cookie) = parse_persisted_cookie_for_origin(&raw, expected_origin) {
            return Some(cookie);
        }
        let _ = std::fs::remove_file(&path);
        None
    }
}

pub fn persist_operator_cookie(config_dir: &Path, origin: &str, cookie: Option<&str>) {
    #[cfg(target_os = "ios")]
    {
        let _ = (config_dir, origin, cookie);
    }
    #[cfg(not(target_os = "ios"))]
    {
        let legacy_path = config_dir.join("operator_session.cookie");
        let normalized_origin = normalize_cookie_origin(origin);
        match (
            normalized_origin.is_empty(),
            cookie.map(str::trim).filter(|s| !s.is_empty()),
        ) {
            (false, Some(val)) => {
                let payload = PersistedOperatorCookie {
                    origin: normalized_origin,
                    cookie: val.to_string(),
                };
                let Ok(serialized) = serde_json::to_string(&payload) else {
                    return;
                };
                #[cfg(target_os = "macos")]
                {
                    if crate::platform_macos::save_operator_cookie_keychain(&serialized) {
                        let _ = std::fs::remove_file(&legacy_path);
                    }
                }
                #[cfg(not(target_os = "macos"))]
                {
                    let _ = seraph_core::config::write_atomic_private(
                        &legacy_path,
                        serialized.as_bytes(),
                    );
                }
            }
            _ => {
                #[cfg(target_os = "macos")]
                {
                    let _ = crate::platform_macos::delete_operator_cookie_keychain();
                }
                let _ = std::fs::remove_file(legacy_path);
            }
        }
    }
}

impl AppState {
    pub fn load_or_default() -> Self {
        let config_dir = default_config_dir();
        let config_path = config_dir.join("desktop.json");
        let vocab_path = config_dir.join("vocabulary.json");

        let config = DesktopConfig::load_from_path(&config_path).unwrap_or_default();
        let vocabulary = VocabularyConfig::load_or_default(&vocab_path).unwrap_or_default();
        let credentials = PairedEdgeCredentials::load_from_env(None).ok().flatten();
        let mobile_pairing = load_initial_mobile_pairing(&config_dir);
        let operator_cookie = load_initial_operator_cookie(&config_dir, &config.backend_origin);

        let http = reqwest::Client::builder()
            .timeout(Duration::from_secs(30))
            .redirect(reqwest::redirect::Policy::none())
            .no_proxy()
            .build()
            .expect("reqwest client");

        let auto_speak = config.auto_speak;
        let stt_code = stt_mode_to_code(config.stt_mode);
        Self {
            config_dir,
            config: RwLock::new(config),
            vocabulary: RwLock::new(vocabulary),
            credentials: RwLock::new(credentials),
            mobile_pairing: RwLock::new(mobile_pairing),
            operator_cookie: RwLock::new(operator_cookie),
            active_session_id: RwLock::new(None),
            session_seq: AtomicU64::new(0),
            speak_enabled: AtomicBool::new(auto_speak),
            stt_mode_code: AtomicU8::new(stt_code),
            last_hud_pop_ms: RwLock::new(None),
            edge_daemon_running: AtomicBool::new(false),
            mcp_bridge_running: AtomicBool::new(false),
            #[cfg(not(any(target_os = "ios", target_os = "android")))]
            mcp_bridge_task: tokio::sync::Mutex::new(None),
            active_voice_turn: tokio::sync::Mutex::new(None),
            voice_turn_seq: AtomicU64::new(0),
            http,
        }
    }

    pub fn config_path(&self) -> PathBuf {
        self.config_dir.join("desktop.json")
    }

    pub fn vocabulary_path(&self) -> PathBuf {
        self.config_dir.join("vocabulary.json")
    }

    pub async fn effective_backend_origin(&self) -> String {
        if let Some(pairing) = self.mobile_pairing.read().await.as_ref() {
            return pairing.origin.clone();
        }
        self.config.read().await.backend_origin.clone()
    }

    pub async fn voice_auth_mode(&self, backend_origin: &str) -> Result<VoiceAuthMode, String> {
        if let Some(pairing) = self.mobile_pairing.read().await.clone() {
            return Ok(VoiceAuthMode::CoachPhonePairing {
                pairing_id: pairing.pairing_id,
                bearer_token: pairing.credential,
            });
        }
        let req_origin = resolve_desktop_request_origin(backend_origin)?;
        if let Some(cookie) = self.operator_cookie.read().await.clone() {
            return Ok(VoiceAuthMode::OperatorSessionCookie {
                origin: req_origin,
                cookie_header: cookie,
            });
        }
        Ok(VoiceAuthMode::LoopbackLocal { origin: req_origin })
    }
}

pub async fn barge_in_active_voice_turn(state: &Arc<AppState>) {
    let prev = { state.active_voice_turn.lock().await.take() };
    if let Some(mut turn) = prev {
        if let Some(tx) = turn.barge_in_tx.take() {
            let _ = tx.send(());
        }
        let mut handle = turn.task;
        if tokio::time::timeout(Duration::from_millis(800), &mut handle)
            .await
            .is_err()
        {
            handle.abort();
        }
    }
}

pub fn dispatch_voice_frame(
    app: AppHandle,
    state: Arc<AppState>,
    mut frame: VoiceClientFrame,
    play_audio: fn(&[u8]),
) {
    tauri::async_runtime::spawn(async move {
        barge_in_active_voice_turn(&state).await;

        let turn_seq = state.voice_turn_seq.fetch_add(1, Ordering::SeqCst) + 1;
        let (barge_tx, barge_rx) = oneshot::channel::<()>();

        let cfg = state.config.read().await.clone();
        let configured_lang = if cfg.voice_language == "auto" {
            None
        } else {
            Some(cfg.voice_language.clone())
        };
        let configured_speed = if cfg.tts_speed.is_finite() {
            cfg.tts_speed.clamp(0.5, 2.0)
        } else {
            1.0
        };
        match &mut frame {
            VoiceClientFrame::Turn {
                voice,
                speed,
                language,
                ..
            } => {
                if voice.is_none() {
                    *voice = Some(cfg.tts_voice.clone());
                }
                *speed = configured_speed;
                if language.is_none() {
                    *language = configured_lang.clone();
                }
            }
            VoiceClientFrame::Audio {
                voice,
                speed,
                language,
                ..
            } => {
                if voice.is_none() {
                    *voice = Some(cfg.tts_voice.clone());
                }
                *speed = configured_speed;
                if language.is_none() {
                    *language = configured_lang.clone();
                }
            }
            VoiceClientFrame::BargeIn | VoiceClientFrame::Ping => {}
        }

        let origin = state.effective_backend_origin().await;
        let auth_mode = match state.voice_auth_mode(&origin).await {
            Ok(m) => m,
            Err(err) => {
                let _ = app.emit(
                    "seraph://voice-error",
                    VoiceErrorPayload {
                        message: format!("Invalid backend origin: {err}"),
                    },
                );
                let _ = app.emit(
                    "seraph://voice-state",
                    StateEventPayload {
                        state: "alert".to_string(),
                    },
                );
                return;
            }
        };
        let vocab = { state.vocabulary.read().await.clone() };

        let _ = app.emit(
            "seraph://voice-state",
            StateEventPayload {
                state: "thinking".to_string(),
            },
        );

        let app_for_task = app.clone();
        let state_for_task = Arc::clone(&state);

        let task = tokio::spawn(async move {
            let (tx, mut rx) = mpsc::unbounded_channel::<VoiceWireEvent>();
            let app_clone = app_for_task.clone();
            let state_clone = Arc::clone(&state_for_task);

            let pump = tokio::spawn(async move {
                while let Some(ev) = rx.recv().await {
                    if state_clone.voice_turn_seq.load(Ordering::SeqCst) != turn_seq {
                        break;
                    }
                    match ev {
                        VoiceWireEvent::Status { state: st, .. } => {
                            let _ = app_clone.emit("seraph://voice-state", StateEventPayload { state: st });
                        }
                        VoiceWireEvent::Transcript { text, session_id, .. } => {
                            let resolved_sid = if let Some(sid) = session_id {
                                *state_clone.active_session_id.write().await = Some(sid.clone());
                                Some(sid)
                            } else {
                                state_clone.active_session_id.read().await.clone()
                            };
                            let corrected = apply_vocabulary_corrections(&text, &vocab);
                            let _ = app_clone.emit(
                                "seraph://voice-transcript",
                                TextEventPayload {
                                    text: corrected,
                                    client_msg_id: None,
                                    session_id: resolved_sid,
                                },
                            );
                        }
                        VoiceWireEvent::Delta { content, session_id, .. } => {
                            let _ = app_clone.emit(
                                "seraph://voice-delta",
                                VoiceContentPayload {
                                    content,
                                    session_id,
                                },
                            );
                        }
                        VoiceWireEvent::AudioChunk { wav_bytes, .. } => {
                            if state_clone.speak_enabled.load(Ordering::Relaxed) {
                                let _ = app_clone.emit(
                                    "seraph://voice-state",
                                    StateEventPayload {
                                        state: "speaking".to_string(),
                                    },
                                );
                                play_audio(&wav_bytes);
                            }
                        }
                        VoiceWireEvent::Final { content, session_id, .. } => {
                            if let Some(ref sid) = session_id {
                                *state_clone.active_session_id.write().await = Some(sid.clone());
                            }
                            let _ = app_clone.emit(
                                "seraph://voice-final",
                                VoiceContentPayload {
                                    content,
                                    session_id,
                                },
                            );
                            let _ = app_clone.emit(
                                "seraph://voice-state",
                                StateEventPayload {
                                    state: "idle".to_string(),
                                },
                            );
                        }
                        VoiceWireEvent::Interrupted { .. } => {
                            let _ = app_clone.emit(
                                "seraph://voice-state",
                                StateEventPayload {
                                    state: "idle".to_string(),
                                },
                            );
                        }
                        VoiceWireEvent::Error { message, .. } => {
                            let _ = app_clone.emit("seraph://voice-error", VoiceErrorPayload { message });
                            let _ = app_clone.emit(
                                "seraph://voice-state",
                                StateEventPayload {
                                    state: "alert".to_string(),
                                },
                            );
                        }
                        VoiceWireEvent::Pong => {}
                    }
                }
            });

            if let Err(err) =
                send_single_voice_frame(&origin, Some(&auth_mode), frame, tx, Some(barge_rx)).await
            {
                if state_for_task.voice_turn_seq.load(Ordering::SeqCst) == turn_seq {
                    let is_auth_rejection = matches!(err.http_status_code(), Some(401 | 403));
                    let message = if is_auth_rejection {
                        if state_for_task.mobile_pairing.read().await.is_some() {
                            "Tailscale pairing expired or rejected — open Armory and paste a fresh pairing code."
                                .to_string()
                        } else {
                            *state_for_task.operator_cookie.write().await = None;
                            persist_operator_cookie(&state_for_task.config_dir, &origin, None);
                            "Sign in required — click Open Armory and enter your Operator Password."
                                .to_string()
                        }
                    } else {
                        format!("Voice socket failed: {err}")
                    };
                    let _ = app_for_task.emit(
                        "seraph://voice-error",
                        VoiceErrorPayload { message },
                    );
                    let _ = app_for_task.emit(
                        "seraph://voice-state",
                        StateEventPayload {
                            state: "alert".to_string(),
                        },
                    );
                }
            }
            let _ = pump.await;

            let mut guard = state_for_task.active_voice_turn.lock().await;
            if guard.as_ref().is_some_and(|t| t.turn_seq == turn_seq) {
                guard.take();
            }
        });

        let mut guard = state.active_voice_turn.lock().await;
        if state.voice_turn_seq.load(Ordering::SeqCst) == turn_seq {
            *guard = Some(ActiveVoiceTurn {
                turn_seq,
                barge_in_tx: Some(barge_tx),
                task,
            });
        } else {
            task.abort();
        }
    });
}
