use std::{
    fs::{self, File, OpenOptions, TryLockError},
    io::{BufRead, BufReader},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::{mpsc, Arc, Mutex},
    thread,
    time::{Duration, Instant},
};

use tauri::{Manager, WebviewUrl, WebviewWindowBuilder};

const BACKEND_PORT: &str = "5874";

// Match the launcher's and backend's per-installation scope. An unrelated
// process occupying a TCP port must not prevent the window from opening.
struct SingleInstanceGuard {
    _lock: File,
}

impl SingleInstanceGuard {
    fn acquire(root: &Path) -> std::io::Result<Option<Self>> {
        let control = root.join("control");
        fs::create_dir_all(&control)?;
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(control.join("desktop_instance.lock"))?;
        match file.try_lock() {
            Ok(()) => Ok(Some(Self { _lock: file })),
            Err(TryLockError::WouldBlock) => Ok(None),
            Err(TryLockError::Error(err)) => Err(err),
        }
    }
}

struct BackendProcess(Arc<Mutex<Option<Child>>>);

impl BackendProcess {
    fn new(child: Option<Child>) -> Self {
        Self(Arc::new(Mutex::new(child)))
    }

    fn stop(&self) {
        let Ok(mut guard) = self.0.lock() else {
            return;
        };
        if let Some(mut child) = guard.take() {
            stop_backend(&mut child);
        }
    }
}

impl Drop for BackendProcess {
    fn drop(&mut self) {
        self.stop();
    }
}

#[cfg(windows)]
fn hide_console(command: &mut Command) {
    use std::os::windows::process::CommandExt;
    const CREATE_NO_WINDOW: u32 = 0x08000000;
    command.creation_flags(CREATE_NO_WINDOW);
}

#[cfg(not(windows))]
fn hide_console(_command: &mut Command) {}

fn stop_backend(child: &mut Child) {
    // EOF reaches the actual interpreter even behind a Windows venv launcher.
    // The bot, queue and worker belong to the user, not to this window.
    drop(child.stdin.take());
    let deadline = Instant::now() + Duration::from_secs(12);
    loop {
        match child.try_wait() {
            Ok(Some(_)) => return,
            Ok(None) if Instant::now() < deadline => thread::sleep(Duration::from_millis(40)),
            _ => break,
        }
    }
    if child.kill().is_ok() {
        let _ = child.wait();
    }
}

fn project_root() -> PathBuf {
    // Portable builds can be moved without carrying the build machine's paths.
    let directory = std::env::current_exe()
        .ok()
        .and_then(|exe| exe.parent().map(Path::to_path_buf))
        .unwrap_or_else(|| PathBuf::from("."));
    if directory.join("app_shell/server.py").is_file() {
        return directory;
    }
    if let Some(root) = std::env::var_os("YARA_PROJECT_ROOT").map(PathBuf::from) {
        if root.join("app_shell/server.py").is_file() {
            return root;
        }
    }
    if directory.parent().and_then(Path::file_name) == Some("target".as_ref()) {
        // src-tauri/target/{debug,release}
        if let Some(root) = directory.ancestors().nth(3) {
            return root.to_path_buf();
        }
    }
    directory
}

fn python_executable(root: &Path) -> PathBuf {
    let runtime = root.join(".runtime/python.exe");
    if runtime.is_file() {
        return runtime;
    }
    if let Some(python) = std::env::var_os("YARA_PYTHON").map(PathBuf::from) {
        if python.is_file() {
            return python;
        }
    }
    for path in [".venv/Scripts/python.exe", ".venv/bin/python"] {
        let candidate = root.join(path);
        if candidate.is_file() {
            return candidate;
        }
    }
    if let Some(local) = std::env::var_os("LOCALAPPDATA").map(PathBuf::from) {
        for path in [
            "Python/pythoncore-3.14-64/python.exe",
            "Python/bin/python.exe",
            "Programs/Python/Python314/python.exe",
            "Python/pythoncore-3.13-64/python.exe",
            "Programs/Python/Python313/python.exe",
            "Python/pythoncore-3.12-64/python.exe",
            "Programs/Python/Python312/python.exe",
        ] {
            let candidate = local.join(path);
            if candidate.is_file() {
                return candidate;
            }
        }
    }
    if let Some(programs) = std::env::var_os("ProgramFiles").map(PathBuf::from) {
        for version in ["Python314", "Python313", "Python312"] {
            let candidate = programs.join(version).join("python.exe");
            if candidate.is_file() {
                return candidate;
            }
        }
    }
    PathBuf::from("python")
}

fn backend_command(root: &Path) -> Result<Command, String> {
    let script = root.join("app_shell").join("server.py");
    if !script.is_file() {
        return Err("Missing app_shell/server.py".into());
    }
    let mut command = Command::new(python_executable(root));
    command
        .arg(script)
        .arg("--port")
        .arg(BACKEND_PORT)
        .current_dir(root)
        .env("YARA_PROJECT_ROOT", root)
        .env("YARA_BASE_DIR", root)
        .env("PYTHONUNBUFFERED", "1");
    hide_console(&mut command);
    Ok(command)
}

fn start_backend(root: &Path) -> Result<(String, BackendProcess), String> {
    let mut command = backend_command(root)?;
    command
        .arg("--desktop")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    let mut child = command
        .spawn()
        .map_err(|error| format!("Failed to start Python backend: {error}"))?;
    let stdout = child.stdout.take();
    let stderr = child.stderr.take();

    if let Some(stderr) = stderr {
        thread::spawn(move || {
            let reader = BufReader::new(stderr);
            for line in reader.lines().map_while(Result::ok) {
                eprintln!("[yara-backend] {line}");
            }
        });
    }

    let (sender, receiver) = mpsc::channel();
    if let Some(stdout) = stdout {
        thread::spawn(move || {
            let reader = BufReader::new(stdout);
            let mut url_sender = Some(sender);
            for line in reader.lines().map_while(Result::ok) {
                if let Some(url) = line.strip_prefix("TikTok Heart Desktop: ") {
                    if let Some(sender) = url_sender.take() {
                        let _ = sender.send(url.trim().to_string());
                    }
                }
            }
        });
    }

    let url = match receiver.recv_timeout(Duration::from_secs(15)) {
        Ok(url) => url,
        Err(error) => {
            stop_backend(&mut child);
            return Err(format!("Backend did not report its URL in time: {error}"));
        }
    };
    Ok((url, BackendProcess::new(Some(child))))
}

#[cfg(windows)]
fn main_window_class(root: &Path) -> String {
    use std::hash::{DefaultHasher, Hash, Hasher};

    let mut hash = DefaultHasher::new();
    root.canonicalize().unwrap_or_else(|_| root.into()).hash(&mut hash);
    format!("TikTokHeart.Main.{:016x}", hash.finish())
}

#[cfg(windows)]
fn activate_existing_window(root: &Path) {
    use std::ptr;
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        FindWindowW, IsIconic, SetForegroundWindow, ShowWindowAsync, SW_RESTORE,
    };

    // MainWindowHandle can refer to Tao's helper when the UI is minimized.
    // Use the class assigned to this installation's main window only.
    let class: Vec<u16> = main_window_class(root).encode_utf16().chain([0]).collect();
    // SAFETY: class is NUL-terminated and lives through the lookup. A null
    // title matches any title. The returned HWND belongs to the existing UI.
    unsafe {
        let hwnd = FindWindowW(class.as_ptr(), ptr::null());
        if !hwnd.is_null() {
            if IsIconic(hwnd) != 0 {
                ShowWindowAsync(hwnd, SW_RESTORE);
            }
            SetForegroundWindow(hwnd);
        }
    }
}

#[cfg(windows)]
fn startup_notice(text: &str, ask: bool) -> bool {
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        MessageBoxW, IDYES, MB_ICONWARNING, MB_OK, MB_YESNO,
    };
    let title: Vec<_> = "TikTok Heart\0".encode_utf16().collect();
    let message: Vec<_> = text.encode_utf16().chain([0]).collect();
    let buttons = if ask { MB_YESNO } else { MB_OK };
    // Both strings are null-terminated and live through the synchronous call.
    unsafe {
        MessageBoxW(
            std::ptr::null_mut(),
            message.as_ptr(),
            title.as_ptr(),
            buttons | MB_ICONWARNING,
        ) == IDYES
    }
}

#[cfg(not(windows))]
fn startup_notice(text: &str, _ask: bool) -> bool {
    eprintln!("{text}");
    false
}

const START_FAILED: &str =
    "Не удалось запустить TikTok Heart. Распакуйте архив целиком в папку с правом записи и запустите Install.bat.";

#[cfg(windows)]
fn offer_browser(root: &Path) {
    if !startup_notice(
        "Не удалось открыть окно приложения. Проверьте Microsoft Edge WebView2 Runtime.\n\nОткрыть TikTok Heart в обычном браузере на этом компьютере?",
        true,
    ) {
        return;
    }
    // Browser mode has its own single-instance lock and outlives the launcher.
    let launched = backend_command(root).and_then(|mut command| {
        command
            .arg("--open-browser")
            .arg("--webview-missing")
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|error| error.to_string())
    });
    if launched.is_err() {
        startup_notice(START_FAILED, false);
    }
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let root = project_root();
    let Ok(instance) = SingleInstanceGuard::acquire(&root) else {
        startup_notice("Нет доступа к папке приложения. Проверьте права на запись.", false);
        return;
    };
    let Some(instance_guard) = instance else {
        #[cfg(windows)]
        activate_existing_window(&root);
        return;
    };

    // Check before starting Python. Without WebView2 the native event loop
    // can otherwise outlive the error dialog and block the next launch.
    #[cfg(windows)]
    if tauri::webview_version().is_err() {
        offer_browser(&root);
        return;
    }

    tauri::Builder::default()
        .manage(instance_guard)
        .setup(move |app| {
            let Ok((backend_url, backend_process)) = start_backend(&root) else {
                startup_notice(START_FAILED, false);
                app.handle().exit(1);
                return Ok(());
            };
            let parsed_url = url::Url::parse(&backend_url).map_err(|error| {
                tauri::Error::Anyhow(anyhow::anyhow!(format!(
                    "Invalid backend URL {backend_url}: {error}"
                )))
            })?;

            app.manage(backend_process);
            let window = WebviewWindowBuilder::new(app, "main", WebviewUrl::External(parsed_url))
                .title("TikTok Heart")
                .inner_size(1280.0, 820.0)
                .min_inner_size(980.0, 680.0)
                .resizable(true)
                .always_on_top(false);
            #[cfg(windows)]
            let window = window.window_classname(main_window_class(&root));
            let Ok(window) = window.build() else {
                app.state::<BackendProcess>().stop();
                #[cfg(windows)]
                offer_browser(&root);
                app.handle().exit(1);
                return Ok(());
            };
            let _ = window.set_always_on_top(false);
            Ok(())
        })
        .on_window_event(|window, event| {
            if window.label() != "main" {
                return;
            }
            if matches!(event, tauri::WindowEvent::Destroyed) {
                window.state::<BackendProcess>().stop();
                // This shell owns only the main window. After a restore WebView2
                // can leave the event loop alive and keep the installation locked.
                // The worker, queue and Telegram bot are independent processes.
                window.app_handle().exit(0);
            }
        })
        .run(tauri::generate_context!())
        .expect("error while running TikTok Heart");
}
