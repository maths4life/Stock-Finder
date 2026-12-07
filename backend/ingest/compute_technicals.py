"""Computes technical indicators from stored price history and writes a
one-row-per-symbol snapshot to technical_snapshot.

Deliberately reads from the DB, not from yfinance — this keeps the
"fetch" and "compute" steps independent, so indicator logic can change
without needing to re-fetch anything.

Usage:
    python -m ingest.compute_technicals
"""
from collections import defaultdict

import pandas as pd
from sqlalchemy import bindparam, text

from ingest.db import get_engine, multi_row_upsert
from ingest.resilience import RunSummary, assert_healthy, retry
from ingest.indicators import (
    compute_moving_averages,
    compute_rsi,
    compute_vwap,
    detect_death_cross,
    detect_golden_cross,
)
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


_PRICE_RENAME = {"open": "Open", "high": "High", "low": "Low", "close": "Close", "volume": "Volume"}


@retry(times=3, base_delay_seconds=2.0)
def load_prices(engine, symbol: str) -> pd.DataFrame:
    query = text(
        """
        select date, open, high, low, close, volume
        from prices_daily
        where symbol = :symbol
        order by date asc
        """
    )
    with engine.connect() as conn:
        df = pd.read_sql(query, conn, params={"symbol": symbol})
    df.rename(columns=_PRICE_RENAME, inplace=True)
    return df


@retry(times=3, base_delay_seconds=2.0)
def load_prices_batch(engine, symbols: list[str]) -> dict[str, pd.DataFrame]:
    if not symbols:
        return {}
    query = text(
        """
        select symbol, date, open, high, low, close, volume
        from prices_daily
        where symbol in :symbols
        order by symbol asc, date asc
        """
    ).bindparams(bindparam("symbols", expanding=True))
    with engine.connect() as conn:
        rows = conn.execute(query, {"symbols": symbols}).mappings().all()

    grouped: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        grouped[row["symbol"]].append({
            "date": row["date"],
            "Open": row["open"],
            "High": row["high"],
            "Low": row["low"],
            "Close": row["close"],
            "Volume": row["volume"],
        })
    return {sym: pd.DataFrame(recs) for sym, recs in grouped.items()}


def compute_snapshot(df: pd.DataFrame) -> dict | None:
    if df.empty or len(df) < 20:
        return None

    df = compute_moving_averages(df)
    df["RSI"] = compute_rsi(df["Close"])
    df = compute_vwap(df)

    latest = df.iloc[-1]
    prev = df.iloc[-2] if len(df) > 1 else latest
    yearly = df.tail(252)

    change_pct = ((latest["Close"] - prev["Close"]) / prev["Close"] * 100) if prev["Close"] else None

    return {
        "as_of_date": latest["date"],
        "close": float(latest["Close"]),
        "change_pct": float(change_pct) if change_pct is not None else None,
        "rsi_14": float(latest["RSI"]) if pd.notna(latest["RSI"]) else None,
        "ma20": float(latest["MA20"]) if pd.notna(latest["MA20"]) else None,
        "ma50": float(latest["MA50"]) if pd.notna(latest["MA50"]) else None,
        "ma200": float(latest["MA200"]) if pd.notna(latest["MA200"]) else None,
        "vwap": float(latest["VWAP"]) if pd.notna(latest["VWAP"]) else None,
        "high_52w": float(yearly["High"].max()),
        "low_52w": float(yearly["Low"].min()),
        "avg_volume_20": int(yearly["Volume"].tail(20).mean()),
        "above_50dma": bool(latest["Close"] > latest["MA50"]) if pd.notna(latest["MA50"]) else None,
        "above_200dma": bool(latest["Close"] > latest["MA200"]) if pd.notna(latest["MA200"]) else None,
        "golden_cross": detect_golden_cross(df),
        "death_cross": detect_death_cross(df),
    }


_SNAPSHOT_COLUMNS = (
    "symbol", "as_of_date", "close", "change_pct", "rsi_14",
    "ma20", "ma50", "ma200", "vwap", "high_52w", "low_52w",
    "avg_volume_20", "above_50dma", "above_200dma", "golden_cross", "death_cross",
)
_SNAPSHOT_UPDATE_COLS = _SNAPSHOT_COLUMNS[1:]


def upsert_snapshots_batch(engine, snaps: list[dict]):
    multi_row_upsert(
        engine,
        table="technical_snapshot",
        columns=_SNAPSHOT_COLUMNS,
        rows=snaps,
        conflict_cols=("symbol",),
        update_cols=_SNAPSHOT_UPDATE_COLS,
        extra_update_sets=("updated_at = CURRENT_TIMESTAMP",),
        chunk_size=50,
    )


@retry(times=3, base_delay_seconds=2.0)
def upsert_snapshot(engine, symbol: str, snap: dict):
    upsert_snapshots_batch(engine, [{**snap, "symbol": symbol}])


def main():
    engine = get_engine()
    summary = RunSummary()
    batch_size = 20
    for start in range(0, len(UNIVERSE), batch_size):
        chunk = UNIVERSE[start : start + batch_size]
        symbols = [c["symbol"] for c in chunk]
        try:
            prices_by_sym = load_prices_batch(engine, symbols)
        except Exception as exc:
            print(f"Batch load failed ({symbols[0]}..{symbols[-1]}): {exc}", flush=True)
            summary.n_failed += len(symbols)
            summary.failed_keys.extend(symbols)
            continue

        snap_rows: list[dict] = []
        for symbol in symbols:
            try:
                df = prices_by_sym.get(symbol, pd.DataFrame())
                snap = compute_snapshot(df)
                if snap is None:
                    print(f"{symbol}: not enough price history yet, skipping.", flush=True)
                    summary.n_ok += 1
                    continue
                snap_rows.append({**snap, "symbol": symbol})
            except Exception as exc:
                summary.n_failed += 1
                summary.failed_keys.append(symbol)
                print(f"{symbol}: FAILED compute_snapshot: {exc}", flush=True)

        if snap_rows:
            try:
                upsert_snapshots_batch(engine, snap_rows)
                summary.n_ok += len(snap_rows)
                print(f"[{symbols[0]}..{symbols[-1]}] updated {len(snap_rows)} technical snapshots.", flush=True)
            except Exception as exc:
                summary.n_failed += len(snap_rows)
                summary.failed_keys.extend(r["symbol"] for r in snap_rows)
                print(f"[{symbols[0]}..{symbols[-1]}] FAILED batch upsert: {exc}", flush=True)

    assert_healthy(summary, "compute_technicals")


if __name__ == "__main__":
    main()
