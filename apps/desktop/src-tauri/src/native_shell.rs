//! Shell actions use system handlers. Never pass a user path to a command interpreter.
#[cfg(windows)]
mod win {
    use std::ptr::{null, null_mut};
    type Ptr = *mut std::ffi::c_void;
    #[repr(C)]
    struct BrowseInfo {
        owner: Ptr, root: Ptr, display_name: *mut u16, title: *const u16,
        flags: u32, callback: Ptr, param: isize, image: i32,
    }
    #[link(name="ole32")]
    extern "system" {
        fn CoInitializeEx(reserved: Ptr, mode: u32) -> i32;
        fn CoUninitialize();
        fn CoTaskMemFree(item: Ptr);
    }
    #[link(name="shell32")]
    extern "system" {
        fn ShellExecuteW(hwnd: Ptr, verb: *const u16, url: *const u16, args: *const u16, dir: *const u16, show: i32) -> isize;
        fn SHBrowseForFolderW(info: *mut BrowseInfo) -> Ptr;
        fn SHGetPathFromIDListW(id: Ptr, path: *mut u16) -> i32;
    }
    fn wide(s: &str) -> Vec<u16> { s.encode_utf16().chain(Some(0)).collect() }
    struct Apartment;
    impl Drop for Apartment { fn drop(&mut self) { unsafe { CoUninitialize() } } }
    fn sta() -> Result<Apartment,String> {
        if unsafe { CoInitializeEx(null_mut(), 2) } < 0 { return Err("无法初始化系统文件对话框".into()); }
        Ok(Apartment)
    }
    // Shell functions are synchronous. Keep buffers and the COM apartment alive during each call.
    pub fn open_dir(path: &str) -> Result<(), String> {
        if !local_dir(path) || !std::path::Path::new(path).is_dir() {
            return Err("无法定位成品目录，请检查路径".into())
        }
        if launch(path).is_ok() { return Ok(()); }
        let root = std::env::var_os("SystemRoot").ok_or("未找到 Windows 目录")?;
        let explorer = std::path::PathBuf::from(root).join("explorer.exe");
        if !explorer.is_absolute() || !explorer.is_file() || path.contains('"') {
            return Err("请选择本机目录".to_owned());
        }
        std::process::Command::new(explorer).arg(path).spawn()
            .map(|_| ()).map_err(|e| format!("无法打开文件夹（{}），请复制目录。", e.raw_os_error().unwrap_or(0)))
    }
    pub fn launch(url: &str) -> Result<(),String> {
        let _apt=sta()?;
        let result=unsafe { ShellExecuteW(null_mut(),wide("open").as_ptr(),wide(url).as_ptr(),null(),null(),1) };
        if result<=32 {return Err(format!("默认浏览器未接受打开请求 ({result})"));}
        Ok(())
    }
    pub fn choose() -> Result<Option<String>,String> {
        let _apt=sta()?;
        let title=wide("选择 BetterColab 本地成品目录");
        let mut display=[0u16;260];
        let mut path=[0u16;260];
        let mut info=BrowseInfo {owner:null_mut(),root:null_mut(),display_name:display.as_mut_ptr(),
            title:title.as_ptr(),flags:0x51,callback:null_mut(),param:0,image:0};
        unsafe {
            let id=SHBrowseForFolderW(&mut info);
            if id.is_null() {return Ok(None)}
            let ok=SHGetPathFromIDListW(id,path.as_mut_ptr());
            CoTaskMemFree(id);
            if ok==0 {return Err("请选择本机文件夹".into())}
        }
        let end=path.iter().position(|v| *v==0).ok_or("目录过长")?;
        let value=String::from_utf16(&path[..end]).map_err(|_|"无效目录")?;
        if !local_dir(&value) {return Err("请选择本机目录".into())}
        Ok(Some(value))
    }
    pub fn local_dir(path:&str) -> bool {
        matches!(std::path::Path::new(path).components().next(),Some(std::path::Component::Prefix(p))
                 if matches!(p.kind(),std::path::Prefix::Disk(_)))
            && std::path::Path::new(path).is_absolute() && !path.contains('\0')
    }
}
#[cfg(windows)]
pub use win::*;

pub fn trusted_loopback(url:&str, backend_port: Option<u16>) -> bool {
    let Some(rest)=url.strip_prefix("http://127.0.0.1:") else {return false};
    let Some((port,path))=rest.split_once('/') else {return false};
    if !port.bytes().all(|b| b.is_ascii_digit()) || port.parse::<u16>().unwrap_or(0)<1024 {return false}
    if path.is_empty() {return true}
    backend_port.is_some_and(|p| port == p.to_string()) && path.strip_prefix("api/v1/colab/drive-browser/")
        .is_some_and(|key| key.len()==32 && key.bytes().all(|b|b.is_ascii_hexdigit()))
}

#[tauri::command]
pub async fn choose_output_folder() -> Result<Option<String>,String> {
    #[cfg(windows)]
    return tauri::async_runtime::spawn_blocking(||std::thread::spawn(choose).join()
        .map_err(|_|"无法选择文件夹".to_string())?).await.map_err(|_|"目录选择失败".to_string())?;
    #[cfg(not(windows))]
    Err("请在设置中填写本地路径".into())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn restrict_loopback_actions() {
        assert!(trusted_loopback("http://127.0.0.1:9251/", None));
        let drive = "http://127.0.0.1:8765/api/v1/colab/drive-browser/0123456789abcdef0123456789abcdef";
        assert!(trusted_loopback(drive, Some(8765)));
        assert!(!trusted_loopback(drive, None));
        assert!(!trusted_loopback(drive, Some(54321)));
        assert!(trusted_loopback(&drive.replace(":8765/", ":54321/"), Some(54321)));
        for url in ["http://127.0.0.1:9251/foo","http://127.0.0.1:80/","http://127.0.0.1:9251@evil/","http://localhost:8451/","file:///C:/"] {
            assert!(!trusted_loopback(url, Some(8765)));
        }
    }
}
