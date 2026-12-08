"""Daily price ingestion.

Pulls OHLCV history for the tracked universe via yfinance and upserts it
into prices_daily. Meant to run once a day (see .github/workflows/ingest.yml).

Usage:
    python -m ingest.fetch_prices
    python -m ingest.fetch_prices --full-refetch   # force full HISTORY_PERIOD
                                                    # for every symbol, ignoring
                                                    # what's already stored

Milestone 5: this used to always request HISTORY_PERIOD ("2y") for every
symbol on every run — fine at 8 companies, wasteful at ~100 (and beyond).
It's now incremental by default: for a symbol that already has rows in
prices_daily, only the days after the latest stored date are requested.
A brand-new symbol (or one explicitly forced via --full-refetch) still
gets the full backfill, since there's nothing to be incremental from yet.

Module 8: at ~500 companies a fully-sequential loop (this script's
original design) takes noticeably longer end-to-end, and a transient
failure becomes more likely to hit *some* symbol on *every* run. Two
changes for that:
  - `fetch_one` is retried with exponential backoff (see
    ingest/resilience.py) before being counted as a real per-symbol
    failure.
  - The main loop now fans out through `ConcurrentRunner`
    (--workers, default 4) instead of a strict one-at-a-time loop.
    The rate limiter inside ConcurrentRunner still enforces the same
    ~1.5s minimum gap between *requests* regardless of worker count —
    concurrency here is about not blocking on one slow/retrying
    request while others could proceed, not about hammering Yahoo
    faster.
"""
import argparse
from collections import defaultdict
from datetime import date, datetime, timedelta

import pandas as pd
import yfinance as yf
from sqlalchemy import bindparam, text

from ingest.db import get_engine, multi_row_upsert
from ingest.resilience import RunSummary, assert_healthy, retry
from ingest.universe import UNIVERSE

HISTORY_PERIOD = "max"   # Full historical price history from inception/1996 to date


def ensure_company_rows(engine):
    """Make sure every symbol in the loaded universe exists in the
    companies table. Upsert, not insert-only — a symbol that changes
    name/sector/ticker in the CSV (e.g. the TATAMOTORS -> TMPV rename
    after Tata Motors' Oct 2025 demerger) gets its row updated in place,
    same as before this milestone."""
    rows = [
        (
            c["symbol"],
            c["yahoo_ticker"],
            c["exchange"],
            c["name"],
            c.get("sector") or None,
            c.get("industry") or None,
            c.get("index_membership") or None,
            c.get("is_active", True),
        )
        for c in UNIVERSE
    ]
    if engine.dialect.name == "postgresql":
        raw_conn = engine.raw_connection()
        try:
            from psycopg2.extras import execute_values
            with raw_conn.cursor() as cur:
                execute_values(
                    cur,
                    """
                    insert into companies (symbol, yahoo_ticker, exchange, name, sector, industry, index_membership, is_active)
                    values %s
                    on conflict (symbol) do update set
                        yahoo_ticker = excluded.yahoo_ticker,
                        exchange = excluded.exchange,
                        name = excluded.name,
                        sector = excluded.sector,
                        industry = excluded.industry,
                        index_membership = excluded.index_membership,
                        is_active = excluded.is_active
                    """,
                    rows,
                    page_size=1000,
                )
            raw_conn.commit()
            return
        finally:
            raw_conn.close()

    cols = ("symbol", "yahoo_ticker", "exchange", "name", "sector", "industry", "index_membership", "is_active")
    multi_row_upsert(
        engine,
        table="companies",
        columns=cols,
        rows=UNIVERSE,
        conflict_cols=("symbol",),
        update_cols=("yahoo_ticker", "exchange", "name", "sector", "industry", "index_membership", "is_active"),
        chunk_size=100,
    )


def _parse_date(val) -> date | None:
    """Normalize DB date values (str in SQLite/Turso, date/datetime in Postgres)."""
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    return date.fromisoformat(str(val)[:10])


def get_price_date_ranges(engine, symbols: list) -> dict:
    """One batched query returning {symbol: (earliest_date, latest_date)}
    for every symbol that has at least one row already. Symbols with no
    rows yet are simply absent from the returned dict — treat that as
    'needs a full backfill'."""
    if not symbols:
        return {}
    query = text(
        """
        select symbol, min(date) as earliest_date, max(date) as latest_date
        from prices_daily
        where symbol in :symbols
        group by symbol
        """
    ).bindparams(bindparam("symbols", expanding=True))
    with engine.connect() as conn:
        rows = conn.execute(query, {"symbols": symbols}).mappings().all()
    return {
        row["symbol"]: (_parse_date(row["earliest_date"]), _parse_date(row["latest_date"]))
        for row in rows
    }


def _clean_downloaded_df(df: pd.DataFrame | None) -> pd.DataFrame | None:
    if df is None or df.empty:
        return None
    clean = df.dropna(how="all").copy()
    if clean.empty:
        return None
    if isinstance(clean.columns, pd.MultiIndex):
        clean.columns = [c[0] if isinstance(c, tuple) else c for c in clean.columns]
    clean = clean.reset_index()
    clean.rename(columns={"Date": "date", "Datetime": "date"}, inplace=True)
    if "date" not in clean.columns:
        return None
    clean["date"] = pd.to_datetime(clean["date"]).dt.date
    required = [c for c in ("Open", "High", "Low", "Close", "Volume") if c in clean.columns]
    if len(required) < 5:
        return None
    clean = clean.dropna(subset=["Open", "High", "Low", "Close", "Volume"])
    return clean if not clean.empty else None


@retry(times=3, base_delay_seconds=2.0)
def fetch_one(yahoo_ticker: str, start: date | None = None) -> pd.DataFrame | None:
    """Fetch OHLCV for one ticker via Ticker.history() (avoids yf.download's
    global shared._DFS state). If `start` is given, requests only data from that
    date forward (incremental refresh); otherwise pulls HISTORY_PERIOD backfill."""
    ticker = yf.Ticker(yahoo_ticker)
    if start is not None:
        df = ticker.history(
            start=start.isoformat(),
            interval="1d",
            auto_adjust=False,
            timeout=20,
        )
    else:
        df = ticker.history(
            period=HISTORY_PERIOD,
            interval="1d",
            auto_adjust=False,
            timeout=25,
        )
    return _clean_downloaded_df(df)


@retry(times=2, base_delay_seconds=2.0)
def _download_batch(yahoo_tickers: list[str], start: date | None = None) -> dict[str, pd.DataFrame | None]:
    """Batch-download OHLCV for up to ~35 tickers in a single yfinance call."""
    if not yahoo_tickers:
        return {}
    if len(yahoo_tickers) == 1:
        t = yahoo_tickers[0]
        return {t: fetch_one(t, start=start)}

    if start is not None:
        data = yf.download(
            yahoo_tickers,
            start=start.isoformat(),
            interval="1d",
            auto_adjust=False,
            group_by="ticker",
            threads=True,
            progress=False,
            timeout=20,
        )
    else:
        data = yf.download(
            yahoo_tickers,
            period=HISTORY_PERIOD,
            interval="1d",
            auto_adjust=False,
            group_by="ticker",
            threads=True,
            progress=False,
            timeout=25,
        )

    out: dict[str, pd.DataFrame | None] = {}
    if data is None or data.empty:
        return {t: None for t in yahoo_tickers}

    if isinstance(data.columns, pd.MultiIndex):
        top_level = set(data.columns.get_level_values(0))
        for t in yahoo_tickers:
            out[t] = _clean_downloaded_df(data[t]) if t in top_level else None
    else:
        raise ValueError(f"Expected MultiIndex columns for batch {yahoo_tickers[:3]}, got {list(data.columns)}")
    return out


_PRICE_COLUMNS = ("symbol", "date", "open", "high", "low", "close", "volume")
_PRICE_UPDATE_COLS = ("open", "high", "low", "close", "volume")


def _df_to_price_dicts(symbol: str, df: pd.DataFrame | None) -> list[dict]:
    if df is None or df.empty:
        return []
    return [
        {
            "symbol": symbol,
            "date": row.date,
            "open": float(row.Open),
            "high": float(row.High),
            "low": float(row.Low),
            "close": float(row.Close),
            "volume": int(row.Volume) if pd.notna(row.Volume) else 0,
        }
        for row in df.itertuples(index=False)
    ]


def upsert_price_dicts(engine, param_dicts: list[dict]):
    if not param_dicts:
        return
    if engine.dialect.name == "postgresql":
        rows = [
            (r["symbol"], r["date"], r["open"], r["high"], r["low"], r["close"], r["volume"])
            for r in param_dicts
        ]
        raw_conn = engine.raw_connection()
        try:
            from psycopg2.extras import execute_values
            with raw_conn.cursor() as cur:
                execute_values(
                    cur,
                    """
                    insert into prices_daily (symbol, date, open, high, low, close, volume)
                    values %s
                    on conflict (symbol, date) do update set
                        open = excluded.open,
                        high = excluded.high,
                        low = excluded.low,
                        close = excluded.close,
                        volume = excluded.volume
                    """,
                    rows,
                    page_size=3000,
                )
            raw_conn.commit()
            return
        finally:
            raw_conn.close()

    multi_row_upsert(
        engine,
        table="prices_daily",
        columns=_PRICE_COLUMNS,
        rows=param_dicts,
        conflict_cols=("symbol", "date"),
        update_cols=_PRICE_UPDATE_COLS,
        chunk_size=125,
    )


@retry(times=3, base_delay_seconds=2.0)
def _prune_rows_before(engine, symbol: str, min_date: date):
    """Remove any phantom rows predating a symbol's true listing date on --full-refetch."""
    with engine.begin() as conn:
        conn.execute(
            text("delete from prices_daily where symbol = :sym and date < :min_date"),
            {"sym": symbol, "min_date": min_date},
        )


def upsert_prices(engine, symbol: str, df: pd.DataFrame):
    upsert_price_dicts(engine, _df_to_price_dicts(symbol, df))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--full-refetch",
        action="store_true",
        help="Ignore existing prices_daily rows and re-pull the full "
             f"{HISTORY_PERIOD} history for every symbol (use after a "
             "reset, or if you suspect the stored history is bad).",
    )
    parser.add_argument("--workers", type=int, default=4, help="Concurrent fetch workers (default 4)")
    parser.add_argument(
        "--start-from",
        type=str,
        default=None,
        help="Optional 1-based universe index (e.g. 450) or symbol (e.g. VIJAYA) to resume from",
    )
    parser.add_argument("--limit", type=int, default=None, help="Only process the first N universe companies (smoke test)")
    args = parser.parse_args()

    engine = get_engine()
    ensure_company_rows(engine)

    start_idx = 0
    if args.start_from:
        raw_start = args.start_from.strip()
        if raw_start.isdigit():
            start_idx = max(0, int(raw_start) - 1)
        else:
            target_sym = raw_start.upper()
            match_idx = next((i for i, c in enumerate(UNIVERSE) if c["symbol"].upper() == target_sym), None)
            if match_idx is None:
                raise ValueError(f"--start-from symbol '{raw_start}' not found in universe")
            start_idx = match_idx

    universe = UNIVERSE[start_idx:]
    if args.limit:
        universe = universe[: args.limit]
    if start_idx > 0:
        first_sym = universe[0]["symbol"] if universe else "END"
        print(f"Resuming from universe #{start_idx + 1} ({first_sym}), {len(universe)} company(ies) remaining.", flush=True)
    symbols = [c["symbol"] for c in universe]
    existing_ranges = get_price_date_ranges(engine, symbols)
    date_ranges = {} if args.full_refetch else existing_ranges

    counts = {"full_backfill": 0, "incremental": 0, "already_current": 0, "no_data": 0}

    def plan_for(company: dict):
        symbol = company["symbol"]
        earliest, latest = date_ranges.get(symbol, (None, None))
        if earliest is None:
            return None, "full backfill (new symbol)"

        # If earliest date is within the past 4 years, it only has the legacy 2-year window.
        # Pull the full max history to backfill all available past years.
        if earliest > date.today() - timedelta(days=365 * 4):
            return None, "full backfill (expand legacy 2y history)"

        next_day = latest + timedelta(days=1)
        if next_day > date.today():
            return "skip", f"already up to date as of {latest}"
        return next_day, f"incremental from {next_day}"

    # Companies already fully up to date never need a network call —
    # filter them out before handing anything to the concurrent runner.
    to_fetch = []
    for company in universe:
        start, mode = plan_for(company)
        if start == "skip":
            counts["already_current"] += 1
            continue
        to_fetch.append((company, start, mode))

    # Group incremental symbols whose start dates are within 14 days so
    # they share large ~35-ticker batches instead of hundreds of single requests.
    full_items = []
    inc_items = []
    for item in to_fetch:
        if item[1] is None:
            full_items.append(item)
        else:
            inc_items.append(item)
    inc_items.sort(key=lambda it: it[1])

    batches: list[tuple[date | None, list]] = []
    # Full backfills: 25 tickers per batch
    for i in range(0, len(full_items), 25):
        batches.append((None, full_items[i : i + 25]))

    # Incremental buckets: group up to 35 tickers whose start dates are within 14 days
    cur_bucket: list = []
    bucket_start: date | None = None
    for item in inc_items:
        _, s, _ = item
        if not cur_bucket or len(cur_bucket) >= 35 or (s - bucket_start).days > 14:
            if cur_bucket:
                batches.append((bucket_start, cur_bucket))
            cur_bucket = [item]
            bucket_start = s
        else:
            cur_bucket.append(item)
    if cur_bucket:
        batches.append((bucket_start, cur_bucket))

    summary = RunSummary()
    write_buffer: list[dict] = []

    def flush_buffer():
        nonlocal write_buffer
        if not write_buffer:
            return
        try:
            upsert_price_dicts(engine, write_buffer)
        except Exception as exc:
            print(f"[BATCH] DB WRITE FAILED ({len(write_buffer)} rows): {exc}", flush=True)
            # Fall back per symbol so one bad symbol never drops the whole batch
            by_sym: dict[str, list[dict]] = defaultdict(list)
            for row in write_buffer:
                by_sym[row["symbol"]].append(row)
            for sym, sym_rows in by_sym.items():
                try:
                    upsert_price_dicts(engine, sym_rows)
                except Exception as sym_exc:
                    print(f"[{sym}] DB WRITE FAILED: {sym_exc}", flush=True)
                    summary.n_ok = max(0, summary.n_ok - 1)
                    summary.n_failed += 1
                    summary.failed_keys.append(sym)
        write_buffer = []

    for b_idx, (batch_start, items) in enumerate(batches, 1):
        tickers = [c["yahoo_ticker"] for c, _, _ in items]
        mode_label = f"start={batch_start}" if batch_start is not None else "period=max"
        print(
            f"[batch {b_idx}/{len(batches)}] fetching {len(items)} tickers ({items[0][0]['symbol']}..{items[-1][0]['symbol']}, {mode_label})...",
            flush=True,
        )

        batch_results: dict[str, pd.DataFrame | None] = {}
        batch_failed: set[str] = set()
        batch_error: Exception | None = None
        try:
            batch_results = _download_batch(tickers, start=batch_start)
        except Exception as exc:
            batch_error = exc

        if batch_error is not None:
            # Batch call failed: fall back individually for this small batch
            for company, start, mode in items:
                sym = company["symbol"]
                try:
                    df = fetch_one(company["yahoo_ticker"], start=start)
                    batch_results[company["yahoo_ticker"]] = df
                except Exception as item_exc:
                    print(f"[{sym}] FAILED ({mode}): {item_exc}", flush=True)
                    summary.n_failed += 1
                    summary.failed_keys.append(sym)
                    batch_failed.add(sym)

        for company, start, mode in items:
            sym = company["symbol"]
            if sym in batch_failed:
                continue
            df = batch_results.get(company["yahoo_ticker"])
            if df is None or df.empty:
                print(f"[{sym}] no new data ({mode})", flush=True)
                counts["no_data"] += 1
                summary.n_ok += 1
                continue

            # Filter out dates already present in DB so legacy-2y checks on
            # recent IPOs (HYUNDAI, JIOFIN, ICICIAMC...) never re-write history.
            earliest, latest = date_ranges.get(sym, (None, None))
            if earliest is not None and latest is not None and not args.full_refetch:
                df = df[(df["date"] < earliest) | (df["date"] > latest)]
                if df.empty:
                    print(f"[{sym}] no new data ({mode})", flush=True)
                    counts["no_data"] += 1
                    summary.n_ok += 1
                    continue

            new_dicts = _df_to_price_dicts(sym, df)
            if args.full_refetch and new_dicts:
                min_fetched_date = min(d["date"] for d in new_dicts)
                existing_earliest, _ = existing_ranges.get(sym, (None, None))
                if existing_earliest is not None and existing_earliest < min_fetched_date:
                    _prune_rows_before(engine, sym, min_fetched_date)
            write_buffer.extend(new_dicts)
            summary.n_ok += 1
            counts["full_backfill" if start is None else "incremental"] += 1
            print(f"[{sym}] queued {len(new_dicts)} row(s) ({mode})", flush=True)

            if len(write_buffer) >= 500:
                flush_buffer()

    flush_buffer()

    print()
    print("fetch_prices summary")
    print(f"  Universe size:        {len(universe)}")
    print(f"  Full backfills:       {counts['full_backfill']}")
    print(f"  Incremental updates:  {counts['incremental']}")
    print(f"  Already current:      {counts['already_current']}")
    print(f"  No data returned:     {counts['no_data']}")
    print(f"  Failed:               {summary.n_failed}")
    if summary.failed_keys:
        print(f"    {', '.join(summary.failed_keys)}")

    # Weekly-refresh safety net: a handful of per-symbol failures is
    # normal (see resilience.py), but if most/all of the *attempted*
    # symbols failed, this run isn't trustworthy -- fail loudly rather
    # than let compute_technicals/compute_scores run on stale data while
    # the workflow still reports success. See HANDOFF.md's "failure
    # handling" section.
    assert_healthy(summary, "fetch_prices")


if __name__ == "__main__":
    main()
