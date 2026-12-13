import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.audit_public import audit
from tools.split_task import split_task
from tests.test_split_task import build_source


def failing(results) -> set[str]:
    return {name for name, ok, _ in results if not ok}


class AuditPublicTests(unittest.TestCase):
    def test_clean_split_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            public, private, _ = split_task(
                build_source(root), "biology", "demo-task", out=root / "benchmark"
            )
            self.assertEqual(failing(audit(public, private)), set())

    def test_author_keys_in_public_task_toml_caught(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            public, private, _ = split_task(
                build_source(root), "biology", "demo", out=root / "benchmark"
            )
            toml = public / "task.toml"
            toml.write_text(
                toml.read_text().replace(
                    "[metadata]",
                    '[metadata]\nsolution_explanation = "the oracle route"',
                )
            )
            self.assertIn("no author keys", failing(audit(public, private)))

    def test_private_filename_mention_caught(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            public, private, _ = split_task(
                build_source(root), "biology", "demo", out=root / "benchmark"
            )
            (private / "hidden_oracle_data.json").write_text("{}")
            (public / "instruction.md").write_text(
                "use hidden_oracle_data.json to solve it\n"
            )
            self.assertIn(
                "no private filename mentioned", failing(audit(public, private))
            )

    def test_hidden_label_array_caught(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            public, private, _ = split_task(
                build_source(root), "biology", "demo", out=root / "benchmark"
            )
            path = public / "environment" / "data" / "room.npz"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("inputs.npy", b"")
                archive.writestr("fault_truth.npy", b"")
            found = failing(audit(public, private))
            self.assertIn("no hidden-label arrays", found)

    def test_grading_dir_in_public_caught(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            public, private, _ = split_task(
                build_source(root), "biology", "demo", out=root / "benchmark"
            )
            target = public / "solution"
            target.mkdir()
            (target / "solve.py").write_text("print('answer')\n")
            self.assertIn("no grading dirs", failing(audit(public, private)))

    def test_missing_canary_caught(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            public, private, _ = split_task(
                build_source(root), "biology", "demo", out=root / "benchmark"
            )
            (public / ".canary").unlink()
            self.assertIn("has .canary", failing(audit(public, private)))

    def test_tampered_tree_caught(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            public, private, _ = split_task(
                build_source(root), "biology", "demo", out=root / "benchmark"
            )
            (public / "instruction.md").write_text("a different instruction\n")
            self.assertIn("manifest matches tree", failing(audit(public, private)))

    def test_default_private_path_resolves(self):
        """Regression: the default path used to point at tasks/private."""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            public, private, _ = split_task(
                build_source(root), "biology", "demo", out=root / "benchmark"
            )
            (private / "hidden_oracle_data.json").write_text("{}")
            (public / "instruction.md").write_text(
                "use hidden_oracle_data.json to solve\n"
            )
            # No private argument: the tool must find benchmark/private/demo.
            self.assertIn(
                "no private filename mentioned", failing(audit(public))
            )

    def test_generic_prose_words_are_not_tokens(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            public, private, _ = split_task(
                build_source(root), "biology", "demo", out=root / "benchmark"
            )
            (private / "solve.py").write_text("print(1)\n")
            (private / "truth.csv").write_text("1\n")
            (public / "instruction.md").write_text(
                "Solve the task and report the truth as prose.\n"
            )
            found = failing(audit(public, private))
            # "solve" / "truth" in prose are ordinary English, not a leak.
            self.assertNotIn("no private filename mentioned", found)
            # A full basename is specific enough to count.
            (public / "instruction.md").write_text("see truth.csv for labels\n")
            self.assertIn(
                "no private filename mentioned",
                failing(audit(public, private)),
            )


if __name__ == "__main__":
    unittest.main()
