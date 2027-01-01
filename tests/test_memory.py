"""Tests for ANCOR Markdown-first MemoryStore, role permissions, staleness, concurrency, MCP, and CLI."""
from __future__ import annotations

from datetime import date
import json

import pytest

from ancor.cli.main import main as cli_main
from ancor.config import load_config
from ancor.core_api import AncorCore
from ancor.mcp_server import build_role_tools, execute_role_tool
from ancor.memory import MemoryStore


def test_memory_taxonomy_role_permissions_and_staleness(tmp_path):
    today = [date(2026, 11, 29)]
    mem = MemoryStore(tmp_path / 'memory', stale_days=30, today_fn=lambda: today[0])

    # Human writes principles.md; agents cannot overwrite it
    mem.write('principles.md', 'Focus on real capability gains, not report counts.', role='human')
    with pytest.raises(PermissionError):
        mem.write('principles.md', 'Agent overwrite attempt', role='goal')
    with pytest.raises(PermissionError):
        mem.write('principles.md', 'Root overwrite attempt', role='root')

    # Agent writes host-scoped environment fact + playbook + episode
    env_rec = mem.write(
        'environment/host-dsw-768140.md',
        'Avoid running scripts from /tmp because /tmp/inspect.py shadows stdlib.',
        role='goal',
        scope='host:dsw-768140',
        summary='dsw-768140 /tmp/inspect.py hazard',
        verified_at='2026-10-01',
    )
    assert env_rec['stale'] is True  # 59 days > 30

    mem.write(
        'environment/host-other.md',
        'Other host details.',
        role='goal',
        scope='host:other-box',
        summary='other host',
        verified_at='2026-11-28',
    )
    mem.write(
        'playbooks/external-jobs.md',
        'Submit training jobs via detached launcher and call ancor_goal_wait.',
        role='root',
        scope='global',
        summary='How to run long-running external training jobs',
        verified_at='2026-11-28',
    )
    mem.write(
        'episodes/2026-11-28-ossfs-stall.md',
        'Single-stream ossfs reads stalled at 10 MB/s; 32 threads reached 250 MB/s.',
        role='goal',
        scope='host:dsw-768140',
        summary='ossfs throughput debugging',
        verified_at='2026-11-28',
    )

    # INDEX.md is auto-generated and marks stale entry
    index_text = (tmp_path / 'memory' / 'INDEX.md').read_text(encoding='utf-8')
    assert 'environment/host-dsw-768140.md' in index_text
    assert 'stale?' in index_text
    assert 'playbooks/external-jobs.md' in index_text

    # Judge cannot write, and cannot see episodes in index, read, search, or prompt
    with pytest.raises(PermissionError):
        mem.write('environment/topology.md', 'judge write', role='judge')
    with pytest.raises(PermissionError):
        mem.read('episodes/2026-11-28-ossfs-stall.md', role='judge')
    judge_paths = {item['path'] for item in mem.list_index(role='judge')}
    assert 'episodes/2026-11-28-ossfs-stall.md' not in judge_paths
    assert 'playbooks/external-jobs.md' in judge_paths
    assert mem.search('ossfs', role='judge') == []
    assert len(mem.search('ossfs', role='goal')) == 1

    # Discovery is shared, but access to the actual documents remains role-scoped.
    prompt = mem.build_prompt_context(role='goal', hostname='dsw-768140')
    assert prompt == mem.build_prompt_context(role='root', hostname='other-box')
    assert prompt == mem.build_prompt_context(role='judge')
    assert 'Focus on real capability gains' in prompt
    assert '/tmp/inspect.py' not in prompt
    assert 'Other host details.' not in prompt
    assert 'playbooks/external-jobs.md' not in prompt
    assert 'environment/host-dsw-768140.md' not in prompt
    assert 'episodes/2026-11-28-ossfs-stall.md' not in prompt
    for tool in ('ancor_memory_index', 'ancor_memory_search', 'ancor_memory_read'):
        assert tool in prompt
    assert 'Submit training jobs via detached launcher' not in prompt
    assert '/tmp/inspect.py' in mem.read('environment/host-dsw-768140.md', role='goal')['body']


def test_prompt_does_not_scan_memory_or_cut_principles(tmp_path, monkeypatch):
    mem = MemoryStore(tmp_path / 'memory')
    assert mem.build_prompt_context(role='goal') == ''
    mem.root.mkdir()
    monkeypatch.setattr(mem, 'list_index', lambda **kw: pytest.fail('eager index'))
    monkeypatch.setattr(type(tmp_path), 'glob', lambda *args: pytest.fail('unexpected directory scan'))
    hint = mem.build_prompt_context(role='goal')
    assert 'if available' in hint.lower() and len(hint) < 600
    rules = '不可遗漏。' * 4000 + 'Final hard limit.'
    (mem.root / 'principles.md').write_text(rules, encoding='utf-8')
    assert rules in mem.build_prompt_context(role='goal')
    with pytest.raises(ValueError, match='max_chars'):
        mem.build_prompt_context(role='goal', max_chars=500)


def test_memory_optimistic_concurrency_and_fts_rebuild(tmp_path):
    mem = MemoryStore(tmp_path / 'memory')
    first = mem.write(
        'environment/topology.md',
        '控制面在阿里云 DSW，生产机是 ds-dev。',
        role='human',
        owner='agent',
        scope='global',
        summary='跨机拓扑',
    )
    # Stale expected_hash raises RuntimeError (conflict)
    with pytest.raises(RuntimeError, match='concurrent write conflict'):
        mem.write('environment/topology.md', 'new body', role='goal', expected_hash='wrong-hash')

    # Matching expected_hash succeeds
    second = mem.write(
        'environment/topology.md',
        '控制面在阿里云 DSW，生产机是 ds-dev，NAS 挂载于 /mnt/nas。',
        role='goal',
        expected_hash=first['hash'],
    )
    assert second['hash'] != first['hash']

    # Human-owned file cannot be modified by agent
    mem.write('playbooks/locked.md', 'Do not edit.', role='human', owner='human')
    with pytest.raises(PermissionError, match='owner=human'):
        mem.write('playbooks/locked.md', 'Agent edit', role='goal')

    # CJK search works and survives deleting derived .index.db
    hits = mem.search('阿里云', role='goal')
    assert len(hits) == 1 and hits[0]['path'] == 'environment/topology.md'
    index_db = tmp_path / 'memory' / '.index.db'
    if index_db.exists():
        index_db.unlink()
    hits_after_rebuild = mem.search('ds-dev', role='goal')
    assert len(hits_after_rebuild) == 1 and hits_after_rebuild[0]['path'] == 'environment/topology.md'


def test_memory_mcp_and_cli_integration(tmp_path, capsys):
    db = str(tmp_path / 'requests.db')
    cfg = load_config(store_path_override=db)
    core = AncorCore(cfg)

    # CLI write + index + read + search + prompt
    rc = cli_main([
        '--db', db, 'core', 'memory', 'write', 'environment/topology.md',
        '--content', 'DSW and ds-dev do not share /root.',
        '--scope', 'global',
        '--summary', 'DSW vs ds-dev topology',
    ])
    assert rc == 0
    written = json.loads(capsys.readouterr().out)
    assert written['path'] == 'environment/topology.md'

    rc = cli_main(['--db', db, 'core', 'memory', 'search', 'ds-dev'])
    assert rc == 0
    found = json.loads(capsys.readouterr().out)
    assert found['count'] == 1

    # MCP root can write, judge cannot write
    root_defs, root_handlers = build_role_tools(core, role='root')
    res = json.loads(execute_role_tool(root_defs, root_handlers, 'ancor_memory_write', {
        'path': 'playbooks/eval.md',
        'content': 'Always verify outputs on full dev set.',
        'summary': 'Evaluation playbook',
    }))
    assert res['path'] == 'playbooks/eval.md'

    judge_defs, judge_handlers = build_role_tools(core, role='judge')
    denied = json.loads(execute_role_tool(judge_defs, judge_handlers, 'ancor_memory_write', {
        'path': 'playbooks/eval.md',
        'content': 'tamper',
    }))
    assert denied['code'] == 'forbidden'
    read_res = json.loads(execute_role_tool(judge_defs, judge_handlers, 'ancor_memory_read', {
        'path': 'playbooks/eval.md',
    }))
    assert 'Always verify outputs' in read_res['body']


def test_memory_layer1_summary_cap_index_budget_supersedes_and_git(tmp_path, capsys):
    import subprocess
    from ancor.memory import MAX_SUMMARY_CHARS

    mem_root = tmp_path / 'memory'
    mem = MemoryStore(mem_root)

    # 1. Summary length cap & newline normalization
    long_summary = 'A' * 200 + '\nsecond line'
    old_rec = mem.write(
        'episodes/old-limit.md',
        'Old limit was 10.7K tokens.',
        role='goal',
        summary=long_summary,
    )
    assert len(old_rec['summary']) <= MAX_SUMMARY_CHARS
    assert '\n' not in old_rec['summary']
    assert old_rec['summary'].endswith('…')

    # 2. Library growth does not enlarge the prompt or hide the on-demand index.
    before = mem.build_prompt_context(role='goal')
    mem.write(
        'environment/huge-env.md',
        'ENV_FACT ' * 1200,
        role='human',
        owner='human',
        scope='global',
        summary='Large environment inventory',
    )
    mem.write(
        'playbooks/zeta-last.md',
        'Playbook body.',
        role='goal',
        summary='Zeta playbook at bottom of index',
    )
    ctx = mem.build_prompt_context(role='goal', max_chars=8000)
    assert ctx == before
    index = mem.render_index_markdown(role='goal')
    assert 'playbooks/zeta-last.md' in index
    assert 'episodes/old-limit.md' in index

    # 3. Supersedes atomically archives old episode and removes it from INDEX & search
    merged = mem.write(
        'episodes/new-limit.md',
        'Measured step-function ceiling is 32,768 tokens.',
        role='goal',
        summary='True ceiling is 32,768 tokens',
        supersedes=['episodes/old-limit.md'],
    )
    assert merged['superseded'] == [{
        'path': 'episodes/old-limit.md',
        'archived_to': 'archive/episodes/old-limit.md',
    }]
    assert (mem_root / 'archive' / 'episodes' / 'old-limit.md').is_file()
    assert not (mem_root / 'episodes' / 'old-limit.md').exists()
    active_paths = {it['path'] for it in mem.list_index(role='goal')}
    assert 'episodes/old-limit.md' not in active_paths
    assert 'episodes/new-limit.md' in active_paths
    assert mem.search('10.7K', role='goal') == []

    # 4. Human-owned files and principles.md cannot be archived by agents
    with pytest.raises(PermissionError, match='owner=human'):
        mem.archive('environment/huge-env.md', role='root')
    mem.write('principles.md', 'Do not fake metrics.', role='human')
    with pytest.raises(PermissionError):
        mem.archive('principles.md', role='human')

    # 5. CLI & MCP archive + git commit trail
    db = str(tmp_path / 'requests.db')
    rc = cli_main(['--db', db, 'core', 'memory', 'write', 'episodes/temp.md', '--content', 'temp note', '--role', 'goal'])
    assert rc == 0
    capsys.readouterr()
    rc = cli_main(['--db', db, 'core', 'memory', 'archive', 'episodes/temp.md', '--role', 'root', '--reason', 'obsolete'])
    assert rc == 0
    arch_out = json.loads(capsys.readouterr().out)
    assert arch_out['count'] == 1

    log_res = subprocess.run(['git', 'log', '--oneline'], cwd=str(mem_root), capture_output=True, text=True, check=True)
    assert 'supersedes episodes/old-limit.md' in log_res.stdout
