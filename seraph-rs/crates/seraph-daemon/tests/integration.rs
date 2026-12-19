//! Integration tests for `seraph-daemon` client protocol, headers, capture blocklist, cooldown, and notifications.

use std::collections::BTreeSet;
use std::sync::{Arc, Mutex};

use axum::extract::{Path, State};
use axum::http::{HeaderMap, StatusCode};
use axum::routing::{get, post};
use axum::{Json, Router};
use serde_json::{Value, json};
use seraph_daemon::client::{EdgeBackendClient, UploadOutcome};
use seraph_protocol::edge::{ObserverContextPayload, PairedEdgeCredentials};

#[derive(Default)]
struct MockState {
    calls: Mutex<Vec<(String, HeaderMap, Value)>>,
    fail_captures: Mutex<bool>,
}

async fn spawn_mock_backend() -> (String, Arc<MockState>) {
    let state = Arc::new(MockState::default());

    let app = Router::new()
        .route("/health", get(|| async { Json(json!({"status": "ok"})) }))
        .route(
            "/api/nodes/edge/heartbeat",
            post(
                |State(st): State<Arc<MockState>>, headers: HeaderMap, Json(body): Json<Value>| async move {
                    assert_eq!(headers.get("authorization").unwrap(), "Bearer edge-cred-xyz");
                    assert_eq!(headers.get("x-seraph-node-device").unwrap(), "dev-1");
                    assert_eq!(headers.get("x-seraph-node-pairing").unwrap(), "pair-1");
                    assert_eq!(body["content_size"], 0);
                    assert_eq!(body["action_authority"], false);
                    assert_eq!(body["content_hash"], seraph_protocol::edge::EMPTY_CONTENT_SHA256);
                    assert_eq!(body["edge_mcp_servers"], json!(["apple-edge"]));
                    assert!(body["platform"].is_string());
                    let seq = body["sequence"].as_u64().unwrap();
                    st.calls
                        .lock()
                        .unwrap()
                        .push(("heartbeat".into(), headers, body));
                    if seq == 1 {
                        return (
                            StatusCode::CONFLICT,
                            Json(json!({
                                "status": "blocked",
                                "reason_code": "sequence_not_monotonic",
                                "last_sequence": 42
                            })),
                        );
                    }
                    assert_eq!(seq, 43);
                    (StatusCode::OK, Json(json!({"status": "accepted"})))
                },
            ),
        )
        .route(
            "/api/settings/screen-analysis",
            get(|State(st): State<Arc<MockState>>, headers: HeaderMap| async move {
                st.calls
                    .lock()
                    .unwrap()
                    .push(("settings".into(), headers, Value::Null));
                Json(json!({"enabled": true, "blocked_apps": ["secretapp"]}))
            }),
        )
        .route(
            "/api/observer/context",
            post(
                |State(st): State<Arc<MockState>>, headers: HeaderMap, Json(body): Json<Value>| async move {
                    st.calls
                        .lock()
                        .unwrap()
                        .push(("context".into(), headers, body));
                    Json(json!({"ok": true}))
                },
            ),
        )
        .route(
            "/api/observer/captures",
            post(
                |State(st): State<Arc<MockState>>, headers: HeaderMap, Json(body): Json<Value>| async move {
                    st.calls
                        .lock()
                        .unwrap()
                        .push(("capture".into(), headers, body));
                    if *st.fail_captures.lock().unwrap() {
                        (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({"detail": "err"})))
                    } else {
                        (StatusCode::OK, Json(json!({"status": "accepted"})))
                    }
                },
            ),
        )
        .route(
            "/api/observer/notifications/next",
            get(|State(st): State<Arc<MockState>>, headers: HeaderMap| async move {
                st.calls
                    .lock()
                    .unwrap()
                    .push(("notif_next".into(), headers, Value::Null));
                Json(json!({
                    "notification": {
                        "id": "notif-1",
                        "title": "Seraph",
                        "body": "Check in",
                        "fencing_token": 1
                    }
                }))
            }),
        )
        .route(
            "/api/observer/notifications/{id}/{action}",
            post(
                |State(st): State<Arc<MockState>>,
                 Path((id, action)): Path<(String, String)>,
                 headers: HeaderMap,
                 Json(body): Json<Value>| async move {
                    st.calls.lock().unwrap().push((
                        format!("notif_{action}:{id}"),
                        headers,
                        body,
                    ));
                    let body = match action.as_str() {
                        "display-attempted" => json!({"display_attempted": true}),
                        "ack" => json!({"acked": true}),
                        "fail" => json!({"failed": true}),
                        _ => json!({"ok": false}),
                    };
                    Json(body)
                },
            ),
        )
        .with_state(Arc::clone(&state));

    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        let _ = axum::serve(listener, app).await;
    });
    (format!("http://{addr}"), state)
}

#[tokio::test]
async fn edge_client_sends_paired_headers_enforces_blocklist_cooldown_and_receipts() {
    let (origin, state) = spawn_mock_backend().await;
    let creds = PairedEdgeCredentials::from_parts("dev-1", "pair-1", "edge-cred-xyz");
    let mut client =
        EdgeBackendClient::new(&origin, "native-daemon:mac".to_string(), Some(creds)).unwrap();

    // 1. Check health + authenticated settings
    let summary = client.check().await.unwrap();
    assert!(summary.health_ok);
    assert!(summary.authenticated);
    assert_eq!(summary.screen_analysis_enabled, Some(true));

    // 2. Post context verifies paired headers & absence of Origin header
    client
        .post_context(&ObserverContextPayload {
            active_window: "iTerm2 - zsh".to_string(),
            user_present: true,
            switch_timestamp: None,
        })
        .await
        .unwrap();

    // 2b. Post heartbeat sends sanitized edge MCP servers, platform, and empty SHA-256
    client
        .post_heartbeat(&["apple-edge".to_string(), "../bad".to_string()])
        .await
        .unwrap();

    // 3. Blocked app is never uploaded
    let blocked = client
        .upload_capture(b"PNGDATA", "1Password", "Vault", &BTreeSet::new())
        .await;
    assert_eq!(blocked, UploadOutcome::BlockedSensitiveApp);

    // 4. Allowed app uploads cleanly
    let uploaded = client
        .upload_capture(b"PNGDATA", "iTerm2", "zsh", &BTreeSet::new())
        .await;
    assert_eq!(uploaded, UploadOutcome::Uploaded);

    // 5. Capture 500 triggers cooldown backoff
    *state.fail_captures.lock().unwrap() = true;
    let failed = client
        .upload_capture(b"PNGDATA", "iTerm2", "zsh", &BTreeSet::new())
        .await;
    assert!(matches!(failed, UploadOutcome::Failed(_)));
    assert!(client.cooldown_remaining_secs().is_some());
    let skipped = client
        .upload_capture(b"PNGDATA", "iTerm2", "zsh", &BTreeSet::new())
        .await;
    assert_eq!(skipped, UploadOutcome::SkippedCooldown);

    // 6. Notification poll + ack carries X-Seraph-Daemon-Id + paired headers
    let item = client.poll_next_notification().await.unwrap().unwrap();
    assert_eq!(item.id, "notif-1");
    assert!(
        client
            .post_notification_receipt(&item.id, "ack", item.fencing_token, None)
            .await
            .unwrap()
    );

    let calls = state.calls.lock().unwrap();
    let (_, ctx_headers, _) = calls.iter().find(|(tag, _, _)| tag == "context").unwrap();
    assert_eq!(ctx_headers["authorization"], "Bearer edge-cred-xyz");
    assert_eq!(ctx_headers["x-seraph-node-device"], "dev-1");
    assert_eq!(ctx_headers["x-seraph-node-pairing"], "pair-1");
    assert!(ctx_headers.get("origin").is_none());

    let (_, ack_headers, ack_body) = calls
        .iter()
        .find(|(tag, _, _)| tag == "notif_ack:notif-1")
        .unwrap();
    assert_eq!(ack_headers["x-seraph-daemon-id"], "native-daemon:mac");
    assert_eq!(ack_body["fencing_token"], 1);
}
