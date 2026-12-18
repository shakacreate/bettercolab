"""Offline graph compilation for Comfy-Org's fused FLUX checkpoint."""
from bettercolab_backend.workflows import compile_graph, load_graphs


def test_fused_flux_graph_uses_checkpoint_outputs(tmp_path):
    manifest = {
        "id": "flux-1-dev",
        "pinnedEnv": {"engineCommit": "a" * 40},
        "tasks": [{"id": "t2i"}],
    }
    variant = {
        "id": "fp8",
        "files": [{"id": "model", "filename": "flux1-dev-fp8.safetensors", "role": "checkpoint"}],
    }
    graph = compile_graph(
        load_graphs(tmp_path, manifest, variant)["t2i"], variant,
        {"prompt": "offline", "seed": 42, "steps": 20, "resolution": "512x512"},
    )
    assert graph["1"] == {
        "class_type": "CheckpointLoaderSimple",
        "inputs": {"ckpt_name": "flux1-dev-fp8.safetensors"},
    }
    assert graph["4"]["inputs"]["clip"] == ["1", 1]
    assert graph["8"]["inputs"]["vae"] == ["1", 2]
    assert graph["7"]["inputs"]["model"] == ["1", 0]


def test_qwen_21_reference_is_conditioned_by_pinned_node(tmp_path):
    manifest = {"id": "qwen-image-2.1", "pinnedEnv": {"engineCommit": "a" * 40},
                "tasks": [{"id": "t2i"}, {"id": "i2i"}]}
    variant = {"id": "int8", "files": [
        {"id": "net", "filename": "qwen_image_2.1_int8_convrot.safetensors", "role": "diffusion_model"},
        {"id": "enc", "filename": "qwen3vl_8b_int8_convrot.safetensors", "role": "text_encoder"},
        {"id": "vae", "filename": "qwen_image_2.1_vae_bf16.safetensors", "role": "vae"},
    ]}
    graph = compile_graph(load_graphs(tmp_path, manifest, variant)["i2i"], variant,
                          {"prompt": "offline", "seed": 42, "refImage": "fixture.png", "denoise": 0.8})
    assert graph["4"]["class_type"] == "TextEncodeQwenImage21"
    assert graph["4"]["inputs"]["images.image_1"] == ["12", 0]
    assert graph["7"]["inputs"]["latent_image"] == ["4", 2]
    assert graph["7"]["inputs"]["denoise"] == 0.8 and "6" not in graph
