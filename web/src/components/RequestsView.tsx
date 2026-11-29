import React, { useMemo, useState } from 'react';
import { api } from '../api/client';
import type {
  FieldKey,
  GoalItem,
  RequestDetailPayload,
  RequestSummary,
  StagingOp,
  UiMode,
} from '../types';
import { Icons } from './Icons';
import { ProposalCard } from './ProposalCard';
import { AcceptanceButton } from './AcceptanceButton';
import { Artifacts } from './Artifacts';
import { useDraft, useDraftField } from '../useDraft';
import { DraftStatus } from './DraftStatus';

const FIELD_ORDER: Array<{ key: FieldKey; label: string }> = [
  { key: 'outcome', label: '目标' },
  { key: 'constraint', label: '约束' },
  { key: 'advice', label: '建议' },
  { key: 'context', label: '背景' },
];

const STATUS_META: Record<string, { label: string; cls: string; dot: string }> = {
  active: { label: '推进中', cls: 'badge-ok', dot: 'var(--ok)' },
  awaiting_acceptance: { label: '待验收', cls: 'badge-review', dot: 'var(--review)' },
  paused: { label: '已暂停', cls: 'badge-warn', dot: 'var(--warn)' },
  accepted: { label: '已验收', cls: 'badge-ok', dot: 'var(--ok)' },
  cancelled: { label: '已取消', cls: 'badge-err', dot: 'var(--err)' },
  invalidated: { label: '已作废', cls: 'badge-err', dot: 'var(--err)' },
  running: { label: '进行中', cls: 'badge-ok', dot: 'var(--ok)' },
  waiting_external: { label: '等待中', cls: 'badge-warn', dot: 'var(--warn)' },
  completed: { label: '已完成', cls: 'badge-ok', dot: 'var(--ok)' },
  blocked: { label: '阻塞', cls: 'badge-err', dot: 'var(--err)' },
  infeasible: { label: '不可行', cls: 'badge-err', dot: 'var(--err)' },
};

function fmtTime(ts?: number | null): string {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  if (Number.isNaN(d.getTime())) return '';
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getMonth() + 1}-${d.getDate()} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function summarizeChange(ops: Array<Record<string, any>>): string {
  if (!ops.length) return '更新需求';
  const first = ops[0].op;
  if (first === 'create') return '创建需求';
  if (first === 'accept') return '验收通过';
  if (first === 'pause') return '暂停推进';
  if (first === 'resume') return '恢复推进';
  if (first === 'cancel') return '取消需求';
  if (first === 'request_changes') return '退回修改';
  if (first === 'reply' || first === 'resolve_question') return '回复待确认问题';
  return `修订了 ${ops.length} 项需求内容`;
}

interface Props {
  uiMode: UiMode;
  isMobile: boolean;
  requests: RequestSummary[];
  selectedReqId: string | null;
  detail: RequestDetailPayload | null;
  detailError: string | null;
  detailLoading: boolean;
  onRetryDetail: () => void;
  mobileDetailOpen: boolean;
  onSelectRequest: (id: string) => void;
  onMobileBack: () => void;
  onRefresh: () => void;
  onNewRequest: () => void;
  onDiscussRequest: (requestId: string, title: string) => void;
  onDiscussQuestion: (requestId: string, questionId: string, title: string, body: string) => void;
  onDiscussAcceptanceFeedback: (requestId: string, title: string) => void;
  onToast: (msg: string) => void;
}

export function RequestsView({
  uiMode,
  isMobile,
  requests,
  selectedReqId,
  detail,
  detailError,
  detailLoading,
  onRetryDetail,
  mobileDetailOpen,
  onSelectRequest,
  onMobileBack,
  onRefresh,
  onNewRequest,
  onDiscussRequest,
  onDiscussQuestion,
  onDiscussAcceptanceFeedback,
  onToast,
}: Props) {
  const isAdv = uiMode === 'advanced';
  const [filter, setFilter] = useState<'open' | 'attention' | 'all'>(() =>
    requests.some((r) => !['accepted', 'cancelled', 'invalidated'].includes(r.status)) ? 'open' : 'all'
  );
  const [query, setQuery] = useState('');
  const [subTab, setSubTab] = useState<'spec' | 'progress' | 'goals' | 'judge' | 'audit'>('spec');
  const draft = useDraft(`request:${selectedReqId}`, {
    stagingOps: [] as StagingOp[], editingVersionId: null as string | null, editingText: '',
    addDrafts: {} as Record<string, string>, addingField: null as FieldKey | null,
    base: null as Record<string, number> | null,
  });
  const [stagingOps, setStagingOps] = useDraftField(draft, 'stagingOps');
  const [editingVersionId, setEditingVersionId] = useDraftField(draft, 'editingVersionId');
  const [editingText, setEditingText] = useDraftField(draft, 'editingText');
  const [addDrafts, setAddDrafts] = useDraftField(draft, 'addDrafts');
  const [addingField, setAddingField] = useDraftField(draft, 'addingField');
  const [showDiffModal, setShowDiffModal] = useState(false);
  const [showHistoryModal, setShowHistoryModal] = useState(false);
  const [selectedGoalId, setSelectedGoalId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const effectiveTab = useMemo(() => {
    if (!isAdv) {
      return subTab === 'progress' ? 'progress' : 'spec';
    }
    return subTab === 'progress' ? 'goals' : subTab;
  }, [isAdv, subTab]);

  const filteredRequests = useMemo(() => {
    const q = query.trim().toLowerCase();
    return requests.filter((r) => {
      const isTerm = r.status === 'accepted' || r.status === 'cancelled' || r.status === 'invalidated';
      const needsAttn = !isTerm && (r.open_questions_count > 0 || r.status === 'awaiting_acceptance');
      if (filter === 'open' && isTerm) return false;
      if (filter === 'attention' && !needsAttn) return false;
      if (q && !`${r.title} ${isAdv ? r.id : ''}`.toLowerCase().includes(q)) return false;
      return true;
    });
  }, [requests, filter, query, isAdv]);

  function handleSelect(id: string) {
    setSelectedGoalId(null);
    onSelectRequest(id);
  }

  function stageReplace(field: FieldKey, versionId: string, oldBody: string, newBody: string) {
    const trimmed = newBody.trim();
    setEditingVersionId(null);
    if (!trimmed || trimmed === oldBody) return;
    rememberBase();
    setStagingOps((prev) => [
      ...prev.filter((o) => o.version_id !== versionId),
      { id: 'rep-' + versionId, op: 'replace', field, version_id: versionId, old_body: oldBody, new_body: trimmed },
    ]);
  }

  function stageInvalidate(field: FieldKey, versionId: string, oldBody: string) {
    rememberBase();
    setStagingOps((prev) => [
      ...prev.filter((o) => o.version_id !== versionId),
      { id: 'del-' + versionId, op: 'invalidate', field, version_id: versionId, old_body: oldBody },
    ]);
  }

  function stageAppend(field: FieldKey) {
    const val = (addDrafts[field] || '').trim();
    if (!val) return;
    rememberBase();
    setStagingOps((prev) => [
      ...prev,
      { id: 'add-' + Date.now() + Math.random(), op: 'append', field, new_body: val },
    ]);
    setAddDrafts((prev) => ({ ...prev, [field]: '' }));
    setAddingField(null);
  }

  function cancelAppend(field: FieldKey) {
    setAddDrafts((prev) => ({ ...prev, [field]: '' }));
    setAddingField(null);
  }

  function rememberBase() {
    if (!detail) return;
    const req = detail.request;
    draft.set((current) => ({ ...current, base: current.stagingOps.length && current.base ? current.base : {
      generation: req.generation, title_version: req.title_version, control_version: req.control_version,
    } }));
  }

  async function commitStaged() {
    if (!detail || !stagingOps.length) return;
    setBusy(true);
    try {
      const operations = stagingOps.map((o) => {
        if (o.op === 'append') return { op: 'append', field: o.field, body: o.new_body };
        if (o.op === 'replace') return { op: 'replace', version_id: o.version_id, body: o.new_body };
        return { op: 'invalidate', version_id: o.version_id };
      });
      const prop = await api.proposeChange({
        request_id: detail.request.id,
        operations,
        input: `web edit (${operations.length} ops)`,
        base: draft.value.base || {
          generation: detail.request.generation,
          title_version: detail.request.title_version,
          control_version: detail.request.control_version,
        },
      });
      await api.commitChange(prop.id);
      // Preserve text typed or edits made while the submitted changes were in flight.
      const submitted = new Set(stagingOps.map((op) => JSON.stringify(op)));
      setStagingOps((current) => current.filter((op) => !submitted.has(JSON.stringify(op))));
      setShowDiffModal(false);
      onToast('⚓ 变更已确认落库');
      onRefresh();
    } catch (err: any) {
      onToast(`提交失败：${err?.message || err}`);
    } finally {
      setBusy(false);
    }
  }

  async function togglePause() {
    if (!detail) return;
    const isPaused = detail.request.status === 'paused';
    setBusy(true);
    try {
      const op = isPaused
        ? { op: 'resume', reason: '用户在网页端恢复推进' }
        : { op: 'pause', reason: '用户在网页端暂停推进' };
      const prop = await api.proposeChange({
        request_id: detail.request.id,
        operations: [op],
        input: op.reason,
        base: {
          generation: detail.request.generation,
          title_version: detail.request.title_version,
          control_version: detail.request.control_version,
        },
      });
      await api.commitChange(prop.id);
      onToast(isPaused ? '已恢复推进' : '已暂停推进');
      onRefresh();
    } catch (err: any) {
      onToast(`操作失败：${err?.message || err}`);
    } finally {
      setBusy(false);
    }
  }

  const showRoster = !isMobile || !mobileDetailOpen;
  const showDetail = !isMobile || mobileDetailOpen;

  const req = detail?.request.id === selectedReqId ? detail.request : undefined;
  const openQs = (detail?.questions || []).filter((q) => q.state === 'open');
  const latestVerdict = detail?.judge_verdicts?.[0];
  const st = req ? STATUS_META[req.status] || STATUS_META.active : STATUS_META.active;

  const tabs: Array<{ key: typeof subTab; label: string }> = isAdv
    ? [
        { key: 'spec', label: '需求内容' },
        { key: 'goals', label: '执行树 Goals' },
        { key: 'judge', label: '核验 Judge' },
        { key: 'audit', label: '审计 Audit' },
      ]
    : [
        { key: 'spec', label: '需求内容' },
        { key: 'progress', label: '推进进展' },
      ];

  const selectedGoal: GoalItem | undefined =
    detail?.goals.find((g) => g.goal_id === selectedGoalId) || detail?.goals[0];

  return (
    <>
      {showRoster && (
        <aside className="roster-col">
          <div style={{ padding: 14, borderBottom: '1px solid var(--border-subtle)', display: 'flex', flexDirection: 'column', gap: 10 }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
              <span style={{ fontWeight: 700, fontSize: 15 }}>需求</span>
              <button type="button" className="btn btn-sm btn-human" onClick={onNewRequest}>
                {Icons.plus} 新建
              </button>
            </div>
            <input
              className="input"
              style={{ padding: '7px 10px', fontSize: 12.5 }}
              placeholder="搜索需求…"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
            <div className="seg">
              {([
                ['open', '进行中'],
                ['attention', '待处理'],
                ['all', '全部'],
              ] as const).map(([k, lbl]) => (
                <button key={k} type="button" className={filter === k ? 'active' : ''} onClick={() => setFilter(k)}>
                  {lbl}
                </button>
              ))}
            </div>
          </div>

          <div className="scroll-area" style={{ flex: 1, padding: 10, display: 'flex', flexDirection: 'column', gap: 6 }}>
            {filteredRequests.map((item) => {
              const ist = STATUS_META[item.status] || STATUS_META.active;
              const active = item.id === selectedReqId && (!isMobile || mobileDetailOpen);
              return (
                <div
                  key={item.id}
                  onClick={() => handleSelect(item.id)}
                  style={{
                    borderRadius: 11,
                    padding: 12,
                    cursor: 'pointer',
                    background: active ? 'var(--bg-selected)' : 'transparent',
                    border: `1px solid ${active ? 'var(--ai-border)' : 'transparent'}`,
                    transition: 'all 140ms ease',
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6, marginBottom: 4 }}>
                    <span className={`badge ${ist.cls}`} style={{ fontSize: 11, padding: '1px 7px' }}>
                      {ist.label}
                    </span>
                    {item.open_questions_count > 0 && (
                      <span className="badge badge-warn" style={{ fontSize: 11, padding: '1px 7px' }}>
                        待确认
                      </span>
                    )}
                    {isAdv && (
                      <span className="mono" style={{ fontSize: 11, color: 'var(--fg-muted)' }}>
                        {item.id.slice(0, 6)} · g{item.generation}
                      </span>
                    )}
                  </div>
                  <div style={{ fontSize: 13.5, fontWeight: 600, lineHeight: 1.4 }}>{item.title}</div>
                </div>
              );
            })}
            {filteredRequests.length === 0 && (
              <div style={{ textAlign: 'center', padding: '32px 12px', color: 'var(--fg-muted)', fontSize: 13 }}>
                暂无匹配需求
              </div>
            )}
          </div>
        </aside>
      )}

      {showDetail && (
        <main className="main-col">
          {!detail || !req ? (
            <div style={{ flex: 1, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: 10, color: 'var(--fg-muted)', padding: 24 }}>
              <div role={detailError ? 'alert' : 'status'} style={{ fontSize: 15, fontWeight: 600, color: 'var(--fg-secondary)' }}>
                {detailError || (detailLoading ? '正在加载需求详情…' : '暂无选中的需求')}
              </div>
              {detailError ? (
                <button type="button" className="btn" disabled={detailLoading} onClick={onRetryDetail}>重新加载</button>
              ) : !detailLoading && (
                <button type="button" className="btn btn-human" onClick={onNewRequest}>
                  {Icons.plus} 和 AI 一起创建新需求
                </button>
              )}
            </div>
          ) : (
            <>
              <header style={{ padding: '16px 24px', borderBottom: '1px solid var(--border-subtle)', background: 'var(--bg-surface)', flexShrink: 0 }}>
                <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
                  <div style={{ minWidth: 0, flex: 1 }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap', marginBottom: 6 }}>
                      {isMobile && (
                        <button type="button" className="btn btn-sm btn-ghost btn-icon" onClick={onMobileBack}>
                          {Icons.back}
                        </button>
                      )}
                      <span className={`badge ${st.cls}`}>{st.label}</span>
                      {req.target_status && (
                        <span className="badge badge-warn">切换中 → {STATUS_META[req.target_status]?.label || req.target_status}</span>
                      )}
                      {isAdv && (
                        <span className="chip mono" style={{ fontSize: 11.5 }}>
                          {req.id.slice(0, 8)} · gen {req.generation}
                        </span>
                      )}
                    </div>
                    <h2 style={{ margin: 0, fontSize: 18, fontWeight: 700, lineHeight: 1.35, letterSpacing: '-0.015em' }}>
                      {req.title}
                    </h2>
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                    <button type="button" className="btn btn-sm btn-ghost" onClick={() => setShowHistoryModal(true)}>
                      {Icons.history} {!isMobile && '变更记录'}
                    </button>
                    {(req.status === 'active' || req.status === 'paused') && !req.target_status && (
                      <button type="button" className="btn btn-sm" disabled={busy} onClick={togglePause}>
                        {req.status === 'paused' ? '恢复' : '暂停'}
                      </button>
                    )}
                    <button
                      type="button"
                      className="btn btn-sm btn-ai"
                      onClick={() => onDiscussRequest(req.id, req.title)}
                    >
                      {Icons.spark} 和 AI 调整
                    </button>
                  </div>
                </div>
              </header>

              <div className="sub-tabs">
                {tabs.map((t) => (
                  <button
                    key={t.key}
                    type="button"
                    className={`sub-tab ${effectiveTab === t.key ? 'active' : ''}`}
                    onClick={() => setSubTab(t.key)}
                  >
                    {t.label}
                  </button>
                ))}
              </div>

              <div className="page-pad scroll-area">
                <div className="page-inner">
                  {detail.pending_proposals.map((p) => (
                    <div key={p.id} className="card" style={{ padding: '4px 16px 16px' }}>
                      <ProposalCard
                        proposal={p}
                        onCommitted={() => onRefresh()}
                        onDiscarded={() => onRefresh()}
                        onToast={onToast}
                      />
                    </div>
                  ))}

                  {openQs.length > 0 && effectiveTab === 'spec' && (
                    <div
                      className="card"
                      style={{
                        padding: 16,
                        background: 'var(--warn-soft)',
                        borderColor: 'transparent',
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 12,
                        flexWrap: 'wrap',
                      }}
                    >
                      <div style={{ minWidth: 0, flex: 1 }}>
                        <div style={{ fontSize: 12, fontWeight: 700, color: 'var(--warn)', marginBottom: 2 }}>
                          需要你确认
                        </div>
                        <div style={{ fontSize: 13.5 }}>{openQs[0].body}</div>
                      </div>
                      <button
                        type="button"
                        className="btn btn-sm btn-human"
                        onClick={() => onDiscussQuestion(req.id, openQs[0].id, req.title, openQs[0].body)}
                      >
                        和 AI 处理
                      </button>
                    </div>
                  )}

                  {req.status === 'awaiting_acceptance' && effectiveTab === 'spec' && (
                    <div
                      className="card"
                      style={{
                        padding: 16,
                        background: 'var(--review-soft)',
                        borderColor: 'transparent',
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 12,
                        flexWrap: 'wrap',
                      }}
                    >
                      <div style={{ minWidth: 0, flex: 1 }}>
                        <div style={{ fontSize: 12, fontWeight: 700, color: 'var(--review)', marginBottom: 2 }}>
                          已交付，等待你的最终验收
                        </div>
                        <div style={{ fontSize: 13.5, color: 'var(--fg-secondary)' }}>
                          {latestVerdict?.summary || '交付已核验完毕，请确认是否验收通过。'}
                        </div>
                      </div>
                      <div style={{ display: 'flex', gap: 8 }}>
                        <button
                          type="button"
                          className="btn btn-sm"
                          onClick={() => onDiscussAcceptanceFeedback(req.id, req.title)}
                        >
                          聊修改意见
                        </button>
                        <AcceptanceButton requestId={req.id} title={req.title} summary={latestVerdict?.summary}
                          artifacts={detail.artifacts || []} onAccepted={onRefresh} onToast={onToast} />
                      </div>
                    </div>
                  )}

                  {(detail.artifacts || []).length > 0 && (
                    <section className="card delivery-section">
                      <div className="delivery-heading">
                        <h3>交付成果</h3>
                        <span className="badge badge-ok">{detail.artifacts.length} 个文件</span>
                      </div>
                      <Artifacts requestId={req.id} items={detail.artifacts} onToast={onToast} />
                    </section>
                  )}

                  {/* TAB: SPEC */}
                  <DraftStatus active={stagingOps.length > 0 || !!editingVersionId || !!addingField || Object.values(addDrafts).some(Boolean)} saved={draft.saved} />
                  {effectiveTab === 'spec' && (
                    <>
                      {detail.content_mode === 'legacy' ? (
                        <section className="card" style={{ padding: 20 }}>
                          <pre style={{ margin: 0, whiteSpace: 'pre-wrap', fontFamily: 'inherit', fontSize: 14 }}>
                            {req.brief}
                          </pre>
                        </section>
                      ) : (
                        FIELD_ORDER.map(({ key, label }) => {
                          const pts = detail.fields[key] || [];
                          const appended = stagingOps.filter((o) => o.op === 'append' && o.field === key);
                          const editable =
                            req.status !== 'accepted' && req.status !== 'cancelled' && !req.target_status;
                          return (
                            <section key={key} className="card" style={{ padding: 20, display: 'flex', flexDirection: 'column', gap: 10 }}>
                              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}>
                                <h3 style={{ margin: 0, fontSize: 14, fontWeight: 700 }}>{label}</h3>
                                {editable && (
                                  <button
                                    type="button"
                                    className="btn btn-sm btn-ghost"
                                    aria-label={`补充${label}`}
                                    aria-expanded={addingField === key}
                                    aria-controls={`append-${key}`}
                                    onClick={() => setAddingField(key)}
                                  >
                                    {Icons.plus} 补充
                                  </button>
                                )}
                              </div>
                              <div style={{ display: pts.length || appended.length || (editable && addingField === key) ? 'flex' : 'none', flexDirection: 'column', gap: 8 }}>
                                {pts.map((pt) => {
                                  const sr = stagingOps.find((o) => o.op === 'replace' && o.version_id === pt.version_id);
                                  const sd = stagingOps.find((o) => o.op === 'invalidate' && o.version_id === pt.version_id);
                                  if (editingVersionId === pt.version_id) {
                                    return (
                                      <div
                                        key={pt.version_id}
                                        style={{
                                          borderRadius: 11,
                                          padding: 12,
                                          background: 'var(--bg-elevated)',
                                          border: '1px solid var(--ai)',
                                          display: 'flex',
                                          flexDirection: 'column',
                                          gap: 8,
                                        }}
                                      >
                                        <textarea
                                          rows={2}
                                          className="textarea"
                                          style={{ background: 'var(--bg-surface)' }}
                                          value={editingText}
                                          onChange={(e) => setEditingText(e.target.value)}
                                        />
                                        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 6 }}>
                                          <button
                                            type="button"
                                            className="btn btn-sm btn-ghost"
                                            onClick={() => setEditingVersionId(null)}
                                          >
                                            取消
                                          </button>
                                          <button
                                            type="button"
                                            className="btn btn-sm btn-human"
                                            onClick={() => stageReplace(key, pt.version_id, pt.body, editingText)}
                                          >
                                            暂存
                                          </button>
                                        </div>
                                      </div>
                                    );
                                  }
                                  return (
                                    <div
                                      key={pt.version_id}
                                      style={{
                                        borderRadius: 11,
                                        padding: '10px 14px',
                                        display: 'flex',
                                        alignItems: 'flex-start',
                                        justifyContent: 'space-between',
                                        gap: 8,
                                        background: sd
                                          ? 'var(--err-soft)'
                                          : sr
                                            ? 'var(--warn-soft)'
                                            : 'var(--bg-elevated)',
                                      }}
                                    >
                                      <p
                                        style={{
                                          margin: 0,
                                          flex: 1,
                                          fontSize: 14,
                                          lineHeight: 1.6,
                                          textDecoration: sd ? 'line-through' : 'none',
                                          opacity: sd ? 0.6 : 1,
                                        }}
                                      >
                                        {sr ? sr.new_body : pt.body}
                                      </p>
                                      {editable && (
                                        <div style={{ display: 'flex', gap: 2, flexShrink: 0 }}>
                                          <button
                                            type="button"
                                            className="btn btn-sm btn-ghost btn-icon"
                                            title="编辑"
                                            onClick={() => {
                                              setEditingVersionId(pt.version_id);
                                              setEditingText(sr ? sr.new_body || pt.body : pt.body);
                                            }}
                                          >
                                            {Icons.edit}
                                          </button>
                                          <button
                                            type="button"
                                            className="btn btn-sm btn-ghost btn-icon"
                                            title="移除"
                                            onClick={() => stageInvalidate(key, pt.version_id, pt.body)}
                                          >
                                            {Icons.trash}
                                          </button>
                                        </div>
                                      )}
                                    </div>
                                  );
                                })}

                                {appended.map((o) => (
                                  <div
                                    key={o.id}
                                    style={{
                                      borderRadius: 11,
                                      padding: '10px 14px',
                                      background: 'var(--ok-soft)',
                                      display: 'flex',
                                      alignItems: 'center',
                                      justifyContent: 'space-between',
                                      gap: 8,
                                    }}
                                  >
                                    <span style={{ fontSize: 14 }}>+ {o.new_body}</span>
                                    <button
                                      type="button"
                                      className="btn btn-sm btn-ghost btn-icon"
                                      onClick={() => setStagingOps((prev) => prev.filter((x) => x.id !== o.id))}
                                    >
                                      {Icons.x}
                                    </button>
                                  </div>
                                ))}

                                {editable && addingField === key && (
                                  <form
                                    id={`append-${key}`}
                                    style={{ display: 'flex', flexDirection: 'column', gap: 8 }}
                                    onSubmit={(e) => {
                                      e.preventDefault();
                                      stageAppend(key);
                                    }}
                                  >
                                    <input
                                      autoFocus
                                      className="input"
                                      style={{ padding: '8px 12px', fontSize: 13 }}
                                      aria-label={`补充${label}内容`}
                                      placeholder={`补充一条${label}，回车暂存…`}
                                      value={addDrafts[key] || ''}
                                      onChange={(e) => setAddDrafts((prev) => ({ ...prev, [key]: e.target.value }))}
                                      onKeyDown={(e) => {
                                        if (e.key === 'Escape') {
                                          e.preventDefault();
                                          cancelAppend(key);
                                        } else if (e.key === 'Enter') {
                                          e.preventDefault();
                                          if (!e.nativeEvent.isComposing) stageAppend(key);
                                        }
                                      }}
                                    />
                                    <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 6 }}>
                                      <button type="button" className="btn btn-sm btn-ghost" onClick={() => cancelAppend(key)}>
                                        取消
                                      </button>
                                      <button type="submit" className="btn btn-sm btn-human" disabled={!addDrafts[key]?.trim()}>
                                        暂存
                                      </button>
                                    </div>
                                  </form>
                                )}
                              </div>
                            </section>
                          );
                        })
                      )}

                      {detail.grants.length > 0 && (
                        <section className="card" style={{ padding: 20, display: 'flex', flexDirection: 'column', gap: 8 }}>
                          <h3 style={{ margin: 0, fontSize: 14, fontWeight: 700 }}>已授予权限</h3>
                          {detail.grants.map((g) => (
                            <div
                              key={g.id}
                              style={{ borderRadius: 10, padding: '10px 14px', background: 'var(--bg-elevated)', fontSize: 13.5 }}
                            >
                              <strong>{g.action}</strong> · {g.target}
                              <span style={{ color: 'var(--fg-secondary)' }}>（{g.scope}）</span>
                            </div>
                          ))}
                        </section>
                      )}
                    </>
                  )}

                  {/* TAB: SIMPLE PROGRESS */}
                  {effectiveTab === 'progress' && (
                    <>
                      <section className="card" style={{ padding: 20, display: 'flex', flexDirection: 'column', gap: 6 }}>
                        <h3 style={{ margin: 0, fontSize: 14, fontWeight: 700 }}>当前概况</h3>
                        <p style={{ margin: 0, fontSize: 14, color: 'var(--fg-secondary)' }}>{detail.progress_summary}</p>
                      </section>

                      {detail.goals.length > 0 && (
                        <section className="card" style={{ padding: 20, display: 'flex', flexDirection: 'column', gap: 10 }}>
                          <h3 style={{ margin: 0, fontSize: 14, fontWeight: 700 }}>推进步骤</h3>
                          {detail.goals.map((g) => {
                            const gst = STATUS_META[g.status] || STATUS_META.active;
                            return (
                              <div
                                key={g.goal_id}
                                style={{
                                  borderRadius: 11,
                                  padding: 14,
                                  background: 'var(--bg-elevated)',
                                  display: 'flex',
                                  alignItems: 'flex-start',
                                  gap: 10,
                                }}
                              >
                                <span
                                  className={g.status === 'running' ? 'pulse-running' : ''}
                                  style={{
                                    width: 9,
                                    height: 9,
                                    borderRadius: '50%',
                                    background: gst.dot,
                                    marginTop: 7,
                                    flexShrink: 0,
                                  }}
                                />
                                <div style={{ minWidth: 0, flex: 1 }}>
                                  <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8, marginBottom: 2 }}>
                                    <span style={{ fontWeight: 600, fontSize: 14 }}>{g.objective}</span>
                                    <span className={`badge ${gst.cls}`} style={{ fontSize: 11, padding: '1px 7px' }}>
                                      {gst.label}
                                    </span>
                                  </div>
                                  {g.wait?.reason && (
                                    <div style={{ fontSize: 13, color: 'var(--warn)' }}>等待：{g.wait.reason}</div>
                                  )}
                                  {g.handoff?.verified_progress && (
                                    <div style={{ fontSize: 13, color: 'var(--fg-secondary)' }}>
                                      {Array.isArray(g.handoff.verified_progress)
                                        ? g.handoff.verified_progress.join('；')
                                        : g.handoff.verified_progress}
                                    </div>
                                  )}
                                </div>
                              </div>
                            );
                          })}
                        </section>
                      )}


                    </>
                  )}

                  {/* ADVANCED TAB: GOALS */}
                  {effectiveTab === 'goals' && (
                    <>
                      {detail.goals.length === 0 ? (
                        <div className="card" style={{ padding: 28, textAlign: 'center', color: 'var(--fg-muted)' }}>
                          暂无 Goal 执行节点。
                        </div>
                      ) : (
                        <>
                          <div className="card" style={{ overflow: 'hidden' }}>
                            <div style={{ padding: '10px 16px', background: 'var(--bg-elevated)', borderBottom: '1px solid var(--border-subtle)', fontSize: 12.5, fontWeight: 700 }}>
                              递归执行树（{detail.goals.length}）
                            </div>
                            {detail.goals.map((g) => {
                              const gst = STATUS_META[g.status] || STATUS_META.active;
                              const depth = g.parent_goal_id === 'root' ? 0 : 1;
                              const isSel = selectedGoal?.goal_id === g.goal_id;
                              return (
                                <div
                                  key={g.goal_id}
                                  onClick={() => setSelectedGoalId(g.goal_id)}
                                  style={{
                                    padding: '10px 16px',
                                    paddingLeft: 16 + depth * 22,
                                    display: 'flex',
                                    alignItems: 'center',
                                    gap: 8,
                                    cursor: 'pointer',
                                    borderBottom: '1px solid var(--border-subtle)',
                                    background: isSel ? 'var(--bg-selected)' : 'transparent',
                                  }}
                                >
                                  <span style={{ width: 8, height: 8, borderRadius: '50%', background: gst.dot, flexShrink: 0 }} />
                                  <span className="mono" style={{ fontSize: 12, fontWeight: 700, color: 'var(--ai)' }}>{g.goal_id}</span>
                                  <span style={{ fontSize: 13.5, flex: 1, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                                    {g.objective}
                                  </span>
                                  {g.backend && <span className="chip mono" style={{ fontSize: 11 }}>{g.backend}</span>}
                                  <span className={`badge ${gst.cls}`} style={{ fontSize: 11, padding: '1px 7px' }}>{gst.label}</span>
                                </div>
                              );
                            })}
                          </div>

                          {selectedGoal && (
                            <div className="card" style={{ padding: 18, display: 'flex', flexDirection: 'column', gap: 12, fontSize: 13 }}>
                              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                                <span className="mono" style={{ fontWeight: 700, color: 'var(--ai)' }}>{selectedGoal.goal_id}</span>
                                {selectedGoal.category && <span className="chip mono">category: {selectedGoal.category}</span>}
                                {(selectedGoal.observed_models || []).length > 0 && (
                                  <span className="chip mono">
                                    model: {(selectedGoal.observed_models || []).map((m) => m.model).filter(Boolean).join(' → ')}
                                  </span>
                                )}
                              </div>
                              <div style={{ fontWeight: 600, fontSize: 14.5 }}>{selectedGoal.objective}</div>
                              <div style={{ color: 'var(--fg-muted)', fontSize: 12.5 }}>完成标准：{selectedGoal.done_criteria}</div>

                              {selectedGoal.budget && (
                                <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                                  {Object.entries(selectedGoal.budget.limits || {}).map(([k, v]) => (
                                    <span key={k} className="chip mono">{k}: {v}</span>
                                  ))}
                                  {Object.entries(selectedGoal.budget.allowed || {}).map(([k, vals]) => (
                                    <span key={k} className="chip mono" style={{ color: 'var(--ai)' }}>
                                      {k}=[{vals.join(',')}]
                                    </span>
                                  ))}
                                </div>
                              )}

                              {selectedGoal.handoff && (
                                <div style={{ borderRadius: 10, padding: 12, background: 'var(--bg-elevated)', display: 'flex', flexDirection: 'column', gap: 4 }}>
                                  <div style={{ fontSize: 11.5, fontWeight: 700, color: 'var(--fg-muted)' }}>Shift Handoff</div>
                                  <div>
                                    <strong>进展：</strong>
                                    {Array.isArray(selectedGoal.handoff.verified_progress)
                                      ? selectedGoal.handoff.verified_progress.join('；')
                                      : selectedGoal.handoff.verified_progress}
                                  </div>
                                  {selectedGoal.handoff.next_step && (
                                    <div><strong>下一步：</strong>{selectedGoal.handoff.next_step}</div>
                                  )}
                                </div>
                              )}

                              {(selectedGoal.shifts || []).length > 0 && (
                                <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                                  <div style={{ fontSize: 11.5, fontWeight: 700, color: 'var(--fg-muted)' }}>Shift 轮换记录</div>
                                  {(selectedGoal.shifts || []).map((sh) => (
                                    <div
                                      key={sh.id}
                                      style={{
                                        borderRadius: 8,
                                        padding: '7px 10px',
                                        background: 'var(--bg-elevated)',
                                        display: 'flex',
                                        justifyContent: 'space-between',
                                        gap: 8,
                                        fontSize: 12,
                                      }}
                                    >
                                      <span className="mono">
                                        Shift #{sh.shift_seq} · {sh.backend || 'default'}
                                      </span>
                                      <span style={{ color: 'var(--fg-muted)' }}>
                                        {sh.rotation_reason || 'run'} · {sh.outcome || 'running'}
                                      </span>
                                    </div>
                                  ))}
                                </div>
                              )}
                            </div>
                          )}
                        </>
                      )}
                    </>
                  )}

                  {/* ADVANCED TAB: JUDGE */}
                  {effectiveTab === 'judge' && (
                    <>
                      {detail.judge_verdicts.length === 0 ? (
                        <div className="card" style={{ padding: 28, textAlign: 'center', color: 'var(--fg-muted)' }}>
                          暂无 Judge 核验记录。
                        </div>
                      ) : (
                        detail.judge_verdicts.map((v) => (
                          <div key={v.id} className="card" style={{ padding: 20, display: 'flex', flexDirection: 'column', gap: 12 }}>
                            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                              <span className={`badge ${v.decision === 'accept' ? 'badge-ok' : v.decision === 'reject' ? 'badge-warn' : 'badge-err'}`}>
                                Judge · {v.decision.toUpperCase()}
                              </span>
                              <span className="chip mono">gen {v.generation}</span>
                              {(v.shared_models || []).length === 0 ? (
                                <span className="badge badge-ok">{Icons.shield} 异构独立核验</span>
                              ) : (
                                <span className="badge badge-warn">同模型提醒：{(v.shared_models || []).join(', ')}</span>
                              )}
                            </div>
                            <p style={{ margin: 0, fontSize: 14 }}>{v.summary}</p>
                            {v.evidence?.coverage && v.evidence.coverage.length > 0 && (
                              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                                {v.evidence.coverage.map((c, idx) => (
                                  <div key={idx} style={{ borderRadius: 10, padding: 10, background: 'var(--bg-elevated)', fontSize: 12.5 }}>
                                    <div style={{ fontWeight: 600, color: c.satisfied ? 'var(--ok)' : 'var(--err)' }}>
                                      {c.satisfied ? '✓ 满足' : '✕ 未满足'} · <span className="mono">{c.version_id.slice(0, 8)}</span>
                                    </div>
                                    <div style={{ color: 'var(--fg-secondary)', marginTop: 4 }}>{c.evidence}</div>
                                  </div>
                                ))}
                              </div>
                            )}
                          </div>
                        ))
                      )}
                    </>
                  )}

                  {/* ADVANCED TAB: AUDIT */}
                  {effectiveTab === 'audit' && (
                    <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                      {detail.changes.map((c) => (
                        <div key={c.id} className="card" style={{ padding: 16, display: 'flex', flexDirection: 'column', gap: 8 }}>
                          <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 12.5 }}>
                            <strong>{summarizeChange(c.operations)}</strong>
                            <span style={{ color: 'var(--fg-muted)' }}>
                              {c.actor} · {fmtTime(c.committed_at || c.created_at)}
                            </span>
                          </div>
                          <pre className="mono" style={{ margin: 0, fontSize: 11.5, padding: 10, borderRadius: 8, background: 'var(--bg-elevated)', overflowX: 'auto' }}>
                            {JSON.stringify(c.operations, null, 2)}
                          </pre>
                        </div>
                      ))}
                      {detail.changes.length === 0 && (
                        <div className="card" style={{ padding: 28, textAlign: 'center', color: 'var(--fg-muted)' }}>
                          暂无变更记录。
                        </div>
                      )}
                    </div>
                  )}
                </div>
              </div>

              {stagingOps.length > 0 && (
                <div className="staging-bar">
                  <span style={{ fontSize: 13, fontWeight: 700, display: 'inline-flex', alignItems: 'center', gap: 8 }}>
                    <span style={{ width: 8, height: 8, borderRadius: '50%', background: 'var(--human)' }} />
                    已暂存 {stagingOps.length} 项修改（尚未生效）
                  </span>
                  <div style={{ display: 'flex', gap: 8 }}>
                    <button type="button" className="btn btn-sm btn-ghost" onClick={() => setStagingOps([])}>
                      撤销
                    </button>
                    <button type="button" className="btn btn-sm btn-human" onClick={() => setShowDiffModal(true)}>
                      核对并确认落库
                    </button>
                  </div>
                </div>
              )}
            </>
          )}
        </main>
      )}

      {/* Diff Confirmation Modal */}
      {showDiffModal && (
        <div className="modal-backdrop" onClick={() => setShowDiffModal(false)}>
          <div className="modal-panel" onClick={(e) => e.stopPropagation()}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
              <h3 style={{ margin: 0, fontSize: 16 }}>⚓ 确认本次需求修订</h3>
              <button type="button" className="btn btn-sm btn-ghost btn-icon" onClick={() => setShowDiffModal(false)}>
                {Icons.x}
              </button>
            </div>
            <div className="scroll-area" style={{ display: 'flex', flexDirection: 'column', gap: 8, maxHeight: 300 }}>
              {stagingOps.map((o) => (
                <div key={o.id} style={{ borderRadius: 10, padding: 12, background: 'var(--bg-elevated)', fontSize: 13 }}>
                  <div
                    style={{
                      fontSize: 12,
                      fontWeight: 700,
                      marginBottom: 4,
                      color: o.op === 'invalidate' ? 'var(--err)' : o.op === 'replace' ? 'var(--warn)' : 'var(--ok)',
                    }}
                  >
                    {o.op === 'append' ? '新增' : o.op === 'replace' ? '修改' : '移除'} ·{' '}
                    {FIELD_ORDER.find((f) => f.key === o.field)?.label}
                  </div>
                  {o.old_body && (
                    <div style={{ color: 'var(--err)', textDecoration: 'line-through', opacity: 0.7, marginBottom: 4 }}>
                      {o.old_body}
                    </div>
                  )}
                  {o.new_body && <div>{o.new_body}</div>}
                </div>
              ))}
            </div>
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
              <button type="button" className="btn" onClick={() => setShowDiffModal(false)}>
                继续编辑
              </button>
              <button type="button" className="btn btn-human" disabled={busy} onClick={commitStaged}>
                {Icons.check} 确认落库
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Human-Friendly History Modal */}
      {showHistoryModal && detail && (
        <div className="modal-backdrop" onClick={() => setShowHistoryModal(false)}>
          <div className="modal-panel" onClick={(e) => e.stopPropagation()}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
              <h3 style={{ margin: 0, fontSize: 16 }}>需求变更记录</h3>
              <button type="button" className="btn btn-sm btn-ghost btn-icon" onClick={() => setShowHistoryModal(false)}>
                {Icons.x}
              </button>
            </div>
            <div className="scroll-area" style={{ display: 'flex', flexDirection: 'column', gap: 8, maxHeight: 340 }}>
              {detail.changes.map((c) => (
                <div key={c.id} style={{ borderRadius: 11, padding: 12, background: 'var(--bg-elevated)' }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 12, color: 'var(--fg-muted)', marginBottom: 4 }}>
                    <span>{c.actor === 'web-user' ? '你' : c.actor}</span>
                    <span>{fmtTime(c.committed_at || c.created_at)}</span>
                  </div>
                  <div style={{ fontSize: 13.5, fontWeight: 600 }}>{summarizeChange(c.operations)}</div>
                </div>
              ))}
              {detail.changes.length === 0 && (
                <div style={{ textAlign: 'center', color: 'var(--fg-muted)', padding: 20 }}>暂无变更记录</div>
              )}
            </div>
          </div>
        </div>
      )}
    </>
  );
}
