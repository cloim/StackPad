//! Desktop client connection mode (local PC engine vs remote Tailscale PC).
use std::{
    fs,
    io::{BufRead, BufReader},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::mpsc,
    thread,
    time::Duration,
};
use std::os::windows::process::CommandExt;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use url::Url;
use crate::shared::text;

const CREATE_NO_WINDOW: u32 = 0x0800_0000;
const CONFIG_FILE: &str = "desktop-connection.json";
/// HTTPS ports the engine picks for its external address; keep in step with `PREFERRED_PORTS` in backend/tailscale.py.
const STACKPAD_PORTS: [u16; 5] = [443, 48731, 48732, 48733, 48734];
const PEER_PROBE_TIMEOUT: Duration = Duration::from_secs(6);

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "lowercase")]
pub enum Mode {
    #[default]
    Local,
    Remote,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
pub struct ConnectionConfig {
    #[serde(default)]
    pub mode: Mode,
    #[serde(default)]
    pub remote_url: Option<String>,
}

impl ConnectionConfig {
    /// Returns `(config, needs_first_run_choice)`.
    /// Existing installations with `config.json` or `storage-location.json` stay in local mode automatically;
    /// brand-new installations prompt the user to choose local PC vs remote Tailscale PC before starting the local engine.
    pub fn load_with_setup(dir: &Path) -> (Self, bool) {
        let path = dir.join(CONFIG_FILE);
        if !path.is_file() {
            let has_existing_local = dir.join("config.json").is_file() || dir.join("storage-location.json").is_file();
            return (Self::default(), !has_existing_local);
        }
        (Self::load(dir), false)
    }

    pub fn load(dir: &Path) -> Self {
        let path = dir.join(CONFIG_FILE);
        let Ok(raw) = fs::read_to_string(path) else {
            return Self::default();
        };
        let Ok(mut parsed) = serde_json::from_str::<Self>(&raw) else {
            return Self::default();
        };
        parsed.remote_url = parsed
            .remote_url
            .as_deref()
            .and_then(|value| normalize_remote_url(value).ok());
        if parsed.mode == Mode::Remote && parsed.remote_url.is_none() {
            parsed.mode = Mode::Local;
        }
        parsed
    }

    pub fn save(&self, dir: &Path) -> Result<(), String> {
        fs::create_dir_all(dir).map_err(|err| format!("Could not create config folder: {err}"))?;
        let path = dir.join(CONFIG_FILE);
        let tmp = path.with_extension(format!("{}.tmp", std::process::id()));
        let content = serde_json::to_string_pretty(self)
            .map_err(|err| format!("Could not serialize connection config: {err}"))?;
        fs::write(&tmp, content).map_err(|err| format!("Could not save connection config: {err}"))?;
        if let Err(err) = fs::rename(&tmp, &path) {
            let _ = fs::remove_file(&tmp);
            return Err(format!("Could not replace connection config: {err}"));
        }
        Ok(())
    }

    pub fn active_remote_url(&self) -> Option<&str> {
        if self.mode == Mode::Remote {
            self.remote_url.as_deref()
        } else {
            None
        }
    }
}

fn valid_ts_net_host(host: &str) -> bool {
    let lower = host.to_ascii_lowercase();
    if !lower.ends_with(".ts.net") {
        return false;
    }
    let labels: Vec<&str> = lower.split('.').collect();
    // Expect at least <device>.<tailnet>.ts.net
    if labels.len() < 4 {
        return false;
    }
    labels.iter().all(|label| {
        !label.is_empty()
            && label.len() <= 63
            && !label.starts_with('-')
            && !label.ends_with('-')
            && label.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
    })
}

/// Validates and normalizes a Tailscale HTTPS StackPad address to a clean origin (`https://host` or `https://host:port`).
pub fn normalize_remote_url(raw: &str) -> Result<String, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err(text(
            "원격 PC의 Tailscale 주소를 입력해 주세요.",
            "Enter the remote PC's Tailscale address.",
        ));
    }
    if trimmed.len() > 256 || trimmed.chars().any(char::is_whitespace) {
        return Err(text(
            "올바른 Tailscale HTTPS 주소를 입력해 주세요. (예: https://pc.tailnet.ts.net:48731)",
            "Enter a valid Tailscale HTTPS address (for example https://pc.tailnet.ts.net:48731).",
        ));
    }
    let candidate = if trimmed.contains("://") {
        trimmed.to_string()
    } else {
        format!("https://{trimmed}")
    };
    let parsed = Url::parse(&candidate).map_err(|_| {
        text(
            "올바른 Tailscale HTTPS 주소를 입력해 주세요. (예: https://pc.tailnet.ts.net:48731)",
            "Enter a valid Tailscale HTTPS address (for example https://pc.tailnet.ts.net:48731).",
        )
    })?;
    if parsed.scheme() != "https" {
        return Err(text(
            "원격 연결은 Tailscale HTTPS 주소(https://)만 지원합니다.",
            "Remote connections require a Tailscale HTTPS address (https://).",
        ));
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err(text(
            "주소에 사용자 정보를 포함할 수 없습니다.",
            "The address cannot contain credentials.",
        ));
    }
    if (parsed.path() != "" && parsed.path() != "/") || parsed.query().is_some() || parsed.fragment().is_some() {
        return Err(text(
            "경로 없이 서버 주소만 입력해 주세요. (예: https://pc.tailnet.ts.net:48731)",
            "Enter only the server origin without a path (for example https://pc.tailnet.ts.net:48731).",
        ));
    }
    let Some(host) = parsed.host_str() else {
        return Err(text(
            "호스트 이름을 확인해 주세요.",
            "Check the host name.",
        ));
    };
    let host_lower = host.to_ascii_lowercase();
    if !valid_ts_net_host(&host_lower) {
        return Err(text(
            "Tailscale 도메인(*.ts.net) 주소만 연결할 수 있습니다.",
            "Only Tailscale (*.ts.net) addresses are allowed.",
        ));
    }
    match parsed.port() {
        Some(443) | None => Ok(format!("https://{host_lower}")),
        Some(port) => Ok(format!("https://{host_lower}:{port}")),
    }
}

/// Short display name for a Tailscale URL (first DNS label, e.g. `hl-desktop`).
pub fn short_host(url: &str) -> String {
    Url::parse(url)
        .ok()
        .and_then(|u| u.host_str().map(|h| h.split('.').next().unwrap_or(h).to_string()))
        .unwrap_or_else(|| url.to_string())
}

/// Validates that a browser login URL targets the configured remote origin's `/api/auth/google/start?ticket=...`.
pub fn validate_remote_login_url(raw_url: &str, configured_origin: &str) -> Result<String, String> {
    let target = Url::parse(raw_url.trim()).map_err(|_| "Invalid login URL".to_string())?;
    let expected = Url::parse(configured_origin).map_err(|_| "Invalid remote origin".to_string())?;
    if target.scheme() != "https"
        || target.scheme() != expected.scheme()
        || target.host_str() != expected.host_str()
        || target.port_or_known_default() != expected.port_or_known_default()
    {
        return Err("Login URL origin mismatch".to_string());
    }
    if target.path() != "/api/auth/google/start" || target.fragment().is_some() {
        return Err("Invalid login path".to_string());
    }
    let mut ticket_val = None;
    for (k, v) in target.query_pairs() {
        if k == "ticket" && ticket_val.is_none() {
            ticket_val = Some(v.into_owned());
        } else {
            return Err("Unexpected login query parameter".to_string());
        }
    }
    let Some(ticket) = ticket_val else {
        return Err("Missing login ticket".to_string());
    };
    if ticket.is_empty()
        || ticket.len() > 128
        || !ticket.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
    {
        return Err("Invalid login ticket".to_string());
    }
    Ok(target.to_string())
}

/// Validates a pad or external URL to open in the client PC's default browser.
pub fn validate_browser_url(raw_url: &str, remote_mode: bool) -> Result<String, String> {
    let trimmed = raw_url.trim();
    if trimmed.is_empty() || trimmed.len() > 2048 || trimmed.chars().any(char::is_control) {
        return Err(text("열 수 있는 올바른 주소가 아닙니다.", "That is not a valid URL to open."));
    }
    let parsed = Url::parse(trimmed)
        .map_err(|_| text("열 수 있는 올바른 주소가 아닙니다.", "That is not a valid URL to open."))?;
    if !matches!(parsed.scheme(), "http" | "https") {
        return Err(text("http 또는 https 주소만 열 수 있습니다.", "Only http or https URLs can be opened."));
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err(text("주소에 사용자 정보를 포함할 수 없습니다.", "The address cannot contain credentials."));
    }
    let Some(host) = parsed.host_str() else {
        return Err(text("호스트 이름을 확인해 주세요.", "Check the host name."));
    };
    if remote_mode {
        let lower = host.to_ascii_lowercase();
        if lower == "localhost" || lower == "127.0.0.1" || lower == "[::1]" || lower == "::1" {
            return Err(text(
                "원격 PC 모드에서는 Tailscale 또는 도메인 주소만 열 수 있습니다.",
                "In remote PC mode, only Tailscale or domain URLs can be opened.",
            ));
        }
    }
    Ok(parsed.to_string())
}

fn ensure_crypto_provider() {
    let _ = rustls::crypto::ring::default_provider().install_default();
}

fn http_client(timeout: Duration) -> Result<reqwest::blocking::Client, String> {
    ensure_crypto_provider();
    reqwest::blocking::Client::builder()
        .timeout(timeout)
        .connect_timeout(Duration::from_secs(5))
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .map_err(|err| format!("HTTP client error: {err}"))
}

#[derive(Debug, Clone, Serialize)]
pub struct RemoteHealth {
    pub url: String,
    pub version: String,
    pub host: String,
}

pub fn probe_remote(raw_url: &str, timeout: Duration) -> Result<RemoteHealth, String> {
    let url = normalize_remote_url(raw_url)?;
    let client = http_client(timeout)?;
    let endpoint = format!("{url}/api/health");
    let response = client.get(&endpoint).send().map_err(|err| {
        if err.is_timeout() {
            text(
                "원격 PC가 응답하지 않습니다. 원격 PC의 StackPad와 양쪽 Tailscale 연결 상태를 확인해 주세요.",
                "The remote PC did not respond in time. Check that StackPad is running there and Tailscale is connected on both PCs.",
            )
        } else if err.is_connect() {
            text(
                "원격 PC에 연결하지 못했습니다. Tailscale 연결 상태와 주소를 확인해 주세요.",
                "Could not connect to the remote PC. Check Tailscale and the server address.",
            )
        } else {
            text(
                &format!("원격 PC 연결 확인에 실패했습니다: {err}"),
                &format!("Failed to reach the remote PC: {err}"),
            )
        }
    })?;
    if !response.status().is_success() {
        return Err(text(
            &format!("원격 PC에서 예상하지 못한 응답(HTTP {})이 돌아왔습니다.", response.status().as_u16()),
            &format!("Unexpected response from the remote PC (HTTP {}).", response.status().as_u16()),
        ));
    }
    let body: Value = response.json().map_err(|_| {
        text(
            "StackPad 서버 응답이 아닙니다. 주소와 포트를 확인해 주세요.",
            "That address did not return a StackPad response. Check the address and port.",
        )
    })?;
    if body["app"].as_str() != Some("stackpad") {
        return Err(text(
            "해당 주소에서 StackPad 서버를 찾지 못했습니다.",
            "No StackPad server was found at that address.",
        ));
    }
    let version = body["version"].as_str().unwrap_or("").to_string();
    let host = short_host(&url);
    Ok(RemoteHealth { url, version, host })
}

#[derive(Debug, Clone, Serialize)]
pub struct TailscalePeer {
    pub name: String,
    pub dns_name: String,
    pub os: String,
    pub online: bool,
    /// Address where StackPad answered.
    pub url: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct TailscalePeersResult {
    pub installed: bool,
    pub running: bool,
    pub self_dns: Option<String>,
    pub peers: Vec<TailscalePeer>,
}

fn find_tailscale_exe() -> Option<PathBuf> {
    if let Ok(path_var) = std::env::var("PATH") {
        for dir in std::env::split_paths(&path_var) {
            let candidate = dir.join("tailscale.exe");
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    if let Ok(pf) = std::env::var("ProgramFiles") {
        let candidate = PathBuf::from(pf).join("Tailscale").join("tailscale.exe");
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    None
}

/// Online Windows peers, the only devices that can run a StackPad engine. `url` stays empty until StackPad answers.
fn candidate_peers(status: &Value) -> Vec<TailscalePeer> {
    let mut peers = Vec::new();
    let Some(map) = status["Peer"].as_object() else {
        return peers;
    };
    for peer in map.values() {
        let os = peer["OS"].as_str().unwrap_or("");
        let online = peer["Online"].as_bool().unwrap_or(false);
        let dns = peer["DNSName"]
            .as_str()
            .unwrap_or("")
            .trim_end_matches('.')
            .to_ascii_lowercase();
        if !online || !os.eq_ignore_ascii_case("windows") || !valid_ts_net_host(&dns) {
            continue;
        }
        let name = peer["HostName"]
            .as_str()
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| dns.split('.').next().unwrap_or(&dns))
            .to_string();
        peers.push(TailscalePeer {
            name,
            dns_name: dns,
            os: os.to_string(),
            online,
            url: String::new(),
        });
    }
    peers.sort_by_key(|peer| peer.name.to_lowercase());
    peers
}

/// Keeps the peers where StackPad itself answers; an open port alone may belong to another service.
fn stackpad_peers(candidates: Vec<TailscalePeer>) -> Vec<TailscalePeer> {
    let scans: Vec<_> = candidates
        .into_iter()
        .map(|peer| {
            let (sender, receiver) = mpsc::channel();
            for port in STACKPAD_PORTS {
                let sender = sender.clone(); // Each probe thread owns its sender.
                let address = format!("https://{}:{port}", peer.dns_name);
                thread::spawn(move || {
                    if let Ok(health) = probe_remote(&address, PEER_PROBE_TIMEOUT) {
                        // The receiver is gone once another port has answered.
                        let _ = sender.send(health.url);
                    }
                });
            }
            (peer, receiver)
        })
        .collect();
    // The first answer settles a peer, so ports dropped by a firewall do not hold it until the timeout.
    scans
        .into_iter()
        .filter_map(|(peer, receiver)| receiver.recv().ok().map(|url| TailscalePeer { url, ..peer }))
        .collect()
}

pub fn list_tailscale_peers() -> TailscalePeersResult {
    let Some(exe) = find_tailscale_exe() else {
        return TailscalePeersResult {
            installed: false,
            running: false,
            self_dns: None,
            peers: Vec::new(),
        };
    };
    let Ok(output) = Command::new(exe)
        .args(["status", "--json"])
        .creation_flags(CREATE_NO_WINDOW)
        .stdin(Stdio::null())
        .output()
    else {
        return TailscalePeersResult {
            installed: true,
            running: false,
            self_dns: None,
            peers: Vec::new(),
        };
    };
    if !output.status.success() {
        return TailscalePeersResult {
            installed: true,
            running: false,
            self_dns: None,
            peers: Vec::new(),
        };
    }
    let Ok(data) = serde_json::from_slice::<Value>(&output.stdout) else {
        return TailscalePeersResult {
            installed: true,
            running: false,
            self_dns: None,
            peers: Vec::new(),
        };
    };
    let running = data["BackendState"].as_str() == Some("Running");
    let self_dns = data["Self"]["DNSName"]
        .as_str()
        .map(|s| s.trim_end_matches('.').to_string())
        .filter(|s| !s.is_empty());
    let peers = if running { stackpad_peers(candidate_peers(&data)) } else { Vec::new() };
    TailscalePeersResult {
        installed: true,
        running,
        self_dns,
        peers,
    }
}

pub enum RemoteFetchError {
    Unauthorized,
    Failed,
}

pub fn fetch_remote_usage(base_url: &str, session: &str) -> Result<Value, RemoteFetchError> {
    if session.is_empty() {
        return Err(RemoteFetchError::Unauthorized);
    }
    let client = http_client(Duration::from_secs(15)).map_err(|_| RemoteFetchError::Failed)?;
    let response = client
        .get(format!("{base_url}/api/usage"))
        .header("X-StackPad-Session", session)
        .send()
        .map_err(|_| RemoteFetchError::Failed)?;
    if response.status().as_u16() == 401 {
        return Err(RemoteFetchError::Unauthorized);
    }
    if !response.status().is_success() {
        return Err(RemoteFetchError::Failed);
    }
    response.json::<Value>().map_err(|_| RemoteFetchError::Failed)
}

pub fn stream_remote_alerts(
    base_url: &str,
    session: &str,
    should_stop: impl Fn() -> bool,
    on_alert: impl Fn(&Value),
) -> Result<(), String> {
    if session.is_empty() {
        return Err("No remote session".into());
    }
    ensure_crypto_provider();
    let client = reqwest::blocking::Client::builder()
        .connect_timeout(Duration::from_secs(10))
        .timeout(None)
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .map_err(|err| err.to_string())?;
    let response = client
        .get(format!("{base_url}/api/events?topics=alert"))
        .header("X-StackPad-Session", session)
        .header("Accept", "text/event-stream")
        .send()
        .map_err(|err| err.to_string())?;
    if !response.status().is_success() {
        return Err(format!("HTTP {}", response.status().as_u16()));
    }
    let mut reader = BufReader::new(response);
    let mut current_event = String::new();
    let mut current_data = String::new();
    let mut line = String::new();
    while !should_stop() {
        line.clear();
        let bytes = reader.read_line(&mut line).map_err(|err| err.to_string())?;
        if bytes == 0 {
            break;
        }
        let trimmed = line.trim_end_matches(['\r', '\n']);
        if trimmed.is_empty() {
            if current_event == "alert" && !current_data.is_empty() {
                if let Ok(alert) = serde_json::from_str::<Value>(&current_data) {
                    on_alert(&alert);
                }
            }
            current_event.clear();
            current_data.clear();
        } else if let Some(ev) = trimmed.strip_prefix("event:") {
            current_event = ev.trim().to_string();
        } else if let Some(dt) = trimmed.strip_prefix("data:") {
            let piece = dt.trim();
            if !current_data.is_empty() {
                current_data.push('\n');
            }
            current_data.push_str(piece);
        }
    }
    Ok(())
}

pub fn autostart_path() -> Option<PathBuf> {
    std::env::var_os("APPDATA").map(|dir| {
        PathBuf::from(dir)
            .join("Microsoft")
            .join("Windows")
            .join("Start Menu")
            .join("Programs")
            .join("Startup")
            .join("StackPad.lnk")
    })
}

pub fn is_autostart_enabled() -> bool {
    autostart_path().is_some_and(|path| path.is_file())
}

pub fn set_autostart(enabled: bool) -> Result<(), String> {
    let Some(link) = autostart_path() else {
        return Err(text("시작 프로그램 폴더를 찾지 못했습니다.", "Could not find the Startup folder."));
    };
    if !enabled {
        if link.exists() {
            fs::remove_file(&link).map_err(|err| format!("Failed to remove startup shortcut: {err}"))?;
        }
        return Ok(());
    }
    let exe = std::env::current_exe().map_err(|err| format!("Could not resolve executable: {err}"))?;
    let workdir = exe.parent().map(|p| p.display().to_string()).unwrap_or_default();
    let script = "$ErrorActionPreference='Stop'; \
        $shell=New-Object -ComObject WScript.Shell; \
        $link=$shell.CreateShortcut($env:SP_LINK); \
        $link.TargetPath=$env:SP_TARGET; \
        $link.Arguments='--hidden'; \
        $link.WorkingDirectory=$env:SP_CWD; \
        $link.Description='StackPad'; \
        $link.Save()";
    let output = Command::new("powershell.exe")
        .args(["-NoProfile", "-NonInteractive", "-Command", script])
        .env("SP_LINK", link.display().to_string())
        .env("SP_TARGET", exe.display().to_string())
        .env("SP_CWD", workdir)
        .creation_flags(CREATE_NO_WINDOW)
        .stdin(Stdio::null())
        .output()
        .map_err(|err| format!("PowerShell error: {err}"))?;
    if !output.status.success() {
        return Err(String::from_utf8_lossy(&output.stderr).trim().to_string());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalizes_valid_tailscale_urls() {
        assert_eq!(
            normalize_remote_url("https://hl-desktop.tailafc36b.ts.net:48731/").unwrap(),
            "https://hl-desktop.tailafc36b.ts.net:48731"
        );
        assert_eq!(
            normalize_remote_url("HL-Desktop.TailAFC36B.ts.net:443").unwrap(),
            "https://hl-desktop.tailafc36b.ts.net"
        );
        assert_eq!(
            normalize_remote_url("my-pc.tail1234.ts.net").unwrap(),
            "https://my-pc.tail1234.ts.net"
        );
    }

    #[test]
    fn probes_only_online_windows_peers() {
        let status = serde_json::json!({ "Peer": {
            "a": { "HostName": "Office", "DNSName": "office.tail1234.ts.net.", "OS": "windows", "Online": true },
            "b": { "HostName": "", "DNSName": "Home.tail1234.ts.net.", "OS": "windows", "Online": true },
            "c": { "HostName": "off", "DNSName": "off.tail1234.ts.net.", "OS": "windows", "Online": false },
            "d": { "HostName": "phone", "DNSName": "phone.tail1234.ts.net.", "OS": "android", "Online": true },
            "e": { "HostName": "nodns", "DNSName": "", "OS": "windows", "Online": true },
        }});
        let found: Vec<_> = candidate_peers(&status).into_iter().map(|peer| (peer.name, peer.dns_name)).collect();
        assert_eq!(
            found,
            [
                ("home".to_string(), "home.tail1234.ts.net".to_string()),
                ("Office".to_string(), "office.tail1234.ts.net".to_string()),
            ]
        );
        assert!(candidate_peers(&Value::Null).is_empty());
    }

    #[test]
    fn rejects_non_tailscale_or_unsafe_urls() {
        for bad in [
            "",
            "http://hl-desktop.tailafc36b.ts.net:48731",
            "https://example.com:48731",
            "https://ts.net",
            "https://foo.ts.net",
            "https://user:pass@hl-desktop.tailafc36b.ts.net:48731",
            "https://hl-desktop.tailafc36b.ts.net:48731/api",
            "https://hl-desktop.tailafc36b.ts.net:48731?x=1",
            "javascript:alert(1)",
            "https://127.0.0.1:48731",
        ] {
            assert!(normalize_remote_url(bad).is_err(), "expected error for {bad}");
        }
    }

    #[test]
    fn validates_remote_login_url_strictly() {
        let origin = "https://hl-desktop.tailafc36b.ts.net:48731";
        assert!(validate_remote_login_url(
            "https://hl-desktop.tailafc36b.ts.net:48731/api/auth/google/start?ticket=abc_123-XYZ",
            origin
        )
        .is_ok());
        for bad in [
            "https://other.tailafc36b.ts.net:48731/api/auth/google/start?ticket=abc",
            "https://hl-desktop.tailafc36b.ts.net/api/auth/google/start?ticket=abc",
            "https://hl-desktop.tailafc36b.ts.net:48731/other?ticket=abc",
            "https://hl-desktop.tailafc36b.ts.net:48731/api/auth/google/start",
            "https://hl-desktop.tailafc36b.ts.net:48731/api/auth/google/start?ticket=abc&extra=1",
            "https://hl-desktop.tailafc36b.ts.net:48731/api/auth/google/start?ticket=bad!char",
        ] {
            assert!(validate_remote_login_url(bad, origin).is_err(), "expected error for {bad}");
        }
    }

    #[test]
    fn validates_browser_urls_for_local_and_remote_modes() {
        assert_eq!(
            validate_browser_url("https://hl-desktop.tailafc36b.ts.net:5186/?preview=1#/rules", true).unwrap(),
            "https://hl-desktop.tailafc36b.ts.net:5186/?preview=1#/rules"
        );
        assert!(validate_browser_url("https://haru.cloimism.com/", true).is_ok());
        assert!(validate_browser_url("http://127.0.0.1:4177/", false).is_ok());
        for bad in [
            "",
            "file:///C:/Windows/win.ini",
            "javascript:alert(1)",
            "https://user:pass@hl-desktop.tailafc36b.ts.net:4177/",
            "http://127.0.0.1:4177/",
            "http://localhost:5173/",
        ] {
            assert!(validate_browser_url(bad, true).is_err(), "expected error for {bad}");
        }
    }

    #[test]
    fn saves_and_loads_connection_config_safely() {
        let temp = std::env::temp_dir().join(format!("stackpad-conn-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&temp);
        assert_eq!(ConnectionConfig::load(&temp), ConnectionConfig::default());
        let saved = ConnectionConfig {
            mode: Mode::Remote,
            remote_url: Some("https://hl-desktop.tailafc36b.ts.net:48731".into()),
        };
        saved.save(&temp).unwrap();
        assert_eq!(ConnectionConfig::load(&temp), saved);
        // Remote mode with invalid URL safely falls back to Local.
        fs::write(temp.join(CONFIG_FILE), r#"{"mode":"remote","remote_url":"https://evil.example"}"#).unwrap();
        let fallback = ConnectionConfig::load(&temp);
        assert_eq!(fallback.mode, Mode::Local);
        assert_eq!(fallback.remote_url, None);
        let _ = fs::remove_dir_all(&temp);
    }

    #[test]
    fn detects_fresh_install_vs_existing_local_config() {
        let temp = std::env::temp_dir().join(format!("stackpad-setup-detect-{}", std::process::id()));
        let _ = fs::remove_dir_all(&temp);
        // Brand-new directory -> needs first-run mode choice
        let (cfg, needs_setup) = ConnectionConfig::load_with_setup(&temp);
        assert_eq!(cfg, ConnectionConfig::default());
        assert!(needs_setup);
        // Existing local config.json without desktop-connection.json -> auto local, no setup prompt
        fs::create_dir_all(&temp).unwrap();
        fs::write(temp.join("config.json"), "{}").unwrap();
        let (cfg, needs_setup) = ConnectionConfig::load_with_setup(&temp);
        assert_eq!(cfg.mode, Mode::Local);
        assert!(!needs_setup);
        // Saved desktop-connection.json -> uses saved mode, no setup prompt
        let remote = ConnectionConfig {
            mode: Mode::Remote,
            remote_url: Some("https://hl-desktop.tailafc36b.ts.net:48731".into()),
        };
        remote.save(&temp).unwrap();
        let (cfg, needs_setup) = ConnectionConfig::load_with_setup(&temp);
        assert_eq!(cfg, remote);
        assert!(!needs_setup);
        let _ = fs::remove_dir_all(&temp);
    }
}
