# BetterColab 后端架构与开发任务书（BACKEND_SPEC）

> **本文档是 BetterColab 后端（`apps/backend/`）的唯一工程规范。**
> 请后端实现者（包括协作 AI）**逐字遵守**本规范与 `shared/` 目录下的契约文件。任何擅自改变运行形态（例如改成让用户上传 `.ipynb` 到 Colab 网页执行）的实现均视为**验收失败**。

---

## 1. 五条绝对不可违反的工程红线

1. **【红线一】严禁输出 `.ipynb` 或要求用户手动操作 Colab 网页**
   - 必须通过本地 Python 进程直接调用 Google 官方 **`google-colab-cli`**（或等价官方 OAuth2 + Colab Runtime API）申请实例、挂载 Drive、通过 **SSH 本地端口转发（`-L`）** 建立本地与远端推理引擎的加密通道。
   - **Windows 原生 Sidecar 兼容授权**：由于官方 `google-colab-cli` 主要面向 Linux / macOS，在 Windows 原生 `.exe` sidecar 环境下，允许后端采用**纯 Python 直接实现官方 `google-colab-cli` / `colab-vscode` 的 OAuth2 + Colab Runtime API + Windows 原生 OpenSSH / WebSocket 本地端口转发协议**（也可按运行环境自动探测 WSL2 中的 `google-colab-cli`），**前提是依然严守零 `.ipynb`、零 Colab 网页手工点击、零公网隧道的红线**。
   - 严禁使用 `gradio.live`、`trycloudflare.com` 等公网临时隧道暴露推理端口。
   - 后端只监听本机回环地址 `127.0.0.1`（默认端口 `8765`，可通过 `--port` 覆盖），**不自建任何网页前端**。

2. **【红线二】严禁无版本锁定的 `git clone` 或无版本号 `pip install`**
   - 禁止在远端容器执行 `git clone <repo>` 后直接运行 `main` 分支，也禁止 `pip install -r requirements.txt` 放任上游破坏兼容。
   - 所有远端环境安装必须严格读取 `ModelManifest.pinnedEnv`：
     - 精确 `git checkout <engineCommit>`
     - 对每个 `customNodes[]` 精确 `git checkout <commit>`
     - 安装锁定的 `pythonPackages[]`（如 `torch==...`, `xformers==...`）
   - 若远端环境中已有组件 commit 不匹配，必须提示或按配方重新对齐到锁定 commit。

3. **【红线三】严禁跳过权重完整性校验（Manifest Gate 硬闸门）**
   - 状态机铁律：`DOWNLOADING` 完成后必须强制进入 `VERIFYING` 阶段。
   - `weight_verifier` 必须根据所选 `ModelVariant.files[]` 清单，在 Google Drive 实际存储路径逐个核对：
     1. 目标文件存在；
     2. 目录下不存在该文件对应的 `.part` / `.tmp` / `.aria2` 未完成残留文件；
     3. 实际字节大小 **严格等于** 清单中的 `sizeBytes`（`actualBytes === expectedBytes`）；
     4. （若配方提供了 `sha256` 且校验模式开启）核对 SHA256 摘要。
   - **只要有任意 1 个文件缺失、字节数差 1 字节、或有临时文件残留，状态机必须强行阻断进入 `DEPLOYING`**，返回 `409 Conflict` 及结构化缺失列表（同时通过 WebSocket 推送 `verify.result`），等待用户调用 `/api/v1/models/{id}/resume-missing` 进行**仅针对缺失/损坏文件的断点续传**。

4. **【红线四】成品必须默认自动回传本地 + 可选 Drive 备份**
   - 每个生成任务在远端完成推理后，后端必须第一时间通过 SSH/SFTP 或本地端口隧道把成品（视频/图片/音频）拉取并写入用户配置的 `localOutputDir`（文件名含时间戳、模型 ID、Seed，防止覆盖）。
   - 若用户配置 `backupToDrive == true`，同步复制一份到 `MyDrive/BetterColab/outputs/<modelId>/`；若为 `false`，不得占用用户 Drive 空间存成品。

5. **【红线五】100% 遵守 `shared/` 接口契约与事件格式**
   - REST 接口路径、请求体、响应字段严格对齐 `shared/schemas/openapi.yaml`。
   - WebSocket `/ws/events` 推送的事件结构严格对齐 `shared/schemas/ws-events.schema.json`。
   - 模型目录读取并校验 `shared/recipes/catalog.v1.json`（及用户扩展配方），严格符合 `shared/schemas/model-manifest.schema.json`。

---

## 2. 推荐技术栈与目录结构

- **语言与运行时**：Python 3.11+
- **Web 框架**：FastAPI + Uvicorn（启用 ASGI WebSocket）
- **数据校验**：Pydantic v2
- **Colab 控制**：`google-colab-cli`（封装子进程或 Python SDK 调用，统一捕获 stdout/stderr 实时转为 `log.entry` 事件）
- **HTTP/下载校验**：`httpx`, `websockets`, `huggingface_hub`（远端容器内执行带断点续传的下载脚本）
- **打包形态**：PyInstaller 单文件可执行程序，输出为 Tauri sidecar 约定文件名（例如 `bettercolab-backend-x86_64-pc-windows-msvc.exe`）

```text
apps/backend/
├── pyproject.toml
├── src/bettercolab_backend/
│   ├── main.py                 # FastAPI 入口、CORS(tauri://localhost / http://localhost:5173)、生命周期
│   ├── config.py               # 本地配置文件读写 (~/.bettercolab/config.json)
│   ├── models.py               # Pydantic 模型（严格对应 openapi.yaml 与 ws-events）
│   ├── ws_hub.py               # WebSocket 广播中心（节流 telemetry、实时日志、进度推送）
│   ├── auth.py                 # Google OAuth2 授权封装与脱敏账号状态
│   ├── colab_runtime.py        # google-colab-cli 实例申请、GPU 选择、断开释放、30m 闲置看门狗
│   ├── recipe_manager.py       # 加载 shared/recipes/catalog.v1.json 与本地自定义配方
│   ├── weight_verifier.py      # ★ 核心：逐文件 Drive 检查与严格清单闸门（Manifest Gate）
│   ├── downloader.py           # ★ 核心：远端容器内 aria2c/hf_hub 下载到 Drive + 仅补齐缺失文件
│   ├── deployer.py             # ★ 核心：6 阶段流水线编排 + 锁版本环境部署 + SSH 本地端口转发
│   ├── inference_engine.py     # 多模态适配器基类 + ComfyUI / 原生 Python 适配器 + 一键切模型卸载显存
│   └── gallery_manager.py      # 本地成品保存、Drive 可选备份、元数据 JSON sidecar 索引
└── tests/
    ├── test_weight_verifier.py # 严格校验闸门单测
    ├── test_deployer_gate.py   # 缺文件阻断与断点续传测试
    ├── test_idle_watchdog.py   # 闲置看门狗测试
    └── test_api_contract.py    # OpenAPI 路由与响应结构测试
```

---

## 3. 核心模块实现细则

### 3.1 `colab_runtime.py`（纯本地控制与选卡）
- 支持用户传入目标 GPU 类型：`T4` | `L4` | `A100_40G` | `A100_80G` | `H100` | `G4` | `AUTO`。
- 成功连接后启动后台异步采集协程（每 `2000ms` 采样一次远端 `nvidia-smi`、`/proc/meminfo`、`df -h /content/drive` 与 Colab CU 消耗状态），通过 WebSocket 推送 `telemetry.tick`。
- **闲置看门狗（Idle Watchdog）**：
  - 记录最后一次活跃操作（启动推理任务、手动部署、下载、或前端显式续期 heartbeat）。
  - 每次 `telemetry.tick` 计算 `idleRemainingSeconds = idleTimeoutMinutes * 60 - elapsedIdle`。
  - 归零时自动执行 `disconnect()` 释放 Colab 实例并推送一条 `WARN` 级 `log.entry`，防止空烧用户算力额度。

### 3.2 `weight_verifier.py`（绝对拦截的 Manifest Gate）
执行一次远端/Drive 扫描脚本，对当前选中 `variantId` 的 `files[]` 逐条生成 `FileVerifyItem`：
- `status` 取值：
  - `verified`：目标文件存在 + 无 `.part`/`.tmp` + `actualBytes == sizeBytes`
  - `missing`：目标文件不存在
  - `size_mismatch`：存在但 `actualBytes != sizeBytes`（可能是半截文件）
  - `partial_residual`：存在同名 `.part` / `.tmp` / `.aria2` 残留文件
  - `hash_mismatch`：大小一致但 `sha256` 不符
- 汇总字段 `passed = all(item.status == "verified" for item in items)`。
- **闸门调用点**：`/api/v1/deploy/start` 和 `/api/v1/models/{id}/switch` 在进入环境安装或加载模型前，**必须内部同步再跑一次 `verify()`**；只要 `passed == False`，立即终止并报错，绝不允许靠前端传参绕过。

### 3.3 `downloader.py`（高速云端直下 + 仅补齐缺失）
- 所有下载命令在 **Colab 远端容器内执行**，直接写入挂载好的 Google Drive 路径（例如 `/content/drive/MyDrive/BetterColab/models/<modelId>/<variantId>/`），**不经过用户本地网络**。
- 下载先写 `<filename>.part`，下载完成后先检查字节大小，一致再原子 `mv` 重命名为 `<filename>`。
- `/api/v1/models/{id}/resume-missing` 只把 `status != "verified"` 的文件加入下载队列（若旧文件损坏则先清理再续传），已 `verified` 的文件直接跳过。
- 每 `500ms` 上报一次 `download.progress`（含当前文件、单文件进度、总进度、下载速度 `speedMbps`、ETA）。

### 3.4 `inference_engine.py`（多模态切换与显存释放）
- 实现抽象基类 `EngineAdapter`：
  - `load_model(manifest, variant)`
  - `unload_current()`（必须调用引擎释放接口如 ComfyUI `/free` `unload_models: true` + `torch.cuda.empty_cache()`，确认显存回落）
  - `submit_job(task_id, params)`
  - `cancel_job(job_id)`
- 当调用 `/api/v1/models/{id}/switch`：
  1. 先校验目标模型权重是否 `verified`；
  2. 若已有正在运行的其他模型，先执行 `unload_current()` 释放显存；
  3. 再按新模型配方校验/启动对应推理配置，广播 `model.switched`。

### 3.5 `gallery_manager.py`（本地回传与可选 Drive 备份）
- 任务完成后生成本地记录并写入 `<localOutputDir>/bettercolab_meta/<jobId>.json`（保存提示词、模型 ID、变体 ID、锁定的 `recipeVersion`、参数、本地文件路径、是否已备份到 Drive）。
- 如果 `backupToDrive == true`，同步拷贝至 `/content/drive/MyDrive/BetterColab/outputs/<modelId>/` 并更新 `driveBackupPath`。

---

## 4. 打包 Tauri Sidecar 规范

为了最终能打进用户双击即用的独立 `BetterColab.exe`，后端打包命令约定如下（Windows x64）：

```powershell
cd apps/backend
pyinstaller --onefile --name bettercolab-backend-x86_64-pc-windows-msvc `
  --hidden-import uvicorn.logging `
  --hidden-import uvicorn.loops.auto `
  --hidden-import uvicorn.protocols.http.auto `
  --hidden-import uvicorn.protocols.websockets.auto `
  src/bettercolab_backend/main.py
```

将生成的 `.exe` 放入 `apps/desktop/src-tauri/binaries/` 后，Tauri v2 主程序启动时即可自动拉起本地后端并在退出时优雅关闭子进程。

---

## 5. 必过 Pytest 验收测试清单（交付标准）

提交后端代码前，以下 **12 项自动化测试必须全部通过**（可使用 mock 的远端执行器/SSH 通道在本地 CI 跑通，同时提供真实 Colab 集成测试脚本）：

1. `test_no_ipynb_generation`：全代码库不存在生成或导出 `.ipynb` 的逻辑，服务仅暴露 `127.0.0.1` HTTP/WS。
2. `test_recipe_pins_commits`：`deployer` 生成的安装脚本必须包含精确 commit checkout，禁止无版本号安装。
3. `test_verify_passes_exact_bytes`：所有文件存在、字节完全一致且无 `.part` 文件时，`passed == True`。
4. `test_verify_blocks_missing_file`：缺少任意 1 个文件时，`passed == False` 且 `/deploy/start` 返回 `409`。
5. `test_verify_blocks_one_byte_short`：某文件仅少 1 个字节时，判定 `size_mismatch` 并阻断部署。
6. `test_verify_blocks_part_residual`：目标文件已存在但同目录残留 `.part` 文件时，判定 `partial_residual` 并阻断部署。
7. `test_resume_only_downloads_missing`：调用 `/resume-missing` 时，已通过校验的文件不被重复下载，仅下载缺失/损坏项。
8. `test_idle_watchdog_releases_instance`：超过 `idleTimeoutMinutes` 无活动时，自动调用释放实例并写日志。
9. `test_model_switch_unloads_vram_first`：从模型 A 切换到模型 B 时，必须先执行显存释放再加载模型 B，且对未校验的模型 B 拒绝切换。
10. `test_job_downloads_to_local_dir`：生成完成后成品必须落盘到 `localOutputDir`。
11. `test_job_optional_drive_backup`：`backupToDrive=true` 时同时写入 Drive 备份；`false` 时不写 Drive。
12. `test_ws_events_match_schema`：推送的所有 WebSocket 消息均可通过 `shared/schemas/ws-events.schema.json` 校验。
