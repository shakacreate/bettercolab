"""Loopback and event-wire checks against the delivered schemas."""
import ast
import json
import sys
from pathlib import Path

import yaml
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker, ValidationError
import pytest
import uvicorn

from bettercolab_backend import main
from bettercolab_backend.ws_hub import EventHub
from conftest import CONTRACT_ROOT, SCHEMAS


def validate_response(response, path, method, status):
    doc = yaml.safe_load((SCHEMAS / "openapi.yaml").read_text(encoding="utf-8"))
    assert response.status_code == status, response.text
    contract = doc["paths"][path][method]["responses"][str(status)]
    schema = contract.get("content", {}).get("application/json", {}).get("schema")
    if schema:
        Draft202012Validator({"components": doc["components"]} | schema,
                             format_checker=FormatChecker()).validate(response.json())
    return response


def test_no_ipynb_generation(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    source_files = list((root / "src").rglob("*.py")) + list((root / "scripts").glob("*.py"))
    assert source_files and not any(root.rglob("*.ipynb"))
    for source in source_files:
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        strings = [node.value.casefold() for node in ast.walk(tree)
                   if isinstance(node, ast.Constant) and isinstance(node.value, str)]
        assert not any("gradio.live" in literal or "trycloudflare.com" in literal for literal in strings)
        # Inspect calls that can create notebook files, not comments mentioning the guardrail.
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                if name in {"open", "write", "write_text", "write_bytes", "dump", "write_notebook", "export_notebook"}:
                    assert not any(isinstance(p, ast.Constant) and isinstance(p.value, str)
                                   and ".ipynb" in p.value.casefold() for p in ast.walk(node)), source
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: calls.append(kwargs))
    monkeypatch.setattr(sys, "argv", ["bettercolab-backend"])
    main.main()
    monkeypatch.setattr(sys, "argv", ["bettercolab-backend", "--port", "19857"])
    main.main()
    assert [(x["host"], x["port"]) for x in calls] == [
        ("127.0.0.1", 8765), ("127.0.0.1", 19857)
    ]

    # Live ASGI application must expose only the contracted operations and WS endpoint.
    app = main.create_app(state_dir=tmp_path, contracts_root=CONTRACT_ROOT)
    docs = yaml.safe_load((SCHEMAS / "openapi.yaml").read_text(encoding="utf-8"))
    expected = {
        (path, verb.upper()) for path, methods in docs["paths"].items()
        for verb in methods
    }
    assert {(r.path, method) for r in app.routes for method in getattr(r, "methods", ())} == expected
    assert [r.path for r in app.routes if not getattr(r, "methods", None)] == ["/ws/events"]
    with TestClient(app, base_url="http://localhost:8765") as client:
        validate_response(client.get("/api/v1/health"), "/api/v1/health", "get", 200)


def test_ws_events_match_schema(tmp_path):
    schema = json.loads((SCHEMAS / "ws-events.schema.json").read_text(encoding="utf-8"))
    validate = Draft202012Validator(schema, format_checker=FormatChecker()).validate
    hub = EventHub(contracts_root=CONTRACT_ROOT)
    app = main.create_app(state_dir=tmp_path, contracts_root=CONTRACT_ROOT, hub=hub)
    payloads = {
        "telemetry.tick": {
            "vramUsedGb": 1, "vramTotalGb": 16, "ramUsedGb": 2, "ramTotalGb": 12,
            "driveUsedGb": 3, "driveTotalGb": 30, "cuRemaining": 20,
            "cuBurnRatePerHour": 1, "idleRemainingSeconds": 1799
        },
        "pipeline.update": {"overallStatus": "idle", "stages": []},
        "download.progress": {"modelId": "fixture", "variantId": "fp16", "currentFile": "x.bin",
                              "filePercent": 50, "overallPercent": 25, "speedMbps": 9.0, "etaSeconds": 2},
        "verify.result": {"modelId": "fixture", "variantId": "fp16", "passed": True,
                          "verifiedCount": 1, "totalCount": 1},
        "model.switched": {"modelId": "fixture", "variantId": "fp16"},
        "model.uninstalled": {
            "modelId": "fixture", "variantId": "fp16", "scope": "both", "cleanResidualsOnly": True,
            "deletedFiles": 1, "freedBytes": 7,
            "verifyReport": {"modelId": "fixture", "variantId": "fp16", "passed": False,
                             "verifiedCount": 0, "totalCount": 1, "missingBytes": 9,
                             "checkedAt": "2026-01-01T00:00:00Z", "files": []},
            "colabStatus": {"state": "connected", "gpuTier": "T4", "vramUsedGb": 0, "vramTotalGb": 16,
                            "ramUsedGb": 1, "ramTotalGb": 12, "driveUsedGb": 3, "driveTotalGb": 30,
                            "cuRemaining": 20, "cuBurnRatePerHour": 1, "idleRemainingSeconds": 1800}
        },
        "queue.updated": {"pending": ["a"], "paused": False, "autoDisconnect": False,
                          "pauseOnError": True, "releasing": False},
        "job.progress": {"jobId": "abc", "progress": 0.5, "stepLabel": "sampling"},
        "job.completed": {"jobId": "abc", "localOutputPath": "fixture.png"},
        "job.failed": {"jobId": "abc", "errorMessage": "fixture"},
    }
    assert set(payloads) | {"log.entry"} == set(schema["properties"]["type"]["enum"])
    with TestClient(app, base_url="http://localhost:8765") as client:
        with client.websocket_connect("ws://127.0.0.1:8765/ws/events") as socket:
            for kind, payload in payloads.items():
                client.portal.call(hub.publish, kind, payload)
                actual = socket.receive_json()
                validate(actual)
                assert actual["type"] == kind
                assert actual["payload"] == payload
            client.portal.call(hub.log, "WARN", "runtime", "fixture reason")
            actual = socket.receive_json()
            validate(actual)
            assert actual["type"] == "log.entry"
            assert actual["payload"]["level"] == "WARN"
            with pytest.raises(ValidationError):
                client.portal.call(hub.publish, "telemetry.tick", {})



def test_fast_websocket_disconnects_drain_subscribers(tmp_path):
    app = main.create_app(state_dir=tmp_path)
    with TestClient(app, base_url="http://localhost:8765") as client:
        for _ in range(30):
            with client.websocket_connect("ws://localhost:8765/ws/events") as socket:
                socket.send_text("heartbeat")
        assert not app.state.hub._subscribers
