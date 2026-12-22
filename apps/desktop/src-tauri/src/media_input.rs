//! Stage only bytes explicitly selected by the UI. No path or filename is accepted from IPC.
//! NamedTempFile uses exclusive private creation and unlinks the staged copy on normal exit.
use std::{fs, io::Write, path::Path, sync::Mutex};
use tauri::{ipc::{InvokeBody, Request}, AppHandle, Manager, State};
use tempfile::{Builder, NamedTempFile};

#[derive(Default)]
pub struct StagedInputs(Mutex<Vec<NamedTempFile>>);
const MAX: usize = 16 * 1024 * 1024;
const MAX_FILES: usize = 64;
const MAX_STORAGE: u64 = 256 * 1024 * 1024;

fn signature(bytes: &[u8], kind: &str) -> Option<&'static str> {
    if bytes.len() < 12 || bytes.len() > MAX { return None; }
    match kind {
        "image" if bytes.starts_with(b"\x89PNG\r\n\x1a\n") => Some(".png"),
        "image" if bytes.starts_with(&[0xff,0xd8,0xff]) => Some(".jpg"),
        "image" if bytes.starts_with(b"RIFF") && &bytes[8..12] == b"WEBP" => Some(".webp"),
        "video" if &bytes[4..8] == b"ftyp" => Some(".mp4"),
        "audio" if bytes.starts_with(b"RIFF") && &bytes[8..12] == b"WAVE" => Some(".wav"),
        "audio" if bytes.starts_with(b"fLaC") => Some(".flac"),
        "audio" if bytes.starts_with(b"OggS") => Some(".ogg"),
        "audio" if bytes.starts_with(b"ID3") || (bytes[0]==0xff && bytes[1]&0xe0==0xe0 && bytes[1]&0x06!=0) => Some(".mp3"),
        _ => None,
    }
}
fn plain_dir(path: &Path) -> Result<(), String> {
    fs::create_dir_all(path).map_err(|_| "无法创建应用缓存目录。")?;
    let m=fs::symlink_metadata(path).map_err(|_|"无法读取应用缓存目录。")?;
    if !m.is_dir() || m.file_type().is_symlink() { return Err("拒绝使用重定向的缓存目录。".into()); }
    #[cfg(windows)] {
        use std::os::windows::fs::MetadataExt;
        if m.file_attributes() & 0x400 != 0 { return Err("拒绝使用重解析点缓存目录。".into()); }
    }
    Ok(())
}
#[tauri::command]
pub fn stage_input(app: AppHandle, state: State<'_,StagedInputs>, request: Request<'_>) -> Result<String,String> {
    let InvokeBody::Raw(bytes) = request.body() else { return Err("素材必须是所选择文件的字节。".into()); };
    let kind=request.headers().get("x-bc-media-kind").and_then(|v| v.to_str().ok()).unwrap_or("");
    let suffix=signature(bytes,kind).ok_or("图片支持 PNG、JPEG、WebP，音频支持 WAV、FLAC、OGG、MP3；视频支持 MP4；每份最大 16 MiB。")?;
    let mut owned=state.0.lock().map_err(|_|"暂存目录繁忙。")?;
    let base=app.path().app_cache_dir().map_err(|_|"无法定位应用缓存目录。")?;
    // Use the same writable location as WebView2 when the normal app cache is blocked.
    let mut candidates=vec![base];
    #[cfg(windows)]
    candidates.push(crate::window_paths::child_temp().cloned().unwrap_or_else(std::env::temp_dir).join("BetterColab"));
    let dir=candidates.into_iter().find_map(|base| {
        plain_dir(&base).ok()?;
        let dir=base.join("selected-inputs-v1");
        plain_dir(&dir).ok()?;
        let probe=Builder::new().prefix(".test-").tempfile_in(&dir).ok()?;
        probe.close().ok()?;
        Some(dir)
    }).ok_or("素材缓存目录不可写，请检查系统临时目录权限。")?;
    let mut count=0usize;
    let mut used=bytes.len() as u64;
    for entry in dir.read_dir().map_err(|_|"无法读取素材暂存目录。")? {
        let path=entry.map_err(|_|"无法读取素材暂存目录。")?.path();
        let meta=fs::symlink_metadata(path).map_err(|_|"无法检查暂存空间。")?;
        count+=1; used=used.saturating_add(meta.len());
        if count>=MAX_FILES || used>MAX_STORAGE { return Err("素材暂存空间已满。请结束正在运行的任务，在设置中清理本次会话的缓存。".into()); }
    }
    let mut file=Builder::new().prefix("bc-selected-").suffix(suffix).tempfile_in(&dir).map_err(|_|"无法创建素材临时文件。")?;
    file.write_all(bytes).and_then(|_|file.flush()).map_err(|_|"暂存素材失败；请检查本机可用空间。")?;
    let path=file.path().to_str().ok_or("素材路径无法表示。")?.to_owned();
    owned.push(file); Ok(path)
}

#[tauri::command]
pub fn clear_staged_inputs(state: State<'_,StagedInputs>) -> Result<(),String> {
    // Only handles for copies this process created. No recursive deletion, cleanup by
    // extension, or scan of an output folder. Unknown/stale files are left untouched.
    state.0.lock().map_err(|_|"暂存目录繁忙。")?.clear(); Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn signatures_respect_declared_kind_and_limit() {
        let bytes=b"\x89PNG\r\n\x1a\n12345";
        assert_eq!(signature(bytes,"image"),Some(".png"));
        assert_eq!(signature(bytes,"audio"),None);
        assert_eq!(signature(b"not an image","image"),None);
        let mut big=vec![0;MAX+1];
        big[..bytes.len()].copy_from_slice(bytes);
        assert_eq!(signature(&big,"image"),None);
    }
}
