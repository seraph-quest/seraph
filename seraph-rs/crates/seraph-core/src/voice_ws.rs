//! Async Rust WebSocket client and persistent session manager for `/ws/voice`.

use std::collections::VecDeque;
use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;
use std::time::Duration;

use base64::Engine;
use base64::engine::general_purpose::STANDARD as BASE64;
use futures_util::{SinkExt, StreamExt};
use serde::{Deserialize, Serialize};
use seraph_protocol::edge::validate_backend_origin;
use thiserror::Error;
use tokio::net::TcpStream;
use tokio::sync::{Mutex, mpsc};
use tokio::task::JoinHandle;
use tokio_tungstenite::tungstenite::Message;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::handshake::client::Request as WsRequest;
use tokio_tungstenite::{MaybeTlsStream, WebSocketStream};
use url::Url;

const MAX_STALE_TURN_IDS: usize = 64;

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
    #[error("connection timed out")]
    Timeout,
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

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VoiceWsEndpoint {
    pub origin: String,
    pub auth: Option<VoiceAuthMode>,
    pub auth_tag: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VoiceWsSessionConfig {
    pub ping_interval: Duration,
    pub initial_backoff: Duration,
    pub max_backoff: Duration,
    pub connect_timeout: Duration,
}

impl Default for VoiceWsSessionConfig {
    fn default() -> Self {
        Self {
            ping_interval: Duration::from_secs(25),
            initial_backoff: Duration::from_millis(500),
            max_backoff: Duration::from_secs(15),
            connect_timeout: Duration::from_secs(10),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "type")]
pub enum VoiceClientFrame {
    #[serde(rename = "voice.turn")]
    Turn {
        text: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        session_id: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        client_msg_id: Option<String>,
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
        #[serde(skip_serializing_if = "Option::is_none")]
        client_msg_id: Option<String>,
        speak: bool,
        #[serde(skip_serializing_if = "Option::is_none")]
        voice: Option<String>,
        speed: f32,
        #[serde(skip_serializing_if = "Option::is_none")]
        language: Option<String>,
    },
    #[serde(rename = "voice.barge_in")]
    BargeIn {
        #[serde(skip_serializing_if = "Option::is_none")]
        turn_id: Option<String>,
    },
    #[serde(rename = "voice.ping")]
    Ping,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum VoiceWireEvent {
    Status {
        turn_id: Option<String>,
        state: String,
    },
    Transcript {
        turn_id: Option<String>,
        text: String,
        session_id: Option<String>,
        client_msg_id: Option<String>,
    },
    Delta {
        turn_id: Option<String>,
        content: String,
        session_id: Option<String>,
    },
    AudioChunk {
        turn_id: Option<String>,
        wav_bytes: Vec<u8>,
    },
    Final {
        turn_id: Option<String>,
        content: String,
        session_id: Option<String>,
        client_msg_id: Option<String>,
    },
    ToolCall {
        turn_id: Option<String>,
        session_id: Option<String>,
        tool_name: String,
        summary: String,
        step: Option<u32>,
    },
    ToolResult {
        turn_id: Option<String>,
        session_id: Option<String>,
        tool_name: String,
        content: String,
        step: Option<u32>,
    },
    ApprovalRequested {
        turn_id: Option<String>,
        session_id: Option<String>,
        approval_id: String,
        tool_name: String,
        risk_level: String,
        summary: String,
        content: String,
        required_permissions: Vec<String>,
    },
    ClarificationRequested {
        turn_id: Option<String>,
        session_id: Option<String>,
        content: String,
        question: String,
        reason: Option<String>,
        options: Vec<String>,
    },
    Proactive {
        session_id: Option<String>,
        content: String,
        category: String,
    },
    TtsError {
        turn_id: Option<String>,
        code: String,
        message: String,
    },
    Interrupted {
        turn_id: Option<String>,
        reason: String,
    },
    Error {
        turn_id: Option<String>,
        code: String,
        message: String,
    },
    Pong,
}

impl VoiceWireEvent {
    fn turn_id(&self) -> Option<&str> {
        match self {
            Self::Status { turn_id, .. }
            | Self::Transcript { turn_id, .. }
            | Self::Delta { turn_id, .. }
            | Self::AudioChunk { turn_id, .. }
            | Self::Final { turn_id, .. }
            | Self::ToolCall { turn_id, .. }
            | Self::ToolResult { turn_id, .. }
            | Self::ApprovalRequested { turn_id, .. }
            | Self::ClarificationRequested { turn_id, .. }
            | Self::TtsError { turn_id, .. }
            | Self::Interrupted { turn_id, .. }
            | Self::Error { turn_id, .. } => turn_id.as_deref(),
            Self::Proactive { .. } | Self::Pong => None,
        }
    }

    fn is_terminal(&self) -> bool {
        matches!(
            self,
            Self::Final { .. }
                | Self::Interrupted { .. }
                | Self::Error { .. }
                | Self::ApprovalRequested { .. }
                | Self::ClarificationRequested { .. }
        )
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum VoiceWsManagerEvent {
    Wire(VoiceWireEvent),
    Connected,
    Disconnected {
        message: String,
        auth_rejected: bool,
        had_active_or_pending_turn: bool,
        auth_tag: u64,
    },
}

enum ManagerCmd {
    SendTurn {
        frame: VoiceClientFrame,
        require_connected: bool,
        ack_tx: Option<tokio::sync::oneshot::Sender<Result<(), String>>>,
    },
    BargeIn,
    Reconnect,
    Shutdown,
}

pub type EndpointFuture = Pin<Box<dyn Future<Output = Result<VoiceWsEndpoint, String>> + Send>>;

#[derive(Clone)]
pub struct VoiceWsManager {
    cmd_tx: mpsc::UnboundedSender<ManagerCmd>,
    task: Arc<Mutex<Option<JoinHandle<()>>>>,
}

impl VoiceWsManager {
    pub fn spawn<F>(
        config: VoiceWsSessionConfig,
        resolve_endpoint: F,
        event_tx: mpsc::UnboundedSender<VoiceWsManagerEvent>,
    ) -> Self
    where
        F: Fn() -> EndpointFuture + Send + Sync + 'static,
    {
        let (cmd_tx, cmd_rx) = mpsc::unbounded_channel();
        let task = tokio::spawn(run_voice_ws_manager(
            config,
            Arc::new(resolve_endpoint),
            cmd_rx,
            event_tx,
        ));
        Self {
            cmd_tx,
            task: Arc::new(Mutex::new(Some(task))),
        }
    }

    pub fn send_turn(&self, frame: VoiceClientFrame) {
        let _ = self.cmd_tx.send(ManagerCmd::SendTurn {
            frame,
            require_connected: false,
            ack_tx: None,
        });
    }

    pub async fn send_turn_confirmed(&self, frame: VoiceClientFrame) -> Result<(), String> {
        let (ack_tx, ack_rx) = tokio::sync::oneshot::channel();
        self.cmd_tx
            .send(ManagerCmd::SendTurn {
                frame,
                require_connected: true,
                ack_tx: Some(ack_tx),
            })
            .map_err(|_| "voice_ws_closed".to_string())?;
        ack_rx.await.map_err(|_| "voice_ws_closed".to_string())?
    }

    pub fn barge_in(&self) {
        let _ = self.cmd_tx.send(ManagerCmd::BargeIn);
    }

    pub fn reconnect(&self) {
        let _ = self.cmd_tx.send(ManagerCmd::Reconnect);
    }

    pub async fn shutdown(&self) {
        let _ = self.cmd_tx.send(ManagerCmd::Shutdown);
        if let Some(handle) = self.task.lock().await.take() {
            let _ = handle.await;
        }
    }
}

fn push_stale_turn_id(stale: &mut VecDeque<String>, turn_id: String) {
    if stale.iter().any(|existing| existing == &turn_id) {
        return;
    }
    if stale.len() >= MAX_STALE_TURN_IDS {
        stale.pop_front();
    }
    stale.push_back(turn_id);
}

fn is_stale_turn(stale: &VecDeque<String>, turn_id: Option<&str>) -> bool {
    turn_id.is_some_and(|tid| stale.iter().any(|existing| existing == tid))
}

async fn connect_ws(
    endpoint: &VoiceWsEndpoint,
    connect_timeout: Duration,
) -> Result<WebSocketStream<MaybeTlsStream<TcpStream>>, VoiceWsError> {
    let request = build_voice_request(&endpoint.origin, endpoint.auth.as_ref())?;
    let (stream, _) = tokio::time::timeout(connect_timeout, tokio_tungstenite::connect_async(request))
        .await
        .map_err(|_| VoiceWsError::Timeout)??;
    Ok(stream)
}

async fn close_ws_bounded(mut stream: WebSocketStream<MaybeTlsStream<TcpStream>>) {
    let _ = tokio::time::timeout(Duration::from_millis(500), stream.close(None)).await;
}

async fn run_voice_ws_manager<F>(
    config: VoiceWsSessionConfig,
    resolve_endpoint: Arc<F>,
    mut cmd_rx: mpsc::UnboundedReceiver<ManagerCmd>,
    event_tx: mpsc::UnboundedSender<VoiceWsManagerEvent>,
) where
    F: Fn() -> EndpointFuture + Send + Sync + 'static,
{
    let mut ws_stream: Option<WebSocketStream<MaybeTlsStream<TcpStream>>> = None;
    let mut pending_turn: Option<VoiceClientFrame> = None;
    let mut active_turn_id: Option<String> = None;
    let mut awaiting_server_turn = false;
    let mut stale_turn_ids: VecDeque<String> = VecDeque::new();
    let mut auth_parked = false;
    let mut current_auth_tag: u64 = 0;
    let mut backoff = config.initial_backoff;
    let mut next_connect_at: Option<tokio::time::Instant> = Some(tokio::time::Instant::now());
    let mut ping_timer = tokio::time::interval(config.ping_interval);
    ping_timer.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    // Consume the immediate first tick so ping fires after ping_interval.
    ping_timer.tick().await;

    loop {
        if ws_stream.is_none() && !auth_parked {
            let should_connect = next_connect_at.is_some_and(|at| at <= tokio::time::Instant::now());
            if should_connect {
                let endpoint = match resolve_endpoint().await {
                    Ok(ep) => ep,
                    Err(msg) => {
                        let had_turn = pending_turn.take().is_some()
                            || awaiting_server_turn
                            || active_turn_id.is_some();
                        awaiting_server_turn = false;
                        active_turn_id = None;
                        let _ = event_tx.send(VoiceWsManagerEvent::Disconnected {
                            message: msg,
                            auth_rejected: false,
                            had_active_or_pending_turn: had_turn,
                            auth_tag: current_auth_tag,
                        });
                        next_connect_at = Some(tokio::time::Instant::now() + backoff);
                        backoff = (backoff * 2).min(config.max_backoff);
                        continue;
                    }
                };
                current_auth_tag = endpoint.auth_tag;
                let connect_fut = connect_ws(&endpoint, config.connect_timeout);
                tokio::pin!(connect_fut);
                let mut aborted_connect = false;
                let connect_result = loop {
                    tokio::select! {
                        res = &mut connect_fut => break Some(res),
                        maybe_cmd = cmd_rx.recv() => {
                            let Some(cmd) = maybe_cmd else {
                                return;
                            };
                            match cmd {
                                ManagerCmd::Shutdown => return,
                                ManagerCmd::Reconnect => {
                                    let prev_turn = active_turn_id.take();
                                    let had_pending = pending_turn.take().is_some();
                                    let had_active = prev_turn.is_some() || awaiting_server_turn;
                                    if let Some(ref prev) = prev_turn {
                                        push_stale_turn_id(&mut stale_turn_ids, prev.clone());
                                    }
                                    awaiting_server_turn = false;
                                    auth_parked = false;
                                    backoff = config.initial_backoff;
                                    next_connect_at = Some(tokio::time::Instant::now());
                                    if had_pending || had_active {
                                        let _ = event_tx.send(VoiceWsManagerEvent::Wire(
                                            VoiceWireEvent::Interrupted {
                                                turn_id: prev_turn,
                                                reason: "reconnect".to_string(),
                                            },
                                        ));
                                    }
                                    aborted_connect = true;
                                    break None;
                                }
                                ManagerCmd::BargeIn => {
                                    let prev_turn = active_turn_id.take();
                                    if let Some(prev) = prev_turn {
                                        push_stale_turn_id(&mut stale_turn_ids, prev);
                                    }
                                    awaiting_server_turn = false;
                                    pending_turn = None;
                                }
                                ManagerCmd::SendTurn {
                                    frame,
                                    require_connected,
                                    ack_tx,
                                } => {
                                    if require_connected {
                                        if let Some(tx) = ack_tx {
                                            let _ = tx.send(Err("voice_socket_offline".to_string()));
                                        }
                                        continue;
                                    }
                                    auth_parked = false;
                                    pending_turn = Some(frame);
                                    if let Some(tx) = ack_tx {
                                        let _ = tx.send(Ok(()));
                                    }
                                }
                            }
                        }
                    }
                };
                if aborted_connect {
                    continue;
                }
                match connect_result {
                    Some(Ok(mut stream)) => {
                        backoff = config.initial_backoff;
                        next_connect_at = None;
                        let _ = event_tx.send(VoiceWsManagerEvent::Connected);
                        if let Some(frame) = pending_turn.take() {
                            if let Ok(payload) = serde_json::to_string(&frame) {
                                if stream.send(Message::Text(payload.into())).await.is_ok() {
                                    awaiting_server_turn = true;
                                } else {
                                    awaiting_server_turn = false;
                                    let _ = event_tx.send(VoiceWsManagerEvent::Disconnected {
                                        message: "Failed sending queued voice turn.".to_string(),
                                        auth_rejected: false,
                                        had_active_or_pending_turn: true,
                                        auth_tag: current_auth_tag,
                                    });
                                    next_connect_at = Some(tokio::time::Instant::now() + backoff);
                                    backoff = (backoff * 2).min(config.max_backoff);
                                    continue;
                                }
                            }
                        }
                        ws_stream = Some(stream);
                    }
                    Some(Err(err)) => {
                        let is_auth = matches!(err.http_status_code(), Some(401 | 403));
                        let had_turn = pending_turn.take().is_some()
                            || awaiting_server_turn
                            || active_turn_id.is_some();
                        awaiting_server_turn = false;
                        active_turn_id = None;
                        let _ = event_tx.send(VoiceWsManagerEvent::Disconnected {
                            message: err.to_string(),
                            auth_rejected: is_auth,
                            had_active_or_pending_turn: had_turn,
                            auth_tag: current_auth_tag,
                        });
                        if is_auth {
                            // Park until explicit Reconnect or SendTurn — never loop 401/403.
                            auth_parked = true;
                            next_connect_at = None;
                        } else {
                            next_connect_at = Some(tokio::time::Instant::now() + backoff);
                            backoff = (backoff * 2).min(config.max_backoff);
                        }
                    }
                    None => continue,
                }
            }
        }

        let is_connected = ws_stream.is_some();
        let reconnect_sleep = async {
            if !is_connected && !auth_parked {
                if let Some(at) = next_connect_at {
                    tokio::time::sleep_until(at).await;
                    return;
                }
            }
            std::future::pending::<()>().await;
        };

        let next_ping = async {
            if is_connected {
                ping_timer.tick().await;
            } else {
                std::future::pending::<()>().await;
            }
        };

        let next_ws_msg = async {
            if let Some(ref mut stream) = ws_stream {
                stream.next().await
            } else {
                std::future::pending::<Option<Result<Message, tokio_tungstenite::tungstenite::Error>>>().await
            }
        };

        tokio::select! {
            _ = reconnect_sleep => {}
            _ = next_ping => {
                if let Some(ref mut stream) = ws_stream {
                    if let Ok(payload) = serde_json::to_string(&VoiceClientFrame::Ping) {
                        if let Err(err) = stream.send(Message::Text(payload.into())).await {
                            let had_turn = awaiting_server_turn || active_turn_id.is_some();
                            ws_stream = None;
                            awaiting_server_turn = false;
                            active_turn_id = None;
                            let _ = event_tx.send(VoiceWsManagerEvent::Disconnected {
                                message: err.to_string(),
                                auth_rejected: false,
                                had_active_or_pending_turn: had_turn,
                                auth_tag: current_auth_tag,
                            });
                            next_connect_at = Some(tokio::time::Instant::now() + backoff);
                            backoff = (backoff * 2).min(config.max_backoff);
                        }
                    }
                }
            }
            maybe_cmd = cmd_rx.recv() => {
                let Some(cmd) = maybe_cmd else {
                    break;
                };
                match cmd {
                    ManagerCmd::Shutdown => {
                        if let Some(stream) = ws_stream.take() {
                            close_ws_bounded(stream).await;
                        }
                        break;
                    }
                    ManagerCmd::Reconnect => {
                        if let Some(stream) = ws_stream.take() {
                            close_ws_bounded(stream).await;
                        }
                        let prev_turn = active_turn_id.take();
                        let had_pending = pending_turn.take().is_some();
                        let had_active = prev_turn.is_some() || awaiting_server_turn;
                        if let Some(ref prev) = prev_turn {
                            push_stale_turn_id(&mut stale_turn_ids, prev.clone());
                        }
                        awaiting_server_turn = false;
                        auth_parked = false;
                        backoff = config.initial_backoff;
                        next_connect_at = Some(tokio::time::Instant::now());
                        if had_pending || had_active {
                            let _ = event_tx.send(VoiceWsManagerEvent::Wire(
                                VoiceWireEvent::Interrupted {
                                    turn_id: prev_turn,
                                    reason: "reconnect".to_string(),
                                },
                            ));
                        }
                    }
                    ManagerCmd::BargeIn => {
                        let prev_turn = active_turn_id.take();
                        if let Some(ref prev) = prev_turn {
                            push_stale_turn_id(&mut stale_turn_ids, prev.clone());
                        }
                        awaiting_server_turn = false;
                        pending_turn = None;
                        if let Some(ref mut stream) = ws_stream {
                            let frame = VoiceClientFrame::BargeIn { turn_id: prev_turn };
                            if let Ok(payload) = serde_json::to_string(&frame) {
                                let _ = stream.send(Message::Text(payload.into())).await;
                            }
                        }
                    }
                    ManagerCmd::SendTurn {
                        frame,
                        require_connected,
                        ack_tx,
                    } => {
                        if require_connected && ws_stream.is_none() {
                            if let Some(tx) = ack_tx {
                                let _ = tx.send(Err("voice_socket_offline".to_string()));
                            }
                            continue;
                        }
                        if let Some(prev) = active_turn_id.take() {
                            push_stale_turn_id(&mut stale_turn_ids, prev.clone());
                            if let Some(ref mut stream) = ws_stream {
                                let cancel = VoiceClientFrame::BargeIn { turn_id: Some(prev) };
                                if let Ok(payload) = serde_json::to_string(&cancel) {
                                    let _ = stream.send(Message::Text(payload.into())).await;
                                }
                            }
                        }
                        auth_parked = false;
                        if let Some(ref mut stream) = ws_stream {
                            match serde_json::to_string(&frame) {
                                Ok(payload) => match stream.send(Message::Text(payload.into())).await {
                                    Ok(()) => {
                                        awaiting_server_turn = true;
                                        if let Some(tx) = ack_tx {
                                            let _ = tx.send(Ok(()));
                                        }
                                    }
                                    Err(err) => {
                                        ws_stream = None;
                                        awaiting_server_turn = false;
                                        next_connect_at = Some(tokio::time::Instant::now());
                                        if require_connected {
                                            if let Some(tx) = ack_tx {
                                                let _ = tx.send(Err(err.to_string()));
                                            }
                                        } else {
                                            pending_turn = Some(frame);
                                            if let Some(tx) = ack_tx {
                                                let _ = tx.send(Ok(()));
                                            }
                                        }
                                    }
                                },
                                Err(err) => {
                                    let msg = err.to_string();
                                    let _ = event_tx.send(VoiceWsManagerEvent::Wire(VoiceWireEvent::Error {
                                        turn_id: None,
                                        code: "voice_encode_failed".to_string(),
                                        message: msg.clone(),
                                    }));
                                    if let Some(tx) = ack_tx {
                                        let _ = tx.send(Err(msg));
                                    }
                                }
                            }
                        } else {
                            pending_turn = Some(frame);
                            next_connect_at = Some(tokio::time::Instant::now());
                            if let Some(tx) = ack_tx {
                                let _ = tx.send(Ok(()));
                            }
                        }
                    }
                }
            }
            maybe_msg = next_ws_msg => {
                match maybe_msg {
                    Some(Ok(Message::Text(txt))) => {
                        match parse_server_frame(&txt) {
                            Ok(Some(ev)) => {
                                // Always pass Proactive and Pong through regardless of turn fencing.
                                if matches!(ev, VoiceWireEvent::Proactive { .. } | VoiceWireEvent::Pong) {
                                    let _ = event_tx.send(VoiceWsManagerEvent::Wire(ev));
                                    continue;
                                }
                                let ev_turn_id = ev.turn_id().map(str::to_string);
                                if is_stale_turn(&stale_turn_ids, ev_turn_id.as_deref()) {
                                    continue;
                                }
                                if let Some(ref tid) = ev_turn_id {
                                    if matches!(&ev, VoiceWireEvent::Status { state, .. } if state == "idle") {
                                        if active_turn_id.as_deref() == Some(tid.as_str()) {
                                            active_turn_id = None;
                                            awaiting_server_turn = false;
                                        }
                                    } else if !ev.is_terminal() {
                                        active_turn_id = Some(tid.clone());
                                        awaiting_server_turn = false;
                                    } else if active_turn_id.as_deref() == Some(tid.as_str()) {
                                        active_turn_id = None;
                                        awaiting_server_turn = false;
                                    } else if awaiting_server_turn {
                                        awaiting_server_turn = false;
                                    }
                                }
                                let _ = event_tx.send(VoiceWsManagerEvent::Wire(ev));
                            }
                            Ok(None) => {}
                            Err(err) => {
                                let _ = event_tx.send(VoiceWsManagerEvent::Wire(VoiceWireEvent::Error {
                                    turn_id: None,
                                    code: "voice_decode_failed".to_string(),
                                    message: err.to_string(),
                                }));
                            }
                        }
                    }
                    Some(Ok(Message::Close(_))) | None => {
                        let had_turn = awaiting_server_turn || active_turn_id.is_some();
                        ws_stream = None;
                        awaiting_server_turn = false;
                        active_turn_id = None;
                        let _ = event_tx.send(VoiceWsManagerEvent::Disconnected {
                            message: "Voice connection closed.".to_string(),
                            auth_rejected: false,
                            had_active_or_pending_turn: had_turn,
                            auth_tag: current_auth_tag,
                        });
                        next_connect_at = Some(tokio::time::Instant::now() + backoff);
                        backoff = (backoff * 2).min(config.max_backoff);
                    }
                    Some(Err(err)) => {
                        let had_turn = awaiting_server_turn || active_turn_id.is_some();
                        ws_stream = None;
                        awaiting_server_turn = false;
                        active_turn_id = None;
                        let _ = event_tx.send(VoiceWsManagerEvent::Disconnected {
                            message: err.to_string(),
                            auth_rejected: false,
                            had_active_or_pending_turn: had_turn,
                            auth_tag: current_auth_tag,
                        });
                        next_connect_at = Some(tokio::time::Instant::now() + backoff);
                        backoff = (backoff * 2).min(config.max_backoff);
                    }
                    Some(Ok(_)) => {}
                }
            }
        }
    }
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
        Some(VoiceAuthMode::CoachPhonePairing {
            pairing_id,
            bearer_token,
        }) => {
            if let Ok(val) = format!("Bearer {bearer_token}").parse() {
                request.headers_mut().insert("authorization", val);
            }
            if let Ok(val) = pairing_id.parse() {
                request.headers_mut().insert("x-seraph-coach-pairing", val);
            }
        }
        Some(VoiceAuthMode::OperatorSessionCookie {
            origin,
            cookie_header,
        }) => {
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

fn parse_string_list(val: &serde_json::Value, key: &str) -> Vec<String> {
    val.get(key)
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|item| item.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default()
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
    let client_msg_id = val
        .get("client_msg_id")
        .and_then(|v| v.as_str())
        .map(str::to_string);
    let step = val
        .get("step")
        .and_then(|v| v.as_u64())
        .and_then(|n| u32::try_from(n).ok());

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
            client_msg_id,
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
            client_msg_id,
        }),
        "voice.tool_call" => Some(VoiceWireEvent::ToolCall {
            turn_id,
            session_id,
            tool_name: val
                .get("tool_name")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            summary: val
                .get("summary")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            step,
        }),
        "voice.tool_result" => Some(VoiceWireEvent::ToolResult {
            turn_id,
            session_id,
            tool_name: val
                .get("tool_name")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            content: val
                .get("content")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            step,
        }),
        "voice.approval_requested" => Some(VoiceWireEvent::ApprovalRequested {
            turn_id,
            session_id,
            approval_id: val
                .get("approval_id")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            tool_name: val
                .get("tool_name")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            risk_level: val
                .get("risk_level")
                .and_then(|v| v.as_str())
                .unwrap_or("medium")
                .to_string(),
            summary: val
                .get("summary")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            content: val
                .get("content")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            required_permissions: parse_string_list(&val, "required_permissions"),
        }),
        "voice.clarification_requested" => Some(VoiceWireEvent::ClarificationRequested {
            turn_id,
            session_id,
            content: val
                .get("content")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            question: val
                .get("question")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            reason: val
                .get("reason")
                .and_then(|v| v.as_str())
                .map(str::to_string),
            options: parse_string_list(&val, "options"),
        }),
        "voice.proactive" => Some(VoiceWireEvent::Proactive {
            session_id,
            content: val
                .get("content")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            category: val
                .get("category")
                .and_then(|v| v.as_str())
                .unwrap_or("proactive")
                .to_string(),
        }),
        "voice.tts_error" => Some(VoiceWireEvent::TtsError {
            turn_id,
            code: val
                .get("code")
                .and_then(|v| v.as_str())
                .unwrap_or("tts_error")
                .to_string(),
            message: val
                .get("message")
                .and_then(|v| v.as_str())
                .unwrap_or("Voice playback unavailable.")
                .to_string(),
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
        client_msg_id: None,
        speak,
        voice: None,
        speed: 1.0,
        language: None,
    }
}

#[cfg(test)]
mod tests {
    use std::sync::atomic::{AtomicUsize, Ordering};

    use tokio::net::TcpListener;
    use tokio_tungstenite::accept_async;
    use tokio_tungstenite::accept_hdr_async;
    use tokio_tungstenite::tungstenite::handshake::server::{ErrorResponse, Request, Response};

    use super::*;

    fn test_turn(text: &str, client_msg_id: Option<&str>) -> VoiceClientFrame {
        VoiceClientFrame::Turn {
            text: text.to_string(),
            session_id: Some("s1".to_string()),
            client_msg_id: client_msg_id.map(str::to_string),
            speak: false,
            voice: None,
            speed: 1.0,
            language: None,
        }
    }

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
        assert_eq!(
            local.headers().get("origin").unwrap(),
            "http://127.0.0.1:8004"
        );
        assert!(local.headers().get("x-seraph-node-device").is_none());

        let cookie_req = build_voice_request(
            "https://jupyter.tailc2cf6a.ts.net",
            Some(&VoiceAuthMode::OperatorSessionCookie {
                origin: "https://jupyter.tailc2cf6a.ts.net".to_string(),
                cookie_header: "seraph_operator_session=abc".to_string(),
            }),
        )
        .expect("cookie");
        assert_eq!(
            cookie_req.headers().get("origin").unwrap(),
            "https://jupyter.tailc2cf6a.ts.net"
        );
        assert_eq!(
            cookie_req.headers().get("cookie").unwrap(),
            "seraph_operator_session=abc"
        );

        let phone = build_voice_request(
            "https://jupyter.tailc2cf6a.ts.net",
            Some(&VoiceAuthMode::CoachPhonePairing {
                pairing_id: "pairing-0123".to_string(),
                bearer_token: "secret-tok".to_string(),
            }),
        )
        .expect("phone");
        assert_eq!(
            phone.headers().get("x-seraph-coach-pairing").unwrap(),
            "pairing-0123"
        );
        assert_eq!(
            phone.headers().get("authorization").unwrap(),
            "Bearer secret-tok"
        );
        assert!(phone.headers().get("origin").is_none());
        assert!(phone.headers().get("cookie").is_none());
    }

    #[test]
    fn parses_all_voice_server_frames_including_new_variants() {
        let tr = parse_server_frame(
            r#"{"type":"voice.transcript","turn_id":"t1","text":"Hi","session_id":"s1","client_msg_id":"cid-1"}"#,
        )
        .unwrap()
        .unwrap();
        assert_eq!(
            tr,
            VoiceWireEvent::Transcript {
                turn_id: Some("t1".into()),
                text: "Hi".into(),
                session_id: Some("s1".into()),
                client_msg_id: Some("cid-1".into()),
            }
        );

        let fin = parse_server_frame(
            r#"{"type":"voice.final","turn_id":"t1","content":"Hello","session_id":"s1","client_msg_id":"cid-1"}"#,
        )
        .unwrap()
        .unwrap();
        assert_eq!(
            fin,
            VoiceWireEvent::Final {
                turn_id: Some("t1".into()),
                content: "Hello".into(),
                session_id: Some("s1".into()),
                client_msg_id: Some("cid-1".into()),
            }
        );

        let tc = parse_server_frame(
            r#"{"type":"voice.tool_call","turn_id":"t1","session_id":"s1","tool_name":"read_file","summary":"Reading x","step":1}"#,
        )
        .unwrap()
        .unwrap();
        assert_eq!(
            tc,
            VoiceWireEvent::ToolCall {
                turn_id: Some("t1".into()),
                session_id: Some("s1".into()),
                tool_name: "read_file".into(),
                summary: "Reading x".into(),
                step: Some(1),
            }
        );

        let tres = parse_server_frame(
            r#"{"type":"voice.tool_result","turn_id":"t1","session_id":"s1","tool_name":"read_file","content":"ok","step":2}"#,
        )
        .unwrap()
        .unwrap();
        assert_eq!(
            tres,
            VoiceWireEvent::ToolResult {
                turn_id: Some("t1".into()),
                session_id: Some("s1".into()),
                tool_name: "read_file".into(),
                content: "ok".into(),
                step: Some(2),
            }
        );

        let apr = parse_server_frame(
            r#"{"type":"voice.approval_requested","turn_id":"t1","session_id":"s1","approval_id":"apr-1","tool_name":"shell_execute","risk_level":"high","summary":"Run cmd","content":"Approve?","required_permissions":["exec"]}"#,
        )
        .unwrap()
        .unwrap();
        assert_eq!(
            apr,
            VoiceWireEvent::ApprovalRequested {
                turn_id: Some("t1".into()),
                session_id: Some("s1".into()),
                approval_id: "apr-1".into(),
                tool_name: "shell_execute".into(),
                risk_level: "high".into(),
                summary: "Run cmd".into(),
                content: "Approve?".into(),
                required_permissions: vec!["exec".into()],
            }
        );

        let clr = parse_server_frame(
            r#"{"type":"voice.clarification_requested","turn_id":"t1","session_id":"s1","content":"Pick one","question":"Which env?","reason":"Ambiguous","options":["dev","prod"]}"#,
        )
        .unwrap()
        .unwrap();
        assert_eq!(
            clr,
            VoiceWireEvent::ClarificationRequested {
                turn_id: Some("t1".into()),
                session_id: Some("s1".into()),
                content: "Pick one".into(),
                question: "Which env?".into(),
                reason: Some("Ambiguous".into()),
                options: vec!["dev".into(), "prod".into()],
            }
        );

        let pro = parse_server_frame(
            r#"{"type":"voice.proactive","session_id":"s1","content":"Check-in","category":"coach_checkin"}"#,
        )
        .unwrap()
        .unwrap();
        assert_eq!(
            pro,
            VoiceWireEvent::Proactive {
                session_id: Some("s1".into()),
                content: "Check-in".into(),
                category: "coach_checkin".into(),
            }
        );

        let tts = parse_server_frame(
            r#"{"type":"voice.tts_error","turn_id":"t1","code":"tts_down","message":"Kokoro offline"}"#,
        )
        .unwrap()
        .unwrap();
        assert_eq!(
            tts,
            VoiceWireEvent::TtsError {
                turn_id: Some("t1".into()),
                code: "tts_down".into(),
                message: "Kokoro offline".into(),
            }
        );
    }

    #[test]
    fn serializes_voice_speed_and_language_on_turn_and_audio_frames() {
        let turn = VoiceClientFrame::Turn {
            text: "Bonjour".to_string(),
            session_id: Some("s1".to_string()),
            client_msg_id: Some("cid-9".to_string()),
            speak: true,
            voice: Some("ff_siwis".to_string()),
            speed: 1.15,
            language: Some("fr".to_string()),
        };
        let turn_json: serde_json::Value = serde_json::to_value(&turn).expect("turn json");
        assert_eq!(turn_json["voice"], "ff_siwis");
        assert_eq!(turn_json["language"], "fr");
        assert_eq!(turn_json["client_msg_id"], "cid-9");
        assert!((turn_json["speed"].as_f64().unwrap() - 1.15).abs() < 1e-4);

        let audio = VoiceClientFrame::Audio {
            audio_base64: "AAAA".to_string(),
            mime_type: "audio/wav".to_string(),
            session_id: None,
            client_msg_id: None,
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

    #[tokio::test]
    async fn persistent_manager_reuses_single_connection_and_sends_ping_keepalive() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let origin = format!("http://127.0.0.1:{}", addr.port());
        let accept_count = Arc::new(AtomicUsize::new(0));
        let accept_count_srv = Arc::clone(&accept_count);
        let ping_seen = Arc::new(AtomicUsize::new(0));
        let ping_seen_srv = Arc::clone(&ping_seen);

        let server = tokio::spawn(async move {
            let (tcp, _) = listener.accept().await.unwrap();
            accept_count_srv.fetch_add(1, Ordering::SeqCst);
            let mut ws = accept_async(tcp).await.unwrap();
            let mut turn_num = 0;
            while let Some(Ok(msg)) = ws.next().await {
                let Message::Text(txt) = msg else { continue };
                let parsed: serde_json::Value = serde_json::from_str(&txt).unwrap();
                match parsed.get("type").and_then(|v| v.as_str()) {
                    Some("voice.ping") => {
                        ping_seen_srv.fetch_add(1, Ordering::SeqCst);
                        let _ = ws.send(Message::Text(r#"{"type":"voice.pong"}"#.into())).await;
                    }
                    Some("voice.turn") => {
                        turn_num += 1;
                        let cid = parsed.get("client_msg_id").and_then(|v| v.as_str()).unwrap_or("");
                        let tid = format!("t{turn_num}");
                        let reply = format!(
                            r#"{{"type":"voice.final","turn_id":"{tid}","content":"reply-{turn_num}","session_id":"s1","client_msg_id":"{cid}"}}"#
                        );
                        let _ = ws.send(Message::Text(reply.into())).await;
                    }
                    _ => {}
                }
            }
        });

        let (ev_tx, mut ev_rx) = mpsc::unbounded_channel();
        let origin_clone = origin.clone();
        let manager = VoiceWsManager::spawn(
            VoiceWsSessionConfig {
                ping_interval: Duration::from_millis(30),
                initial_backoff: Duration::from_millis(10),
                max_backoff: Duration::from_millis(40),
                connect_timeout: Duration::from_secs(2),
            },
            move || {
                let o = origin_clone.clone();
                Box::pin(async move {
                    Ok(VoiceWsEndpoint {
                        origin: o,
                        auth: None,
                        auth_tag: 0,
                    })
                })
            },
            ev_tx,
        );

        let mut finals = Vec::new();
        let mut saw_pong = false;
        let deadline = tokio::time::Instant::now() + Duration::from_secs(2);
        while !matches!(
            tokio::time::timeout(Duration::from_millis(200), ev_rx.recv()).await,
            Ok(Some(VoiceWsManagerEvent::Connected))
        ) && tokio::time::Instant::now() < deadline {}

        manager.send_turn(test_turn("one", Some("c1")));
        while finals.is_empty() && tokio::time::Instant::now() < deadline {
            if let Ok(Some(ev)) = tokio::time::timeout(Duration::from_millis(200), ev_rx.recv()).await {
                match ev {
                    VoiceWsManagerEvent::Wire(VoiceWireEvent::Final { content, client_msg_id, .. }) => {
                        finals.push((content, client_msg_id));
                    }
                    VoiceWsManagerEvent::Wire(VoiceWireEvent::Pong) => {
                        saw_pong = true;
                    }
                    _ => {}
                }
            }
        }

        manager.send_turn(test_turn("two", Some("c2")));
        while (finals.len() < 2 || !saw_pong) && tokio::time::Instant::now() < deadline {
            if let Ok(Some(ev)) = tokio::time::timeout(Duration::from_millis(200), ev_rx.recv()).await {
                match ev {
                    VoiceWsManagerEvent::Wire(VoiceWireEvent::Final { content, client_msg_id, .. }) => {
                        finals.push((content, client_msg_id));
                    }
                    VoiceWsManagerEvent::Wire(VoiceWireEvent::Pong) => {
                        saw_pong = true;
                    }
                    _ => {}
                }
            }
        }

        manager.shutdown().await;
        server.abort();

        assert_eq!(accept_count.load(Ordering::SeqCst), 1);
        assert!(ping_seen.load(Ordering::SeqCst) >= 1);
        assert!(saw_pong);
        assert_eq!(
            finals,
            vec![
                ("reply-1".to_string(), Some("c1".to_string())),
                ("reply-2".to_string(), Some("c2".to_string())),
            ]
        );
    }

    #[tokio::test]
    async fn persistent_manager_reconnects_on_drop_and_parks_on_401() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let origin = format!("http://127.0.0.1:{}", addr.port());
        let attempts = Arc::new(AtomicUsize::new(0));
        let attempts_srv = Arc::clone(&attempts);

        let server = tokio::spawn(async move {
            loop {
                let Ok((tcp, _)) = listener.accept().await else { break };
                let idx = attempts_srv.fetch_add(1, Ordering::SeqCst) + 1;
                if idx == 1 {
                    // Accept and immediately close to trigger backoff reconnect.
                    if let Ok(mut ws) = accept_async(tcp).await {
                        let _ = ws.close(None).await;
                    }
                } else {
                    // Reject subsequent handshakes with HTTP 401 to verify manager parks.
                    let _ = accept_hdr_async(tcp, |_req: &Request, _resp: Response| {
                        let err: ErrorResponse =
                            tokio_tungstenite::tungstenite::http::Response::builder()
                                .status(401)
                                .body(Some("unauthorized".to_string()))
                                .unwrap();
                        Err(err)
                    })
                    .await;
                }
            }
        });

        let (ev_tx, mut ev_rx) = mpsc::unbounded_channel();
        let origin_clone = origin.clone();
        let manager = VoiceWsManager::spawn(
            VoiceWsSessionConfig {
                ping_interval: Duration::from_secs(10),
                initial_backoff: Duration::from_millis(15),
                max_backoff: Duration::from_millis(40),
                connect_timeout: Duration::from_secs(2),
            },
            move || {
                let o = origin_clone.clone();
                Box::pin(async move {
                    Ok(VoiceWsEndpoint {
                        origin: o,
                        auth: None,
                        auth_tag: 0,
                    })
                })
            },
            ev_tx,
        );

        let mut saw_auth_rejected = false;
        let deadline = tokio::time::Instant::now() + Duration::from_secs(2);
        while !saw_auth_rejected && tokio::time::Instant::now() < deadline {
            if let Ok(Some(VoiceWsManagerEvent::Disconnected { auth_rejected: true, .. })) =
                tokio::time::timeout(Duration::from_millis(200), ev_rx.recv()).await
            {
                saw_auth_rejected = true;
            }
        }
        assert!(saw_auth_rejected);
        let count_when_parked = attempts.load(Ordering::SeqCst);
        assert_eq!(count_when_parked, 2);

        // Confirm it stays parked across multiple backoff windows.
        tokio::time::sleep(Duration::from_millis(120)).await;
        assert_eq!(attempts.load(Ordering::SeqCst), count_when_parked);

        // Explicit reconnect unparks and triggers one fresh attempt.
        manager.reconnect();
        let mut saw_second_auth = false;
        let deadline2 = tokio::time::Instant::now() + Duration::from_secs(2);
        while !saw_second_auth && tokio::time::Instant::now() < deadline2 {
            if let Ok(Some(VoiceWsManagerEvent::Disconnected { auth_rejected: true, .. })) =
                tokio::time::timeout(Duration::from_millis(200), ev_rx.recv()).await
            {
                saw_second_auth = true;
            }
        }
        assert!(saw_second_auth);
        assert_eq!(attempts.load(Ordering::SeqCst), 3);

        manager.shutdown().await;
        server.abort();
    }

    #[tokio::test]
    async fn persistent_manager_fences_stale_turn_ids_and_keeps_proactive() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let origin = format!("http://127.0.0.1:{}", addr.port());

        let server = tokio::spawn(async move {
            let (tcp, _) = listener.accept().await.unwrap();
            let mut ws = accept_async(tcp).await.unwrap();
            let mut sent_first = false;
            while let Some(Ok(msg)) = ws.next().await {
                let Message::Text(txt) = msg else { continue };
                let parsed: serde_json::Value = serde_json::from_str(&txt).unwrap();
                if parsed.get("type").and_then(|v| v.as_str()) == Some("voice.turn") && !sent_first {
                    sent_first = true;
                    let _ = ws
                        .send(Message::Text(
                            r#"{"type":"voice.status","turn_id":"old-t1","state":"thinking"}"#.into(),
                        ))
                        .await;
                } else if parsed.get("type").and_then(|v| v.as_str()) == Some("voice.barge_in") {
                    assert_eq!(parsed.get("turn_id").and_then(|v| v.as_str()), Some("old-t1"));
                    // Emit a stale delta for old-t1 (must be dropped) + proactive (must pass) + new turn final.
                    let _ = ws
                        .send(Message::Text(
                            r#"{"type":"voice.delta","turn_id":"old-t1","content":"STALE"}"#.into(),
                        ))
                        .await;
                    let _ = ws
                        .send(Message::Text(
                            r#"{"type":"voice.proactive","content":"Hey check-in","category":"coach"}"#.into(),
                        ))
                        .await;
                    let _ = ws
                        .send(Message::Text(
                            r#"{"type":"voice.final","turn_id":"new-t2","content":"FRESH"}"#.into(),
                        ))
                        .await;
                }
            }
        });

        let (ev_tx, mut ev_rx) = mpsc::unbounded_channel();
        let origin_clone = origin.clone();
        let manager = VoiceWsManager::spawn(
            VoiceWsSessionConfig::default(),
            move || {
                let o = origin_clone.clone();
                Box::pin(async move {
                    Ok(VoiceWsEndpoint {
                        origin: o,
                        auth: None,
                        auth_tag: 0,
                    })
                })
            },
            ev_tx,
        );

        manager.send_turn(test_turn("first", None));
        let mut saw_thinking = false;
        let thinking_deadline = tokio::time::Instant::now() + Duration::from_secs(2);
        while !saw_thinking && tokio::time::Instant::now() < thinking_deadline {
            if let Ok(Some(VoiceWsManagerEvent::Wire(VoiceWireEvent::Status { turn_id, state }))) =
                tokio::time::timeout(Duration::from_millis(200), ev_rx.recv()).await
            {
                if turn_id.as_deref() == Some("old-t1") && state == "thinking" {
                    saw_thinking = true;
                }
            }
        }
        assert!(saw_thinking, "never saw old-t1 thinking status");

        manager.barge_in();
        let mut got_stale = false;
        let mut got_proactive = false;
        let mut got_fresh = false;
        let deadline = tokio::time::Instant::now() + Duration::from_secs(2);
        while (!got_proactive || !got_fresh) && tokio::time::Instant::now() < deadline {
            if let Ok(Some(VoiceWsManagerEvent::Wire(ev))) =
                tokio::time::timeout(Duration::from_millis(200), ev_rx.recv()).await
            {
                match ev {
                    VoiceWireEvent::Delta { content, .. } if content == "STALE" => got_stale = true,
                    VoiceWireEvent::Proactive { content, .. } if content == "Hey check-in" => {
                        got_proactive = true
                    }
                    VoiceWireEvent::Final { content, .. } if content == "FRESH" => got_fresh = true,
                    _ => {}
                }
            }
        }

        manager.shutdown().await;
        server.abort();

        assert!(!got_stale);
        assert!(got_proactive);
        assert!(got_fresh);
    }

    #[tokio::test]
    async fn trailing_idle_status_does_not_resurrect_active_turn_id() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let origin = format!("http://127.0.0.1:{}", addr.port());

        let server = tokio::spawn(async move {
            let (tcp, _) = listener.accept().await.unwrap();
            let mut ws = accept_async(tcp).await.unwrap();
            while let Some(Ok(msg)) = ws.next().await {
                let Message::Text(txt) = msg else { continue };
                let parsed: serde_json::Value = serde_json::from_str(&txt).unwrap();
                if parsed.get("type").and_then(|v| v.as_str()) == Some("voice.turn") {
                    let _ = ws
                        .send(Message::Text(
                            r#"{"type":"voice.final","turn_id":"t-done","content":"All set"}"#.into(),
                        ))
                        .await;
                    let _ = ws
                        .send(Message::Text(
                            r#"{"type":"voice.status","turn_id":"t-done","state":"idle"}"#.into(),
                        ))
                        .await;
                    let _ = ws.close(None).await;
                    break;
                }
            }
        });

        let (ev_tx, mut ev_rx) = mpsc::unbounded_channel();
        let origin_clone = origin.clone();
        let manager = VoiceWsManager::spawn(
            VoiceWsSessionConfig {
                ping_interval: Duration::from_secs(10),
                initial_backoff: Duration::from_secs(10),
                max_backoff: Duration::from_secs(10),
                connect_timeout: Duration::from_secs(2),
            },
            move || {
                let o = origin_clone.clone();
                Box::pin(async move {
                    Ok(VoiceWsEndpoint {
                        origin: o,
                        auth: None,
                        auth_tag: 7,
                    })
                })
            },
            ev_tx,
        );

        manager.send_turn(test_turn("done", None));
        let mut disconnect_flag = None;
        let deadline = tokio::time::Instant::now() + Duration::from_secs(2);
        while disconnect_flag.is_none() && tokio::time::Instant::now() < deadline {
            if let Ok(Some(VoiceWsManagerEvent::Disconnected {
                had_active_or_pending_turn,
                auth_tag,
                ..
            })) = tokio::time::timeout(Duration::from_millis(200), ev_rx.recv()).await
            {
                assert_eq!(auth_tag, 7);
                disconnect_flag = Some(had_active_or_pending_turn);
            }
        }
        manager.shutdown().await;
        server.abort();
        assert_eq!(disconnect_flag, Some(false));
    }

    #[tokio::test]
    async fn reconnect_discards_queued_pending_turn() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let origin = format!("http://127.0.0.1:{}", addr.port());
        let received_turns = Arc::new(AtomicUsize::new(0));
        let received_turns_srv = Arc::clone(&received_turns);

        let server = tokio::spawn(async move {
            loop {
                let Ok((tcp, _)) = listener.accept().await else { break };
                let rt = Arc::clone(&received_turns_srv);
                tokio::spawn(async move {
                    if let Ok(mut ws) = accept_async(tcp).await {
                        while let Some(Ok(msg)) = ws.next().await {
                            let Message::Text(txt) = msg else { continue };
                            let parsed: serde_json::Value = serde_json::from_str(&txt).unwrap();
                            if parsed.get("type").and_then(|v| v.as_str()) == Some("voice.turn") {
                                rt.fetch_add(1, Ordering::SeqCst);
                            }
                        }
                    }
                });
            }
        });

        let (ev_tx, mut ev_rx) = mpsc::unbounded_channel();
        let origin_clone = origin.clone();
        let manager = VoiceWsManager::spawn(
            VoiceWsSessionConfig::default(),
            move || {
                let o = origin_clone.clone();
                Box::pin(async move {
                    Ok(VoiceWsEndpoint {
                        origin: o,
                        auth: None,
                        auth_tag: 1,
                    })
                })
            },
            ev_tx,
        );

        // Queue a turn and immediately call reconnect before it flushes.
        manager.send_turn(test_turn("secret-old-account", None));
        manager.reconnect();

        let mut saw_connected = false;
        let deadline = tokio::time::Instant::now() + Duration::from_secs(2);
        while !saw_connected && tokio::time::Instant::now() < deadline {
            if let Ok(Some(VoiceWsManagerEvent::Connected)) =
                tokio::time::timeout(Duration::from_millis(200), ev_rx.recv()).await
            {
                saw_connected = true;
            }
        }
        assert!(saw_connected);
        tokio::time::sleep(Duration::from_millis(40)).await;
        manager.shutdown().await;
        server.abort();
        assert_eq!(received_turns.load(Ordering::SeqCst), 0);
    }

    #[tokio::test]
    async fn send_turn_confirmed_fails_when_offline_and_succeeds_when_connected() {
        let received_turns = Arc::new(AtomicUsize::new(0));
        let rt_clone = Arc::clone(&received_turns);
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let origin = format!("http://{addr}");
        let server = tokio::spawn(async move {
            while let Ok((stream, _)) = listener.accept().await {
                let Ok(mut ws) = tokio_tungstenite::accept_async(stream).await else {
                    continue;
                };
                let rt = Arc::clone(&rt_clone);
                tokio::spawn(async move {
                    while let Some(Ok(Message::Text(txt))) = ws.next().await {
                        if let Ok(parsed) = serde_json::from_str::<serde_json::Value>(&txt) {
                            if parsed.get("type").and_then(|v| v.as_str()) == Some("voice.turn") {
                                rt.fetch_add(1, Ordering::SeqCst);
                            }
                        }
                    }
                });
            }
        });

        let (ev_tx, mut ev_rx) = mpsc::unbounded_channel();
        let offline_manager = VoiceWsManager::spawn(
            VoiceWsSessionConfig::default(),
            || Box::pin(async { Err("offline".to_string()) }),
            ev_tx.clone(),
        );
        let err = offline_manager
            .send_turn_confirmed(test_turn("keep-safe", None))
            .await
            .unwrap_err();
        assert_eq!(err, "voice_socket_offline");
        offline_manager.shutdown().await;

        let origin_clone = origin.clone();
        let online_manager = VoiceWsManager::spawn(
            VoiceWsSessionConfig::default(),
            move || {
                let o = origin_clone.clone();
                Box::pin(async move {
                    Ok(VoiceWsEndpoint {
                        origin: o,
                        auth: None,
                        auth_tag: 1,
                    })
                })
            },
            ev_tx,
        );
        let mut saw_connected = false;
        let deadline = tokio::time::Instant::now() + Duration::from_secs(2);
        while !saw_connected && tokio::time::Instant::now() < deadline {
            if let Ok(Some(VoiceWsManagerEvent::Connected)) =
                tokio::time::timeout(Duration::from_millis(200), ev_rx.recv()).await
            {
                saw_connected = true;
            }
        }
        assert!(saw_connected);
        online_manager
            .send_turn_confirmed(test_turn("sent-live", None))
            .await
            .unwrap();
        tokio::time::sleep(Duration::from_millis(40)).await;
        online_manager.shutdown().await;
        server.abort();
        assert_eq!(received_turns.load(Ordering::SeqCst), 1);
    }
}
