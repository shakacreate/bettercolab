//! Choose per-user writable *scratch* locations before WebView2 starts.
//! Never relocate OAuth, project files, SSH keys or the backend configuration.
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

static LOG_DIR: OnceLock<PathBuf> = OnceLock::new();
static CHILD_TEMP: OnceLock<PathBuf> = OnceLock::new();

pub fn log_dir() -> Option<&'static PathBuf> {
    LOG_DIR.get()
}

pub fn child_temp() -> Option<&'static PathBuf> {
    CHILD_TEMP.get()
}

// A directory can exist and be readable yet reject lock files or mkdir.
// One attempt only: repeated attempts against a read-only directory can hang.
fn usable(dir: &Path) -> bool {
    if !dir.is_absolute() || std::fs::create_dir_all(dir).is_err() {
        return false;
    }
    let name = format!(
        ".bc-check-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap_or_default()
            .as_nanos()
    );
    let probe = dir.join(name);
    if std::fs::create_dir(&probe).is_err() {
        return false;
    }
    let part = probe.join("part");
    let done = probe.join("done");
    let checked = std::fs::write(&part, b"BC")
        .and_then(|_| std::fs::rename(&part, &done))
        .and_then(|_| std::fs::read(&done))
        .is_ok_and(|bytes| bytes == b"BC");
    let _ = std::fs::remove_file(&part);
    let _ = std::fs::remove_file(&done);
    let removed = std::fs::remove_dir(&probe).is_ok() && checked;
    if !removed || std::fs::File::create_new(&probe).is_err() {
        return false;
    }
    std::fs::remove_file(&probe).is_ok()
}

fn configured(home: &Path) -> Option<PathBuf> {
    let path = home.join(".bettercolab/desktop-cache.txt");
    if path.metadata().ok()?.len() > 4096 {
        return None;
    }
    let text = std::fs::read_to_string(path).ok()?;
    let value = Path::new(text.trim());
    // Only accept an existing, local folder under this user's own profile.
    if !value.starts_with(home) || value == home {
        return None;
    }
    let real = value.canonicalize().ok()?;
    let root = home.canonicalize().ok()?;
    (real != root && real.starts_with(root) && real.is_dir()).then(|| value.to_owned())
}

struct Paths {
    view: PathBuf,
    temp: PathBuf,
    log: PathBuf,
}

fn select(view: &Path, temp: &Path, log: &Path, alternatives: &[PathBuf]) -> Option<Paths> {
    let view = std::iter::once(view.to_owned())
        .chain(alternatives.iter().map(|base| base.join("AppData")))
        .find(|base| usable(&base.join("EBWebView")))?;
    let temp = std::iter::once(temp.to_owned())
        .chain(alternatives.iter().map(|base| base.join("Temp")))
        .find(|base| usable(base))?;
    let log = if usable(log) {
        log.to_owned()
    } else {
        view.clone()
    };
    Some(Paths { view, temp, log })
}

pub fn notify_failure() {
    #[cfg(target_os = "windows")]
    {
        #[link(name = "user32")]
        extern "system" {
            fn MessageBoxW(hwnd: isize, text: *const u16, title: *const u16, flags: u32) -> i32;
        }
        let text: Vec<u16> = "BetterColab 无法初始化桌面窗口。请检查 WebView2、窗口数据目录和临时目录的写入权限。没有申请云端实例。\0".encode_utf16().collect();
        let title: Vec<u16> = "BetterColab · 启动失败\0".encode_utf16().collect();
        // Both pointers remain valid for the synchronous call.
        unsafe {
            MessageBoxW(0, text.as_ptr(), title.as_ptr(), 0x10);
        }
    }
}

pub fn prepare() -> bool {
    let Some(home) = std::env::var_os("USERPROFILE").map(PathBuf::from) else {
        return false;
    };
    let local = std::env::var_os("LOCALAPPDATA")
        .map(PathBuf::from)
        .unwrap_or_else(|| home.join("AppData/Local"))
        .join("dev.bettercolab.desktop");
    let view = std::env::var_os("WEBVIEW2_USER_DATA_FOLDER")
        .map(PathBuf::from)
        .unwrap_or_else(|| local.clone());
    let temp = std::env::temp_dir();
    let mut alternatives = vec![home.join(".bettercolab/desktop-runtime")];
    // The signed-in desktop and the frozen sidecar can have different write access.
    // Prefer a previously configured per-user scratch directory for the sidecar only.
    let configured_cache = configured(&home);
    alternatives.extend(configured_cache.clone());
    let Some(paths) = select(&view, &temp, &local, &alternatives) else {
        return false;
    };
    if paths.view != view {
        // Called once from main before Tauri or any worker threads start.
        std::env::set_var("WEBVIEW2_USER_DATA_FOLDER", &paths.view);
    }
    let child = configured_cache.map(|dir| dir.join("Temp"))
        .filter(|dir| usable(dir)).unwrap_or(paths.temp);
    if child != temp {
        let _ = CHILD_TEMP.set(child);
    }
    let _ = LOG_DIR.set(paths.log);
    true
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn prefer_original_and_preserve_profile() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path();
        let alt = path.join("alt");
        std::fs::create_dir(path.join("EBWebView")).unwrap();
        let marker = path.join("EBWebView/keep");
        std::fs::write(&marker, b"ok").unwrap();
        let result = select(path, path, path, &[alt.clone()]).unwrap();
        assert_eq!(result.view, path);
        assert_eq!(result.temp, path);
        assert!(!alt.exists());
        assert_eq!(std::fs::read(marker).unwrap(), b"ok");
    }

    #[test]
    fn blocked_paths_fall_back_independently() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path();
        let blocked = path.join("file");
        std::fs::write(&blocked, b"keep").unwrap();
        let alt = path.join("alt");
        let options = [alt.clone()];
        let result = select(&blocked, path, &blocked, &options).unwrap();
        assert_eq!(result.view, alt.join("AppData"));
        assert_eq!(result.log, result.view);
        assert_eq!(result.temp, path);
        let result = select(path, &blocked, path, &options).unwrap();
        assert_eq!(result.view, path);
        assert_eq!(result.temp, alt.join("Temp"));
        assert_eq!(result.log, path);
        assert!(select(&blocked, &blocked, path, &[]).is_none());
        assert_eq!(std::fs::read(&blocked).unwrap(), b"keep");
    }

    #[test]
    fn optional_cache_is_confined_to_profile() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join("home");
        let prefs = home.join(".bettercolab/desktop-cache.txt");
        std::fs::create_dir_all(prefs.parent().unwrap()).unwrap();
        for rejected in [root.path().to_path_buf(), home.clone(), home.join("..")] {
            std::fs::write(&prefs, rejected.to_str().unwrap()).unwrap();
            assert!(configured(&home).is_none());
        }
        let allowed = home.join("local");
        std::fs::create_dir(&allowed).unwrap();
        std::fs::write(&prefs, allowed.to_str().unwrap()).unwrap();
        assert_eq!(configured(&home), Some(allowed));
    }
}
