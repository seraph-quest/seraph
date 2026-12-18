//! Async Rust WebSocket client for `/ws/voice` (text turns, fallback audio turns, and barge-in).

use base64::Engine;
use base64::engine::general_purpose::STANDARD as BASE64;
use futures_util::{SinkExt, StreamExt};
use serde::{Deserialize, Serialize};
use seraph_protocol::edge::{PairedEdgeCredentials, validate_backend_origin};
use thiserror::Error;
use tokio::sync::mpsc;
use tokio_tungstenite::tungstenite::Message;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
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
    },
    #[serde(rename = "voice.audio")]
    Audio {
        audio_base64: String,
        mime_type: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        session_id: Option<String>,
        speak: bool,
        speed: f32,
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
        speed: 1.0,
    }
}

pub async fn send_single_voice_frame(
    raw_origin: &str,
    creds: Option<&PairedEdgeCredentials>,
    frame: VoiceClientFrame,
    event_tx: mpsc::UnboundedSender<VoiceWireEvent>,
) -> Result<(), VoiceWsError> {
    let ws_url = build_voice_ws_url(raw_origin)?;
    let mut request = ws_url.into_client_request()?;
    if let Some(c) = creds {
        if let Ok(val) = c.bearer_header_value().parse() {
            request.headers_mut().insert("authorization", val);
        }
        if let Ok(val) = c.pairing_id.parse() {
            request.headers_mut().insert("x-seraph-node-pairing", val);
        }
        if let Ok(val) = c.device_id.parse() {
            request.headers_mut().insert("x-seraph-node-device", val);
        }
    }

    let (mut ws_stream, _) = tokio_tungstenite::connect_async(request).await?;
    let payload = serde_json::to_string(&frame)?;
    ws_stream.send(Message::Text(payload.into())).await?;

    while let Some(msg) = ws_stream.next().await {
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
    fn parses_voice_server_frames() {
        let delta = parse_server_frame(
            r#"{"type":"voice.delta","turn_id":"t1","content":"Hello","session_id":"s1"}"#,
        )
        .expect("parse")
        .expect("event");
        assert_eq!(
            delta,
            VoiceWireEvent::Delta {
                turn_id: Some("t1".into()),
                content: "Hello".into(),
                session_id: Some("s1".into()),
            }
        );

        let b64 = BASE64.encode(b"RIFFtest");
        let chunk = parse_server_frame(&format!(
            r#"{{"type":"voice.audio_chunk","turn_id":"t1","audio_base64":"{b64}"}}"#
        ))
        .expect("parse")
        .expect("chunk");
        assert_eq!(
            chunk,
            VoiceWireEvent::AudioChunk {
                turn_id: Some("t1".into()),
                wav_bytes: b"RIFFtest".to_vec(),
            }
        );
    }
}
