"""Exercise actual reviewers, paired comparisons and the report CLI offline."""
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from evoagent.agent.reviewers import Reviewer
from evoagent.domain.models import Finding, Severity
from evoagent.evaluation.evolution import RegressionEvaluator
from evoagent.evaluation.evolution_proof import render_markdown, run_prompt_evolution_proof
from evoagent.evaluation.experiments import AccuracyExperimentSuite, SkillEvolutionExperimentSuite
from evoagent.evaluation.harness import comparison_summary
from evoagent.evaluation.v2 import ProductionEvaluationHarness, paired_bootstrap_comparison
from scripts import run_controlled_experiments, run_real_model_evaluation


def sample(i, action="hit", risk=True, split="validation"):
    return {
        "id": str(i), "name": str(i), "repository": "demo/%d" % i,
        "source": {"kind": "public-github-pr"}, "split": split, "pull_request": i,
        "diff": "--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+%s\n" % action,
        "expected_findings": [{
            "path": "a.py", "start_line": 1, "end_line": 1, "severity": "high",
            "cwe": "CWE-532", "should_comment": True,
        }] if risk else [],
        "expected": [{
            "path": "a.py", "line": 1, "min_severity": "high",
            "rule_id": "REL-DEBUG-PRINT",
        }] if risk else [],
        "label_status": "labeled" if risk else "confirmed_clean",
    }


class Replay(Reviewer):
    name = "offline"

    def review(self, diff, parsed):
        if "+down" in diff:
            raise RuntimeError("provider unavailable")
        if "+silent" in diff:
            return []
        return [Finding(
            "REL-DEBUG-PRINT", Severity.HIGH, "Debug", "Debug print",
            "a.py", 1, "print(x)", "Remove", "Check output", 0.9,
        )]


class MetricSupportTests(unittest.TestCase):
    def setUp(self):
        self.harness = ProductionEvaluationHarness()
        self.prompt = RegressionEvaluator(lambda _: Replay())

    def test_zero_cases_give_no_rates(self):
        report = self.harness.run(Replay(), [])
        for metrics in (report["metrics"], report["by_split"]["holdout"]):
            for key in (
                "recall", "precision", "f1", "high_risk_recall", "severity_accuracy",
                "clean_accuracy", "exact_line_accuracy", "evidence_accuracy",
                "execution_success_rate", "failure_rate", "invalid_comments_per_pr",
                "average_cost_usd_per_pr", "average_latency_ms_per_pr",
                "safe_fix_rate", "e2e_security_fix_rate", "static_repair_rate",
            ):
                self.assertIsNone(metrics[key], key)
        self.assertIsNone(self.prompt.run("p", [])["success_rate"])

    def test_clean_success_has_clean_accuracy_but_no_detection_evidence(self):
        rows = [sample(1, "silent", False)]
        pr = self.harness.run(Replay(), rows)["metrics"]
        for m in (pr, self.prompt.run("p", rows)):
            self.assertIsNone(m["precision"])
            self.assertIsNone(m["recall"])
            self.assertIsNone(m["severity_accuracy"])
            self.assertIsNone(m["f1"])
            self.assertEqual(1, m["clean_accuracy"])
        self.assertIsNone(pr["f1_normalized"])

    def test_no_prediction_differs_from_no_ground_truth(self):
        for row, expected in (
            (sample(1, "silent"), (None, 0, 0)),
            (sample(2, "hit", False), (0, None, 0)),
            (sample(3), (1, 1, 1)),
        ):
            pr = self.harness.run(Replay(), [row])["metrics"]
            for m in (pr, self.prompt.run("p", [row])):
                self.assertEqual(expected, (m["precision"], m["recall"], m["f1"]))
            self.assertEqual(expected, tuple(
                pr[key + "_normalized"] for key in ("precision", "recall", "f1")
            ))

    def test_cli_prints_na_and_writes_json_even_when_first_row_is_undefined(self):
        for first, text in (
            (sample(1, "silent", False), "cum_p=N/A cum_r=N/A cum_f1=N/A"),
            (sample(1, "silent"), "cum_p=N/A cum_r=0.0000 cum_f1=0.0000"),
            (sample(1, "down"), "cum_p=N/A cum_r=N/A cum_f1=N/A"),
            (sample(1), "cum_p=1.0000 cum_r=1.0000 cum_f1=1.0000"),
        ):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as root:
                data, out = Path(root) / "in", Path(root) / "out"
                data.write_text("\n".join(map(json.dumps, [first, sample(2)])), encoding="utf8")
                args = ["replay", "--dataset", str(data), "--output", str(out), "--api-key", "mock"]
                stream = StringIO()
                with patch.object(sys, "argv", args), redirect_stdout(stream), patch.object(
                    run_real_model_evaluation, "build_reviewer", return_value=Replay(),
                ):
                    run_real_model_evaluation.main()
                self.assertIn(text, stream.getvalue())
                metrics = json.loads(out.read_text(encoding="utf8"))["metrics"]
                self.assertEqual(1, metrics["precision"])
                self.assertIsNone(metrics["safe_fix_rate"])

    def test_failures_do_not_contribute_misses_or_clean_errors(self):
        rows = [sample(1), sample(2, "down"), sample(3, "down", False),
                sample(4, "silent", False)]
        pr = self.harness.run(Replay(), rows)
        prompt = self.prompt.run("p", rows)
        for m, rate in ((pr["metrics"], "execution_success_rate"), (prompt, "success_rate")):
            self.assertEqual(1, m["recall"])
            self.assertEqual(1, m["f1"])
            self.assertEqual(1, m["clean_accuracy"])
            self.assertEqual(2, m["execution_failures"])
            self.assertEqual(0.5, m[rate])
        self.assertEqual(2, pr["dataset"]["risk_cases"])
        self.assertEqual(2, pr["metrics"]["scored_cases"])
        self.assertEqual(1, pr["metrics"]["high_total"])
        self.assertEqual(0, pr["metrics"]["fn_normalized"])
        for result in (pr, prompt):
            self.assertEqual(0, result["case_results"][1]["fn"])
            self.assertIn("unavailable", result["case_results"][1]["error"])

    def test_failed_repair_cannot_leave_partial_match_credit(self):
        repairer = Mock()
        repairer.repair.side_effect = RuntimeError("repair failed")
        report = ProductionEvaluationHarness(repairer=repairer).run(Replay(), [sample(1)])
        row = report["case_results"][0]
        self.assertFalse(row["execution_success"])
        self.assertEqual(0, row["tp"])
        self.assertEqual([], row["matches"])
        self.assertIsNone(report["metrics"]["recall"])
        self.assertEqual(1, report["metrics"]["execution_failures"])

    def test_one_failure_blocks_accuracy_claim_and_comparison_despite_good_rates(self):
        rows = [sample(1, split="train"), sample(2), sample(3, split="holdout"),
                sample(4, "down", False)]
        suite = AccuracyExperimentSuite(minimum_real_cases=4)
        self.assertFalse(suite.run_real(rows, Replay())["production_claim_allowed"])
        repairer = Mock()
        repairer.repair.return_value = {
            "passed": True, "checks": [
                {"name": "repository-tests", "passed": True, "executed": True},
            ],
        }
        harness = ProductionEvaluationHarness(repairer=repairer)
        report = harness.run(Replay(), rows)
        result = comparison_summary(
            report, report, minimum_f1_improvement=0, minimum_execution_success=0,
        )
        self.assertFalse(result["release_gate"]["production_activation_allowed"])

    def test_undefined_protected_metrics_are_distinct_from_required_f1(self):
        suite = SkillEvolutionExperimentSuite(lambda _: Replay())
        missed = self.harness.run(Replay(), [sample(1, "silent")])
        hit = self.harness.run(Replay(), [sample(1)])
        absent = self.harness.run(Replay(), [sample(1, "silent", False)])
        self.assertTrue(suite._validation_gate(missed, hit)["passed"])
        self.assertFalse(suite._holdout_gate(hit, missed)["passed"])
        self.assertFalse(suite._holdout_gate(absent, absent)["passed"])
        self.assertIsNone(suite._validation_gate(absent, hit)["f1_improvement"])
        self.assertIn("clean_accuracy", suite._holdout_gate(hit, hit)["skipped_metrics"])

    def test_bootstrap_uses_common_successes_and_counts_defined_draws(self):
        left = self.harness.run(Replay(), [sample(1, "silent"), sample(2, "down")])
        right = self.harness.run(Replay(), [sample(1), sample(2, "silent")])
        result = paired_bootstrap_comparison(
            left, right, 200, metrics=("f1", "precision", "failure_rate"),
        )
        self.assertEqual(1, result["f1"]["delta"])
        self.assertEqual([1, 1], result["f1"]["ci95"])
        self.assertIsNone(result["precision"]["delta"])
        self.assertIsNone(result["precision"]["ci95"])
        self.assertEqual(0, result["precision"]["iterations"])
        self.assertEqual(-0.5, result["failure_rate"]["delta"])
        rows = [sample(1), sample(2, "silent", False)]
        same = self.harness.run(Replay(), rows)
        recall = paired_bootstrap_comparison(same, same, 200, metrics=("recall",))["recall"]
        self.assertTrue(0 < recall["iterations"] < 200)
        self.assertEqual([0, 0], recall["ci95"])

    def test_no_learning_signal_is_reported_without_assuming_a_candidate(self):
        rows = [sample(1), sample(2, split="holdout")]
        for row in rows:
            row["diff"] = row["diff"].replace("+hit", "+print(value)")
            row["expected_findings"][0]["rule_id"] = "REL-DEBUG-PRINT"
        with tempfile.TemporaryDirectory() as root:
            data = Path(root) / "rows.jsonl"
            data.write_text("\n".join(map(json.dumps, rows)), encoding="utf8")
            with patch("evoagent.evaluation.evolution_proof._collect_feedback", return_value=[]):
                result = run_prompt_evolution_proof(str(data), str(Path(root) / "proof.db"))
            self.assertFalse(result["release_gate"]["production_activation_allowed"])
            self.assertIsNone(result["validation"]["delta"]["f1"])
            self.assertIn("N/A", render_markdown(result))

    def test_controlled_summary_tolerates_missing_rates_and_deferred_round(self):
        metrics = dict.fromkeys((
            "precision", "recall", "f1", "high_risk_recall", "clean_accuracy",
            "static_repair_rate", "invalid_comments_per_pr", "average_llm_calls_per_pr",
        ))
        arms = {name: {"metrics": metrics} for name in (
            "single-llm", "single-llm-scanner", "multi-llm-no-critic",
            "full-agentic", "full-agentic-evolved-skill",
            "static-skill", "evolved-skill", "random-feedback-skill",
        )}
        summary = run_controlled_experiments.render_summary({
            "dataset": {"cases": 100, "split_counts": {"train": 59, "validation": 20, "holdout": 21}},
            "experiment_one": {"metrics": metrics},
            "experiment_two": {"arms": arms, "comparisons": {
                "scanner_vs_single": {"f1": {"delta": None}},
            }},
            "experiment_three": {"runs": [{
                "arms": arms, "rounds": [{"decision": "deferred"}],
                "release_gate": {"evolved_skill": {"decision": "blocked"}},
            }]},
        })
        self.assertIn("N/A", summary)
        self.assertIn("deferred", summary)
        self.assertIn("59 / 20 / 21", summary)
