"""Business logic for Module 7 — Quarterly & Annual Financial Statements.

Reads the real multi-period history in `financial_statements` (written by
`ingest/fetch_financial_statements.py`) and returns up to the last 4
quarterly and annual periods rendered by the Research page's Quarterly
Comparison and Annual Comparison tables.
"""
from contextlib import nullcontext
from typing import List, Optional, Tuple

from sqlalchemy import text

from db.db import engine

# Metric label -> financial_statements column. Every metric the brief
# asked for now has a real source column (unlike the old
# fundamental_service table, which was missing EBITDA/Operating
# Margin/Cash/Debt entirely) — see db/schema.sql's financial_statements
# table and ingest/fetch_financial_statements.py for exactly how each
# one is sourced or derived.
COMPARISON_METRICS: List[Tuple[str, str]] = [
    ("Revenue", "revenue_cr"),
    ("Net Profit", "net_profit_cr"),
    ("EPS", "eps"),
    ("EBITDA", "ebitda_cr"),
    ("EBITDA Margin", "ebitda_margin_pct"),
    ("Operating Margin", "operating_margin_pct"),
    ("Cash", "cash_cr"),
    ("Debt", "debt_cr"),
    ("Free Cash Flow", "free_cash_flow_cr"),
]

_HISTORY_QUERY = text(
    """
    select period_end, period_label, revenue_cr, net_profit_cr, eps, ebitda_cr,
           ebitda_margin_pct, operating_margin_pct, cash_cr, debt_cr, free_cash_flow_cr
    from financial_statements
    where symbol = :symbol and period_type = :period_type
    order by period_end desc
    limit :limit
    """
)


def _period_rows(symbol: str, period_type: str, limit: int = 2, conn=None) -> List[dict]:
    ctx = nullcontext(conn) if conn is not None else engine.connect()
    with ctx as active_conn:
        rows = (
            active_conn.execute(_HISTORY_QUERY, {"symbol": symbol.upper(), "period_type": period_type, "limit": limit})
            .mappings()
            .all()
        )
    return list(rows)


_COMPARISON_PERIODS = 4


def _comparison_table(symbol: str, period_type: str, conn=None) -> dict:
    rows = _period_rows(symbol, period_type, limit=_COMPARISON_PERIODS, conn=conn)
    if not rows:
        return {"labels": [], "rows": []}
    return {
        "labels": [row["period_label"] for row in rows],
        "rows": [
            {
                "metric": label,
                "values": [float(r[col]) if r[col] is not None else None for r in rows],
            }
            for label, col in COMPARISON_METRICS
        ],
    }


def get_quarterly_comparison(symbol: str, conn=None) -> dict:
    """GET /company/{symbol}/quarterly (and the embedded
    Company.quarterlyComparison field) — up to the last 4
    `period_type='quarterly'` rows for this symbol (newest first)."""
    return _comparison_table(symbol, "quarterly", conn=conn)


def get_annual_comparison(symbol: str, conn=None) -> dict:
    """GET /company/{symbol}/annual (and the embedded
    Company.annualComparison field) — up to the last 4
    `period_type='annual'` rows for this symbol (newest first)."""
    return _comparison_table(symbol, "annual", conn=conn)


# ---------------------------------------------------------------------------
# Trend signals (R1) — directional trend over the last 4 quarters.
# ---------------------------------------------------------------------------

# Number of periods to use for trend computation. 4 gives us 3 differences,
# enough to distinguish consistent direction from noise. If fewer periods
# exist (company is newer), we still compute with what is available.
_TREND_PERIODS = 4

_TREND_HISTORY_QUERY = text(
    """
    select period_end, revenue_cr, net_profit_cr, ebitda_margin_pct, free_cash_flow_cr
    from financial_statements
    where symbol = :symbol and period_type = 'quarterly'
    order by period_end desc
    limit :limit
    """
)


def _linear_direction(values: List[Optional[float]]) -> str:
    """Given a list of values ordered newest-first, return a human-readable
    direction label by fitting a simple slope across non-null values.

    Using (newest - oldest) / n_periods as the slope proxy — fast, robust
    to gaps, and interpretable without importing scipy. Returns:
      'Accelerating'  — positive slope ≥ +5% of the mean (strong improvement)
      'Improving'     — positive slope < +5% of the mean (mild improvement)
      'Steady'        — slope near zero (within ±2% of the mean)
      'Decelerating'  — negative slope > -10% of the mean (mild worsening)
      'Contracting'   — negative slope ≤ -10% of the mean (clear worsening)
      'Insufficient'  — fewer than 2 non-null values
    """
    non_null = [(i, v) for i, v in enumerate(values) if v is not None]
    if len(non_null) < 2:
        return "Insufficient"

    # Newest value is index 0 (query is DESC), oldest is last.
    newest_val = non_null[0][1]
    oldest_val = non_null[-1][1]
    n = non_null[-1][0] - non_null[0][0]  # actual period span

    if n == 0:
        return "Insufficient"

    slope = (newest_val - oldest_val) / n
    mean_abs = sum(abs(v) for _, v in non_null) / len(non_null)

    if mean_abs == 0:
        return "Steady"

    slope_pct = slope / mean_abs

    if slope_pct >= 0.05:
        return "Accelerating"
    if slope_pct >= 0.02:
        return "Improving"
    if slope_pct > -0.02:
        return "Steady"
    if slope_pct > -0.10:
        return "Decelerating"
    return "Contracting"


def build_earnings_quality_stats(records: list[dict]) -> Optional[dict]:
    """Shared earnings-quality calculation from newest-first quarterly statement rows."""
    profit_values = [
        float(rec["net_profit_cr"])
        for rec in records
        if rec.get("net_profit_cr") is not None
    ]
    n = len(profit_values)
    if n < 2:
        return None

    direction = _linear_direction(profit_values)
    overall_slope = profit_values[0] - profit_values[-1]
    pairs = [profit_values[i] - profit_values[i + 1] for i in range(n - 1)]
    if overall_slope >= 0:
        matching = sum(1 for d in pairs if d >= 0)
    else:
        matching = sum(1 for d in pairs if d < 0)
    consistency_score = round(matching / len(pairs), 3) if pairs else 0.0

    fcf_list = [
        float(rec["free_cash_flow_cr"])
        for rec in records
        if rec.get("free_cash_flow_cr") is not None
    ]
    cum_pat = sum(profit_values)
    cum_fcf = sum(fcf_list) if fcf_list else None
    cfo_to_pat_ratio = (
        round(cum_fcf / cum_pat, 2)
        if cum_fcf is not None and cum_pat > 0
        else None
    )

    return {
        "direction": direction,
        "consistency_score": consistency_score,
        "n_periods": n,
        "profit_series": profit_values,
        "cfo_to_pat_ratio": cfo_to_pat_ratio,
        "cum_fcf_cr": round(cum_fcf, 2) if cum_fcf is not None else None,
        "cum_pat_cr": round(cum_pat, 2),
    }


def _trend_signal(label: str, column_values: List[Optional[float]], unit: str = "") -> dict:
    direction = _linear_direction(column_values)
    non_null = [v for v in column_values if v is not None]
    delta = (non_null[0] - non_null[-1]) if len(non_null) >= 2 else None
    return {
        "metric": label,
        "direction": direction,
        "delta": delta,
        "unit": unit,
        # Full series newest-first so the frontend can spark if it wants.
        "series": column_values,
    }


_HISTORICAL_PE_QUERY = text(
    """
    select period_end, eps
    from financial_statements
    where symbol = :symbol and period_type = 'annual' and eps is not null and eps > 0
    order by period_end desc
    limit 5
    """
)

_QUARTERLY_PE_QUERY = text(
    """
    select period_end, eps
    from financial_statements
    where symbol = :symbol and period_type = 'quarterly' and eps is not null and eps > 0
    order by period_end desc
    limit 20
    """
)

_ANNUAL_PRICES_QUERY = text(
    """
    select
        substr(cast(date as text), 1, 4) as year_str,
        max(high) as annual_high,
        min(low)  as annual_low
    from prices_daily
    where symbol = :symbol
    group by substr(cast(date as text), 1, 4)
    order by year_str desc
    limit 5
    """
)


def _extract_year(val) -> int:
    if hasattr(val, "year"):
        return val.year
    if isinstance(val, str):
        return int(val[:4])
    return int(val)


def get_historical_pe_range(symbol: str, current_pe: Optional[float], conn=None) -> Optional[dict]:
    """Compute an approximate historical P/E range using annual EPS from
    `financial_statements` and annual OHLC from `prices_daily`. Falls back to
    summing 4 quarterly EPS figures when annual statements are unavailable.

    Returns a dict with:
      pe_min        — lowest approximate P/E over the window
      pe_25th       — 25th percentile P/E
      pe_median     — median P/E over the window
      pe_75th       — 75th percentile P/E
      pe_max        — highest approximate P/E over the window
      pe_mean       — average P/E over the window
      current_pe    — forwarded through (the snapshot P/E from financials_quarterly)
      percentile    — where current_pe sits in the historical distribution (0-100)
      years         — how many annual periods were used
    Returns None when fewer than 2 annual periods of EPS exist or prices are missing.
    """
    if current_pe is not None:
        try:
            current_pe = float(current_pe)
        except (ValueError, TypeError):
            current_pe = None

    ctx = nullcontext(conn) if conn is not None else engine.connect()
    with ctx as active_conn:
        eps_rows = active_conn.execute(_HISTORICAL_PE_QUERY, {"symbol": symbol.upper()}).mappings().all()
        # Fall back to quarterly statements if annual EPS has < 2 rows
        if len(eps_rows) < 2:
            q_rows = active_conn.execute(_QUARTERLY_PE_QUERY, {"symbol": symbol.upper()}).mappings().all()
            # Aggregate quarterly EPS into year sums
            q_by_year: dict[int, list[float]] = {}
            for r in q_rows:
                yr = _extract_year(r["period_end"])
                q_by_year.setdefault(yr, []).append(float(r["eps"]))
            eps_by_year: dict[int, float] = {
                yr: sum(vals) for yr, vals in q_by_year.items() if len(vals) >= 2 and sum(vals) > 0
            }
        else:
            eps_by_year: dict[int, float] = {
                _extract_year(row["period_end"]): float(row["eps"]) for row in eps_rows
            }

        price_rows = active_conn.execute(_ANNUAL_PRICES_QUERY, {"symbol": symbol.upper()}).mappings().all()

    if not eps_by_year or not price_rows:
        return None

    # Compute a mid-price P/E per year using (high+low)/2 as the representative price
    pe_vals: list[float] = []
    for row in price_rows:
        year = int(row["year_str"]) if "year_str" in row else _extract_year(row["year"])
        if year not in eps_by_year:
            continue
        eps = float(eps_by_year[year])
        if eps <= 0:
            continue
        mid_price = (float(row["annual_high"]) + float(row["annual_low"])) / 2
        pe = mid_price / eps
        if 0 < pe < 500:  # sanity cap — extremely high P/E is usually a transient loss year
            pe_vals.append(float(pe))

    if len(pe_vals) < 2:
        return None

    pe_sorted = sorted(pe_vals)
    pe_min = pe_sorted[0]
    pe_max = pe_sorted[-1]
    n = len(pe_sorted)
    mid = n // 2
    pe_median = pe_sorted[mid] if n % 2 else (pe_sorted[mid - 1] + pe_sorted[mid]) / 2
    pe_mean = sum(pe_sorted) / n

    # Interpolated 25th and 75th percentiles
    pe_25th = pe_min + 0.25 * (pe_max - pe_min) if n < 4 else (pe_sorted[int(0.25 * (n - 1))] + pe_sorted[int(0.25 * n)]) / 2
    pe_75th = pe_min + 0.75 * (pe_max - pe_min) if n < 4 else (pe_sorted[int(0.75 * (n - 1))] + pe_sorted[int(0.75 * n)]) / 2

    percentile: Optional[int] = None
    if current_pe is not None and current_pe > 0:
        if pe_max > pe_min:
            raw_pct = (current_pe - pe_min) / (pe_max - pe_min) * 100.0
            percentile = max(0, min(100, round(raw_pct)))
        else:
            percentile = 50

    return {
        "pe_min": round(pe_min, 1),
        "pe_25th": round(pe_25th, 1),
        "pe_median": round(pe_median, 1),
        "pe_75th": round(pe_75th, 1),
        "pe_max": round(pe_max, 1),
        "pe_mean": round(pe_mean, 1),
        "current_pe": round(current_pe, 1) if current_pe is not None else None,
        "percentile": percentile,
        "years": n,
    }


def get_trend_signals(symbol: str, conn=None) -> List[dict]:
    """Returns directional trend signals for the 4 key value-creation
    metrics — Revenue, Net Profit, EBITDA Margin, and Free Cash Flow —
    computed from the last 4 quarters of `financial_statements`.

    Each signal has:
      metric    — human-readable name
      direction — Accelerating | Improving | Steady | Decelerating |
                  Contracting | Insufficient
      delta     — raw difference (newest minus oldest), same units as series
      unit      — 'Cr' for absolute amounts, '%' for margin
      series    — [newest, ..., oldest] list for optional sparklines
    """
    ctx = nullcontext(conn) if conn is not None else engine.connect()
    with ctx as active_conn:
        rows = (
            active_conn.execute(
                _TREND_HISTORY_QUERY,
                {"symbol": symbol.upper(), "limit": _TREND_PERIODS},
            )
            .mappings()
            .all()
        )

    if not rows:
        return []

    def col(key: str) -> List[Optional[float]]:
        return [float(r[key]) if r[key] is not None else None for r in rows]

    return [
        _trend_signal("Revenue", col("revenue_cr"), "Cr"),
        _trend_signal("Net Profit", col("net_profit_cr"), "Cr"),
        _trend_signal("EBITDA Margin", col("ebitda_margin_pct"), "%"),
        _trend_signal("Free Cash Flow", col("free_cash_flow_cr"), "Cr"),
    ]

