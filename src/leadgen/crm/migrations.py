"""Idempotent schema migrations shared by SQLite and D1 adapters.

Only additive changes (new columns). Safe to run on every ``init()`` —
including twice on the same database file.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence

logger = logging.getLogger(__name__)

# table_name -> list of (column_name, column_ddl_fragment for ALTER TABLE)
ADD_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "leads": (
        ("next_eligible_at", "next_eligible_at TEXT"),
        ("active_round", "active_round INTEGER NOT NULL DEFAULT 1"),
        ("segment", "segment TEXT"),
        ("sub_segment", "sub_segment TEXT"),
        ("source_ref", "source_ref TEXT"),
    ),
    "suppressions": (
        ("evidence", "evidence TEXT DEFAULT ''"),
    ),
}


async def apply_add_column_migrations(
    *,
    existing_columns: Callable[[str], Awaitable[set[str]]],
    add_column: Callable[[str, str], Awaitable[None]],
) -> None:
    """Ensure every column in :data:`ADD_COLUMNS` exists on *table*."""
    for table, columns in ADD_COLUMNS.items():
        present = await existing_columns(table)
        for name, ddl_fragment in columns:
            if name in present:
                continue
            statement = f"ALTER TABLE {table} ADD COLUMN {ddl_fragment}"
            await add_column(statement)
            logger.info("Migration applied: %s", statement)