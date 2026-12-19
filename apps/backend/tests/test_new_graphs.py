"""用所有声明任务的默认值和素材绑定实际编译 API 图。"""
import json
import re

import pytest

from bettercolab_backend.recipe_manager import RecipeManager
from bettercolab_backend.workflows import compile_graph, load_graphs
from bettercolab_backend.inference_engine import _parameters


@pytest.mark.parametrize("mid", ["wan-2.2", "wan-2.2-14b", "flux-2-klein", "flux-kontext", "ace-step-1.5",
                                  "wan-2.1", "qwen-image-2.1", "flux-1-dev"])
def test_pinned_graphs(tmp_path, mid):
    manifest = RecipeManager().get(mid)
    for variant in manifest["variants"]:
        graphs = load_graphs(tmp_path, manifest, variant)
        for f in variant["files"]:
            assert re.fullmatch("[0-9a-f]{64}", f["sha256"])
            assert re.search("/resolve/[0-9a-f]{40}/", f["downloadUrl"])
            assert f["sizeBytes"] > 0 and f["downloadUrl"].endswith(f["filename"])
        for task in manifest["tasks"]:
            media = {field["key"]: "image.png" for field in task["inputs"] if field["type"] == "image"}
            params = _parameters(task, {**media, "prompt": "样例", "seed": 42}, "L4")
            result = compile_graph(graphs[task["id"]], variant, params)
            assert "$" not in json.dumps(result)
            assert any(n["class_type"].startswith("Save") for n in result.values())
            for node in result.values():
                for arg in node["inputs"].values():
                    if isinstance(arg, list):
                        assert arg[0] in result
            if mid == "wan-2.2-14b":
                assert result["14"]["inputs"]["end_at_step"] == result["7"]["inputs"]["start_at_step"]
            if mid == "ace-step-1.5":
                assert result["2"]["inputs"]["duration"] == result["5"]["inputs"]["seconds"]
