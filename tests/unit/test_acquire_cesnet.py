"""Synthetic tests; no real network requests or project data required."""
import hashlib
import importlib.util
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve()
source = HERE.parent / "acquire_cesnet.py"
if not source.is_file():
    source = HERE.parents[2] / "scripts" / "acquire_cesnet.py"
spec = importlib.util.spec_from_file_location("acquire_cesnet", source)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class AcquisitionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / "data" / "raw" / "cesnet"
        self.data.mkdir(parents=True)
        self.archive = self.data / mod.FILE_NAME
        with zipfile.ZipFile(self.archive, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("aggregate.csv", "time,bytes\n2023-01-01T00:00:00Z,42\n")
        self.size = self.archive.stat().st_size
        self.md5 = hashlib.md5(self.archive.read_bytes(), usedforsecurity=False).hexdigest()
        self.record = {
            "id": 8053021, "doi": mod.DOI,
            "metadata": {"title": "CESNET-AGG23", "license": {"id": "cc-by-4.0"}},
            "files": [{"key": mod.FILE_NAME, "size": self.size,
                       "checksum": "md5:" + self.md5, "links": {"self": mod.URL}}],
        }
        self.meta = self.data / "zenodo_record.json"
        self.meta.write_text(json.dumps(self.record), encoding="utf-8")
        patches = patch.multiple(mod, SIZE=self.size, MD5=self.md5)
        patches.start()
        self.addCleanup(patches.stop)

    def test_optional_version_missing(self):
        self.assertEqual(mod.load_metadata(self.meta)["id"], 8053021)

    def test_wrong_doi_rejected(self):
        self.record["doi"] = "wrong"
        self.meta.write_text(json.dumps(self.record), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "DOI"):
            mod.load_metadata(self.meta)

    def test_wrong_size_rejected(self):
        with self.assertRaisesRegex(ValueError, "size"):
            mod.verify_archive(self.archive, self.size + 1, self.md5)

    def test_wrong_checksum_rejected(self):
        with self.assertRaisesRegex(ValueError, "MD5"):
            mod.verify_archive(self.archive, self.size, "0" * 32)

    def test_valid_archive_and_manifest(self):
        with patch.object(mod.subprocess, "run") as run:
            mod.acquire(self.root)
            run.assert_not_called()
        manifest = self.data / "acquisition_manifest.json"
        saved = json.loads(manifest.read_text())
        self.assertEqual(saved["member_count"], 1)
        self.assertEqual(saved["sha256"], hashlib.sha256(self.archive.read_bytes()).hexdigest())
        prev = manifest.read_bytes()
        mod.acquire(self.root)
        self.assertEqual(prev, manifest.read_bytes())

    def test_complete_partial_finalized(self):
        partial = self.archive.with_name(self.archive.name + ".part")
        self.archive.rename(partial)
        with patch.object(mod.subprocess, "run") as run:
            mod.acquire(self.root)
            run.assert_not_called()
        self.assertTrue(self.archive.exists())
        self.assertFalse(partial.exists())

    def test_unsafe_member_rejected(self):
        bad = self.data / "unsafe.zip"
        with zipfile.ZipFile(bad, "w") as z:
            z.writestr("../outside.csv", "bad")
        with self.assertRaisesRegex(ValueError, "Unsafe archive"):
            mod.verify_archive(bad, bad.stat().st_size, mod.digest(bad, "md5"))

    def test_mocked_download(self):
        payload = self.archive.read_bytes()
        self.archive.unlink()
        def mock_run(args, check):
            Path(args[args.index("-O") + 1]).write_bytes(payload)
        with patch.object(mod.shutil, "which", return_value="/usr/bin/wget"), patch.object(mod.subprocess, "run", side_effect=mock_run) as run:
            mod.acquire(self.root)
            run.assert_called_once()
        self.assertEqual(self.archive.read_bytes(), payload)


if __name__ == "__main__":
    unittest.main(verbosity=2)
