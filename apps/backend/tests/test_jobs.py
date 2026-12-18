"""Real job manager and on-disk gallery, with deterministic remote I/O."""
import asyncio
import json
from pathlib import Path

from bettercolab_backend.gallery_manager import GalleryManager
from bettercolab_backend.inference_engine import Artifact, JobManager
from conftest import Recorder


_ARTIFACT = b"fixture image bytes (not a real image)"


class EngineTransport:
    def __init__(self):
        self.calls = []

    async def load_model(self, manifest, variant):
        self.calls.append(("load", manifest["id"]))

    async def unload_current(self):
        self.calls.append(("unload",))

    async def submit_job(self, task_id, params):
        self.calls.append(("submit", task_id, params))
        return "remote-test-1"

    async def cancel_job(self, job_id):
        self.calls.append(("cancel", job_id))

    async def wait_result(self, job_id, progress):
        self.calls.append(("wait", job_id))
        return Artifact(filename="test.png", remote_path="/content/engine/output/test.png")

    async def download(self, artifact, target: Path):
        self.calls.append(("download", target))
        with target.open("xb") as out:  # Same no-overwrite contract as the SSH fetcher.
            out.write(_ARTIFACT)

    async def backup(self, artifact, destination: str):
        self.calls.append(("backup", destination))


def _submit(models, temp, backup):
    manifests, _ = models
    model = manifests[0]
    transport = EngineTransport()
    hub = Recorder()
    gallery = GalleryManager()
    manager = JobManager(transport, gallery, hub)
    output = temp / "exports"

    async def check():
        cfg = {"localOutputDir": str(output), "backupToDrive": backup}
        job = await manager.submit(model, model["variants"][0], "t2i",
                                   {"prompt": "test prompt", "seed": 17}, cfg)
        await asyncio.wait_for(manager.drain(), 2)
        result = manager.jobs[_get(job, "id")]
        assert _get(result, "status") == "completed", result
        return result

    return output, asyncio.run(check()), gallery, transport


def _get(obj, key):
    return obj[key] if isinstance(obj, dict) else getattr(obj, key)


def test_job_downloads_to_local_dir(models, tmp_path):
    output, job, gallery, transport = _submit(models, tmp_path, backup=False)
    path = Path(_get(job, "localOutputPath"))
    assert path.is_relative_to(output)
    assert path.suffix == ".png" and "model-a" in path.name and "17" in path.name
    assert path.read_bytes() == _ARTIFACT
    assert len([x for x in transport.calls if x[0] == "download"]) == 1
    job_id = _get(job, "id")
    meta = json.loads((output / "bettercolab_meta" / f"{job_id}.json").read_text())
    assert meta["recipeVersion"] == "fixture-pinned"
    assert meta["params"]["prompt"] == "test prompt"
    items = gallery.list_items(output)
    assert len(items) == 1 and _get(items[0], "localPath") == str(path)


def test_job_optional_drive_backup(models, tmp_path):
    output, job, gallery, transport = _submit(models, tmp_path / "backup", backup=True)
    destinations = [call[1] for call in transport.calls if call[0] == "backup"]
    assert len(destinations) == 1
    assert "/MyDrive/BetterColab/outputs/model-a/" in destinations[0] + "/"
    item = gallery.list_items(output)[0]
    assert _get(item, "driveBackedUp") is True
    assert "/MyDrive/BetterColab/outputs/model-a/" in _get(item, "driveBackupPath")
    assert Path(_get(job, "localOutputPath")).read_bytes() == _ARTIFACT

    without_output, without_job, without_gallery, without_transport = _submit(
        models, tmp_path / "local-only", backup=False
    )
    assert not any(call[0] == "backup" for call in without_transport.calls)
    assert _get(without_gallery.list_items(without_output)[0], "driveBackedUp") is False
    assert Path(_get(without_job, "localOutputPath")).read_bytes() == _ARTIFACT
