import React, { useState } from 'react';
import { api } from '../api/client';
import type { InboxPayload, RequestSummary } from '../types';
import { Icons } from './Icons';
import { ProposalCard } from './ProposalCard';
import { AcceptanceButton } from './AcceptanceButton';
import { Artifacts } from './Artifacts';
import { useDraft } from '../useDraft';
import { DraftStatus } from './DraftStatus';

interface Props {
  inbox: InboxPayload | null;
  requests: RequestSummary[];
  onNewRequest: () => void;
  onBrowseRequests: () => void;
  onRefresh: () => void;
  onOpenRequest: (requestId: string) => void;
  onDiscussQuestion: (requestId: string, questionId: string, requestTitle: string, body: string) => void;
  onDiscussAcceptanceFeedback: (requestId: string, requestTitle: string) => void;
  onToast: (msg: string) => void;
}

export function InboxView({
  inbox,
  requests,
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

  const proposals = inbox?.proposals || [];
  const questions = inbox?.questions || [];
  const acceptances = inbox?.acceptances || [];
  const notifications = inbox?.notifications || [];
  const total = inbox?.total || 0;
  const activeCount = requests.filter((r) => r.status === 'active' || r.status === 'pending').length;
  const pausedCount = requests.filter((r) => r.status === 'paused').length;
  const emptyTitle = activeCount > 0 ? '当前无需你处理'
    : pausedCount > 0 ? '当前需求均已暂停' : '当前暂无进行中的需求';
  const emptyDescription = activeCount > 0
    ? `有 ${activeCount} 项进行中的需求，暂时无需你处理。你可以在“需求”中查看进度。`
    : pausedCount > 0 ? '没有待处理事项。你可以恢复已暂停的需求，或创建新需求。'
    : '没有待处理事项。你可以创建新需求，历史需求与交付成果可在“需求”中查看。';

  async function submitQuickQuestionReply(requestId: string, questionId: string, revision: number) {
    const text = quickReplyText.trim();
    if (!text) return;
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
      if (replyDraft.clearIfUnchanged(quickReplyText)) replySelection.clearIfUnchanged(questionId);
      onToast('已提交回复，任务将继续推进');
      onRefresh();
    } catch (err: any) {
      onToast(`回复失败：${err?.message || err}`);
    } finally {
      setBusyId(null);
    }
  }

  async function submitQuickNotifReply(notifId: string) {
    const text = quickReplyText.trim();
    if (!text) return;
    setBusyId(notifId);
    try {
      await api.respondNotification(notifId, text);
      if (replyDraft.clearIfUnchanged(quickReplyText)) replySelection.clearIfUnchanged(notifId);
      onToast('已提交回复');
      onRefresh();
    } catch (err: any) {
      onToast(`回复失败：${err?.message || err}`);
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
              ? `有 ${total} 件待办需要你处理。`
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
          <section style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
            <h2 style={{ fontSize: 12.5, fontWeight: 700, color: 'var(--fg-muted)', margin: 0 }}>待确认提案</h2>
            {proposals.map((p) => (
              <div key={p.id} className="card" style={{ padding: '4px 16px 16px' }}>
                <ProposalCard
                  proposal={p}
                  onCommitted={() => onRefresh()}
                  onDiscarded={() => onRefresh()}
                  onOpenRequest={onOpenRequest}
                  onToast={onToast}
                />
              </div>
            ))}
          </section>
        )}

        {(questions.length > 0 || notifications.length > 0) && (
          <section style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
            <h2 style={{ fontSize: 12.5, fontWeight: 700, color: 'var(--fg-muted)', margin: 0 }}>需要你澄清</h2>
            {questions.map((q) => (
              <div key={q.id} className="card" style={{ padding: 20, display: 'flex', flexDirection: 'column', gap: 12 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                  <span className="badge badge-warn">等待确认</span>
                  {q.request_title && (
                    <button
                      type="button"
                      style={{
                        border: 0,
                        background: 'transparent',
                        padding: 0,
                        color: 'var(--fg-muted)',
                        fontSize: 12.5,
                        cursor: 'pointer',
                      }}
                      onClick={() => onOpenRequest(q.request_id)}
                    >
                      {q.request_title}
                    </button>
                  )}
                </div>
                <p style={{ margin: 0, fontSize: 14.5, lineHeight: 1.65, color: 'var(--fg-primary)' }}>{q.body}</p>
                {quickReplyId === q.id ? (
                  <div style={{ background: 'var(--bg-elevated)', borderRadius: 11, padding: 12, display: 'flex', flexDirection: 'column', gap: 8 }}>
                    <input
                      className="input"
                      style={{ background: 'var(--bg-surface)' }}
                      placeholder="输入简短答复…"
                      value={quickReplyText}
                      onChange={(e) => setQuickReplyText(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') submitQuickQuestionReply(q.request_id, q.id, q.revision);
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
                        disabled={busyId === q.id}
                        onClick={() => submitQuickQuestionReply(q.request_id, q.id, q.revision)}
                      >
                        提交并解决
                      </button>
                    </div>
                  </div>
                ) : (
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, flexWrap: 'wrap', paddingTop: 4 }}>
                    <button
                      type="button"
                      className="btn btn-sm btn-ghost"
                      style={{ color: 'var(--fg-muted)' }}
                      onClick={() => {
                        setQuickReplyId(q.id);
                      }}
                    >
                      直接简短回复
                    </button>
                    <button
                      type="button"
                      className="btn btn-human"
                      onClick={() => onDiscussQuestion(q.request_id, q.id, q.request_title || '需求澄清', q.body)}
                    >
                      {Icons.spark} 和 AI 讨论并回复
                    </button>
                  </div>
                )}
              </div>
            ))}

            {notifications.map((n) => (
              <div key={n.id} className="card" style={{ padding: 20, display: 'flex', flexDirection: 'column', gap: 12 }}>
                <span className="badge badge-warn" style={{ alignSelf: 'flex-start' }}>等待回复</span>
                <p style={{ margin: 0, fontSize: 14.5, lineHeight: 1.65 }}>{n.message}</p>
                {quickReplyId === n.id ? (
                  <div style={{ background: 'var(--bg-elevated)', borderRadius: 11, padding: 12, display: 'flex', flexDirection: 'column', gap: 8 }}>
                    <input
                      className="input"
                      style={{ background: 'var(--bg-surface)' }}
                      placeholder="输入答复…"
                      value={quickReplyText}
                      onChange={(e) => setQuickReplyText(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') submitQuickNotifReply(n.id);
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
                        disabled={busyId === n.id}
                        onClick={() => submitQuickNotifReply(n.id)}
                      >
                        提交回复
                      </button>
                    </div>
                  </div>
                ) : (
                  <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
                    <button
                      type="button"
                      className="btn btn-human"
                      onClick={() => {
                        setQuickReplyId(n.id);
                      }}
                    >
                      回复
                    </button>
                  </div>
                )}
              </div>
            ))}
          </section>
        )}

        {acceptances.length > 0 && (
          <section style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
            <h2 style={{ fontSize: 12.5, fontWeight: 700, color: 'var(--fg-muted)', margin: 0 }}>待你验收</h2>
            {acceptances.map(({ request, latest_verdict, artifacts }) => (
              <div key={request.id} className="card" style={{ padding: 20, display: 'flex', flexDirection: 'column', gap: 12 }}>
                <span className="badge badge-review" style={{ alignSelf: 'flex-start' }}>已交付 · 待验收</span>
                <h3
                  style={{ margin: 0, fontSize: 16, fontWeight: 700, cursor: 'pointer' }}
                  onClick={() => onOpenRequest(request.id)}
                >
                  {request.title}
                </h3>
                {latest_verdict?.summary && (
                  <p style={{ margin: 0, fontSize: 14, color: 'var(--fg-secondary)', lineHeight: 1.65 }}>
                    {latest_verdict.summary}
                  </p>
                )}
                {(artifacts || []).length > 0 && <Artifacts requestId={request.id} items={artifacts} onToast={onToast} />}
                <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, paddingTop: 4, flexWrap: 'wrap' }}>
                  <button
                    type="button"
                    className="btn"
                    onClick={() => onDiscussAcceptanceFeedback(request.id, request.title)}
                  >
                    {Icons.spark} 和 AI 聊修改意见
                  </button>
                  <AcceptanceButton requestId={request.id} title={request.title} summary={latest_verdict?.summary}
                    artifacts={artifacts || []} onAccepted={onRefresh} onToast={onToast} />
                </div>
              </div>
            ))}
          </section>
        )}
      </div>
    </div>
  );
}
