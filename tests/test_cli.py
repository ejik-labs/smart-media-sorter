"""Тесты консольного и пакетного режимов."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from photosort import batch, cli, core
import smart_media_sorter
from test_core import make_jpeg


class CliBatchTests(unittest.TestCase):
    def test_public_package_version(self):
        self.assertEqual(smart_media_sorter.__version__, "1.3.0")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="photosort_cli_"))
        self.one = self.tmp / "one"
        self.two = self.tmp / "two"
        self.out = self.tmp / "out"
        self.one.mkdir()
        self.two.mkdir()
        make_jpeg(self.one / "a.jpg")
        make_jpeg(self.two / "b.jpg")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_batch_plans_each_source_separately(self):
        result = batch.run_batch(
            [self.one, self.two], self.out,
            core.Options(visual_analysis=False), apply=False)
        self.assertEqual(len(result.items), 2)
        self.assertFalse(result.errors)
        self.assertEqual(result.items[0].destination, self.out / "one (отсортировано)")
        self.assertEqual(result.items[1].destination, self.out / "two (отсортировано)")
        self.assertIsNotNone(result.items[0].plan)
        self.assertFalse(result.items[0].destination.exists())

    def test_cli_preview_and_apply(self):
        code = cli.main([
            str(self.one), "-d", str(self.out), "--no-visual",
            "--layout", "year", "--report", str(self.tmp / "report.txt"),
        ])
        self.assertEqual(code, 0)
        self.assertFalse((self.out / "one (отсортировано)").exists())
        self.assertTrue((self.tmp / "report.txt").is_file())

        code = cli.main([
            str(self.one), "-d", str(self.out), "--no-visual",
            "--layout", "year", "--apply", "--yes",
        ])
        self.assertEqual(code, 0)
        self.assertTrue((self.out / "one (отсортировано)" / "2024" / "a.jpg").is_file())


if __name__ == "__main__":
    unittest.main()
