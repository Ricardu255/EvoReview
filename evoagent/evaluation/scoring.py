"""Metric support and comparison rules shared by the two replay formats."""
from typing import Iterable, Optional


def ratio(numerator: float, denominator: int, digits: int = 4) -> Optional[float]:
    """Leave unsupported rates undefined, including zero over zero."""
    return round(numerator / denominator, digits) if denominator else None


def detection(tp: int, fp: int, fn: int) -> dict:
    """Compute F1 from counts without rounding precision and recall first."""
    return {
        "precision": ratio(tp, tp + fp),
        "recall": ratio(tp, tp + fn),
        "f1": ratio(2 * tp, 2 * tp + fp + fn),
    }


def metric_delta(after: Optional[float], before: Optional[float]) -> Optional[float]:
    """Report a change only if both measurements exist."""
    if before is None or after is None:
        return None
    return round(after - before, 4)


def meets(value: Optional[float], minimum: Optional[float], margin: float = 0) -> bool:
    """Check a required measurement, failing closed on missing evidence."""
    return value is not None and minimum is not None and value >= minimum + margin


def protected_changes(
    before: dict, after: dict, metrics: Iterable[str], tolerance: float,
) -> dict:
    """Separate optional metrics without support from lost support or regressions."""
    skipped, regressions = [], {}
    for key in metrics:
        old, new = before.get(key), after.get(key)
        if old is None:
            # A first prediction or match can make a previously undefined rate measurable.
            skipped.append(key)
        elif new is None or new + tolerance < old:
            regressions[key] = metric_delta(new, old)
    return {"skipped_metrics": skipped, "protected_metric_regressions": regressions}
