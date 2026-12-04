import React, { useEffect, useMemo, useRef, useState } from 'react';
import XMarkdown from '@ant-design/x-markdown';
import { api } from '../api/client';
import {
  normalizePriority,
  PRIORITY_META,
  type HandledInboxItem,
  type InboxPayload,
  type QuestionItem,
  type RequestSummary,
} from '../types';
import { formatAbsolute, formatRelative, toMillis } from '../time';
import { Icons } from './Icons';
import { ProposalCard } from './ProposalCard';
import { AcceptanceButton } from './AcceptanceButton';
import { ConfirmDialog } from './ConfirmDialog';
import { Artifacts } from './Artifacts';
import { useDraft } from '../useDraft';
import { DraftStatus } from './DraftStatus';

type PendingEntry =
  | { kind: 'question'; ts: number | null; question: QuestionItem }
  | { kind: 'notification'; ts: number | null; notification: InboxPayload['notifications'][number] }
  | { kind: 'acceptance'; ts: number | null; acceptance: InboxPayload['acceptances'][number] };

function useNow(intervalMs = 30_000) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), intervalMs);
    return () => window.clearInterval(timer);
  }, [intervalMs]);
  return now;
}

function TimeAgo({ ts, now }: { ts: number | null; now: number }) {
  if (ts == null || !Number.isFinite(ts) || ts <= 0) return null;
  return (
    <time className="time-ago" dateTime={new Date(ts).toISOString()} title={formatAbsolute(ts)}>
      {formatRelative(ts, now)}
    </time>
  );
}

function dimKeyOf(item: PendingEntry): string {
  if (item.kind === 'question') return `q:${item.question.id}`;
  if (item.kind === 'notification') return `n:${item.notification.id}`;
  return `acc:${item.acceptance.request.id}:${item.acceptance.request.generation}`;
}

function DimToggle({ dimmed, onToggle }: { dimmed: boolean; onToggle: () => void }) {
  return (
    <button
      type="button"
      className={`dim-toggle ${dimmed ? 'is-dimmed' : ''}`}
      aria-pressed={dimmed}
      title={dimmed ? '恢复为正常显示' : '拉灰：暂时不关注（不影响排序与数量）'}
      onClick={(event) => {
        event.stopPropagation();
        onToggle();
      }}
      onKeyDown={(event) => event.stopPropagation()}
    >
      {dimmed ? '恢复' : '拉灰'}
    </button>
  );
}

interface Props {
  inbox: InboxPayload | null;
  requests: RequestSummary[];
  handledItems?: HandledInboxItem[];
  onRecordHandled?: (item: Omit<HandledInboxItem, 'ts'>) => void;
  activeChatContext?: { requestId?: string | null; questionId?: string | null; kind?: string } | null;
  onNewRequest: () => void;
  onBrowseRequests: () => void;
  onRefresh: () => void;
  onOpenRequest: (requestId: string) => void;
  onDiscussQuestion: (requestId: string, questionId: string, requestTitle: string, body: string) => void;
  onDiscussAcceptanceFeedback: (requestId: string, requestTitle: string) => void;
  onToast: (msg: string) => void;
}

function latestAcceptanceArtifacts(
  artifacts: InboxPayload['acceptances'][number]['artifacts'],
  latestVerdict: InboxPayload['acceptances'][number]['latest_verdict']
) {
  if (!latestVerdict) return artifacts || [];
  const rawList: Array<{ path?: string; desc?: string }> =
    latestVerdict.artifacts && latestVerdict.artifacts.length > 0
      ? latestVerdict.artifacts
      : (latestVerdict.evidence?.artifacts || []).map((p) => ({ path: p }));
  if (rawList.length === 0) return artifacts || [];
  const byPath = new Map((artifacts || []).map((a) => [a.path, a]));
  const out: InboxPayload['acceptances'][number]['artifacts'] = [];
  const seen = new Set<string>();
  for (const item of rawList) {
    const p = typeof item === 'string' ? item : item?.path;
    if (!p || seen.has(p)) continue;
    seen.add(p);
    const known = byPath.get(p);
    if (known) {
      out.push({ ...known, desc: (typeof item === 'object' && item?.desc) || known.desc });
    }
  }
  return out.length > 0 ? out : artifacts || [];
}

export function InboxView({
  inbox,
  requests,
  handledItems = [],
  onRecordHandled,
  activeChatContext,
  onNewRequest,
  onBrowseRequests,
  onRefresh,
  onOpenRequest,
  onDiscussQuestion,
  onDiscussAcceptanceFeedback,
  onToast,
}: Props) {
  const replySelection = useDraft<string | null>('reply-selection', null);
  const quickReplyId = replySelection.value;
  const setQuickReplyId = replySelection.set;
  const replyDraft = useDraft(`reply:${quickReplyId}`, '');
  const quickReplyText = replyDraft.value;
  const setQuickReplyText = replyDraft.set;
  const [busyId, setBusyId] = useState<string | null>(null);
  const [pendingReplyConfirm, setPendingReplyConfirm] = useState<
    | {
        kind: 'question';
        requestId: string;
        questionId: string;
        revision: number;
        requestTitle?: string;
        questionBody: string;
        text: string;
      }
    | {
        kind: 'notif';
        notifId: string;
        notifMessage: string;
        text: string;
      }
    | null
  >(null);
  const [confirmError, setConfirmError] = useState<string | null>(null);
  const [expandedIds, setExpandedIds] = useState<Record<string, boolean>>({});
  const [handledOpen, setHandledOpen] = useState(false);
  const [serverHandled, setServerHandled] = useState<HandledInboxItem[]>([]);
  const now = useNow();
  const serverDimmedJson = useMemo(() => JSON.stringify(inbox?.dimmed || {}), [inbox]);
  const [dimmedMap, setDimmedMap] = useState<Record<string, number>>(() => inbox?.dimmed || {});
  const pendingDimRef = useRef<Set<string>>(new Set());

  useEffect(() => {
    if (pendingDimRef.current.size > 0) return;
    setDimmedMap(JSON.parse(serverDimmedJson) as Record<string, number>);
  }, [serverDimmedJson]);

  // One-time migration from the earlier browser-local version of this toggle.
  useEffect(() => {
    let keys: string[] = [];
    try {
      const raw = localStorage.getItem('ancor.dimmedInbox.v1');
      if (!raw) return;
      localStorage.removeItem('ancor.dimmedInbox.v1');
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        keys = Object.keys(parsed).filter(
          (key) => parsed[key] && (key.startsWith('q:') || key.startsWith('n:') || key.startsWith('acc:'))
        );
      }
    } catch {
      return;
    }
    for (const key of keys) api.setInboxDimmed(key, true).catch(() => undefined);
  }, []);

  async function toggleDimmed(key: string) {
    const nextDimmed = dimmedMap[key] === undefined;
    setDimmedMap((prev) => {
      const next = { ...prev };
      if (nextDimmed) next[key] = Date.now();
      else delete next[key];
      return next;
    });
    pendingDimRef.current.add(key);
    try {
      const res = await api.setInboxDimmed(key, nextDimmed);
      setDimmedMap((prev) => {
        const merged = { ...res.items };
        for (const pending of pendingDimRef.current) {
          if (prev[pending] !== undefined) merged[pending] = prev[pending];
          else delete merged[pending];
        }
        return merged;
      });
    } catch (err: any) {
      setDimmedMap((prev) => {
        const next = { ...prev };
        if (nextDimmed) delete next[key];
        else next[key] = Date.now();
        return next;
      });
      onToast(`拉灰状态保存失败：${err?.message || err}`);
    } finally {
      pendingDimRef.current.delete(key);
    }
  }

  // Hydrate historical handled actions (request_changes, accept, resolved questions) from backend change history
  const reqIdsKey = useMemo(() => requests.slice(0, 12).map((r) => `${r.id}:${r.generation}:${r.status}`).join(','), [requests]);
  useEffect(() => {
    if (!requests.length) {
      setServerHandled([]);
      return;
    }
    let cancelled = false;
    Promise.all(
      requests.slice(0, 12).map((r) => api.getRequest(r.id).catch(() => null))
    ).then((details) => {
      if (cancelled) return;
      const items: HandledInboxItem[] = [];
      for (const d of details) {
        if (!d) continue;
        const reqTitle = d.request.title;
        const reqId = d.request.id;
        for (const c of d.changes || []) {
          const ts = (c.committed_at || c.created_at || 0) * 1000;
          const ops = c.operations || [];
          const feedbackOp = ops.find((o) => o.op === 'request_changes');
          const acceptOp = ops.find((o) => o.op === 'accept');
          const replyOp = ops.find((o) => o.op === 'reply' || o.op === 'resolve_question');
          if (feedbackOp) {
            items.push({
              id: `change:${c.id}`,
              tag: '已反馈',
              title: reqTitle,
              detail: feedbackOp.feedback || '已提交修改意见',
              requestId: reqId,
              ts,
            });
          } else if (acceptOp) {
            items.push({
              id: `change:${c.id}`,
              tag: '已验收',
              title: reqTitle,
              detail: '已确认验收并结项',
              requestId: reqId,
              ts,
            });
          } else if (replyOp) {
            items.push({
              id: `change:${c.id}`,
              tag: '已回复',
              title: reqTitle,
              detail: replyOp.body || replyOp.reason || '已回复待确认问题',
              requestId: reqId,
              questionId: replyOp.question_id || null,
              ts,
            });
          }
        }
      }
      items.sort((a, b) => b.ts - a.ts);
      setServerHandled(items.slice(0, 30));
    });
    return () => {
      cancelled = true;
    };
  }, [reqIdsKey]);

  function isExpanded(key: string): boolean {
    return Boolean(expandedIds[key]) || quickReplyId === key;
  }

  function toggleExpand(key: string) {
    setExpandedIds((prev) => ({ ...prev, [key]: !prev[key] }));
  }

  const proposals = inbox?.proposals || [];
  const allQuestions = inbox?.questions || [];
  const questions = allQuestions.filter((q) => (q.replies || []).length === 0);
  const handledQuestions = allQuestions.filter((q) => (q.replies || []).length > 0);
  const acceptances = inbox?.acceptances || [];
  const notifications = inbox?.notifications || [];
  const total = proposals.length + questions.length + acceptances.length + notifications.length;
  const pendingItems: PendingEntry[] = [
    ...questions.map((q) => ({ kind: 'question' as const, ts: toMillis(q.created_at), question: q })),
    ...notifications.map((n) => ({ kind: 'notification' as const, ts: toMillis(n.queued_at), notification: n })),
    ...acceptances.map((a) => ({
      kind: 'acceptance' as const,
      ts: toMillis(a.latest_verdict?.created_at),
      acceptance: a,
    })),
  ].sort((a, b) => (b.ts ?? -Infinity) - (a.ts ?? -Infinity));
  const dimmedCount = pendingItems.reduce((count, item) => count + (dimmedMap[dimKeyOf(item)] ? 1 : 0), 0);
  const activeCount = requests.filter((r) => r.status === 'active' || r.status === 'pending').length;
  const pausedCount = requests.filter((r) => r.status === 'paused').length;
  const emptyTitle = activeCount > 0 ? '当前无需你处理'
    : pausedCount > 0 ? '当前需求均已暂停' : '当前暂无进行中的需求';
  const emptyDescription = activeCount > 0
    ? `有 ${activeCount} 项进行中的需求，暂时无需你处理。你可以在“需求”中查看进度。`
    : pausedCount > 0 ? '没有待处理事项。你可以恢复已暂停的需求，或创建新需求。'
    : '没有待处理事项。你可以创建新需求，历史需求与交付成果可在“需求”中查看。';

  const allHandled = useMemo(() => {
    const qIdsFromServer = new Set(handledQuestions.map((q) => q.id));
    const seenIds = new Set<string>();
    const list: Array<{
      id: string;
      tag: string;
      title: string;
      questionBody?: string;
      replies?: Array<{ id: string; body: string }>;
      detail?: string;
      requestId?: string | null;
      ts: number;
    }> = [];

    for (const q of handledQuestions) {
      const lastTs = (q.replies?.[q.replies.length - 1]?.created_at || q.created_at || 0) * 1000;
      const id = `q:${q.id}`;
      seenIds.add(id);
      list.push({
        id,
        tag: '已回复',
        title: q.request_title || '需求澄清',
        questionBody: q.body,
        replies: q.replies || [],
        requestId: q.request_id,
        ts: lastTs,
      });
    }
    for (const item of [...serverHandled, ...handledItems]) {
      if (item.questionId && qIdsFromServer.has(item.questionId)) continue;
      if (seenIds.has(item.id)) continue;
      // Avoid duplicating local accept/reqchg when server change already has same tag+requestId+detail
      const dup = list.some(
        (x) => x.requestId === item.requestId && x.tag === item.tag && x.detail === item.detail
      );
      if (dup) continue;
      seenIds.add(item.id);
      list.push({
        id: item.id,
        tag: item.tag,
        title: item.title,
        detail: item.detail,
        requestId: item.requestId,
        ts: item.ts,
      });
    }
    return list.sort((a, b) => b.ts - a.ts);
  }, [handledItems, handledQuestions, serverHandled]);

  function requestQuickQuestionConfirm(
    requestId: string,
    questionId: string,
    revision: number,
    questionBody: string,
    requestTitle?: string
  ) {
    const text = quickReplyText.trim();
    if (!text) return;
    setConfirmError(null);
    setPendingReplyConfirm({
      kind: 'question',
      requestId,
      questionId,
      revision,
      requestTitle,
      questionBody,
      text,
    });
  }

  function requestQuickNotifConfirm(notifId: string, notifMessage: string) {
    const text = quickReplyText.trim();
    if (!text) return;
    setConfirmError(null);
    setPendingReplyConfirm({
      kind: 'notif',
      notifId,
      notifMessage,
      text,
    });
  }

  async function confirmPendingReply() {
    if (!pendingReplyConfirm) return;
    setConfirmError(null);
    if (pendingReplyConfirm.kind === 'question') {
      const { requestId, questionId, revision, requestTitle, text } = pendingReplyConfirm;
      setBusyId(questionId);
      try {
        const prop = await api.proposeChange({
          request_id: requestId,
          input: text,
          operations: [
            { op: 'reply', question_id: questionId, revision, body: text },
            { op: 'resolve_question', question_id: questionId, revision, reason: text },
          ],
        });
        await api.commitChange(prop.id);
        onRecordHandled?.({
          id: `q:${questionId}`,
          tag: '已回复',
          title: requestTitle || '需求澄清',
          detail: text,
          requestId,
          questionId,
        });
        if (replyDraft.clearIfUnchanged(quickReplyText)) replySelection.clearIfUnchanged(questionId);
        setPendingReplyConfirm(null);
        onToast('已提交回复，任务将继续推进');
        onRefresh();
      } catch (err: any) {
        setConfirmError(`回复失败：${err?.message || err}`);
      } finally {
        setBusyId(null);
      }
      return;
    }

    const { notifId, text } = pendingReplyConfirm;
    setBusyId(notifId);
    try {
      await api.respondNotification(notifId, text);
      onRecordHandled?.({
        id: `notif:${notifId}`,
        tag: '已回复',
        title: '通知回复',
        detail: text,
      });
      if (replyDraft.clearIfUnchanged(quickReplyText)) replySelection.clearIfUnchanged(notifId);
      setPendingReplyConfirm(null);
      onToast('已提交回复');
      onRefresh();
    } catch (err: any) {
      setConfirmError(`回复失败：${err?.message || err}`);
    } finally {
      setBusyId(null);
    }
  }

  return (
    <div className="page-pad scroll-area">
      <div className="page-inner">
        <div>
          <h1 style={{ fontSize: 20, fontWeight: 700, margin: 0, letterSpacing: '-0.015em' }}>待你处理</h1>
          <p style={{ fontSize: 13, color: 'var(--fg-muted)', margin: '4px 0 0' }}>
            {!inbox ? '正在加载待办…' : total > 0
              ? `有 ${total} 件待办需要你处理，点击条目展开详情。`
              : activeCount > 0 ? `有 ${activeCount} 项进行中的需求，暂时无需你处理。` : '当前没有需要你处理的事项。'}
          </p>
        </div>

        {inbox && total === 0 && (
          <div className="card" style={{ padding: '42px 24px', textAlign: 'center', display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 10 }}>
            <div style={{ width: 44, height: 44, borderRadius: 14, background: 'var(--ok-soft)', color: 'var(--ok)', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
              {activeCount > 0 ? Icons.check : Icons.reqs}
            </div>
            <div style={{ fontSize: 16, fontWeight: 700 }}>{emptyTitle}</div>
            <p style={{ fontSize: 13.5, color: 'var(--fg-muted)', margin: 0, maxWidth: 340 }}>
              {emptyDescription}
            </p>
            <div style={{ display: 'flex', gap: 8, marginTop: 6, flexWrap: 'wrap', justifyContent: 'center' }}>
              {activeCount === 0 && <button type="button" className="btn btn-human" onClick={onNewRequest}>{Icons.plus} 新建需求</button>}
              {requests.length > 0 && <button type="button" className="btn" onClick={onBrowseRequests}>查看需求</button>}
            </div>
          </div>
        )}

        {proposals.length > 0 && (
          <section style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            <h2 style={{ fontSize: 12.5, fontWeight: 700, color: 'var(--fg-muted)', margin: 0 }}>待确认提案</h2>
            {proposals.map((p) => {
              const open = isExpanded(`prop:${p.id}`);
              return (
                <div key={p.id} className="card disclosure-card">
                  <div
                    className="disclosure-row"
                    role="button"
                    tabIndex={0}
                    aria-expanded={open}
                    onClick={() => toggleExpand(`prop:${p.id}`)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' || e.key === ' ') {
                        e.preventDefault();
                        toggleExpand(`prop:${p.id}`);
                      }
                    }}
                  >
                    <div className="disclosure-summary">
                      <span className="badge badge-human">{p.kind === 'create' ? '新建提案' : '修订提案'}</span>
                      {(() => {
                        const pm = PRIORITY_META[normalizePriority(p.request_priority)];
                        return (
                          <span className={`badge ${pm.cls}`} style={{ fontSize: 11, padding: '1px 7px', flexShrink: 0 }}>
                            {pm.label}
                          </span>
                        );
                      })()}
                      <span className="disclosure-title">{p.request_title || '未命名需求'}</span>
                    </div>
                    <span className={`disclosure-chevron ${open ? 'open' : ''}`} aria-hidden="true">▾</span>
                  </div>
                  {open && (
                    <div className="disclosure-body" style={{ paddingTop: 0 }}>
                      <ProposalCard
                        proposal={p}
                        onCommitted={(res) => {
                          onRecordHandled?.({
                            id: `prop:${p.id}`,
                            tag: '已确认提案',
                            title: p.request_title || '需求提案',
                            requestId: typeof res?.request_id === 'string' ? res.request_id : p.request_id,
                          });
                          onRefresh();
                        }}
                        onDiscarded={() => onRefresh()}
                        onOpenRequest={onOpenRequest}
                        onToast={onToast}
                      />
                    </div>
                  )}
                </div>
              );
            })}
          </section>
        )}

        {pendingItems.length > 0 && (
          <section style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            <h2 style={{ fontSize: 12.5, fontWeight: 700, color: 'var(--fg-muted)', margin: 0 }}>
              待办事项（{pendingItems.length}）
              {dimmedCount > 0 && (
                <span style={{ fontWeight: 400, marginLeft: 6 }}>· 已拉灰 {dimmedCount}</span>
              )}
            </h2>
            {pendingItems.map((item) => {
              if (item.kind === 'question') {
                const q = item.question;
                const open = isExpanded(q.id);
                const isChatting = activeChatContext?.questionId === q.id;
                const dimKey = dimKeyOf(item);
                const dimmed = Boolean(dimmedMap[dimKey]);
                return (
                  <div key={`q:${q.id}`} className={`card disclosure-card ${dimmed ? 'is-dimmed' : ''} ${isChatting ? 'chat-focus-ring' : ''}`}>
                    <div
                      className="disclosure-row"
                      role="button"
                      tabIndex={0}
                      aria-expanded={open}
                      onClick={() => toggleExpand(q.id)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' || e.key === ' ') {
                          e.preventDefault();
                          toggleExpand(q.id);
                        }
                      }}
                    >
                      <div className="disclosure-summary">
                        <span className="badge badge-warn">待处理</span>
                        {(() => {
                          const pm = PRIORITY_META[normalizePriority(q.request_priority)];
                          return (
                            <span className={`badge ${pm.cls}`} style={{ fontSize: 11, padding: '1px 7px', flexShrink: 0 }}>
                              {pm.label}
                            </span>
                          );
                        })()}
                        {isChatting && <span className="badge badge-ai" style={{ fontSize: 11, padding: '1px 6px' }}>对话中</span>}
                        <span className="disclosure-title">{q.request_title || '需求澄清'}</span>
                      </div>
                      <div className="disclosure-right">
                        <DimToggle dimmed={dimmed} onToggle={() => toggleDimmed(dimKey)} />
                        <TimeAgo ts={item.ts} now={now} />
                        <span className={`disclosure-chevron ${open ? 'open' : ''}`} aria-hidden="true">▾</span>
                      </div>
                    </div>

                    {open && (
                      <div className="disclosure-body">
                        <div className="md-body">
                          <XMarkdown content={q.body} />
                        </div>
                        {quickReplyId === q.id ? (
                          <div style={{ background: 'var(--bg-elevated)', borderRadius: 11, padding: 12, display: 'flex', flexDirection: 'column', gap: 8 }}>
                            <input
                              className="input"
                              style={{ background: 'var(--bg-surface)' }}
                              placeholder="输入简短答复…"
                              value={quickReplyText}
                              onChange={(e) => setQuickReplyText(e.target.value)}
                              onKeyDown={(e) => {
                                if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                                  requestQuickQuestionConfirm(q.request_id, q.id, q.revision, q.body, q.request_title);
                                }
                              }}
                            />
                            <DraftStatus active={!!quickReplyText} saved={replyDraft.saved} />
                            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
                              <button type="button" className="btn btn-sm btn-ghost" onClick={() => setQuickReplyId(null)}>
                                取消
                              </button>
                              <button
                                type="button"
                                className="btn btn-sm btn-human"
                                disabled={busyId === q.id || !quickReplyText.trim()}
                                onClick={() => requestQuickQuestionConfirm(q.request_id, q.id, q.revision, q.body, q.request_title)}
                              >
                                提交并解决
                              </button>
                            </div>
                          </div>
                        ) : (
                          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, flexWrap: 'wrap', paddingTop: 4 }}>
                            <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                              <button
                                type="button"
                                className="btn btn-sm btn-ghost"
                                style={{ color: 'var(--fg-muted)' }}
                                onClick={() => setQuickReplyId(q.id)}
                              >
                                直接简短回复
                              </button>
                              <button
                                type="button"
                                className="btn btn-sm btn-ghost"
                                style={{ color: 'var(--fg-muted)' }}
                                onClick={() => onOpenRequest(q.request_id)}
                              >
                                查看需求
                              </button>
                            </div>
                            <button
                              type="button"
                              className="btn btn-sm btn-human"
                              onClick={() => onDiscussQuestion(q.request_id, q.id, q.request_title || '需求澄清', q.body)}
                            >
                              {Icons.spark} 和 AI 讨论并回复
                            </button>
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                );
              }

              if (item.kind === 'acceptance') {
                const { request, latest_verdict, artifacts } = item.acceptance;
                const open = isExpanded(`acc:${request.id}`);
                const isChatting = activeChatContext?.requestId === request.id && activeChatContext?.kind === 'request_changes';
                const shownArtifacts = latestAcceptanceArtifacts(artifacts, latest_verdict);
                const dimKey = dimKeyOf(item);
                const dimmed = Boolean(dimmedMap[dimKey]);
                return (
                  <div key={`acc:${request.id}`} className={`card disclosure-card ${dimmed ? 'is-dimmed' : ''} ${isChatting ? 'chat-focus-ring' : ''}`}>
                    <div
                      className="disclosure-row"
                      role="button"
                      tabIndex={0}
                      aria-expanded={open}
                      onClick={() => toggleExpand(`acc:${request.id}`)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' || e.key === ' ') {
                          e.preventDefault();
                          toggleExpand(`acc:${request.id}`);
                        }
                      }}
                    >
                      <div className="disclosure-summary">
                        <span className="badge badge-review" style={{ flexShrink: 0 }}>待验收</span>
                        {(() => {
                          const pm = PRIORITY_META[normalizePriority(request.priority)];
                          return (
                            <span className={`badge ${pm.cls}`} style={{ fontSize: 11, padding: '1px 7px', flexShrink: 0 }}>
                              {pm.label}
                            </span>
                          );
                        })()}
                        {isChatting && <span className="badge badge-ai" style={{ fontSize: 11, padding: '1px 6px', flexShrink: 0 }}>对话中</span>}
                        <span className="disclosure-title">{request.title}</span>
                      </div>
                      <div className="disclosure-right">
                        {shownArtifacts.length > 0 && (
                          <span className="chip" style={{ fontSize: 11 }}>{shownArtifacts.length} 个文件</span>
                        )}
                        <DimToggle dimmed={dimmed} onToggle={() => toggleDimmed(dimKey)} />
                        <TimeAgo ts={item.ts} now={now} />
                        <span className={`disclosure-chevron ${open ? 'open' : ''}`} aria-hidden="true">▾</span>
                      </div>
                    </div>

                    {open && (
                      <div className="disclosure-body">
                        {latest_verdict?.summary && (
                          <div className="md-body" style={{ fontSize: 13.5, color: 'var(--fg-secondary)' }}>
                            <XMarkdown content={latest_verdict.summary} />
                          </div>
                        )}
                        {shownArtifacts.length > 0 && <Artifacts requestId={request.id} items={shownArtifacts} onToast={onToast} />}
                        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, paddingTop: 2, flexWrap: 'wrap' }}>
                          <button
                            type="button"
                            className="btn btn-sm btn-ghost"
                            style={{ color: 'var(--fg-muted)' }}
                            onClick={() => onOpenRequest(request.id)}
                          >
                            查看需求
                          </button>
                          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                            <button
                              type="button"
                              className="btn btn-sm"
                              onClick={() => onDiscussAcceptanceFeedback(request.id, request.title)}
                            >
                              {Icons.spark} 和 AI 聊修改意见
                            </button>
                            <AcceptanceButton
                              requestId={request.id}
                              title={request.title}
                              summary={latest_verdict?.summary}
                              artifacts={shownArtifacts}
                              onAccepted={() => {
                                onRecordHandled?.({
                                  id: `accept:${request.id}`,
                                  tag: '已验收',
                                  title: request.title,
                                  detail: latest_verdict?.summary || '已确认验收并结项',
                                  requestId: request.id,
                                });
                                onRefresh();
                              }}
                              onToast={onToast}
                            />
                          </div>
                        </div>
                      </div>
                    )}
                  </div>
                );
              }

              const n = item.notification;
              const open = isExpanded(n.id);
              const dimKey = dimKeyOf(item);
              const dimmed = Boolean(dimmedMap[dimKey]);
              return (
                <div key={`n:${n.id}`} className={`card disclosure-card ${dimmed ? 'is-dimmed' : ''}`}>
                  <div
                    className="disclosure-row"
                    role="button"
                    tabIndex={0}
                    aria-expanded={open}
                    onClick={() => toggleExpand(n.id)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' || e.key === ' ') {
                        e.preventDefault();
                        toggleExpand(n.id);
                      }
                    }}
                  >
                    <div className="disclosure-summary">
                      <span className="badge badge-warn">等待回复</span>
                      {(() => {
                        const pm = PRIORITY_META[normalizePriority(n.request_priority)];
                        return (
                          <span className={`badge ${pm.cls}`} style={{ fontSize: 11, padding: '1px 7px', flexShrink: 0 }}>
                            {pm.label}
                          </span>
                        );
                      })()}
                      <span className="disclosure-title">待回复通知</span>
                    </div>
                    <div className="disclosure-right">
                      <DimToggle dimmed={dimmed} onToggle={() => toggleDimmed(dimKey)} />
                      <TimeAgo ts={item.ts} now={now} />
                      <span className={`disclosure-chevron ${open ? 'open' : ''}`} aria-hidden="true">▾</span>
                    </div>
                  </div>

                  {open && (
                    <div className="disclosure-body">
                      <div className="md-body">
                        <XMarkdown content={n.message} />
                      </div>
                      {quickReplyId === n.id ? (
                        <div style={{ background: 'var(--bg-elevated)', borderRadius: 11, padding: 12, display: 'flex', flexDirection: 'column', gap: 8 }}>
                          <input
                            className="input"
                            style={{ background: 'var(--bg-surface)' }}
                            placeholder="输入答复…"
                            value={quickReplyText}
                            onChange={(e) => setQuickReplyText(e.target.value)}
                            onKeyDown={(e) => {
                              if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                                requestQuickNotifConfirm(n.id, n.message);
                              }
                            }}
                          />
                          <DraftStatus active={!!quickReplyText} saved={replyDraft.saved} />
                          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
                            <button type="button" className="btn btn-sm btn-ghost" onClick={() => setQuickReplyId(null)}>
                              取消
                            </button>
                            <button
                              type="button"
                              className="btn btn-sm btn-human"
                              disabled={busyId === n.id || !quickReplyText.trim()}
                              onClick={() => requestQuickNotifConfirm(n.id, n.message)}
                            >
                              提交回复
                            </button>
                          </div>
                        </div>
                      ) : (
                        <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
                          <button
                            type="button"
                            className="btn btn-sm btn-human"
                            onClick={() => setQuickReplyId(n.id)}
                          >
                            回复
                          </button>
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </section>
        )}

        {allHandled.length > 0 && (
          <section style={{ display: 'flex', flexDirection: 'column', gap: 8, marginTop: 4 }}>
            <div
              className="section-toggle"
              role="button"
              tabIndex={0}
              aria-expanded={handledOpen}
              onClick={() => setHandledOpen((v) => !v)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault();
                  setHandledOpen((v) => !v);
                }
              }}
            >
              <span className="section-label">已处理（{allHandled.length}）</span>
              <span className={`disclosure-chevron ${handledOpen ? 'open' : ''}`} aria-hidden="true">▾</span>
            </div>
            {handledOpen && allHandled.map((item) => {
              const open = isExpanded(`handled:${item.id}`);
              return (
                <div key={item.id} className="card disclosure-card" style={{ opacity: 0.85 }}>
                  <div
                    className="disclosure-row"
                    role="button"
                    tabIndex={0}
                    aria-expanded={open}
                    onClick={() => toggleExpand(`handled:${item.id}`)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' || e.key === ' ') {
                        e.preventDefault();
                        toggleExpand(`handled:${item.id}`);
                      }
                    }}
                  >
                    <div className="disclosure-summary">
                      <span className="badge badge-ok">{item.tag}</span>
                      <span className="disclosure-title">{item.title}</span>
                    </div>
                    <div className="disclosure-right">
                      <TimeAgo ts={item.ts} now={now} />
                      <span className={`disclosure-chevron ${open ? 'open' : ''}`} aria-hidden="true">▾</span>
                    </div>
                  </div>

                  {open && (
                    <div className="disclosure-body">
                      {item.questionBody && (
                        <div className="md-body" style={{ fontSize: 13.5, color: 'var(--fg-secondary)' }}>
                          <XMarkdown content={item.questionBody} />
                        </div>
                      )}
                      {item.replies && item.replies.length > 0 && (
                        <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                          {item.replies.map((rep) => (
                            <div
                              key={rep.id}
                              style={{
                                borderRadius: 9,
                                padding: '8px 12px',
                                background: 'var(--bg-elevated)',
                                fontSize: 13,
                                color: 'var(--fg-primary)',
                              }}
                            >
                              <span style={{ fontSize: 11.5, fontWeight: 700, color: 'var(--ok)', marginRight: 8 }}>你的回复</span>
                              <span className="progress-text">{rep.body}</span>
                            </div>
                          ))}
                        </div>
                      )}
                      {item.detail && (
                        <div
                          style={{
                            borderRadius: 9,
                            padding: '8px 12px',
                            background: 'var(--bg-elevated)',
                            fontSize: 13,
                            color: 'var(--fg-primary)',
                          }}
                        >
                          <span className="progress-text">{item.detail}</span>
                        </div>
                      )}
                      {item.requestId && (
                        <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
                          <button
                            type="button"
                            className="btn btn-sm btn-ghost"
                            style={{ color: 'var(--fg-muted)' }}
                            onClick={() => onOpenRequest(item.requestId!)}
                          >
                            查看需求
                          </button>
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </section>
        )}
      </div>

      <ConfirmDialog
        open={Boolean(pendingReplyConfirm)}
        title={
          pendingReplyConfirm?.kind === 'question'
            ? '确认提交回复并解决此问题？'
            : '确认提交通知回复？'
        }
        description={
          pendingReplyConfirm?.kind === 'question'
            ? '确认后将直接写入权威需求记录并关闭该澄清问题，后台任务会按此答复继续推进。'
            : '确认后将提交答复并唤醒等待中的执行目标。'
        }
        confirmLabel={
          pendingReplyConfirm?.kind === 'question' ? '确认提交并解决' : '确认提交回复'
        }
        cancelLabel="返回修改"
        busy={busyId !== null}
        error={confirmError}
        onConfirm={confirmPendingReply}
        onClose={() => setPendingReplyConfirm(null)}
      >
        {pendingReplyConfirm && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 10, marginBottom: 12 }}>
            {pendingReplyConfirm.kind === 'question' && pendingReplyConfirm.requestTitle && (
              <strong>{pendingReplyConfirm.requestTitle}</strong>
            )}
            <div
              style={{
                borderRadius: 9,
                padding: '8px 12px',
                background: 'var(--bg-elevated)',
                fontSize: 12.5,
                color: 'var(--fg-secondary)',
                overflowWrap: 'anywhere',
              }}
            >
              <div style={{ fontSize: 11.5, fontWeight: 600, color: 'var(--fg-muted)', marginBottom: 4 }}>
                {pendingReplyConfirm.kind === 'question' ? '原问题' : '原通知'}
              </div>
              <div className="progress-text">
                {pendingReplyConfirm.kind === 'question'
                  ? pendingReplyConfirm.questionBody
                  : pendingReplyConfirm.notifMessage}
              </div>
            </div>
            <div
              style={{
                borderRadius: 9,
                padding: '8px 12px',
                background: 'var(--bg-canvas)',
                border: '1px solid var(--human-border)',
                fontSize: 13,
                color: 'var(--fg-primary)',
                overflowWrap: 'anywhere',
              }}
            >
              <div style={{ fontSize: 11.5, fontWeight: 600, color: 'var(--fg-muted)', marginBottom: 4 }}>
                你的答复
              </div>
              <div className="progress-text">{pendingReplyConfirm.text}</div>
            </div>
          </div>
        )}
      </ConfirmDialog>
    </div>
  );
}
