pub mod commands;
pub mod platform_linux;
pub mod platform_macos;
pub mod state;

use std::sync::Arc;
use std::sync::atomic::Ordering;

use crate::state::AppState;

pub fn run() {
    let app_state = Arc::new(AppState::load_or_default());

    let builder = tauri::Builder::default();
    #[cfg(not(target_os = "macos"))]
    let builder = builder.plugin(tauri_plugin_global_shortcut::Builder::new().build());

    builder
        .manage(Arc::clone(&app_state))
        .setup(move |app| {
            let handle = app.handle().clone();
            let state_clone = Arc::clone(&app_state);
            let (hotkey, vocab, edge_enabled) = tauri::async_runtime::block_on(async {
                let cfg = state_clone.config.read().await.clone();
                let vocab = state_clone.vocabulary.read().await.clone();
                (cfg.hotkey, vocab, cfg.edge_daemon_enabled)
            });

            if edge_enabled {
                state_clone.edge_daemon_running.store(true, Ordering::Relaxed);
            }

            #[cfg(target_os = "macos")]
            platform_macos::init_macos_bridge(&handle, state_clone, &hotkey, &vocab);

            #[cfg(not(target_os = "macos"))]
            platform_linux::init_linux_bridge(&handle, state_clone, &hotkey);

            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            commands::get_desktop_status,
            commands::get_desktop_config,
            commands::save_desktop_config,
            commands::toggle_hud,
            commands::hide_hud,
            commands::expand_to_console,
            commands::start_voice_input,
            commands::stop_voice_input,
            commands::voice_barge_in,
            commands::set_speak_enabled,
            commands::send_voice_text,
            commands::get_vocabulary,
            commands::save_vocabulary,
            commands::get_edge_status,
            commands::trigger_edge_notification,
            commands::reload_edge_mcp_bridge,
            commands::backend_proxy_request,
        ])
        .build(tauri::generate_context!())
        .expect("error while building Seraph desktop app")
        .run(|_app, event| {
            if let tauri::RunEvent::Exit = event {
                #[cfg(target_os = "macos")]
                platform_macos::shutdown_macos_bridge();
            }
        });
}
