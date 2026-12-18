"""Small schema-valid fixture models for local/CI use. These URLs are never used."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker


CONTRACT_ROOT = Path(__file__).resolve().parents[3]
SCHEMAS = CONTRACT_ROOT / "shared" / "schemas"


def fake_manifest(mid: str, files: dict[str, bytes]) -> dict:
    return {
        "id": mid,
        "name": "Fixture " + mid,
        "modality": "image",
        "summary": "Fake engine fixture for automated testing",
        "recommendedFor": ["acceptance"],
        "recipeVersion": "fixture-pinned",
        "pinnedEnv": {
            "engine": "comfyui",
            "repoUrl": "https://example.invalid/fixture/engine",
            "engineCommit": "a" * 40,
            "customNodes": [{
                "name": "test-node",
                "repoUrl": "https://example.invalid/fixture/node",
                "commit": "b" * 40,
            }],
            "pythonPackages": ["torch==2.5.1", "httpx==0.28.1"],
        },
        "variants": [{
            "id": "fp16",
            "label": "FP16",
            "quantization": "FP16",
            "minVramGb": 4,
            "recommendedGpus": ["T4"],
            "totalSizeBytes": sum(map(len, files.values())),
            "files": [{
                "id": key.split(".")[0],
                "filename": key,
                "driveRelativePath": f"{mid}/fp16/{key}",
                "downloadUrl": f"https://example.invalid/weights/{key}",
                "sizeBytes": len(value),
                "role": "checkpoint",
            } for key, value in files.items()],
        }],
        "tasks": [{
            "id": "t2i",
            "label": "Text to image",
            "outputType": "image",
            "inputs": [
                {"key": "prompt", "label": "Prompt", "type": "text", "required": True},
                {"key": "seed", "label": "Seed", "type": "number"},
            ],
            "gpuPresets": {},
        }],
    }


@pytest.fixture
def models():
    bodies = {"good.bin": b"good", "target.bin": b"right"}
    models = [fake_manifest(mid, bodies) for mid in ("model-a", "model-b")]
    manifest_schema = json.loads((SCHEMAS / "model-manifest.schema.json").read_text(encoding="utf-8"))
    validate = Draft202012Validator(manifest_schema, format_checker=FormatChecker()).validate
    for model in models:
        validate(model)
    return models, bodies


class Recorder:
    def __init__(self):
        self.events = []
        self.logs = []

    async def publish(self, kind, payload):
        self.events.append((kind, payload))

    async def log(self, level, source, message):
        self.logs.append((level, source, message))
