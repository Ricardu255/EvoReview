"""Annotation states shared by PR scoring, replay and readiness checks."""
from typing import Dict, List, Tuple


# These generators explicitly construct negative cases with empty labels.
_FIXTURE_KINDS = ("offline-fixture", "mutation-synthetic", "synthetic-controlled")
LABEL_COUNTS = ("risk_cases", "clean_cases", "no_comment_cases", "unlabeled_cases")


def case_labels(
    case: dict, *, require_should_comment: bool = False,
) -> Tuple[str, List[dict]]:
    """Return a mutually exclusive scoring group and its actionable findings."""
    findings = case.get("expected_findings")
    if not isinstance(findings, list):
        raise ValueError("expected_findings must be an array")

    status = case.get("label_status")
    if "label_status" in case and status not in ("labeled", "confirmed_clean", "unlabeled"):
        raise ValueError("invalid label_status")
    if not findings:
        if status == "labeled":
            raise ValueError("empty findings require confirmed_clean or unlabeled status")
        source = (case.get("source") or {}).get("kind")
        if status == "confirmed_clean" or (status is None and source in _FIXTURE_KINDS):
            return "clean", []
        return "unlabeled", []

    if status in ("confirmed_clean", "unlabeled"):
        raise ValueError("label_status conflicts with nonempty expected_findings")
    actionable = []
    for item in findings:
        if not isinstance(item, dict):
            raise ValueError("expected_findings must contain objects")
        if require_should_comment and "should_comment" not in item:
            raise ValueError("human labels must include should_comment")
        flag = item.get("should_comment", True)
        if not isinstance(flag, bool):
            raise ValueError("should_comment must be a boolean")
        if flag:
            actionable.append(item)
    return ("risk" if actionable else "no_comment"), actionable


def label_gates(unlabeled_cases: int, risk_by_split: Dict[str, int]) -> Dict[str, bool]:
    """Require reviewed data and positive support for both detection evaluations."""
    return {
        "labels_complete": unlabeled_cases == 0,
        "validation_risk_present": risk_by_split.get("validation", 0) > 0,
        "holdout_risk_present": risk_by_split.get("holdout", 0) > 0,
    }
