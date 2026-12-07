"""Combines stored fundamentals + technicals into a single score per symbol.

Reuses analysis/scoring_engine.py -- the exact same rule functions
services/company_service.py calls on every live request -- so the
`scores` table (read by Discover/Screener for SQL-level sorting) never
drifts from what a user sees on a company's own detail page. This file's
only remaining job is data plumbing: pull the wider field set the engine
needs out of Postgres, shape it into the engine's flat dict contract,
and persist the result.

Usage:
    python -m ingest.compute_scores
"""
from collections import defaultdict
import datetime

from sqlalchemy import text

from analysis.scoring_engine import compute_scores, verdict_for
from ingest.db import get_engine, multi_row_upsert
from ingest.resilience import RunSummary, assert_healthy, retry
# Milestone 5 / Module 8: no change needed here. UNIVERSE resolves through
# ingest/universe.py's CSV-backed load_universe() instead of a hardcoded
# list — this import is unchanged and transparently picked up the Module 8
# expansion from ~100 to 498 companies (data/universe_nifty500.csv) with
# zero edits to this file. This script is DB-only (reads prices_daily /
# financials_quarterly, no external API calls), so the larger universe
# means more per-symbol queries, not more network flakiness -- no
# retry/concurrency changes were needed here the way fetch_prices.py and
# fetch_fundamentals.py needed them.
from ingest.universe import UNIVERSE


@retry(times=3, base_delay_seconds=2.0)
def fetch_latest_fundamentals(engine, symbol: str) -> dict | None:
    query = text(
        """
        select roe_pct, roce_pct, pe, pb, peg, revenue_growth_pct,
               profit_growth_pct, dividend_yield_pct, debt_to_equity,
               current_ratio
        from financials_quarterly
        where symbol = :symbol
        order by updated_at desc
        limit 1
        """
    )
    with engine.connect() as conn:
        row = conn.execute(query, {"symbol": symbol}).mappings().first()
    return dict(row) if row else None


@retry(times=3, base_delay_seconds=2.0)
def fetch_technicals(engine, symbol: str) -> dict | None:
    query = text(
        """
        select close, rsi_14, above_50dma, above_200dma, golden_cross,
               death_cross, change_pct, high_52w, low_52w,
               avg_volume_20, as_of_date
        from technical_snapshot
        where symbol = :symbol
        """
    )
    with engine.connect() as conn:
        row = conn.execute(query, {"symbol": symbol}).mappings().first()
    return dict(row) if row else None


@retry(times=3, base_delay_seconds=2.0)
def fetch_latest_volume(engine, symbol: str) -> int | None:
    query = text(
        """
        select volume from prices_daily
        where symbol = :symbol
        order by date desc
        limit 1
        """
    )
    with engine.connect() as conn:
        row = conn.execute(query, {"symbol": symbol}).mappings().first()
    return int(row["volume"]) if row and row["volume"] is not None else None


@retry(times=3, base_delay_seconds=2.0)
def fetch_shareholding_snapshot(engine, symbol: str) -> dict:
    query = text(
        """
        select promoter_pct, fii_pct, dii_pct, pledge_pct from shareholding_pattern
        where symbol = :symbol
        order by period_end desc nulls last, quarter desc
        limit 1
        """
    )
    with engine.connect() as conn:
        row = conn.execute(query, {"symbol": symbol}).mappings().first()
    if not row:
        return {}
    return {
        "promoter_pct": float(row["promoter_pct"]) if row.get("promoter_pct") is not None else None,
        "fii_pct": float(row["fii_pct"]) if row.get("fii_pct") is not None else None,
        "dii_pct": float(row["dii_pct"]) if row.get("dii_pct") is not None else None,
        "pledge_pct": float(row["pledge_pct"]) if row.get("pledge_pct") is not None else None,
    }


@retry(times=3, base_delay_seconds=2.0)
def fetch_sector_avg_pe(engine) -> dict[str, float]:
    """One query for the whole universe: average P/E per sector, used
    for the engine's sector-relative P/E metric. Computed here (not
    per-symbol) to avoid N+1 queries across a ~100-company universe --
    see services/company_service.py's `_fetch_sector_avg_pe` for the
    identical query used on the live-request path, so both callers
    compare against the same peer set."""
    query = text(
        """
        select c.sector, avg(f.pe) as avg_pe, count(*) as n
        from companies c
        join financials_quarterly f
            on f.symbol = c.symbol and f.quarter = 'latest'
        where c.is_active and f.pe is not null and f.pe > 0
        group by c.sector
        having count(*) >= 2
        """
    )
    with engine.connect() as conn:
        rows = conn.execute(query).mappings().all()
    return {row["sector"]: float(row["avg_pe"]) for row in rows}


# ---------------------------------------------------------------------------
# Sprint 3 (v2): batch pre-computation helpers
# Mirror of the queries in services/company_service.py — same SQL, same
# peer-set rules, so the batch-persisted `scores` table and the live
# per-request score can never use different inputs.
# ---------------------------------------------------------------------------


@retry(times=3, base_delay_seconds=2.0)
def compute_sector_percentiles(engine) -> dict[str, dict]:
    """Returns {symbol: {sectorRoePercentile, sectorRocePercentile, sectorDePercentile}}.
    Only sectors with >= 3 active peers included. D/E percentile is inverted."""
    query = text(
        """
        with latest_de as (
            select symbol, debt_to_equity
            from (
                select symbol, debt_to_equity,
                       row_number() over (partition by symbol order by fiscal_year_end desc nulls last) as rn
                from financials_quarterly
                where debt_to_equity is not null
            ) sub
            where rn = 1
        ),
        universe as (
            select c.symbol, c.sector,
                   f.roe_pct, f.roce_pct,
                   d.debt_to_equity
            from companies c
            join financials_quarterly f
                on f.symbol = c.symbol and f.quarter = 'latest'
            left join latest_de d on d.symbol = c.symbol
            where c.is_active
        ),
        sector_counts as (
            select sector, count(*) as n
            from universe
            group by sector
            having count(*) >= 3
        )
        select u.symbol, u.sector, u.roe_pct, u.roce_pct, u.debt_to_equity
        from universe u
        join sector_counts sc on sc.sector = u.sector
        """
    )
    with engine.connect() as conn:
        rows = conn.execute(query).mappings().all()
    if not rows:
        return {}

    from collections import defaultdict
    by_sector: dict[str, list] = defaultdict(list)
    for row in rows:
        by_sector[row["sector"]].append(dict(row))

    result: dict[str, dict] = {}
    for sector, peers in by_sector.items():
        roe_vals = sorted([(p["symbol"], float(p["roe_pct"])) for p in peers if p["roe_pct"] is not None], key=lambda x: x[1])
        roce_vals = sorted([(p["symbol"], float(p["roce_pct"])) for p in peers if p["roce_pct"] is not None], key=lambda x: x[1])
        de_vals = sorted([(p["symbol"], float(p["debt_to_equity"])) for p in peers if p["debt_to_equity"] is not None], key=lambda x: x[1])

        def _pct(sym, ranked):
            for i, (s, _) in enumerate(ranked):
                if s == sym:
                    return round((i + 0.5) / len(ranked) * 100, 1)
            return None

        def _inv_pct(sym, ranked):
            p = _pct(sym, ranked)
            return round(100 - p, 1) if p is not None else None

        for p in peers:
            sym = p["symbol"]
            result[sym] = {
                "sectorRoePercentile": _pct(sym, roe_vals),
                "sectorRocePercentile": _pct(sym, roce_vals),
                "sectorDePercentile": _inv_pct(sym, de_vals),
            }
    return result


@retry(times=3, base_delay_seconds=2.0)
def fetch_fii_dii_trend(engine, symbol: str) -> dict | None:
    """Returns {fiiTrendPct, diiTrendPct} for one symbol, or None if < 2 quarters."""
    query = text(
        """
        select fii_pct, dii_pct
        from shareholding_pattern
        where symbol = :symbol
        order by period_end desc nulls last, quarter desc
        limit 2
        """
    )
    with engine.connect() as conn:
        rows = conn.execute(query, {"symbol": symbol}).mappings().all()
    if len(rows) < 2:
        return None
    fii_t = (
        round(float(rows[0]["fii_pct"]) - float(rows[1]["fii_pct"]), 4)
        if rows[0]["fii_pct"] is not None and rows[1]["fii_pct"] is not None else None
    )
    dii_t = (
        round(float(rows[0]["dii_pct"]) - float(rows[1]["dii_pct"]), 4)
        if rows[0]["dii_pct"] is not None and rows[1]["dii_pct"] is not None else None
    )
    return {"fiiTrendPct": fii_t, "diiTrendPct": dii_t}


def _build_earnings_quality_dict(rows: list[dict]) -> dict | None:
    values = [float(r["net_profit_cr"]) for r in rows if r["net_profit_cr"] is not None]
    n = len(values)
    if n < 2:
        return None
    from services.financial_statements_service import _linear_direction
    direction = _linear_direction(values)
    overall_slope = values[0] - values[-1]
    pairs = [values[i] - values[i + 1] for i in range(n - 1)]
    matching = sum(1 for d in pairs if (d >= 0 if overall_slope >= 0 else d < 0))
    consistency_score = round(matching / len(pairs), 3) if pairs else 0.0

    fcf_list = [float(r["free_cash_flow_cr"]) for r in rows if r["free_cash_flow_cr"] is not None]
    cum_pat = sum(values)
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
        "profit_series": values,
        "cfo_to_pat_ratio": cfo_to_pat_ratio,
        "cum_fcf_cr": round(cum_fcf, 2) if cum_fcf is not None else None,
        "cum_pat_cr": round(cum_pat, 2),
    }


@retry(times=3, base_delay_seconds=2.0)
def compute_earnings_quality_for(engine, symbol: str) -> dict | None:
    """Fetches up to 8 quarters of net_profit_cr and free_cash_flow_cr and returns
    the quality dict expected by scoring_engine._score_earnings_quality."""
    query = text(
        """
        select net_profit_cr, free_cash_flow_cr
        from financial_statements
        where symbol = :symbol and period_type = 'quarterly'
          and net_profit_cr is not null
        order by period_end desc
        limit 8
        """
    )
    with engine.connect() as conn:
        rows = conn.execute(query, {"symbol": symbol}).mappings().all()
    return _build_earnings_quality_dict([dict(r) for r in rows])


@retry(times=3, base_delay_seconds=2.0)
def _fetch_all_latest_fundamentals(engine) -> dict[str, dict]:
    query = text(
        """
        select symbol, roe_pct, roce_pct, pe, pb, peg, revenue_growth_pct,
               profit_growth_pct, dividend_yield_pct, debt_to_equity,
               current_ratio
        from (
            select symbol, roe_pct, roce_pct, pe, pb, peg, revenue_growth_pct,
                   profit_growth_pct, dividend_yield_pct, debt_to_equity,
                   current_ratio,
                   row_number() over (partition by symbol order by updated_at desc) as rn
            from financials_quarterly
        ) sub
        where rn = 1
        """
    )
    with engine.connect() as conn:
        rows = conn.execute(query).mappings().all()
    return {r["symbol"]: dict(r) for r in rows}


@retry(times=3, base_delay_seconds=2.0)
def _fetch_all_technicals(engine) -> dict[str, dict]:
    query = text(
        """
        select symbol, close, rsi_14, above_50dma, above_200dma, golden_cross,
               death_cross, change_pct, high_52w, low_52w,
               avg_volume_20, as_of_date
        from technical_snapshot
        """
    )
    with engine.connect() as conn:
        rows = conn.execute(query).mappings().all()
    return {r["symbol"]: dict(r) for r in rows}


@retry(times=3, base_delay_seconds=2.0)
def _fetch_all_latest_volume(engine) -> dict[str, int]:
    cutoff = (datetime.date.today() - datetime.timedelta(days=30)).isoformat()
    query = text(
        """
        select symbol, volume
        from (
            select symbol, volume,
                   row_number() over (partition by symbol order by date desc) as rn
            from prices_daily
            where date >= :cutoff
        ) sub
        where rn = 1
        """
    )
    with engine.connect() as conn:
        rows = conn.execute(query, {"cutoff": cutoff}).mappings().all()
    return {r["symbol"]: int(r["volume"]) for r in rows if r["volume"] is not None}


@retry(times=3, base_delay_seconds=2.0)
def _fetch_all_shareholding(engine) -> tuple[dict[str, dict], dict[str, dict]]:
    query = text(
        """
        select symbol, promoter_pct, fii_pct, dii_pct, pledge_pct, rn
        from (
            select symbol, promoter_pct, fii_pct, dii_pct, pledge_pct,
                   row_number() over (
                       partition by symbol
                       order by period_end desc nulls last, quarter desc
                   ) as rn
            from shareholding_pattern
        ) sub
        where rn <= 2
        order by symbol asc, rn asc
        """
    )
    with engine.connect() as conn:
        rows = conn.execute(query).mappings().all()
    by_sym: dict[str, list] = defaultdict(list)
    for r in rows:
        by_sym[r["symbol"]].append(dict(r))

    snapshots: dict[str, dict] = {}
    trends: dict[str, dict] = {}
    for sym, sym_rows in by_sym.items():
        latest = sym_rows[0]
        snapshots[sym] = {
            "promoter_pct": float(latest["promoter_pct"]) if latest.get("promoter_pct") is not None else None,
            "fii_pct": float(latest["fii_pct"]) if latest.get("fii_pct") is not None else None,
            "dii_pct": float(latest["dii_pct"]) if latest.get("dii_pct") is not None else None,
            "pledge_pct": float(latest["pledge_pct"]) if latest.get("pledge_pct") is not None else None,
        }
        if len(sym_rows) >= 2:
            prev = sym_rows[1]
            fii_t = (
                round(float(latest["fii_pct"]) - float(prev["fii_pct"]), 4)
                if latest["fii_pct"] is not None and prev["fii_pct"] is not None else None
            )
            dii_t = (
                round(float(latest["dii_pct"]) - float(prev["dii_pct"]), 4)
                if latest["dii_pct"] is not None and prev["dii_pct"] is not None else None
            )
            trends[sym] = {"fiiTrendPct": fii_t, "diiTrendPct": dii_t}
    return snapshots, trends


@retry(times=3, base_delay_seconds=2.0)
def _fetch_all_earnings_quality(engine) -> dict[str, dict]:
    query = text(
        """
        select symbol, net_profit_cr, free_cash_flow_cr
        from (
            select symbol, net_profit_cr, free_cash_flow_cr,
                   row_number() over (partition by symbol order by period_end desc) as rn
            from financial_statements
            where period_type = 'quarterly' and net_profit_cr is not null
        ) sub
        where rn <= 8
        order by symbol asc, rn asc
        """
    )
    with engine.connect() as conn:
        rows = conn.execute(query).mappings().all()
    by_sym: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_sym[r["symbol"]].append(dict(r))
    out: dict[str, dict] = {}
    for sym, sym_rows in by_sym.items():
        eq = _build_earnings_quality_dict(sym_rows)
        if eq is not None:
            out[sym] = eq
    return out


def build_metrics(f: dict | None, t: dict | None, promoter_pct: float | None,
                   latest_volume: int | None, sector_avg_pe: float | None,
                   fii_dii_trend: dict | None = None,
                   earnings_quality: dict | None = None,
                   sector_percentiles: dict | None = None,
                   sector: str | None = None,
                   pledge_pct: float | None = None,
                   fii_pct: float | None = None,
                   dii_pct: float | None = None) -> dict:
    """Shapes raw DB rows into analysis.scoring_engine's flat input
    contract. Field names here intentionally mirror
    services/company_service.py's `_company_fields` output so the two
    callers stay trivially comparable."""
    f = f or {}
    t = t or {}

    avg_volume_20 = t.get("avg_volume_20")
    volume_breakout = bool(
        latest_volume is not None and avg_volume_20 and latest_volume > 1.5 * avg_volume_20
    )

    return {
        "sector": sector,
        "roe": float(f["roe_pct"]) if f.get("roe_pct") is not None else None,
        "roce": float(f["roce_pct"]) if f.get("roce_pct") is not None else None,
        "salesGrowthPct": float(f["revenue_growth_pct"]) if f.get("revenue_growth_pct") is not None else None,
        "profitGrowthPct": float(f["profit_growth_pct"]) if f.get("profit_growth_pct") is not None else None,
        "debtToEquity": float(f["debt_to_equity"]) if f.get("debt_to_equity") is not None else None,
        "currentRatio": float(f["current_ratio"]) if f.get("current_ratio") is not None else None,
        "pe": float(f["pe"]) if f.get("pe") is not None else None,
        "pb": float(f["pb"]) if f.get("pb") is not None else None,
        "peg": float(f["peg"]) if f.get("peg") is not None else None,
        "sectorAvgPe": sector_avg_pe,
        "divYield": float(f["dividend_yield_pct"]) if f.get("dividend_yield_pct") is not None else None,
        "promoterHoldingPct": promoter_pct,
        "pledgePct": pledge_pct,
        "fiiPct": fii_pct,
        "diiPct": dii_pct,
        # Sprint 3 (v2) additions:
        "earningsQuality": earnings_quality,
        "fiiTrendPct": (fii_dii_trend or {}).get("fiiTrendPct"),
        "diiTrendPct": (fii_dii_trend or {}).get("diiTrendPct"),
        "sectorRoePercentile": (sector_percentiles or {}).get("sectorRoePercentile"),
        "sectorRocePercentile": (sector_percentiles or {}).get("sectorRocePercentile"),
        "sectorDePercentile": (sector_percentiles or {}).get("sectorDePercentile"),
        # Technical inputs (unchanged):
        "rsi": float(t["rsi_14"]) if t.get("rsi_14") is not None else None,
        "aboveEma50": t.get("above_50dma"),
        "aboveEma200": t.get("above_200dma"),
        "goldenCross": t.get("golden_cross"),
        "deathCross": t.get("death_cross"),
        "volumeBreakout": volume_breakout,
        "price": float(t["close"]) if t.get("close") is not None else None,
        "high52w": float(t["high_52w"]) if t.get("high_52w") is not None else None,
        "low52w": float(t["low_52w"]) if t.get("low_52w") is not None else None,
    }


def build_rationale(symbol: str, f: dict | None, t: dict | None) -> str:
    """A short, honest, template-generated explanation from real numbers —
    not free-form AI narrative. Upgrade this once the underlying data is
    reliable enough to trust an LLM-generated summary against it."""
    parts = []
    if f:
        if f.get("profit_growth_pct") is not None:
            parts.append(f"profit growth {f['profit_growth_pct']:.1f}%")
    if t:
        if t.get("above_200dma"):
            parts.append("trading above its 200-day average")
        if t.get("golden_cross"):
            parts.append("recent golden cross")
    if not parts:
        return f"{symbol}: not enough data yet to generate a rationale."
    return f"{symbol}: " + "; ".join(parts) + "."


_SCORE_COLUMNS = (
    "symbol", "as_of_date", "fundamental_score", "technical_score",
    "overall_score", "verdict", "rationale",
)
_SCORE_UPDATE_COLS = _SCORE_COLUMNS[1:]


def upsert_scores_batch(engine, score_rows: list[dict]):
    multi_row_upsert(
        engine,
        table="scores",
        columns=_SCORE_COLUMNS,
        rows=score_rows,
        conflict_cols=("symbol",),
        update_cols=_SCORE_UPDATE_COLS,
        extra_update_sets=("updated_at = CURRENT_TIMESTAMP",),
        chunk_size=100,
    )


@retry(times=3, base_delay_seconds=2.0)
def upsert_score(engine, symbol: str, fscore, tscore, overall, rationale, as_of_date):
    if fscore is None and tscore is None:
        return
    upsert_scores_batch(
        engine,
        [
            {
                "symbol": symbol,
                "as_of_date": as_of_date,
                "fundamental_score": fscore,
                "technical_score": tscore,
                "overall_score": round(overall, 1) if overall is not None else None,
                "verdict": verdict_for(overall) if overall is not None else None,
                "rationale": rationale,
            }
        ],
    )


def main():
    engine = get_engine()
    sector_avg_pe_by_sector = fetch_sector_avg_pe(engine)
    sector_by_symbol = {c["symbol"]: c.get("sector") for c in UNIVERSE}
    # Sprint 3: pre-compute universe-wide inputs in ~6 queries instead of N*7 per-symbol queries
    sector_pct_by_symbol = compute_sector_percentiles(engine)
    fundamentals_by_sym = _fetch_all_latest_fundamentals(engine)
    technicals_by_sym = _fetch_all_technicals(engine)
    volume_by_sym = _fetch_all_latest_volume(engine)
    sh_snap_by_sym, fii_dii_by_sym = _fetch_all_shareholding(engine)
    eq_by_sym = _fetch_all_earnings_quality(engine)

    summary = RunSummary()
    score_rows: list[dict] = []
    for company in UNIVERSE:
        symbol = company["symbol"]
        try:
            f = fundamentals_by_sym.get(symbol)
            t = technicals_by_sym.get(symbol)
            sh = sh_snap_by_sym.get(symbol, {})
            promoter_pct = sh.get("promoter_pct")
            pledge_pct = sh.get("pledge_pct")
            fii_pct = sh.get("fii_pct")
            dii_pct = sh.get("dii_pct")
            latest_volume = volume_by_sym.get(symbol)
            sec_name = sector_by_symbol.get(symbol)
            sector_avg_pe = sector_avg_pe_by_sector.get(sec_name)
            # Sprint 3: per-symbol new inputs
            fii_dii = fii_dii_by_sym.get(symbol)
            eq = eq_by_sym.get(symbol)
            sector_pct = sector_pct_by_symbol.get(symbol)

            metrics = build_metrics(
                f, t, promoter_pct, latest_volume, sector_avg_pe,
                fii_dii_trend=fii_dii,
                earnings_quality=eq,
                sector_percentiles=sector_pct,
                sector=sec_name,
                pledge_pct=pledge_pct,
                fii_pct=fii_pct,
                dii_pct=dii_pct,
            )
            result = compute_scores(metrics)
            rationale = build_rationale(symbol, f, t)

            # Freshness safety net (see HANDOFF.md's production-safety review):
            # a score's as_of_date must reflect how current the data behind it
            # actually is, not the date it happened to be recomputed. Anchored
            # to technical_snapshot.as_of_date -- already the honest "latest
            # trading date this symbol's prices actually reflect" (set by
            # compute_technicals.py from the newest row in prices_daily, not
            # from today's date) -- since price/technical staleness is the
            # fastest-moving and most consequential freshness signal here. A
            # company whose price fetch has been silently failing for weeks
            # now surfaces that honestly instead of getting a fresh-looking
            # as_of_date every run regardless of its underlying data's age.
            # Falls back to today only when there's no technical snapshot at
            # all yet (a brand-new company still building up price history) --
            # no worse than the previous behavior for that narrow case.
            as_of_date = (t or {}).get("as_of_date") or datetime.date.today()

            fscore = result["fundamentalScore"]
            tscore = result["technicalScore"]
            overall = result["overallScore"]
            if fscore is not None or tscore is not None:
                score_rows.append(
                    {
                        "symbol": symbol,
                        "as_of_date": as_of_date,
                        "fundamental_score": fscore,
                        "technical_score": tscore,
                        "overall_score": round(overall, 1) if overall is not None else None,
                        "verdict": verdict_for(overall) if overall is not None else None,
                        "rationale": rationale,
                    }
                )
            summary.n_ok += 1
            print(f"{symbol}: fundamental={fscore} technical={tscore} overall={overall} (as_of={as_of_date}) -> {rationale}")
        except Exception as exc:
            summary.n_failed += 1
            summary.failed_keys.append(symbol)
            print(f"{symbol}: FAILED score computation: {exc}")

    if score_rows:
        upsert_scores_batch(engine, score_rows)
        print(f"Batch-upserted {len(score_rows)} scores to DB.")

    assert_healthy(summary, "compute_scores")



if __name__ == "__main__":
    main()
