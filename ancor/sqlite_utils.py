"""SQLite helpers shared by the daemon and local stores."""
from contextlib import contextmanager
from pathlib import Path
import sqlite3


def is_lock_contention(exc: sqlite3.OperationalError) -> bool:
    code = getattr(exc, 'sqlite_errorcode', None)
    if code is not None:
        # Extended result codes retain the primary code in the low byte.
        return (code & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    return str(exc) in ('database is locked', 'database table is locked', 'database is busy')


@contextmanager
def readonly_snapshot(path, *, timeout=30):
    """Keep related SELECTs consistent without reserving the writer lock."""
    db = sqlite3.connect(Path(path).absolute().as_uri() + '?mode=ro', uri=True, timeout=timeout)
    try:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        yield db
    finally:
        db.close()
