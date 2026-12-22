"""用真实 FFmpeg 合成双声道短片，跑完整本地分镜队列。"""
import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from bettercolab_backend import chain
from bettercolab_backend.gallery_manager import Artifact, GalleryManager
from bettercolab_backend.inference_engine import JobManager
from bettercolab_backend.recipe_manager import RecipeManager
from bettercolab_backend.workflows import load_graphs, compile_graph
from bettercolab_backend.ws_hub import EventHub
from test_queue_v12 import Engine


def test_refs_and_tail_only(tmp_path):
    manifest, variant = RecipeManager().variant("minimax-h3", "int8")
    graphs = load_graphs(tmp_path, manifest, variant)
    params = {"prompt": "海边", "seed": 5, "lastFrame": "end.png"}
    graph = compile_graph(graphs["flf2v"], variant, params)
    assert "15" not in graph and graph["5"]["inputs"]["last_frame"] == ["16", 0]
    graph = compile_graph(graphs["ref2v"], variant, {**params, "prompt": "@Video1 @Audio1",
                                                    "refVideo": "v.mp4", "refAudio": "a.wav"})
    assert graph["5"]["inputs"]["prompt"] == "<Video 1> <Audio 1>"
    assert graph["5"]["inputs"]["ref_videos.ref_video_1"] == ["18", 0]
    assert "15" not in graph and graph["19"]["inputs"]["audio"] == "a.wav"


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="需要本机 FFmpeg")
def test_chain_queue_real_media(tmp_path):
    clip = tmp_path / "test.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=96x64:rate=24:duration=2", "-f", "lavfi", "-i",
                    "sine=frequency=440:duration=2", "-ac", "2", "-c:a", "aac",
                    "-c:v", "libx264", str(clip)], check=True)

    class Video(Engine):
        async def wait_result(self, job_id, progress):
            return Artifact("video.mp4", "/tmp/video.mp4")

        async def download(self, artifact, target):
            shutil.copyfile(clip, target)
            self.running = False

    async def run():
        manifest, variant = RecipeManager().variant("minimax-h3", "int8")
        manager = JobManager(Video(), GalleryManager(), EventHub())
        config = {"backupToDrive": False, "localOutputDir": str(tmp_path)}
        shots = [{"prompt": "海边", "durationSec": 3}, {"prompt": "日落", "durationSec": 4}]
        await manager.change(paused=True)
        receipt = await manager.submit(manifest, variant, "t2v", {"prompt":"电影"}, config, shots=shots)
        with pytest.raises(ValueError):
            await manager.change(pending=list(reversed(manager.snapshot()["pending"])))
        await manager.change(paused=False)
        await manager.drain()
        assert all(job.status == "completed" for job in manager.jobs.values()), manager.hub.logs()
        items = manager.gallery.list_items(tmp_path)
        assert len(items) == 3, manager.hub.logs()
        second = next(i for i in items if i.segment == 2)
        assert Path(second.params["firstFrame"]).read_bytes().startswith(b"\x89PNG")
        merged = next(i for i in items if not i.segment)
        probe = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_streams",
                                                   "-of", "json", merged.localPath]))
        video, audio = probe["streams"]
        assert int(video["nb_frames"]) == 96 and audio["channels"] == 2
        assert 3.9 < float(audio["duration"]) < 4.2
        await manager.submit(manifest, variant, "i2v", {}, config, redrawId=second.id)
        await manager.drain()
        assert len(manager.engine.seen) == 3
        result = await chain.stitch(manager.gallery, tmp_path, receipt.batchId)
        assert result.params["segments"][1] != second.id
        assert Path(second.localPath).is_file()

    asyncio.run(run())
