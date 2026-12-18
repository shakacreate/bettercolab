fn main() {
    // Native Rust calls only. No WebView permissions or JS commands.
    tauri_plugin::Builder::new(&[]).android_path("android").build();
}
