# BetterColab

在 Windows 上写提示词、选模型、看成片，把需要 GPU 的工作交给 Google Colab。

BetterColab 把连接算力、下载权重、部署模型和取回作品放进一个桌面应用。你可以直接用表单生成图片、视频和音频，也可以打开原生 ComfyUI，自己搭工作流。日常使用无需手动运行 Notebook 单元格。

**1.4.0 预览版** · [首次授权](docs/GOOGLE_AUTH.md) · [模型清单](shared/recipes/catalog.v1.json) · [已发布版本](https://github.com/shakacreate/bettercolab/releases)

> 连接实例后可能持续消耗 Colab 计算单元（CU）。用完请点击「断开并释放实例」，并在 [Colab 管理会话](https://colab.research.google.com/#manage-sessions) 中确认。关闭窗口或浏览器标签页不代表实例已经释放。

## 两种创作方式

| 你想做什么 | 选择 | 使用方式 |
| --- | --- | --- |
| 写下提示词，快速试几版效果 | Easy 创作台 | 选择模型和任务，设置画幅、时长、步数与种子，批量排队，在画廊对比作品。 |
| 自己接节点、调整采样流程 | 专业模式 | 在浏览器打开云端实例上的原生 ComfyUI。面板通过本地 SSH 端口转发访问。 |

当前目录有 10 款模型配方，包括 MiniMax H3、Wan 2.1、Wan 2.2、Qwen-Image、FLUX、CosyVoice 和 ACE-Step 系列。不同模型的显存要求、许可和可用任务各不相同，详见[配方清单](shared/recipes/catalog.v1.json)。列入目录不代表已经完成真机验证。

## 第一次生成

1. **绑定 Google 账号。** 推荐安装 [Google Cloud CLI](https://cloud.google.com/sdk/docs/install)，重新打开 BetterColab，按向导完成浏览器授权。绑定账号本身不会申请 GPU。
2. **选择模型与算力。** 先看配方的显存要求，再连接 Colab，按提示挂载 Google Drive。实际可用 GPU 和费率由 Google 决定。
3. **选择权重来源。** 默认从 Google Drive 加载。Easy 图片和视频任务也可从 Hugging Face 直拉到实例 SSD。应用会核对配方文件，缺失或校验未通过时会阻止加载。
4. **生成并取回。** 在创作台输入提示词，确认本地保存位置，按需勾选「优先保存至 Drive」。生成完成后，到作品画廊检查文件能否正常打开。
5. **释放实例。** 确认没有待取回作品后手动释放，也可以提前设置队列完成后释放或闲置释放。

## 模型和作品存在哪里？

权重来源与成品备份可以分别设置。比如，你可以从 Hugging Face 下载模型，同时把成片保存到 Drive。

| 内容 | 默认或可选位置 | 释放实例后 |
| --- | --- | --- |
| Drive 模型权重 | 我的云端硬盘 / BetterColab / models | 可在下次挂载后复用 |
| Hugging Face 直拉权重 | 实例 SSD 上的 /content/BetterColab/fast-models | 需要重新下载 |
| 本地作品 | 创作台显示的实际保存目录 | 保留在本机 |
| Easy 成品备份 | 我的云端硬盘 / BetterColab / outputs / 模型 ID | 已完成同步的文件保留 |
| 专业模式开启 Drive 输出时 | 我的云端硬盘 / BetterColab / outputs / ComfyUI | 已完成同步的文件保留 |

## 1.4.0 改了什么？

- **修复生成刚开始就报 HTTP 400 的问题。** Easy 现在按 ComfyUI 要求提交标准 UUID，并更新了视频编码参数。工作流校验失败时，队列会尽量显示出错的节点和参数。
- **让云端跟进生成任务。** Easy 的 ComfyUI 任务由实例内的独立进程提交和跟踪。开启备份后，云端进程还会保存作品、校验文件大小和 SHA-256，并写入回执。
- **断线后先核对原任务。** 如果提交回包丢失，客户端会按原编号查询。状态仍不明确时会暂停后续排程，避免重复生成。

遇到「待核对」时，请先保留原实例，用原账号重新绑定并检查回执和画廊，避免反复点击生成。云端保存需要实例、引擎与 Drive 挂载持续可用。部分素材上传、进度显示和本地回传仍使用 SSH。

## 验证范围与已知问题

- 后端 394 项测试、Rust 5 项测试、7 组模拟界面测试通过。
- 使用安装版后端模块和本地模拟服务，验证了 Wan 2.1 单次提交、视频参数、文件回传、校验和画廊索引。真实 GPU 出片、断网期间的 Drive 同步和大文件续传仍待验证。
- Windows 安装版在两次隔离测试中出现关闭超时。退出后请留意后台进程，并单独确认云端计费状态。

## 开发与构建

桌面端使用 Tauri 2、React 和 TypeScript，本地后端使用 Python 与 FastAPI。后端仅监听本机回环地址。开发环境建议使用 Python 3.12、Node.js、Rust 和 Windows C++ 构建工具。

在仓库根目录使用 PowerShell 运行以下命令。

~~~powershell
cd apps/backend
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[test,build]"
.\.venv\Scripts\python.exe -m pytest -q -rs
.\scripts\build-sidecar.ps1 -Python "$PWD\.venv\Scripts\python.exe" -CopyToTauri

cd ../desktop
npm ci
npm run build
cargo test --manifest-path src-tauri/Cargo.toml --lib --locked
npm run tauri -- build --config src-tauri/tauri.release.conf.json
~~~

[后端设计](docs/BACKEND_SPEC.md) · [REST API](shared/schemas/openapi.yaml) · [WebSocket 事件](shared/schemas/ws-events.schema.json) · [模型配方规范](shared/schemas/model-manifest.schema.json)

BetterColab 是独立项目。使用前请确认你有权使用相应模型与素材，并遵守 Google Colab 的使用条款和模型许可。
