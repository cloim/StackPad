fn main() {
    let attributes = tauri_build::Attributes::new()
        .app_manifest(tauri_build::AppManifest::new().commands(&[
            "desktop_request",
            "desktop_get_connection",
            "desktop_set_connection",
            "desktop_test_remote",
            "desktop_tailscale_peers",
            "desktop_open_remote_login",
            "desktop_open_url",
            "desktop_set_remote_session",
            "desktop_set_autostart",
        ]));
    if let Err(error) = tauri_build::try_build(attributes) {
        eprintln!("{error}");
        std::process::exit(1);
    }
}
