"""Metis core without the models: reading files, cutting excerpts, indexing incrementally, scoring and the
retrieve pipeline. The sentence transformer and Laya are replaced by small deterministic stand-ins, so these run in
seconds on any machine (CI installs only requirements-ci.txt)."""

import hashlib
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "connector"))

from metis_mcp import core  # noqa: E402

SAMPLE = ROOT / "bench" / "sample" / "TechSolutions"
DIM = 64


class FakeEmbedder:
    """Hashed bag of words, scaled to length 1: texts sharing words point the same way."""

    def get_sentence_embedding_dimension(self):
        return DIM

    def encode(self, texts, **_):
        rows = np.zeros((len(texts), DIM), dtype=np.float32)
        for row, text in enumerate(texts):
            for word in core.words(text):
                rows[row, int(hashlib.md5(word.encode()).hexdigest(), 16) % DIM] += 1
            norm = np.linalg.norm(rows[row])
            if norm:
                rows[row] /= norm
        return rows


class FakeLaya:
    """Says an excerpt answers the question when it contains every word in `needles`."""

    def __init__(self, needles):
        self.needles = needles

    def predict_batch(self, states, _schema):
        return [{"answers": {"answers": {"noul": 0.9 if all(n in s["excerpt"].lower() for n in self.needles) else 0.02}}}
                for s in states]


class MetisTestCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="metis-test-"))
        self.saved = {name: getattr(core, name) for name in
                      ("HOME", "SETTINGS", "INDEX", "LOG", "VECTORS", "DECISIONS", "_embedder", "_embedder_name",
                       "agent", "choose", "trim_gpu")}
        core.HOME = self.home
        core.SETTINGS = self.home / "settings.json"
        core.INDEX = self.home / "index.json"
        core.LOG = self.home / "shared.json"
        core.VECTORS = self.home / "vectors"
        core.DECISIONS = self.home / "decisions.jsonl"
        core._embedder, core._embedder_name = FakeEmbedder(), "fake"
        core.trim_gpu = lambda: None
        core._vectors.clear()
        core._word_sets.clear()

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(core, name, value)
        core._vectors.clear()
        core._word_sets.clear()
        shutil.rmtree(self.home, ignore_errors=True)

    def share(self, *folders, on=True):
        core.save(core.SETTINGS, {"on": on, "folders": [str(folder) for folder in folders]})


class ReadingTests(MetisTestCase):
    def test_every_sample_file_type_is_read(self):
        kinds = {}
        for path in SAMPLE.rglob("*"):
            if path.suffix.lower() in core.FILE_TYPES:
                pieces = core.read_pieces(path)
                kinds.setdefault(path.suffix.lower(), 0)
                kinds[path.suffix.lower()] += sum(len(text.strip()) for _, text in pieces)
        for kind in (".md", ".txt", ".csv", ".json", ".pdf", ".docx", ".xlsx"):
            self.assertGreater(kinds.get(kind, 0), 0, f"no text read from {kind} files")

    def test_spreadsheet_rows_keep_their_column_names(self):
        pieces = core.read_pieces(SAMPLE / "HR" / "Employee_Directory.csv")
        self.assertTrue(all(":" in text for _, text in pieces))
        self.assertTrue(all(location.endswith("row") for location, _ in pieces))

    def test_excerpts_are_short_and_say_where_they_came_from(self):
        entry = core.index_file(SAMPLE / "Engineering" / "Architecture_Overview.md")
        self.assertGreater(len(entry["excerpts"]), 1)
        for excerpt in entry["excerpts"]:
            self.assertLessEqual(len(excerpt["text"]), core.CHUNK_CHARS)
            self.assertTrue(excerpt["at"])

    def test_an_unreadable_file_is_skipped_not_fatal(self):
        broken = self.home / "broken.pdf"
        broken.write_bytes(b"not a pdf")
        self.assertEqual(core.index_file(broken)["excerpts"], [])


class IndexingTests(MetisTestCase):
    def make_folder(self):
        folder = self.home / "shared"
        (folder / "node_modules").mkdir(parents=True)
        (folder / ".hidden").mkdir()
        (folder / "plan.md").write_text("The launch budget is 5200 dollars.", encoding="utf-8")
        (folder / "node_modules" / "skip.md").write_text("never indexed", encoding="utf-8")
        (folder / ".hidden" / "skip.md").write_text("never indexed", encoding="utf-8")
        (folder / "~$lock.docx").write_text("office lock file", encoding="utf-8")
        (folder / "photo.png").write_bytes(b"\x89PNG")
        return folder

    def test_only_shared_readable_files_are_indexed(self):
        folder = self.make_folder()
        self.share(folder)
        self.assertEqual(list(core.refresh()), [str(folder / "plan.md")])

    def test_unchanged_files_are_not_reread_and_removed_files_are_dropped(self):
        folder = self.make_folder()
        self.share(folder)
        core.refresh()
        reads = []
        original = core.index_file
        core.index_file = lambda path: reads.append(path) or original(path)
        try:
            core.refresh()
            self.assertEqual(reads, [])
            (folder / "plan.md").unlink()
            self.assertEqual(core.refresh(), {})
            self.assertEqual(list(core.VECTORS.glob("*.npy")), [])
        finally:
            core.index_file = original

    @unittest.skipIf(os.name == "nt", "creating symlinks on Windows needs Developer Mode")
    def test_a_link_to_a_file_outside_the_shared_folder_is_not_shared(self):
        folder = self.make_folder()
        secret = self.home / "private.txt"
        secret.write_text("not shared", encoding="utf-8")
        (folder / "link.txt").symlink_to(secret)
        self.share(folder)
        self.assertNotIn(str(folder / "link.txt"), core.refresh())


class RetrieveTests(MetisTestCase):
    def setUp(self):
        super().setUp()
        core.choose = lambda query, state, instructions, criteria, k: {label: 1 / (i + 1) for i, label in enumerate(criteria)}

    def test_turned_off_or_nothing_shared_finds_nothing(self):
        self.share(SAMPLE, on=False)
        self.assertFalse(core.retrieve("budget")["found"])
        self.share()
        self.assertFalse(core.retrieve("budget")["found"])

    def test_the_answering_excerpt_comes_back_with_its_file_and_location(self):
        self.share(SAMPLE / "Finance")
        core.agent = lambda: FakeLaya(["northwind"])
        answer = core.retrieve("What did we invoice Northwind Logistics?")
        self.assertTrue(answer["found"])
        self.assertLessEqual(len(answer["results"]), core.MAX_RESULTS)
        for result in answer["results"]:
            self.assertIn("northwind", result["context"].lower())
            self.assertTrue(Path(result["file"]).is_file())
            self.assertTrue(result["location"])

    def test_nothing_is_sent_when_no_excerpt_answers(self):
        self.share(SAMPLE / "Finance")
        core.agent = lambda: FakeLaya(["zebra crossing"])
        self.assertFalse(core.retrieve("Where is the zebra crossing?")["found"])

    def test_logged_lookups_record_the_decision(self):
        self.share(SAMPLE / "Finance")
        core.agent = lambda: FakeLaya(["northwind"])
        core.retrieve("What did we invoice Northwind Logistics?", log=True)
        self.assertTrue(core.DECISIONS.read_text(encoding="utf-8").strip())
        self.assertTrue(core.shared_today())


if __name__ == "__main__":
    unittest.main()
