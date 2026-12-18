"""Prediction engine — orchestrates strategy selection and batch prediction."""

import dataclasses
import logging
from collections import defaultdict

from billing_cost_prediction.confidence import (
    backtest_pairs,
    calculate_confidence_from_history,
    calculate_error_stats,
    default_confidence,
)
from billing_cost_prediction.normalize import fill_missing_months as fill_missing_months_records
from billing_cost_prediction.strategies.base import PredictionStrategy
from billing_cost_prediction.strategies.exponential_smoothing import ExponentialSmoothingStrategy
from billing_cost_prediction.strategies.linear_trend import LinearTrendStrategy
from billing_cost_prediction.strategies.moving_average import MovingAverageStrategy
from billing_cost_prediction.strategies.seasonal import SeasonalStrategy
from billing_cost_prediction.types import (
    BillingMonth,
    BillingRecord,
    CloudProvider,
    PredictionBatchResult,
    PredictionResult,
)

logger = logging.getLogger(__name__)

DEFAULT_STRATEGIES: dict[str, PredictionStrategy] = {
    "exponential_smoothing": ExponentialSmoothingStrategy(alpha=0.3),
    "moving_average": MovingAverageStrategy(window_months=3),
    "linear_trend": LinearTrendStrategy(window_months=6),
    "seasonal": SeasonalStrategy(window_months=12),
}

# Preference order for ties: simpler stable strategies first.
STRATEGY_PRIORITY = ("moving_average", "exponential_smoothing", "linear_trend", "seasonal")


class PredictionEngine:
    """Cloud cost prediction engine — strategy-based, framework-agnostic.

    Usage:
        engine = PredictionEngine()
        results = engine.predict(records, months=12)
    """

    def __init__(
        self,
        strategies: dict[str, PredictionStrategy] | None = None,
    ) -> None:
        self.strategies = strategies or DEFAULT_STRATEGIES

    def predict(
        self,
        records: list[BillingRecord],
        months: int = 12,
        strategy: str = "auto",
        start_month: BillingMonth | None = None,
        fill_missing_months: bool = False,
    ) -> list[PredictionBatchResult]:
        """Predict future costs for a set of billing records.

        Args:
            records: Historical billing records, can span multiple resources.
            months: Number of future months to predict.
            strategy: Strategy name. "auto" picks the best strategy by rolling
                back-test error, with fallback when a strategy cannot predict a month.
            start_month: Base month for prediction window. Defaults to the
                month after the latest record.
            fill_missing_months: When True, insert zero-cost months for gaps in
                each resource history before predicting.

        Returns:
            One PredictionBatchResult per cloud provider.
        """
        if not records:
            return []

        if fill_missing_months:
            records = fill_missing_months_records(records)

        records_by_provider = self._group_by_provider(records)
        results: list[PredictionBatchResult] = []

        for provider, provider_records in records_by_provider.items():
            batch = self._predict_for_provider(
                provider_records,
                provider,
                months,
                strategy,
                start_month,
            )
            if batch:
                results.append(batch)

        return results

    def _predict_for_provider(
        self,
        records: list[BillingRecord],
        provider: CloudProvider,
        months: int,
        fallback_strategy: str,
        start_month: BillingMonth | None,
    ) -> PredictionBatchResult | None:
        records_by_resource = self._group_by_resource(records)

        if not records_by_resource:
            return None

        if start_month is None:
            all_months = sorted({r.billing_month for r in records})
            start_month = all_months[-1].next_month() if all_months else BillingMonth.from_date(2026, 1)

        all_results: list[PredictionResult] = []
        errors: list[str] = []
        total_predicted = 0.0

        for resource_id, resource_records in records_by_resource.items():
            chain = self._strategy_chain(fallback_strategy, resource_records)
            if not chain:
                errors.append(f"{resource_id}: no strategy found for '{fallback_strategy}'")
                continue

            strategies = [(name, self.strategies[name]) for name in chain if name in self.strategies]
            if not strategies:
                errors.append(f"{resource_id}: no strategy found for '{fallback_strategy}'")
                continue

            confidence = self._compute_confidence(resource_records, strategies)
            lower, upper = self._compute_bounds(resource_records, strategies)

            target = start_month
            for _ in range(months):
                strategy_result: PredictionResult | None = None
                try:
                    for _, candidate in strategies:
                        strategy_result = candidate.predict(resource_records, target)
                        if strategy_result is not None:
                            break
                    if strategy_result is not None:
                        predicted = strategy_result.predicted_cost
                        result = dataclasses.replace(
                            strategy_result,
                            confidence=confidence,
                            predicted_lower=round(min(predicted, max(0.0, predicted + lower)), 4),
                            predicted_upper=round(max(predicted, predicted + upper), 4),
                        )
                        all_results.append(result)
                        total_predicted += result.predicted_cost
                    else:
                        errors.append(f"{resource_id}/{target}: no strategy produced a prediction")
                except Exception as exc:
                    errors.append(f"{resource_id}/{target}: {exc}")
                target = target.next_month()

        return PredictionBatchResult(
            results=all_results,
            provider=provider,
            total_resources=len(records_by_resource),
            total_predicted=round(total_predicted, 2),
            errors=errors,
        )

    def _strategy_chain(
        self,
        strategy_name: str,
        records: list[BillingRecord],
    ) -> list[str]:
        """Return ordered strategy names to try for a resource.

        Explicit strategy names are used as-is (no fallback) to preserve caller intent.
        "auto" ranks available strategies by rolling back-test error and uses the rest as fallbacks.
        """
        if strategy_name != "auto":
            return [strategy_name]

        n = len(records)
        if n < 3:
            preferred = "moving_average" if n <= 1 else "exponential_smoothing"
            return [name for name in (preferred, "moving_average") if name in self.strategies]

        candidates = [
            name for name in STRATEGY_PRIORITY if self._strategy_supported(name, n) and name in self.strategies
        ]
        if not candidates:
            return ["moving_average"]

        scored: list[tuple[bool, float, int, str]] = []
        for priority, name in enumerate(candidates):
            strategy = self.strategies[name]
            score = self._backtest_score(records, strategy)
            scored.append((score is None, score if score is not None else float("inf"), priority, name))
        scored.sort()
        return [name for _, _, _, name in scored]

    @staticmethod
    def _strategy_supported(name: str, history_points: int) -> bool:
        minimums = {
            "moving_average": 1,
            "exponential_smoothing": 2,
            "linear_trend": 3,
            "seasonal": 12,
        }
        return history_points >= minimums.get(name, 999)

    @staticmethod
    def _backtest_score(records: list[BillingRecord], strategy: PredictionStrategy) -> float | None:
        test_window = max(1, min(3, len(records) // 3))
        pairs = backtest_pairs(records, strategy.predict, test_window=test_window)
        if not pairs:
            return None
        errors: list[float] = []
        for predicted, actual in pairs:
            if actual > 0:
                errors.append(abs(predicted - actual) / actual)
            elif predicted != 0:
                errors.append(1.0)
            else:
                errors.append(0.0)
        return sum(errors) / len(errors) if errors else None

    def _find_backtest_strategy(
        self,
        records: list[BillingRecord],
        strategies: list[tuple[str, PredictionStrategy]],
        test_window: int,
    ) -> PredictionStrategy | None:
        """Pick the first strategy with usable back-test samples, allowing fallback strategies."""
        tried: set[str] = set()
        for name, strategy in strategies:
            tried.add(name)
            if backtest_pairs(records, strategy.predict, test_window=test_window):
                return strategy
        for name in STRATEGY_PRIORITY:
            if name in tried or name not in self.strategies or not self._strategy_supported(name, len(records)):
                continue
            strategy = self.strategies[name]
            if backtest_pairs(records, strategy.predict, test_window=test_window):
                return strategy
        return None

    def _compute_confidence(
        self,
        records: list[BillingRecord],
        strategies: list[tuple[str, PredictionStrategy]],
    ) -> float:
        if len(records) <= 2:
            return default_confidence(len(records))
        test_window = max(3, min(12, len(records) // 4))
        strategy = self._find_backtest_strategy(records, strategies, test_window)
        if strategy is None:
            return default_confidence(len(records))
        return calculate_confidence_from_history(records, strategy.predict, test_window=test_window)

    def _compute_bounds(
        self,
        records: list[BillingRecord],
        strategies: list[tuple[str, PredictionStrategy]],
    ) -> tuple[float, float]:
        """Return (offset_to_lower, offset_to_upper) for 95% prediction interval.

        Uses back-test error standard deviation. Zero offset when
        insufficient data for error estimation.
        """
        if len(records) <= 2:
            return (0.0, 0.0)
        test_window = max(3, min(12, len(records) // 4))
        strategy = self._find_backtest_strategy(records, strategies, test_window)
        if strategy is None:
            return (0.0, 0.0)
        _mean_err, std_err = calculate_error_stats(records, strategy.predict, test_window=test_window)
        if std_err == 0.0:
            return (0.0, 0.0)
        # 95% interval: ±1.96σ
        margin = round(1.96 * std_err, 4)
        return (-margin, margin)

    @staticmethod
    def _group_by_provider(
        records: list[BillingRecord],
    ) -> dict[CloudProvider, list[BillingRecord]]:
        groups: dict[CloudProvider, list[BillingRecord]] = defaultdict(list)
        for r in records:
            groups[r.cloud_provider].append(r)
        return dict(groups)

    @staticmethod
    def _group_by_resource(
        records: list[BillingRecord],
    ) -> dict[str, list[BillingRecord]]:
        """Group by resource and aggregate multiple rows within the same month."""
        grouped: dict[str, dict[BillingMonth, list[BillingRecord]]] = defaultdict(lambda: defaultdict(list))
        for record in records:
            grouped[record.resource_id][record.billing_month].append(record)

        result: dict[str, list[BillingRecord]] = {}
        for resource_id, by_month in grouped.items():
            monthly: list[BillingRecord] = []
            for month in sorted(by_month):
                month_records = by_month[month]
                if len(month_records) == 1:
                    monthly.append(month_records[0])
                else:
                    first = month_records[0]
                    monthly.append(
                        dataclasses.replace(
                            first,
                            cost=round(sum(r.cost for r in month_records), 6),
                            usage_quantity=sum(r.usage_quantity for r in month_records),
                        )
                    )
            result[resource_id] = monthly
        return result
