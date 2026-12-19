"""Prediction accuracy tracking — MAPE and per-resource metrics."""

from collections import defaultdict

from billing_cost_prediction.types import BillingRecord, PredictionResult


class MAPETracker:
    """Tracks Mean Absolute Percentage Error of predictions vs actuals.

    Records prediction-actual pairs over time and computes aggregate MAPE.
    """

    def __init__(self) -> None:
        self._abs_errors: list[float] = []
        self._by_resource: dict[str, list[float]] = defaultdict(list)
        self._count = 0
        self._weighted_error_sum = 0.0
        self._actual_cost_sum = 0.0
        self._skipped_zero_actual = 0

    @property
    def count(self) -> int:
        return self._count

    def record(
        self,
        predictions: list[PredictionResult],
        actuals: list[BillingRecord],
    ) -> None:
        if len(predictions) != len(actuals):
            raise ValueError(
                f"predictions and actuals must have same length, got {len(predictions)} and {len(actuals)}"
            )

        for pred, actual in zip(predictions, actuals, strict=False):
            if pred.resource_id != actual.resource_id:
                raise ValueError(
                    f"resource_id mismatch: prediction has '{pred.resource_id}', actual has '{actual.resource_id}'"
                )
            if pred.predict_month != actual.billing_month:
                raise ValueError(
                    f"month mismatch: prediction for '{pred.predict_month}', actual for '{actual.billing_month}'"
                )
            if actual.cost <= 0:
                self._skipped_zero_actual += 1
                continue
            ape = abs(pred.predicted_cost - actual.cost) / actual.cost * 100
            self._abs_errors.append(ape)
            self._by_resource[pred.resource_id].append(ape)
            self._weighted_error_sum += ape * actual.cost
            self._actual_cost_sum += actual.cost
            self._count += 1

    def mape(self) -> float:
        """Overall MAPE across all recorded predictions."""
        if not self._abs_errors:
            return 0.0
        return round(sum(self._abs_errors) / len(self._abs_errors), 2)

    def weighted_mape(self) -> float:
        """Cost-weighted MAPE: large actual costs contribute more."""
        if self._actual_cost_sum <= 0:
            return 0.0
        return round(self._weighted_error_sum / self._actual_cost_sum, 2)

    def mape_by_resource(self, max_resources: int | None = None) -> dict[str, float]:
        """Per-resource MAPE; optionally cap returned resources to highest-error ones."""
        items = [(rid, round(sum(errs) / len(errs), 2)) for rid, errs in self._by_resource.items() if errs]
        if max_resources is not None and len(items) > max_resources:
            items.sort(key=lambda item: item[1], reverse=True)
            items = items[:max_resources]
        return dict(items)

    @property
    def skipped_zero_actual(self) -> int:
        return self._skipped_zero_actual

    def reset(self) -> None:
        self._abs_errors.clear()
        self._by_resource.clear()
        self._count = 0
        self._weighted_error_sum = 0.0
        self._actual_cost_sum = 0.0
        self._skipped_zero_actual = 0
