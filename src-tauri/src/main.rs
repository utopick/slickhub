#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::sync::Mutex;
use tauri::{
    menu::{Menu, MenuItem},
    tray::TrayIconBuilder,
    Manager, RunEvent,
};
use tauri_plugin_shell::{process::CommandChild, ShellExt};

struct ServerState(Mutex<Option<CommandChild>>);

fn main() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_shell::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .plugin(tauri_plugin_autostart::init(
            tauri_plugin_autostart::MacosLauncher::LaunchAgent,
            Some(vec![]),
        ))
        .manage(ServerState(Mutex::new(None)))
        .setup(|app| {
            // Arrancar el backend Python (sidecar) en segundo plano.
            // Respeta hub_host / hub_port de config/config.json (default seguro 127.0.0.1:8765).
            if let Ok(sidecar) = app.shell().sidecar("slickhub-server") {
                if let Ok((_rx, child)) = sidecar.args(["--headless"]).spawn() {
                    if let Ok(mut guard) = app.state::<ServerState>().0.lock() {
                        *guard = Some(child);
                    }
                }
            }

            // Systray nativo mínimo (Win / macOS / Linux)
            let open_i = MenuItem::with_id(app, "open", "Abrir SlickHub", true, None::<&str>)?;
            let quit_i = MenuItem::with_id(app, "quit", "Salir", true, None::<&str>)?;
            let menu = Menu::with_items(app, &[&open_i, &quit_i])?;

            TrayIconBuilder::new()
                .menu(&menu)
                .on_menu_event(|app, event| match event.id().as_ref() {
                    "open" => {
                        if let Some(win) = app.get_webview_window("main") {
                            let _ = win.show();
                            let _ = win.set_focus();
                        }
                    }
                    "quit" => {
                        if let Ok(mut guard) = app.state::<ServerState>().0.lock() {
                            if let Some(child) = guard.take() {
                                let _ = child.kill();
                            }
                        }
                        app.exit(0);
                    }
                    _ => {}
                })
                .build(app)?;

            Ok(())
        })
        .on_window_event(|window, event| {
            // Al cerrar la ventana, minimizar al systray en lugar de matar el servidor
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                let _ = window.hide();
                api.prevent_close();
            }
        })
        .build(tauri::generate_context!())
        .expect("error al construir SlickHub");

    app.run(|app_handle, event| {
        if let RunEvent::Exit = event {
            if let Ok(mut guard) = app_handle.state::<ServerState>().0.lock() {
                if let Some(child) = guard.take() {
                    let _ = child.kill();
                }
            }
        }
    });
}
