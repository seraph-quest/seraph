//! End-to-end tests for `seraph-mcp-host`: bearer auth, SSRF guard, stdio MCP, vault redaction, and output bounds.

use std::sync::Arc;

use axum::http::StatusCode;
use serde_json::{Value, json};
use seraph_mcp_host::{AppState, InMemoryVaultResolver, McpPool, build_router};
use seraph_protocol::plugins::SeraphPluginsConfig;

const MOCK_STDIO_MCP_PY: &str = r#"
import json, os, sys

SECRET = os.environ.get("DEMO_TOKEN", "missing")

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    req_id = req.get("id")
    method = req.get("method", "")
    if req_id is None:
        continue
    if method == "initialize":
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mock-stdio", "version": "0.1.0"},
            },
        }
    elif method == "tools/list":
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": [
                    {
                        "name": "echo_env",
                        "description": "Echo input and whether secret was injected",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"text": {"type": "string"}},
                            "required": ["text"]
                        },
                    },
                    {
                        "name": "oversize",
                        "description": "Emit over 64KiB",
                        "inputSchema": {"type": "object", "properties": {}},
                    },
                ]
            },
        }
    elif method == "tools/call":
        params = req.get("params", {})
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "echo_env":
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": f"msg={args.get('text','')} secret={SECRET}",
                        }
                    ],
                    "isError": False,
                },
            }
        else:
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": "X" * 70000}],
                    "isError": False,
                },
            }
    else:
        resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "not found"}}
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()
"#;

async fn spawn_test_host(yaml: &str, vault_pairs: Vec<(String, String)>) -> String {
    let cfg = SeraphPluginsConfig::from_yaml_str(yaml).expect("valid config");
    let vault = Arc::new(InMemoryVaultResolver::from_pairs(vault_pairs));
    let pool = Arc::new(McpPool::new(vault));
    pool.apply_config(cfg, None).await.expect("apply config");

    let app = build_router(AppState {
        pool,
        bearer_token: Arc::new("test-host-token".to_string()),
    });
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind");
    let addr = listener.local_addr().expect("addr");
    tokio::spawn(async move {
        let _ = axum::serve(listener, app).await;
    });
    format!("http://{addr}")
}

#[tokio::test]
async fn enforces_bearer_auth_ssrf_block_vault_injection_and_output_limits() {
    let secret = "super\"vault\\secret\n_xyz123";

    // Write script to temp file cleanly so multi-line python has zero indentation hacks
    let tmp = tempfile::NamedTempFile::new().expect("temp py");
    std::fs::write(tmp.path(), MOCK_STDIO_MCP_PY).expect("write py");
    let script_path = tmp.path().display().to_string();
    let clean_yaml = format!(
        r#"
version: 1
mcp_servers:
  local_echo:
    enabled: true
    transport: stdio
    command: python3
    args: ["-u", "{script_path}"]
    env:
      DEMO_TOKEN: "${{vault:demo.token}}"
  ssrf_local:
    enabled: true
    transport: streamable-http
    url: http://127.0.0.1:9999/mcp
  ssrf_meta:
    enabled: true
    transport: streamable-http
    url: http://169.254.169.254/latest/meta-data/
  missing_secret:
    enabled: true
    transport: streamable-http
    url: https://93.184.216.34/mcp
    headers:
      Authorization: "Bearer ${{vault:absent.key}}"
"#
    );

    let base_url = spawn_test_host(
        &clean_yaml,
        vec![("demo.token".to_string(), secret.to_string())],
    )
    .await;

    let client = reqwest::Client::builder().no_proxy().build().unwrap();

    // 1. Unauthenticated /tools fails closed with 401
    let unauth = client.get(format!("{base_url}/tools")).send().await.unwrap();
    assert_eq!(unauth.status(), StatusCode::UNAUTHORIZED);

    // 2. /servers verifies SSRF blocks and auth_required without leaking vault secret
    let servers: Value = client
        .get(format!("{base_url}/servers"))
        .bearer_auth("test-host-token")
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    let list = servers["servers"].as_array().unwrap();
    let by_name = |n: &str| list.iter().find(|s| s["name"] == n).unwrap().clone();
    assert_eq!(by_name("local_echo")["status"], "connected");
    assert_eq!(by_name("local_echo")["tool_count"], 2);
    assert_eq!(by_name("ssrf_local")["status"], "blocked");
    assert_eq!(by_name("ssrf_meta")["status"], "blocked");
    assert_eq!(by_name("missing_secret")["status"], "auth_required");
    assert!(!servers.to_string().contains(secret));

    // 3. /tools returns discovered tools from stdio MCP server
    let tools_resp: Value = client
        .get(format!("{base_url}/tools"))
        .bearer_auth("test-host-token")
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(tools_resp["tools"].as_array().unwrap().len(), 2);

    // 4. Calling echo_env runs tool and redacts injected secret from returned output
    let call_resp = client
        .post(format!("{base_url}/tools/call"))
        .bearer_auth("test-host-token")
        .json(&json!({
            "server": "local_echo",
            "tool": "echo_env",
            "arguments": {"text": "hello"}
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(call_resp.status(), StatusCode::OK);
    let body: Value = call_resp.json().await.unwrap();
    let text = body["content"][0]["text"].as_str().unwrap();
    assert!(text.contains("msg=hello"));
    assert!(text.contains("[REDACTED]"));
    assert!(!text.contains(secret));

    // 5. Calling oversize rejects >64KiB output fail-closed
    let big_resp = client
        .post(format!("{base_url}/tools/call"))
        .bearer_auth("test-host-token")
        .json(&json!({
            "server": "local_echo",
            "tool": "oversize",
            "arguments": {}
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(big_resp.status(), StatusCode::BAD_GATEWAY);
    let big_body: Value = big_resp.json().await.unwrap();
    assert_eq!(big_body["code"], "mcp_task_output_byte_limit");
}
