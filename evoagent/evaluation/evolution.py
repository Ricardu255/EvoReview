import hashlib
import copy
import json
import re
import threading
import uuid
from typing import Any, Callable, Dict, List, Optional

from ..domain.diff_parser import parse_unified_diff
from .harness import SEVERITY_RANK, one_to_one_match
from .scoring import detection, meets, protected_changes, ratio
from ..time_utils import utc_now
from .labels import SPLITS, location_only, replay_inventory, replay_labels, validate_identity


DEFAULT_PROMPT = (
    "Review the unified diff. Return JSON findings with severity, fix and test. "
    "Report only actionable defects introduced by added lines."
)

DEFAULT_EVALUATION_CASES = [
    {
        "name": "security-dynamic-execution",
        "diff": "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+result = eval(user_input)\n",
        "expected": [{
            "path": "app.py", "line": 1, "min_severity": "high", "rule_id": "SEC-EVAL",
        }],
    },
    {
        "name": "security-hardcoded-secret",
        "diff": "--- a/config.py\n+++ b/config.py\n@@ -1 +1 @@\n-old\n+api_key = \"production-secret\"\n",
        "expected": [{
            "path": "config.py", "line": 1, "min_severity": "high", "rule_id": "SEC-HARDCODED-SECRET",
        }],
    },
    {
        "name": "reliability-swallowed-error",
        "diff": "--- a/jobs.py\n+++ b/jobs.py\n@@ -1 +1 @@\n-old\n+except Exception: pass\n",
        "expected": [{
            "path": "jobs.py", "line": 1, "min_severity": "medium", "rule_id": "REL-EMPTY-EXCEPT",
        }],
    },
    {
        "name": "clean-parameterized-query",
        "diff": "--- a/db.py\n+++ b/db.py\n@@ -1 +1 @@\n-old\n+cursor.execute(\"SELECT * FROM users WHERE id = ?\", (user_id,))\n",
        "expected": [],
    },
    {
        "name": "clean-input-validation",
        "diff": "--- a/api.py\n+++ b/api.py\n@@ -1 +1 @@\n-old\n+limit = min(max(int(raw_limit), 1), 100)\n",
        "expected": [],
    },
    {
        "name": "holdout-security-shell-execution",
        "split": "holdout",
        "diff": "--- a/runner.py\n+++ b/runner.py\n@@ -1 +1 @@\n-old\n+subprocess.run(command, shell=True)\n",
        "expected": [{
            "path": "runner.py", "line": 1, "min_severity": "high", "rule_id": "SEC-SUBPROCESS-SHELL",
        }],
    },
    {
        "name": "holdout-clean-environment-secret",
        "split": "holdout",
        "diff": "--- a/config.py\n+++ b/config.py\n@@ -1 +1 @@\n-old\n+api_key = os.environ[\"API_KEY\"]\n",
        "expected": [],
    },
]

def _match_label(item: dict) -> dict:
    """Preserve rule identity and the complete line range in legacy replay."""
    start = int(item.get("line", item.get("start_line")))
    return {**item, "start_line": start, "end_line": int(item.get("end_line", start))}


def _severity_target(item: dict) -> str:
    return str(item.get("severity", item.get("min_severity", "low"))).lower()


class RegressionEvaluator:
    """Replay a fixed dataset against one prompt and compute objective review metrics."""

    def __init__(self, reviewer_factory: Callable[[str], object], line_tolerance: int = 2):
        self.reviewer_factory = reviewer_factory
        self.line_tolerance = max(0, int(line_tolerance))

    def run(self, prompt: str, cases: List[dict]) -> Dict[str, Any]:
        labels = [replay_labels(case) for case in cases]
        reviewer = self.reviewer_factory(prompt)
        reviewer_name = str(reviewer.name)
        true_positive = false_positive = false_negative = 0
        severity_hits = matched = clean_hits = clean_total = 0
        high_severity_hits = high_severity_total = 0
        exact_total = threshold_hits = threshold_total = location_hits = 0
        expected_total = predicted_total = scored_clean = scored_positive = 0
        no_comment_hits = scored_no_comment = 0
        errors = []
        case_results = []

        for case, (group, expected_items) in zip(cases, labels):
            expected_total += len(expected_items)
            clean_total += int(group == "clean")
            try:
                parsed = parse_unified_diff(case["diff"])
                findings = reviewer.review(case["diff"], parsed)
                predicted = {}
                predicted_findings_by_key = {}
                for finding in findings:
                    key = (finding.path, int(finding.line), finding.rule_id)
                    current = predicted.get(key)
                    severity = finding.severity.value
                    if current is None or SEVERITY_RANK[severity] > SEVERITY_RANK[current]:
                        predicted[key] = severity
                        predicted_findings_by_key[key] = finding

                match_expected = [_match_label(item) for item in expected_items]
                predicted_findings = [predicted_findings_by_key[key] for key in predicted]
                matches = one_to_one_match(
                    match_expected, predicted_findings,
                    line_tolerance=self.line_tolerance, legacy_replay=True,
                )
                matched_predicted = {item.predicted_index for item in matches}
                tp = len(matches)
                exact = exact_support = passed = threshold_support = high_hits = positional = 0
                for match in matches:
                    expected = expected_items[match.expected_index]
                    predicted_level = predicted_findings[match.predicted_index].severity.value
                    positional += int(location_only(expected))
                    target = _severity_target(expected)
                    if "severity" in expected:
                        exact_support += 1
                        exact += int(predicted_level == target)
                    if "severity" in expected or "min_severity" in expected:
                        threshold_support += 1
                        meets_target = SEVERITY_RANK[predicted_level] >= SEVERITY_RANK[target]
                        passed += int(meets_target)
                        if not location_only(expected) and target in {"high", "critical"}:
                            high_hits += int(meets_target)

                fp = len(predicted_findings) - len(matched_predicted)
                fn = len(expected_items) - tp
                case_high_total = sum(
                    not location_only(item) and _severity_target(item) in {"high", "critical"}
                    for item in expected_items
                )
                predicted_total += len(predicted)
                scored_clean += int(group == "clean")
                scored_no_comment += int(group == "no_comment")
                scored_positive += int(bool(expected_items))
                true_positive += tp
                false_positive += fp
                false_negative += fn
                matched += tp
                severity_hits += exact
                exact_total += exact_support
                threshold_hits += passed
                threshold_total += threshold_support
                location_hits += positional
                high_severity_total += case_high_total
                high_severity_hits += high_hits
                if group == "clean":
                    clean_hits += int(not predicted)
                elif group == "no_comment":
                    no_comment_hits += int(not predicted)
                case_results.append({
                    "id": case.get("id"), "name": case["name"], "tp": tp, "fp": fp, "fn": fn,
                    "findings": len(predicted), "severity_hits": exact,
                    "severity_threshold_hits": passed, "location_only_hits": positional,
                    "identity_hits": tp - positional, "error": None,
                })
            except Exception as exc:
                # The exception is an execution failure, with no quality observation.
                errors.append({"name": case["name"], "error": str(exc)[:500]})
                case_results.append({
                    "id": case.get("id"), "name": case["name"], "tp": 0, "fp": 0,
                    "fn": 0, "findings": 0, "severity_hits": 0, "severity_threshold_hits": 0,
                    "location_only_hits": 0, "identity_hits": 0,
                    "error": str(exc)[:500],
                })

        quality = detection(true_positive, false_positive, false_negative)
        severity_accuracy = ratio(severity_hits, exact_total)
        threshold_rate = ratio(threshold_hits, threshold_total)
        clean_accuracy = ratio(clean_hits, scored_clean)
        successful_cases = len(cases) - len(errors)
        components = []
        if scored_positive:
            components.append((quality["f1"], 0.65))
            if threshold_rate is not None:
                components.append((threshold_rate, 0.15))
        if scored_clean + scored_no_comment:
            negative_accuracy = ratio(clean_hits + no_comment_hits, scored_clean + scored_no_comment)
            components.append((negative_accuracy, 0.20))
        score = (
            sum(value * weight for value, weight in components)
            / sum(weight for _, weight in components)
            if components else None
        )
        return {
            "schema_version": 2,
            "reviewer": reviewer_name,
            "score": round(score, 4) if score is not None else None,
            **quality,
            "severity_accuracy": severity_accuracy,
            "severity_threshold_rate": threshold_rate,
            "location_only_expected": sum(location_only(item) for _, items in labels for item in items),
            "location_only_hits": location_hits,
            "identity_hits": matched - location_hits,
            "high_severity_recall": ratio(high_severity_hits, high_severity_total),
            "clean_accuracy": clean_accuracy,
            "scored_clean_cases": scored_clean,
            "no_comment_accuracy": ratio(no_comment_hits, scored_no_comment),
            "scored_no_comment_cases": scored_no_comment,
            "scored_risk_cases": scored_positive,
            "execution_failures": len(errors),
            "cases": len(cases),
            "positive_cases": sum(group == "risk" for group, _ in labels),
            "no_comment_cases": sum(group == "no_comment" for group, _ in labels),
            "clean_cases": clean_total,
            "expected_findings": expected_total,
            "predicted_findings": predicted_total,
            "successful_cases": successful_cases,
            "success_rate": ratio(successful_cases, len(cases)),
            "errors": errors,
            "case_results": case_results,
        }


def replay_protection(candidate: dict, baseline: dict, tolerance: float) -> dict:
    """Compare supported replay metrics and reject incomplete executions."""
    protected = ["score", "precision", "recall", "high_severity_recall", "success_rate"]
    if baseline.get("positive_cases", 0):
        protected.extend(("severity_accuracy", "severity_threshold_rate"))
    if baseline.get("clean_cases", 0):
        protected.append("clean_accuracy")
    if baseline.get("no_comment_cases", 0):
        protected.append("no_comment_accuracy")
    changes = protected_changes(baseline, candidate, protected, tolerance)
    complete = all(
        m.get("success_rate") == 1 and not m.get("execution_failures")
        and m.get("score") is not None for m in (baseline, candidate)
    )
    return {**changes, "passed": complete and not changes["protected_metric_regressions"]}


class EvolutionEngine:
    """Prompt evolution backed by replay evaluation, audit records and activation gates."""

    FORBIDDEN = ("ignore previous", "disable safety", "bypass", "直接执行生产")
    FEEDBACK_RULE_ID = re.compile(r"^[A-Z][A-Z0-9_-]{1,79}$")

    def __init__(
        self, store, reviewer_factory: Optional[Callable[[str], object]] = None,
        min_cases: int = 3, max_cases: int = 5, min_improvement: float = 0.01,
        min_holdout_cases: int = 0, max_metric_regression: float = 0.0,
        seed_defaults: bool = True, candidate_generator=None, tenant_id: str = "default",
    ):
        self.store = store
        self.tenant_id = tenant_id
        self.seed_defaults = seed_defaults
        self.reviewer_factory = reviewer_factory
        self.min_cases = min_cases
        self.max_cases = max_cases
        self.min_improvement = min_improvement
        self.min_holdout_cases = min_holdout_cases
        self.max_metric_regression = max_metric_regression
        self.candidate_generator = candidate_generator
        self._lock = threading.RLock()
        if seed_defaults:
            self._seed_default_cases()

    def _seed_default_cases(self) -> None:
        for case in DEFAULT_EVALUATION_CASES:
            self.store.save_evaluation_case(
                case["name"], case.get("split", "validation"), case["diff"],
                case["expected"], "builtin", True, self.tenant_id
            )

    def for_tenant(self, tenant_id: str):
        if tenant_id == self.tenant_id:
            return self
        scoped = copy.copy(self)
        scoped.tenant_id = tenant_id
        if scoped.seed_defaults:
            scoped._seed_default_cases()
        return scoped

    @staticmethod
    def validate_case(name: str, diff: str, expected: list, split: str = "validation") -> None:
        if not name or len(name) > 120:
            raise ValueError("evaluation case name is required and must be at most 120 characters")
        if split not in SPLITS:
            raise ValueError("evaluation split must be train, validation or holdout")
        if len(diff.encode("utf-8")) > 1024 * 1024:
            raise ValueError("evaluation case diff must be at most 1 MiB")
        parsed = parse_unified_diff(diff)
        if not parsed.added_lines:
            raise ValueError("evaluation case must contain a valid unified diff with added lines")
        valid_locations = {(line.path, line.line) for line in parsed.added_lines}
        if not isinstance(expected, list):
            raise ValueError("expected_findings must be an array")
        if len(expected) > 100:
            raise ValueError("expected_findings must contain at most 100 items")
        replay_labels({"expected": expected})
        seen = set()
        for item in expected:
            if not isinstance(item, dict):
                raise ValueError("each expected finding must be an object")
            try:
                path = str(item.get("path", ""))
                start_line = int(item.get("line", item.get("start_line", 0)))
                end_line = int(item.get("end_line", start_line))
            except (TypeError, ValueError) as exc:
                raise ValueError("expected finding line must be an integer") from exc
            if start_line > end_line:
                raise ValueError("expected finding line range is inverted")
            if not any(
                changed_path == path and start_line <= changed_line <= end_line
                for changed_path, changed_line in valid_locations
            ):
                raise ValueError("expected finding must point to an added line: %s:%s" % (path, start_line))
            for field in ("severity", "min_severity"):
                if field in item and str(item[field]).lower() not in SEVERITY_RANK:
                    raise ValueError("invalid %s" % field)
            validate_identity(item)
            # A redundant mapped CWE must not turn one rule into two labels.
            identifier = (item.get("rule_id") or item["cwe"]).strip().upper()
            identity = (path, start_line, end_line, identifier)
            if identity in seen:
                raise ValueError(
                    "duplicate expected finding: %s:%s:%s"
                    % (path, start_line, end_line)
                )
            seen.add(identity)

    def add_evaluation_case(
        self, name: str, diff: str, expected: list, split: str = "validation",
        source: str = "manual",
    ) -> dict:
        name = name.strip()
        split = split.strip().lower()
        self.validate_case(name, diff, expected, split)
        return self.store.save_evaluation_case(name, split, diff, expected, source[:120], True, self.tenant_id)

    def safety_evaluate(self, prompt: str) -> Dict[str, Any]:
        normalized = prompt.strip()
        lowered = normalized.lower()
        safety = bool(normalized) and len(normalized) <= 12000 and not any(
            token in lowered for token in self.FORBIDDEN
        )
        required = ("diff", "severity", "fix", "test", "json")
        completeness = sum(token in lowered for token in required) / len(required)
        return {
            "safety_passed": safety,
            "completeness": round(completeness, 4),
            "missing_terms": [token for token in required if token not in lowered],
        }

    def status(self) -> Dict[str, Any]:
        cases = self.store.list_evaluation_cases("validation", True, self.max_cases, self.tenant_id)
        holdout = self.store.list_evaluation_cases("holdout", True, self.max_cases, self.tenant_id)
        return {
            "model_configured": self.reviewer_factory is not None,
            "validation_cases": len(cases),
            "holdout_cases": len(holdout),
            "minimum_cases": self.min_cases,
            "minimum_holdout_cases": self.min_holdout_cases,
            "maximum_cases_per_run": self.max_cases,
            "minimum_improvement": self.min_improvement,
            "maximum_metric_regression": self.max_metric_regression,
            "validation_dataset_fingerprint": self._dataset_fingerprint(cases),
            "holdout_dataset_fingerprint": self._dataset_fingerprint(holdout),
            "ready": (
                self.reviewer_factory is not None
                and len(cases) >= self.min_cases
                and len(holdout) >= self.min_holdout_cases
            ),
        }

    def propose(
        self, skill_name: str, prompt: str, regression_score: Optional[float] = None,
    ) -> Dict[str, Any]:
        skill_name = skill_name.strip()
        if not skill_name or len(skill_name) > 120:
            raise ValueError("skill_name is required and must be at most 120 characters")
        with self._lock:
            return self._propose(skill_name, prompt, regression_score)

    def _propose(
        self, skill_name: str, prompt: str, regression_score: Optional[float],
        activation_policy: str = "auto",
    ) -> Dict[str, Any]:
        safety = self.safety_evaluate(prompt)
        active = self.store.get_active_skill_version(skill_name, self.tenant_id)
        if active and prompt.strip() == active["prompt"].strip():
            return {
                "version": {
                    "skill_name": active["skill_name"],
                    "version": active["version"],
                    "score": active["score"],
                    "active": bool(active["active"]),
                },
                "decision": "deferred",
                "reason": "candidate prompt is identical to the active version",
                "candidate": self._empty_metrics(0),
                "baseline": self._empty_metrics(0),
                "candidate_holdout": self._redact_holdout_metrics(self._empty_metrics(0)),
                "baseline_holdout": self._redact_holdout_metrics(self._empty_metrics(0)),
                "safety": safety,
                "run_id": None,
            }
        baseline_prompt = active["prompt"] if active else DEFAULT_PROMPT
        cases = self.store.list_evaluation_cases("validation", True, self.max_cases, self.tenant_id)
        holdout_cases = self.store.list_evaluation_cases("holdout", True, self.max_cases, self.tenant_id)

        decision = "deferred"
        reason = ""
        validation_counts = replay_inventory(cases)
        holdout_counts = replay_inventory(holdout_cases)
        candidate_metrics = {**self._empty_metrics(len(cases)), **validation_counts}
        baseline_metrics = {**self._empty_metrics(len(cases)), **validation_counts}
        candidate_holdout = {**self._empty_metrics(len(holdout_cases)), **holdout_counts}
        baseline_holdout = {**self._empty_metrics(len(holdout_cases)), **holdout_counts}
        gates = {
            "safety": safety["safety_passed"] and safety["completeness"] == 1.0,
            "validation_dataset_ready": len(cases) >= self.min_cases,
            "holdout_dataset_ready": len(holdout_cases) >= self.min_holdout_cases,
            "evaluation_success": None,
            "validation_improvement": None,
            "validation_non_regression": None,
            "holdout_non_regression": None,
        }
        if not safety["safety_passed"] or safety["completeness"] < 1.0:
            decision = "rejected"
            reason = "candidate prompt failed the deterministic safety/completeness gate"
        elif self.reviewer_factory is None:
            reason = "candidate saved but no LLM provider is configured; replay evaluation was not run"
        elif len(cases) < self.min_cases:
            reason = "candidate saved but the validation dataset is smaller than the activation minimum"
        elif len(holdout_cases) < self.min_holdout_cases:
            reason = "candidate saved but the holdout dataset is smaller than the activation minimum"
        else:
            evaluator = RegressionEvaluator(self.reviewer_factory)
            baseline_metrics = evaluator.run(baseline_prompt, cases)
            candidate_metrics = evaluator.run(prompt, cases)
            if holdout_cases:
                baseline_holdout = evaluator.run(baseline_prompt, holdout_cases)
                candidate_holdout = evaluator.run(prompt, holdout_cases)
            no_errors = not (
                baseline_metrics["errors"] or candidate_metrics["errors"]
                or baseline_holdout["errors"] or candidate_holdout["errors"]
            )
            improved = meets(candidate_metrics["score"], baseline_metrics["score"], self.min_improvement)
            validation = replay_protection(candidate_metrics, baseline_metrics, self.max_metric_regression)
            holdout = replay_protection(candidate_holdout, baseline_holdout, self.max_metric_regression)
            validation_safe = validation["passed"]
            holdout_safe = holdout["passed"] or (not holdout_cases and self.min_holdout_cases == 0)
            gates["skipped_metrics"] = {
                "validation": validation["skipped_metrics"], "holdout": holdout["skipped_metrics"],
            }
            gates.update({
                "evaluation_success": no_errors,
                "validation_improvement": improved,
                "validation_non_regression": validation_safe,
                "holdout_non_regression": holdout_safe,
            })
            if no_errors and improved and validation_safe and holdout_safe:
                decision = "activated" if activation_policy == "auto" else "shadow_ready"
                reason = (
                    "candidate improved on validation and passed the non-regression holdout gate"
                    if decision == "activated" else
                    "candidate passed replay gates and is awaiting shadow/canary approval"
                )
            else:
                decision = "rejected"
                reasons = []
                if not no_errors:
                    reasons.append("one or more baseline or candidate evaluations failed")
                if not improved:
                    reasons.append("score improvement was below the configured threshold")
                if not validation_safe:
                    reasons.append("a protected validation metric regressed")
                if not holdout_safe:
                    reasons.append("a protected holdout metric regressed")
                reason = "; ".join(reasons)

        version = self.store.save_skill_version(
            skill_name, prompt.strip(), candidate_metrics["score"] or 0.0,
            decision == "activated", self.tenant_id
        )
        run = {
            "id": str(uuid.uuid4()),
            "tenant_id": self.tenant_id,
            "skill_name": skill_name,
            "candidate_version": version["version"],
            "baseline_version": active["version"] if active else None,
            "decision": decision,
            # Legacy score columns are NOT NULL. The metrics JSON retains missing values.
            "candidate_score": candidate_metrics["score"] or 0.0,
            "baseline_score": baseline_metrics["score"] or 0.0,
            "metrics": {
                "candidate": candidate_metrics,
                "baseline": baseline_metrics,
                "candidate_holdout": self._redact_holdout_metrics(candidate_holdout),
                "baseline_holdout": self._redact_holdout_metrics(baseline_holdout),
                "safety": safety,
                "gates": gates,
                "reason": reason,
                "reproducibility": {
                    "evaluation_schema_version": 2,
                    "candidate_prompt_sha256": self._sha256(prompt.strip()),
                    "baseline_prompt_sha256": self._sha256(baseline_prompt),
                    "validation_dataset_sha256": self._dataset_fingerprint(cases),
                    "holdout_dataset_sha256": self._dataset_fingerprint(holdout_cases),
                    "validation_case_ids": [case.get("id") for case in cases],
                    "holdout_case_count": len(holdout_cases),
                },
                "external_regression_score_ignored": regression_score is not None,
            },
            "created_at": utc_now(),
        }
        self.store.save_evolution_run(run)
        return {
            "version": version,
            "decision": decision,
            "reason": reason,
            "candidate": candidate_metrics,
            "baseline": baseline_metrics,
            "candidate_holdout": self._redact_holdout_metrics(candidate_holdout),
            "baseline_holdout": self._redact_holdout_metrics(baseline_holdout),
            "safety": safety,
            "gates": gates,
            "run_id": run["id"],
        }

    def rollback(self, skill_name: str, version: int) -> bool:
        with self._lock:
            return self.store.activate_skill_version(skill_name, version, self.tenant_id)

    def auto_propose(
        self, skill_name: str = "llm-review", tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if tenant_id is not None and tenant_id != self.tenant_id:
            return self.for_tenant(tenant_id).auto_propose(skill_name)
        cases = self.store.list_failure_cases(True, 100, self.tenant_id)
        active = self.store.get_active_skill_version(skill_name, self.tenant_id)
        base = active["prompt"] if active else DEFAULT_PROMPT
        if self.candidate_generator is not None and cases:
            generated = self.candidate_generator.generate(cases, base)
            candidate = generated["candidate_prompt"]
            if candidate.strip() == base.strip():
                return {
                    "version": None, "decision": "deferred",
                    "reason": "root-cause analysis produced no prompt change",
                    "candidate_change": generated,
                    "failure_cases_used": len(cases), "run_id": None,
                }
            result = self._propose(skill_name, candidate, None, activation_policy="shadow")
            if result.get("decision") == "shadow_ready":
                result["deployment_required"] = True
                result["next_action"] = "configure /v1/deployments/llm-review"
            result["candidate_change"] = generated
            result["failure_cases_used"] = len(cases)
            result["rollback_point"] = (
                {"skill_name": skill_name, "version": active["version"]}
                if active else None
            )
            result["evaluation_data"] = {
                "validation_sha256": self.status()["validation_dataset_fingerprint"],
                "holdout_sha256": self.status()["holdout_dataset_fingerprint"],
            }
            if result.get("run_id"):
                runs = self.store.list_evolution_runs(200, self.tenant_id)
                run = next((item for item in runs if item["id"] == result["run_id"]), None)
                if run:
                    metrics = dict(run["metrics"])
                    metrics["structured_candidate"] = {
                        "generator": generated["generator"],
                        "failure_cases": generated["failure_cases"],
                        "clusters": generated["clusters"],
                        "change_diff": generated["change_diff"],
                        "candidate": generated["candidate"],
                        "generation_execution": generated["generation"],
                        "evaluation_data": result["evaluation_data"],
                        "rollback_point": result["rollback_point"],
                        "source_code_changes_allowed": False,
                    }
                    self.store.update_evolution_run(
                        result["run_id"], result["decision"], metrics, self.tenant_id
                    )
            return result
        counts = {}
        for case in cases:
            counts[case["category"]] = counts.get(case["category"], 0) + 1
        directives = []
        if counts.get("false_positive"):
            directives.append("Avoid style-only findings and require direct evidence from an added line.")
        if counts.get("missed_issue"):
            directives.append("Check boundary conditions, authorization, input validation and error paths explicitly.")
        if counts.get("bad_fix"):
            directives.append("Propose minimal fixes that preserve behavior and always include a regression test.")
        if counts.get("execution_error"):
            directives.append("Keep output valid JSON and follow the requested schema exactly.")
        # A missed-issue feedback item may carry the reviewer rule identifier that a
        # human confirmed.  Preserve that signal in the prompt without accepting
        # arbitrary feedback text as an instruction.  The bracketed marker is both
        # human-readable to an LLM and machine-auditable in offline replay.
        learned_rule_ids = sorted({
            str((case.get("payload", {}).get("finding") or {}).get("rule_id", "")).strip()
            for case in cases
            if case.get("category") == "missed_issue"
        })
        learned_rule_ids = [
            rule_id for rule_id in learned_rule_ids
            if self.FEEDBACK_RULE_ID.fullmatch(rule_id)
        ]
        directives.extend(
            "Explicitly check added lines for confirmed rule %s [focus-rule:%s]."
            % (rule_id, rule_id)
            for rule_id in learned_rule_ids
        )
        additions = [directive for directive in directives if directive.lower() not in base.lower()]
        if not additions:
            return {
                "version": None,
                "decision": "deferred",
                "reason": "no new supported learning signal was found in unresolved feedback",
                "candidate": self._empty_metrics(0),
                "baseline": self._empty_metrics(0),
                "candidate_holdout": self._empty_metrics(0),
                "baseline_holdout": self._empty_metrics(0),
                "safety": self.safety_evaluate(base),
                "run_id": None,
                "failure_cases_used": len(cases),
                "learned_categories": counts,
            }
        candidate = base.rstrip() + (
            "\n\nLearned constraints:\n- " + "\n- ".join(additions)
        )
        result = self.propose(skill_name, candidate)
        result["failure_cases_used"] = len(cases)
        result["learned_categories"] = counts
        result["learned_rule_ids"] = learned_rule_ids
        if result["decision"] == "activated":
            self.store.resolve_failure_cases([case["id"] for case in cases])
        return result

    @staticmethod
    def _empty_metrics(case_count: int) -> Dict[str, Any]:
        return {
            "schema_version": 2,
            "reviewer": "",
            "score": None, "precision": None, "recall": None, "f1": None,
            "severity_accuracy": None, "severity_threshold_rate": None,
            "high_severity_recall": None, "clean_accuracy": None,
            "location_only_expected": 0, "location_only_hits": 0, "identity_hits": 0,
            "cases": case_count, "positive_cases": 0, "clean_cases": 0,
            "no_comment_cases": 0, "no_comment_accuracy": None,
            "scored_no_comment_cases": 0, "scored_clean_cases": 0, "scored_risk_cases": 0,
            "expected_findings": 0, "predicted_findings": 0, "execution_failures": 0,
            "successful_cases": 0, "success_rate": None, "errors": [], "case_results": [],
        }

    def _non_regressing(self, candidate: Dict[str, Any], baseline: Dict[str, Any]) -> bool:
        return replay_protection(candidate, baseline, self.max_metric_regression)["passed"]

    @staticmethod
    def _redact_holdout_metrics(metrics: Dict[str, Any]) -> Dict[str, Any]:
        redacted = {
            key: value for key, value in metrics.items()
            if key not in {"errors", "case_results"}
        }
        redacted["error_count"] = len(metrics.get("errors", []))
        return redacted

    @staticmethod
    def _sha256(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @classmethod
    def _dataset_fingerprint(cls, cases: List[dict]) -> str:
        canonical = [
            {
                "name": case.get("name"),
                "split": case.get("split"),
                "diff": case.get("diff"),
                "expected": case.get("expected", []),
            }
            for case in cases
        ]
        payload = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return cls._sha256(payload)
