"""End-to-end PR diff evaluation with reproducible matching and repair gates."""
import hashlib
import json
import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..domain.diff_parser import parse_unified_diff
from ..domain.finding_identity import (
    RULE_TO_CWE, canonical_identity, is_valid_cwe, normalized_identity,
)
from ..domain.models import Finding, Severity
from ..agent.reviewers import Reviewer
from ..adapters.verifier import RepairVerifier
from .labels import (
    LABEL_COUNTS, SPLITS, case_labels, label_gates, location_only, validate_identity, validate_split,
)
from .scoring import detection, meets, metric_delta, ratio


SEVERITY_RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}

@dataclass
class Match:
    expected_index: int
    predicted_index: int
    location_distance: int


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def dataset_fingerprint(cases: Iterable[dict]) -> str:
    """Fingerprint exactly what is scored, independent of JSONL formatting."""
    digest = hashlib.sha256()
    for case in sorted(cases, key=lambda item: str(item["id"])):
        digest.update(_canonical_json(case).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def load_jsonl(path: str) -> List[dict]:
    cases = []
    with open(path, "r", encoding="utf-8") as handle:
        for line_number, raw in enumerate(handle, 1):
            if not raw.strip():
                continue
            try:
                case = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ValueError("invalid JSON on line %d: %s" % (line_number, exc)) from exc
            validate_case(case, line_number)
            cases.append(case)
    ids = [str(case["id"]) for case in cases]
    if len(ids) != len(set(ids)):
        raise ValueError("dataset contains duplicate case ids")
    return cases


def validate_case(case: dict, line_number: int = 0) -> None:
    prefix = "dataset line %d" % line_number if line_number else "evaluation case"
    for field in ("id", "repository", "pull_request", "split", "diff", "expected_findings"):
        if field not in case:
            raise ValueError("%s is missing %s" % (prefix, field))
    if case["split"] not in SPLITS:
        raise ValueError("%s has invalid split" % prefix)
    parsed = parse_unified_diff(str(case["diff"]))
    if not parsed.files or not parsed.added_lines:
        raise ValueError("%s does not contain a scoreable unified diff" % prefix)
    try:
        case_labels(case)
    except ValueError as exc:
        raise ValueError("%s %s" % (prefix, exc)) from exc
    added_locations = {
        (_normalized_path(item.path), int(item.line)) for item in parsed.added_lines
    }
    for expected in case["expected_findings"]:
        validate_identity(expected)
        for field in ("path", "start_line", "end_line", "severity"):
            if field not in expected:
                raise ValueError("%s finding is missing %s" % (prefix, field))
        if str(expected["severity"]).lower() not in SEVERITY_RANK:
            raise ValueError("%s finding has invalid severity" % prefix)
        if int(expected["start_line"]) > int(expected["end_line"]):
            raise ValueError("%s finding has an inverted line range" % prefix)
        expected_path = _normalized_path(str(expected["path"]))
        if not any(
            path == expected_path
            and int(expected["start_line"]) <= line <= int(expected["end_line"])
            for path, line in added_locations
        ):
            raise ValueError("%s finding does not cover an added line" % prefix)


def _normalized_path(path: str) -> str:
    value = path.replace("\\", "/").strip()
    return value[2:] if value.startswith(("a/", "b/")) else value


def _candidate_edges(
    expected: List[dict], predicted: List[Finding], line_tolerance: int,
    normalizer=canonical_identity, *, legacy_replay: bool = False,
) -> Dict[int, List[Tuple[int, int]]]:
    edges: Dict[int, List[Tuple[int, int]]] = {}
    for expected_index, truth in enumerate(expected):
        start = int(truth["start_line"])
        end = int(truth["end_line"])
        truth_path = _normalized_path(str(truth["path"]))
        truth_rule = truth.get("rule_id", "").strip().upper()
        # Earlier prompt proofs stored a CWE in rule_id without a separate cwe.
        cwe = truth_rule if is_valid_cwe(truth_rule) else truth.get("cwe", "")
        truth_identity = normalizer(truth_rule, cwe)
        if not truth_identity and not (legacy_replay and location_only(truth)):
            raise ValueError("missing finding identity")
        options = []
        for predicted_index, finding in enumerate(predicted):
            if _normalized_path(finding.path) != truth_path:
                continue
            # A shared CWE alone cannot override two distinct catalog rules.
            predicted_rule = str(finding.rule_id or "").strip().upper()
            if (truth_rule in RULE_TO_CWE and predicted_rule in RULE_TO_CWE
                    and truth_rule != predicted_rule):
                continue
            if truth_identity and normalizer(
                finding.rule_id, finding.cwe or ""
            ) != truth_identity:
                continue
            if start <= finding.line <= end:
                distance = 0
            else:
                distance = min(abs(finding.line - start), abs(finding.line - end))
            if distance <= line_tolerance:
                options.append((predicted_index, distance))
        edges[expected_index] = sorted(options, key=lambda item: (item[1], item[0]))
    return edges


def one_to_one_match(
    expected: List[dict], predicted: List[Finding], line_tolerance: int = 2,
    normalizer=canonical_identity, *, legacy_replay: bool = False,
) -> List[Match]:
    """Maximize pair count, then minimize total line distance.

    Canonical traversal breaks ties independently of input order. Severity
    agreement and risk are scoring outputs, never part of the edge cost.
    """
    for truth in expected:
        validate_identity(truth, legacy_replay=legacy_replay)
    if not expected or not predicted:
        return []

    def truth_key(i):
        item = expected[i]
        return (
            _normalized_path(str(item["path"])), int(item["start_line"]),
            int(item["end_line"]), _canonical_json(item),
        )

    def prediction_key(j):
        item = predicted[j]
        return _normalized_path(item.path), item.line, _canonical_json(item.to_dict())

    left = sorted(range(len(expected)), key=truth_key)
    right = sorted(range(len(predicted)), key=prediction_key)
    edges = _candidate_edges(
        [expected[i] for i in left], [predicted[j] for j in right],
        line_tolerance, normalizer, legacy_replay=legacy_replay,
    )
    pairs = _minimum_distance_matching(edges)
    matches = [
        Match(left[m.expected_index], right[m.predicted_index], m.location_distance)
        for m in pairs
    ]
    return sorted(matches, key=lambda item: item.expected_index)


def _minimum_distance_matching(
    edges: Dict[int, List[Tuple[int, int]]],
) -> Iterable[Match]:
    assigned: Dict[int, Match] = {}
    owner: Dict[int, int] = {}

    # Zero-cost pairs are an optimal starting flow of their size. They can
    # still be rerouted, even when choosing one now blocks another truth.
    for i, options in edges.items():
        for j, distance in options:
            if distance:
                break
            if j not in owner:
                assigned[i] = Match(i, j, 0)
                owner[j] = i
                break

    # Each shortest augmenting path adds one pair at minimum extra cost.
    # Traversing a matched edge backwards refunds its distance, so an
    # earlier assignment can move when that improves the overall solution.
    while True:
        cost = {i: 0 for i in edges if edges[i] and i not in assigned}
        queue = deque(cost)
        best: Dict[int, int] = {}
        via: Dict[int, Match] = {}
        while queue:
            i = queue.popleft()
            for j, distance in edges[i]:
                if owner.get(j) == i:
                    continue
                candidate = cost[i] + distance
                if j in best and candidate >= best[j]:
                    continue
                best[j] = candidate
                via[j] = Match(i, j, distance)
                if j in owner:
                    previous = owner[j]
                    cost[previous] = candidate - assigned[previous].location_distance
                    queue.append(previous)

        end = min(
            (j for j in best if j not in owner),
            key=lambda j: (best[j], j), default=None,
        )
        if end is None:
            return assigned.values()
        while end is not None:
            match = via[end]
            i = match.expected_index
            old = assigned.get(i)
            assigned[i] = match
            owner[end] = i
            end = old.predicted_index if old else None


class FixtureRepairer:
    """Collect static evidence for controlled fixtures without executing repository code."""

    def repair(self, case: dict, finding: Finding) -> Dict[str, Any]:
        validation = dict(case.get("repair_validation") or {})
        path = finding.path
        content = str((case.get("after_files") or {}).get(path, ""))
        checks = []
        result = {
            "passed": False, "behavioral_tests_run": False,
            "static_checks_passed": False, "checks": checks, "content": content,
        }
        risk_pattern = str(validation.get("risk_pattern", ""))
        reproducible = bool(risk_pattern and re.search(risk_pattern, content, re.MULTILINE))
        checks.append({"name": "risk-reproduction", "passed": reproducible})
        if not validation.get("auto_fixable", False):
            checks.append({"name": "patch-generated", "passed": False})
            return result

        repaired = self._transform(content, finding)
        patch_applied = repaired != content
        checks.append({"name": "patch-generated", "passed": patch_applied})
        compile_result = RepairVerifier().verify_contents({path: repaired})
        compile_passed = compile_result["passed"] if compile_result["checks"] else None
        checks.append({"name": "compile", "passed": compile_passed})
        risk_removed = bool(risk_pattern) and not re.search(
            risk_pattern, repaired, re.MULTILINE
        )
        checks.append({"name": "risk-removed", "passed": risk_removed})
        required = validation.get("required_after_patterns")
        patterns_passed = None
        if isinstance(required, list) and required and all(
            isinstance(pattern, str) and pattern.strip() for pattern in required
        ):
            patterns_passed = all(
                re.search(pattern, repaired, re.MULTILINE) for pattern in required
            )
        checks.append({
            "name": "post-fix-patterns", "kind": "static-pattern",
            "passed": patterns_passed, "skipped": patterns_passed is None,
        })
        result["content"] = repaired
        result["static_checks_passed"] = all(item["passed"] is True for item in checks)
        return result

    @staticmethod
    def _transform(content: str, finding: Finding) -> str:
        rule = finding.rule_id
        if rule == "SEC-EVAL":
            value = re.sub(r"\beval\s*\(", "json.loads(", content)
            return FixtureRepairer._ensure_import(value, "json")
        if rule == "SEC-SUBPROCESS-SHELL":
            return re.sub(r"shell\s*=\s*True", "shell=False", content)
        if rule == "SEC-HARDCODED-SECRET":
            value = re.sub(
                r"(?m)^(\s*)(password|passwd|api_key|secret|token)\s*=\s*['\"][^'\"]+['\"]",
                lambda match: '%s%s = os.environ["%s"]' % (
                    match.group(1), match.group(2), match.group(2).upper()
                ),
                content,
            )
            return FixtureRepairer._ensure_import(value, "os")
        if rule == "SEC-SQL-CONCAT":
            return re.sub(
                r'(?m)^(\s*)cursor\.execute\(.+$',
                r'\1cursor.execute("SELECT * FROM users WHERE id = ?", (value,))',
                content,
            )
        if rule == "REL-EMPTY-EXCEPT":
            return content.replace("except Exception:", "except ValueError:")
        if rule == "REL-DEBUG-PRINT":
            return re.sub(r"(?m)^\s*(print|console\.log)\s*\(.+\)\s*$\n?", "", content)
        if rule == "SEC-PATH-TRAVERSAL":
            return re.sub(
                r"open\(base\s*/\s*user_path\)\.read\(\)",
                "read_under_base(base, user_path)",
                content,
            )
        return content

    @staticmethod
    def _ensure_import(content: str, module: str) -> str:
        if re.search(r"(?m)^\s*(import %s|from %s import)" % (module, module), content):
            return content
        return "import %s\n" % module + content


def _repair_evidence(repair: dict, expected_index: int) -> dict:
    """Require the repository runner's check, even when the overall result is green."""
    checks = repair["checks"]
    tests = [check for check in checks if check["name"] == "repository-tests"]
    ran = bool(
        tests and not repair.get("skipped")
        and repair.get("behavioral_tests_run", True) is True
        and all(test.get("executed") is True and not test.get("skipped") for test in tests)
    )
    return {
        "expected_index": expected_index, "checks": checks,
        "static_checks_passed": repair.get("static_checks_passed"),
        "behavioral_tests_run": ran,
        "passed": ran and repair["passed"] is True and all(
            check.get("passed") is True and not check.get("skipped") for check in checks
        ),
    }


class EndToEndEvaluationHarness:
    def __init__(
        self, line_tolerance: int = 2, repairer: Optional[FixtureRepairer] = None,
    ):
        self.line_tolerance = line_tolerance
        self.repairer = repairer

    def run(self, reviewer: Reviewer, cases: List[dict], name: str = "") -> Dict[str, Any]:
        started = time.monotonic()
        totals = self._empty_totals()
        case_results = []
        cases = list(cases)
        for case in cases:
            validate_split(case.get("split"))
            case_labels(case)
            for item in case["expected_findings"]:
                validate_identity(item)
        for case in cases:
            result = self._run_case(reviewer, case)
            case_results.append(result)
            self._accumulate(totals, result)
        metrics = self._metrics(totals)
        by_split = {}
        for split in SPLITS:
            selected = [item for item in case_results if item["split"] == split]
            split_totals = self._empty_totals()
            for item in selected:
                self._accumulate(split_totals, item)
            by_split[split] = self._metrics(split_totals)
        source_kinds = sorted({
            str((case.get("source") or {}).get("kind", "unknown")) for case in cases
        })
        return {
            "schema_version": 1,
            "name": name or reviewer.name,
            "reviewer": reviewer.name,
            "dataset": {
                "cases": len(cases),
                "repositories": len({case["repository"] for case in cases}),
                **{key: totals[key] for key in LABEL_COUNTS},
                "source_kinds": source_kinds,
                "sha256": dataset_fingerprint(cases),
            },
            "metrics": metrics,
            "by_split": by_split,
            "duration_seconds": round(time.monotonic() - started, 4),
            "case_results": case_results,
        }

    def _run_case(self, reviewer: Reviewer, case: dict) -> Dict[str, Any]:
        group, expected = case_labels(case)
        result = {
            "label_group": group,
            "id": case["id"],
            "repository": case["repository"],
            "pull_request": case["pull_request"],
            "split": case["split"],
            "expected": len(expected),
            "predicted": 0,
            "tp": 0,
            "fp": 0,
            "fn": 0,
            "severity_hits": 0, "severity_threshold_hits": 0,
            "high_total": sum(
                str(item["severity"]).lower() in {"high", "critical"} for item in expected
            ),
            "high_hits": 0,
            "clean_hit": False,
            "execution_success": False,
            "repair_attempted": 0,
            "static_repair_attempted": 0,
            "static_repair_passed": 0,
            "behavioral_tests_run": 0,
            "repair_passed": 0,
            "e2e_success": False,
            "matches": [],
            "tp_normalized": 0,
            "fp_normalized": 0,
            "fn_normalized": 0,
            "clean_hit_normalized": False,
            "matches_normalized": [],
            "repair": [],
            "error": None,
        }
        # Only commit a complete row to quality metrics. A repairer can still
        # raise after matches have been computed.
        initial = result
        result = {**initial, "matches": [], "repair": []}
        try:
            parsed = parse_unified_diff(case["diff"])
            findings = reviewer.review_case(case, parsed)
            result["predicted"] = len(findings)
            if group == "unlabeled":
                # Keep the prediction count and operational telemetry for diagnostics.
                result["execution_success"] = True
                return result
            matches = one_to_one_match(expected, findings, self.line_tolerance)
            normalized_matches = one_to_one_match(
                expected, findings, self.line_tolerance, normalized_identity,
            )
            result["tp"] = len(matches)
            result["fp"] = len(findings) - len(matches)
            result["fn"] = len(expected) - len(matches)
            result["clean_hit"] = group == "clean" and not findings
            result["tp_normalized"] = len(normalized_matches)
            result["fp_normalized"] = len(findings) - len(normalized_matches)
            result["fn_normalized"] = len(expected) - len(normalized_matches)
            result["clean_hit_normalized"] = result["clean_hit"]
            result["matches_normalized"] = [
                {
                    "expected_index": match.expected_index,
                    "predicted_index": match.predicted_index,
                    "cwe": canonical_identity(
                        findings[match.predicted_index].rule_id,
                        findings[match.predicted_index].cwe or "",
                    ),
                    "rule_id": findings[match.predicted_index].rule_id,
                    "line": findings[match.predicted_index].line,
                }
                for match in normalized_matches
            ]
            matched_expected = set()
            for match in matches:
                truth = expected[match.expected_index]
                finding = findings[match.predicted_index]
                target = str(truth["severity"]).lower()
                severity_hit = finding.severity.value == target
                meets_target = SEVERITY_RANK[finding.severity.value] >= SEVERITY_RANK[target]
                result["severity_hits"] += int(severity_hit)
                result["severity_threshold_hits"] += int(meets_target)
                result["high_hits"] += int(target in {"high", "critical"} and meets_target)
                matched_expected.add(match.expected_index)
                result["matches"].append({
                    "expected_index": match.expected_index,
                    "predicted_index": match.predicted_index,
                    "path": finding.path,
                    "line": finding.line,
                    "cwe": canonical_identity(
                        finding.rule_id, finding.cwe or ""
                    ),
                    "rule_id": finding.rule_id,
                    "expected_severity": truth["severity"],
                    "predicted_severity": finding.severity.value,
                    "severity_hit": severity_hit,
                    "severity_threshold_met": meets_target,
                    "location_distance": match.location_distance,
                })
                if self.repairer is not None:
                    result["repair_attempted"] += 1
                    repair = _repair_evidence(
                        self.repairer.repair(case, finding), match.expected_index,
                    )
                    result["repair"].append(repair)
                    if repair["static_checks_passed"] is not None:
                        result["static_repair_attempted"] += 1
                        result["static_repair_passed"] += int(repair["static_checks_passed"] is True)
                    result["behavioral_tests_run"] += int(repair["behavioral_tests_run"])
                    result["repair_passed"] += int(repair["passed"])
            result["e2e_success"] = bool(
                expected
                and len(matched_expected) == len(expected)
                and result["repair_attempted"] == len(expected)
                and result["repair_passed"] == len(expected)
            )
            result["execution_success"] = True
        except Exception as exc:
            return {
                **initial, "error": str(exc)[:1000], "predicted": result["predicted"],
                "repair_attempted": result["repair_attempted"],
                "high_total": 0,
            }
        return result

    @staticmethod
    def _empty_totals() -> Dict[str, int]:
        return {
            "cases": 0, **dict.fromkeys(LABEL_COUNTS, 0), "tp": 0, "fp": 0,
            "fn": 0, "severity_hits": 0, "high_total": 0, "high_hits": 0,
            "severity_threshold_hits": 0, "severity_threshold_total": 0,
            "scored_cases": 0, "scored_clean_cases": 0, "scored_risk_cases": 0,
            "clean_hits": 0, "execution_successes": 0, "repair_attempted": 0,
            "static_repair_attempted": 0, "static_repair_passed": 0,
            "behavioral_tests_run": 0, "repair_passed": 0, "e2e_successes": 0,
            "tp_normalized": 0, "fp_normalized": 0, "fn_normalized": 0,
            "clean_hits_normalized": 0,
        }

    @staticmethod
    def _accumulate(totals: Dict[str, int], result: dict) -> None:
        totals["cases"] += 1
        # Older bootstrap inputs lack a group. Empty truth alone cannot prove clean.
        group = result.get("label_group", "risk" if result["expected"] else "unlabeled")
        totals[group + "_cases"] += 1
        totals["execution_successes"] += int(result["execution_success"])
        totals["repair_attempted"] += int(result["repair_attempted"])
        if not result["execution_success"] or group == "unlabeled":
            return
        totals["scored_cases"] += 1
        totals["scored_clean_cases"] += int(group == "clean")
        totals["scored_risk_cases"] += int(group == "risk")
        for field in (
            "tp", "fp", "fn", "severity_hits", "high_total", "high_hits",
            "repair_passed",
        ):
            totals[field] += int(result[field])
        if "severity_threshold_hits" in result:
            totals["severity_threshold_hits"] += int(result["severity_threshold_hits"])
            totals["severity_threshold_total"] += int(result["tp"])
        totals["clean_hits"] += int(result["clean_hit"])
        for field in (
            "tp_normalized", "fp_normalized", "fn_normalized",
            "static_repair_attempted", "static_repair_passed", "behavioral_tests_run",
        ):
            totals[field] += int(result.get(field, 0))
        totals["clean_hits_normalized"] += int(
            result.get("clean_hit_normalized", False)
        )
        totals["e2e_successes"] += int(result["e2e_success"])

    @staticmethod
    def _metrics(totals: Dict[str, int]) -> Dict[str, Any]:
        normalized = detection(
            totals["tp_normalized"], totals["fp_normalized"], totals["fn_normalized"],
        )
        return {
            **totals,
            **detection(totals["tp"], totals["fp"], totals["fn"]),
            **{key + "_normalized": value for key, value in normalized.items()},
            "execution_failures": totals["cases"] - totals["execution_successes"],
            "severity_accuracy": ratio(totals["severity_hits"], totals["tp"]),
            "severity_threshold_rate": ratio(
                totals["severity_threshold_hits"], totals["severity_threshold_total"],
            ),
            "high_risk_recall": ratio(totals["high_hits"], totals["high_total"]),
            "clean_accuracy": ratio(totals["clean_hits"], totals["scored_clean_cases"]),
            "clean_accuracy_normalized": ratio(
                totals["clean_hits_normalized"], totals["scored_clean_cases"]
            ),
            "execution_success_rate": ratio(
                totals["execution_successes"], totals["cases"]
            ),
            "static_repair_rate": ratio(
                totals["static_repair_passed"], totals["static_repair_attempted"]
            ),
            "safe_fix_rate": ratio(
                totals["repair_passed"], totals["repair_attempted"]
            ),
            "e2e_security_fix_rate": ratio(
                totals["e2e_successes"], totals["risk_cases"]
            ),
        }


def _labels_ready(report: dict) -> bool:
    # Reports predating explicit label groups cannot establish readiness.
    if "unlabeled_cases" not in report["metrics"]:
        return False
    risks = {key: values.get("risk_cases", 0) for key, values in report["by_split"].items()}
    return all(label_gates(report["metrics"]["unlabeled_cases"], risks).values())


def comparison_summary(
    baseline: dict, candidate: dict, minimum_f1_improvement: float = 0.02,
    minimum_execution_success: float = 0.98, minimum_safe_fix_rate: float = 0.75,
    minimum_e2e_fix_rate: float = 0.60,
) -> Dict[str, Any]:
    metrics = (
        "precision", "recall", "f1", "severity_accuracy", "severity_threshold_rate", "high_risk_recall",
        "clean_accuracy", "execution_success_rate", "safe_fix_rate",
        "e2e_security_fix_rate",
    )
    before, after = baseline["metrics"], candidate["metrics"]

    def protection(key):
        skipped = before.get(key) is None and after.get(key) is None
        return {
            "skipped": skipped,
            "passed": skipped or meets(after.get(key), before.get(key)),
        }

    quantitative_gates = {
        "label_readiness": {
            "passed": _labels_ready(baseline) and _labels_ready(candidate),
        },
        "validation_f1_improvement": {
            "passed": meets(
                candidate["by_split"]["validation"]["f1"],
                baseline["by_split"]["validation"]["f1"], minimum_f1_improvement,
            ),
            "minimum_delta": minimum_f1_improvement,
        },
        "high_risk_recall_non_regression": protection("high_risk_recall"),
        "clean_accuracy_non_regression": protection("clean_accuracy"),
        "holdout_f1_non_regression": {
            "passed": meets(
                candidate["by_split"]["holdout"]["f1"], baseline["by_split"]["holdout"]["f1"],
            ),
        },
        "execution_success": {
            "passed": (
                before.get("execution_failures") == after.get("execution_failures") == 0
                and meets(after["execution_success_rate"], minimum_execution_success)
            ),
            "minimum": minimum_execution_success,
        },
        # Older reports counted pattern checks as successes. Require independent
        # execution evidence even when callers set both rate thresholds to zero.
        "behavioral_repair_evidence": {
            "passed": (
                0 < candidate["metrics"].get("repair_passed", 0)
                <= candidate["metrics"].get("behavioral_tests_run", 0)
            ),
        },
        "safe_fix_rate": {
            "passed": meets(after["safe_fix_rate"], minimum_safe_fix_rate),
            "minimum": minimum_safe_fix_rate,
        },
        "e2e_security_fix_rate": {
            "passed": meets(after["e2e_security_fix_rate"], minimum_e2e_fix_rate),
            "minimum": minimum_e2e_fix_rate,
        },
    }
    source_kinds = set(candidate["dataset"].get("source_kinds") or [])
    provenance_gate = {
        "passed": source_kinds == {"public-github-pr"},
        "required_source_kind": "public-github-pr",
        "actual_source_kinds": sorted(source_kinds),
    }
    gates = dict(quantitative_gates)
    gates["production_data_provenance"] = provenance_gate
    quantitative_passed = all(
        item["passed"] for item in quantitative_gates.values()
    )
    return {
        "dataset_sha256": candidate["dataset"]["sha256"],
        "baseline": baseline["name"],
        "candidate": candidate["name"],
        "deltas": {
            metric: metric_delta(after.get(metric), before.get(metric))
            for metric in metrics
        },
        "release_gate": {
            "passed": all(item["passed"] for item in gates.values()),
            "quantitative_passed": quantitative_passed,
            "production_activation_allowed": (
                quantitative_passed and provenance_gate["passed"]
            ),
            "gates": gates,
        },
    }
