//! Supervised opt-in background edge notification worker (#1638).
//!
//! Never performs background screen capture or scraping. Posts fenced
//! `display-attempted` BEFORE OS display, then `ack` or `fail`, and drops
//! untrusted deep links before invoking the platform notifier.

#![cfg(feature = "desktop-edge")]

use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use seraph_daemon::client::{DaemonClientError, EdgeBackendClient, NotificationReceiptAction};
use seraph_protocol::edge::{
    NativeNotificationItem, PairedEdgeCredentials, validate_notification_deep_link,
};
use tokio::sync::oneshot;
use tokio::task::JoinHandle;
use tracing::{info, warn};

pub type NotificationDisplayFn =
    Arc<dyn Fn(&str, &str, &str, Option<&str>) -> Result<(), String> + Send + Sync>;

#[derive(Debug, Clone)]
pub struct EdgeWorkerConfig {
    pub origin: String,
    pub worker_id: String,
    pub creds: PairedEdgeCredentials,
    pub poll_interval: Duration,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum NotificationStepOutcome {
    Empty,
    Delivered(String),
    DisplayFailed { id: String, reason: String },
    StaleFence(String),
    InvalidId,
    AuthRejected,
    Error(String),
}

fn is_valid_notification_id(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 128
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

fn sanitize_reason(raw: &str) -> String {
    raw.chars()
        .map(|c| if c.is_control() { ' ' } else { c })
        .take(200)
        .collect()
}

/// Execute the fenced notification state machine for one polled item.
pub async fn process_single_notification<F>(
    client: &EdgeBackendClient,
    item: NativeNotificationItem,
    display: F,
) -> NotificationStepOutcome
where
    F: FnOnce(&str, &str, &str, Option<&str>) -> Result<(), String>,
{
    if !is_valid_notification_id(&item.id) {
        return NotificationStepOutcome::InvalidId;
    }

    let safe_deep_link = item
        .target_url
        .as_deref()
        .and_then(|raw| validate_notification_deep_link(raw).ok());

    match client
        .post_notification_receipt(
            &item.id,
            NotificationReceiptAction::DisplayAttempted.as_str(),
            item.fencing_token,
            None,
        )
        .await
    {
        Ok(true) => {}
        Ok(false) => {
            return NotificationStepOutcome::StaleFence(item.id);
        }
        Err(DaemonClientError::Rejected { status: 401 | 403, .. }) => {
            return NotificationStepOutcome::AuthRejected;
        }
        Err(DaemonClientError::Rejected { status: 404 | 409, .. }) => {
            return NotificationStepOutcome::StaleFence(item.id);
        }
        Err(err) => {
            return NotificationStepOutcome::Error(err.to_string());
        }
    }

    match display(&item.id, &item.title, &item.body, safe_deep_link.as_deref()) {
        Ok(()) => {
            match client
                .post_notification_receipt(
                    &item.id,
                    NotificationReceiptAction::Ack.as_str(),
                    item.fencing_token,
                    None,
                )
                .await
            {
                Ok(true) => NotificationStepOutcome::Delivered(item.id),
                Ok(false) => NotificationStepOutcome::StaleFence(item.id),
                Err(DaemonClientError::Rejected { status: 401 | 403, .. }) => {
                    NotificationStepOutcome::AuthRejected
                }
                Err(err) => NotificationStepOutcome::Error(err.to_string()),
            }
        }
        Err(reason) => {
            let safe_reason = sanitize_reason(&reason);
            let _ = client
                .post_notification_receipt(
                    &item.id,
                    NotificationReceiptAction::Fail.as_str(),
                    item.fencing_token,
                    Some(safe_reason.clone()),
                )
                .await;
            NotificationStepOutcome::DisplayFailed {
                id: item.id,
                reason: safe_reason,
            }
        }
    }
}

pub struct EdgeWorkerHandle {
    shutdown_tx: Option<oneshot::Sender<()>>,
    task: JoinHandle<()>,
}

impl EdgeWorkerHandle {
    pub async fn stop(mut self) {
        if let Some(tx) = self.shutdown_tx.take() {
            let _ = tx.send(());
        }
        let _ = self.task.await;
    }
}

/// Spawn the opt-in supervised notification polling worker.
///
/// Updates `running_flag` truthfully: `true` only while actively polling,
/// `false` on shutdown, init failure, or auth rejection (401/403).
pub fn spawn_edge_worker(
    config: EdgeWorkerConfig,
    running_flag: Arc<AtomicBool>,
    display_fn: NotificationDisplayFn,
) -> EdgeWorkerHandle {
    let (shutdown_tx, mut shutdown_rx) = oneshot::channel();
    let task = tokio::spawn(async move {
        let client = match EdgeBackendClient::new(
            &config.origin,
            config.worker_id,
            Some(config.creds),
        ) {
            Ok(c) => c,
            Err(err) => {
                warn!("edge worker failed to initialize client: {err}");
                running_flag.store(false, Ordering::Release);
                return;
            }
        };

        running_flag.store(true, Ordering::Release);
        info!("edge notification worker started");
        let base_interval = config.poll_interval.max(Duration::from_secs(5));
        let max_backoff = Duration::from_secs(300);
        let mut backoff = base_interval;

        loop {
            let sleep_dur = match client.poll_next_notification().await {
                Ok(Some(item)) => {
                    backoff = base_interval;
                    let outcome = process_single_notification(
                        &client,
                        item,
                        |id, title, body, link| display_fn(id, title, body, link),
                    )
                    .await;
                    if outcome == NotificationStepOutcome::AuthRejected {
                        warn!("edge worker auth rejected; parking");
                        break;
                    }
                    if matches!(outcome, NotificationStepOutcome::Delivered(_)) {
                        Duration::from_millis(500)
                    } else {
                        base_interval
                    }
                }
                Ok(None) => {
                    backoff = base_interval;
                    base_interval
                }
                Err(DaemonClientError::Rejected { status: 401 | 403, .. }) => {
                    warn!("edge worker poll auth rejected; parking");
                    break;
                }
                Err(err) => {
                    warn!("edge worker poll error: {err}");
                    let wait = backoff;
                    backoff = (backoff * 2).min(max_backoff);
                    wait
                }
            };

            tokio::select! {
                _ = &mut shutdown_rx => break,
                _ = tokio::time::sleep(sleep_dur) => {}
            }
        }

        running_flag.store(false, Ordering::Release);
        info!("edge notification worker stopped");
    });

    EdgeWorkerHandle {
        shutdown_tx: Some(shutdown_tx),
        task,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;

    fn dummy_creds() -> PairedEdgeCredentials {
        PairedEdgeCredentials::from_parts("dev-1", "pair-1", "tok-1")
    }

    async fn spawn_mock_receipt_server(
        display_attempted_status: u16,
    ) -> (String, Arc<Mutex<Vec<String>>>, tokio::task::JoinHandle<()>) {
        spawn_mock_receipt_server_with_flag(display_attempted_status, true).await
    }

    async fn spawn_mock_receipt_server_with_flag(
        display_attempted_status: u16,
        display_attempted_flag: bool,
    ) -> (String, Arc<Mutex<Vec<String>>>, tokio::task::JoinHandle<()>) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let seen = Arc::new(Mutex::new(Vec::<String>::new()));
        let seen_clone = Arc::clone(&seen);
        let handle = tokio::spawn(async move {
            for _ in 0..4 {
                let Ok((mut stream, _)) = listener.accept().await else {
                    break;
                };
                let mut buf = vec![0u8; 4096];
                let n = stream.read(&mut buf).await.unwrap_or(0);
                let req = String::from_utf8_lossy(&buf[..n]);
                let first_line = req.lines().next().unwrap_or("").to_string();
                let (status, body) = if first_line.contains("/display-attempted ") {
                    seen_clone.lock().unwrap().push("display-attempted".to_string());
                    (
                        display_attempted_status,
                        format!(r#"{{"display_attempted":{display_attempted_flag}}}"#),
                    )
                } else if first_line.contains("/ack ") {
                    seen_clone.lock().unwrap().push("ack".to_string());
                    (200, r#"{"acked":true}"#.to_string())
                } else if first_line.contains("/fail ") {
                    seen_clone.lock().unwrap().push("fail".to_string());
                    (200, r#"{"failed":true}"#.to_string())
                } else {
                    (404, "{}".to_string())
                };
                let resp = format!(
                    "HTTP/1.1 {status} OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = stream.write_all(resp.as_bytes()).await;
                let _ = stream.flush().await;
            }
        });
        (format!("http://{addr}"), seen, handle)
    }

    #[tokio::test]
    async fn notification_order_display_attempted_then_display_then_ack_and_drops_bad_link() {
        let (origin, seen, server) = spawn_mock_receipt_server(200).await;
        let client = EdgeBackendClient::new(&origin, "w-1".to_string(), Some(dummy_creds())).unwrap();
        let item = NativeNotificationItem {
            id: "notif-1".to_string(),
            title: "Reminder".to_string(),
            body: "Check inbox".to_string(),
            fencing_token: Some(7),
            target_url: Some("https://evil.example/steal".to_string()),
        };
        let seen_display = Arc::clone(&seen);
        let outcome = process_single_notification(&client, item, |_id, _t, _b, link| {
            assert!(link.is_none(), "untrusted deep link must be dropped");
            seen_display.lock().unwrap().push("display".to_string());
            Ok(())
        })
        .await;
        assert_eq!(outcome, NotificationStepOutcome::Delivered("notif-1".to_string()));
        assert_eq!(
            *seen.lock().unwrap(),
            vec!["display-attempted", "display", "ack"]
        );
        server.abort();
    }

    #[tokio::test]
    async fn stale_fence_409_skips_display_and_display_error_posts_fail() {
        let (origin_stale, seen_stale, server_stale) = spawn_mock_receipt_server(409).await;
        let client_stale =
            EdgeBackendClient::new(&origin_stale, "w-1".to_string(), Some(dummy_creds())).unwrap();
        let item = NativeNotificationItem {
            id: "notif-2".to_string(),
            title: "Old".to_string(),
            body: "Stale".to_string(),
            fencing_token: Some(3),
            target_url: Some("seraph://view/inbox".to_string()),
        };
        let called = Arc::new(AtomicBool::new(false));
        let called_clone = Arc::clone(&called);
        let outcome = process_single_notification(&client_stale, item.clone(), |_, _, _, _| {
            called_clone.store(true, Ordering::SeqCst);
            Ok(())
        })
        .await;
        assert_eq!(outcome, NotificationStepOutcome::StaleFence("notif-2".to_string()));
        assert!(!called.load(Ordering::SeqCst));
        assert_eq!(*seen_stale.lock().unwrap(), vec!["display-attempted"]);
        server_stale.abort();

        let (origin_fail, seen_fail, server_fail) = spawn_mock_receipt_server(200).await;
        let client_fail =
            EdgeBackendClient::new(&origin_fail, "w-1".to_string(), Some(dummy_creds())).unwrap();
        let outcome_fail = process_single_notification(&client_fail, item, |_, _, _, link| {
            assert_eq!(link, Some("seraph://view/inbox"));
            Err("permission_denied".to_string())
        })
        .await;
        assert_eq!(
            outcome_fail,
            NotificationStepOutcome::DisplayFailed {
                id: "notif-2".to_string(),
                reason: "permission_denied".to_string(),
            }
        );
        assert_eq!(*seen_fail.lock().unwrap(), vec!["display-attempted", "fail"]);
        server_fail.abort();
    }

    #[tokio::test]
    async fn http_200_display_attempted_false_skips_display_and_ack() {
        let (origin, seen, server) = spawn_mock_receipt_server_with_flag(200, false).await;
        let client = EdgeBackendClient::new(&origin, "w-1".to_string(), Some(dummy_creds())).unwrap();
        let item = NativeNotificationItem {
            id: "notif-3".to_string(),
            title: "Stale 200".to_string(),
            body: "Should skip".to_string(),
            fencing_token: Some(9),
            target_url: None,
        };
        let called = Arc::new(AtomicBool::new(false));
        let called_clone = Arc::clone(&called);
        let outcome = process_single_notification(&client, item, |_, _, _, _| {
            called_clone.store(true, Ordering::SeqCst);
            Ok(())
        })
        .await;
        assert_eq!(outcome, NotificationStepOutcome::StaleFence("notif-3".to_string()));
        assert!(!called.load(Ordering::SeqCst));
        assert_eq!(*seen.lock().unwrap(), vec!["display-attempted"]);
        server.abort();
    }
}
