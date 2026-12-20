pub mod commands;
pub mod platform_ios;
pub mod platform_linux;
pub mod platform_macos;
pub mod state;

use std::sync::Arc;
#[cfg(target_os = "macos")]
use tauri::Manager;

use crate::state::{
    AppState, barge_in_active_voice_turn, reconcile_edge_worker, shutdown_voice_ws,
    start_voice_ws_manager, stop_edge_worker,
};

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let app_state = Arc::new(AppState::load_or_default());
    let exit_state = Arc::clone(&app_state);

    let builder = tauri::Builder::default();
    #[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
    let builder = builder.plugin(tauri_plugin_global_shortcut::Builder::new().build());

    builder
        .manage(Arc::clone(&app_state))
        .setup(move |app| {
            let handle = app.handle().clone();
            let state_clone = Arc::clone(&app_state);
            let (hotkey, vocab, voice_language, open_main_on_start) = tauri::async_runtime::block_on(async {
                let cfg = state_clone.config.read().await.clone();
                let vocab = state_clone.vocabulary.read().await.clone();
                let has_session = state_clone.operator_cookie.read().await.is_some()
                    || state_clone.mobile_pairing.read().await.is_some();
                let open_main = crate::state::should_open_main_on_startup(&cfg, has_session);
                (cfg.hotkey, vocab, cfg.voice_language, open_main)
            });

            let ws_state = Arc::clone(&state_clone);
            #[cfg(target_os = "macos")]
            platform_macos::init_macos_bridge(
                &handle,
                state_clone,
                &hotkey,
                &vocab,
                &voice_language,
                open_main_on_start,
            );

            #[cfg(target_os = "ios")]
            {
                let _ = (&hotkey, open_main_on_start);
                platform_ios::init_ios_bridge(&handle, state_clone, &vocab, &voice_language);
            }

            #[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
            {
                let _ = (&vocab, &voice_language, open_main_on_start);
                platform_linux::init_linux_bridge(&handle, state_clone, &hotkey);
            }

            tauri::async_runtime::block_on(start_voice_ws_manager(
                handle,
                Arc::clone(&ws_state),
                commands::play_native_audio,
            ));
            #[cfg(target_os = "macos")]
            platform_macos::install_notification_delegate();
            tauri::async_runtime::block_on(reconcile_edge_worker(&ws_state));

            Ok(())
        })
        .on_window_event(|_window, _event| {
            #[cfg(target_os = "macos")]
            if _window.label() == "main" {
                match _event {
                    tauri::WindowEvent::CloseRequested { api, .. } => {
                        api.prevent_close();
                        platform_macos::hide_main_window(_window);
                    }
                    tauri::WindowEvent::Focused(true) => {
                        platform_macos::hide_hud_if_visible(_window.app_handle());
                    }
                    _ => {}
                }
            }
            #[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
            if _window.label() == "main" {
                if let tauri::WindowEvent::Focused(true) = _event {
                    use tauri::Emitter;
                    platform_linux::hide_hud(_window.app_handle());
                    let _ = _window.app_handle().emit("seraph://hud-visibility", false);
                }
            }
        })
        .invoke_handler(tauri::generate_handler![
            commands::get_desktop_status,
            commands::get_desktop_config,
            commands::save_desktop_config,
            commands::desktop_login,
            commands::toggle_hud,
            commands::hide_hud,
            commands::set_hud_height,
            commands::expand_to_console,
            commands::start_voice_input,
            commands::stop_voice_input,
            commands::voice_barge_in,
            commands::set_speak_enabled,
            commands::set_active_session,
            commands::clear_voice_error,
            commands::send_voice_text,
            commands::get_vocabulary,
            commands::save_vocabulary,
            commands::get_edge_status,
            commands::trigger_edge_notification,
            commands::reload_edge_mcp_bridge,
            commands::get_vpn_connectivity_status,
            commands::save_mobile_pairing,
            commands::preview_mobile_pairing_input,
            commands::open_system_settings,
            commands::preview_voice_sample,
            commands::scan_ios_pairing_qr,
            commands::clear_mobile_pairing,
            commands::get_mobile_pairing_status,
            commands::schedule_local_reminder,
            commands::trigger_action_button_voice,
            commands::backend_proxy_request,
            commands::backend_proxy_binary,
            commands::capture_region_preview,
            commands::confirm_capture_upload,
            commands::discard_capture_preview,
            commands::list_offline_drafts,
            commands::enqueue_offline_draft,
            commands::replay_offline_draft,
            commands::discard_offline_draft,
        ])
        .build(tauri::generate_context!())
        .expect("error while building Seraph app")
        .run(move |_app, event| {
            if let tauri::RunEvent::Exit = event {
                #[cfg(target_os = "macos")]
                platform_macos::shutdown_macos_bridge();
                #[cfg(target_os = "ios")]
                platform_ios::barge_in_audio();
                #[cfg(all(not(target_os = "macos"), not(target_os = "ios"), not(target_os = "android")))]
                platform_linux::barge_in_audio();

                let shutdown_state = Arc::clone(&exit_state);
                tauri::async_runtime::block_on(async move {
                    barge_in_active_voice_turn(&shutdown_state).await;
                    stop_edge_worker(&shutdown_state).await;
                    shutdown_voice_ws(&shutdown_state).await;
                    #[cfg(not(any(target_os = "ios", target_os = "android")))]
                    {
                        let bridge = shutdown_state.mcp_bridge_task.lock().await.take();
                        if let Some(handle) = bridge {
                            handle.stop().await;
                        }
                    }
                });
            }
        });
}
