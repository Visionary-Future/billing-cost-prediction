"""Tests for prediction enhancements: aggregation, fallback, confidence, weighted MAPE."""

import pytest

from billing_cost_prediction import (
    MAPETracker,
    PredictionEngine,
    fill_missing_months,
)
from billing_cost_prediction.types import (
    BillingMonth,
    BillingRecord,
    CloudProvider,
    PredictionResult,
)


def _records(costs: list[float], resource_id: str = "res-001", base_month: str = "2026-01") -> list[BillingRecord]:
    month = BillingMonth.from_string(base_month)
    records = []
    for i, cost in enumerate(costs):
        m = month.months_ahead(i)
        records.append(
            BillingRecord(
                resource_id=resource_id,
                cloud_provider=CloudProvider.ALIBABA,
                billing_month=m,
                cost=cost,
            )
        )
    return records


class TestEngineEnhancements:
    def test_duplicate_rows_in_same_month_are_aggregated(self) -> None:
        records = [
            BillingRecord("res-1", CloudProvider.ALIBABA, BillingMonth(2026, 1), 50.0),
            BillingRecord("res-1", CloudProvider.ALIBABA, BillingMonth(2026, 1), 50.0),
            BillingRecord("res-1", CloudProvider.ALIBABA, BillingMonth(2026, 2), 100.0),
        ]
        result = PredictionEngine().predict(records, months=1)
        assert len(result) == 1
        assert len(result[0].results) == 1
        assert result[0].results[0].predicted_cost == pytest.approx(100.0)

    def test_engine_falls_back_when_primary_has_missing_month(self) -> None:
        records = []
        base = BillingMonth.from_string("2025-01")
        for i in range(12):
            records.append(
                BillingRecord(
                    "res-gap",
                    CloudProvider.AZURE,
                    base.months_ahead(i * 2),
                    100.0 + i,
                )
            )
        result = PredictionEngine().predict(records, months=3)
        assert len(result) == 1
        assert len(result[0].results) == 3
        assert result[0].errors == []

    def test_seasonal_with_12_months_has_confidence_and_interval(self) -> None:
        records = _records(list(range(100, 220, 10)))  # 12 months
        result = PredictionEngine().predict(
            records, months=1, strategy="seasonal", start_month=BillingMonth.from_string("2027-01")
        )
        assert len(result) == 1
        item = result[0].results[0]
        assert item.method == "seasonal"
        assert 0.0 <= item.confidence <= 1.0
        assert item.confidence != 0.5
        assert item.predicted_lower <= item.predicted_cost <= item.predicted_upper

    def test_linear_trend_uses_actual_month_offsets(self) -> None:
        records = [
            BillingRecord("res-gap", CloudProvider.AZURE, BillingMonth(2026, 1), 100.0),
            BillingRecord("res-gap", CloudProvider.AZURE, BillingMonth(2026, 2), 110.0),
            # March missing
            BillingRecord("res-gap", CloudProvider.AZURE, BillingMonth(2026, 4), 130.0),
            BillingRecord("res-gap", CloudProvider.AZURE, BillingMonth(2026, 5), 140.0),
            BillingRecord("res-gap", CloudProvider.AZURE, BillingMonth(2026, 6), 150.0),
        ]
        result = PredictionEngine().predict(records, months=1, strategy="linear_trend")
        assert result[0].results[0].predicted_cost == pytest.approx(160.0)


class TestNormalizeEnhancements:
    def test_fill_missing_months(self) -> None:
        records = [
            BillingRecord("res-1", CloudProvider.AZURE, BillingMonth(2026, 1), 100.0),
            BillingRecord("res-1", CloudProvider.AZURE, BillingMonth(2026, 3), 300.0),
        ]
        filled = fill_missing_months(records)
        assert [r.billing_month.to_string() for r in filled] == ["2026-01", "2026-02", "2026-03"]
        assert filled[1].cost == 0.0
        assert filled[2].cost == 300.0


class TestWeightedMape:
    def test_weighted_mape_weights_by_actual_cost(self) -> None:
        tracker = MAPETracker()
        preds = [
            PredictionResult("a", CloudProvider.AZURE, BillingMonth(2026, 1), 1100.0),
            PredictionResult("b", CloudProvider.AZURE, BillingMonth(2026, 1), 20.0),
        ]
        actuals = [
            BillingRecord("a", CloudProvider.AZURE, BillingMonth(2026, 1), 1000.0),
            BillingRecord("b", CloudProvider.AZURE, BillingMonth(2026, 1), 10.0),
        ]
        tracker.record(preds, actuals)
        assert tracker.mape() == pytest.approx(55.0)
        assert tracker.weighted_mape() == pytest.approx(10.89, abs=0.01)

    def test_zero_actual_skipped_counted(self) -> None:
        tracker = MAPETracker()
        tracker.record(
            [PredictionResult("a", CloudProvider.AZURE, BillingMonth(2026, 1), 10.0)],
            [BillingRecord("a", CloudProvider.AZURE, BillingMonth(2026, 1), 0.0)],
        )
        assert tracker.count == 0
        assert tracker.skipped_zero_actual == 1


def test_metadata_is_preserved_in_prediction_result() -> None:
    record = BillingRecord(
        "res-meta",
        CloudProvider.AZURE,
        BillingMonth(2026, 1),
        100.0,
        metadata={"source_currency": "USD", "fx_rate": "7.0"},
    )
    result = PredictionEngine().predict([record], months=1, strategy="moving_average")
    assert result[0].results[0].metadata["source_currency"] == "USD"
    assert result[0].results[0].metadata["fx_rate"] == "7.0"
