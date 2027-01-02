"""Finding identity and severity semantics across PR scoring and replay."""
import unittest
from unittest.mock import Mock

from evoagent.agent.reviewers import Reviewer
from evoagent.domain.finding_identity import normalized_identity
from evoagent.domain.models import Finding, Severity
from evoagent.evaluation.arms import SingleModelReviewer
from evoagent.evaluation.evolution import EvolutionEngine, RegressionEvaluator
from evoagent.evaluation.evolution_proof import _evolution_case
from evoagent.evaluation.harness import EndToEndEvaluationHarness, one_to_one_match, validate_case
from evoagent.evaluation.v2 import validate_real_dataset


DIFF = "--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+work(value)\n"
LABEL = {"path": "a.py", "start_line": 1, "end_line": 1, "severity": "high", "should_comment": True}
RULE = "SEC-PICKLE-LOAD"


def row(label):
    return {
        "id": "case", "repository": "org/repo", "pull_request": 1, "diff": DIFF,
        "split": "validation", "source": {"kind": "public-github-pr"}, "expected_findings": [label],
    }


def finding(rule=RULE, level=Severity.HIGH, **kwargs):
    return Finding(rule, level, "title", "why", "a.py", 1, "x", "fix", "test", **kwargs)


class Fixed(Reviewer):
    name = "fixed"

    def __init__(self, *items):
        self.items = items

    def review(self, diff, parsed):
        return list(self.items)


def replay(labels, *predictions):
    return RegressionEvaluator(lambda _: Fixed(*predictions)).run("p", [
        {"name": "example", "diff": DIFF, "expected": labels},
    ])


class IdentityTests(unittest.TestCase):
    def test_invalid_truth_is_rejected_before_calls_and_at_readiness(self):
        for fields in ({}, {"cwe": ""}, {"cwe": "bad"}, {"rule_id": 42}, {"rule_id": " "},
                       {"rule_id": RULE, "cwe": "bad"}, {"rule_id": RULE, "cwe": "CWE-95"},
                       {"rule_id": "bad id", "cwe": "CWE-502"}):
            invalid = row(dict(LABEL, **fields))
            with self.subTest(fields=fields):
                reviewer = Mock()
                with self.assertRaises(ValueError):
                    EndToEndEvaluationHarness().run(reviewer, [row(dict(LABEL, rule_id=RULE)), invalid])
                reviewer.review_case.assert_not_called()
                with self.assertRaises(ValueError):
                    validate_case(invalid)
                with self.assertRaises(ValueError):
                    validate_real_dataset([invalid])
                with self.assertRaises(ValueError):
                    one_to_one_match(invalid["expected_findings"], [finding()])

    def test_only_omission_allows_legacy_position_matching(self):
        for fields in ({"rule_id": None}, {"rule_id": ""}, {"rule_id": "bad id"},
                       {"cwe": ""}, {"cwe": "bad"}, {"cwe": None}):
            labels = [dict(LABEL, **fields)]
            with self.subTest(fields=fields):
                with self.assertRaises(ValueError):
                    EvolutionEngine.validate_case("row", DIFF, labels)
                with self.assertRaises(ValueError):
                    replay(labels, finding())
        result = replay([LABEL], finding())
        self.assertEqual((1, 0, 1), (
            result["location_only_hits"], result["identity_hits"], result["location_only_expected"],
        ))
        self.assertEqual(1, result["case_results"][0]["location_only_hits"])
        self.assertIsNone(result["high_severity_recall"])
        self.assertEqual(1, result["recall"])

    def test_distinct_catalog_rules_do_not_match_even_in_same_cwe(self):
        label = dict(LABEL, rule_id="SEC-YAML-LOAD", cwe="CWE-502")
        r = EndToEndEvaluationHarness().run(Fixed(finding()), [row(label)])
        self.assertEqual((0, 0), (r["metrics"]["tp"], r["metrics"]["tp_normalized"]))
        self.assertEqual(0, replay([label], finding())["recall"])
        self.assertEqual(1, replay([label], finding("SEC-YAML-LOAD"))["identity_hits"])
        self.assertEqual(1, len(one_to_one_match([dict(LABEL, cwe="CWE-502")], [finding()])))
        self.assertEqual(1, len(one_to_one_match([label], [finding("MODEL-X", cwe="CWE-502")])))
        wrong_path = finding("SEC-YAML-LOAD")
        wrong_path.path = "b.py"
        self.assertEqual([], one_to_one_match([label], [wrong_path]))

    def test_rule_only_and_cwe_only_survive_conversion_and_matching(self):
        for fields in ({"rule_id": RULE}, {"rule_id": "PROJECT-ONLY"}, {"cwe": "CWE-502"}):
            label = dict(LABEL, **fields)
            validate_case(row(label))
            converted = _evolution_case(row(label))["expected"]
            pred = finding(fields.get("rule_id", RULE))
            result = replay(converted, pred)
            self.assertEqual(1, result["identity_hits"])
            self.assertEqual(0, result["location_only_hits"])
        alias = [dict(LABEL, cwe="CWE-396")]
        predicted = [finding("REL-EMPTY-EXCEPT")]
        self.assertEqual([], one_to_one_match(alias, predicted))
        self.assertEqual(1, len(one_to_one_match(alias, predicted, normalizer=normalized_identity)))

    def test_severity_above_target_is_not_exact_but_meets_threshold(self):
        label = dict(LABEL, cwe="CWE-502", severity="low")
        metrics = EndToEndEvaluationHarness().run(Fixed(finding()), [row(label)])["metrics"]
        for result in (metrics, replay([label], finding())):
            self.assertEqual(0, result["severity_accuracy"])
            self.assertEqual(1, result["severity_threshold_rate"])
        minimum = {"path": "a.py", "line": 1, "rule_id": RULE, "min_severity": "low"}
        result = replay([minimum], finding())
        self.assertIsNone(result["severity_accuracy"])
        self.assertEqual(1, result["severity_threshold_rate"])

    def test_understated_risk_is_detected_but_not_a_high_severity_hit(self):
        for truth, predicted in (("critical", Severity.HIGH), ("high", Severity.LOW)):
            label = dict(LABEL, severity=truth, cwe="CWE-502")
            pred = finding(level=predicted)
            metrics = EndToEndEvaluationHarness().run(Fixed(pred), [row(label)])["metrics"]
            prompt = replay([label], pred)
            self.assertEqual(0, metrics["high_risk_recall"])
            self.assertEqual(0, prompt["high_severity_recall"])
            for result in (metrics, prompt):
                self.assertEqual(1, result["recall"])
                self.assertEqual(0, result["severity_threshold_rate"])
                self.assertEqual(0, result["severity_accuracy"])

    def test_no_match_leaves_both_severity_rates_undefined(self):
        label = dict(LABEL, cwe="CWE-502")
        metrics = EndToEndEvaluationHarness().run(Fixed(), [row(label)])["metrics"]
        for result in (metrics, replay([label])):
            self.assertIsNone(result["severity_accuracy"])
            self.assertIsNone(result["severity_threshold_rate"])

    def test_same_line_known_rules_survive_reviewer_merge_and_order_changes(self):
        labels = [dict(LABEL, rule_id=rule) for rule in (RULE, "SEC-YAML-LOAD")]
        predictions = [finding(), finding("SEC-YAML-LOAD"), finding()]
        for ordered in (predictions, predictions[::-1], predictions[1:] + predictions[:1]):
            merged = SingleModelReviewer._merge(ordered)
            self.assertEqual(2, len(merged))
            for truth in (labels, labels[::-1]):
                matches = one_to_one_match(truth, merged)
                self.assertEqual(2, len(matches))
                for match in matches:
                    self.assertEqual(truth[match.expected_index]["rule_id"],
                                     merged[match.predicted_index].rule_id)

    def test_exact_matches_retain_support_with_legacy_and_failed_rows(self):
        reviewer = Mock()
        reviewer.review.side_effect = [[finding()], [finding()], RuntimeError("offline")]
        labels = [LABEL, dict(LABEL, rule_id=RULE), dict(LABEL, rule_id=RULE)]
        result = RegressionEvaluator(lambda _: reviewer).run("p", [
            {"name": str(i), "diff": DIFF, "expected": [label]} for i, label in enumerate(labels)
        ])
        self.assertEqual(1, result["execution_failures"])
        self.assertEqual(1, result["high_severity_recall"])
        self.assertEqual(1, result["identity_hits"])
        self.assertEqual(1, result["location_only_hits"])
        self.assertEqual(1, result["severity_accuracy"])
        self.assertEqual(1, result["severity_threshold_rate"])

    def test_new_manual_labels_require_identity_but_stored_cwe_is_supported(self):
        with self.assertRaisesRegex(ValueError, "rule_id or cwe"):
            EvolutionEngine.validate_case("new", DIFF, [LABEL])
        historical = {"path": "a.py", "line": 1, "rule_id": "CWE-502", "min_severity": "high"}
        result = replay([historical], finding())
        self.assertEqual(1, result["identity_hits"])
        self.assertEqual(1, result["high_severity_recall"])

    def test_duplicate_keys_use_rule_first_and_cwe_when_no_rule_is_given(self):
        by_rule = dict(LABEL, rule_id=RULE)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            EvolutionEngine.validate_case("same", DIFF, [by_rule, dict(by_rule, cwe="CWE-502")])
        EvolutionEngine.validate_case("distinct", DIFF, [
            dict(LABEL, cwe="CWE-502"), dict(LABEL, cwe="CWE-95"),
        ])
