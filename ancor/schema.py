"""Reject unsupported SQLite layouts without upgrading them."""


def require_columns(db, table: str, columns, *, exact: bool = False) -> None:
    # Table names are internal constants, never model or user input.
    present = {row[1] for row in db.execute(f'PRAGMA table_info({table})')}
    if present and (set(columns) != present if exact else not set(columns) <= present):
        raise RuntimeError(
            f'Unsupported ANCOR {table} schema; automatic migration is not supported'
        )
