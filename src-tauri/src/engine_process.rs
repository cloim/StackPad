//! Start the engine apart from this app, and start it again when it ends without being asked to.
use std::{fs, path::{Path, PathBuf}, process::{Command, Stdio}, thread, time::{Duration, Instant}};
use std::os::windows::process::CommandExt;
use crate::shared::{self, ENGINE, config_dir, text};

type Failure = Box<dyn std::error::Error + Send + Sync>;

// A busy PC can need far longer than usual to unpack the engine, so wait for as long as its process lives.
const START_LIMIT: Duration = Duration::from_secs(120);
const CHECK_INTERVAL: Duration = Duration::from_secs(4);
// An engine that ended this soon may not have started every automatic pad yet.
const SETTLED: Duration = Duration::from_secs(60);
const ATTEMPT_WINDOW: Duration = Duration::from_secs(600);
const DELAYS: [u64; 5] = [0, 10, 30, 60, 300];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Probe { Ready, Other, Free }

/// One engine: where it answers, the folder with its control token, and how it is started.
pub struct Target { pub address: String, pub home: PathBuf, pub program: PathBuf, pub arguments: String }

impl Target {
    pub fn installed() -> Result<Self, Failure> {
        let desktop = std::env::current_exe()?;
        let sibling = desktop.parent().unwrap().join("StackPadEngine.exe");
        let development = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("binaries/StackPadEngine-x86_64-pc-windows-msvc.exe");
        Ok(Self {
            address: ENGINE.into(),
            home: config_dir().ok_or("no user folder")?,
            program: if sibling.exists() { sibling } else { development },
            arguments: format!("--desktop-exe \"{}\"", desktop.display()),
        })
    }

    fn token(&self) -> PathBuf { self.home.join("control-token") }

    pub fn probe(&self) -> Probe {
        let key = fs::read_to_string(self.token()).unwrap_or_default();
        match shared::connect_verified(&self.address, key.trim()) {
            Ok(_) => Probe::Ready,
            Err(shared::EngineConnectionError::Unverified) => Probe::Other,
            Err(shared::EngineConnectionError::Unavailable) => Probe::Free,
        }
    }

    // An engine asked to end and the installer both remove the token; a crash leaves it behind.
    fn ended_on_purpose(&self) -> bool { !self.token().exists() }

    pub fn start(&self, resume: bool) -> Result<(), Failure> {
        match self.probe() {
            Probe::Ready => return Ok(()),
            Probe::Other => return Err(text("포트 48731을 다른 프로그램이 사용 중입니다. 그 프로그램을 종료한 뒤 StackPad를 다시 실행해 주세요.",
                                            "Another program is using port 48731. Close it and start StackPad again.").into()),
            Probe::Free => {}
        }
        if !self.program.exists() { return Err(text("관리 엔진 실행 파일을 찾지 못했습니다. StackPad를 다시 설치해 주세요.", "The StackPad engine is missing. Reinstall StackPad.").into()); }
        let process = Running::open(launch(&self.program, &format!("{}{}", self.arguments, if resume { " --resume" } else { "" }))?);
        let started = Instant::now();
        loop {
            if self.probe() == Probe::Ready { return Ok(()); }
            if !process.alive() || started.elapsed() > START_LIMIT { break; }
            thread::sleep(Duration::from_millis(250));
        }
        // Another StackPad may have started its engine at the same moment.
        if self.probe() == Probe::Ready { return Ok(()); }
        Err(text("관리 엔진에 연결하지 못했습니다. ~/.config/stackpad/logs/ 에 실행 기록이 있습니다.", "Could not reach the StackPad engine. See the logs in ~/.config/stackpad/logs/.").into())
    }
}

/// Run a program through WMI so that it outlives this app. Returns its process id.
fn launch(program: &Path, arguments: &str) -> Result<u32, Failure> {
    let literal = format!("\"{}\" {arguments}", program.display()).replace('\'', "''");
    let cwd = program.parent().unwrap().display().to_string().replace('\'', "''");
    let script = format!("$ErrorActionPreference='Stop'; $s=New-CimInstance -CimClass (Get-CimClass Win32_ProcessStartup) -Property @{{ShowWindow=[uint16]0}} -ClientOnly; $r=Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{{CommandLine='{literal}';CurrentDirectory='{cwd}';ProcessStartupInformation=$s}}; if($r.ReturnValue -ne 0){{throw 'WMI launch failed'}}; $r.ProcessId");
    let output = Command::new("powershell.exe").args(["-NoProfile", "-NonInteractive", "-Command", &script]).creation_flags(0x08000000).stdin(Stdio::null()).output()?;
    if !output.status.success() { return Err(String::from_utf8_lossy(&output.stderr).into_owned().into()); }
    Ok(String::from_utf8_lossy(&output.stdout).trim().parse()?)
}

#[link(name = "kernel32")]
extern "system" {
    fn OpenProcess(access: u32, inherit: i32, id: u32) -> isize;
    fn WaitForSingleObject(handle: isize, milliseconds: u32) -> u32;
    fn CloseHandle(handle: isize) -> i32;
}

/// Watches a started process; the open handle keeps its id from being reused.
struct Running(isize);

impl Running {
    fn open(id: u32) -> Self {
        const SYNCHRONIZE: u32 = 0x0010_0000;
        // SAFETY: plain call without pointers; zero means the process already ended.
        Self(unsafe { OpenProcess(SYNCHRONIZE, 0, id) })
    }

    fn alive(&self) -> bool {
        const WAIT_TIMEOUT: u32 = 0x102;
        // SAFETY: the handle is ours and stays open until drop.
        self.0 != 0 && unsafe { WaitForSingleObject(self.0, 0) } == WAIT_TIMEOUT
    }
}

impl Drop for Running {
    // SAFETY: closes the handle opened above exactly once.
    fn drop(&mut self) { if self.0 != 0 { unsafe { CloseHandle(self.0); } } }
}

/// Decides when a missing engine is started again.
struct Recovery { settled: Duration, up_since: Option<Instant>, missed: u32, resume: bool, attempts: Vec<Instant>, reported: bool }

impl Recovery {
    fn new(now: Instant, settled: Duration) -> Self { Self { settled, up_since: Some(now), missed: 0, resume: false, attempts: Vec::new(), reported: false } }

    /// Returns whether to start the engine now, and if so whether stopped pads must stay stopped.
    fn check(&mut self, now: Instant, state: Probe, on_purpose: bool) -> Option<bool> {
        if state == Probe::Ready {
            self.up_since.get_or_insert(now);
            self.reported = false;
        }
        // A port that answers belongs to an engine that is busy or to another program; neither can be replaced.
        if state != Probe::Free || on_purpose { self.missed = 0; return None; }
        if let Some(since) = self.up_since.take() { self.resume = now.duration_since(since) >= self.settled; }
        self.missed += 1;
        if self.missed < 2 { return None; }
        self.attempts.retain(|at| now.duration_since(*at) < ATTEMPT_WINDOW);
        let delay = Duration::from_secs(DELAYS[self.attempts.len().min(DELAYS.len() - 1)]);
        if self.attempts.last().is_some_and(|last| now.duration_since(*last) < delay) { return None; }
        self.attempts.push(now);
        Some(self.resume)
    }

    /// One message per outage is enough, however often starting fails.
    fn failure_is_new(&mut self) -> bool { !std::mem::replace(&mut self.reported, true) }
}

pub enum Event { Restarted, Failed }

/// Keep the engine running until `stop` says otherwise. Blocks, so it needs a thread of its own.
fn watch(target: &Target, interval: Duration, settled: Duration, stop: impl Fn() -> bool, report: impl Fn(Event)) {
    let mut recovery = Recovery::new(Instant::now(), settled);
    while !stop() {
        thread::sleep(interval);
        let state = target.probe();
        let on_purpose = state == Probe::Free && target.ended_on_purpose();
        let Some(resume) = recovery.check(Instant::now(), state, on_purpose) else { continue; };
        if stop() { return; }
        match target.start(resume) {
            Ok(()) => report(Event::Restarted),
            // The tray or the installer may have ended the engine while it was starting.
            Err(_) if target.ended_on_purpose() => {}
            Err(_) => if recovery.failure_is_new() { report(Event::Failed); },
        }
    }
}

pub fn watch_installed(stop: impl Fn() -> bool, report: impl Fn(Event)) {
    if let Ok(target) = Target::installed() { watch(&target, CHECK_INTERVAL, SETTLED, stop, report); }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::{Arc, Mutex, atomic::{AtomicBool, Ordering}};

    fn after(start: Instant, seconds: u64) -> Instant { start + Duration::from_secs(seconds) }

    #[test]
    fn restarts_only_after_a_second_miss() {
        let start = Instant::now();
        let mut recovery = Recovery::new(start, SETTLED);
        assert_eq!(recovery.check(after(start, 100), Probe::Free, false), None);
        assert_eq!(recovery.check(after(start, 104), Probe::Ready, false), None);
        assert_eq!(recovery.check(after(start, 200), Probe::Free, false), None);
        assert_eq!(recovery.check(after(start, 204), Probe::Free, false), Some(true));
    }

    #[test]
    fn leaves_an_engine_alone_that_was_ended_or_still_holds_the_port() {
        let start = Instant::now();
        let mut recovery = Recovery::new(start, SETTLED);
        for i in 0..20 {
            assert_eq!(recovery.check(after(start, 100 + i), Probe::Free, true), None);
            assert_eq!(recovery.check(after(start, 200 + i), Probe::Other, false), None);
        }
    }

    #[test]
    fn an_engine_that_ended_while_starting_pads_starts_them_again() {
        let start = Instant::now();
        let mut recovery = Recovery::new(start, SETTLED);
        recovery.check(after(start, 5), Probe::Free, false);
        assert_eq!(recovery.check(after(start, 9), Probe::Free, false), Some(false));
    }

    #[test]
    fn repeated_failures_wait_longer_and_are_reported_once() {
        let start = Instant::now();
        let mut recovery = Recovery::new(start, SETTLED);
        let mut at = Vec::new();
        for second in (0..1000).step_by(2) {
            if recovery.check(after(start, 100 + second), Probe::Free, false).is_some() { at.push(second); }
        }
        assert_eq!(at[..5], [2, 12, 42, 102, 402]);
        assert!(at.windows(2).skip(4).all(|pair| pair[1] - pair[0] >= 60));
        assert!(recovery.failure_is_new());
        assert!(!recovery.failure_is_new());
        recovery.check(after(start, 1200), Probe::Ready, false);
        assert!(recovery.failure_is_new());
    }

    #[test]
    fn notices_when_a_started_process_ends() {
        let mut child = Command::new("cmd.exe").args(["/c", "ping -n 30 127.0.0.1 > nul"]).creation_flags(0x08000000).spawn().unwrap();
        let process = Running::open(child.id());
        assert!(process.alive());
        child.kill().unwrap();
        child.wait().unwrap();
        assert!(!process.alive());
    }

    /// Runs the packaged engine on its own port: scripts/engine-recovery-test.py builds the setting and checks the pads.
    #[test]
    #[ignore = "needs a packaged engine; run scripts/engine-recovery-test.py"]
    fn watches_a_real_engine() {
        let value = |name: &str| std::env::var(name).unwrap();
        let home = PathBuf::from(value("STACKPAD_TEST_HOME"));
        let port = value("STACKPAD_TEST_PORT");
        let target = Target {
            address: format!("127.0.0.1:{port}"),
            program: PathBuf::from(value("STACKPAD_TEST_ENGINE")),
            arguments: format!("{} --data-dir \"{}\" --port {port} --no-tailnet", std::env::var("STACKPAD_TEST_SCRIPT").unwrap_or_default(), home.display()),
            home: home.clone(),
        };
        target.start(false).unwrap();
        let (stopped, events) = (Arc::new(AtomicBool::new(false)), Arc::new(Mutex::new(Vec::new())));
        fs::write(home.join("watching"), "").unwrap();
        let (stop, record) = (stopped.clone(), events.clone());
        let done = home.join("done");
        watch(&target, Duration::from_millis(500), Duration::from_secs(5), move || stop.load(Ordering::Relaxed) || done.exists(), |event| {
            let name = match event { Event::Restarted => "restarted", Event::Failed => "failed" };
            record.lock().unwrap().push(name);
            fs::write(home.join("events"), record.lock().unwrap().join("\n")).unwrap();
        });
    }
}
