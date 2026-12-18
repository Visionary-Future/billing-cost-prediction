"""Confidence scoring based on historical prediction accuracy."""

from collections.abc import Callable

from billing_cost_prediction.types import BillingMonth, BillingRecord, PredictionResult


def backtest_pairs(
    records: list[BillingRecord],
    prediction_fn: Callable[[list[BillingRecord], BillingMonth], PredictionResult | None],
    test_window: int = 3,
) -> list[tuple[float, float]]:
    """Return (predicted, actual) pairs from rolling back-tests over the last months."""
    if len(records) < test_window + 2:
        return []

    sorted_records = sorted(records, key=lambda r: r.billing_month)
    pairs: list[tuple[float, float]] = []
    for i in range(test_window, 0, -1):
        split_at = len(sorted_records) - i
        training = sorted_records[:split_at]
        actual = sorted_records[split_at:]

        if not actual or not training:
            continue

        target_month = actual[0].billing_month
        actual_month_data = [r for r in actual if r.billing_month == target_month]
        if not actual_month_data:
            continue

        result = prediction_fn(training, target_month)
        if result is None:
            continue

        actual_cost = sum(r.cost for r in actual_month_data)
        pairs.append((result.predicted_cost, actual_cost))
    return pairs


def calculate_confidence_from_history(
    records: list[BillingRecord],
    prediction_fn: Callable[[list[BillingRecord], BillingMonth], PredictionResult | None],
    test_window: int = 3,
    fallback_confidence: float | None = None,
) -> float:
    """Calculate confidence by back-testing the prediction function against known data.

    For each of the last `test_window` months where we have actual cost data,
    run the prediction function using data from before that month, then compare
    predicted vs actual.

    Returns a confidence score between 0.0 and 1.0.
    """
    if len(records) < test_window + 2:
        return fallback_confidence if fallback_confidence is not None else 0.5

    error_rates: list[float] = []
    for predicted_cost, actual_cost in backtest_pairs(records, prediction_fn, test_window):
        if actual_cost > 0:
            error_rate = abs(predicted_cost - actual_cost) / max(actual_cost, predicted_cost)
        elif predicted_cost == 0:
            continue
        else:
            error_rate = 1.0
        error_rates.append(error_rate)

    if not error_rates:
        return fallback_confidence if fallback_confidence is not None else 0.5

    mean_error = sum(error_rates) / len(error_rates)
    confidence = 1.0 - min(mean_error, 1.0)
    return round(max(0.0, min(confidence, 1.0)), 4)


def calculate_error_stats(
    records: list[BillingRecord],
    prediction_fn: Callable[[list[BillingRecord], BillingMonth], PredictionResult | None],
    test_window: int = 3,
) -> tuple[float, float]:
    """Back-test and return (mean_absolute_error, std_error) in cost units.

    Uses the same back-testing logic as calculate_confidence_from_history
    but returns raw error statistics for prediction interval construction.
    """
    if len(records) < test_window + 2:
        return (0.0, 0.0)

    signed_errors = [predicted - actual for predicted, actual in backtest_pairs(records, prediction_fn, test_window)]

    if not signed_errors:
        return (0.0, 0.0)

    abs_errors = [abs(e) for e in signed_errors]
    mean_abs_err = sum(abs_errors) / len(abs_errors)
    if len(signed_errors) < 2:
        return (round(mean_abs_err, 4), 0.0)

    mean_signed = sum(signed_errors) / len(signed_errors)
    variance = sum((e - mean_signed) ** 2 for e in signed_errors) / (len(signed_errors) - 1)
    return (round(mean_abs_err, 4), round(variance**0.5, 4))


def default_confidence(data_points: int) -> float:
    """Fallback confidence based purely on sample size."""
    if data_points >= 12:
        return 0.85
    elif data_points >= 6:
        return 0.70
    elif data_points >= 3:
        return 0.55
    else:
        return 0.40
