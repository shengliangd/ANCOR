"""Single local supervisor for the ANCOR scheduling process."""
from __future__ import annotations

import fcntl
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time

from .goals import is_pid_alive

log = logging.getLogger(__name__)


def daemon_command(config):
    cmd = [sys.executable, '-m', 'ancor.cli.main']
    if config.config_path:
        cmd.extend(['--config', str(config.config_path)])
    return [*cmd, '--db', str(config.store_path), 'daemon', 'run']


def supervisor_path(config):
    return config.effective_daemon_pid_path().with_suffix('.supervisor')


def supervisor_pid(config):
    # A stale file alone must never be treated as a running supervisor.
    try:
        with supervisor_path(config).open() as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                pid = int(handle.read())
                if is_pid_alive(pid):
                    return pid
    except (OSError, ValueError):
        pass
    return None


def stale_after(config):
    return max(90, 4 * config.poll_interval)


def _scan_overdue(config, pid, started):
    try:
        state = json.loads(config.effective_daemon_state_path().read_text())
        if isinstance(state, dict) and state.get('pid') == pid and state.get('last_scan_at'):
            return time.time() - float(state['last_scan_at']) > stale_after(config)
    except (OSError, TypeError, ValueError):
        pass
    return time.monotonic() - started > stale_after(config)


def supervise(config):
    path = supervisor_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log.error('ANCOR supervisor already running for %s', config.store_path)
            return 1
        stopping = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stopping.set())
        handle.truncate(0)
        handle.write(str(os.getpid()))
        handle.flush()
        delay = 1
        while not stopping.is_set():
            # Do not take over an existing unsupervised or orphaned worker.
            try:
                pid = int(config.effective_daemon_pid_path().read_text())
            except (OSError, ValueError):
                pid = None
            if is_pid_alive(pid):
                log.error('ANCOR worker %s is already running', pid)
                return 1
            started = time.monotonic()
            try:
                worker = subprocess.Popen([*daemon_command(config), '--worker'])
            except OSError:
                log.exception('Cannot launch ANCOR worker')
                code = 1
            else:
                check_at = started + 15
                overdue = False
                while worker.poll() is None:
                    if time.monotonic() >= check_at:
                        check_at = time.monotonic() + 15
                        stale = _scan_overdue(config, worker.pid, started)
                        if stale != overdue:
                            log.warning('ANCOR worker %s scan heartbeat %s', worker.pid,
                                        'overdue' if stale else 'recovered')
                            overdue = stale
                    if stopping.wait(0.25):
                        worker.terminate()
                        try:
                            worker.wait(timeout=8)
                        except subprocess.TimeoutExpired:
                            worker.kill()
                            worker.wait()
                        return 0
                code = worker.returncode
            if code == 0 or stopping.is_set():
                return 0
            if time.monotonic() - started >= 300:
                delay = 1
            log.warning('ANCOR worker exited with %s, restarting in %ss', code, delay)
            stopping.wait(delay)
            delay = min(60, delay * 2)
    return 0
