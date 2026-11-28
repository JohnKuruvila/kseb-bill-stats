from datetime import date

import pytest

from app.config import _as_int
from app.services.parser_service import ParsedBill, infer_billing_metadata


def test_infer_bi_monthly_billing_period():
    first = ParsedBill(
        record_key="one",
        record_id="one",
        bill_number="1",
        bill_date=date(2025, 1, 1),
        due_date=None,
        total_amount=100.0,
        metrics={},
    )
    second = ParsedBill(
        record_key="two",
        record_id="two",
        bill_number="2",
        bill_date=date(2025, 3, 2),
        due_date=None,
        total_amount=200.0,
        metrics={},
    )

    enriched = infer_billing_metadata([first, second])

    assert enriched[1]["billing_period_days"] == 60
    assert enriched[1]["billing_period_category"] == "bi-monthly"


def test_missing_month_does_not_become_a_bi_monthly_cycle():
    bills = [
        ParsedBill(str(index), str(index), str(index), bill_date, None, 100.0, {"billing_period_cycle": "monthly"})
        for index, bill_date in enumerate([date(2025, 1, 1), date(2025, 3, 1), date(2025, 4, 1)])
    ]
    first, after_gap, next_month = infer_billing_metadata(bills)
    assert first["billing_period_category"] == "monthly"
    assert after_gap["billing_period_days"] is None
    assert after_gap["billing_period_category"] == "monthly"
    assert next_month["billing_period_days"] == 31


def test_history_without_cadence_metadata_rejects_gaps():
    dates = [date(2025, 1, 1), date(2025, 2, 1), date(2025, 4, 1), date(2025, 8, 1)]
    bills = [ParsedBill(str(index), str(index), str(index), bill_date, None, 100.0, {}) for index, bill_date in enumerate(dates)]
    assert [item["billing_period_days"] for item in infer_billing_metadata(bills)] == [None, 31, None, None]


def test_parse_date_validation_error_is_consistent():
    from app.services.parser_service import parse_date_string

    with pytest.raises(ValueError, match="Expected DD-MM-YYYY"):
        parse_date_string("2025/03/01")


def test_as_int_raises_clear_env_error():
    with pytest.raises(ValueError, match="SESSION_TTL_HOURS must be an integer"):
        _as_int("abc", 12, name="SESSION_TTL_HOURS")
