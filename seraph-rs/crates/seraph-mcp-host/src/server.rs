//! Axum HTTP router and bearer-token middleware for `seraph-mcp-host`.

use std::sync::Arc;

use axum::extract::{Request, State};
use axum::http::{StatusCode, header::AUTHORIZATION};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use seraph_protocol::secrets::constant_time_eq;

use crate::mcp_pool::{McpHostError, McpPool};

#[derive(Clone)]
pub struct AppState {
    pub pool: Arc<McpPool>,
    pub bearer_token: Arc<String>,
}

#[derive(Debug, Serialize)]
struct HealthResponse {
    status: &'static str,
    servers_total: usize,
    servers_connected: usize,
    tools_total: usize,
}

#[derive(Debug, Deserialize)]
struct CallToolRequest {
    server: String,
    tool: String,
    #[serde(default)]
    arguments: Value,
}

pub fn build_router(state: AppState) -> Router {
    let authed = Router::new()
        .route("/servers", get(get_servers))
        .route("/tools", get(get_tools))
        .route("/tools/call", post(post_call_tool))
        .route("/reload", post(post_reload))
        .route_layer(middleware::from_fn_with_state(state.clone(), require_bearer));

    Router::new()
        .route("/health", get(get_health))
        .merge(authed)
        .with_state(state)
}

async fn require_bearer(
    State(state): State<AppState>,
    req: Request,
    next: Next,
) -> Result<Response, StatusCode> {
    let header_val = req
        .headers()
        .get(AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("");
    let Some(presented) = header_val.strip_prefix("Bearer ") else {
        return Err(StatusCode::UNAUTHORIZED);
    };
    if state.bearer_token.is_empty()
        || !constant_time_eq(presented.as_bytes(), state.bearer_token.as_bytes())
    {
        return Err(StatusCode::UNAUTHORIZED);
    }
    Ok(next.run(req).await)
}

async fn get_health(State(state): State<AppState>) -> impl IntoResponse {
    let servers = state.pool.list_servers().await;
    let connected = servers.iter().filter(|s| s.status == "connected").count();
    let tools = state.pool.list_tools().await;
    Json(HealthResponse {
        status: "ok",
        servers_total: servers.len(),
        servers_connected: connected,
        tools_total: tools.len(),
    })
}

async fn get_servers(State(state): State<AppState>) -> impl IntoResponse {
    let servers = state.pool.list_servers().await;
    Json(json!({ "servers": servers }))
}

async fn get_tools(State(state): State<AppState>) -> impl IntoResponse {
    let tools = state.pool.list_tools().await;
    Json(json!({ "tools": tools }))
}

async fn post_call_tool(
    State(state): State<AppState>,
    Json(req): Json<CallToolRequest>,
) -> Response {
    match state.pool.call_tool(&req.server, &req.tool, req.arguments).await {
        Ok(outcome) => (StatusCode::OK, Json(json!(outcome))).into_response(),
        Err(McpHostError::ServerUnavailable(msg)) => {
            (StatusCode::BAD_GATEWAY, Json(json!({ "ok": false, "error": msg }))).into_response()
        }
        Err(McpHostError::ToolNotFound { server, tool }) => (
            StatusCode::NOT_FOUND,
            Json(json!({ "ok": false, "error": format!("unknown tool '{server}:{tool}'") })),
        )
            .into_response(),
        Err(e @ McpHostError::OutputLimitExceeded { .. }) => (
            StatusCode::BAD_GATEWAY,
            Json(json!({ "ok": false, "error": e.to_string(), "code": "mcp_task_output_byte_limit" })),
        )
            .into_response(),
        Err(e) => (
            StatusCode::BAD_GATEWAY,
            Json(json!({ "ok": false, "error": e.to_string() })),
        )
            .into_response(),
    }
}

async fn post_reload(State(state): State<AppState>) -> Response {
    match state.pool.reload().await {
        Ok(servers) => (StatusCode::OK, Json(json!({ "servers": servers }))).into_response(),
        Err(e) => (
            StatusCode::BAD_REQUEST,
            Json(json!({ "ok": false, "error": e.to_string() })),
        )
            .into_response(),
    }
}
