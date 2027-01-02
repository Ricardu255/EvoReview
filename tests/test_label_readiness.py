"""Regression tests for PR annotation state, scoring and production eligibility."""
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
from evoagent.evaluation.evolution_proof import run_prompt_evolution_proof
from evoagent.evaluation.experiments import AccuracyExperimentSuite
from evoagent.evaluation.harness import (
    EndToEndEvaluationHarness, comparison_summary, load_jsonl,
)
from evoagent.evaluation.v2 import (
    ProductionEvaluationHarness, paired_bootstrap_comparison, validate_real_dataset,
)
from scripts import import_github_pr_dataset, run_real_model_evaluation


DIFF = "--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+print(x)\n"


def case(number, split="validation", *, comments=(), **extra):
    return {
        "id": str(number), "repository": "demo/repo-%s" % number,
        "pull_request": number, "split": split, "diff": DIFF,
        "source": {"kind": "public-github-pr"},
        "expected_findings": [{
            "path": "a.py", "start_line": 1, "end_line": 1,
            "severity": "low", "cwe": "CWE-532", "should_comment": flag,
        } for flag in comments],
        **extra,
    }


class FixedReviewer(Reviewer):
    name = "fixed"

    def review(self, diff, parsed):
        return [Finding(
            "REL-DEBUG-PRINT", Severity.LOW, "Debug", "Debug print",
            "a.py", 1, "print(x)", "Remove", "Check output", 0.9,
        )]

    def evaluation_execution(self):
        return {"llm_calls": 1, "total_tokens": 7}


class LabelReadinessTests(unittest.TestCase):
    def test_unreviewed_predictions_do_not_change_scores_or_hide_execution(self):
        pending = case(3, accepted_comments=10)
        cases = [case(1, comments=(True,)), case(2, label_status="confirmed_clean"), pending]
        for harness in (EndToEndEvaluationHarness(), ProductionEvaluationHarness()):
            with self.subTest(harness=type(harness).__name__):
                report = harness.run(FixedReviewer(), cases)
                result = report["case_results"][-1]
                self.assertEqual(1, result["predicted"])
                self.assertTrue(result["execution_success"])
                self.assertEqual(0, result["fp"])
                self.assertEqual(0, result["fp_normalized"])
                self.assertEqual(1, report["dataset"]["unlabeled_cases"])
                for m in (report["metrics"], report["by_split"]["validation"]):
                    self.assertEqual((1, 1, 1), (
                        m["risk_cases"], m["clean_cases"], m["unlabeled_cases"],
                    ))
                    self.assertEqual(0.5, m["precision"])
                    self.assertEqual(0.5, m["precision_normalized"])
                    self.assertEqual(3, m["execution_successes"])
        self.assertEqual(0.5, report["metrics"]["invalid_comments_per_pr"])
        self.assertEqual(21, report["metrics"]["total_tokens"])
        self.assertIsNone(report["metrics"]["comment_acceptance_rate"])

    def test_only_controlled_fixtures_infer_clean_from_empty_labels(self):
        reviewer = Mock(name="silent")
        reviewer.review_case.return_value = []
        cases = [
            case(1), case(2, source={}), case(3, source={"kind": "private-historical-pr"}),
            case(4, source={"kind": "mutation-synthetic"}),
            case(5, source={"kind": "synthetic-controlled"}),
            case(6, source={"kind": "offline-fixture"}),
            case(7, source={"kind": "offline-fixture"}, label_status="unlabeled"),
            case(8, label_status="confirmed_clean"),
        ]
        report = EndToEndEvaluationHarness().run(reviewer, cases)
        self.assertEqual(4, report["metrics"]["clean_hits"])
        self.assertEqual(4, report["metrics"]["clean_hits_normalized"])
        self.assertEqual(4, report["metrics"]["unlabeled_cases"])
        self.assertEqual([False] * 3 + [True] * 3 + [False, True], [
            row["clean_hit"] for row in report["case_results"]
        ])

    def test_pending_blocks_production_even_with_enough_labelled_rows(self):
        records = [case(i, ("train", "validation", "holdout")[i % 3]) for i in range(300)]
        readiness = validate_real_dataset(records)
        self.assertFalse(readiness["ready"])
        self.assertEqual(300, readiness["unlabeled_cases"])
        self.assertEqual(0, readiness["clean_cases"])
        suite = AccuracyExperimentSuite(minimum_real_cases=3)
        records = [case(1, "train", label_status="confirmed_clean"),
                   case(2, comments=(True,)), case(3, "holdout", comments=(True,)),
                   case(4, label_status="unlabeled")]
        reviewer = Mock()
        with self.assertRaisesRegex(ValueError, "readiness"):
            suite.run_real(records, reviewer)
        reviewer.review_case.assert_not_called()
        diagnostic = suite.run_real(records, FixedReviewer(), require_production_ready=False)
        self.assertFalse(diagnostic["production_claim_allowed"])
        self.assertEqual(1, diagnostic["report"]["metrics"]["fp"])

    def test_risk_coverage_is_required_in_validation_and_holdout_only(self):
        rows = [case(1, "train", comments=(False,)),
                case(2, comments=(True, False)), case(3, "holdout", comments=(True,))]
        self.assertTrue(validate_real_dataset(rows, 3)["ready"])
        for index in (1, 2):
            for replacement in (case(4, rows[index]["split"], label_status="confirmed_clean"),
                                case(4, rows[index]["split"], comments=(False,))):
                with self.subTest(split=rows[index]["split"], row=replacement):
                    modified = list(rows)
                    modified[index] = replacement
                    result = AccuracyExperimentSuite(3).run_real(
                        modified, FixedReviewer(), require_production_ready=False,
                    )
                    self.assertFalse(result["production_claim_allowed"])
                    self.assertFalse(result["dataset_readiness"]["ready"])
        clean = [case(i, split, label_status="confirmed_clean")
                 for i, split in enumerate(("train", "validation", "holdout"))]
        self.assertFalse(validate_real_dataset(clean, 3)["ready"])

    def test_reviewed_no_comment_is_a_separate_negative_class(self):
        rows = [case(1, comments=(False, False)), case(2, comments=(False, True)),
                case(3, label_status="confirmed_clean"), case(4, label_status="unlabeled")]
        report = ProductionEvaluationHarness().run(FixedReviewer(), rows)
        for counts in (report["dataset"], report["metrics"], report["by_split"]["validation"],
                       validate_real_dataset(rows, 4)):
            self.assertEqual(1, counts["no_comment_cases"])
            self.assertEqual(1, counts["clean_cases"])
            self.assertEqual(1, counts["unlabeled_cases"])
            self.assertEqual(1, counts["risk_cases"])
        self.assertEqual([1, 0, 1, 0], [row["fp"] for row in report["case_results"]])
        self.assertEqual(0.3333, report["metrics"]["precision"])
        self.assertEqual(0.6667, report["metrics"]["invalid_comments_per_pr"])
        self.assertEqual(1, report["metrics"]["tp"])
        self.assertEqual(0, report["metrics"]["fn"])
        self.assertEqual(0, report["metrics"]["clean_hits"])

    def test_conflicting_or_malformed_labels_fail_at_every_input(self):
        for invalid in (
            case(1, label_status="unlabeled", comments=(True,)),
            case(1, label_status="confirmed_clean", comments=(False,)),
            case(1, label_status="labeled"), case(1, label_status="typo"),
            case(1, label_status=None), case(1, comments=("false",)),
            case(1, comments=(1,)), case(1, comments=(None,)),
        ):
            with self.subTest(row=invalid), tempfile.TemporaryDirectory() as root:
                path = Path(root) / "cases.jsonl"
                path.write_text(json.dumps(invalid), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_jsonl(path)
                with self.assertRaises(ValueError):
                    validate_real_dataset([invalid])
                with self.assertRaises(ValueError):
                    EndToEndEvaluationHarness().run(FixedReviewer(), [invalid])

    def test_comparison_cannot_activate_with_pending_or_missing_label_evidence(self):
        repairer = Mock()
        repairer.repair.return_value = {
            "passed": True, "checks": [
                {"name": "repository-tests", "passed": True, "executed": True},
            ],
        }
        harness = EndToEndEvaluationHarness(repairer=repairer)
        ready = [case(1, comments=(True,)), case(2, "holdout", comments=(True,))]
        good = harness.run(FixedReviewer(), ready)
        pending = harness.run(FixedReviewer(), ready + [case(3)])
        legacy = harness.run(FixedReviewer(), ready)
        legacy["metrics"].pop("unlabeled_cases", None)
        no_holdout_risk = harness.run(FixedReviewer(), [ready[0], case(3, "holdout", comments=(False,))])
        for left, right in ((good, pending), (pending, good), (legacy, good), (good, legacy),
                            (good, no_holdout_risk)):
            gate = comparison_summary(left, right, minimum_f1_improvement=-1)
            self.assertFalse(gate["release_gate"]["production_activation_allowed"])

    def test_importer_checks_before_fetch_and_preserves_confirmation(self):
        with tempfile.TemporaryDirectory() as root, patch.object(
            import_github_pr_dataset, "fetch_diff", return_value=(DIFF, "unused"),
        ) as fetch:
            manifest, output = Path(root) / "in", Path(root) / "out"
            args = ["import", str(manifest), str(output), "--limit", "3"]
            records = [case(1, "train", source={"kind": "offline-fixture"}),
                       case(2, comments=(True,)),
                       case(3, "holdout", comments=(True,))]
            with patch.object(sys, "argv", args), redirect_stdout(StringIO()):
                manifest.write_text("\n".join(map(json.dumps, records)), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "confirmed_clean"):
                    import_github_pr_dataset.main()
                fetch.assert_not_called()
                self.assertFalse(output.exists())
                records[0]["label_status"] = "confirmed_clean"
                manifest.write_text("\n".join(map(json.dumps, records)), encoding="utf-8")
                import_github_pr_dataset.main()
            imported = load_jsonl(output)
            self.assertEqual("confirmed_clean", imported[0]["label_status"])
            self.assertTrue(validate_real_dataset(imported, 3)["ready"])

    def test_model_replay_reports_pending_without_false_positives(self):
        with tempfile.TemporaryDirectory() as root:
            data, out = Path(root) / "data", Path(root) / "output"
            rows = [case(1), case(2, comments=(True,))]
            data.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
            args = ["replay", "--dataset", str(data), "--output", str(out), "--api-key", "mock"]
            with patch.object(sys, "argv", args), redirect_stdout(StringIO()), patch.object(
                run_real_model_evaluation, "build_reviewer", return_value=FixedReviewer(),
            ):
                run_real_model_evaluation.main()
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(1.0, report["metrics"]["precision"])
            self.assertEqual(1, report["dataset"]["unlabeled_cases"])
            self.assertEqual(0, report["dataset"]["clean_cases"])

    def test_prompt_proof_rejects_unsupported_groups_before_creating_storage(self):
        for row, error in ((case(1), "unlabeled"), (case(1, comments=(False,)), "no_comment"),
                           (case(1, comments=(True,)), "holdout")):
            with self.subTest(error=error), tempfile.TemporaryDirectory() as root:
                data, db = Path(root) / "data", Path(root) / "db"
                data.write_text(json.dumps(row), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, error):
                    run_prompt_evolution_proof(str(data), str(db))
                self.assertFalse(db.exists())

    def test_bootstrap_excludes_pending_from_quality_but_keeps_costs(self):
        class Silent(FixedReviewer):
            def review(self, diff, parsed):
                return []

        harness = ProductionEvaluationHarness()
        for rows in ([case(1, comments=(True,)), case(2)], [case(2)]):
            comparison = paired_bootstrap_comparison(
                harness.run(Silent(), rows), harness.run(FixedReviewer(), rows),
                iterations=200, metrics=("f1", "average_total_tokens_per_pr"),
            )
            if len(rows) == 2:
                self.assertEqual([1.0, 1.0], comparison["f1"]["ci95"])
            else:
                self.assertEqual(0, comparison["f1"]["iterations"])
            self.assertEqual(200, comparison["average_total_tokens_per_pr"]["iterations"])
