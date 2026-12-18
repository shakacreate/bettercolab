# BetterColab Core · Rust 进程内后端

面向 Tauri v2 的 **Rust 库**，不是 APK、exe 或前端。契约接口与磁盘配置分离；启动不会发起授权、分配云端实例或下载任何权重。离线验收范围见 [VALIDATION.md](VALIDATION.md)。

## 接入

需要当前稳定 Rust。建议按压缩包原样保留 `vendor/russh` 和 `contracts`，不依赖上层仓库。在 Tauri 工程的 Cargo.toml 加入：

```toml
[dependencies]
bettercolab-core = { path = "../../../crates/bettercolab-core" }
```

在宿主现有的异步运行时调用；不要再启动第二个 Tokio 运行时。可直接运行 `cargo run --locked --example loopback` 验证真实服务器的启动、健康检查、样例配方加载和停止。

```rust
use bettercolab_core::{start_loopback_server, ServerHandle, DEFAULT_PORT, BUNDLED_CATALOG};
use tauri::Manager;

async fn start(app: &tauri::AppHandle) -> anyhow::Result<ServerHandle> {
    let state_dir = app.path().app_data_dir()?;
    start_loopback_server(DEFAULT_PORT, state_dir, BUNDLED_CATALOG).await
}
```

- 将返回的 `ServerHandle` 存在应用状态里。默认端口常量为 8765；传入 0 时由系统分配临时端口，用 `handle.port()` 取回。只绑定 IPv4 `127.0.0.1`，端口冲突会返回错误，不会改为对外监听。
- 宿主退出前务必 `handle.shutdown().await?`，处理“未能确认释放”而非假设已停止计费。丢弃句柄只发送异步停机请求。移动 OS 暂停、断网或强杀进程时，本机看门狗无法保证执行；显式释放优先，必要时从 Google 账户核实运行状态。
- REST 与 WS 无新增登录字段，也不提供通用 SSH 或裸文件读写路由。来源校验防浏览器跨站访问，但同机其他原生应用能伪造 Host/Origin。若设备中有不可信进程，请不要开放裸本地控制端口；通过 `service::Service` + `api::router(service.clone())` 在应用内调用，或在宿主侧加能力隔离并在退出时等待 `service.shutdown()`。SSH 转发的本地端口同样需要本机安全边界。仅信任自己的配方及 API 图。
- 契约原文位于 [contracts](contracts/)，有 21 个 HTTP 操作、19 条路径和 `/ws/events`。在连接期间每 2 秒一次遥测；只有文本 `heartbeat`、有效操作或执行中的任务续期，默认闲置 30 分钟释放，不要用固定后台心跳阻止闲置释放。OpenAPI 对校验接口本身约定 200 + 报告；部署/切换未通过闸门为 409 + 直接的 VerifyReport。异步下载此前已返回 202，完成或出错后必经校验，后续状态看 WS/重新查询，不能将已发出的 202 改成 409。

## 桌面与 Android

- 桌面：默认从状态目录的 `google-oauth-client.json` 或 `BETTERCOLAB_GOOGLE_OAUTH_CONFIG` 载入已注册且有权申请相关 scope 的桌面客户端配置（顶层 `installed`）。系统浏览器仅用于 Google 的授权同意，回调在临时回环端口；无需打开 Colab 编辑器。默认仅会话内存保存令牌，不写明文凭据。如需跨重启登录，用 `start_with_platform(port, state_dir, catalog_json, Arc::new(...))` 注入实现 `transport::OAuthPlatform` 的宿主密钥链和浏览器适配。
- Android：使用同一个 `start_with_platform` 注入宿主的系统浏览器、Google 原生授权和安全存储。实现 `uses_native_grants()` 与 `native_grant(interactive)` 接入用户允许的 Google Identity 授权，或在 Google 确实允许所注册回调的情形下实现 `redirect_uri()` 和 `receive_redirect()`。不能把桌面 OAuth 冒充为手机 OAuth。未提供 Android 宿主授权时，三参数入口仍能启动，但不会擅自登录。宿主需要 INTERNET 权限；如走明文 HTTP 回环，只对回环使用最小例外，不全局禁用网络安全策略。
- 状态目录由宿主传入，必须是可写绝对路径；首次默认成品目录为其下的 `outputs`。通过 `PATCH /api/v1/config` 设置 `localOutputDir` 为桌面下载目录或 Android 可写目录。Android 的 `content://` 是 URI，不能假装成路径；受分区存储限制时先保存到应用专用目录，宿主收到 `job.completed` 后再导入 MediaStore/相册。这个 crate 本身不含 Android Activity、Kotlin 插件或发布相册权限。
- SFTP 拉回本地后按时间、模型、seed、唯一 ID 命名，并在 `bettercolab_meta` 发布 JSON。全局 `backupToDrive` 默认 false，单任务可关闭已启用的备份但不能绕过全局禁用；仅成品备份受此开关影响，权重始终走远端 Drive。备份失败不会删除已成功拉回的本地成品。

## 配方、工作流及付费边界

内嵌 5 份模型均为用户提供的 `template_needs_pin`。**不要仅修改状态标签**。校验源、用实际 40 位不可变提交替换引擎及插件 Git 引用、逐项固定直接与传递依赖、核实权重 URL、大小及可选 SHA-256 和模型授权，然后从宿主传入审核过的新 catalog 字符串。保留原模板，不会自动解析 main/latest。正式连接需现有账户、Colab 权限和可用 CU，无法保证配额、GPU 型号或抢卡成功；不要在没有授权的情况下发起真实试跑。

- 手机/桌面后端无 Python、OpenSSH、Git 或 pip 运行时依赖。Colab Linux 虚拟机仍必须具备 bash、Git、curl、coreutils、util-linux（flock、mountpoint、setsid）、procps、nvidia-smi 等，**远端模型引擎本身**（如 ComfyUI）使用远端 Python 环境；核心仅通过经过验证的私有通道发出锁定安装和控制命令，不在设备创建 Python/SSH 子进程，也不生成笔记本或暴露公网隧道。
- 远端安装保守使用精确版本且不自动解析传递依赖。权重下载时本地不转发文件数据，在已经挂载的 Drive 写 `.part`，严格核对后重命名。文件缺失、长度不一致、指定 SHA 不符、残留 `.part/.tmp/.aria2` 都不能进入部署或卸掉旧模型再发现缺失。仅补齐接口不重复下载已经通过校验的对象。
- ComfyUI 使用 API 格式工作流而非编辑器格式。路径：`<state_dir>/workflows/<modelId>/<variantId>/<engineCommit>/<taskId>.json`；参数引用 `$param.<key>`、`$file.<fileId>`、`$width`、`$height`。只有满足文件角色条件的 Wan / Qwen / FLUX 任务有内置候选图。MiniMax H3 示例仍需真实权重、兼容节点及可信工作流。custom / diffusers 需所选 commit 自带 `bettercolab-server` 和兼容的推理接口，详见 `src/deploy/`。
- OAuth 及 Google Runtime 原生协议会随官方实现变化，非稳定公共服务保证。没有真实授权、分配或推理时，离线通过不等于该模型已经可生成。

## 编译与审计

```sh
cargo test --locked
cargo test --locked --test contract_suite
cargo run --locked --example loopback
rustup target add aarch64-linux-android
sh scripts/audit-android.sh
```

- reqwest 0.12 关闭默认功能。直接启用名称为 `rustls-tls` 的便捷别名会把 `ring` 的 C 编译链拉回来，因此这里明确使用同一 WebPKI/rustls 后端的 `rustls-tls-webpki-roots-no-provider`，显式注入 [Graviola](https://github.com/ctz/graviola)。需要受支持的现代 x86_64 / aarch64 CPU；启动时按库的运行时 CPU 能力检测，不满足则明确返回错误。安装默认 TLS provider 只在宿主未指定默认 provider 时进行。Google 连接独立选择自己的验证器和根证书。
- 旧版 russh 存在已披露的分配问题；[0.66.2](https://docs.rs/crate/russh/0.66.2) 上游要求默认启用 C 后端。本交付保留此版本的协议代码，在包内显式收窄算法，使用上游原有 RustCrypto AES-256-CTR + HMAC-SHA2-ETM、Ed25519 与 Curve25519，无自行编写密码算法。见 [来源及校验和](vendor/russh/NOTICE)、[Apache 2.0](vendor/russh/LICENSE)、[具体修改](vendor/russh/bettercolab.patch)。只对受支持的服务器组合工作，不降级到弱算法或关闭主机密钥校验。
- Cargo.lock 可能同时列出**未启用**的可选依赖和其他平台依赖。审计请查看目标实际生效的 normal/build 依赖图。系统 ABI 的 Rust 绑定（如 libc、Windows 系统 API）不是要求额外安装或编译的 C 库。交叉构建 `.rlib` 不等于 NDK 链接 APK；宿主最终依赖图仍需复核 Cargo feature 统一带来的变化。

