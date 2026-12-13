import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.fingerprint_archive import fingerprint


class FingerprintTests(unittest.TestCase):
    def _archive(self, root: Path) -> Path:
        archive = root / "archive"
        (archive / "nested").mkdir(parents=True)
        (archive / "a.md").write_text("alpha\n")
        (archive / "nested" / "b.txt").write_text("beta\n")
        (archive / ".git").mkdir()
        (archive / ".git" / "config").write_text("noise\n")
        return archive

    def test_records_every_file_except_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            record = fingerprint(self._archive(Path(tmp)))
            paths = [entry["path"] for entry in record["entries"]]
            self.assertEqual(paths, ["a.md", "nested/b.txt"])
            self.assertEqual(record["files"], 2)
            self.assertEqual(record["bytes"], len("alpha\n") + len("beta\n"))

    def test_hash_is_stable_and_content_sensitive(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = self._archive(Path(tmp))
            first = fingerprint(archive)["archive_sha256"]
            self.assertEqual(first, fingerprint(archive)["archive_sha256"])

            (archive / "a.md").write_text("alphb\n")
            self.assertNotEqual(first, fingerprint(archive)["archive_sha256"])

    def test_rename_changes_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = self._archive(Path(tmp))
            first = fingerprint(archive)["archive_sha256"]
            (archive / "a.md").rename(archive / "c.md")
            self.assertNotEqual(first, fingerprint(archive)["archive_sha256"])

    def test_does_not_modify_the_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = self._archive(Path(tmp))
            before = sorted(p.relative_to(archive).as_posix() for p in archive.rglob("*"))
            fingerprint(archive)
            after = sorted(p.relative_to(archive).as_posix() for p in archive.rglob("*"))
            self.assertEqual(before, after)

    def test_missing_directory_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(NotADirectoryError):
                fingerprint(Path(tmp) / "nope")

    def test_record_is_json_serialisable(self):
        with tempfile.TemporaryDirectory() as tmp:
            record = fingerprint(self._archive(Path(tmp)))
            self.assertIn("archive_sha256", json.loads(json.dumps(record)))


if __name__ == "__main__":
    unittest.main()
