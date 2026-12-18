# BetterColab

**BetterColab** 是一个开源、纯本地原生控制的 **Google Colab 多模态 AI 创作工作台**（Windows 独立 `.exe` 桌面软件）。

它把「抢卡连接 → 云端拉取权重到 Google Drive → 严格清单校验 → 锁定版本一键部署 → 本地创作与成品回传」封装进一套清爽、大字号、零黑盒的桌面界面中——**无需手动打开 Colab 网页运行 `.ipynb` 单元格，无需忍受满屏 ComfyUI 节点，更拒绝权重没下齐就强行启动的静默翻车。**

---

## v1.0.0 实测范围与注意事项（必读）

- **已实机完整验收的模型**：首个正式版（`v1.0.0`）目前仅在真实 Windows + Google Colab（NVIDIA L4）环境中完整端到端实测并验收了 **`MiniMax H3 (INT8)`**（720p 音画同步视频生成、本地自动回传与成片内嵌预览）。
- **尚未完成真机全链路回归的模型**：目录中的其余模型（`Wan 2.1`、`Qwen Image 2.1`、`FLUX.1-dev`、`CosyVoice 2`）目前仅完成了配置锁定与部分阶段联调或离线测试，尚未在真机完成全链路回归测试。
- **已实机测试的连接与登录方式**：目前**仅实机测试了推荐的「Google Cloud CLI（ADC）」连接方式**；其他登录/连接方式（如自定义 OAuth 桌面客户端或移动端接入）尚未完成实机验证，建议初次使用时按软件内向导选择推荐的 CLI 方式。

---

## 核心特性

1. **纯本地原生控制，告别 Colab 网页与公开隧道**
   - 桌面可用官方 Google CLI 的 ADC 授权方式，后端通过 Colab 连接、Drive 挂载与本地 SSH 转发控制实例。首次绑定、代理和 Android 注册要求见[Google 授权说明](docs/GOOGLE_AUTH.md)。
2. **版本锁定配方（Pinned Recipe）**
   - 使用 `shared/recipes/catalog.v1.json` 记录精确引擎提交、权重修订、字节数与 SHA-256。当前仍是候选配方，不等于通过 GPU 实测；见[配方锁定审计](docs/RECIPE_PIN_AUDIT.md)。
3. **严格清单校验闸门（Manifest Gate）**
   - 彻底根治“模型没下齐就进入部署”。在进入部署前，逐文件检查 Google Drive 上的实际文件：**是否存在 + 精确字节大小一致 + 无 `.part`/`.tmp` 残留**。哪怕缺失 1 个文件或差 1 字节，强制阻断进入部署阶段，并提供**仅断点续传缺失文件**。
4. **打开即创作 + 顶部一键切换模型 + 侧边栏算力守护**
   - 打开第一眼直达默认选中的模型创作台；顶部一键跨模态切换视频/图像/音频模型（自动卸载旧显存）；左侧栏实时展示 GPU 显存趋势、Drive 空间、剩余 CU 消耗速率、30 分钟闲置看门狗及一键隐私打码。
5. **默认自动回传本地 + 可选 Drive 备份**
   - 云端生成完成的视频、图像与音频自动回传保存到用户指定的本地目录，同时支持按需同步备份至 `MyDrive/BetterColab/outputs/`。
6. **清爽浅色大字体 UI + 4 步新手引导**
   - 彻底告别蚂蚁字，全局 `14px–15px` 基准字号与等宽数字；内置 4 步新手引导（第 4 步按“我想做什么任务”给新手精准推荐对应模型）。V1 专注清爽浅色工具风，Design Tokens 已为 V2 深色与跟随系统主题预留。

---

## Monorepo 目录结构

```text
bettercolab/
├── README.md                          # 项目总览与开发指南
├── docs/
│   ├── DESIGN.md                      # 完整产品与 UI/UX 设计文档
│   └── BACKEND_SPEC.md                # 后端架构与接口契约规范
├── shared/
│   ├── schemas/
│   │   ├── model-manifest.schema.json # 多模态模型配方 JSON Schema
│   │   ├── openapi.yaml               # REST API 唯一接口契约
│   │   └── ws-events.schema.json      # WebSocket 实时事件协议
│   └── recipes/
│       └── catalog.v1.json            # 首批 5 个多模态锁版本模型配方
└── apps/
    ├── desktop/                       # Tauri v2 + React + TS + Tailwind 桌面前端
    │   ├── src/                       # 前端工程（内置高仿真 Mock 演示模式）
    │   └── src-tauri/                 # Tauri v2 原生壳与 sidecar 配置
    └── backend/                       # Python FastAPI 本地后端（待按 BACKEND_SPEC.md 实现）
```

---

## 前后端协同开发指引

后端开发请**严格阅读并遵守**：
1. [后端开发任务书 docs/BACKEND_SPEC.md](docs/BACKEND_SPEC.md)
2. [REST 接口契约 shared/schemas/openapi.yaml](shared/schemas/openapi.yaml)
3. [WebSocket 实时事件协议 shared/schemas/ws-events.schema.json](shared/schemas/ws-events.schema.json)
4. [模型配方 Schema shared/schemas/model-manifest.schema.json](shared/schemas/model-manifest.schema.json)

前端默认内置 **Mock 演示模式**，可在无后端时体验全部界面、权重校验闸门、断点续传、切模型与本地生成流；当 `apps/backend` 按契约启动在 `http://127.0.0.1:8765` 后，只需在右上角「设置」中切换为「连接本地 FastAPI 后端」即可无缝联调。

---

## 本地运行前端与打包独立 `.exe`

> 环境要求：Node.js LTS（含 npm/pnpm）、Rust 工具链（用于 Tauri v2 打包 `.exe`）。

### 1. 开发期启动前端（浏览器或桌面窗口）

```bash
cd apps/desktop
npm install
# 仅启动浏览器预览（含完整 Mock 演示模式）
npm run dev

# 启动 Tauri 桌面窗口
npm run tauri dev
```

### 2. 打包 Windows 独立 `.exe`

```bash
# 先将后端打包为 Tauri sidecar 放在 apps/desktop/src-tauri/binaries/
# （详见 docs/BACKEND_SPEC.md 的 PyInstaller 打包命令）

cd apps/desktop
npm run tauri build
```
