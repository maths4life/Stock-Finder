"""Shared DB connection & portable multi-row upsert helpers for ingestion.
Reads TURSO_DATABASE_URL / DATABASE_URL from the environment.
"""
from typing import Iterable, Sequence

from sqlalchemy import text

from db.db import create_app_engine
from ingest.resilience import retry

_engine = None


def get_engine():
    global _engine
    if _engine is None:
        _engine = create_app_engine()
    return _engine


@retry(times=4, base_delay_seconds=2.0)
def _exec_upsert_tx(engine, statements: list[tuple[str, dict]]) -> None:
    with engine.begin() as conn:
        for sql_str, params in statements:
            conn.execute(text(sql_str), params)


def multi_row_upsert(
    engine,
    table: str,
    columns: Sequence[str],
    rows: Iterable[dict],
    conflict_cols: Sequence[str],
    update_cols: Sequence[str],
    extra_update_sets: Sequence[str] = (),
    chunk_size: int = 100,
    tx_chunks: int = 16,
) -> None:
    """Execute portable multi-row INSERT ... ON CONFLICT DO UPDATE batches.

    Capping bind parameters under 900 per statement avoids SQLite's 999
    variable limit while grouping up to `tx_chunks` statements per DB
    transaction eliminates repeated remote TLS/stream handshakes and commits.
    """
    row_list = list(rows)
    if not row_list:
        return

    # Deduplicate on conflict key (last row wins) so Postgres multi-row
    # ON CONFLICT DO UPDATE never raises CardinalityViolation.
    deduped: dict = {}
    for r in row_list:
        key = tuple(str(r.get(c)) for c in conflict_cols)
        deduped[key] = r
    row_list = list(deduped.values())

    max_rows = max(1, min(chunk_size, 900 // max(1, len(columns))))
    col_list = ", ".join(columns)
    conflict_list = ", ".join(conflict_cols)
    set_parts = [f"{c} = excluded.{c}" for c in update_cols]
    set_parts.extend(extra_update_sets)
    set_clause = ", ".join(set_parts)

    statements: list[tuple[str, dict]] = []
    for start in range(0, len(row_list), max_rows):
        batch = row_list[start : start + max_rows]
        value_tuples = []
        params: dict = {}
        for idx, row in enumerate(batch):
            placeholders = []
            for col in columns:
                pname = f"p_{idx}_{col}"
                placeholders.append(f":{pname}")
                params[pname] = row.get(col)
            value_tuples.append(f"({', '.join(placeholders)})")

        sql_str = (
            f"insert into {table} ({col_list}) values {', '.join(value_tuples)} "
            f"on conflict ({conflict_list}) do update set {set_clause}"
        )
        statements.append((sql_str, params))

    step = max(1, tx_chunks)
    for idx in range(0, len(statements), step):
        group = statements[idx : idx + step]
        try:
            _exec_upsert_tx(engine, group)
        except Exception:
            if len(group) == 1:
                raise
            for single in group:
                _exec_upsert_tx(engine, [single])

