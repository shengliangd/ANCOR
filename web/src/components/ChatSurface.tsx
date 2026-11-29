import React, { useEffect, useRef, useState } from 'react';
import { api } from '../api/client';
import type { ChatMessage, ChatThread, HarnessOption, ProposalItem } from '../types';
import { Icons } from './Icons';
import { ProposalCard } from './ProposalCard';
import { useDraft } from '../useDraft';
import { DraftStatus } from './DraftStatus';

interface Props {
  thread: ChatThread;
  isDrawer: boolean;
  isMobile: boolean;
  harnesses: HarnessOption[];
  selectedHarnessId: string;
  greeting?: string;
  quickPrompts?: string[];
  onSelectHarness: (presetId: string) => void;
  onSwitchThread: (thread: ChatThread) => void;
  onClose?: () => void;
  onDataChanged: () => void;
  onOpenRequest: (requestId: string) => void;
  onToast: (msg: string) => void;
}

function fmtThreadTime(ts?: number): string {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  if (Number.isNaN(d.getTime())) return '';
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getMonth() + 1}-${d.getDate()} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function ChatSurface({
  thread,
  isDrawer,
  isMobile,
  harnesses,
  selectedHarnessId,
  greeting,
  quickPrompts = [],
  onSelectHarness,
  onSwitchThread,
  onClose,
  onDataChanged,
  onOpenRequest,
  onToast,
}: Props) {
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [proposals, setProposals] = useState<Record<string, ProposalItem>>({});
  const draft = useDraft(`chat:${thread.id}`, { text: '', clientMessageId: null as string | null });
  const input = draft.value.text;
  const setInput = (text: string) => draft.set({ text, clientMessageId: null });
  const [disconnected, setDisconnected] = useState(false);
  const [streaming, setStreaming] = useState(false);
  const [streamText, setStreamText] = useState('');
  const [streamTools, setStreamTools] = useState<Array<{ id?: string; name: string; status: string }>>([]);
  const [streamProposals, setStreamProposals] = useState<string[]>([]);
  const [menuOpen, setMenuOpen] = useState(false);
  const [sessionsModalOpen, setSessionsModalOpen] = useState(false);
  const [scopedSessions, setScopedSessions] = useState<ChatThread[]>([]);

  const scrollRef = useRef<HTMLDivElement | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const currentThread = useRef(thread.id);
  currentThread.current = thread.id;

  const activeHarness =
    harnesses.find((h) => h.id === selectedHarnessId) ||
    harnesses[0] || {
      id: 'config-default',
      label: '默认',
      backend: 'default',
      available: true,
      detail: '',
    };

  async function loadMessages() {
    try {
      const data = await api.getThreadMessages(thread.id);
      if (currentThread.current !== thread.id) return;
      setMessages(data.messages || []);
      setProposals(data.proposals || {});
      if (draft.value.clientMessageId && data.messages.some((m) => m.role === 'user' && m.client_message_id === draft.value.clientMessageId && m.content === draft.value.text.trim())) {
        draft.clearIfUnchanged(draft.value);
      }
    } catch {
      /* ignore */
    }
  }

  function applyStreamEvent(ev: Record<string, any>) {
    if (ev.type === 'user_message' && ev.message) {
      setMessages((prev) =>
        prev.some((m) => m.id === ev.message.id) ? prev : [...prev, ev.message]
      );
    } else if (ev.type === 'system' && ev.message) {
      setMessages((prev) =>
        prev.some((m) => m.id === ev.message.id) ? prev : [...prev, ev.message]
      );
    } else if (ev.type === 'delta' && ev.text) {
      setStreamText((prev) => prev + ev.text);
    } else if (ev.type === 'message' && ev.text) {
      setStreamText(ev.text);
    } else if (ev.type === 'tool_start' && ev.tool) {
      setStreamTools((prev) => [...prev, ev.tool]);
    } else if (ev.type === 'tool_end') {
      setStreamTools((prev) =>
        prev.map((t) =>
          (ev.tool_id && t.id === ev.tool_id) || (!ev.tool_id && t.name === ev.tool_name)
            ? { ...t, status: 'done' }
            : t
        )
      );
    } else if (ev.type === 'proposal' && ev.change_id) {
      if (ev.proposal) {
        setProposals((prev) => ({ ...prev, [ev.change_id]: ev.proposal }));
      }
      setStreamProposals((prev) => (prev.includes(ev.change_id) ? prev : [...prev, ev.change_id]));
      onDataChanged();
    } else if (ev.type === 'assistant_message' && ev.message) {
      setMessages((prev) =>
        prev.some((m) => m.id === ev.message.id) ? prev : [...prev, ev.message]
      );
      setStreamText('');
      setStreamTools([]);
      setStreamProposals([]);
    } else if (ev.type === 'error' && ev.error) {
      onToast(ev.error);
    }
  }

  useEffect(() => {
    let cancelled = false;
    const ac = new AbortController();
    setStreamText('');
    setStreamTools([]);
    setStreamProposals([]);
    setMenuOpen(false);
    setStreaming(false);
    setDisconnected(false);
    (async () => {
      await loadMessages();
      if (cancelled) return;
      try {
        const attached = await api.reattachThreadTurn(
          thread.id,
          (ev) => {
            if (!cancelled) {
              setStreaming(true);
              applyStreamEvent(ev);
            }
          },
          ac.signal
        );
        if (attached && !cancelled) {
          setStreaming(false);
          await loadMessages();
          onDataChanged();
        }
      } catch {
        /* ignore abort */
      }
    })();
    return () => {
      cancelled = true;
      ac.abort();
    };
  }, [thread.id]);

  useEffect(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [messages, streamText, streamTools, streamProposals]);

  async function startNewScopedSession() {
    try {
      const next = await api.createThread({
        scope_key: thread.scope_key || 'global',
        kind: thread.kind,
        title: thread.title,
        subtitle: thread.subtitle,
        request_id: thread.request_id,
        question_id: thread.question_id,
        harness_preset_id: selectedHarnessId,
        force_new: true,
      });
      setSessionsModalOpen(false);
      onSwitchThread(next);
      onToast('已开启新会话');
      return true;
    } catch (err: any) {
      onToast(`创建新会话失败：${err?.message || err}`);
      return false;
    }
  }

  async function openScopedSessions() {
    try {
      const res = await api.listThreads(thread.scope_key || 'global');
      setScopedSessions(res.items || []);
      setSessionsModalOpen(true);
      return true;
    } catch (err: any) {
      onToast(`加载历史会话失败：${err?.message || err}`);
      return false;
    }
  }

  async function handleSend(presetText?: string) {
    if (streaming) return;
    const text = (presetText !== undefined ? presetText : input).trim();
    if (!text) return;

    // Built-in scoped slash commands: /new and /sessions
    if (text === '/new') {
      if (await startNewScopedSession() && presetText === undefined) draft.clearIfUnchanged(draft.value);
      return;
    }
    if (text === '/sessions') {
      if (await openScopedSessions() && presetText === undefined) draft.clearIfUnchanged(draft.value);
      return;
    }

    setStreaming(true);
    setDisconnected(false);
    setStreamText('');
    setStreamTools([]);
    setStreamProposals([]);
    const ac = new AbortController();
    abortRef.current = ac;
    const submitted = {
      text: presetText === undefined ? input : presetText,
      clientMessageId: presetText === undefined && draft.value.clientMessageId
        ? draft.value.clientMessageId : `${Date.now()}-${Math.random().toString(36).slice(2)}`,
    };
    // Preserve a different unsent draft when using a quick prompt.
    const ownsDraft = presetText === undefined || !input;
    if (ownsDraft) draft.set(submitted);

    try {
      await api.streamThreadMessage(
        thread.id,
        { content: text, preset_id: selectedHarnessId, client_message_id: submitted.clientMessageId },
        (ev) => {
          if (ev.type === 'user_message' && ev.message?.client_message_id === submitted.clientMessageId && ev.message?.content === text && ownsDraft) {
            draft.clearIfUnchanged(submitted);
          }
          if (currentThread.current === thread.id) applyStreamEvent(ev);
        },
        ac.signal
      );
    } catch (err: any) {
      if (err?.name !== 'AbortError') {
        if (currentThread.current === thread.id) setDisconnected(true);
        onToast(`对话连接失败：${err?.message || err}`);
      }
    } finally {
      if (currentThread.current === thread.id) {
        abortRef.current = null;
        setStreaming(false);
      }
      await loadMessages();
      onDataChanged();
    }
  }

  async function handleCancel() {
    abortRef.current?.abort();
    try {
      await api.cancelThreadTurn(thread.id);
    } catch {
      /* ignore */
    }
    setStreaming(false);
    onToast('已中断当前生成');
  }

  return (
    <section className={isDrawer ? 'ai-drawer' : 'main-col'} style={isDrawer ? undefined : { background: 'var(--bg-canvas)' }}>
      {/* Header */}
      <header
        style={{
          padding: '12px 16px',
          borderBottom: '1px solid var(--border-subtle)',
          background: 'var(--bg-surface)',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 10,
          position: 'relative',
          flexShrink: 0,
        }}
      >
        <div style={{ minWidth: 0, flex: 1 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontWeight: 700, fontSize: 14.5 }}>
            {isDrawer && isMobile && onClose && (
              <button type="button" className="btn btn-sm btn-ghost btn-icon" onClick={onClose}>
                {Icons.back}
              </button>
            )}
            <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
              {thread.title}
            </span>
          </div>
          {thread.subtitle && (
            <div style={{ fontSize: 12, color: 'var(--fg-muted)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
              {thread.subtitle}
            </div>
          )}
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexShrink: 0 }}>
          <button
            type="button"
            className="btn btn-sm btn-ai"
            onClick={() => setMenuOpen((o) => !o)}
            title="临时切换本地 AI Harness 预设"
          >
            {Icons.bolt} {activeHarness.backend} ▾
          </button>
          {isDrawer && onClose && (
            <button type="button" className="btn btn-sm btn-ghost btn-icon" onClick={onClose} title="关闭">
              {Icons.x}
            </button>
          )}
        </div>

        {menuOpen && (
          <div className="popover-menu">
            <div style={{ padding: '6px 10px', fontSize: 12, fontWeight: 700, color: 'var(--fg-muted)' }}>
              临时切换本地 Harness 预设
            </div>
            {harnesses.map((item) => (
              <button
                key={item.id}
                type="button"
                className={`popover-item ${item.id === selectedHarnessId ? 'active' : ''}`}
                disabled={!item.available}
                onClick={() => {
                  onSelectHarness(item.id);
                  setMenuOpen(false);
                }}
              >
                <div style={{ minWidth: 0 }}>
                  <div style={{ fontSize: 12.5, fontWeight: 600, display: 'flex', alignItems: 'center', gap: 6 }}>
                    <span
                      style={{
                        width: 7,
                        height: 7,
                        borderRadius: '50%',
                        background: item.available ? 'var(--ok)' : 'var(--fg-muted)',
                      }}
                    />
                    {item.label}
                  </div>
                  <div className="mono" style={{ fontSize: 11, color: 'var(--fg-muted)', marginTop: 2 }}>
                    {item.detail}
                  </div>
                </div>
                {item.id === selectedHarnessId && <span style={{ color: 'var(--ai)' }}>{Icons.check}</span>}
              </button>
            ))}
          </div>
        )}
      </header>

      {/* Messages Timeline */}
      <div
        ref={scrollRef}
        className="scroll-area"
        style={{ flex: 1, padding: 16, background: 'var(--bg-canvas)' }}
      >
        <div
          style={{
            maxWidth: isDrawer ? '100%' : 720,
            margin: '0 auto',
            display: 'flex',
            flexDirection: 'column',
            gap: 14,
          }}
        >
          {messages.length === 0 && greeting && (
            <div
              className="card"
              style={{ padding: '14px 16px', fontSize: 14, lineHeight: 1.65, whiteSpace: 'pre-wrap' }}
            >
              {greeting}
            </div>
          )}

          {messages.map((m) => {
            if (m.role === 'system') {
              return (
                <div key={m.id} style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                  <div style={{ flex: 1, height: 1, background: 'var(--border-subtle)' }} />
                  <span className="badge" style={{ fontSize: 11.5 }}>{m.content}</span>
                  <div style={{ flex: 1, height: 1, background: 'var(--border-subtle)' }} />
                </div>
              );
            }
            if (m.role === 'user') {
              return (
                <div key={m.id} style={{ display: 'flex', justifyContent: 'flex-end' }}>
                  <div
                    style={{
                      maxWidth: '86%',
                      borderRadius: '16px 4px 16px 16px',
                      padding: '10px 14px',
                      background: 'var(--human-soft)',
                      border: '1px solid var(--human-border)',
                      fontSize: 14,
                      whiteSpace: 'pre-wrap',
                    }}
                  >
                    {m.content}
                  </div>
                </div>
              );
            }
            return (
              <div
                key={m.id}
                className="card"
                style={{
                  borderRadius: '4px 16px 16px 16px',
                  padding: '12px 16px',
                  fontSize: 14,
                  lineHeight: 1.65,
                }}
              >
                {m.tools && m.tools.length > 0 && (
                  <details
                    style={{
                      marginBottom: 8,
                      borderRadius: 8,
                      padding: '6px 10px',
                      background: 'var(--bg-elevated)',
                      fontSize: 12,
                    }}
                  >
                    <summary style={{ cursor: 'pointer', color: 'var(--ai)', fontWeight: 600 }}>
                      已调用 {m.tools.length} 个工具
                    </summary>
                    <div style={{ marginTop: 6, display: 'flex', flexDirection: 'column', gap: 3 }}>
                      {m.tools.map((t, idx) => (
                        <div key={idx} className="mono" style={{ fontSize: 11.5, color: 'var(--fg-secondary)' }}>
                          • {t.name}
                        </div>
                      ))}
                    </div>
                  </details>
                )}
                <div style={{ whiteSpace: 'pre-wrap' }}>{m.content}</div>
                {(m.proposal_ids || []).map((pid) => {
                  const p = proposals[pid];
                  if (!p) return null;
                  return (
                    <ProposalCard
                      key={pid}
                      proposal={p}
                      onCommitted={() => {
                        loadMessages();
                        onDataChanged();
                      }}
                      onDiscarded={() => {
                        loadMessages();
                        onDataChanged();
                      }}
                      onOpenRequest={onOpenRequest}
                      onToast={onToast}
                    />
                  );
                })}
              </div>
            );
          })}

          {streaming && (
            <div
              className="card"
              style={{
                borderRadius: '4px 16px 16px 16px',
                padding: '12px 16px',
                fontSize: 14,
                lineHeight: 1.65,
              }}
            >
              {streamTools.length > 0 && (
                <div style={{ fontSize: 12, color: 'var(--ai)', marginBottom: 6 }}>
                  正在调用：{streamTools[streamTools.length - 1].name}…
                </div>
              )}
              {streamText ? (
                <div style={{ whiteSpace: 'pre-wrap' }}>{streamText}</div>
              ) : (
                <div style={{ fontSize: 13, color: 'var(--ai)', display: 'flex', alignItems: 'center', gap: 8 }}>
                  <span className="ai-pulse">●</span> {activeHarness.label} 正在思考…
                </div>
              )}
              {streamProposals.map((pid) => {
                const p = proposals[pid];
                if (!p) return null;
                return (
                  <ProposalCard
                    key={pid}
                    proposal={p}
                    onCommitted={() => {
                      loadMessages();
                      onDataChanged();
                    }}
                    onDiscarded={() => {
                      loadMessages();
                      onDataChanged();
                    }}
                    onOpenRequest={onOpenRequest}
                    onToast={onToast}
                  />
                );
              })}
            </div>
          )}
        </div>
      </div>

      {/* Composer */}
      <footer
        style={{
          padding: 14,
          borderTop: '1px solid var(--border-subtle)',
          background: 'var(--bg-surface)',
          flexShrink: 0,
        }}
      >
        <div style={{ maxWidth: isDrawer ? '100%' : 720, margin: '0 auto', display: 'flex', flexDirection: 'column', gap: 8 }}>
          {messages.length === 0 && quickPrompts.length > 0 && (
            <div style={{ display: 'flex', gap: 6, overflowX: 'auto', paddingBottom: 2 }}>
              {quickPrompts.map((qp, idx) => (
                <button
                  key={idx}
                  type="button"
                  className="chip"
                  style={{ cursor: 'pointer', flexShrink: 0 }}
                  onClick={() => handleSend(qp)}
                >
                  {qp}
                </button>
              ))}
            </div>
          )}
          <div style={{ display: 'flex', alignItems: 'flex-end', gap: 8 }}>
            <textarea
              rows={2}
              className="textarea"
              style={{ resize: 'none' }}
              placeholder="直接说你的想法…（支持 /new 新建会话、/sessions 查看历史会话）"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && !e.shiftKey) {
                  e.preventDefault();
                  handleSend();
                }
              }}
            />
            {streaming ? (
              <button type="button" className="btn btn-danger" style={{ height: 42 }} onClick={handleCancel} title="停止生成">
                {Icons.stop}
              </button>
            ) : (
              <button type="button" className="btn btn-human" style={{ height: 42 }} onClick={() => handleSend()} title="发送">
                {Icons.send}
              </button>
            )}
          </div>
          <DraftStatus active={!!input} saved={draft.saved} disconnected={disconnected} />
        </div>
      </footer>

      {sessionsModalOpen && (
        <div className="modal-backdrop" onClick={() => setSessionsModalOpen(false)}>
          <div className="modal-panel" onClick={(e) => e.stopPropagation()}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
              <div>
                <h3 style={{ margin: 0, fontSize: 16 }}>历史会话</h3>
                <div style={{ fontSize: 12, color: 'var(--fg-muted)', marginTop: 2 }}>
                  仅显示当前「{thread.title}」内的会话记录
                </div>
              </div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                <button type="button" className="btn btn-sm btn-human" onClick={startNewScopedSession}>
                  {Icons.plus} 新建会话
                </button>
                <button
                  type="button"
                  className="btn btn-sm btn-ghost btn-icon"
                  onClick={() => setSessionsModalOpen(false)}
                >
                  {Icons.x}
                </button>
              </div>
            </div>
            <div className="scroll-area" style={{ display: 'flex', flexDirection: 'column', gap: 8, maxHeight: 360 }}>
              {scopedSessions.map((item) => {
                const isCurrent = item.id === thread.id;
                return (
                  <button
                    key={item.id}
                    type="button"
                    onClick={() => {
                      onSwitchThread(item);
                      setSessionsModalOpen(false);
                    }}
                    style={{
                      textAlign: 'left',
                      borderRadius: 11,
                      padding: '11px 14px',
                      cursor: 'pointer',
                      background: isCurrent ? 'var(--bg-selected)' : 'var(--bg-elevated)',
                      border: `1px solid ${isCurrent ? 'var(--ai-border)' : 'transparent'}`,
                      display: 'flex',
                      flexDirection: 'column',
                      gap: 4,
                    }}
                  >
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
                      <span style={{ fontSize: 13.5, fontWeight: 600, color: 'var(--fg-primary)' }}>
                        {item.preview || '（空白会话）'}
                      </span>
                      {isCurrent && <span className="badge badge-ai" style={{ fontSize: 11 }}>当前</span>}
                    </div>
                    <div style={{ fontSize: 12, color: 'var(--fg-muted)', display: 'flex', gap: 10 }}>
                      <span>{item.message_count ?? 0} 条消息</span>
                      <span>{fmtThreadTime(item.updated_at)}</span>
                    </div>
                  </button>
                );
              })}
              {scopedSessions.length === 0 && (
                <div style={{ textAlign: 'center', padding: 20, color: 'var(--fg-muted)', fontSize: 13 }}>
                  暂无历史会话
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </section>
  );
}
