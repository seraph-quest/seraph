//! Async Rust WebSocket client for `/ws/voice` (text turns, fallback audio turns, and barge-in).

use base64::Engine;
use base64::engine::general_purpose::STANDARD as BASE64;
use futures_util::{SinkExt, StreamExt};
use serde::{Deserialize, Serialize};
use seraph_protocol::edge::validate_backend_origin;
use thiserror::Error;
use tokio::sync::{mpsc, oneshot};
use tokio_tungstenite::tungstenite::Message;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::handshake::client::Request as WsRequest;
use url::Url;

#[derive(Debug, Error)]
pub enum VoiceWsError {
    #[error("invalid origin: {0}")]
    InvalidOrigin(String),
    #[error("websocket error: {0}")]
    WebSocket(#[from] tokio_tungstenite::tungstenite::Error),
    #[error("json error: {0}")]
    Json(#[from] serde_json::Error),
    #[error("invalid base64 audio: {0}")]
    Base64(#[from] base64::DecodeError),
}

impl VoiceWsError {
    /// Return the HTTP status code when the WebSocket handshake failed with an HTTP response.
    pub fn http_status_code(&self) -> Option<u16> {
        match self {
            Self::WebSocket(tokio_tungstenite::tungstenite::Error::Http(resp)) => {
                Some(resp.status().as_u16())
            }
            _ => None,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum VoiceAuthMode {
    LoopbackLocal { origin: String },
    OperatorSessionCookie { origin: String, cookie_header: String },
    CoachPhonePairing { pairing_id: String, bearer_token: String },
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "type")]
pub enum VoiceClientFrame {
    #[serde(rename = "voice.turn")]
    Turn {
        text: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        session_id: Option<String>,
        speak: bool,
        #[serde(skip_serializing_if = "Option::is_none")]
        voice: Option<String>,
        speed: f32,
        #[serde(skip_serializing_if = "Option::is_none")]
        language: Option<String>,
    },
    #[serde(rename = "voice.audio")]
    Audio {
        audio_base64: String,
        mime_type: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        session_id: Option<String>,
        speak: bool,
        #[serde(skip_serializing_if = "Option::is_none")]
        voice: Option<String>,
        speed: f32,
        #[serde(skip_serializing_if = "Option::is_none")]
        language: Option<String>,
    },
    #[serde(rename = "voice.barge_in")]
    BargeIn,
    #[serde(rename = "voice.ping")]
    Ping,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum VoiceWireEvent {
    Status { turn_id: Option<String>, state: String },
    Transcript { turn_id: Option<String>, text: String, session_id: Option<String> },
    Delta { turn_id: Option<String>, content: String, session_id: Option<String> },
    AudioChunk { turn_id: Option<String>, wav_bytes: Vec<u8> },
    Final { turn_id: Option<String>, content: String, session_id: Option<String> },
    Interrupted { turn_id: Option<String>, reason: String },
    Error { turn_id: Option<String>, code: String, message: String },
    Pong,
}

pub fn build_voice_ws_url(raw_origin: &str) -> Result<String, VoiceWsError> {
    let (origin, _) = validate_backend_origin(raw_origin)
        .map_err(|e| VoiceWsError::InvalidOrigin(e.to_string()))?;
    let mut url = Url::parse(&origin).map_err(|e| VoiceWsError::InvalidOrigin(e.to_string()))?;
    let ws_scheme = if url.scheme() == "https" { "wss" } else { "ws" };
    url.set_scheme(ws_scheme)
        .map_err(|_| VoiceWsError::InvalidOrigin("failed setting ws scheme".into()))?;
    url.set_path("/ws/voice");
    Ok(url.to_string())
}

pub fn build_voice_request(
    raw_origin: &str,
    auth: Option<&VoiceAuthMode>,
) -> Result<WsRequest, VoiceWsError> {
    let ws_url = build_voice_ws_url(raw_origin)?;
    let (canonical_origin, _) = validate_backend_origin(raw_origin)
        .map_err(|e| VoiceWsError::InvalidOrigin(e.to_string()))?;
    let mut request = ws_url.into_client_request()?;

    match auth {
        Some(VoiceAuthMode::CoachPhonePairing { pairing_id, bearer_token }) => {
            if let Ok(val) = format!("Bearer {bearer_token}").parse() {
                request.headers_mut().insert("authorization", val);
            }
            if let Ok(val) = pairing_id.parse() {
                request.headers_mut().insert("x-seraph-coach-pairing", val);
            }
        }
        Some(VoiceAuthMode::OperatorSessionCookie { origin, cookie_header }) => {
            if let Ok(val) = origin.trim_end_matches('/').parse() {
                request.headers_mut().insert("origin", val);
            }
            if let Ok(val) = cookie_header.parse() {
                request.headers_mut().insert("cookie", val);
            }
        }
        Some(VoiceAuthMode::LoopbackLocal { origin }) => {
            if let Ok(val) = origin.trim_end_matches('/').parse() {
                request.headers_mut().insert("origin", val);
            }
        }
        None => {
            if let Ok(val) = canonical_origin.trim_end_matches('/').parse() {
                request.headers_mut().insert("origin", val);
            }
        }
    }

    Ok(request)
}

pub fn parse_server_frame(raw: &str) -> Result<Option<VoiceWireEvent>, VoiceWsError> {
    let val: serde_json::Value = serde_json::from_str(raw)?;
    let msg_type = val.get("type").and_then(|v| v.as_str()).unwrap_or("");
    let turn_id = val
        .get("turn_id")
        .and_then(|v| v.as_str())
        .map(str::to_string);
    let session_id = val
        .get("session_id")
        .and_then(|v| v.as_str())
        .map(str::to_string);

    let event = match msg_type {
        "voice.pong" => Some(VoiceWireEvent::Pong),
        "voice.status" => Some(VoiceWireEvent::Status {
            turn_id,
            state: val
                .get("state")
                .and_then(|v| v.as_str())
                .unwrap_or("idle")
                .to_string(),
        }),
        "voice.transcript" => Some(VoiceWireEvent::Transcript {
            turn_id,
            text: val
                .get("text")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            session_id,
        }),
        "voice.delta" => Some(VoiceWireEvent::Delta {
            turn_id,
            content: val
                .get("content")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            session_id,
        }),
        "voice.audio_chunk" => {
            let b64 = val
                .get("audio_base64")
                .and_then(|v| v.as_str())
                .unwrap_or("");
            if b64.is_empty() {
                None
            } else {
                let wav_bytes = BASE64.decode(b64)?;
                Some(VoiceWireEvent::AudioChunk { turn_id, wav_bytes })
            }
        }
        "voice.final" => Some(VoiceWireEvent::Final {
            turn_id,
            content: val
                .get("content")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            session_id,
        }),
        "voice.interrupted" => Some(VoiceWireEvent::Interrupted {
            turn_id,
            reason: val
                .get("reason")
                .and_then(|v| v.as_str())
                .unwrap_or("barge_in")
                .to_string(),
        }),
        "voice.error" => Some(VoiceWireEvent::Error {
            turn_id,
            code: val
                .get("code")
                .and_then(|v| v.as_str())
                .unwrap_or("voice_error")
                .to_string(),
            message: val
                .get("message")
                .and_then(|v| v.as_str())
                .unwrap_or("Voice request failed.")
                .to_string(),
        }),
        _ => None,
    };
    Ok(event)
}

pub fn encode_audio_frame(
    wav_bytes: &[u8],
    session_id: Option<String>,
    speak: bool,
) -> VoiceClientFrame {
    VoiceClientFrame::Audio {
        audio_base64: BASE64.encode(wav_bytes),
        mime_type: "audio/wav".to_string(),
        session_id,
        speak,
        voice: None,
        speed: 1.0,
        language: None,
    }
}

pub async fn send_single_voice_frame(
    raw_origin: &str,
    auth: Option<&VoiceAuthMode>,
    frame: VoiceClientFrame,
    event_tx: mpsc::UnboundedSender<VoiceWireEvent>,
    mut barge_in_rx: Option<oneshot::Receiver<()>>,
) -> Result<(), VoiceWsError> {
    let request = build_voice_request(raw_origin, auth)?;
    let (mut ws_stream, _) = tokio_tungstenite::connect_async(request).await?;
    let payload = serde_json::to_string(&frame)?;
    ws_stream.send(Message::Text(payload.into())).await?;

    loop {
        tokio::select! {
            _ = async {
                if let Some(ref mut rx) = barge_in_rx {
                    let _ = rx.await;
                } else {
                    std::future::pending::<()>().await;
                }
            } => {
                let barge_payload = serde_json::to_string(&VoiceClientFrame::BargeIn)?;
                let _ = ws_stream.send(Message::Text(barge_payload.into())).await;
                break;
            }
            maybe_msg = ws_stream.next() => {
                let Some(msg) = maybe_msg else {
                    break;
                };
                match msg? {
                    Message::Text(txt) => {
                        if let Some(ev) = parse_server_frame(&txt)? {
                            let is_terminal = matches!(
                                ev,
                                VoiceWireEvent::Final { .. }
                                    | VoiceWireEvent::Interrupted { .. }
                                    | VoiceWireEvent::Error { .. }
                            );
                            let _ = event_tx.send(ev);
                            if is_terminal {
                                break;
                            }
                        }
                    }
                    Message::Close(_) => break,
                    _ => {}
                }
            }
        }
    }
    let _ = ws_stream.close(None).await;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn builds_ws_and_wss_urls() {
        assert_eq!(
            build_voice_ws_url("http://127.0.0.1:8004").expect("ws"),
            "ws://127.0.0.1:8004/ws/voice"
        );
        assert_eq!(
            build_voice_ws_url("https://jupyter.tailc2cf6a.ts.net").expect("wss"),
            "wss://jupyter.tailc2cf6a.ts.net/ws/voice"
        );
    }

    #[test]
    fn builds_voice_requests_for_all_auth_modes() {
        let local = build_voice_request(
            "http://127.0.0.1:8004",
            Some(&VoiceAuthMode::LoopbackLocal {
                origin: "http://127.0.0.1:8004".to_string(),
            }),
        )
        .expect("local");
        assert_eq!(local.headers().get("origin").unwrap(), "http://127.0.0.1:8004");
        assert!(local.headers().get("x-seraph-node-device").is_none());

        let cookie_req = build_voice_request(
            "https://jupyter.tailc2cf6a.ts.net",
            Some(&VoiceAuthMode::OperatorSessionCookie {
                origin: "https://jupyter.tailc2cf6a.ts.net".to_string(),
                cookie_header: "seraph_operator_session=abc".to_string(),
            }),
        )
        .expect("cookie");
        assert_eq!(cookie_req.headers().get("origin").unwrap(), "https://jupyter.tailc2cf6a.ts.net");
        assert_eq!(cookie_req.headers().get("cookie").unwrap(), "seraph_operator_session=abc");

        let phone = build_voice_request(
            "https://jupyter.tailc2cf6a.ts.net",
            Some(&VoiceAuthMode::CoachPhonePairing {
                pairing_id: "pairing-0123".to_string(),
                bearer_token: "secret-tok".to_string(),
            }),
        )
        .expect("phone");
        assert_eq!(phone.headers().get("x-seraph-coach-pairing").unwrap(), "pairing-0123");
        assert_eq!(phone.headers().get("authorization").unwrap(), "Bearer secret-tok");
        assert!(phone.headers().get("origin").is_none());
        assert!(phone.headers().get("cookie").is_none());
    }

    #[test]
    fn parses_voice_server_frames() {
        let delta = parse_server_frame(
            r#"{"type":"voice.delta","turn_id":"t1","content":"Hello","session_id":"s1"}"#,
        )
        .expect("parse")
        .expect("event");
        assert_eq!(
            delta,
            VoiceWireEvent::Delta {
                turn_id: Some("t1".to_string()),
                content: "Hello".to_string(),
                session_id: Some("s1".to_string()),
            }
        );

        let err = parse_server_frame(
            r#"{"type":"voice.error","code":"stt_failed","message":"No speech"}"#,
        )
        .expect("parse")
        .expect("event");
        assert_eq!(
            err,
            VoiceWireEvent::Error {
                turn_id: None,
                code: "stt_failed".to_string(),
                message: "No speech".to_string(),
            }
        );
    }

    #[test]
    fn serializes_voice_speed_and_language_on_turn_and_audio_frames() {
        let turn = VoiceClientFrame::Turn {
            text: "Bonjour".to_string(),
            session_id: Some("s1".to_string()),
            speak: true,
            voice: Some("ff_siwis".to_string()),
            speed: 1.15,
            language: Some("fr".to_string()),
        };
        let turn_json: serde_json::Value = serde_json::to_value(&turn).expect("turn json");
        assert_eq!(turn_json["voice"], "ff_siwis");
        assert_eq!(turn_json["language"], "fr");
        assert!((turn_json["speed"].as_f64().unwrap() - 1.15).abs() < 1e-4);

        let audio = VoiceClientFrame::Audio {
            audio_base64: "AAAA".to_string(),
            mime_type: "audio/wav".to_string(),
            session_id: None,
            speak: true,
            voice: Some("bm_george".to_string()),
            speed: 0.9,
            language: Some("en".to_string()),
        };
        let audio_json: serde_json::Value = serde_json::to_value(&audio).expect("audio json");
        assert_eq!(audio_json["voice"], "bm_george");
        assert_eq!(audio_json["language"], "en");
        assert!((audio_json["speed"].as_f64().unwrap() - 0.9).abs() < 1e-4);
    }
}
