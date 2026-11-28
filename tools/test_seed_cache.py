import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import seed_cache as cache


class SeedCacheTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = self.root / "cache"
        self.image = "cleanroom:tag"
        self.image_id = "sha256:" + "a" * 64
        self.start_patch(patch.object(cache, "SUDO", ()))
        self.start_patch(patch.object(cache, "REFERENCE_UID", os.getuid()))
        self.extract = self.start_patch(patch.object(cache.pbench_submission, "seed_from_image",
                                                     side_effect=self.fake_extract))

    def start_patch(self, p):
        value = p.start()
        self.addCleanup(p.stop)
        return value

    @staticmethod
    def fake_extract(image_id, seed, binary):
        seed.mkdir(parents=True)
        (seed / "README").write_text("original")
        (seed / "compile.sh").write_text("#!/bin/sh\n")
        (seed / "compile.sh").chmod(0o755)
        binary.write_bytes(image_id.encode())

    def stage(self, name, image_id=None):
        output = self.root / name
        output.mkdir()
        return cache.stage(self.store, self.image, image_id or self.image_id, output)

    def test_concurrent_runs_use_one_extraction_and_independent_workspaces(self):
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(list(pool.map(self.stage, ("a", "b"))), [False, True])
        self.assertEqual(self.extract.call_count, 1)
        a, b = [self.root / x for x in ("a", "b")]
        (a / "_seed/README").write_text("run A edited this")
        self.assertEqual((b / "_seed/README").read_text(), "original")
        self.assertTrue((b / "_seed/compile.sh").stat().st_mode & 0o100)
        ref = a / "bin/executable"
        self.assertFalse(ref.is_symlink())
        self.assertTrue(ref.samefile(b / "bin/executable"))
        self.assertEqual(ref.stat().st_mode & 0o777, 0o111)
        archived = self.root / "archive/out/bin/executable"
        cache.share(ref, archived)
        self.assertTrue(archived.samefile(ref))
        metadata = json.loads((a / "reference.json").read_text())
        self.assertEqual(metadata["executable_sha256"], hashlib.sha256(self.image_id.encode()).hexdigest())
        self.assertFalse((a / "_seed/executable").exists())
        self.assertTrue(self.stage("c"))
        self.assertEqual((self.root / "c/_seed/README").read_text(), "original")

    def test_digest_or_extractor_change_forces_a_miss(self):
        self.assertFalse(self.stage("first"))
        self.image = "another:alias"
        self.assertTrue(self.stage("retag"))
        self.assertFalse(self.stage("different", "sha256:" + "b" * 64))
        revised = self.root / "revised.py"
        revised.write_text("updated extractor")
        with patch.object(cache.pbench_submission, "__file__", str(revised)):
            self.assertFalse(self.stage("updated"))
        self.assertEqual(self.extract.call_count, 3)

    def test_corrupt_seed_is_rejected_not_published_to_a_run(self):
        self.stage("first")
        seed = next(self.store.glob("*/seed/README"))
        seed.write_text("changed")
        with self.assertRaisesRegex(ValueError, "integrity mismatch"):
            self.stage("reject")
        self.assertFalse((self.root / "reject/_seed").exists())

    def test_failed_extraction_is_not_cached(self):
        self.extract.side_effect = RuntimeError("interrupted")
        with self.assertRaises(RuntimeError):
            self.stage("aborted")
        self.assertFalse(any(p.is_dir() for p in self.store.iterdir()))
        self.extract.side_effect = self.fake_extract
        self.assertFalse(self.stage("retry"))
