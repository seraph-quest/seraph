use std::path::PathBuf;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use serde::{Deserialize, Serialize};
use seraph_core::config::{
    DesktopConfig, SttMode, VocabularyConfig, apply_vocabulary_corrections, default_config_dir,
};
use seraph_core::voice_ws::{VoiceClientFrame, VoiceWireEvent, send_single_voice_frame};
use seraph_protocol::edge::PairedEdgeCredentials;
use tauri::{AppHandle, Emitter};
use tokio::sync::{RwLock, mpsc};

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

pub struct AppState {
    pub config_dir: PathBuf,
    pub config: RwLock<DesktopConfig>,
    pub vocabulary: RwLock<VocabularyConfig>,
    pub credentials: RwLock<Option<PairedEdgeCredentials>>,
    pub active_session_id: RwLock<Option<String>>,
    pub speak_enabled: AtomicBool,
    pub last_hud_pop_ms: RwLock<Option<f64>>,
    pub edge_daemon_running: AtomicBool,
    pub mcp_bridge_running: AtomicBool,
    pub mcp_bridge_task: tokio::sync::Mutex<Option<tokio::task::JoinHandle<()>>>,
    pub http: reqwest::Client,
}

impl AppState {
    pub fn load_or_default() -> Self {
        let config_dir = default_config_dir();
        let config_path = config_dir.join("desktop.json");
        let vocab_path = config_dir.join("vocabulary.json");

        let config = DesktopConfig::load_from_path(&config_path).unwrap_or_default();
        let vocabulary = VocabularyConfig::load_or_default(&vocab_path).unwrap_or_default();
        let credentials = PairedEdgeCredentials::load_from_env(None).ok().flatten();

        let http = reqwest::Client::builder()
            .timeout(Duration::from_secs(30))
            .redirect(reqwest::redirect::Policy::none())
            .no_proxy()
            .build()
            .expect("reqwest client");

        let auto_speak = config.auto_speak;
        Self {
            config_dir,
            config: RwLock::new(config),
            vocabulary: RwLock::new(vocabulary),
            credentials: RwLock::new(credentials),
            active_session_id: RwLock::new(None),
            speak_enabled: AtomicBool::new(auto_speak),
            last_hud_pop_ms: RwLock::new(None),
            edge_daemon_running: AtomicBool::new(false),
            mcp_bridge_running: AtomicBool::new(false),
            mcp_bridge_task: tokio::sync::Mutex::new(None),
            http,
        }
    }

    pub fn config_path(&self) -> PathBuf {
        self.config_dir.join("desktop.json")
    }

    pub fn vocabulary_path(&self) -> PathBuf {
        self.config_dir.join("vocabulary.json")
    }
}

pub fn dispatch_voice_frame(
    app: AppHandle,
    state: Arc<AppState>,
    frame: VoiceClientFrame,
    play_audio: fn(&[u8]),
) {
    tauri::async_runtime::spawn(async move {
        let origin = { state.config.read().await.backend_origin.clone() };
        let creds = { state.credentials.read().await.clone() };
        let vocab = { state.vocabulary.read().await.clone() };

        let _ = app.emit(
            "seraph://voice-state",
            StateEventPayload {
                state: "thinking".to_string(),
            },
        );

        let (tx, mut rx) = mpsc::unbounded_channel::<VoiceWireEvent>();
        let app_clone = app.clone();
        let state_clone = Arc::clone(&state);

        let pump = tokio::spawn(async move {
            while let Some(ev) = rx.recv().await {
                match ev {
                    VoiceWireEvent::Status { state: st, .. } => {
                        let _ = app_clone.emit("seraph://voice-state", StateEventPayload { state: st });
                    }
                    VoiceWireEvent::Transcript { text, session_id, .. } => {
                        if let Some(sid) = session_id {
                            *state_clone.active_session_id.write().await = Some(sid);
                        }
                        let corrected = apply_vocabulary_corrections(&text, &vocab);
                        let _ = app_clone.emit(
                            "seraph://voice-transcript",
                            TextEventPayload { text: corrected },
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

        if let Err(err) = send_single_voice_frame(&origin, creds.as_ref(), frame, tx).await {
            let _ = app.emit(
                "seraph://voice-error",
                VoiceErrorPayload {
                    message: format!("Voice socket failed: {err}"),
                },
            );
            let _ = app.emit(
                "seraph://voice-state",
                StateEventPayload {
                    state: "alert".to_string(),
                },
            );
        }
        let _ = pump.await;
    });
}
