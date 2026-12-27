#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::{
    fs,
    io::{BufRead, Read, Write},
    path::PathBuf,
    process::{Command, Stdio},
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        Arc, Mutex,
    },
    thread,
    time::{Duration, Instant},
};
use std::os::windows::process::CommandExt;
use serde_json::{json, Value};
use tauri::{
    menu::{Menu, MenuItem, PredefinedMenuItem},
    tray::{MouseButton, TrayIconBuilder, TrayIconEvent},
    AppHandle, Manager, Monitor, PhysicalPosition, PhysicalSize, WebviewUrl, WebviewWindow,
    WebviewWindowBuilder,
};
use tauri_plugin_updater::{Update, UpdaterExt};
use url::Url;

// Match the current PC window size. The same dimensions are the minimum resize size.
const WINDOW_WIDTH: f64 = 643.0;
const WINDOW_HEIGHT: f64 = 857.0;
const SCREEN_MARGIN: f64 = 8.0;
const MIN_WIDTH: f64 = WINDOW_WIDTH;
const MIN_HEIGHT: f64 = WINDOW_HEIGHT;
mod cli;
mod connection;
mod engine_process;
mod shared;
mod tray_usage;
mod updates;
use connection::{ConnectionConfig, Mode};
use shared::{config_dir, korean, text, ENGINE};
use updates::{Flow, Outcome, Phase};

const RELEASES: &str = "https://github.com/cloim/StackPad/releases/latest";

// The engine writes a fresh control token into the user's folder; only this user's tray can read it.
fn shutdown_engine(stop_services: bool) {
    let body = json!({ "stop_services": stop_services }).to_string();
    let _ = engine_request("POST", "/api/engine/shutdown", &body, "", "", Duration::from_secs(120));
}

// A portable copy has no installer to run, so it only points to the download page.
fn portable() -> bool {
    std::env::current_exe()
        .ok()
        .and_then(|exe| exe.parent().map(|dir| dir.join("portable").exists()))
        .unwrap_or(false)
}

struct Updates {
    item: Mutex<MenuItem<tauri::Wry>>,
    tailnet: Mutex<Option<MenuItem<tauri::Wry>>>,
    external: Mutex<Option<String>>,
    flow: Mutex<Flow<Update>>,
    usage: Mutex<Value>,
}

struct DesktopConnection {
    config: Mutex<ConnectionConfig>,
    remote_session: Mutex<String>,
    offline_error: Mutex<Option<String>>,
    needs_setup: AtomicBool,
    engine_stop: Mutex<Option<Arc<AtomicBool>>>,
    generation: AtomicU64,
}

impl DesktopConnection {
    fn new(config: ConnectionConfig, offline_error: Option<String>, needs_setup: bool) -> Self {
        Self {
            config: Mutex::new(config),
            remote_session: Mutex::new(String::new()),
            offline_error: Mutex::new(offline_error),
            needs_setup: AtomicBool::new(needs_setup),
            engine_stop: Mutex::new(None),
            generation: AtomicU64::new(1),
        }
    }

    fn is_setup(&self) -> bool {
        self.needs_setup.load(Ordering::SeqCst)
    }

    fn snapshot(&self) -> ConnectionConfig {
        self.config
            .lock()
            .map(|guard| guard.clone())
            .unwrap_or_default()
    }

    fn session(&self) -> String {
        self.remote_session
            .lock()
            .map(|guard| guard.clone())
            .unwrap_or_default()
    }

    fn bump(&self) -> u64 {
        self.generation.fetch_add(1, Ordering::SeqCst) + 1
    }

    fn current_generation(&self) -> u64 {
        self.generation.load(Ordering::SeqCst)
    }

    fn stop_engine_watcher(&self) {
        if let Ok(mut guard) = self.engine_stop.lock() {
            if let Some(flag) = guard.take() {
                flag.store(true, Ordering::SeqCst);
            }
        }
    }
}

fn refresh_popup(app: &AppHandle) {
    let Some(state) = app.try_state::<Updates>() else { return; };
    let data = state.usage.lock().map(|g| g.clone()).unwrap_or(Value::Null);
    let available = state.flow.lock().map(|g| g.pending.is_some()).unwrap_or(false);
    tray_usage::update(app, data, available);
}

fn engine_request(method: &str, path: &str, body: &str, session: &str, lang: &str, timeout: Duration) -> Option<(u16, String)> {
    let key = fs::read_to_string(config_dir()?.join("control-token")).ok()?;
    let mut stream = shared::connect_verified(ENGINE, key.trim()).ok()?;
    stream.set_read_timeout(Some(timeout)).ok()?;
    let proof = shared::control_proof(key.trim(), method, path, body);
    let request = format!(
        "{method} {path} HTTP/1.1\r\nHost: {ENGINE}\r\nX-StackPad-Control: {proof}\r\nX-StackPad-Session: {session}\r\nX-StackPad-Lang: {lang}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len()
    );
    stream.write_all(request.as_bytes()).ok()?;
    let mut reply = String::new();
    stream.take(1_048_576).read_to_string(&mut reply).ok()?;
    let (headers, body) = reply.split_once("\r\n\r\n")?;
    let status = headers.split_whitespace().nth(1)?.parse().ok()?;
    Some((status, body.to_owned()))
}

fn desktop_get(path: &str) -> Option<Value> {
    let (status, body) = engine_request("GET", path, "", "", "", Duration::from_secs(15))?;
    if status != 200 {
        return None;
    }
    serde_json::from_str(&body).ok()
}

fn is_local_engine_url(url: &Url) -> bool {
    url.scheme() == "http" && url.host_str() == Some("127.0.0.1") && url.port() == Some(48731)
}

fn is_bundled_app_url(url: &Url) -> bool {
    matches!(url.scheme(), "http" | "https" | "tauri")
        && matches!(url.host_str(), Some("tauri.localhost") | Some("localhost"))
        && url.port().is_none()
}

fn is_configured_remote_url(url: &Url, config: &ConnectionConfig) -> bool {
    let Some(remote_origin) = config.active_remote_url() else {
        return false;
    };
    let Ok(expected) = Url::parse(remote_origin) else {
        return false;
    };
    url.scheme() == "https"
        && url.host_str() == expected.host_str()
        && url.port_or_known_default() == expected.port_or_known_default()
}

fn verify_connection_caller(window: &WebviewWindow, config: &ConnectionConfig) -> Result<(), String> {
    if window.label() != "main" {
        return Err("Invalid window".into());
    }
    let url = window.url().map_err(|_| "Invalid window URL".to_string())?;
    if is_local_engine_url(&url) || is_bundled_app_url(&url) || is_configured_remote_url(&url, config) {
        Ok(())
    } else {
        Err("Unauthorized origin".into())
    }
}

#[tauri::command]
async fn desktop_request(
    window: WebviewWindow,
    method: String,
    path: String,
    body: String,
    session: String,
    lang: String,
) -> Result<Value, String> {
    let allowed = matches!(
        (method.as_str(), path.as_str()),
        ("GET", "/api/auth/settings" | "/api/tailscale")
            | ("POST", "/api/auth/desktop" | "/api/auth/desktop/claim" | "/api/tailscale/connect")
            | ("PUT", "/api/auth/client")
    );
    let is_main = window.label() == "main" && window.url().is_ok_and(|url| is_local_engine_url(&url));
    let valid_session = session.len() <= 128
        && session
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_');
    if !allowed || !is_main || !valid_session || body.len() > 16_384 || !matches!(lang.as_str(), "ko" | "en") {
        return Err("Invalid desktop request".into());
    }
    tauri::async_runtime::spawn_blocking(move || {
        engine_request(&method, &path, &body, &session, &lang, Duration::from_secs(75))
            .map(|(status, body)| json!({ "status": status, "body": body }))
            .ok_or_else(|| "Could not verify the StackPad engine".to_owned())
    })
    .await
    .map_err(|error| error.to_string())?
}

#[tauri::command]
async fn desktop_get_connection(app: AppHandle, window: WebviewWindow) -> Result<Value, String> {
    let state = app.state::<DesktopConnection>();
    let config = state.snapshot();
    verify_connection_caller(&window, &config)?;
    let offline_error = state.offline_error.lock().ok().and_then(|g| g.clone());
    let remote_host = config.active_remote_url().map(connection::short_host);
    Ok(json!({
        "mode": config.mode,
        "remote_url": config.remote_url.unwrap_or_default(),
        "remote_host": remote_host,
        "offline_error": offline_error,
        "needs_setup": state.is_setup(),
        "autostart": connection::is_autostart_enabled(),
    }))
}

#[tauri::command]
async fn desktop_test_remote(app: AppHandle, window: WebviewWindow, url: String) -> Result<Value, String> {
    let config = app.state::<DesktopConnection>().snapshot();
    verify_connection_caller(&window, &config)?;
    tauri::async_runtime::spawn_blocking(move || {
        let health = connection::probe_remote(&url, Duration::from_secs(6))?;
        serde_json::to_value(health).map_err(|err| err.to_string())
    })
    .await
    .map_err(|err| err.to_string())?
}

#[tauri::command]
async fn desktop_tailscale_peers(app: AppHandle, window: WebviewWindow) -> Result<Value, String> {
    let config = app.state::<DesktopConnection>().snapshot();
    verify_connection_caller(&window, &config)?;
    tauri::async_runtime::spawn_blocking(|| {
        let result = connection::list_tailscale_peers();
        serde_json::to_value(result).map_err(|err| err.to_string())
    })
    .await
    .map_err(|err| err.to_string())?
}

#[tauri::command]
async fn desktop_set_connection(
    app: AppHandle,
    window: WebviewWindow,
    mode: String,
    remote_url: Option<String>,
) -> Result<Value, String> {
    let state = app.state::<DesktopConnection>();
    let current = state.snapshot();
    verify_connection_caller(&window, &current)?;
    let target_mode = match mode.as_str() {
        "local" => Mode::Local,
        "remote" => Mode::Remote,
        _ => return Err(text("알 수 없는 연결 모드입니다.", "Unknown connection mode.")),
    };
    let app_handle = app.clone();
    tauri::async_runtime::spawn_blocking(move || switch_connection_mode(&app_handle, target_mode, remote_url))
        .await
        .map_err(|err| err.to_string())?
}

#[tauri::command]
async fn desktop_open_remote_login(app: AppHandle, window: WebviewWindow, url: String) -> Result<(), String> {
    let config = app.state::<DesktopConnection>().snapshot();
    verify_connection_caller(&window, &config)?;
    let Some(remote_origin) = config.active_remote_url() else {
        return Err(text("원격 PC 모드가 아닙니다.", "Not in remote PC mode."));
    };
    let validated = connection::validate_remote_login_url(&url, remote_origin)?;
    tauri::async_runtime::spawn_blocking(move || open_in_browser_checked(&validated))
        .await
        .map_err(|err| err.to_string())?
}

#[tauri::command]
async fn desktop_open_url(app: AppHandle, window: WebviewWindow, url: String) -> Result<(), String> {
    let config = app.state::<DesktopConnection>().snapshot();
    verify_connection_caller(&window, &config)?;
    let validated = connection::validate_browser_url(&url, config.mode == Mode::Remote)?;
    tauri::async_runtime::spawn_blocking(move || open_in_browser_checked(&validated))
        .await
        .map_err(|err| err.to_string())?
}

#[tauri::command]
async fn desktop_set_remote_session(app: AppHandle, window: WebviewWindow, session: String) -> Result<(), String> {
    let state = app.state::<DesktopConnection>();
    let config = state.snapshot();
    verify_connection_caller(&window, &config)?;
    if session.len() > 256
        || !session
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
    {
        return Err("Invalid session token".into());
    }
    let changed = if let Ok(mut guard) = state.remote_session.lock() {
        if *guard != session {
            *guard = session;
            true
        } else {
            false
        }
    } else {
        false
    };
    if changed {
        state.bump();
    }
    Ok(())
}

#[tauri::command]
async fn desktop_set_autostart(app: AppHandle, window: WebviewWindow, enabled: bool) -> Result<bool, String> {
    let config = app.state::<DesktopConnection>().snapshot();
    verify_connection_caller(&window, &config)?;
    tauri::async_runtime::spawn_blocking(move || {
        connection::set_autostart(enabled)?;
        Ok(connection::is_autostart_enabled())
    })
    .await
    .map_err(|err| err.to_string())?
}

// explorer.exe mishandles query strings like `?ticket=...` and falls back to opening Documents.
// Start-Process delegates to ShellExecuteExW so URLs with query parameters open in the default browser.
fn open_in_browser_checked(url: &str) -> Result<(), String> {
    if !url.starts_with("https://") && !url.starts_with("http://") {
        return Err("Invalid browser URL".into());
    }
    let output = Command::new("powershell.exe")
        .args(["-NoProfile", "-NonInteractive", "-Command", "Start-Process -FilePath $env:SP_URL"])
        .env("SP_URL", url)
        .creation_flags(0x08000000)
        .stdin(Stdio::null())
        .output()
        .map_err(|err| format!("Could not launch browser: {err}"))?;
    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
        return Err(if stderr.is_empty() {
            text("기본 브라우저를 열지 못했습니다.", "Could not open the default browser.")
        } else {
            stderr
        });
    }
    Ok(())
}

fn open_in_browser(url: &str) {
    let url = url.to_string();
    thread::spawn(move || {
        let _ = open_in_browser_checked(&url);
    });
}

fn window_title(config: &ConnectionConfig) -> String {
    match config.active_remote_url() {
        Some(url) => format!("StackPad — {}", connection::short_host(url)),
        None => "StackPad".to_string(),
    }
}

fn build_tray_menu(
    app: &AppHandle,
    config: &ConnectionConfig,
    needs_setup: bool,
    phase: &Phase,
    external_url: Option<&str>,
) -> tauri::Result<(Menu<tauri::Wry>, MenuItem<tauri::Wry>, Option<MenuItem<tauri::Wry>>)> {
    let version = app.package_info().version.to_string();
    let update = MenuItem::with_id(app, "update", phase.label(&version), phase.clickable(), None::<&str>)?;
    let links_sep = PredefinedMenuItem::separator(app)?;
    let exits_sep = PredefinedMenuItem::separator(app)?;

    if needs_setup {
        let open_setup = MenuItem::with_id(
            app,
            "connection",
            text("시작 설정 열기", "Open startup setup"),
            true,
            None::<&str>,
        )?;
        let close = MenuItem::with_id(app, "close", text("앱 닫기", "Close app"), true, None::<&str>)?;
        let menu = Menu::with_items(app, &[&update, &links_sep, &open_setup, &exits_sep, &close])?;
        Ok((menu, update, None))
    } else if let Some(remote_url) = config.active_remote_url() {
        let host = connection::short_host(remote_url);
        let open_remote = MenuItem::with_id(
            app,
            "remote-open",
            text(&format!("원격 PC 열기 ({host})"), &format!("Open remote PC ({host})")),
            true,
            None::<&str>,
        )?;
        let connection_item = MenuItem::with_id(
            app,
            "connection",
            text("연결 설정…", "Connection settings…"),
            true,
            None::<&str>,
        )?;
        let switch_local = MenuItem::with_id(
            app,
            "switch-local",
            text("이 PC 모드로 전환", "Switch to this PC"),
            true,
            None::<&str>,
        )?;
        let close = MenuItem::with_id(app, "close", text("앱 닫기", "Close app"), true, None::<&str>)?;
        let menu = Menu::with_items(
            app,
            &[&update, &links_sep, &open_remote, &connection_item, &switch_local, &exits_sep, &close],
        )?;
        Ok((menu, update, None))
    } else {
        let local = MenuItem::with_id(
            app,
            "local",
            text(&format!("http://{ENGINE}/ 열기"), &format!("Open http://{ENGINE}/")),
            true,
            None::<&str>,
        )?;
        let tailnet_label = match external_url {
            Some(url) => text(&format!("{url}/ 열기"), &format!("Open {url}/")),
            None => text("Tailscale 주소 열기 (연결 전)", "Open Tailscale address (not connected)"),
        };
        let tailnet = MenuItem::with_id(app, "tailnet", tailnet_label, external_url.is_some(), None::<&str>)?;
        let connection_item = MenuItem::with_id(
            app,
            "connection",
            text("원격 PC에 연결…", "Connect to remote PC…"),
            true,
            None::<&str>,
        )?;
        let close = MenuItem::with_id(
            app,
            "close",
            text("앱 닫기 (엔진/서비스 유지)", "Close app (keep engine and services)"),
            true,
            None::<&str>,
        )?;
        let quit = MenuItem::with_id(
            app,
            "quit",
            text("앱/엔진 닫기 (서비스 유지)", "Close app and engine (keep services)"),
            true,
            None::<&str>,
        )?;
        let quit_all = MenuItem::with_id(app, "quit-all", text("완전 종료", "Quit completely"), true, None::<&str>)?;
        let menu = Menu::with_items(
            app,
            &[&update, &links_sep, &local, &tailnet, &connection_item, &exits_sep, &close, &quit, &quit_all],
        )?;
        Ok((menu, update, Some(tailnet)))
    }
}

fn rebuild_tray(app: &AppHandle, config: &ConnectionConfig, needs_setup: bool) {
    let Some(state) = app.try_state::<Updates>() else { return; };
    let phase = state
        .flow
        .lock()
        .map(|g| g.phase.clone())
        .unwrap_or(Phase::Idle);
    let external = state.external.lock().ok().and_then(|g| g.clone());
    if let Ok((menu, update_item, tailnet_item)) = build_tray_menu(app, config, needs_setup, &phase, external.as_deref()) {
        if let Ok(mut guard) = state.item.lock() {
            *guard = update_item;
        }
        if let Ok(mut guard) = state.tailnet.lock() {
            *guard = tailnet_item;
        }
        if let Some(tray) = app.tray_by_id("main") {
            let _ = tray.set_menu(Some(menu));
        }
    }
}

fn switch_connection_mode(app: &AppHandle, target_mode: Mode, remote_url: Option<String>) -> Result<Value, String> {
    let dir = config_dir().ok_or_else(|| text("설정 폴더를 찾지 못했습니다.", "Could not find the config folder."))?;
    let conn_state = app.state::<DesktopConnection>();
    let previous = conn_state.snapshot();
    let was_setup = conn_state.is_setup();

    let (next_config, target_url) = match target_mode {
        Mode::Remote => {
            let raw = remote_url
                .or_else(|| previous.remote_url.clone())
                .unwrap_or_default();
            let health = connection::probe_remote(&raw, Duration::from_secs(6))?;
            let config = ConnectionConfig {
                mode: Mode::Remote,
                remote_url: Some(health.url.clone()),
            };
            config.save(&dir)?;
            conn_state.stop_engine_watcher();
            if !was_setup && previous.mode == Mode::Local {
                // Stop only the local engine process while keeping any running local services alive.
                thread::spawn(|| shutdown_engine(false));
            }
            let nav = Url::parse(&format!("{}/", health.url))
                .map_err(|err| format!("Invalid remote URL: {err}"))?;
            (config, nav)
        }
        Mode::Local => {
            engine_process::Target::installed()
                .and_then(|target| target.start(false))
                .map_err(|err| err.to_string())?;
            let config = ConnectionConfig {
                mode: Mode::Local,
                remote_url: previous.remote_url.clone(),
            };
            config.save(&dir)?;
            start_engine_watcher(app.clone());
            let nav = Url::parse(&format!("http://{ENGINE}/"))
                .map_err(|err| format!("Invalid local URL: {err}"))?;
            (config, nav)
        }
    };

    if let Ok(mut guard) = conn_state.config.lock() {
        *guard = next_config.clone();
    }
    if let Ok(mut guard) = conn_state.remote_session.lock() {
        guard.clear();
    }
    if let Ok(mut guard) = conn_state.offline_error.lock() {
        *guard = None;
    }
    conn_state.needs_setup.store(false, Ordering::SeqCst);
    conn_state.bump();

    rebuild_tray(app, &next_config, false);
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.set_title(&window_title(&next_config));
        window.navigate(target_url).map_err(|err| err.to_string())?;
    }

    let remote_host = next_config.active_remote_url().map(connection::short_host);
    Ok(json!({
        "mode": next_config.mode,
        "remote_url": next_config.remote_url.as_deref().unwrap_or(""),
        "remote_host": remote_host,
    }))
}

// The Tailscale address can be connected or changed in settings at any time, so the menu item follows the engine.
fn refresh_tailnet(app: &AppHandle) {
    let conn_state = app.state::<DesktopConnection>();
    if conn_state.is_setup() || conn_state.snapshot().mode != Mode::Local {
        return;
    }
    let url = desktop_get("/api/desktop/info").and_then(|info| info["external_url"].as_str().map(str::to_string));
    let Some(state) = app.try_state::<Updates>() else { return; };
    let label = match &url {
        Some(url) => text(&format!("{url}/ 열기"), &format!("Open {url}/")),
        None => text("Tailscale 주소 열기 (연결 전)", "Open Tailscale address (not connected)"),
    };
    if let Ok(guard) = state.tailnet.lock() {
        if let Some(item) = guard.as_ref() {
            let _ = item.set_text(label);
            let _ = item.set_enabled(url.is_some());
        }
    }
    if let Ok(mut guard) = state.external.lock() {
        *guard = url;
    };
}

fn watch_usage(app: AppHandle) {
    thread::spawn(move || loop {
        let conn = app.state::<DesktopConnection>();
        let generation = conn.current_generation();
        let data = if conn.is_setup() {
            json!({ "setup_required": true, "providers": [] })
        } else {
            let config = conn.snapshot();
            match config.active_remote_url() {
                None => {
                    let fetched = desktop_get("/api/desktop/usage")
                        .unwrap_or_else(|| json!({ "error": true, "providers": [] }));
                    refresh_tailnet(&app);
                    fetched
                }
                Some(remote_url) => {
                    let host = connection::short_host(remote_url);
                    let session = conn.session();
                    match connection::fetch_remote_usage(remote_url, &session) {
                        Ok(mut value) => {
                            value["remote_host"] = json!(host);
                            value
                        }
                        Err(connection::RemoteFetchError::Unauthorized) => {
                            json!({ "auth_required": true, "remote_host": host, "providers": [] })
                        }
                        Err(connection::RemoteFetchError::Failed) => {
                            json!({ "error": true, "remote_host": host, "providers": [] })
                        }
                    }
                }
            }
        };
        if let Some(state) = app.try_state::<Updates>() {
            if let Ok(mut guard) = state.usage.lock() {
                *guard = data;
            }
        }
        refresh_popup(&app);
        for _ in 0..60 {
            thread::sleep(Duration::from_secs(1));
            if conn.current_generation() != generation {
                break;
            }
        }
    });
}

fn show_alert_toast(app: &AppHandle, alert: &Value) {
    use tauri_plugin_notification::NotificationExt;
    let pad_name = alert["pad_name"].as_str().unwrap_or("StackPad");
    let message = alert["message"].as_str().unwrap_or("");
    let kind = alert["kind"].as_str().unwrap_or("");
    let title = match kind {
        "crashed" => format!("{pad_name}: {}", text("비정상 종료", "Crashed")),
        "restarted" => format!("{pad_name}: {}", text("자동 재시작", "Restarted")),
        "gave_up" => format!("{pad_name}: {}", text("재시작 포기", "Gave up restarting")),
        "unhealthy" => format!("{pad_name}: {}", text("응답 이상", "Unhealthy")),
        "schedule_failed" => format!("{pad_name}: {}", text("예약 실행 실패", "Schedule failed")),
        "scene_failed" => format!("{pad_name}: {}", text("흐름 실행 실패", "Flow failed")),
        _ => pad_name.to_string(),
    };
    let _ = app.notification().builder().title(title).body(message).show();
}

fn start_engine_watcher(app: AppHandle) {
    let conn = app.state::<DesktopConnection>();
    conn.stop_engine_watcher();
    let stop = Arc::new(AtomicBool::new(false));
    if let Ok(mut guard) = conn.engine_stop.lock() {
        *guard = Some(stop.clone());
    }
    thread::spawn(move || {
        engine_process::watch_installed(
            || stop.load(Ordering::SeqCst),
            |event| {
                use tauri_plugin_notification::NotificationExt;
                let body = match event {
                    engine_process::Event::Restarted => text(
                        "관리 엔진이 예기치 않게 종료되어 다시 시작했습니다. 실행 중이던 서비스는 유지됩니다.",
                        "The StackPad engine ended unexpectedly and was started again. Running services were kept.",
                    ),
                    engine_process::Event::Failed => text(
                        "예기치 않게 종료된 관리 엔진을 다시 시작하지 못했습니다. 계속 다시 시도합니다.",
                        "The StackPad engine ended unexpectedly and could not be started again. StackPad keeps trying.",
                    ),
                };
                let _ = app.notification().builder().title("StackPad").body(body).show();
            },
        )
    });
}

fn watch_alerts(app: AppHandle) {
    thread::spawn(move || {
        let mut backoff = 1u64;
        loop {
            let conn = app.state::<DesktopConnection>();
            let generation = conn.current_generation();
            if conn.is_setup() {
                for _ in 0..3 {
                    thread::sleep(Duration::from_secs(1));
                    if conn.current_generation() != generation {
                        break;
                    }
                }
                backoff = 1;
                continue;
            }
            let config = conn.snapshot();
            let res: Result<(), Box<dyn std::error::Error>> = if let Some(remote_url) = config.active_remote_url() {
                let session = conn.session();
                if session.is_empty() {
                    for _ in 0..3 {
                        thread::sleep(Duration::from_secs(1));
                        if conn.current_generation() != generation {
                            break;
                        }
                    }
                    backoff = 1;
                    continue;
                }
                connection::stream_remote_alerts(
                    remote_url,
                    &session,
                    || conn.current_generation() != generation,
                    |alert| show_alert_toast(&app, alert),
                )
                .map_err(|err| err.into())
            } else {
                (|| -> Result<(), Box<dyn std::error::Error>> {
                    let token = fs::read_to_string(config_dir().ok_or("no config dir")?.join("control-token"))?;
                    let mut stream = shared::connect_verified(ENGINE, token.trim())
                        .map_err(|_| std::io::Error::other("Could not verify the StackPad engine"))?;
                    stream.set_read_timeout(Some(Duration::from_secs(30)))?;
                    let request = format!(
                        "GET /api/events?topics=alert HTTP/1.1\r\nHost: {ENGINE}\r\nX-StackPad-Control: {}\r\nAccept: text/event-stream\r\nConnection: keep-alive\r\n\r\n",
                        shared::control_proof(token.trim(), "GET", "/api/events?topics=alert", "")
                    );
                    stream.write_all(request.as_bytes())?;
                    let mut reader = std::io::BufReader::new(stream);
                    let mut status_line = String::new();
                    reader.read_line(&mut status_line)?;
                    if !status_line.starts_with("HTTP/1.1 200") {
                        return Err("HTTP error".into());
                    }
                    loop {
                        let mut header = String::new();
                        reader.read_line(&mut header)?;
                        if header == "\r\n" || header == "\n" || header.is_empty() {
                            break;
                        }
                    }
                    backoff = 1;
                    let mut current_event = String::new();
                    let mut current_data = String::new();
                    loop {
                        if conn.current_generation() != generation {
                            break;
                        }
                        let mut line = String::new();
                        if reader.read_line(&mut line)? == 0 {
                            break;
                        }
                        let line = line.trim_end_matches(['\r', '\n']);
                        if line.is_empty() {
                            if current_event == "alert" && !current_data.is_empty() {
                                if let Ok(alert) = serde_json::from_str::<Value>(&current_data) {
                                    show_alert_toast(&app, &alert);
                                }
                            }
                            current_event.clear();
                            current_data.clear();
                        } else if let Some(ev) = line.strip_prefix("event: ") {
                            current_event = ev.trim().to_string();
                        } else if let Some(dt) = line.strip_prefix("data: ") {
                            current_data = dt.to_string();
                        }
                    }
                    Ok(())
                })()
            };

            if conn.current_generation() != generation {
                backoff = 1;
                continue;
            }
            if res.is_err() {
                for _ in 0..backoff {
                    thread::sleep(Duration::from_secs(1));
                    if conn.current_generation() != generation {
                        backoff = 1;
                        break;
                    }
                }
                backoff = (backoff * 2).min(60);
            } else {
                backoff = 1;
            }
        }
    });
}

// Blocks until the box is closed, so call it away from the UI thread. True when the user chose Yes.
fn message_box(message: &str, ask: bool) -> bool {
    let buttons = if ask { "YesNo" } else { "OK" };
    let script = format!("Add-Type -AssemblyName PresentationFramework; [System.Windows.MessageBox]::Show($env:SP_MSG, 'StackPad', '{buttons}')");
    Command::new("powershell.exe")
        .args(["-NoProfile", "-NonInteractive", "-Command", &script])
        .env("SP_MSG", message)
        .creation_flags(0x08000000)
        .stdin(Stdio::null())
        .output()
        .map(|output| String::from_utf8_lossy(&output.stdout).trim() == "Yes")
        .unwrap_or(false)
}

// The label is set outside the lock because menu calls wait for the UI thread.
fn sync_update_item(app: &AppHandle) {
    let Some(state) = app.try_state::<Updates>() else { return; };
    let phase = state.flow.lock().map(|g| g.phase.clone()).unwrap_or(Phase::Idle);
    let label = phase.label(&app.package_info().version.to_string());
    let clickable = phase.clickable();
    if let Ok(item) = state.item.lock() {
        let _ = item.set_text(label);
        let _ = item.set_enabled(clickable);
    }
    refresh_popup(app);
}

fn notify_update(app: &AppHandle, version: &str) {
    use tauri_plugin_notification::NotificationExt;
    let body = text(
        &format!("새 버전: v{version}\n트레이 메뉴의 업데이트 하기를 눌러 설치해 주세요."),
        &format!("New version: v{version}\nChoose Update now in the tray menu to install it."),
    );
    let _ = app
        .notification()
        .builder()
        .title(text("StackPad 업데이트", "StackPad update"))
        .body(body)
        .show();
}

fn run_update_check(app: AppHandle) {
    tauri::async_runtime::spawn(async move {
        let result = match app.updater_builder().timeout(updates::CHECK_TIMEOUT).build() {
            Ok(updater) => updater.check().await.map_err(|error| error.to_string()),
            Err(error) => Err(error.to_string()),
        };
        // The check timeout must not cut off the much longer installer download.
        let result = result.map(|found| {
            found.map(|mut update| {
                update.timeout = None;
                (update.version.clone(), update)
            })
        });
        let Some(state) = app.try_state::<Updates>() else { return; };
        let outcome = match state.flow.lock() {
            Ok(mut flow) => flow.finish(result),
            Err(_) => return,
        };
        sync_update_item(&app);
        match outcome {
            Outcome::Found(version) => notify_update(&app, &version),
            Outcome::CheckFailed(error) => {
                let message = text(
                    &format!("업데이트를 확인하지 못했습니다. 네트워크 연결을 확인한 뒤 다시 시도해 주세요.\n\n{error}"),
                    &format!("Could not check for updates. Check your network connection and try again.\n\n{error}"),
                );
                thread::spawn(move || {
                    message_box(&message, false);
                });
            }
            Outcome::Quiet => {}
        }
    });
}

fn auto_check(app: &AppHandle, cooldown: Duration) {
    let Some(state) = app.try_state::<Updates>() else { return; };
    let start = state
        .flow
        .lock()
        .map(|mut flow| flow.begin_auto(Instant::now(), cooldown))
        .unwrap_or(false);
    if start {
        run_update_check(app.clone());
    }
}

fn check_updates(app: AppHandle) {
    thread::spawn(move || {
        thread::sleep(updates::STARTUP_DELAY);
        loop {
            auto_check(&app, Duration::ZERO);
            thread::sleep(updates::CHECK_INTERVAL);
        }
    });
}

fn manual_check(app: &AppHandle) {
    let Some(state) = app.try_state::<Updates>() else { return; };
    let start = state
        .flow
        .lock()
        .map(|mut flow| flow.begin_manual(Instant::now()))
        .unwrap_or(false);
    sync_update_item(app);
    if start {
        run_update_check(app.clone());
    }
}

fn install_update(app: &AppHandle) {
    let Some(state) = app.try_state::<Updates>() else { return; };
    let update = state.flow.lock().ok().and_then(|mut flow| flow.begin_install());
    let Some(update) = update else { return; };
    sync_update_item(app);
    let app = app.clone();
    tauri::async_runtime::spawn(async move {
        let downloaded = app.clone();
        // The installer stops the engine before replacing files; running services keep going.
        let result = update
            .download_and_install(
                |_, _| {},
                move || {
                    if let Some(state) = downloaded.try_state::<Updates>() {
                        if let Ok(mut flow) = state.flow.lock() {
                            flow.downloaded();
                        }
                    }
                    sync_update_item(&downloaded);
                },
            )
            .await;
        match result {
            Ok(()) => app.restart(),
            Err(error) => {
                if let Some(state) = app.try_state::<Updates>() {
                    if let Ok(mut flow) = state.flow.lock() {
                        flow.install_failed();
                    }
                }
                sync_update_item(&app);
                let message = text(
                    &format!("업데이트를 설치하지 못했습니다.\n\n{error}\n\nGitHub 릴리스 페이지를 열까요?"),
                    &format!("Could not install the update.\n\n{error}\n\nOpen the GitHub releases page?"),
                );
                thread::spawn(move || {
                    if message_box(&message, true) {
                        open_in_browser(RELEASES);
                    }
                });
            }
        }
    });
}

fn click_update(app: &AppHandle) {
    let Some(state) = app.try_state::<Updates>() else { return; };
    let phase = state.flow.lock().map(|g| g.phase.clone()).unwrap_or(Phase::Idle);
    match phase {
        Phase::Idle | Phase::Failed => manual_check(app),
        // A portable copy has no installer to run.
        Phase::Available(_) if portable() => open_in_browser(RELEASES),
        Phase::Available(_) => install_update(app),
        _ => {}
    }
}

// Windows adds invisible resize borders on the left, right and bottom only, inside a 1px visible border.
fn hidden_border(window: &WebviewWindow) -> tauri::Result<u32> {
    let (outer, inner) = (window.outer_size()?, window.inner_size()?);
    Ok(((outer.width - inner.width) / 2).saturating_sub(1))
}

// Keep both dimensions within the monitor work area and configured default size.
fn fit(window: &WebviewWindow, monitor: &Monitor, width: Option<u32>, height: Option<u32>) -> tauri::Result<()> {
    let scale = monitor.scale_factor();
    let default_width = (WINDOW_WIDTH * scale).round() as u32;
    let default_height = (WINDOW_HEIGHT * scale).round() as u32;
    let (outer, inner) = (window.outer_size()?, window.inner_size()?);
    let (frame_w, frame_h) = (outer.width - inner.width, outer.height - inner.height);
    let hidden = (frame_w / 2).saturating_sub(1);
    let max_w = monitor.work_area().size.width.saturating_sub(frame_w - 2 * hidden).max(1);
    let max_h = (monitor.work_area().size.height + hidden).saturating_sub(frame_h).max(1);
    let min_w = ((MIN_WIDTH * scale).round() as u32).min(max_w);
    let min_h = ((MIN_HEIGHT * scale).round() as u32).min(max_h);
    window.set_min_size(Some(PhysicalSize::new(min_w, min_h)))?;
    window.set_max_size(Some(PhysicalSize::new(max_w, max_h)))?;
    let width = width.unwrap_or(default_width);
    let height = height.unwrap_or(default_height);
    window.set_size(PhysicalSize::new(width.clamp(min_w, max_w), height.clamp(min_h, max_h)))
}

// The monitor whose work area holds the title bar, so the window can still be dragged back.
fn monitor_at(window: &WebviewWindow, position: PhysicalPosition<i32>, width: u32) -> tauri::Result<Option<Monitor>> {
    let (x, y) = (position.x + width as i32 / 2, position.y + 10);
    Ok(window.available_monitors()?.into_iter().find(|monitor| {
        let work = monitor.work_area();
        x >= work.position.x
            && x < work.position.x + work.size.width as i32
            && y >= work.position.y
            && y < work.position.y + work.size.height as i32
    }))
}

// Dock to the bottom-right of the main screen, keeping the user's height on later docks.
fn dock(window: &WebviewWindow, keep_height: bool) -> tauri::Result<()> {
    let Some(monitor) = window.primary_monitor()?.or(window.current_monitor()?) else { return Ok(()); };
    let size = if keep_height { Some(window.inner_size()?) } else { None };
    fit(window, &monitor, size.map(|s| s.width), size.map(|s| s.height))?;
    let (outer, hidden, work) = (window.outer_size()?, hidden_border(window)?, monitor.work_area());
    let margin = (SCREEN_MARGIN * monitor.scale_factor()).round() as i32;
    window.set_position(PhysicalPosition::new(
        work.position.x + work.size.width as i32 - outer.width as i32 + hidden as i32 - margin,
        (work.position.y + work.size.height as i32 - outer.height as i32 + hidden as i32 - margin).max(work.position.y),
    ))
}

fn state_path() -> Option<PathBuf> {
    config_dir().map(|dir| dir.join("window.json"))
}

// Put the window back where the user left it; false when no saved place is on a connected screen.
fn restore(window: &WebviewWindow) -> tauri::Result<bool> {
    let Some(state) = state_path()
        .and_then(|path| fs::read_to_string(path).ok())
        .and_then(|text| serde_json::from_str::<Value>(&text).ok())
    else {
        return Ok(false);
    };
    let (Some(x), Some(y), Some(height)) = (state["x"].as_i64(), state["y"].as_i64(), state["height"].as_u64()) else {
        return Ok(false);
    };
    let width = state["width"].as_u64().and_then(|width| u32::try_from(width).ok());
    let position = PhysicalPosition::new(x as i32, y as i32);
    let Some(monitor) = monitor_at(window, position, width.unwrap_or(window.outer_size()?.width))? else {
        return Ok(false);
    };
    window.set_position(position)?;
    fit(window, &monitor, width, u32::try_from(height).ok())?;
    let (work, outer, hidden) = (monitor.work_area(), window.outer_size()?, hidden_border(window)? as i32);
    let min_x = work.position.x - hidden;
    let min_y = work.position.y;
    let max_x = (work.position.x + work.size.width as i32 - outer.width as i32 + hidden).max(min_x);
    let max_y = (work.position.y + work.size.height as i32 - outer.height as i32 + hidden).max(min_y);
    window.set_position(PhysicalPosition::new(position.x.clamp(min_x, max_x), position.y.clamp(min_y, max_y)))?;
    Ok(true)
}

fn save(window: &WebviewWindow) {
    if window.is_minimized().unwrap_or(true) || !window.is_visible().unwrap_or(false) {
        return;
    }
    let (Ok(position), Ok(size), Some(path)) = (window.outer_position(), window.inner_size(), state_path()) else {
        return;
    };
    let Some(parent) = path.parent() else { return; };
    if fs::create_dir_all(parent).is_err() {
        return;
    }
    let temporary = path.with_extension(format!("{}.tmp", std::process::id()));
    if fs::write(
        &temporary,
        json!({ "x": position.x, "y": position.y, "width": size.width, "height": size.height }).to_string(),
    )
    .is_err()
    {
        return;
    }
    // The rename replaces the old file in one step, so a crash here never loses the saved position.
    if fs::rename(&temporary, path).is_err() {
        let _ = fs::remove_file(temporary);
    }
}

// Moves and resizes arrive in bursts while dragging, so write once they settle.
fn schedule_save(window: &WebviewWindow, pending: &Arc<AtomicU64>) {
    let ticket = pending.fetch_add(1, Ordering::SeqCst) + 1;
    let (window, pending) = (window.clone(), pending.clone());
    thread::spawn(move || {
        thread::sleep(Duration::from_millis(400));
        if pending.load(Ordering::SeqCst) == ticket {
            save(&window);
        }
    });
}

fn show(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        // Keep the user's place, and dock again only when that screen is gone.
        let on_screen = window
            .outer_position()
            .ok()
            .and_then(|position| monitor_at(&window, position, window.outer_size().ok()?.width).ok().flatten())
            .is_some();
        if !on_screen {
            let _ = dock(&window, true);
        }
        let _ = window.show();
        let _ = window.set_focus();
    }
}

fn open_connection_ui(app: &AppHandle) {
    show(app);
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.eval("window.dispatchEvent(new CustomEvent('stackpad-open-connection'));");
    }
}

fn main() {
    // Commands such as `StackPad.exe pad list` print their answer and exit before any window or tray starts.
    let args: Vec<String> = std::env::args().collect();
    if cli::requested(&args) {
        std::process::exit(cli::run(&args[1..]));
    }
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _, _| show(app)))
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .invoke_handler(tauri::generate_handler![
            desktop_request,
            desktop_get_connection,
            desktop_set_connection,
            desktop_test_remote,
            desktop_tailscale_peers,
            desktop_open_remote_login,
            desktop_open_url,
            desktop_set_remote_session,
            desktop_set_autostart,
        ])
        .setup(|app| {
            let (conn_config, needs_setup) = config_dir()
                .map(|dir| ConnectionConfig::load_with_setup(&dir))
                .unwrap_or((ConnectionConfig::default(), false));

            let (initial_url, offline_error) = if needs_setup {
                (WebviewUrl::App("index.html?desktop_setup=1".into()), None)
            } else {
                match conn_config.active_remote_url() {
                    None => {
                        if let Err(error) = engine_process::Target::installed().and_then(|target| target.start(false)) {
                            // Without the engine there is nothing to show, so explain and exit.
                            message_box(&error.to_string(), false);
                            return Err(error);
                        }
                        (WebviewUrl::External(format!("http://{ENGINE}").parse()?), None)
                    }
                    Some(remote_url) => match connection::probe_remote(remote_url, Duration::from_secs(4)) {
                        Ok(health) => (WebviewUrl::External(format!("{}/", health.url).parse()?), None),
                        Err(reason) => (WebviewUrl::App("index.html?desktop_offline=1".into()), Some(reason)),
                    },
                }
            };

            app.manage(DesktopConnection::new(conn_config.clone(), offline_error, needs_setup));
            if !needs_setup && conn_config.mode == Mode::Local {
                start_engine_watcher(app.handle().clone());
            }

            let hidden = std::env::args().any(|arg| arg == "--hidden");
            let builder = WebviewWindowBuilder::new(app, "main", initial_url)
                // Let WebView2 deliver HTML drag/drop to pad and padset controls on Windows.
                .disable_drag_drop_handler()
                .title(window_title(&conn_config))
                .inner_size(WINDOW_WIDTH, WINDOW_HEIGHT)
                .resizable(true)
                .maximizable(false)
                .visible(false)
                .skip_taskbar(true);

            let window = builder.build()?;
            if !restore(&window)? {
                dock(&window, false)?;
            }
            if !hidden {
                window.show()?;
            }
            let (handle, pending) = (window.clone(), Arc::new(AtomicU64::new(0)));
            window.on_window_event(move |event| match event {
                tauri::WindowEvent::CloseRequested { api, .. } => {
                    api.prevent_close();
                    save(&handle);
                    let _ = handle.hide();
                }
                tauri::WindowEvent::Moved(_) | tauri::WindowEvent::Resized(_) => schedule_save(&handle, &pending),
                // Update both size limits when crossing to a screen with another scale.
                tauri::WindowEvent::ScaleFactorChanged { .. } => {
                    let (window, pending) = (handle.clone(), pending.clone());
                    thread::spawn(move || {
                        thread::sleep(Duration::from_millis(100));
                        if let (Ok(Some(monitor)), Ok(size)) = (window.current_monitor(), window.inner_size()) {
                            let _ = fit(&window, &monitor, Some(size.width), Some(size.height));
                        }
                        schedule_save(&window, &pending);
                    });
                }
                _ => {}
            });

            // Debug builds carry no signed installer to update from.
            let phase = if cfg!(debug_assertions) { Phase::Unsupported } else { Phase::Idle };
            let (menu, update, tailnet) = build_tray_menu(app.handle(), &conn_config, needs_setup, &phase, None)?;
            app.manage(Updates {
                item: Mutex::new(update),
                tailnet: Mutex::new(tailnet),
                external: Mutex::new(None),
                flow: Mutex::new(Flow::new(phase)),
                usage: Mutex::new(Value::Null),
            });
            tray_usage::init(app.handle())?;
            let Some(icon) = app.default_window_icon().cloned() else {
                return Err("Missing default window icon".into());
            };
            TrayIconBuilder::with_id("main")
                .icon(icon)
                .menu(&menu)
                .show_menu_on_left_click(false)
                .on_menu_event(|app, event| match event.id.as_ref() {
                    "update" => click_update(app),
                    "local" => open_in_browser(&format!("http://{ENGINE}/")),
                    "tailnet" => {
                        if let Some(url) = app
                            .try_state::<Updates>()
                            .and_then(|s| s.external.lock().ok().and_then(|g| g.clone()))
                        {
                            open_in_browser(&format!("{url}/"));
                        }
                    }
                    "remote-open" => {
                        let config = app.state::<DesktopConnection>().snapshot();
                        if let Some(url) = config.active_remote_url() {
                            open_in_browser(&format!("{url}/"));
                        }
                    }
                    "connection" => open_connection_ui(app),
                    "switch-local" => {
                        let app = app.clone();
                        thread::spawn(move || {
                            if let Err(err) = switch_connection_mode(&app, Mode::Local, None) {
                                message_box(&err, false);
                            } else {
                                show(&app);
                            }
                        });
                    }
                    "close" => {
                        if let Some(window) = app.get_webview_window("main") {
                            save(&window);
                        }
                        app.exit(0);
                    }
                    "quit" | "quit-all" => {
                        let stop_services = event.id.as_ref() == "quit-all";
                        if let Some(window) = app.get_webview_window("main") {
                            save(&window);
                            let _ = window.hide();
                        }
                        let app = app.clone();
                        thread::spawn(move || {
                            shutdown_engine(stop_services);
                            app.exit(0);
                        });
                    }
                    _ => {}
                })
                .on_tray_icon_event(|tray, event| match event {
                    TrayIconEvent::Enter { rect, .. } | TrayIconEvent::Move { rect, .. } => {
                        tray_usage::hover(tray.app_handle(), rect);
                    }
                    TrayIconEvent::DoubleClick { button: MouseButton::Left, .. } => {
                        tray_usage::dismiss(tray.app_handle());
                        show(tray.app_handle());
                    }
                    TrayIconEvent::Click { button, .. } => {
                        // The open menu may not repaint, so a result found now shows the next time it opens.
                        if button == MouseButton::Right {
                            auto_check(tray.app_handle(), updates::MENU_COOLDOWN);
                        }
                        let app = tray.app_handle().clone();
                        thread::spawn(move || refresh_tailnet(&app));
                        tray_usage::dismiss(tray.app_handle());
                    }
                    _ => {}
                })
                .build(app)?;
            check_updates(app.handle().clone());
            watch_usage(app.handle().clone());
            watch_alerts(app.handle().clone());
            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("StackPad failed to start");
}
