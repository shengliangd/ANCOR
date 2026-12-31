"""SQLite helpers shared by the daemon and local stores."""
from contextlib import contextmanager
from pathlib import Path
import asyncio
import logging
import os
import sqlite3
import sys
import threading
import time

log = logging.getLogger(__name__)
SLOW_SECONDS = 1.0


async def store_call(func, /, *args, **kwargs):
    """Do blocking work outside the loop, but never abandon an in-flight write.

    Cancelling to_thread alone does not stop its thread. Join before releasing
    ownership so a delayed registration/renewal cannot race the exit receipt.
    """
    task = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # A busy error during shutdown must not restart a cancelled renewal.
        joined = asyncio.gather(task, return_exceptions=True)
        while not joined.done():
            try:
                await asyncio.shield(joined)
            except asyncio.CancelledError:
                continue
        raise


def is_lock_contention(exc: sqlite3.OperationalError) -> bool:
    code = getattr(exc, 'sqlite_errorcode', None)
    if code is not None:
        # Extended result codes retain the primary code in the low byte.
        return (code & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    return str(exc) in ('database is locked', 'database table is locked', 'database is busy')


def _caller():
    frame = sys._getframe(1)
    while frame:
        name = frame.f_code.co_name
        if frame.f_globals.get('__name__') not in (__name__, 'contextlib') and name not in (
            '_readonly', 'readonly_session', '_transaction', '_db', '_tx',
        ):
            return f'{Path(frame.f_code.co_filename).name}:{frame.f_lineno}:{name}'
        frame = frame.f_back
    return 'unknown'


def readonly_snapshot(path, *, timeout=30):
    return connection(path, mode='snapshot', timeout=timeout)


@contextmanager
def connection(path, *, mode, timeout=30):
    """Measure transaction phases without logging SQL, bindings or request data."""
    start = time.monotonic()
    phase = 'connect'
    result = 'ok'
    begin = acquired = commit = None
    db = None
    try:
        if mode == 'write':
            db = sqlite3.connect(path, timeout=timeout)
        else:
            db = sqlite3.connect(Path(path).absolute().as_uri() + '?mode=ro', uri=True, timeout=timeout)
        db.row_factory = sqlite3.Row
        phase = 'begin'
        begin = time.monotonic()
        if mode != 'read':
            db.execute('BEGIN IMMEDIATE' if mode == 'write' else 'BEGIN')
        phase = 'body'
        acquired = time.monotonic()
        yield db
        phase = 'commit'
        commit = time.monotonic()
        if mode == 'write':
            db.commit()
    except BaseException as exc:
        result = getattr(exc, 'sqlite_errorname', type(exc).__name__)
        if db is not None:
            db.rollback()
        raise
    finally:
        if db is not None:
            db.close()
        end = time.monotonic()
        if end - start >= SLOW_SECONDS or result.startswith(('SQLITE_BUSY', 'SQLITE_LOCKED')):
            log.warning(
                'SQLite db=%s pid=%d thread=%s caller=%s mode=%s phase=%s result=%s '
                'total_ms=%.1f begin_ms=%.1f body_ms=%.1f commit_ms=%.1f',
                Path(path).name, os.getpid(), threading.current_thread().name, _caller(),
                mode, phase, result, (end - start) * 1000,
                ((acquired or end) - (begin or end)) * 1000,
                ((commit or end) - (acquired or end)) * 1000, (end - (commit or end)) * 1000,
            )
