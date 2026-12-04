import React, { useState } from 'react';
import { api } from '../api/client';
import {
  normalizePriority,
  PRIORITY_META,
  PRIORITY_ORDER,
  type FieldKey,
  type PriorityLevel,
  type ProposalItem,
} from '../types';
import { Icons } from './Icons';
import { useDraft, useDraftField } from '../useDraft';
import { DraftStatus } from './DraftStatus';

const FIELD_ORDER: Array<{ key: FieldKey; label: string }> = [
  { key: 'outcome', label: '目标' },
  { key: 'constraint', label: '约束' },
  { key: 'advice', label: '建议' },
  { key: 'context', label: '背景' },
];

const FIELD_LABELS: Record<string, string> = {
  outcome: '目标',
  constraint: '约束',
  advice: '建议',
  context: '背景',
};

const OP_LABELS: Record<string, string> = {
  create: '创建需求',
  append: '新增条目',
  replace: '修改条目',
  invalidate: '移除条目',
  title: '修改标题',
  priority: '调整优先级',
  reply: '回复问题',
  resolve_question: '标记问题已解决',
  pause: '暂停推进',
  resume: '恢复推进',
  cancel: '取消需求',
  accept: '验收通过',
  request_changes: '退回修改',
  grant: '授予权限',
  revoke: '撤销权限',
};

interface Props {
  proposal: ProposalItem;
  onCommitted: (result: Record<string, any>) => void;
  onDiscarded: (changeId: string) => void;
  onOpenRequest?: (requestId: string) => void;
  onToast: (msg: string) => void;
}

export function ProposalCard({
  proposal,
  onCommitted,
  onDiscarded,
  onOpenRequest,
  onToast,
}: Props) {
  if (proposal.status === 'committed') {
    return (
      <div
        style={{
          borderRadius: 11,
          padding: '10px 14px',
          marginTop: 10,
          background: 'var(--ok-soft)',
          color: 'var(--ok)',
          fontSize: 12.5,
          fontWeight: 600,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 8,
        }}
      >
        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
          {Icons.check} 已确认锚定
        </span>
        {proposal.request_id && onOpenRequest && (
          <button
            className="btn-ghost"
            style={{
              border: 0,
              background: 'transparent',
              color: 'var(--ok)',
              textDecoration: 'underline',
              cursor: 'pointer',
              fontWeight: 600,
              fontSize: 12.5,
            }}
            onClick={() => onOpenRequest(proposal.request_id!)}
          >
            查看需求
          </button>
        )}
      </div>
    );
  }

  if (proposal.status === 'discarded') {
    return (
      <div
        style={{
          borderRadius: 10,
          padding: '8px 12px',
          marginTop: 8,
          background: 'var(--bg-elevated)',
          color: 'var(--fg-muted)',
          fontSize: 12.5,
        }}
      >
        已取消该提案
      </div>
    );
  }

  return (
    <PendingProposalCard
      proposal={proposal}
      onCommitted={onCommitted}
      onDiscarded={onDiscarded}
      onToast={onToast}
    />
  );
}

function PendingProposalCard({
  proposal,
  onCommitted,
  onDiscarded,
  onToast,
}: Props) {
  const isCreate = proposal.operations[0]?.op === 'create';
  const [busy, setBusy] = useState(false);
  const raw = (isCreate ? proposal.operations[0]?.fields : {}) || {};
  const draft = useDraft(`proposal:${proposal.id}`, {
    dirty: false,
    createTitle: isCreate ? String(proposal.operations[0]?.title || '') : '',
    createPriority: isCreate
      ? normalizePriority(proposal.operations[0]?.priority)
      : ('medium' as PriorityLevel),
    createFields: {
      outcome: [...(raw.outcome || [])],
      constraint: [...(raw.constraint || [])],
      advice: [...(raw.advice || [])],
      context: [...(raw.context || [])],
    } as Record<FieldKey, string[]>,
    editedOps: proposal.operations.map((o) => ({ ...o })),
  });
  const [dirty, setDirty] = useDraftField(draft, 'dirty');
  const [createTitle, setCreateTitle] = useDraftField(draft, 'createTitle');
  const [createPriority, setCreatePriority] = useDraftField(draft, 'createPriority');
  const [createFields, setCreateFields] = useDraftField(draft, 'createFields');
  const [editedOps, setEditedOps] = useDraftField(draft, 'editedOps');

  async function handleCommit() {
    setBusy(true);
    try {
      let overrideOps: Array<Record<string, any>> | undefined;
      if (dirty) {
        if (isCreate) {
          const cleanFields: Record<string, string[]> = {};
          for (const { key } of FIELD_ORDER) {
            const vals = createFields[key].map((v) => v.trim()).filter(Boolean);
            if (vals.length) cleanFields[key] = vals;
          }
          if (!createTitle.trim() || !(cleanFields.outcome && cleanFields.outcome.length)) {
            onToast('请保留标题和至少一条目标');
            setBusy(false);
            return;
          }
          overrideOps = [
            {
              op: 'create',
              title: createTitle.trim(),
              priority: normalizePriority(createPriority),
              fields: cleanFields,
            },
          ];
        } else {
          overrideOps = editedOps;
        }
      }
      const res = await api.commitChange(
        proposal.id,
        overrideOps ? { override_operations: overrideOps } : undefined
      );
      draft.clearIfUnchanged(draft.value);
      onToast('⚓ 已确认锚定');
      onCommitted(res);
    } catch (err: any) {
      onToast(`提交失败：${err?.message || err}`);
    } finally {
      setBusy(false);
    }
  }

  async function handleDiscard() {
    setBusy(true);
    try {
      await api.discardChange(proposal.id);
      draft.clearIfUnchanged(draft.value);
      onToast('已取消该提案');
      onDiscarded(proposal.id);
    } catch (err: any) {
      onToast(`取消失败：${err?.message || err}`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div
      style={{
        borderRadius: 14,
        padding: 14,
        marginTop: 10,
        background: 'var(--bg-canvas)',
        border: '1px solid var(--human-border)',
        display: 'flex',
        flexDirection: 'column',
        gap: 12,
      }}
    >
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
        <span className="badge badge-human">
          ⚓ {isCreate ? '新建需求确认卡' : '待你确认'}
        </span>
        <span style={{ fontSize: 12, color: 'var(--fg-muted)' }}>可直接微调后锚定</span>
      </div>

      <DraftStatus active={draft.hasDraft} saved={draft.saved} />
      {isCreate ? (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
          <div>
            <div style={{ fontSize: 12, fontWeight: 600, color: 'var(--fg-muted)', marginBottom: 4 }}>
              标题
            </div>
            <input
              className="input"
              style={{ fontWeight: 600, padding: '7px 10px' }}
              value={createTitle}
              onChange={(e) => {
                setCreateTitle(e.target.value);
                setDirty(true);
              }}
            />
          </div>
          <div>
            <div style={{ fontSize: 12, fontWeight: 600, color: 'var(--fg-muted)', marginBottom: 4 }}>
              优先级
            </div>
            <div className="seg">
              {PRIORITY_ORDER.map((lvl) => (
                <button
                  key={lvl}
                  type="button"
                  className={normalizePriority(createPriority) === lvl ? 'active' : ''}
                  onClick={() => {
                    setCreatePriority(lvl);
                    setDirty(true);
                  }}
                >
                  {PRIORITY_META[lvl].label}
                </button>
              ))}
            </div>
          </div>
          {FIELD_ORDER.filter(
            ({ key }) => createFields[key].length > 0 || key === 'outcome' || key === 'constraint'
          ).map(({ key, label }) => (
            <div key={key} style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                <span style={{ fontSize: 12, fontWeight: 600, color: 'var(--fg-muted)' }}>{label}</span>
                <button
                  type="button"
                  style={{
                    border: 0,
                    background: 'transparent',
                    color: 'var(--ai)',
                    fontSize: 12,
                    fontWeight: 600,
                    cursor: 'pointer',
                  }}
                  onClick={() => {
                    setCreateFields((prev) => ({ ...prev, [key]: [...prev[key], ''] }));
                    setDirty(true);
                  }}
                >
                  + 新增
                </button>
              </div>
              {createFields[key].map((txt, idx) => (
                <div key={idx} style={{ display: 'flex', alignItems: 'flex-start', gap: 6 }}>
                  <textarea
                    rows={2}
                    className="textarea"
                    style={{ padding: '7px 10px', fontSize: 13 }}
                    value={txt}
                    onChange={(e) => {
                      const val = e.target.value;
                      setCreateFields((prev) => {
                        const next = [...prev[key]];
                        next[idx] = val;
                        return { ...prev, [key]: next };
                      });
                      setDirty(true);
                    }}
                  />
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost btn-icon"
                    title="移除"
                    onClick={() => {
                      setCreateFields((prev) => ({
                        ...prev,
                        [key]: prev[key].filter((_, i) => i !== idx),
                      }));
                      setDirty(true);
                    }}
                  >
                    {Icons.x}
                  </button>
                </div>
              ))}
            </div>
          ))}
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          {proposal.request_title && (
            <div style={{ fontSize: 13, fontWeight: 600 }}>{proposal.request_title}</div>
          )}
          {proposal.enriched_operations.map((eop, idx) => {
            const op = editedOps[idx] || eop;
            const kind = String(op.op || '');
            const fieldLbl = op.field ? FIELD_LABELS[op.field] || op.field : '';
            const editableKey =
              kind === 'replace' || kind === 'append' || kind === 'reply'
                ? 'body'
                : kind === 'title'
                  ? 'title'
                  : kind === 'request_changes'
                    ? 'feedback'
                    : kind === 'pause' || kind === 'resume' || kind === 'cancel' || kind === 'resolve_question'
                      ? 'reason'
                      : null;

            return (
              <div
                key={idx}
                style={{
                  borderRadius: 10,
                  padding: 10,
                  background: 'var(--bg-surface)',
                  border: '1px solid var(--border-subtle)',
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 6,
                }}
              >
                <div style={{ fontSize: 12, fontWeight: 600, color: 'var(--fg-muted)' }}>
                  {OP_LABELS[kind] || kind}
                  {fieldLbl ? ` · ${fieldLbl}` : ''}
                </div>
                {eop.question_body && (
                  <div style={{ fontSize: 12.5, color: 'var(--fg-secondary)' }}>
                    原问题：{eop.question_body}
                  </div>
                )}
                {eop.old_body && (
                  <div
                    style={{
                      fontSize: 12.5,
                      color: 'var(--err)',
                      textDecoration: 'line-through',
                      opacity: 0.72,
                    }}
                  >
                    {eop.old_body}
                  </div>
                )}
                {editableKey ? (
                  <textarea
                    rows={2}
                    className="textarea"
                    style={{ padding: '7px 10px', fontSize: 13 }}
                    value={String(op[editableKey] ?? '')}
                    onChange={(e) => {
                      const val = e.target.value;
                      setEditedOps((prev) =>
                        prev.map((item, i) => (i === idx ? { ...item, [editableKey]: val } : item))
                      );
                      setDirty(true);
                    }}
                  />
                ) : kind === 'priority' ? (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                    {eop.old_priority && (
                      <div style={{ fontSize: 12.5, color: 'var(--fg-muted)' }}>
                        当前优先级：{PRIORITY_META[normalizePriority(eop.old_priority)].label}
                      </div>
                    )}
                    <div className="seg">
                      {PRIORITY_ORDER.map((lvl) => (
                        <button
                          key={lvl}
                          type="button"
                          className={normalizePriority(op.priority) === lvl ? 'active' : ''}
                          onClick={() => {
                            setEditedOps((prev) =>
                              prev.map((item, i) => (i === idx ? { ...item, priority: lvl } : item))
                            );
                            setDirty(true);
                          }}
                        >
                          {PRIORITY_META[lvl].label}
                        </button>
                      ))}
                    </div>
                  </div>
                ) : kind === 'grant' ? (
                  <div style={{ fontSize: 13 }}>
                    {op.action} · {op.target}（{op.scope}）
                  </div>
                ) : kind === 'accept' ? (
                  <div style={{ fontSize: 13, color: 'var(--ok)' }}>接受当前已验证的交付并结项</div>
                ) : null}
              </div>
            );
          })}
        </div>
      )}

      <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
        <button type="button" className="btn btn-sm btn-ghost" disabled={busy} onClick={handleDiscard}>
          取消
        </button>
        <button type="button" className="btn btn-sm btn-human" disabled={busy} onClick={handleCommit}>
          {Icons.check} {isCreate ? '确认创建并锚定' : '确认锚定'}
        </button>
      </div>
    </div>
  );
}
