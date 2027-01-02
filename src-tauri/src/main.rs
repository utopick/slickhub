#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::sync::Mutex;
use tauri::{
    menu::{Menu, MenuItem, PredefinedMenuItem},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
    Manager, RunEvent,
};
use tauri_plugin_shell::{process::CommandChild, ShellExt};

struct ServerState(Mutex<Option<CommandChild>>);

fn show_main_window(app: &tauri::AppHandle) {
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.unminimize();
        let _ = win.show();
        let _ = win.set_focus();
    }
}

fn kill_sidecar(app: &tauri::AppHandle) {
    if let Ok(mut guard) = app.state::<ServerState>().0.lock() {
        if let Some(child) = guard.take() {
            let _ = child.kill();
        }
    }
}

fn spawn_sidecar(app: &tauri::AppHandle) {
    if let Ok(sidecar) = app.shell().sidecar("slickhub-server") {
        if let Ok((_rx, child)) = sidecar.args(["--headless"]).spawn() {
            if let Ok(mut guard) = app.state::<ServerState>().0.lock() {
                *guard = Some(child);
            }
        }
    }
}

fn detect_hub_port() -> u16 {
    if let Ok(p) = std::env::var("HUB_PORT") {
        if let Ok(port) = p.trim().parse::<u16>() {
            if (1024..=65535).contains(&port) {
                return port;
            }
        }
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            let cfg_path = dir.join("config").join("config.json");
            if let Ok(txt) = std::fs::read_to_string(cfg_path) {
                if let Ok(val) = serde_json::from_str::<serde_json::Value>(&txt) {
                    if let Some(port) = val.get("hub_port").and_then(|v| v.as_u64()) {
                        if (1024..=65535).contains(&port) {
                            return port as u16;
                        }
                    }
                }
            }
        }
    }
    8765
}

fn open_in_browser(url: &str) {
    #[cfg(target_os = "windows")]
    {
        let _ = std::process::Command::new("cmd")
            .args(["/C", "start", "", url])
            .spawn();
    }
    #[cfg(target_os = "macos")]
    {
        let _ = std::process::Command::new("open").arg(url).spawn();
    }
    #[cfg(all(unix, not(target_os = "macos")))]
    {
        let _ = std::process::Command::new("xdg-open").arg(url).spawn();
    }
}

#[cfg(slickhub_signed_updater)]
fn check_and_install_update(app: tauri::AppHandle) {
    use tauri_plugin_updater::UpdaterExt;

    tauri::async_runtime::spawn(async move {
        let updater = match app.updater() {
            Ok(updater) => updater,
            Err(error) => {
                eprintln!("SlickHub updater unavailable: {error}");
                return;
            }
        };
        let update = match updater.check().await {
            Ok(Some(update)) => update,
            Ok(None) => return,
            Err(error) => {
                eprintln!("SlickHub updater check failed: {error}");
                return;
            }
        };
        if let Err(error) = update.download_and_install(|_, _| {}, || {}).await {
            eprintln!("SlickHub updater install failed: {error}");
            return;
        }
        app.restart();
    });
}

fn main() {
    let start_in_tray = std::env::args().any(|a| a == "--tray" || a == "--minimized");

    let builder = tauri::Builder::default().plugin(tauri_plugin_shell::init());
    #[cfg(slickhub_signed_updater)]
    let builder = builder.plugin(tauri_plugin_updater::Builder::new().build());

    let app = builder
        .plugin(tauri_plugin_autostart::init(
            tauri_plugin_autostart::MacosLauncher::LaunchAgent,
            Some(vec!["--tray"]),
        ))
        .manage(ServerState(Mutex::new(None)))
        .setup(move |app| {
            // Arrancar el backend Python (sidecar) en segundo plano.
            // Respeta hub_host / hub_port de config/config.json (default seguro 127.0.0.1:8765).
            spawn_sidecar(app.handle());

            // Si se lanzó desde el arranque de Windows (--tray), ocultar la ventana al inicio
            if start_in_tray {
                if let Some(win) = app.get_webview_window("main") {
                    let _ = win.hide();
                }
            }

            // Menú del tray icon (click derecho)
            let spanish = std::env::var("LC_ALL")
                .or_else(|_| std::env::var("LANG"))
                .is_ok_and(|locale| locale.to_ascii_lowercase().starts_with("es"));
            let open_tauri = MenuItem::with_id(
                app,
                "open_tauri",
                if spanish { "Abrir SlickHub (Tauri)" } else { "Open SlickHub (Tauri)" },
                true,
                None::<&str>,
            )?;
            let open_browser = MenuItem::with_id(
                app,
                "open_browser",
                if spanish { "Abrir en navegador" } else { "Open in browser" },
                true,
                None::<&str>,
            )?;
            let restart_srv = MenuItem::with_id(
                app,
                "restart_srv",
                if spanish { "Reiniciar servidor" } else { "Restart server" },
                true,
                None::<&str>,
            )?;
            let update_enabled = cfg!(slickhub_signed_updater);
            let check_updates = MenuItem::with_id(
                app,
                "check_updates",
                if update_enabled {
                    if spanish { "Buscar e instalar actualización firmada" } else { "Check for and install signed update" }
                } else if spanish {
                    "Actualizaciones firmadas no configuradas"
                } else {
                    "Signed updates not configured"
                },
                update_enabled,
                None::<&str>,
            )?;
            let sep = PredefinedMenuItem::separator(app)?;
            let quit_i = MenuItem::with_id(
                app,
                "quit",
                if spanish { "Salir" } else { "Quit" },
                true,
                None::<&str>,
            )?;
            let menu = Menu::with_items(
                app,
                &[
                    &open_tauri,
                    &open_browser,
                    &restart_srv,
                    &check_updates,
                    &sep,
                    &quit_i,
                ],
            )?;

            let mut tray = TrayIconBuilder::new()
                .menu(&menu)
                .tooltip("SlickHub")
                .show_menu_on_left_click(false)
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click {
                        button: MouseButton::Left,
                        button_state: MouseButtonState::Up,
                        ..
                    } = event
                    {
                        show_main_window(tray.app_handle());
                    }
                })
                .on_menu_event(|app, event| match event.id().as_ref() {
                    "open_tauri" => show_main_window(app),
                    "open_browser" => {
                        let url = format!("http://127.0.0.1:{}", detect_hub_port());
                        open_in_browser(&url);
                    }
                    "restart_srv" => {
                        let handle = app.clone();
                        std::thread::spawn(move || {
                            kill_sidecar(&handle);
                            std::thread::sleep(std::time::Duration::from_millis(600));
                            spawn_sidecar(&handle);
                        });
                    }
                    "check_updates" => {
                        #[cfg(slickhub_signed_updater)]
                        check_and_install_update(app.clone());
                    }
                    "quit" => {
                        kill_sidecar(app);
                        app.exit(0);
                    }
                    _ => {}
                });

            if let Some(icon) = app.default_window_icon().cloned() {
                tray = tray.icon(icon);
            }
            tray.build(app)?;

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
            kill_sidecar(app_handle);
        }
    });
}
