"""Offline contract tests for the exact managed Drive cleanup payload.
Only TemporaryDirectory fixtures are used. No mount, SSH, account or network.
"""
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

src = Path(__file__).resolve().parents[1] / "src/deploy/cleanup_remote.py"
spec = importlib.util.spec_from_file_location("remote_cleanup", src)
impl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(impl)


class CleanupPayloadTests(unittest.TestCase):
    def test_residuals_and_idempotence(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            v = base / "model/v"
            v.mkdir(parents=True)
            names = ["model/v/file" + suffix for suffix in [".part", ".tmp", ".aria2"]]
            for name in [*names, "model/v/file", "model/v/unrelated.tmp"]:
                (base / name).write_bytes(b"abc")
            self.assertEqual(impl.clean(tmp, names), {"deletedFiles": 3, "freedBytes": 9})
            self.assertEqual(impl.clean(tmp, names), {"deletedFiles": 0, "freedBytes": 0})
            self.assertEqual((v / "unrelated.tmp").read_bytes(), b"abc")
            self.assertEqual((v / "file").read_bytes(), b"abc")

    def test_rejects_unmanaged_relative_path(self):
        with TemporaryDirectory() as tmp:
            for paths in [["../personal.png"], ["/outside/work"], ["a", "a"]]:
                with self.assertRaises(ValueError):
                    impl.clean(tmp, paths)

    def test_rejects_links_before_any_unlink(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            models = root / "models"
            outputs = root / "outputs"
            models.mkdir()
            outputs.mkdir()
            (models / "weight").write_bytes(b"w")
            (outputs / "work.png").write_bytes(b"art")
            (models / "replaced").symlink_to(outputs, target_is_directory=True)
            with self.assertRaises(OSError):
                impl.clean(str(models), ["weight", "replaced/work.png"])
            (models / "residual.tmp").symlink_to(outputs / "work.png")
            with self.assertRaises(ValueError):
                impl.clean(str(models), ["weight", "residual.tmp"])
            import os
            os.link(outputs / "work.png", models / "stale.tmp")
            with self.assertRaises(ValueError):
                impl.clean(str(models), ["weight", "stale.tmp"])
            self.assertEqual((models / "weight").read_bytes(), b"w")
            self.assertEqual((outputs / "work.png").read_bytes(), b"art")


if __name__ == "__main__":
    unittest.main()
