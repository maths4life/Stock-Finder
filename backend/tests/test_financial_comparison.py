import os
import sys
from decimal import Decimal
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from schemas.company import ComparisonTable
from services.financial_statements_service import get_annual_comparison, get_quarterly_comparison


def _make_statement_row(label: str, revenue: float | None):
    return {
        "period_end": "2026-09-30",
        "period_label": label,
        "revenue_cr": Decimal(str(revenue)) if revenue is not None else None,
        "net_profit_cr": Decimal("100.0") if revenue is not None else None,
        "eps": Decimal("12.5") if revenue is not None else None,
        "ebitda_cr": Decimal("150.0") if revenue is not None else None,
        "ebitda_margin_pct": Decimal("25.0") if revenue is not None else None,
        "operating_margin_pct": Decimal("20.0") if revenue is not None else None,
        "cash_cr": Decimal("500.0") if revenue is not None else None,
        "debt_cr": Decimal("50.0") if revenue is not None else None,
        "free_cash_flow_cr": Decimal("80.0") if revenue is not None else None,
    }


def test_quarterly_comparison_returns_last_four_periods_without_diff_or_growth():
    mock_rows = [
        _make_statement_row("Q2 FY27", 1200.0),
        _make_statement_row("Q1 FY27", 1150.0),
        _make_statement_row("Q4 FY26", 1100.0),
        _make_statement_row("Q3 FY26", 1050.0),
    ]
    mock_conn = MagicMock()
    mock_conn.execute.return_value.mappings.return_value.all.return_value = mock_rows

    raw = get_quarterly_comparison("COLPAL", conn=mock_conn)
    _, params = mock_conn.execute.call_args[0]
    assert params["limit"] == 4
    assert params["period_type"] == "quarterly"

    table = ComparisonTable(**raw)
    assert table.labels == ["Q2 FY27", "Q1 FY27", "Q4 FY26", "Q3 FY26"]
    rev_row = next(r for r in table.rows if r.metric == "Revenue")
    assert rev_row.values == [1200.0, 1150.0, 1100.0, 1050.0]
    assert "diff" not in raw["rows"][0]
    assert "growthPct" not in raw["rows"][0]


def test_annual_comparison_handles_fewer_than_four_periods_and_nulls():
    partial_row = _make_statement_row("FY25", 4000.0)
    partial_row["debt_cr"] = None
    mock_rows = [
        _make_statement_row("FY26", 4400.0),
        partial_row,
    ]
    mock_conn = MagicMock()
    mock_conn.execute.return_value.mappings.return_value.all.return_value = mock_rows

    raw = get_annual_comparison("COLPAL", conn=mock_conn)
    _, params = mock_conn.execute.call_args[0]
    assert params["limit"] == 4
    assert params["period_type"] == "annual"

    table = ComparisonTable(**raw)
    assert table.labels == ["FY26", "FY25"]
    debt_row = next(r for r in table.rows if r.metric == "Debt")
    assert debt_row.values == [50.0, None]


def test_comparison_empty_when_no_statements():
    mock_conn = MagicMock()
    mock_conn.execute.return_value.mappings.return_value.all.return_value = []

    raw = get_quarterly_comparison("UNKNOWN", conn=mock_conn)
    table = ComparisonTable(**raw)
    assert table.labels == []
    assert table.rows == []
