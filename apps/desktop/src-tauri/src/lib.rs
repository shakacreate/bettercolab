mod media_input;
mod native_shell;
#[cfg(target_os = "windows")]
mod window_paths;
#[cfg(windows)]
mod windows_sidecar;
#[cfg(windows)]
use windows_sidecar::Sidecar;
use std::path::Path;
#[cfg(not(windows))]
use std::process::Child as Sidecar;
#[cfg(not(target_os = "android"))]
use std::process::Command;
use std::sync::Mutex;
use tauri::{Manager, RunEvent};

#[cfg(not(target_os = "android"))]
use tauri::{
    menu::{MenuBuilder, MenuItem, PredefinedMenuItem},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
};

#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;

#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

// 活跃期间关闭只最小化，托盘退出也须先确认任务和实例已结束。
static ACTIVE_JOB: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

#[tauri::command]
fn protect_active_job(active: bool) {
    ACTIVE_JOB.store(active, std::sync::atomic::Ordering::Release);
}

// Coarse local lifecycle diagnostics only. Never include command lines or job contents.
fn lifecycle(_app: &tauri::AppHandle, event: &'static str) {
    use std::io::Write;
    #[cfg(target_os = "windows")]
    let Some(dir) = window_paths::log_dir() else { return };
    #[cfg(not(target_os = "windows"))]
    let Ok(dir) = _app.path().app_local_data_dir() else { return };
    if std::fs::create_dir_all(&dir).is_err() { return; }
    let path = dir.join("desktop-lifecycle.log");
    let rotate = std::fs::metadata(&path).map(|m| m.len() > 128 * 1024).unwrap_or(false);
    if let Ok(mut file) = std::fs::OpenOptions::new().create(true).write(true)
        .append(!rotate).truncate(rotate).open(path) {
        let time = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)
            .unwrap_or_default().as_secs();
        let _ = writeln!(file, "{} {} {} {}", time, env!("CARGO_PKG_VERSION"), std::process::id(), event);
    }
}

struct SidecarState(Mutex<Option<Sidecar>>);
struct EmbeddedServerState(Mutex<Option<bettercolab_core::ServerHandle>>);

// A successful HTTP probe alone could belong to a different process.
#[tauri::command]
fn backend_port(app: tauri::AppHandle) -> Result<Option<u16>, &'static str> {
    let result = managed_port(&app);
    match result {
        Ok(Some(port)) if port != bettercolab_core::DEFAULT_PORT => lifecycle(&app, "sidecar-ready-alternate"),
        Ok(Some(_)) => lifecycle(&app, "sidecar-ready"),
        Err(reason) => lifecycle(&app, reason),
        Ok(None) => {}
    }
    result
}

fn managed_port(_app: &tauri::AppHandle) -> Result<Option<u16>, &'static str> {
    #[cfg(windows)]
    {
        let state = _app.state::<SidecarState>();
        let guard = state.0.lock().map_err(|_| "sidecar-state-error")?;
        if let Some(child) = guard.as_ref() {
            return child.port();
        }
        let embedded = _app.state::<EmbeddedServerState>();
        let server = embedded.0.lock().map_err(|_| "sidecar-state-error")?;
        Ok(server.as_ref().map(|_| bettercolab_core::DEFAULT_PORT))
    }
    #[cfg(not(windows))]
    Ok(Some(bettercolab_core::DEFAULT_PORT))
}

/// 获取默认本地回环后端地址（支持环境变量覆盖）
#[tauri::command]
fn get_default_backend_url(app: tauri::AppHandle) -> String {
    std::env::var("BETTERCOLAB_BACKEND_URL")
        .unwrap_or_else(|_| managed_port(&app).ok().flatten()
            .map(|port| format!("http://127.0.0.1:{port}")).unwrap_or_default())
}

/// 在系统文件管理器中打开本地成品保存目录（若不存在则先创建）
#[tauri::command]
fn open_local_folder(path: String) -> Result<(), String> {
    #[cfg(windows)]
    if !native_shell::local_dir(&path) {return Err("请选择有效的本机绝对目录".into());}
    let target = Path::new(&path);
    if !target.exists() {
        std::fs::create_dir_all(target)
            .map_err(|err| format!("创建本地输出目录失败: {}", err))?;
    }

    #[cfg(target_os = "windows")]
    {
        if !target.is_dir() { return Err("目标不是文件夹".into()); }
        native_shell::open_dir(&path)?;
    }

    #[cfg(target_os = "macos")]
    {
        Command::new("open")
            .arg(target)
            .spawn()
            .map_err(|err| format!("打开访达失败: {}", err))?;
    }

    #[cfg(target_os = "linux")]
    {
        Command::new("xdg-open")
            .arg(target)
            .spawn()
            .map_err(|err| format!("打开文件管理器失败: {}", err))?;
    }

    #[cfg(target_os = "android")]
    {
        let _ = target;
    }

    Ok(())
}

/// 在系统默认浏览器中打开受信任的官方向导或控制台链接
#[tauri::command]
fn open_external_url(_app: tauri::AppHandle, url: String) -> Result<(), String> {
    #[cfg(windows)]
    if native_shell::trusted_loopback(&url, managed_port(&_app).ok().flatten()) {
        return native_shell::launch(&url);
    }
    if url.is_empty()
        || url.len() > 2048
        || url.chars().any(|c| c.is_control() || c.is_whitespace())
        || !url.starts_with("https://")
    {
        return Err("仅支持打开受信任的 HTTPS 官方链接".to_string());
    }

    let rest = &url["https://".len()..];
    let authority = rest.split(['/', '?', '#']).next().unwrap_or_default();
    if authority.is_empty() || authority.contains('@') {
        return Err("无效的链接主机".to_string());
    }
    let host = authority.strip_suffix(":443").unwrap_or(authority);
    let allowed = matches!(
        host,
        "cloud.google.com"
            | "dl.google.com"
            | "console.cloud.google.com"
            | "colab.research.google.com"
            | "drive.google.com"
            | "github.com"
    );
    if !allowed {
        return Err("仅允许打开 Google 官方文档、控制台、Colab 或 GitHub 链接".to_string());
    }

    #[cfg(target_os = "windows")]
    {
        native_shell::launch(&url)?;
    }

    #[cfg(target_os = "macos")]
    {
        Command::new("open")
            .arg(&url)
            .spawn()
            .map_err(|err| format!("打开系统浏览器失败: {}", err))?;
    }

    #[cfg(target_os = "linux")]
    {
        Command::new("xdg-open")
            .arg(&url)
            .spawn()
            .map_err(|err| format!("打开系统浏览器失败: {}", err))?;
    }

    #[cfg(target_os = "android")]
    {
        return Err("请在手机系统浏览器中打开该官方地址".to_string());
    }

    Ok(())
}

/// 获取并确保应用状态目录存在，便于用户放置自定义 OAuth 桌面客户端 JSON
#[tauri::command]
fn get_oauth_config_dir(app: tauri::AppHandle) -> Result<String, String> {
    // 桌面侧与 Python 后端使用相同的目录，并尊重显式指定的客户端路径。
    #[cfg(not(target_os = "android"))]
    let dir = match std::env::var_os("BETTERCOLAB_GOOGLE_OAUTH_CONFIG").filter(|p| !p.is_empty()) {
        Some(path) => std::path::absolute(path)
            .map_err(|_| "无法解析客户端配置路径。".to_string())?
            .parent().ok_or_else(|| "客户端配置路径缺少目录。".to_string())?.to_path_buf(),
        None => app.path().home_dir().map_err(|_| "无法定位用户目录。".to_string())?.join(".bettercolab"),
    };
    #[cfg(target_os = "android")]
    let dir = app.path().app_data_dir().map_err(|_| "无法定位应用目录。".to_string())?;
    std::fs::create_dir_all(&dir).map_err(|err| format!("创建应用配置目录失败: {}", err))?;
    Ok(dir.to_string_lossy().into_owned())
}

/// 彻底退出应用并关闭内嵌/旁路后端进程树
#[tauri::command]
fn exit_application(app: tauri::AppHandle) -> Result<(), String> {
    if ACTIVE_JOB.load(std::sync::atomic::Ordering::Acquire) {
        lifecycle(&app, "exit-blocked-active");
        // 仅桌面窗口支持从最小化恢复；Android 保持任务保护并返回同一错误。
        #[cfg(not(target_os = "android"))]
        if let Some(window) = app.get_webview_window("main") {
            let _ = window.unminimize();
            let _ = window.show();
            let _ = window.set_focus();
        }
        return Err("仍有云端连接或任务，请先确认成品已保存并明确释放实例，再退出。".into());
    }
    lifecycle(&app, "exit-requested");
    // All exit paths converge on RunEvent::Exit. Don't block the menu/IPC handler.
    app.exit(0);
    Ok(())
}

/// 尝试在桌面端同级目录查找并静默启动外部 FastAPI sidecar 后端；Android 下直接走纯 Rust 内嵌内核
#[cfg(not(target_os = "android"))]
fn spawn_bundled_backend() -> std::io::Result<Option<Sidecar>> {
    let exe = std::env::current_exe()?;
    let exe_dir = exe.parent().ok_or(std::io::ErrorKind::NotFound)?;
    let candidates = [
        exe_dir.join("bettercolab-backend.exe"),
        exe_dir.join("bettercolab-backend-x86_64-pc-windows-msvc.exe"),
        exe_dir.join("bettercolab-backend"),
    ];

    let Some(binary) = candidates.into_iter().find(|p| p.is_file()) else {
        return Ok(None);
    };
    let mut cmd = Command::new(binary);
    cmd.args(["--port", &bettercolab_core::DEFAULT_PORT.to_string()]);

    #[cfg(target_os = "windows")]
    {
        cmd.args(["--desktop-stdin", "--desktop-auto-port"]);
        if let Some(temp) = window_paths::child_temp() {
            cmd.env("TEMP", temp).env("TMP", temp).env("TMPDIR", temp);
        }
        Sidecar::spawn(&mut cmd).map(Some)
    }
    #[cfg(not(windows))]
    { cmd.spawn().map(Some) }
}

#[cfg(target_os = "android")]
fn spawn_bundled_backend() -> std::io::Result<Option<Sidecar>> {
    Ok(None)
}

fn shutdown_backends(app: &tauri::AppHandle) {
    let child_opt = if let Some(state) = app.try_state::<SidecarState>() {
        let mut taken = None;
        if let Ok(mut guard) = state.0.lock() {
            taken = guard.take();
        };
        taken
    } else {
        None
    };

    if let Some(child) = child_opt {
        lifecycle(app, "sidecar-stopping");
        #[cfg(windows)]
        lifecycle(app, child.stop());
        #[cfg(not(windows))]
        {
            let mut child = child;
            let _ = child.kill();
            let _ = child.wait();
        }
    }

    let handle_opt = if let Some(state) = app.try_state::<EmbeddedServerState>() {
        let mut taken = None;
        if let Ok(mut guard) = state.0.lock() {
            taken = guard.take();
        };
        taken
    } else {
        None
    };

    if let Some(handle) = handle_opt {
        let _ = tauri::async_runtime::block_on(handle.shutdown());
    }
}

/// Open the effective export folder even when WebView2 isn't available.
/// No caller-supplied paths, network access or runtime allocation.
#[cfg(windows)]
fn show_exports() -> Option<()> {
    let backend = std::env::current_exe().ok()?.parent()?.join("bettercolab-backend.exe");
    let mut probe = Command::new(backend);
    probe.creation_flags(CREATE_NO_WINDOW).arg("--check-storage");
    if let Some(dir) = window_paths::child_temp() {
        probe.env("TEMP", dir).env("TMP", dir).env("TMPDIR", dir);
    }
    let output = probe.output().ok()?;
    if !output.status.success() { return None; }
    let result: serde_json::Value = serde_json::from_slice(&output.stdout).ok()?;
    let path = result.get("path")?.as_str()?;
    if !Path::new(path).is_dir() { return None; }
    open_local_folder(path.to_owned()).ok()
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    #[cfg(target_os = "windows")]
    if !window_paths::prepare() {
        window_paths::notify_failure();
        return;
    }
    #[cfg(windows)]
    if std::env::args_os().nth(1).is_some_and(|arg| arg == "--open-exports") {
        std::process::exit(if show_exports().is_some() { 0 } else { 1 });
    }
    let builder = tauri::Builder::default();
    #[cfg(target_os = "android")]
    let builder = builder.plugin(tauri_plugin_bettercolab_google_auth::init());
    let app = builder
        .manage(media_input::StagedInputs::default())
        .manage(SidecarState(Mutex::new(None)))
        .manage(EmbeddedServerState(Mutex::new(None)))
        .setup(|app| {
            lifecycle(app.handle(), "start");
            let mut sidecar_started = false;
            if let Some(child) = spawn_bundled_backend().inspect_err(|_| {
                lifecycle(app.handle(), "sidecar-start-failed");
            })? {
                let state = app.state::<SidecarState>();
                if let Ok(mut guard) = state.0.lock() {
                    *guard = Some(child);
                };
                lifecycle(app.handle(), "sidecar-spawned");
                sidecar_started = true;
            }

            // 未启动外部 sidecar 时（如 Android APK 或无 Python 的纯 Rust 模式），自动拉起进程内 Rust 内核
            if !sidecar_started {
                let state_dir = app.path().app_data_dir()?;
                std::fs::create_dir_all(&state_dir)?;
                #[cfg(target_os = "android")]
                let start = bettercolab_core::start_with_platform(
                    bettercolab_core::DEFAULT_PORT,
                    state_dir,
                    bettercolab_core::BUNDLED_CATALOG,
                    app.state::<std::sync::Arc<dyn bettercolab_core::transport::OAuthPlatform>>().inner().clone(),
                );
                #[cfg(not(target_os = "android"))]
                let start = bettercolab_core::start_loopback_server(
                    bettercolab_core::DEFAULT_PORT, state_dir, bettercolab_core::BUNDLED_CATALOG,
                );
                let handle = tauri::async_runtime::block_on(start)?;
                let embedded = app.state::<EmbeddedServerState>();
                *embedded.0.lock().expect("embedded backend state") = Some(handle);
            }

            #[cfg(not(target_os = "android"))]
            {
                let app_handle = app.handle();
                let show_item = MenuItem::with_id(app_handle, "show_main", "打开 BetterColab 主界面", true, None::<&str>)?;
                let hide_item = MenuItem::with_id(app_handle, "hide_main", "隐藏到托盘（后台运行）", true, None::<&str>)?;
                let separator = PredefinedMenuItem::separator(app_handle)?;
                let quit_item = MenuItem::with_id(app_handle, "quit_app", "彻底退出 BetterColab（关闭后台服务）", true, None::<&str>)?;
                let tray_menu = MenuBuilder::new(app_handle)
                    .item(&show_item)
                    .item(&hide_item)
                    .item(&separator)
                    .item(&quit_item)
                    .build()?;

                let mut tray_builder = TrayIconBuilder::with_id("bettercolab-tray")
                    .tooltip("BetterColab — 本地原生云端多模态工作台")
                    .menu(&tray_menu)
                    .show_menu_on_left_click(false)
                    .on_menu_event(|app_ref, event| match event.id.as_ref() {
                        "show_main" => {
                            if let Some(window) = app_ref.get_webview_window("main") {
                                let _ = window.unminimize();
                                let _ = window.show();
                                let _ = window.set_focus();
                            }
                        }
                        "hide_main" => {
                            if let Some(window) = app_ref.get_webview_window("main") {
                                let _ = window.hide();
                            }
                        }
                        "quit_app" => {
                            let _ = exit_application(app_ref.clone());
                        }
                        _ => {}
                    })
                    .on_tray_icon_event(|tray, event| {
                        if let TrayIconEvent::Click {
                            button: MouseButton::Left,
                            button_state: MouseButtonState::Up,
                            ..
                        } = event
                        {
                            let app_ref = tray.app_handle();
                            if let Some(window) = app_ref.get_webview_window("main") {
                                let _ = window.unminimize();
                                let _ = window.show();
                                let _ = window.set_focus();
                            }
                        }
                    });

                if let Some(icon) = app.default_window_icon().cloned() {
                    tray_builder = tray_builder.icon(icon);
                }
                let tray = tray_builder.build(app)?;
                // 将托盘句柄托管到全局状态，避免 setup 闭包结束时被释放导致托盘图标消失
                app.manage(tray);
            }
            Ok(())
        })
        .on_page_load(|webview, payload| {
            if matches!(payload.event(), tauri::webview::PageLoadEvent::Finished) {
                lifecycle(webview.app_handle(), "webview-loaded");
            }
        })
        .on_window_event(|window, event| {
            #[cfg(target_os = "windows")]
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                if window.label() == "main" && ACTIVE_JOB.load(std::sync::atomic::Ordering::Acquire) {
                    lifecycle(window.app_handle(), "close-minimized-active");
                    api.prevent_close();
                    let _ = window.minimize();
                } else if window.label() == "main" {
                    lifecycle(window.app_handle(), "close-idle");
                }
            }
        })
        .invoke_handler(tauri::generate_handler![
            protect_active_job,
            backend_port,
            get_default_backend_url,
            open_local_folder,
            native_shell::choose_output_folder,
            open_external_url,
            get_oauth_config_dir,
            exit_application,
            media_input::stage_input,
            media_input::clear_staged_inputs
        ])
        .build(tauri::generate_context!())
        .expect("构建 BetterColab 应用失败");

    app.run(|app_handle, event| {
        if let RunEvent::Exit = event {
            shutdown_backends(app_handle);
            lifecycle(app_handle, "exit");
        }
    });
}
