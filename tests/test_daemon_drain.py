import asyncio
import json
from unittest.mock import AsyncMock, patch

from ancor.config import load_config
from ancor.daemon import AncorDaemon, daemon_status
from ancor.cli.main import main
from test_config_and_backends import _write_config


def test_drain_cli_and_resume(tmp_path, capsys):
    path = _write_config(tmp_path)
    cfg = load_config(path)
    d = AncorDaemon(cfg)
    def command(action):
        assert main(['--config', str(path), 'daemon', action]) == 0
        return json.loads(capsys.readouterr().out)
    assert command('drain')['drain_requested']
    assert command('status')['drain_requested']
    assert not command('status')['agents_drained']
    with patch.object(d.runner, 'dispatch_ready', AsyncMock()) as goals, \
         patch.object(d, 'dispatch_judges', AsyncMock()) as judge, \
         patch.object(d.coordinator, 'tick', AsyncMock()) as root:
        asyncio.run(d.run_once())
        assert d.last_scan_at and not any(x.called for x in (goals, judge, root))
        assert not command('resume')['drain_requested']
        asyncio.run(d.run_once())
        assert all(x.await_count == 1 for x in (goals, judge, root))
    assert not daemon_status(cfg)['drain_requested']


def test_drain_between_deliveries(tmp_path):
    cfg = load_config(_write_config(tmp_path))
    d = AncorDaemon(cfg)
    events = [d.store.add_event('delivery.submitted', {'judge_packet': {'test': i}}) for i in range(2)]
    async def launch(packet, route):
        cfg.effective_drain_path().touch()
        return 0
    with patch.object(d, '_launch_judge_process', launch):
        assert asyncio.run(d.dispatch_judges()) == [events[0]['id']]
    with d.store._readonly() as db:
        assert db.execute('SELECT count(*) FROM judge_deliveries').fetchone()[0] == 1


def test_drain_waits_for_active_agents_and_keeps_scanning(tmp_path):
    cfg = load_config(_write_config(tmp_path))
    d = AncorDaemon(cfg)
    marker = cfg.effective_drain_path()

    async def run():
        from dataclasses import replace
        d.config = replace(cfg, poll_interval=0.03)
        started = asyncio.Event()
        release = asyncio.Event()
        resumed = asyncio.Event()
        counts = []

        async def root():
            counts.append('root')
            if not started.is_set():
                started.set()
                await release.wait()
            else:
                resumed.set()

        async def until(predicate):
            async with asyncio.timeout(30):
                while not predicate(daemon_status(cfg)):
                    await asyncio.sleep(0.02)

        with patch.object(d.coordinator, 'tick', root), patch.object(d, 'dispatch_judges', AsyncMock()) as judges, \
                patch.object(d, 'dispatch_patrol', AsyncMock()) as patrol, \
                patch.object(d.runner, 'dispatch_ready', AsyncMock()) as goals:
            task = asyncio.create_task(d.run_forever())
            try:
                await asyncio.wait_for(started.wait(), 30)
                marker.touch()
                await until(lambda st: st.get('drain_stamp') and 'root' in st.get('active_controls', []))
                assert not daemon_status(cfg)['agents_drained']
                release.set()
                await until(lambda st: st['agents_drained'])
                assert counts == ['root']
                assert all(x.await_count == 1 for x in (judges, patrol, goals))
                marker.unlink()
                await asyncio.wait_for(resumed.wait(), 30)
                assert not daemon_status(cfg)['agents_drained']
            finally:
                d._running = False
                release.set()
                await task
    asyncio.run(run())


def test_drain_paths_do_not_replace_pid_suffix(tmp_path):
    from dataclasses import replace
    cfg = load_config(_write_config(tmp_path))
    paths = [replace(cfg, daemon_pid_path=tmp_path / name).effective_drain_path()
             for name in ('daemon.prod', 'daemon.dev', 'daemon.drain')]
    assert len(set(paths)) == 3 and tmp_path / 'daemon.drain' not in paths
