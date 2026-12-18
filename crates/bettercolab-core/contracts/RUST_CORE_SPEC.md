# BetterColab 纯 Rust 跨平台独立内核开发任务书（RUST_CORE_SPEC）

> **本文档用于方案 2：用纯 Rust（零 Python、零系统 OpenSSH 依赖）重写 BetterColab 核心后台。**
> 产出物为跨平台 Rust crate（`crates/bettercolab-core`），同时支持 **Android APK（`aarch64-linux-android`）** 与 **Windows / macOS / Linux 桌面端** 直接进程内集成，彻底摆脱 PyInstaller 与系统环境限制。

---

## 1. 为什么用纯 Rust 重写？

1. Android 系统沙箱无法运行 PyInstaller 打包的 Python `.exe`，也没有预装 OpenSSH 客户端。
2. `apps/backend/`（Python）中已完整验证了 Google OAuth2 PKCE、Colab Runtime 原生协议、严格 Manifest Gate、SSH 本地隧道和自动化测试逻辑。
3. 本次任务是把经过验证的逻辑 **1:1 移植为纯 Rust crate**：
   - 手机端安装独立 `.apk` 即可直接连 Colab、选显卡、下权重到 Drive、做推理并存手机相册，**无需开电脑**；
   - 同一套 `crates/bettercolab-core` 也可在桌面端直接被 `apps/desktop/src-tauri` 内联调用，未来连 Windows 端都不再需要 16.5 MB Python sidecar！

---

## 2. 五条绝对不可违反的红线

1. **【红线一】严禁生成 `.ipynb` 或要求用户手工打开 Colab 网页**
   - 必须通过纯 Rust HTTP + WebSocket / SSH 协议复刻官方 `google-colab-cli` 与 `colab-vscode` 机制：OAuth2 PKCE 授权（移动端通过系统浏览器 + Custom URL Scheme / Loopback 回调）、Colab Runtime 申请/释放、Drive 挂载、本地隧道端口转发。
   - 严禁使用 `gradio.live`、`trycloudflare.com` 等公开隧道暴露端口。

2. **【红线二】纯 Rust TLS 与 SSH（严禁 OpenSSL / C 库交叉编译地狱）**
   - HTTP 客户端必须使用 `reqwest` 并锁定 **`rustls-tls`（禁用 `default-features` / `native-tls` / OpenSSL）**，确保 Android NDK (`aarch64-linux-android`) 无痛一键交叉编译。
   - SSH 本地端口转发与远端命令执行必须使用纯 Rust 实现（推荐 **`russh`** + `russh-keys` / `russh-sftp`），严禁 `std::process::Command::new("ssh")` 调用外部二进制。

3. **【红线三】100% 沿用 `shared/` 接口契约，前端一行接口代码都不用改**
   - `crates/bettercolab-core` 对外启动纯本地回环 `axum` 服务（`127.0.0.1:<port>`，默认 `8765`），同时提供无网络开销的进程内 `Router` 或 Tauri `lib.rs` 拉起入口 `pub async fn start_loopback_server(port: u16, state_dir: PathBuf, catalog_json: &str) -> Result<ServerHandle>`。
   - REST 接口与请求/响应字段严格遵守 `shared/schemas/openapi.yaml`。
   - WebSocket `/ws/events` 严格遵守 `shared/schemas/ws-events.schema.json`（含 `telemetry.tick`, `pipeline.update`, `download.progress`, `verify.result`, `model.switched`, `job.progress`, `job.completed`, `job.failed`, `log.entry` 及 `"heartbeat"` 文本保活续期）。

4. **【红线四】严禁跳过权重完整性校验（Manifest Gate）与版本锁定**
   - 严格解析 `shared/schemas/model-manifest.schema.json` 格式的配方目录：所有远端安装必须精确 `git checkout <engineCommit>` 及锁定插件 commit。
   - 下载必须由 Colab 远端直写 Google Drive（不耗用户手机流量），先写 `.part` 再原子重命名；部署与切换模型前必须强制进入 `VERIFYING` 核对存在性 + 无 `.part/.tmp/.aria2` 残留 + `actualBytes == expectedBytes`（支持可选 SHA256），差 1 字节或少 1 个文件强制返回 HTTP `409` 并提供 `/resume-missing` 仅断点续传缺失项。

5. **【红线五】兼容桌面目录与 Android 存储路径**
   - 状态目录与 `localOutputDir` 不得硬编码 `D:\` 或 `~/.bettercolab`；必须从调用方传入 `app.path().app_data_dir()` / `download_dir()`，完成生成后自动回传成品到本地/手机指定目录并按 `backupToDrive` 决定是否备份 Drive。

---

## 3. 推荐 Cargo Workspace 结构与核心 Crate 选型

```text
crates/bettercolab-core/
├── Cargo.toml
├── src/
│   ├── lib.rs              # 公开 start_loopback_server / CoreConfig 入口
│   ├── models.rs           # Serde 强类型契约（严禁额外字段、禁止可选字段输出 null）
│   ├── config.rs           # 持久化配置读写
│   ├── ws_hub.rs           # tokio::sync::broadcast 事件广播与敏感日志脱敏
│   ├── auth.rs             # Google OAuth2 PKCE + 安全令牌存储抽象
│   ├── colab_runtime.rs    # Colab Runtime API + 纯 Rust russh 隧道 + 闲置看门狗
│   ├── recipe_manager.rs   # 内嵌/外置 catalog JSON 加载与 template_needs_pin 预检
│   ├── weight_verifier.rs  # 远端 Drive 字节/残留校验脚本生成与 Manifest Gate
│   ├── downloader.rs       # 远端高速直下脚本与仅补齐缺失文件调度
│   ├── deployer.rs         # 6 阶段流水线状态机与锁版本环境部署
│   ├── inference_engine.rs # ComfyUI/自定义引擎适配 + 切模型先卸显存
│   ├── gallery_manager.rs  # 本地回传落盘与可选 Drive 备份
│   └── server.rs           # axum REST + WebSocket /ws/events + 本地 Origin 防护
└── tests/
    └── contract_suite.rs   # 12 项核心验收测试
```

**推荐纯 Rust 依赖（全量支持 Android aarch64 交叉编译）：**
- 异步与 HTTP 服务：`tokio` (`rt-multi-thread`, `macros`, `net`, `sync`, `time`), `axum` (`ws`), `tower-http` (`cors`)
- 纯 Rust TLS 客户端：`reqwest` (`default-features = false`, `features = ["rustls-tls", "json", "stream"]`)
- 纯 Rust SSH/SFTP：`russh`, `russh-keys`, `russh-sftp`
- 序列化与校验：`serde`, `serde_json`, `serde_yaml`, `jsonschema`, `sha2`, `hex`, `url`, `thiserror`, `chrono`, `uuid`

---

## 4. 必过 `cargo test` 验收标准（与后端规范对齐）

1. `test_no_ipynb_generation`：全 crate 无 `.ipynb` 生成逻辑，仅监听 `127.0.0.1`。
2. `test_recipe_pins_commits`：部署脚本严格锁定 `engineCommit` 与自定义节点 `commit`。
3. `test_verify_passes_exact_bytes`
4. `test_verify_blocks_missing_file`（返回 `409` 及 `VerifyReport`）
5. `test_verify_blocks_one_byte_short`
6. `test_verify_blocks_part_residual`
7. `test_resume_only_downloads_missing`
8. `test_idle_watchdog_releases_instance`
9. `test_model_switch_unloads_vram_first`
10. `test_job_downloads_to_local_dir`
11. `test_job_optional_drive_backup`
12. `test_ws_events_match_schema`（所有推送事件经 `jsonschema` 校验通过）
13. **额外编译门禁**：在存在 `aarch64-linux-android` target 时可执行 `cargo check --target aarch64-linux-android` 零报错通过，无 OpenSSL 等系统 C 库链接依赖。
