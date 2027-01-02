"""Check that all experiment reports describe the rows they actually score."""
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from evoagent.adapters.stores.sqlite.store import TaskStore
from evoagent.domain.models import Finding, Severity
from evoagent.evaluation.evolution import EvolutionEngine, RegressionEvaluator
from evoagent.evaluation.evolution_proof import run_prompt_evolution_proof
from evoagent.evaluation.experiments import prepare_controlled_experiment_cases
from evoagent.evaluation.harness import EndToEndEvaluationHarness, dataset_fingerprint
from evoagent.evaluation.skill_evolution import SkillEvolutionEngine
from scripts import run_controlled_experiments as controlled


DIFF = "--- a/a.py\n+++ b/a.py\n@@ -0,0 +1,2 @@\n+print(value)\n+value = 1\n"
TRUTH = {"path": "a.py", "line": 1, "rule_id": "REL-DEBUG-PRINT"}


def fixture(i):
    return {
        "id": str(i), "diff": DIFF, "split": "validation", "pull_request": i,
        "repository": "demo/r%d" % (i % 10), "source": {"kind": "offline-fixture"},
        "expected_findings": [],
    }


class DatasetContractTests(unittest.TestCase):
    def test_validate_all_splits_before_any_review(self):
        for invalid in ("test", None, [], "HOLDOUT", ""):
            reviewer = Mock()
            reviewer.review_case.return_value = []
            with self.subTest(split=invalid), self.assertRaisesRegex(ValueError, "split"):
                EndToEndEvaluationHarness().run(reviewer, [fixture(1), dict(fixture(2), split=invalid)])
            reviewer.review_case.assert_not_called()

    def test_controlled_adapter_rejects_bad_split_before_remapping(self):
        cases = [fixture(i) for i in range(100)]
        cases[-1]["split"] = "test"
        with self.assertRaisesRegex(ValueError, "split"):
            prepare_controlled_experiment_cases(cases)

    def test_experiment_one_uses_same_rows_as_other_experiments(self):
        with tempfile.TemporaryDirectory() as root:
            data, out = Path(root) / "in.jsonl", Path(root) / "out.json"
            rows = [fixture(i) for i in range(100)]
            rows[0]["repository"] = "demo/r9"
            data.write_text("\n".join(map(json.dumps, rows)), encoding="utf8")
            argv = ["run", "--dataset", str(data), "--output", str(out)]
            with patch.object(sys, "argv", argv), redirect_stdout(StringIO()), patch.object(
                controlled.SkillEvolutionExperimentSuite, "run",
                return_value={"runs": [{"final_artifacts": {"evolved": {}}}]},
            ) as skill, patch.object(controlled, "experiment_reviewer_factories"), patch.object(
                controlled, "FairAblationSuite",
            ) as ablation, patch.object(controlled, "render_summary", return_value=""):
                ablation.return_value.run.return_value = {}
                controlled.main()
            experiment = json.loads(out.read_text(encoding="utf8"))
            report = experiment["experiment_one"]["report"]
            counts = {"train": 59, "validation": 20, "holdout": 21}
            self.assertEqual(counts, experiment["dataset"]["split_counts"])
            self.assertEqual(counts, {k: v["cases"] for k, v in report["by_split"].items()})
            for call in (ablation.return_value.run, skill):
                self.assertEqual(report["dataset"]["sha256"], dataset_fingerprint(call.call_args.args[0]))

    def test_deferred_prompt_and_skill_retain_counts_and_protect_holdout(self):
        with tempfile.TemporaryDirectory() as root:
            store = TaskStore(str(Path(root) / "db"))
            for split in ("validation", "holdout"):
                store.save_evaluation_case(split + "-risk", split, DIFF, [TRUTH, dict(TRUTH, line=2)])
                store.save_evaluation_case(split + "-clean", split, DIFF, [])
            prompt = EvolutionEngine(store, seed_defaults=False)
            skill = SkillEvolutionEngine(store)
            for result in (
                prompt.propose("llm-review", "Review the diff and return JSON with severity, fix and test."),
                skill.propose("example", skill.empty_artifact("example")),
            ):
                self.assertEqual("deferred", result["decision"])
                for field in ("baseline", "candidate", "baseline_holdout", "candidate_holdout"):
                    m = result[field]
                    self.assertEqual((2, 1, 1, 2), (
                        m["cases"], m["positive_cases"], m["clean_cases"], m["expected_findings"],
                    ))
                    if "holdout" in field:
                        self.assertNotIn("case_results", m)
                        self.assertNotIn("holdout-risk", json.dumps(m))

    def test_invalid_boolean_and_split_are_rejected_during_prompt_replay(self):
        for flag in ("false", 0, None):
            expected = [dict(TRUTH, should_comment=flag)]
            with self.assertRaisesRegex(ValueError, "should_comment"):
                EvolutionEngine.validate_case("row", DIFF, expected)
            with self.assertRaisesRegex(ValueError, "should_comment"):
                RegressionEvaluator(lambda _: Mock()).run("p", [
                    {"name": "row", "diff": DIFF, "expected": expected},
                ])
        with self.assertRaisesRegex(ValueError, "split"):
            RegressionEvaluator(lambda _: Mock()).run("p", [
                {"name": "row", "diff": DIFF, "expected": [], "split": "test"},
            ])

    def test_reviewed_but_not_actionable_is_neither_clean_nor_missed(self):
        reviewer = Mock(name="reviewer")
        prediction = Finding(TRUTH["rule_id"], Severity.MEDIUM, "t", "e", "a.py", 1, "x", "f", "t")
        reviewer.review.side_effect = [[], [prediction], [prediction], []]
        ignored = dict(TRUTH, should_comment=False)
        labels = [[ignored], [ignored], [TRUTH, dict(ignored, line=2)], []]
        result = RegressionEvaluator(lambda _: reviewer).run("p", [
            {"name": str(i), "diff": DIFF, "expected": expected}
            for i, expected in enumerate(labels)
        ])
        self.assertEqual([], result["errors"])
        self.assertEqual((1, 1, 2, 1), (
            result["positive_cases"], result["clean_cases"],
            result["no_comment_cases"], result["expected_findings"],
        ))
        self.assertEqual((1, 0.5, 1), (
            result["clean_accuracy"], result["no_comment_accuracy"], result["scored_clean_cases"],
        ))
        self.assertEqual([(0, 0, 0), (0, 1, 0), (1, 0, 0), (0, 0, 0)], [
            (row["tp"], row["fp"], row["fn"]) for row in result["case_results"]
        ])

    def test_proof_preserves_labels_and_only_collects_actionable_misses(self):
        rows = [fixture(i) for i in range(3)]
        rows[-1]["split"] = "holdout"
        for i, row in enumerate(rows):
            row["expected_findings"] = [
                {"path": "a.py", "start_line": j, "end_line": j, "cwe": "CWE-328",
                 "rule_id": "SEC-WEAK-HASH", "severity": "medium", "should_comment": flag}
                for j, flag in enumerate([(i != 1), False], 1)
            ]
        with tempfile.TemporaryDirectory() as root:
            data, db = Path(root) / "in.jsonl", Path(root) / "proof.db"
            data.write_text("\n".join(map(json.dumps, rows)), encoding="utf8")
            with patch("evoagent.evaluation.evolution_proof.PromptPolicyReviewer.review", return_value=[]):
                result = run_prompt_evolution_proof(str(data), str(db))
            store = TaskStore(str(db))
            saved = store.list_evaluation_cases("validation", True, 5)
            self.assertEqual([[False, False], [True, False]], sorted([
                [label["should_comment"] for label in row["expected"]] for row in saved
            ]))
            for row in saved:
                original = rows[int(row["name"].split("-")[-1])]["expected_findings"]
                for label, source in zip(row["expected"], original):
                    self.assertEqual(source, {key: label[key] for key in source})
            self.assertEqual(1, result["feedback"]["missed_findings"])

    def test_skill_catalog_is_derived_only_from_actionable_training_rows(self):
        rows = []
        for i, split in enumerate(("train", "train", "holdout", "validation")):
            label = dict(TRUTH, rule_id="RULE-%s" % i, severity="medium", should_comment=i != 1)
            rows.append(dict(fixture(i), split=split, expected_findings=[label],
                             repair_validation={"risk_pattern": "print"}))
        with patch("evoagent.evaluation.experiments.load_controlled_pr_cases",
                   side_effect=AssertionError("unexpected fallback")):
            reviewer = controlled.ControlledSkillReviewer({}, rows)
        self.assertEqual({"RULE-0"}, set(reviewer.catalog))
