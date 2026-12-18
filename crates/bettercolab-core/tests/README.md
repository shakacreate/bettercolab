# 离线验收边界

在 `crates/bettercolab-core/` 运行：

```sh
cargo test --locked --test contract_suite
cargo test --locked
sh scripts/audit-android.sh
```

安装过依赖且缓存齐全时可设 `CARGO_NET_OFFLINE=true`。最后一项需要先安装 Rust 的 `aarch64-linux-android` 标准库。脚本只构建供其他 Rust 工程链接的库，不生成或签名 APK，也不代表真机运行。

## 第 4 节的 12 个同名测试

- **入口与版本**：调用公开的 `start_loopback_server`，检查真实监听地址、全部 GET、目录内容、非法 Origin/Host 和关闭；检查生成的远端安装计划中的两类 Git 提交及每个依赖版本，拒绝浮动版本。
- **闸门**：把模拟的 SSH 文件探测行交给生产解析器，检查正确长度、缺失、少／多一个字节、错误哈希以及零字节在内的三种残留。单独请求 verify 时 HTTP 200 返回实际报告；校验失败，部署与切换均需 HTTP 409，正文是未包裹的 VerifyReport。
- **续传**：检查发送的命令只包含损坏或缺失的文件，断点续传标志、临时文件校验及同目录重命名存在，并检查传输前、后均实际发起探测。并未向互联网下载模型。
- **看门狗**：用 Tokio 模拟时钟检查 2 秒采样、30 分钟默认时限、显式 heartbeat 延期、只释放一次以及配置更改后的到期释放。
- **切换**：旧模型已激活时，目标文件不全不会卸载旧模型；通过后检查验证、释放显存、安装、转发的调用顺序，不声称测量了实际 GPU 显存。
- **回传与备份**：模拟 SSH/SFTP 返回内容，生产逻辑写入真实临时目录，核对中文路径、名称防覆盖、元数据、画廊、全局开关和单任务否决。未操作真实 Android 相册或 Drive。
- **WS**：对回环地址进行真实 WebSocket 升级，发送文本 heartbeat；触发成功及失败流程，对收到的九类事件逐一按附件 JSON Schema（包括日期格式）校验。REST 断言读取附件 OpenAPI，额外拒绝固定字段对象的未知字段。

## 模拟范围

`support/mod.rs` 在进程内注入固定的授权、实例状态、推理、隧道与远端文件响应，不启动真实 GPU。测试配方与权重大小是仅存在内存的微型夹具，不修改交付目录中的任何模板，也不是 GPU 验证凭证。真实端点组装、状态机和生产数据校验由测试调用。Google 协议另有 `src/transport/google_mock.rs` 以回环 HTTP 验证请求序列及拒绝/应答不明场景；不能替代真实账户和服务端联调。

## Android 依赖检查

检查 `cargo tree --target aarch64-linux-android -e normal,build` 的**实际启用图**，而非对通用锁文件按字符串搜索。Rust 的系统 ABI 绑定（例如 `libc`）不是随项目交叉编译的第三方 C 依赖；脚本拒绝已知原生 TLS/SSH 库及其构建链。此检查并非无限制的第三方源码证明。
