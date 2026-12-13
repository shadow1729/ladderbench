import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.import_runs import import_source

INSTRUCTION = "# Example task\n\nThe task passes if SCORE is at least 90.00.\n"


def make_task(root: Path) -> Path:
    task = root / "tasks" / "biology" / "example-task"
    task.mkdir(parents=True)
    (task / "task.toml").write_text('slug = "example-task"\n')
    (task / "instruction.md").write_text(INSTRUCTION)
    return task


def make_trial(
    root: Path,
    name: str,
    *,
    agent: str = "codex",
    model: str = "model-x",
    reward: float = 0.5,
    verdict: str = "FAIL",
    started: str = "2026-12-01T10:00:00",
) -> Path:
    trial = root / "example" / "jobs" / "job-1" / name
    (trial / "verifier").mkdir(parents=True)
    payload = {
        "agent_info": {
            "name": agent,
            "version": "1.2.3",
            "model_info": {"name": model, "provider": "openrouter"},
        },
        "verifier_result": {"rewards": {"reward": reward}},
        "config": {"agent": {"kwargs": {"reasoning_effort": "medium"}}},
        "started_at": started,
        "finished_at": "2026-12-01T10:10:00",
    }
    (trial / "result.json").write_text(json.dumps(payload))
    score = reward * 100
    (trial / "verifier" / "verifier.log").write_text(
        f"SCORE {score:.6f} / 100\n{verdict}\n"
    )
    return trial


class ImportRunsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.tasks = make_task(self.root)
        self.source = self.root / "probes"
        (self.source / "example").mkdir(parents=True)
        (self.source / "example" / "instruction.md").write_text(INSTRUCTION)

    def tearDown(self):
        self.tmp.cleanup()

    def test_imports_one_record_and_reports_the_bar(self):
        make_trial(self.source, "trial-a")
        records, notes = import_source(self.source, self.root / "tasks")
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["task"], "ladder/biology/example-task")
        self.assertEqual(record["model"], "model-x")
        self.assertEqual(record["model_version"], "openrouter/model-x")
        self.assertEqual(record["agent"], "codex/1.2.3")
        self.assertEqual(record["seed"], 1)
        self.assertEqual(record["score"], 50.0)
        self.assertEqual(record["bar"], 90.0)
        self.assertIs(record["passed"], False)
        self.assertEqual(record["pass_source"], "verifier")
        self.assertEqual(record["run_utc"], "2026-12-01T10:00:00Z")
        self.assertEqual(record["runtime_s"], 600.0)
        self.assertEqual(record["gate"], "UNDERDETERMINED")
        self.assertEqual(record["audit"], "pending")
        self.assertEqual(notes, [f"{record['task']}: bar 90 read from instruction.md"])

    def test_oracle_trials_are_skipped(self):
        make_trial(self.source, "oracle", agent="oracle", reward=0.99, verdict="PASS")
        records, _ = import_source(self.source, self.root / "tasks")
        self.assertEqual(records, [])

    def test_unreadable_redacted_field_is_tolerated(self):
        trial = make_trial(self.source, "trial-b")
        path = trial / "result.json"
        text = path.read_text().replace('"openrouter"', "[REDACTED]")
        path.write_text(text)
        records, _ = import_source(self.source, self.root / "tasks")
        self.assertEqual(len(records), 1)
        # The provider was redacted, so the model name alone identifies it.
        self.assertEqual(records[0]["model_version"], "model-x")

    def test_bar_falls_back_to_the_instruction(self):
        (self.tasks / "instruction.md").write_text(INSTRUCTION)
        make_trial(self.source, "trial-c", reward=0.95, verdict="PASS")
        records, notes = import_source(self.source, self.root / "tasks")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["bar"], 90.0)
        self.assertIn("bar 90 read from instruction.md", " ".join(notes))
        self.assertIs(records[0]["passed"], True)

    def test_trials_without_a_verdict_or_bar_are_skipped(self):
        text = "# No criterion here\n"
        (self.tasks / "instruction.md").write_text(text)
        (self.source / "example" / "instruction.md").write_text(text)
        make_trial(self.source, "trial-d", verdict="", reward=0.5)
        records, notes = import_source(self.source, self.root / "tasks")
        self.assertEqual(records, [])
        self.assertTrue(any("skipped" in note for note in notes))

    def test_tasks_are_matched_by_instruction_hash(self):
        (self.source / "example" / "instruction.md").write_text("# Different task\n")
        make_trial(self.source, "trial-e")
        records, _ = import_source(self.source, self.root / "tasks")
        self.assertEqual(records, [])

    def test_seeds_follow_run_time(self):
        make_trial(self.source, "trial-2", started="2026-12-02T10:00:00")
        make_trial(self.source, "trial-1", started="2026-12-01T10:00:00")
        records, _ = import_source(self.source, self.root / "tasks")
        late = next(r for r in records if r["run_utc"].startswith("2026-12-02"))
        early = next(r for r in records if r["run_utc"].startswith("2026-12-01"))
        self.assertEqual((early["seed"], late["seed"]), (1, 2))


if __name__ == "__main__":
    unittest.main()
