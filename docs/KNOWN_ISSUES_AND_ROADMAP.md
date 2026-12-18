# BetterColab 实机问题记录与下版修复路线图

> 记录自 2026-12-17 ~ 2026-12-18 Windows 实机安装、环境搭建与联调过程，供后续版本集中修理与回归验证。

---

## P0（高优先级：直接影响首次打开体验）

### 1. 动态回环端口与旧版残留后端防抢占
- **实机现象**：旧便携版 `bettercolab-backend.exe` 残留在后台并占死默认端口 `8765`；用户安装并启动新版 [bettercolab.exe](../apps/desktop/src-tauri/src/lib.rs) 后，新版后端无法绑定 `8765`，前端却直接连上了仍在监听 `8765` 的旧版后端，导致接口结构不匹配并反复弹出旧版 `503` 错误。
- **下版修复方案**：
  1. Tauri 桌面端启动内置或 sidecar 后端时，优先尝试分配随机可用回环端口（或通过进程专属实例令牌 + `--port <空闲端口>` 启动），并将实际监听 URL 通过 `get_default_backend_url` 下发给前端；
  2. 前端连接 `/api/v1/health` 时增加构建指纹 / 协议能力校验，若探测到非本实例的旧端口残留服务，明确提示用户一键清理旧进程或自动启用隔离新端口，绝不静默混连旧后端。

### 2. `RuntimeError` 返回空响应体 `503` 与 `provider.py` 掩盖 Google 真实拒分配原因（已在源码修复 ✅）
- **实机现象**：
  1. [main.py](../apps/backend/src/bettercolab_backend/main.py#L191-L194) 中的 `handle_runtime_error` 原先只返回空 `503`，前端看不到具体中文原因；
  2. [provider.py](../apps/backend/src/bettercolab_backend/provider.py#L202-L210) 在申请 GPU 失败后做 UUID 复核时吞掉了 `POST /tun/m/assign` 的真实异常，只提示「实例分配结果未知」，导致用户不知道是因为配额不足、风控还是所选 A100 无卡。
- **修复状态**：已在源码中把 `handle_runtime_error` 改为返回脱敏中文 JSON `{"detail": ...}`，并在 `provider.py` 复核失败时保留原始 Google 错误原因（待打包发布生效）。

### 3. `error` 态 UI 死锁与红色横幅缺少「一键连卡并配齐环境」（已在源码修复 ✅）
- **实机现象**：连接 Colab 失败进入 `colab.state === 'error'` 后，侧边栏算力卡仍显示「云端实例未连接 / 本地一键连接显卡」，但再点连接会一直被后端拦截为「请先断开上一次 Colab 会话，再连接」，界面没有提供重置按钮形成死锁；同时创作台上方红色横幅只能打开清单抽屉，不能直接像 EasyColab/笔记本一样自动连卡 + 补齐权重 + 部署环境。
- **修复状态**：
  1. [ComputeStatusCard.tsx](../apps/desktop/src/components/layout/ComputeStatusCard.tsx) 在 `error` 态展示「上次连接异常（需重置）」并提供红色「断开并重置上次会话」按钮；
  2. [StudioPage.tsx](../apps/desktop/src/pages/StudioPage.tsx) 与 [AppContext.tsx](../apps/desktop/src/store/AppContext.tsx) 新增 `autoConnectAndPrepare`：红色横幅支持「一键连卡并配齐环境」（自动清异常 -> 连卡 -> 校验 Drive -> 缺文件自动云端补齐并在校验 100% 通过后自动启动 6 阶段部署）；`startDownload` 在未连卡时也会自动先连卡再下载。

### 4. 顶部导航栏折行与「录屏打码（马赛克）」快捷开关不明显（已在源码修复 ✅）
- **实机现象**：1400px 窄窗下 `TopHeader` 的模型名与 `文生视频`/`图生视频` 按钮被挤成两行；同时隐私打码按钮只藏在左下角算力卡标题行，用户找不到快捷马赛克开关。
- **修复状态**：已在 [TopHeader.tsx](../apps/desktop/src/components/layout/TopHeader.tsx) 全局补全 `whitespace-nowrap shrink-0` 防止中文折行，并在顶栏右侧与 [SettingsModal.tsx](../apps/desktop/src/components/settings/SettingsModal.tsx) 中新增醒目的「录屏打码 / 已打码」快捷开关（待打包发布生效）。

### 5. 对标 EasyColab 与 Colab 优秀笔记本项目的体验待补项（下个版本重点推进）
- 借鉴 `EasyColab`、`MiniMax_H3_Qwen2.1_ComfyUI_Colab.ipynb`、`AEI` 与 `kuhung` 低显存分拆思路：
  1. **一次点击自动跑通前两轮核心闭环**：选好模型与卡档后，减少弹窗来回跳转，明确展示「连接算力卡 -> 授权/挂载 Drive -> 云端补齐权重 -> 锁版本安装环境 -> 启动推理服务 -> 回传本地」的连续进度与每一步清晰报错/一键重试；
  2. **选卡失败智能降级建议**（不自动偷换卡）：当所选 A100/H100 返回配额或无卡时，弹窗直接提示切换同账号当前更容易抢到的 L4 / T4 并高亮推荐兼容量化版本（如 Wan 1.3B / INT8）；
  3. **已发现的 `gcloud init` 黑窗引导**：已在 [GoogleAccount.tsx](../apps/desktop/src/components/auth/GoogleAccount.tsx) 与 [OnboardingModal.tsx](../apps/desktop/src/components/onboarding/OnboardingModal.tsx) 补充 `(Y/n)?` 选 `y` 与项目列表选 `1` 指引。

---

## P1（中优先级：降低新手装机与首次真机联调门槛）

### 3. Google Cloud CLI (`gcloud`) 安装半途超时识别与原地一键补装引导
- **实机现象**：Windows 上运行 `GoogleCloudSDKInstaller.exe` 时，95% 文件已解压到 `%LOCALAPPDATA%\Google\Cloud SDK\google-cloud-sdk`，但在从 `dl.google.com` 下载 `[core-win]` 组件时因默认 60 秒读超时失败，导致目录存在却缺少 `bin\gcloud.cmd`，软件仅笼统提示「未检测到 Google Cloud CLI」。
- **下版修复方案**：
  1. 后端 `adc.py` 与 `/api/v1/auth/status` 区分三种状态：`installed`（完整可用）、`partial_install`（检测到 `install.bat` 但缺少 `bin\gcloud.cmd`）与 `missing`（未安装）；
  2. 前端账号向导在检测到 `partial_install` 时，直接展示「检测到上次安装只差最后一步（可能因网络超时中断）」，并提供带 `CLOUDSDK_CORE_HTTP_TIMEOUT=300`（以及已配置出站代理注入）的一键原地补装命令或自动补装触发按钮，避免用户重复下载整个安装包。

### 4. 真实 Google Colab GPU 全链路实机验证与配方状态升级
- **现状**：[catalog.v1.json](../shared/recipes/catalog.v1.json) 中 5 个多模态模型模板已锁定候选提交 SHA 与文件字节/SHA-256，当前均仍标记为 `template_needs_pin`。
- **下版验证方案**：
  - 在真实已绑定 Google Colab 账号与可用 GPU 实例上，先以 `Wan 2.1 (1.3B)` / `FLUX.1-dev` 跑通「选卡连接 -> Drive 授权与直下 -> Manifest 强校验 -> 6 阶段锁版本部署 -> 推理生成 -> 本地回传校验 -> 释放实例」，确认产出无误后再逐个升级为 `verified_for_gpu`。

### 5. 软件内自动检测 GitHub Releases 新版本并推送更新提醒（下个版本规划）
- **需求**：软件启动时自动检查 GitHub 仓库是否有新版本发布，并在应用内直接向用户推送更新提示与一键更新/下载入口，无需每次手动翻网页或重下整包。
- **实现方案**：
  1. **V1 轻量检测与提醒（零密钥、可快速落地）**：
     - 在桌面端打包时注入构建标识（`BETTERCOLAB_BUILD_SHA` / 语义版本号 / 构建时间）；
     - 启动后及「设置 -> 检查更新」由本地后端（自动复用软件出站代理）请求 `GET https://api.github.com/repos/shakacreate/bettercolab/releases/latest`（带 5s 超时与静态兜底，离线失败静默不打扰）；
     - 若远端 `BetterColab-Windows-Setup.exe` 更新时间/版本高于当前构建，在顶部导航栏与 Toast 推送非侵入式横幅「发现 BetterColab 新版本」，展示本次更新日志并提供「一键下载新版安装器」直达按钮。
  2. **V2 签名静默热更新（正式对外开源版）**：
     - 接入 Tauri v2 官方 `tauri-plugin-updater`，在 GitHub Actions 用 Ed25519 私钥为安装器签名并随 Release 生成 `latest.json`；
     - 客户端校验签名无误后支持后台下载、点「重启并更新」自动覆盖重启。

---

## P2（后续迭代）

### 5. Android 手机端后续调优与正式签名配置
- **现状**：Android APK 已跑通云端构建并直传 GitHub Releases（已接入 `tauri-plugin-bettercolab-google-auth`），但正式 Google 登录依赖固定发布签名与 Google Cloud 控制台注册包名（`dev.bettercolab.desktop`）及 SHA-1 指纹。
- **后续计划**：待 Windows 桌面端日常流程完全稳定后，再集中配置 GitHub Secrets 中的固定 Android Keystore、完成包名/指纹注册与真机测试。

### 6. EasyColab 多维度提示词拆分与 MiniMax H3 官方工作流接入
- **后续计划**：在单场景首版 `.exe` 稳定运行后，参考 EasyColab 首尾帧过渡面板设计，为工作台补充拆分的「场景画面」「镜头运动」「环境音与台词」「背景配乐」「首尾过渡描述」等多维提示词输入框，并结合 ComfyUI 官方 `comfy_extras/nodes_minimax_h3.py` 补全 `MiniMax H3` 的文生视频、图生视频、首尾帧过渡与角色参考完整推理图。

---

## 附录：Windows 本机开发/编译环境备忘（2026-12-18）
- 本机已安装 **Visual Studio 2022 Build Tools（含 VCTools）** 与 **`rustc 1.100.1` (`x86_64-pc-windows-msvc`)**。
- **避坑记录**：在 Windows PowerShell 中使用 `winget install -e --id Rustlang.Rustup`（尤其配合环境变量镜像时）可能被 `winget` 吞掉具体错误信息并报 `Installer failed with exit code: 1`；推荐直接下载官方 `https://win.rustup.rs/x86_64` 并在命令行执行 `rustup-init.exe -y` 安装稳定版工具链。
