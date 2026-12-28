use std::fs::OpenOptions;
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use std::thread;
use std::time::{Duration, Instant};

use tauri::{Manager, RunEvent, Url};

const DASHBOARD_URL: &str = "http://127.0.0.1:8766/";
const DASHBOARD_PORT: u16 = 8766;
const STARTUP_TIMEOUT: Duration = Duration::from_secs(900);

struct Launcher(Mutex<Option<Child>>);

fn dashboard_ready() -> bool {
    let address = SocketAddr::from(([127, 0, 0, 1], DASHBOARD_PORT));
    let Ok(mut stream) = TcpStream::connect_timeout(&address, Duration::from_millis(500)) else {
        return false;
    };
    let _ = stream.set_read_timeout(Some(Duration::from_millis(1500)));
    let _ = stream.set_write_timeout(Some(Duration::from_millis(1500)));
    if stream
        .write_all(b"GET / HTTP/1.1\r\nHost: 127.0.0.1:8766\r\nConnection: close\r\n\r\n")
        .is_err()
    {
        return false;
    }
    let mut head = [0u8; 64];
    match stream.read(&mut head) {
        Ok(count) if count > 0 => {
            let text = String::from_utf8_lossy(&head[..count]);
            text.starts_with("HTTP/") && text.contains(" 200")
        }
        _ => false,
    }
}

fn project_root() -> PathBuf {
    if let Ok(root) = std::env::var("SPAIN_MONITOR_ROOT") {
        return PathBuf::from(root);
    }
    let manifest = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    if let Some(parent) = manifest.parent() {
        if parent.join("setup_monitor.py").is_file() {
            return parent.to_path_buf();
        }
    }
    if let Ok(exe) = std::env::current_exe() {
        for ancestor in exe.ancestors().skip(1).take(6) {
            if ancestor.join("setup_monitor.py").is_file() {
                return ancestor.to_path_buf();
            }
        }
    }
    manifest.parent().map(Path::to_path_buf).unwrap_or(manifest)
}

fn bundled_sidecar() -> Option<PathBuf> {
    let exe = std::env::current_exe().ok()?;
    let directory = exe.parent()?;
    let name = if cfg!(windows) { "spain-monitor.exe" } else { "spain-monitor" };
    let candidate = directory.join(name);
    candidate.is_file().then_some(candidate)
}

fn spawn_dashboard(root: &Path, data_dir: &Path) -> Result<Child, String> {
    let log = data_dir.join("launcher.log");
    let _ = std::fs::create_dir_all(data_dir);
    let output = OpenOptions::new()
        .create(true)
        .append(true)
        .open(&log)
        .map_err(|error| format!("Could not open {}: {error}", log.display()))?;
    let errors = output
        .try_clone()
        .map_err(|error| format!("Could not prepare the launcher log: {error}"))?;
    let mut command = if let Some(sidecar) = bundled_sidecar() {
        let mut command = Command::new(sidecar);
        command.env("SPAIN_MONITOR_HOME", data_dir);
        command
    } else {
        let python = std::env::var("SPAIN_PYTHON").unwrap_or_else(|_| "python3".to_string());
        let mut command = Command::new(&python);
        command.arg("setup_monitor.py").current_dir(root);
        command
    };
    command
        .arg("--no-browser")
        .stdin(Stdio::null())
        .stdout(Stdio::from(output))
        .stderr(Stdio::from(errors))
        .spawn()
        .map_err(|error| format!("Could not start the Spain Cita Monitor backend: {error}"))
}

fn js_string(value: &str) -> String {
    let mut escaped = String::from("\"");
    for character in value.chars() {
        match character {
            '\\' => escaped.push_str("\\\\"),
            '"' => escaped.push_str("\\\""),
            '\n' => escaped.push_str("\\n"),
            '\r' => escaped.push_str("\\r"),
            '\t' => escaped.push_str("\\t"),
            control if (control as u32) < 0x20 => escaped.push_str(&format!("\\u{:04x}", control as u32)),
            other => escaped.push(other),
        }
    }
    escaped.push('"');
    escaped
}

fn launch(app: tauri::AppHandle) {
    let window = loop {
        if let Some(window) = app.get_webview_window("main") {
            break window;
        }
        thread::sleep(Duration::from_millis(50));
    };
    if dashboard_ready() {
        let _ = window.navigate(Url::parse(DASHBOARD_URL).expect("valid dashboard URL"));
        return;
    }
    let root = project_root();
    let data_dir = app
        .path()
        .app_data_dir()
        .unwrap_or_else(|_| root.join("tmp/desktop-data"));
    let _ = std::fs::create_dir_all(&data_dir);
    match spawn_dashboard(&root, &data_dir) {
        Ok(child) => {
            if let Some(state) = app.try_state::<Launcher>() {
                if let Ok(mut slot) = state.0.lock() {
                    *slot = Some(child);
                }
            }
        }
        Err(message) => {
            let _ = window.eval(format!("window.showError({})", js_string(&message)));
            return;
        }
    }
    let deadline = Instant::now() + STARTUP_TIMEOUT;
    while Instant::now() < deadline {
        if dashboard_ready() {
            let _ = window.navigate(Url::parse(DASHBOARD_URL).expect("valid dashboard URL"));
            return;
        }
        thread::sleep(Duration::from_secs(1));
    }
    let message = format!(
        "The dashboard did not become ready within {} seconds. See {}.",
        STARTUP_TIMEOUT.as_secs(),
        data_dir.join("launcher.log").display()
    );
    let _ = window.eval(format!("window.showError({})", js_string(&message)));
}

fn main() {
    tauri::Builder::default()
        .manage(Launcher(Mutex::new(None)))
        .setup(|app| {
            let handle = app.handle().clone();
            thread::spawn(move || launch(handle));
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building the desktop shell")
        .run(|app, event| {
            if let RunEvent::Exit = event {
                if let Some(state) = app.try_state::<Launcher>() {
                    if let Ok(mut slot) = state.0.lock() {
                        if let Some(mut child) = slot.take() {
                            let _ = child.kill();
                            let _ = child.wait();
                        }
                    }
                }
            }
        });
}
