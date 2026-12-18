# 2026-12-17 配方锁定审计：可复核的候选，不是真机认证

五个模型全部保留 `template_needs_pin`。该状态与已核实的文件元数据并不矛盾：没有实际 Colab GPU、推理产物和显存收据，不标记 `verified_for_gpu`。显存需求及推荐卡档仍是规划值，并非实测值。

## 已核实的内容

直接向 GitHub 提交 API、Hugging Face 的不可变版本 API 和文件端点查询，未登录、未启动算力、未下载大权重。7 个变体含 40 条记录；跨变体去重后为 33 个上游文件：

- 25 个 LFS 文件：固定版本文件清单提供真实内容字节数和 SHA-256；同时请求该版本的 resolve HEAD。不是读取 LFS 指针长度，也不是下载后本地重算。
- 8 个小型非 LFS 资源：从固定版本下载并核对字节数与 Git blob ID，再计算 SHA-256。目录不使用 CDN 临时签名 URL，不使用 `main`。
- 完整文件名、角色、下载链接、逐文件 SHA-256、确切大小和每组总和都在 `shared/recipes/catalog.v1.json`。两个相同内容有不同用途时，也不会把某个模型变体的缓存误报成另一个变体的结果。下表是**每组磁盘文件大小**，不是 VRAM，亦不含环境、输入或成品。

| 模型 / 来源（精确 revision） | 变体 | 文件数 | 字节数 |
| --- | --- | ---: | ---: |
| [MiniMax H3 · Comfy-Org](https://huggingface.co/Comfy-Org/MiniMax-H3/tree/4b53a35191437de05370da548e59aeabe2a5a09a) | int8 | 7 | 64,956,607,775 |
| 同上 | fp8 | 7 | 64,932,259,759 |
| [Wan 2.1 · Comfy-Org](https://huggingface.co/Comfy-Org/Wan-2.1/tree/d6258323e18f14c60d37899da97ca555f3118259) | 1.3b-bf16 | 3 | 9,827,826,743 |
| 同上 | 14b-fp8 | 3 | 21,279,328,135 |
| [Qwen Image 2.1 · Comfy-Org](https://huggingface.co/Comfy-Org/Qwen-Image-2.1/tree/aacf31a6d48e707f352ecba714cee0680da3479b) | int8 | 5 | 36,225,235,616 |
| [FLUX.1-dev · Comfy-Org](https://huggingface.co/Comfy-Org/Flux-1-Dev/tree/10cf201a3d49f7ff4de84d6a97d6a32cdfa8cb86) | fp8 | 1 | 17,246,524,772 |
| [CosyVoice2 · FunAudioLLM](https://huggingface.co/FunAudioLLM/CosyVoice2-0.5B/tree/eec1ae6c79877dbd9379285cf8789c9e0879293d) | fp16 | 14 | 4,073,955,371 |

### 引擎与包

四个视觉模型共用 [ComfyUI 精确提交](https://github.com/Comfy-Org/ComfyUI/commit/d54bc8caa78b93b53f1c04a6e807331fa6d2922d)。去除原模板中未经证实为 Comfy 节点的仓库/整本 notebook 安装，以及原占位短 SHA。CosyVoice2 固定于 [官方仓库精确提交](https://github.com/QwenAudio/CosyVoice/commit/06becc8476ae40d1cb9afe8143e7311e650a301c)，使用改名后的 canonical URL，避免禁用跳转的 Git 获取失败。

**四个 ComfyUI 配方有相同的 104 项精确包版本候选。** 测的是包解析，不是 CUDA 加载。以该 [requirements.txt](https://github.com/Comfy-Org/ComfyUI/blob/d54bc8caa78b93b53f1c04a6e807331fa6d2922d/requirements.txt) 为输入，另钉住同系列的 `torch==2.9.1+cu130`、`torchaudio==2.9.1+cu130`、`torchvision==0.24.1+cu130`。用 uv 0.13.15 的 pip compile，目标 CPython 3.12、Linux x86_64、manylinux glibc 2.35，`--only-binary :all:`，仅为上述三个包指定 explicit 源 `https://download.pytorch.org/whl/cu130`，其余全用 `https://pypi.org/simple`（包括 triton 3.5.1）。这与两内核按包组选择索引的逻辑一致；不能默认 PyTorch 索引和 PyPI 上同版本的任意 wheel 文件相同。按目录顺序将包列表每行一项、含尾部换行的 SHA-256：`6c2eefc1c5c51e8dc8ff9bd556b12d0b2ce35d14fcfdfce7cd4f61bff348568a`。不是逐 wheel 哈希锁、已安装虚拟环境或对其他 Python/驱动/GPU 的兼容承诺。

### 每个模型的边界

- **MiniMax H3**：不再引用猜测的 T5、DIT 和 audio codec 文件。两个变体各含 FL2VA 与 Ref2VA 主干、Qwen3-VL 编码器、视频/音频 VAE、相应 LoRA；参考[上游工作流目录的固定版本](https://github.com/Comfy-Org/workflow_templates/tree/1e877c8e3544b1e499fcaeb6c03bcc7778ee4d4a/templates)。FP8 是对主干的说明，并非所有文件均为 FP8。真机测试前仍需将受信任的对应任务 API 图与引擎绑定，不能把前端 workflow JSON 直接当成 API 提示词。
- **Wan**：修正根目录假链接为 `split_files/diffusion_models|text_encoders|vae/…`。只包含对应 T2V 主干，不宣称支持 I2V 或摄像机控制。建议首先在独立获准的测试配额上试 1.3B T2V。
- **Qwen Image 2.1**：官方重打包未证实旧版指定的 FP8 文件。使用真实 INT8 ConvRot 主干、Qwen3-VL 编码器、VAE，并纳入[上游图](https://github.com/Comfy-Org/workflow_templates/blob/1e877c8e3544b1e499fcaeb6c03bcc7778ee4d4a/templates/image_qwen_image_2_1_t2i.json)列出的图生图/文生图提示增强器。变体 ID 是 `int8`，不将旧的 `fp8` 目录自动迁移、删除或冒充已验证。 两端候选图改用 `TextEncodeQwenImage21`、缓存节点和参考图 latent；默认关闭上游的可选提示词增强，不代表实机验证。上游标为 Qwen Research License。
- **FLUX.1-dev**：官方说明将融合文件放 `models/checkpoints`，通过 Load Checkpoint 使用；不重复下载分立编码器、VAE，也不借用其他许可的模型来凑数。见[官方 repack 说明](https://huggingface.co/Comfy-Org/Flux-1-Dev/blob/10cf201a3d49f7ff4de84d6a97d6a32cdfa8cb86/README.md)。按上游非商业许可处理。
- **CosyVoice2**：补齐必需 YAML、ONNX、BlankEN 模型、词表及 tokenizer，保留 BlankEN 子目录。其包列表**仅为部分锚点，不是可安装的全量锁**。[上游 requirements](https://github.com/QwenAudio/CosyVoice/blob/06becc8476ae40d1cb9afe8143e7311e650a301c/requirements.txt) 的 Linux deepspeed 0.15.1 无可用二进制 wheel，和现有不编译源码的安装策略冲突；仅删掉失败的依赖不能证明可运行。需要单独受审计的推理子集或构建 wheel 及其锁，还要验证上游子模块、音频输入、说话人和实际输出。不要用未经授权的真实人物声音测试。

## 复核与发布门槛

文件元数据可独立复核：将每个不可变 `/resolve/<commit>/<path>` 拆成仓库、提交和路径，GET `https://huggingface.co/api/models/<repo>/revision/<commit>?blobs=true`，确认响应的 `sha`、该路径的 `size`；LFS 项同时核对 `lfs.size`、`lfs.sha256`。普通 Git 文件应计算**内容**的 SHA-256，而非将 Git blob ID/ETag 当成 SHA-256。每组大小重新求和，核对两个内核发布时打入的都是这个目录。2026-12-17 的元数据核验不需要账号、付费配额或下载大权重。

准备 GPU 验证时，先检查实际 VM 的驱动、Python 与网络/存储，不满足目标时先重锁依赖。准备好该任务准确的 API 图或原生适配器，再开始计费、部署、验证逐文件 SHA、生成、回传本地并校验真实成品。按具体模型/变体/任务/卡档保留收据；一项通过不能证明整个模型族通过。
