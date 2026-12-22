"""Immutable public GGUF and Linux CUDA runtime manifests."""
from .local_llm import MODELS

CLOUD_MODELS = {**MODELS, **{
    "gpt-oss-20b": {
        "filename": "gpt-oss-20b-MXFP4.gguf",
        "source": "ggml-org/gpt-oss-20b-GGUF",
        "revision": "41e8a94d15d62070b36cf4553a0250717ecf46b8",
        "sizeBytes": 12109566624,
        "sha256": "27cd6c432c7672cb812a92f611cf3ba7bbc35928262bb1e1253ff4ee6ae35901"
    },
    "phi-4": {
        "filename": "phi-4-Q4_K_M.gguf",
        "source": "unsloth/phi-4-GGUF",
        "revision": "5110b7771e8166d5530e73346a15aea096a8cb99",
        "sizeBytes": 8890306112,
        "sha256": "01e1f25b3e6931054c6c2227b06f4969828434eebc299e8e171f55dab6814485"
    },
    "qwen3.5-9b": {
        "filename": "Qwen3.5-9B-Q4_K_M.gguf",
        "source": "unsloth/Qwen3.5-9B-GGUF",
        "revision": "3885219b6810b007914f3a7950a8d1b469d598a5",
        "sizeBytes": 5680522464,
        "sha256": "03b74727a860a56338e042c4420bb3f04b2fec5734175f4cb9fa853daf52b7e8"
    }
}}

CUDA_RUNTIME = [
    {
        "url": "https://github.com/ggml-org/llama.cpp/releases/download/b13505/cudart-llama-b13505-bin-ubuntu-cuda-12.8-x64.tar.gz",
        "sizeBytes": 594379617,
        "sha256": "1429cfa731bac3bf823e0eb2faf9410f8ef9f451f1fe7859d5dbf710b3b7432a"
    },
    {
        "url": "https://github.com/ggml-org/llama.cpp/releases/download/b13505/llama-b13505-bin-ubuntu-cuda-12.8-x64.tar.gz",
        "sizeBytes": 254063907,
        "sha256": "28a815e71c5719ddcb4293e4869f2928ff5ecfd3cca0421ec40f3ccf058c0318"
    }
]
