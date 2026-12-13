import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.check_results import check_file

ROOT = Path(__file__).resolve().parents[1]


class ExampleRecordsTests(unittest.TestCase):
    def test_example_records_match_the_published_schema(self):
        """The demo file is the schema reference; it must stay valid."""

        errors = check_file(ROOT / "examples" / "runs.jsonl", strict=True)
        self.assertEqual(errors, [])

    def test_example_records_use_a_placeholder_task(self):
        import json

        for line in (ROOT / "examples" / "runs.jsonl").read_text().splitlines():
            if line.strip():
                self.assertIn("example-task", json.loads(line)["task"])


if __name__ == "__main__":
    unittest.main()
