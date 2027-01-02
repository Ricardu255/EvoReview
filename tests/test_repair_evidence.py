"""A text match must never stand in for a test run on the repaired code."""
import tempfile
import unittest
from unittest.mock import Mock

from evoagent.adapters.verifier import RepairVerifier
from evoagent.agent.reviewers import Reviewer
from evoagent.domain.models import Finding, Severity
from evoagent.evaluation.harness import (
    EndToEndEvaluationHarness, FixtureRepairer, comparison_summary,
)
from evoagent.evaluation.v2 import ProductionEvaluationHarness


def sample(split="validation"):
    return {
        "id": split, "repository": "demo/" + split, "pull_request": 1,
        "split": split, "source": {"kind": "public-github-pr"},
        "diff": "--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+print(value)\n",
        "after_files": {"a.py": "print(value)\n# marker\nvalue = 1\n"},
        "expected_findings": [{
            "path": "a.py", "start_line": 1, "end_line": 1,
            "severity": "low", "cwe": "CWE-532",
        }],
        "repair_validation": {
            "auto_fixable": True, "risk_pattern": r"print\(",
            "required_after_patterns": ["marker"],
        },
    }


class FixedReviewer(Reviewer):
    name = "fixed"

    def review(self, diff, parsed):
        return [Finding(
            "REL-DEBUG-PRINT", Severity.LOW, "Debug output", "Unexpected print",
            "a.py", 1, "print(value)", "Remove it", "Check stdout", 0.9,
        )]


class RepairEvidenceTests(unittest.TestCase):
    def test_fixture_distinguishes_skipped_patterns_from_failed_matches(self):
        for patterns, expected in ((None, None), ([], None), ([" "], None),
                                   (["absent"], False), (["marker"], True)):
            with self.subTest(patterns=patterns):
                case = sample()
                if patterns is None:
                    del case["repair_validation"]["required_after_patterns"]
                else:
                    case["repair_validation"]["required_after_patterns"] = patterns
                repair = FixtureRepairer().repair(case, FixedReviewer().review("", None)[0])
                checks = {item["name"]: item for item in repair["checks"]}
                self.assertNotIn("regression-tests", checks)
                self.assertIs(checks["post-fix-patterns"]["passed"], expected)
                self.assertIs(repair["static_checks_passed"], expected is True)
                self.assertFalse(repair["behavioral_tests_run"])
                self.assertFalse(repair["passed"])

    def test_failed_compilation_and_unavailable_patch_do_not_pass(self):
        for fixable in (False, True):
            case = sample()
            case["repair_validation"]["auto_fixable"] = fixable
            case["after_files"]["a.py"] += "broken =\n"
            repair = FixtureRepairer().repair(case, FixedReviewer().review("", None)[0])
            self.assertFalse(repair["static_checks_passed"])
            self.assertFalse(repair["behavioral_tests_run"])
            self.assertFalse(repair["passed"])

    def test_comment_match_is_static_only_even_with_zero_thresholds(self):
        cases = [sample(), sample("holdout")]
        harness = ProductionEvaluationHarness(repairer=FixtureRepairer())
        report = harness.run(FixedReviewer(), cases)
        for metrics in (report["metrics"], report["by_split"]["holdout"]):
            self.assertEqual(1.0, metrics["static_repair_rate"])
            self.assertEqual(0, metrics["behavioral_tests_run"])
            self.assertEqual(0, metrics["repair_passed"])
            self.assertEqual(0.0, metrics["safe_fix_rate"])
            self.assertEqual(0.0, metrics["e2e_security_fix_rate"])
        gate = comparison_summary(
            report, report, minimum_f1_improvement=0,
            minimum_safe_fix_rate=0, minimum_e2e_fix_rate=0,
        )["release_gate"]
        self.assertFalse(gate["production_activation_allowed"])

    def test_only_successful_repository_tests_verify_a_repair(self):
        passed = {"name": "repository-tests", "passed": True, "executed": True}
        failed = dict(passed, passed=False)
        for raw, ran, success in (
            ({"passed": True, "checks": []}, False, False),
            ({"passed": True, "checks": [{"name": "repository-tests", "passed": True}]},
             False, False),
            ({"passed": True, "checks": [dict(passed, executed=False)]}, False, False),
            ({"passed": True, "checks": [{"name": "regression-tests", "passed": True}]},
             False, False),
            ({"passed": True, "checks": [passed], "skipped": True}, False, False),
            ({"passed": True, "checks": [dict(passed, skipped=True)]}, False, False),
            ({"passed": True, "checks": [passed], "behavioral_tests_run": False},
             False, False),
            ({"passed": False, "checks": [failed]}, True, False),
            ({"passed": True, "checks": [passed, failed]}, True, False),
            ({"passed": True, "checks": [passed]}, True, True),
        ):
            with self.subTest(raw=raw):
                runner = Mock()
                runner.repair.return_value = raw
                h = EndToEndEvaluationHarness(repairer=runner)
                report = h.run(FixedReviewer(), [sample(), sample("holdout")])
                case = report["case_results"][0]
                self.assertIs(case["repair"][0]["behavioral_tests_run"], ran)
                self.assertIs(case["repair"][0]["passed"], success)
                self.assertIs(case["e2e_success"], success)
                self.assertEqual(2 * int(ran), report["metrics"]["behavioral_tests_run"])
                self.assertEqual(float(success), report["metrics"]["safe_fix_rate"])
                self.assertEqual(float(success), report["metrics"]["e2e_security_fix_rate"])
                gate = comparison_summary(report, report, minimum_f1_improvement=0)
                self.assertIs(gate["release_gate"]["production_activation_allowed"], success)
                if success:
                    del report["metrics"]["behavioral_tests_run"]
                    gate = comparison_summary(report, report, minimum_f1_improvement=0)
                    self.assertFalse(gate["release_gate"]["production_activation_allowed"])

    def test_repository_runner_distinguishes_no_command_from_failed_execution(self):
        for command, ran, success in (
            ("", False, False),
            ("unavailable-evaluation-command-28493", False, False),
            ("python -c exit(1)", True, False),
            ("python -c pass", True, True),
        ):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as root:
                runner = Mock()
                runner.repair.return_value = RepairVerifier(command).verify_worktree(root)
                report = EndToEndEvaluationHarness(repairer=runner).run(
                    FixedReviewer(), [sample()],
                )
                case = report["case_results"][0]
                self.assertIsNone(case["error"])
                self.assertIs(case["repair"][0]["behavioral_tests_run"], ran)
                self.assertIs(case["e2e_success"], success)

    def test_mixed_repairs_keep_attempts_and_successes_separate(self):
        cases = [sample(), sample("holdout")]
        runner = Mock()
        runner.repair.side_effect = [
            FixtureRepairer().repair(cases[0], FixedReviewer().review("", None)[0]),
            {"passed": True, "checks": [
                {"name": "repository-tests", "executed": True, "passed": True},
            ]},
        ]
        result = ProductionEvaluationHarness(repairer=runner).run(FixedReviewer(), cases)
        metrics = result["metrics"]
        self.assertEqual(2, metrics["repair_attempted"])
        self.assertEqual(1, metrics["behavioral_tests_run"])
        self.assertEqual(1.0, metrics["static_repair_rate"])
        self.assertEqual(0.5, metrics["safe_fix_rate"])
        self.assertEqual(0.5, metrics["e2e_security_fix_rate"])
        self.assertEqual(0.0, result["by_split"]["validation"]["safe_fix_rate"])
        self.assertEqual(1.0, result["by_split"]["holdout"]["safe_fix_rate"])
