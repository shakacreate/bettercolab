# BetterColab Core 0.1.0 · 离线验收记录

验证环境：Rust 1.100.1，Linux x86_64。使用 Cargo.lock。离线指依赖已缓存、测试不请求公网账号或算力；HTTP、WebSocket、SSH 集成测试会使用本机回环或内存双工流。首次从空缓存编译需要下载 Rust 依赖及目标标准库。

| 检查 | 结果 |
|---|---|
| `cargo test --locked --offline` | **43 通过，0 失败，0 忽略**。26 个单元测试、2 个跨域/WS 测试、12 个任务书测试、3 个嵌入/生命周期测试。文档测试 0 个。 |
| `cargo test --locked --offline --test contract_suite` | 第 4 节 12 个同名测试全部通过，包含在上述总数内。 |
| `cargo run --locked --offline --example loopback` | 进程内启动，HTTP 健康检查 status=ok，列出 5 个模型，正常停服。无授权配置时 cliReady=false。 |
| `cargo fmt --package bettercolab-core -- --check` | 通过。 |
| `cargo clippy --locked --all-targets --offline -- -D warnings` | 通过。 |
| `sh scripts/audit-android.sh` | Android 生产依赖门禁、`cargo check --locked --lib --target aarch64-linux-android` 和 `cargo build --locked --lib --target aarch64-linux-android` 通过。对生成的 Rust 静态归档执行 readelf 与 nm，确认 AArch64 对象与 start_loopback_server 符号。 |
| `cargo check --locked --target x86_64-pc-windows-msvc`、`cargo check --locked --target aarch64-apple-darwin` | 两种桌面目标均通过类型检查，未在目标机链接/运行。 |

**范围**：真实的 axum 回环、WS schema、SSH 加密握手与命令/转发、文件落盘和重启账本逻辑都参加测试。Google 端是本地协议模拟，SSH 对端为进程内受控测试服务器，ComfyUI 采用本地 HTTP 模拟；Drive 文件探测和 SFTP 回传有模拟边界。没有登录 Google、消耗 CU、在真机上验证显存或生成结果。测试清单与详细边界见 [tests/README.md](tests/README.md)。

**交付边界**：这不是签名 APK、桌面安装包或 NDK 链接测试。Android 需 Tauri 宿主接入受准许的身份授权、安全存储，并在需要时负责 MediaStore 导出。当前样例均为 template_needs_pin；闸门会阻止直接部署。请勿把离线结果当作 GPU 兼容背书。真实 Colab 的分配、SSH 算法支持、Drive 授权和特定模型工作流仍需有授权的端到端测试。

## 可复核证据

- [测试名称与结果](validation/tests.txt)，[Android 生效的 normal/build 包版本](validation/android-dependencies.txt)，[契约校验和](validation/contracts.sha256)。
- 依赖审计以指定目标激活的图为准，而不是对全平台 Cargo.lock 文本检索。对 Linux、Windows、macOS 与 Android 分别检查后未见激活 OpenSSL、native-tls、ring、aws-lc、cc 或 libssh2。系统 ABI 的 Rust 绑定仍存在。
- 归档未携带 target、凭据、权重或构建机缓存。编译自独立 crate 目录；合入 Tauri 工程后应再检查宿主统一后的 feature 和锁文件。
