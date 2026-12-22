"""Compile trusted Comfy API-format graphs; never accept a graph via request params.

Private bindings (not part of the REST API or ModelManifest): a whole input value
"$param.NAME" references the validated task value; "$file.ID" references the
selected variant's declared filename. The external JSON is a normal API graph,
not a UI workflow. A supplied graph overrides the built-in one for that task.
"""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

from .recipe_manager import _PIN, _atom, is_safe_model_id


# Legacy aliases select the same built-in graph, but are not substituted into
# lookups or paths. Dotted IDs are canonical and preserved unchanged.
_BUILTIN_ALIASES = {"wan-2-1": "wan-2.1", "qwen-image-2-1": "qwen-image-2.1"}


def node(kind, **inputs):
    return {"class_type": kind, "inputs": inputs}


def _minimax_h3_graph(variant: dict, task_id: str) -> dict | None:
    """组装锁定版 MiniMax H3 原生 ComfyUI API 推理图（t2v/i2v/flf2v/ref2v）。"""
    if task_id not in {"t2v", "i2v", "flf2v", "ref2v"}:
        return None
    files = variant["files"]
    fl2va = next((f for f in files if f["role"] == "diffusion_model" and "fl2va" in f["filename"]), None)
    ref2va = next((f for f in files if f["role"] == "diffusion_model" and "ref2va" in f["filename"]), None)
    qwen = next((f for f in files if f["role"] == "text_encoder"), None)
    video_vae = next((f for f in files if f["role"] == "vae" and "video" in f["filename"]), None)
    audio_vae = next((f for f in files if f["role"] == "vae" and "audio" in f["filename"]), None)
    unet = ref2va if task_id == "ref2v" else fl2va
    if not (unet and qwen and video_vae and audio_vae):
        return None

    graph = {
        "1": node("UNETLoader", unet_name="$file." + unet["id"], weight_dtype="default"),
        "2": node("CLIPLoader", clip_name="$file." + qwen["id"], type="minimax", device="default"),
        "3": node("VAELoader", vae_name="$file." + video_vae["id"]),
        "4": node("VAELoader", vae_name="$file." + audio_vae["id"]),
        "6": node("BasicGuider", model=["1", 0], conditioning=["5", 0]),
        "7": node("RandomNoise", noise_seed="$param.seed"),
        "8": node("KSamplerSelect", sampler_name="res_multistep"),
        "9": node("BasicScheduler", model=["1", 0], scheduler="simple", steps="$h3_steps", denoise=1.0),
        "10": node("SamplerCustomAdvanced", noise=["7", 0], guider=["6", 0],
                   sampler=["8", 0], sigmas=["9", 0], latent_image=["5", 1]),
        "11": node("VAEDecode", samples=["10", 0], vae=["3", 0]),
        "12": node("VAEDecodeAudio", samples=["10", 0], vae=["4", 0]),
        "13": node("CreateVideo", images=["11", 0], audio=["12", 0], fps=24.0),
        "14": node("SaveVideo", video=["13", 0], filename_prefix="BetterColab",
                   format="mp4", **{"format.codec": "h264"}),
    }
    if task_id == "ref2v":
        graph["15"] = node("LoadImage", image="$param.refImage")
        graph["5"] = node(
            "MiniMaxH3ReferenceToVideo",
            clip=["2", 0], vae=["3", 0], audio_vae=["4", 0],
            prompt="$h3_ref_prompt", width="$width32", height="$height32",
            length="$h3_length", ref_image_size="match",
            **{"ref_images.ref_image_1": ["15", 0]},
        )
    else:
        cond_inputs = {
            "clip": ["2", 0], "vae": ["3", 0], "prompt": "$param.prompt",
            "width": "$width32", "height": "$height32", "length": "$h3_length",
        }
        if task_id in {"i2v", "flf2v"}:
            graph["15"] = node("LoadImage", image="$param.firstFrame")
            cond_inputs["first_frame"] = ["15", 0]
        if task_id == "flf2v":
            graph["16"] = node("LoadImage", image="$param.lastFrame")
            cond_inputs["last_frame"] = ["16", 0]
        graph["5"] = node("MiniMaxH3ImageToVideo", **cond_inputs)
    return graph


def _wan22(large, edit):
    graph = {
        "1": node("UNETLoader", unet_name="$file.high" if large else "$file.dit", weight_dtype="default"),
        "2": node("CLIPLoader", clip_name="$file.umt5", type="wan", device="default"),
        "3": node("VAELoader", vae_name="$file.vae"),
        "4": node("CLIPTextEncode", clip=["2", 0], text="$param.prompt"),
        "5": node("CLIPTextEncode", clip=["2", 0], text="模糊，过曝，低质量，静止"),
        "8": node("VAEDecode", samples=["7", 0], vae=["3", 0]),
        "9": node("CreateVideo", images=["8", 0], fps=16.0 if large else 24.0),
        "10": node("SaveVideo", video=["9", 0], filename_prefix="BetterColab", format="mp4", **{"format.codec": "h264"}),
        "11": node("ModelSamplingSD3", model=["1", 0], shift=5.0 if large else 8.0),
    }
    common = dict(positive=["4", 0], negative=["5", 0], steps="$param.steps", scheduler="simple")
    if large:
        graph["6"] = node("EmptyHunyuanLatentVideo", width="$width", height="$height",
                          length="$frames16", batch_size=1)
        graph["12"] = node("UNETLoader", unet_name="$file.low", weight_dtype="default")
        graph["13"] = node("ModelSamplingSD3", model=["12", 0], shift=5.0)
        common.update(noise_seed="$param.seed", cfg=3.5, sampler_name="euler")
        graph["14"] = node("KSamplerAdvanced", **common, model=["11", 0], latent_image=["6", 0],
                           add_noise="enable", start_at_step=0, end_at_step="$half",
                           return_with_leftover_noise="enable")
        graph["7"] = node("KSamplerAdvanced", **common, model=["13", 0], latent_image=["14", 0],
                          add_noise="disable", start_at_step="$half", end_at_step="$param.steps",
                          return_with_leftover_noise="disable")
    else:
        graph["6"] = node("Wan22ImageToVideoLatent", vae=["3", 0], width="$width", height="$height",
                          length="$frames24", batch_size=1)
        if edit:
            graph["15"] = node("LoadImage", image="$param.firstFrame")
            graph["6"]["inputs"]["start_image"] = ["15", 0]
        graph["7"] = node("KSampler", **common, model=["11", 0], latent_image=["6", 0],
                          sampler_name="uni_pc", seed="$param.seed", cfg=5.0, denoise=1.0)
    return graph


def _flux_edit(klein, edit):
    graph = {
        "1": node("UNETLoader", unet_name="$file.dit", weight_dtype="default"),
        "3": node("VAELoader", vae_name="$file.vae"),
        "4": node("CLIPTextEncode", clip=["2", 0], text="$param.prompt"),
        "5": node("ConditioningZeroOut", conditioning=["4", 0]),
        "8": node("VAEDecode", samples=["7", 0], vae=["3", 0]),
        "9": node("SaveImage", images=["8", 0], filename_prefix="BetterColab"),
    }
    if edit:
        graph["10"] = node("LoadImage", image="$param.refImage")
        graph["11"] = node("FluxKontextImageScale", image=["10", 0])
        graph["12"] = node("VAEEncode", pixels=["11", 0], vae=["3", 0])
        graph["13"] = node("ReferenceLatent", conditioning=["4", 0], latent=["12", 0])
    if klein:
        graph["2"] = node("CLIPLoader", clip_name="$file.text", type="flux2", device="default")
        graph["6"] = node("EmptyFlux2LatentImage", width="$width", height="$height", batch_size=1)
        if edit:
            graph["14"] = node("ReferenceLatent", conditioning=["5", 0], latent=["12", 0])
        graph["15"] = node("CFGGuider", model=["1", 0], positive=["13" if edit else "4", 0],
                           negative=["14" if edit else "5", 0], cfg=1.0)
        graph["16"] = node("Flux2Scheduler", steps="$param.steps", width="$width", height="$height")
        graph["17"] = node("KSamplerSelect", sampler_name="euler")
        graph["18"] = node("RandomNoise", noise_seed="$param.seed")
        graph["7"] = node("SamplerCustomAdvanced", noise=["18", 0], guider=["15", 0],
                          sampler=["17", 0], sigmas=["16", 0], latent_image=["6", 0])
    else:
        graph["2"] = node("DualCLIPLoader", clip_name1="$file.clip", clip_name2="$file.t5",
                          type="flux", device="default")
        graph["6"] = node("FluxGuidance", conditioning=["13", 0], guidance=2.5)
        graph["7"] = node("KSampler", model=["1", 0], seed="$param.seed", steps="$param.steps",
                          cfg=1.0, sampler_name="euler", scheduler="simple", positive=["6", 0],
                          negative=["5", 0], latent_image=["12", 0], denoise=1.0)
    return graph


def _ace():
    return {
        "1": node("CheckpointLoaderSimple", ckpt_name="$file.ace"),
        "2": node("TextEncodeAceStepAudio1.5", clip=["1", 1], tags="$param.prompt",
                  lyrics="$param.lyrics", seed="$param.seed", bpm="$param.bpm", duration="$param.durationSec",
                  timesignature="4", language="$param.language", keyscale="C major", generate_audio_codes=True,
                  cfg_scale=2.0, temperature=0.85, top_p=0.9, top_k=0, min_p=0.0),
        "3": node("ModelSamplingAuraFlow", model=["1", 0], shift=3.0),
        "4": node("ConditioningZeroOut", conditioning=["2", 0]),
        "5": node("EmptyAceStep1.5LatentAudio", seconds="$param.durationSec", batch_size=1),
        "6": node("KSampler", model=["3", 0], seed="$param.seed", steps="$param.steps", cfg=1.0,
                  sampler_name="euler", scheduler="simple", positive=["2", 0], negative=["4", 0],
                  latent_image=["5", 0], denoise=1.0),
        "7": node("VAEDecodeAudio", samples=["6", 0], vae=["1", 2]),
        "8": node("SaveAudio", audio=["7", 0], filename_prefix="BetterColab"),
    }


def _built_in(mid, variant, task_id):
    # Standard Comfy core nodes; no invented node names for custom repositories.
    files = {f["role"]: "$file." + f["id"] for f in variant["files"]}
    mid = _BUILTIN_ALIASES.get(mid, mid)
    if mid == "wan-2.2" and task_id in {"t2v", "i2v"}:
        return _wan22(False, task_id == "i2v")
    if (mid, task_id) == ("wan-2.2-14b", "t2v"):
        return _wan22(True, False)
    if mid == "flux-2-klein" and task_id in {"t2i", "i2i"}:
        return _flux_edit(True, task_id == "i2i")
    if (mid, task_id) == ("flux-kontext", "i2i"):
        return _flux_edit(False, True)
    if (mid, task_id) == ("ace-step-1.5", "t2a"):
        return _ace()
    if mid == "minimax-h3":
        return _minimax_h3_graph(variant, task_id)
    if mid not in {"wan-2.1", "qwen-image-2.1", "flux-1-dev"}:
        return None
    if (
        mid == "qwen-image-2.1" and task_id in {"t2i", "i2i"}
        and {"diffusion_model", "vae"}.issubset(files)
    ):
        encoder = next((f for f in variant["files"] if
                        f["role"] == "text_encoder" and f["filename"].startswith("qwen3vl_8b_")), None)
        if encoder:
            # Targeted at the pinned Qwen Image 2.1 ComfyUI nodes, not Qwen Image 1.x.
            edit = task_id == "i2i"
            graph = {
                "1": node("UNETLoader", unet_name=files["diffusion_model"], weight_dtype="default"),
                "2": node("CLIPLoader", clip_name="$file." + encoder["id"], type="qwen_image", device="default"),
                "3": node("VAELoader", vae_name=files["vae"]),
                "4": node("TextEncodeQwenImage21", clip=["2", 0], prompt="$param.prompt",
                          negative_prompt="", resolution=1024),
                "6": node("EmptyLatentImage", width="$width", height="$height", batch_size=1),
                "7": node("KSampler", model=["11", 0], seed="$param.seed",
                          steps=25 if edit else "$param.steps", cfg=1.0 if edit else "$param.cfg",
                          sampler_name="euler", scheduler="simple", positive=["4", 0], negative=["4", 1],
                          latent_image=["4", 2] if edit else ["6", 0], denoise="$param.denoise" if edit else 1.0),
                "8": node("VAEDecode", samples=["7", 0], vae=["3", 0]),
                "9": node("SaveImage", images=["8", 0], filename_prefix="BetterColab"),
                "11": node("QwenImage21Cache", model=["1", 0], device="auto", dtype="default"),
            }
            if edit:
                del graph["6"]
                graph["12"] = node("LoadImage", image="$param.refImage")
                graph["4"]["inputs"].update({"images.image_1": ["12", 0], "vae": ["3", 0]})
            return graph
    if (mid, task_id) == ("flux-1-dev", "t2i") and "checkpoint" in files:
        # Comfy-Org's fused FLUX checkpoint exposes MODEL, CLIP and VAE.
        return {
            "1": node("CheckpointLoaderSimple", ckpt_name=files["checkpoint"]),
            "4": node("CLIPTextEncode", clip=["1", 1], text="$param.prompt"),
            "5": node("CLIPTextEncode", clip=["1", 1], text=""),
            "6": node("EmptySD3LatentImage", width="$width", height="$height", batch_size=1),
            "7": node("KSampler", model=["1", 0], seed="$param.seed", steps="$param.steps",
                      cfg=1.0, sampler_name="euler", scheduler="simple",
                      positive=["11", 0], negative=["5", 0], latent_image=["6", 0], denoise=1.0),
            "8": node("VAEDecode", samples=["7", 0], vae=["1", 2]),
            "9": node("SaveImage", images=["8", 0], filename_prefix="BetterColab"),
            "11": node("FluxGuidance", conditioning=["4", 0], guidance=3.5),
        }
    if not {"diffusion_model", "text_encoder", "vae"}.issubset(files):
        return None
    wan = mid == "wan-2.1"
    flux = mid == "flux-1-dev"
    if (mid, task_id) not in {("wan-2.1", "t2v"), ("qwen-image-2.1", "t2i"),
                              ("qwen-image-2.1", "i2i"), ("flux-1-dev", "t2i")}:
        return None
    graph = {
        "1": node("UNETLoader", unet_name=files["diffusion_model"], weight_dtype="default"),
        "2": node("CLIPLoader", clip_name=files["text_encoder"],
                  type="wan" if wan else "qwen_image", device="default"),
        "3": node("VAELoader", vae_name=files["vae"]),
        "4": node("CLIPTextEncode", clip=["2", 0], text="$param.prompt"),
        "5": node("CLIPTextEncode", clip=["2", 0], text=""),
        "6": node("EmptySD3LatentImage", width="$width", height="$height", batch_size=1),
        "7": node("KSampler", model=["1", 0], seed="$param.seed", steps="$param.steps",
                  cfg=5.0 if wan else "$param.cfg", sampler_name="euler", scheduler="simple",
                  positive=["4", 0], negative=["5", 0], latent_image=["6", 0], denoise=1.0),
        "8": node("VAEDecode", samples=["7", 0], vae=["3", 0]),
        "9": node("SaveImage", images=["8", 0], filename_prefix="BetterColab"),
    }
    if wan:
        graph["6"] = node("EmptyHunyuanLatentVideo", width="$width", height="$height",
                          length="$frames16", batch_size=1)
        graph["7"]["inputs"].update(model=["11", 0], sampler_name="uni_pc")
        graph["11"] = node("ModelSamplingSD3", model=["1", 0], shift=8.0)
        graph["9"] = node("CreateVideo", images=["8", 0], fps=16.0)
        graph["10"] = node("SaveVideo", video=["9", 0], filename_prefix="BetterColab",
                           format="mp4", **{"format.codec": "h264"})
    elif flux:
        # FLUX.1-dev requires CLIP-L as well as T5. The example catalog may lack it.
        enc = [f for f in variant["files"] if f["role"] == "text_encoder"]
        clip = next((e for e in enc if "clip" in e["filename"].lower()), None)
        t5 = next((e for e in enc if "t5" in e["filename"].lower()), None)
        if not clip or not t5:
            return None
        graph["2"] = node("DualCLIPLoader", clip_name1="$file." + t5["id"],
                          clip_name2="$file." + clip["id"], type="flux", device="default")
        graph["11"] = node("FluxGuidance", conditioning=["4", 0], guidance=3.5)
        graph["7"]["inputs"].update(positive=["11", 0], cfg=1.0)
    else:
        graph["11"] = node("ModelSamplingAuraFlow", model=["1", 0], shift=3.1)
        graph["7"]["inputs"].update(model=["11", 0])
        if task_id == "i2i":
            graph["12"] = node("LoadImage", image="$param.refImage")
            graph["6"] = node("VAEEncode", pixels=["12", 0], vae=["3", 0])
            graph["7"]["inputs"].update(steps=25, cfg=4.0, denoise="$param.denoise")
    return graph


def load_graphs(root: Path, manifest: dict, variant: dict) -> dict:
    mid = manifest["id"]
    vid = variant["id"]
    revision = manifest["pinnedEnv"]["engineCommit"]
    if not is_safe_model_id(mid) or not _atom(vid) or not _PIN.fullmatch(revision):
        raise ValueError("工作流路径中的模型、变体或版本锁定标识无效。")
    base = root / "workflows" / mid / vid / revision
    result = {}
    for task in manifest["tasks"]:
        task_id = task["id"]
        if not _atom(task_id):
            raise ValueError("工作流任务标识无效。")
        if task_id.startswith("import-"):
            if task.get("variantId") == vid:
                from .workflow_import import read_import
                _, result[task_id] = read_import(root, manifest, variant, task_id)
            continue
        path = base / f"{task_id}.json"
        if path.is_file():
            graph = json.loads(path.read_text(encoding="utf-8"))
        else:
            graph = _built_in(mid, variant, task_id)
        if graph is None:
            continue
        if not isinstance(graph, dict) or not graph or not all(
            isinstance(n, dict) and isinstance(n.get("class_type"), str)
            and isinstance(n.get("inputs"), dict) for n in graph.values()
        ):
            raise ValueError(f"{path.name} 必须为 Comfy API 格式。")
        result[task_id] = graph
    if not result:
        raise RuntimeError(f"{mid} 缺少与当前权重及锁定版本匹配的推理图：{base}/<taskId>.json")
    return result


def compile_graph(graph, variant, params):
    files = {"$file." + f["id"]: f["filename"] for f in variant["files"]}
    values = {"$param." + k: v for k, v in params.items()}
    dims = params.get("resolution") or params.get("aspect")
    if isinstance(dims, str) and "x" in dims:
        width, height = dims.split("x", maxsplit=1)
        if width.isdigit() and height.isdigit():
            w_val, h_val = int(width), int(height)
            values.update({
                "$width": w_val,
                "$height": h_val,
                "$width32": max(256, round(w_val / 32) * 32),
                "$height32": max(256, round(h_val / 32) * 32),
            })
    values.setdefault("$width32", 960)
    values.setdefault("$height32", 544)
    duration = max(1, int(params.get("durationSec", 5)))
    values["$frames16"] = duration * 16 + 1
    values["$frames24"] = duration * 24 + 1
    values["$half"] = int(params.get("steps", 20)) // 2
    values["$h3_length"] = 5 + ((24 * duration - 5 + 16) // 17) * 17
    values["$h3_steps"] = int(params.get("steps", 24))
    raw_prompt = str(params.get("prompt", "")).strip()
    graph = deepcopy(graph)
    condition = graph.get("5", {})
    if condition.get("class_type") == "MiniMaxH3ImageToVideo" and "16" in graph:
        for key, slot, link in (("firstFrame", "15", "first_frame"), ("lastFrame", "16", "last_frame")):
            if not params.get(key):
                graph.pop(slot, None)
                condition["inputs"].pop(link, None)
    if condition.get("class_type") == "MiniMaxH3ReferenceToVideo":
        inputs = condition["inputs"]
        mode = params.get("editMode", "reference")
        if mode in {"face", "person"}:
            if not params.get("refImage") or not params.get("refVideo"):
                raise ValueError("换脸或换人需要参考图和源视频。")
            graph["20"] = node("LoraLoaderModelOnly", model=["1", 0],
                               lora_name="$file.h3-" + mode, strength_model=1.0)
            for target in ("6", "9"):
                graph[target]["inputs"]["model"] = ["20", 0]
            instruction = ("Faceswap. Use the face from <Picture 1> on the subject in <Video 1>. Keep hair and clothing."
                           if mode == "face" else "Use <Picture 1> as the new character for the subject in <Video 1>.")
            raw_prompt = f"{instruction} Preserve the performance, camera motion and background. {raw_prompt}"
        if not params.get("refImage"):
            graph.pop("15", None)
            inputs.pop("ref_images.ref_image_1", None)
        if params.get("refVideo"):
            graph["17"] = node("LoadVideo", file="$param.refVideo")
            graph["18"] = node("GetVideoComponents", video=["17", 0])
            inputs["ref_videos.ref_video_1"] = ["18", 0]
            if params.get("keepSourceAudio"):
                graph["13"]["inputs"]["audio"] = ["18", 1]
                graph.pop("12", None)
        if params.get("refAudio"):
            graph["19"] = node("LoadAudio", audio="$param.refAudio")
            inputs["ref_audios.ref_audio_1"] = ["19", 0]
        for key, alias, tag in (("refImage", "@Image1", "<Picture 1>"),
                                ("refVideo", "@Video1", "<Video 1>"), ("refAudio", "@Audio1", "<Audio 1>")):
            if params.get(key):
                raw_prompt = raw_prompt.replace(alias, tag)
                if tag not in raw_prompt:
                    raw_prompt = f"{tag} {raw_prompt}".strip()
            elif alias in raw_prompt:
                raise ValueError(f"引用 {alias} 前请上传对应素材。")
    values["$h3_ref_prompt"] = raw_prompt

    placeholders = {"$width", "$height", "$width32", "$height32", "$h3_length", "$h3_steps", "$h3_ref_prompt"}

    def bind(value):
        if isinstance(value, list):
            return [bind(entry) for entry in value]
        if isinstance(value, dict):
            return {k: bind(v) for k, v in value.items()}
        if isinstance(value, str):
            if value in values:
                return values[value]
            if value in files:
                return files[value]
            if value.startswith(("$param.", "$file.")) or value in placeholders:
                raise ValueError(f"图与配方的绑定不匹配：{value}")
        return value

    compiled = {key: {**entry, "inputs": bind(entry["inputs"])} for key, entry in graph.items()}
    if params.get("withAudio") is False:
        for entry in compiled.values():
            if entry.get("class_type") == "CreateVideo":
                entry["inputs"].pop("audio", None)
    return compiled
