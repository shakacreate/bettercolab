"""导入只有静态节点、已锁定权重和显式选择的媒体输入的 Comfy API 图。"""
import hashlib
import json
import math
import re
from pathlib import Path

from .recipe_manager import _atom, _PIN, is_safe_model_id


_LOADERS = {
    "CheckpointLoaderSimple": {"ckpt_name": "checkpoint"},
    "CLIPLoader": {"clip_name": "text_encoder"},
    "DualCLIPLoader": {"clip_name1": "text_encoder", "clip_name2": "text_encoder"},
    "UNETLoader": {"unet_name": "diffusion_model"},
    "VAELoader": {"vae_name": "vae"},
    "LoraLoaderModelOnly": {"lora_name": "lora"},
}
_MEDIA = {"LoadImage": ("image", "image", "图片"), "LoadAudio": ("audio", "audio", "音频"),
          "LoadVideo": ("file", "video", "视频")}
_OUTPUTS = {"SaveImage": "image", "SaveAudio": "audio", "SaveVideo": "video"}
_ALLOWED = set(_LOADERS) | set(_MEDIA) | set(_OUTPUTS) | {
    "CLIPTextEncode", "KSampler", "KSamplerAdvanced", "EmptyLatentImage", "EmptySD3LatentImage",
    "VAEEncode", "VAEDecode", "FluxGuidance", "ModelSamplingSD3", "ModelSamplingAuraFlow",
    "ConditioningZeroOut", "ReferenceLatent", "FluxKontextImageScale", "EmptyFlux2LatentImage",
    "Flux2Scheduler", "RandomNoise", "KSamplerSelect", "BasicGuider", "CFGGuider",
    "SamplerCustomAdvanced", "BasicScheduler", "VAEDecodeAudio", "CreateVideo", "GetVideoComponents",
    "EmptyHunyuanLatentVideo", "Wan22ImageToVideoLatent", "TextEncodeQwenImage21", "QwenImage21Cache",
    "MiniMaxH3ImageToVideo", "MiniMaxH3ReferenceToVideo", "TextEncodeAceStepAudio1.5",
    "EmptyAceStep1.5LatentAudio",
}
_NUMBERS = {"width": ("宽度", 32, 4096), "height": ("高度", 32, 4096), "steps": ("步数", 1, 150),
            "cfg": ("引导强度", 0, 40), "duration": ("时长", 1, 600), "seconds": ("时长", 1, 600),
            "length": ("帧数", 1, 721), "denoise": ("降噪", 0, 1)}
_TEXT = {"text": "提示词", "prompt": "提示词", "negative_prompt": "负面提示词", "lyrics": "歌词", "tags": "风格"}
_UNSAFE = re.compile(r"[:][/\\]|[\\/]|\.\.|\x00|^\$|^(?:data|file|javascript):", re.I)


def location(root, manifest, variant):
    mid, vid, rev = manifest["id"], variant["id"], manifest["pinnedEnv"]["engineCommit"]
    if not is_safe_model_id(mid) or not _atom(vid) or not _PIN.fullmatch(rev):
        raise ValueError("无法定位锁定工作流。")
    folder = Path(root).resolve() / "imports" / mid / vid / rev
    if folder.resolve() != folder:
        raise ValueError("不能使用重定向工作流目录。")
    return folder


def parse_api(graph, manifest, variant):
    if manifest["pinnedEnv"]["engine"] != "comfyui":
        raise ValueError("请选择 ComfyUI 模型。")
    if not isinstance(graph, dict) or not 1 <= len(graph) <= 160:
        raise ValueError("需导出 ComfyUI 的 API 格式 JSON，最多 160 个节点。")
    try:
        raw = json.dumps(graph, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    except (ValueError, TypeError, RecursionError):
        raise ValueError("工作流无法解析。") from None
    if len(raw) > 1024 * 1024:
        raise ValueError("工作流超过 1 MiB。")
    digest = hashlib.sha256(variant["id"].encode() + raw).hexdigest()[:16]
    fields, bound, outputs, edges = {}, {}, [], {}
    weights = {(f["filename"], f["role"]): f for f in variant["files"]}
    loaded = False
    for nid, record in sorted(graph.items()):
        if (not re.fullmatch(r"[0-9]{1,10}", nid) or not isinstance(record, dict)
                or set(record) - {"class_type", "inputs", "_meta"}
                or not isinstance(record.get("inputs"), dict)):
            raise ValueError("节点结构无效，请导出 API 格式而非画布 JSON。")
        kind = record.get("class_type")
        if not isinstance(kind, str) or kind not in _ALLOWED:
            raise ValueError(f"节点 {nid} 不在本地安全白名单中。")
        args = record["inputs"]
        links = edges[nid] = set()
        params = {}
        bound[nid] = {"class_type": kind, "inputs": params}
        loaders = _LOADERS.get(kind, {})
        media = _MEDIA.get(kind)
        if not loaders.keys() <= args.keys() or (media and media[0] not in args):
            raise ValueError(f"节点 {nid} 缺少模型或素材。")
        if kind in _OUTPUTS:
            outputs.append((nid, _OUTPUTS[kind]))
            params["filename_prefix"] = "BetterColab"
        for key, value in sorted(args.items()):
            if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.]{0,63}", key):
                raise ValueError("参数名无效。")
            if isinstance(value, str) and (_UNSAFE.search(value) or len(value) > 16000):
                raise ValueError(f"节点 {nid} 含路径、外链或未经允许的绑定。")
            if key == "filename_prefix" and kind in _OUTPUTS:
                continue
            if key in loaders:
                f = weights.get((value, loaders[key])) if isinstance(value, str) else None
                if not f or not re.fullmatch(r"[a-fA-F0-9]{64}", f.get("sha256", "")) or not re.fullmatch(
                        r"https://huggingface\.co/[\w.-]+/[\w.-]+/resolve/[a-fA-F0-9]{40}/[\w./+-]+", f["downloadUrl"]):
                    raise ValueError(f"节点 {nid} 引用了当前变体清单外或未锁定的权重，请先选择匹配的模型。")
                params[key] = "$file." + f["id"]
                loaded = True
                continue
            name = f"n{nid}_{key}"
            field = None
            if media and key == media[0]:
                if not isinstance(value, str):
                    raise ValueError("素材节点只能接受手动选择的文件。")
                field = dict(type=media[1], label=media[2], required=True)
            elif isinstance(value, list):
                if (len(value) != 2 or not isinstance(value[0], str) or value[0] not in graph
                        or type(value[1]) is not int or not 0 <= value[1] <= 32):
                    raise ValueError("节点连线无效。")
                links.add(value[0])
            elif key in _TEXT:
                if not isinstance(value, str):
                    raise ValueError("提示词格式无效。")
                field = dict(type="textarea", label=_TEXT[key], defaultValue=value)
            elif key in ("seed", "noise_seed"):
                if type(value) is not int:
                    raise ValueError("随机种子格式无效。")
                name = "seed"
                field = dict(type="number", label="随机种子", defaultValue=-1)
            elif key in _NUMBERS:
                label, lo, hi = _NUMBERS[key]
                if type(value) not in (float, int) or not lo <= value <= hi:
                    raise ValueError(f"{label}超过支持范围。")
                field = dict(type="number", label=label, defaultValue=value, min=lo, max=hi)
                if key in ("width", "height", "steps", "length"):
                    field["step"] = 1
            elif key == "batch_size" and value != 1:
                raise ValueError("工作流每次仅允许一份结果，请使用抽卡次数。")
            elif type(value) not in (str, bool, float, int) or (type(value) in (float, int) and not math.isfinite(value)):
                raise ValueError("仅支持简单参数与节点连线。")
            if field:
                fields[name] = {**field, "key": name, "label": f"{field['label']} · {nid}"}
                value = "$param." + name
            params[key] = value
    if len(outputs) != 1 or not loaded:
        raise ValueError("需要一个输出节点和清单内权重。")
    visited, visiting = set(), set()

    def visit(key):
        if key in visiting:
            raise ValueError("工作流包含循环连线。")
        if key not in visited:
            visiting.add(key)
            for dep in edges[key]:
                visit(dep)
            visiting.remove(key)
            visited.add(key)

    visit(outputs[0][0])
    if len(visited) != len(graph):
        raise ValueError("请移除未连接到输出的节点。")
    task = {"id": "import-" + digest, "label": "自定义 " + digest[:6], "variantId": variant["id"],
            "inputs": list(fields.values()), "gpuPresets": {}, "outputType": outputs[0][1]}
    return task, bound


def read_import(root, manifest, variant, task_id):
    path = location(root, manifest, variant) / (task_id + ".json")
    if path.is_symlink() or path.stat().st_size > 1024 * 1024:
        raise ValueError("自定义工作流文件无效。")
    task, graph = parse_api(json.loads(path.read_bytes()), manifest, variant)
    if task["id"] != task_id:
        raise ValueError("自定义工作流与保存版本不一致。")
    return task, graph


def save_import(root, manifest, variant, graph):
    # 不保存外部附带说明，媒体占位名不会作为本机文件路径使用。
    if isinstance(graph, dict):
        graph = {k: {n: v for n, v in row.items() if n != "_meta"} if isinstance(row, dict) else row
                 for k, row in graph.items()}
    task, bound = parse_api(graph, manifest, variant)
    folder = location(root, manifest, variant)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (task["id"] + ".json")
    try:
        with path.open("xb") as handle:
            handle.write(json.dumps(graph, ensure_ascii=False, sort_keys=True).encode())
    except FileExistsError:
        read_import(root, manifest, variant, task["id"])
    return task, bound
