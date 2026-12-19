"""Dotted IDs, template labels and fail-closed explicit candidate selection."""

import json

import pytest
from fastapi.testclient import TestClient

from bettercolab_backend.main import create_app
from bettercolab_backend.recipe_manager import RecipeError, RecipeManager, is_safe_model_id
from conftest import CONTRACT_ROOT


def test_catalog_preserves_all_templates():
    catalog = RecipeManager(CONTRACT_ROOT)
    templates = catalog.list_manifests()
    assert catalog.rejected == []
    assert [item["id"] for item in templates] == [
        "minimax-h3", "wan-2.1", "qwen-image-2.1", "flux-1-dev", "cosyvoice-2",
        "wan-2.2", "wan-2.2-14b", "flux-2-klein", "flux-kontext", "ace-step-1.5",
    ]
    assert {item["recipeStatus"] for item in templates} == {"template_needs_pin"}
    assert is_safe_model_id("wan-2.1")
    for unsafe in ("..", "../wan", "wan/2.1", "C:drive", "wan\\2.1", "wan."):
        assert not is_safe_model_id(unsafe)


def test_explicit_catalog_matches_wire_and_never_merges_bundled(tmp_path, monkeypatch):
    bundled = RecipeManager(CONTRACT_ROOT)
    selection = bundled.get("wan-2.1")
    selection["summary"] = "Explicit candidate selection fixture"
    candidate = tmp_path / "candidate.json"
    candidate.write_text(json.dumps({"models": [selection]}), encoding="utf-8")
    monkeypatch.setenv("BETTERCOLAB_CATALOG_PATH", str(candidate))
    app = create_app(contracts_root=CONTRACT_ROOT, state_dir=tmp_path / "state")
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        response = client.get("/api/v1/models")
        assert response.status_code == 200
        assert response.json()["models"] == [{"manifest": selection, "verifyByVariant": {}}]


def test_explicit_catalog_fails_closed_on_duplicate_or_invalid_record(tmp_path):
    item = RecipeManager(CONTRACT_ROOT).get("wan-2.1")
    candidate = tmp_path / "candidate.json"
    for models in ([item, item], [item, dict(item, recipeStatus="verified_for_cpu")]):
        candidate.write_text(json.dumps({"models": models}), encoding="utf-8")
        with pytest.raises(RecipeError, match="explicit catalog rejected"):
            RecipeManager(CONTRACT_ROOT, catalog_path=candidate)
