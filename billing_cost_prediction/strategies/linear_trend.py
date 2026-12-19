"""Linear trend strategy — fits a linear regression to historical costs and extrapolates."""

from billing_cost_prediction.strategies.base import build_result
from billing_cost_prediction.types import BillingMonth, BillingRecord, PredictionResult


class LinearTrendStrategy:
    """Predicts future cost by fitting a linear trend to historical monthly costs.

    Suitable for workloads with consistent growth or decline patterns.
    """

    name = "linear_trend"

    def __init__(self, window_months: int = 6) -> None:
        if window_months < 3:
            raise ValueError("window_months must be >= 3 for meaningful trend")
        self.window_months = window_months

    def predict(
        self,
        records: list[BillingRecord],
        target_month: BillingMonth,
    ) -> PredictionResult | None:
        if not records:
            return None

        window = records[-self.window_months :]
        if len(window) < 3:
            return None

        costs = [r.cost for r in window]
        first_month = window[0].billing_month
        x_values = [self._months_between(first_month, r.billing_month) for r in window]
        slope, intercept = self._fit_linear(costs, x_values)

        target_x = self._months_between(first_month, target_month)
        predicted = intercept + slope * target_x
        if predicted < 0:
            predicted = 0.0

        avg_baseline = sum(costs) / len(costs)

        return build_result(
            records,
            target_month,
            predicted_cost=predicted,
            method=self.name,
            baseline_months=[r.billing_month for r in window],
            baseline_cost=avg_baseline,
        )

    @staticmethod
    def _fit_linear(y: list[float], x: list[int] | None = None) -> tuple[float, float]:
        """Simple linear regression: y = slope * x + intercept."""
        n = len(y)
        if n == 0:
            return 0.0, 0.0

        x_values = x if x is not None else list(range(n))
        x_mean = sum(x_values) / n
        y_mean = sum(y) / n

        numerator = sum((x_values[i] - x_mean) * (y[i] - y_mean) for i in range(n))
        denominator = sum((x_values[i] - x_mean) ** 2 for i in range(n))

        if denominator == 0:
            return 0.0, y_mean

        slope = numerator / denominator
        intercept = y_mean - slope * x_mean
        return slope, intercept

    @staticmethod
    def _months_between(a: BillingMonth, b: BillingMonth) -> int:
        return (b.year - a.year) * 12 + (b.month - a.month)
