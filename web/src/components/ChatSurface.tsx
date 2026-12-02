import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Badge, Button, ConfigProvider, theme as antdTheme } from 'antd';
import {
  CloudUploadOutlined,
  CopyOutlined,
  CheckOutlined,
  PaperClipOutlined,
  FileTextOutlined,
} from '@ant-design/icons';
import { Attachments, Bubble, Prompts, Sender } from '@ant-design/x';
import type { AttachmentsProps } from '@ant-design/x';
import XMarkdown from '@ant-design/x-markdown';
import type { UploadFile } from 'antd';
import { api } from '../api/client';
import type { ChatMessage, ChatThread, HarnessOption, ProposalItem, RequestSummary, ThemeMode } from '../types';
import { Icons } from './Icons';
import { ProposalCard } from './ProposalCard';
import { useDraft } from '../useDraft';
import { DraftStatus } from './DraftStatus';

export interface DrawerSyncMeta {
  isStale: boolean;
  leftRequest: RequestSummary | null;
  onSyncToLeft: () => void;
}

interface Props {
  thread: ChatThread;
  isDrawer: boolean;
  isMobile: boolean;
  theme?: ThemeMode;
  harnesses: HarnessOption[];
  selectedHarnessId: string;
  greeting?: string;
  quickPrompts?: string[];
  syncMeta?: DrawerSyncMeta;
  onSelectHarness: (presetId: string) => void;
  onSwitchThread: (thread: ChatThread) => void;
  onClose?: () => void;
  onDataChanged: () => void;
  onProposalCommitted?: (result: Record<string, any>, proposal: ProposalItem) => void;
  onOpenRequest: (requestId: string) => void;
  onToast: (msg: string) => void;
}

const TEXT_EXTS = new Set([
  'txt', 'md', 'markdown', 'json', 'yaml', 'yml', 'csv', 'tsv', 'log',
  'py', 'js', 'jsx', 'ts', 'tsx', 'html', 'htm', 'css', 'scss', 'less',
  'sh', 'bash', 'zsh', 'sql', 'xml', 'toml', 'ini', 'conf', 'cfg', 'env',
  'go', 'rs', 'java', 'kt', 'c', 'cpp', 'h', 'hpp', 'rb', 'php', 'swift',
]);

const MAX_TEXT_ATTACHMENT_BYTES = 64 * 1024;

function fmtThreadTime(ts?: number): string {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  if (Number.isNaN(d.getTime())) return '';
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getMonth() + 1}-${d.getDate()} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function fmtBytes(bytes?: number): string {
  if (!bytes) return '';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function isTextFile(file: File): boolean {
  if (file.type.startsWith('text/')) return true;
  if (file.type === 'application/json' || file.type === 'application/xml') return true;
  const ext = file.name.split('.').pop()?.toLowerCase() || '';
  return TEXT_EXTS.has(ext);
}

async function serializeAttachments(files: UploadFile[]): Promise<string[]> {
  const blocks: string[] = [];
  for (const item of files) {
    const raw = item.originFileObj;
    if (!raw) continue;
    const name = raw.name || item.name || '未命名文件';
    const ext = name.split('.').pop()?.toLowerCase() || '';
    if (isTextFile(raw)) {
      try {
        const slice = raw.slice(0, MAX_TEXT_ATTACHMENT_BYTES);
        const text = await slice.text();
        const truncNote = raw.size > MAX_TEXT_ATTACHMENT_BYTES ? '\n…（文件超过 64 KB，已截断）' : '';
        blocks.push(`[附件: ${name}]\n\`\`\`${ext}\n${text}${truncNote}\n\`\`\``);
      } catch {
        blocks.push(`[附件: ${name} (${fmtBytes(raw.size)})]`);
      }
    } else if (raw.type.startsWith('image/')) {
      blocks.push(`[图片附件: ${name} (${raw.type}, ${fmtBytes(raw.size)})]`);
    } else {
      blocks.push(`[附件: ${name} (${raw.type || 'binary'}, ${fmtBytes(raw.size)})]`);
    }
  }
  return blocks;
}

interface ParsedUserContent {
  text: string;
  attachments: Array<{ name: string; preview?: string }>;
}

function parseUserMessage(content: string): ParsedUserContent {
  const attachments: Array<{ name: string; preview?: string }> = [];
  let remaining = content;

  // Match fenced text attachments: [附件: name]\n```...\n```
  remaining = remaining.replace(
    /\n?\[附件:\s*([^\]]+)\]\n```[^\n]*\n([\s\S]*?)```/g,
    (_, name: string, body: string) => {
      attachments.push({ name: name.trim(), preview: body.slice(0, 200) });
      return '';
    }
  );

  // Match inline/image attachments: [图片附件: ...] or [附件: ...]
  remaining = remaining.replace(
    /\n?\[(图片附件|附件):\s*([^\]]+)\]/g,
    (_, _kind: string, name: string) => {
      attachments.push({ name: name.trim() });
      return '';
    }
  );

  return { text: remaining.trim(), attachments };
}

function CopyButton({ text, onToast }: { text: string; onToast: (msg: string) => void }) {
  const [copied, setCopied] = useState(false);

  async function handleCopy() {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        ta.remove();
      }
      setCopied(true);
      setTimeout(() => setCopied(false), 1600);
    } catch {
      onToast('复制失败');
    }
  }

  return (
    <Button
      type="text"
      size="small"
      icon={copied ? <CheckOutlined /> : <CopyOutlined />}
      onClick={handleCopy}
      title="复制内容"
      style={{ color: 'var(--fg-muted)' }}
    />
  );
}

export function ChatSurface({
  thread,
  isDrawer,
  isMobile,
  theme = 'dark',
  harnesses,
  selectedHarnessId,
  greeting,
  quickPrompts = [],
  syncMeta,
  onSelectHarness,
  onSwitchThread,
  onClose,
  onDataChanged,
  onProposalCommitted,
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
  const [attachmentsOpen, setAttachmentsOpen] = useState(false);
  const [attachedFiles, setAttachedFiles] = useState<UploadFile[]>([]);
  const [drawerWidth, setDrawerWidth] = useState<number>(() => {
    try {
      const saved = Number(localStorage.getItem('ancor.drawerWidth'));
      return Number.isFinite(saved) && saved >= 320 && saved <= 2000 ? saved : 420;
    } catch {
      return 420;
    }
  });
  const [resizing, setResizing] = useState(false);

  const containerRef = useRef<HTMLElement | null>(null);
  const headerRef = useRef<HTMLElement | null>(null);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const currentThread = useRef(thread.id);
  currentThread.current = thread.id;

  const isDark = theme === 'dark';

  const antdThemeConfig = useMemo(
    () => ({
      algorithm: isDark ? antdTheme.darkAlgorithm : antdTheme.defaultAlgorithm,
      token: {
        colorPrimary: isDark ? '#41C2CB' : '#0F8B99',
        colorBgContainer: isDark ? '#111B29' : '#FFFFFF',
        colorBgElevated: isDark ? '#172436' : '#F2F0EA',
        colorText: isDark ? '#F2EDE0' : '#13293D',
        colorTextSecondary: isDark ? '#BAC8DA' : '#3C536A',
        colorBorder: isDark ? 'rgba(148, 179, 214, 0.23)' : 'rgba(19, 41, 61, 0.19)',
        colorBorderSecondary: isDark ? 'rgba(148, 179, 214, 0.12)' : 'rgba(19, 41, 61, 0.09)',
        borderRadius: 12,
        fontFamily: 'var(--font-sans)',
        fontSize: 14,
      },
    }),
    [isDark]
  );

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
      if (
        draft.value.clientMessageId &&
        data.messages.some(
          (m) => m.role === 'user' && m.client_message_id === draft.value.clientMessageId
        )
      ) {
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
    setAttachedFiles([]);
    setAttachmentsOpen(false);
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
    if (!menuOpen) return;
    const onPointerDown = (e: PointerEvent) => {
      if (headerRef.current && !headerRef.current.contains(e.target as Node)) {
        setMenuOpen(false);
      }
    };
    window.addEventListener('pointerdown', onPointerDown);
    return () => window.removeEventListener('pointerdown', onPointerDown);
  }, [menuOpen]);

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

  function handlePasteFiles(files: FileList) {
    if (!files || files.length === 0) return;
    const next: UploadFile[] = Array.from(files).map((file, idx) => ({
      uid: `paste-${Date.now()}-${idx}`,
      name: file.name || `pasted-${idx + 1}`,
      size: file.size,
      type: file.type,
      status: 'done',
      originFileObj: file as any,
      thumbUrl: file.type.startsWith('image/') ? URL.createObjectURL(file) : undefined,
    }));
    setAttachedFiles((prev) => [...prev, ...next]);
    setAttachmentsOpen(true);
  }

  async function handleSend(presetText?: string) {
    if (streaming) return;
    const baseText = (presetText !== undefined ? presetText : input).trim();
    const hasFiles = presetText === undefined && attachedFiles.length > 0;
    if (!baseText && !hasFiles) return;

    // Built-in scoped slash commands: /new and /sessions
    if (baseText === '/new' && !hasFiles) {
      if ((await startNewScopedSession()) && presetText === undefined) draft.clearIfUnchanged(draft.value);
      return;
    }
    if (baseText === '/sessions' && !hasFiles) {
      if ((await openScopedSessions()) && presetText === undefined) draft.clearIfUnchanged(draft.value);
      return;
    }

    let finalContent = baseText;
    if (hasFiles) {
      const blocks = await serializeAttachments(attachedFiles);
      finalContent = [baseText, ...blocks].filter(Boolean).join('\n\n');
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
      clientMessageId:
        presetText === undefined && draft.value.clientMessageId
          ? draft.value.clientMessageId
          : `${Date.now()}-${Math.random().toString(36).slice(2)}`,
    };
    const ownsDraft = presetText === undefined || !input;
    if (ownsDraft) draft.set(submitted);
    if (hasFiles) {
      setAttachedFiles([]);
      setAttachmentsOpen(false);
    }

    try {
      await api.streamThreadMessage(
        thread.id,
        { content: finalContent, preset_id: selectedHarnessId, client_message_id: submitted.clientMessageId },
        (ev) => {
          if (
            ev.type === 'user_message' &&
            ev.message?.client_message_id === submitted.clientMessageId &&
            ownsDraft
          ) {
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

  const attachmentHeader = (
    <Sender.Header
      title={`附件 (${attachedFiles.length})`}
      open={attachmentsOpen}
      onOpenChange={setAttachmentsOpen}
      styles={{ content: { padding: 8 } }}
    >
      <Attachments
        beforeUpload={() => false}
        items={attachedFiles as AttachmentsProps['items']}
        onChange={({ fileList }) => setAttachedFiles(fileList)}
        getDropContainer={() => containerRef.current}
        placeholder={(type) =>
          type === 'drop'
            ? { title: '松开鼠标即可添加到对话' }
            : {
                icon: <CloudUploadOutlined />,
                title: '点击或拖拽文件到这里',
                description: '支持文本/代码/Markdown/JSON（自动读取内容）及图片粘贴',
              }
        }
      />
    </Sender.Header>
  );

  function handleStartResize(e: React.PointerEvent<HTMLDivElement>) {
    if (!isDrawer || isMobile) return;
    e.preventDefault();
    const startX = e.clientX;
    const startWidth = drawerWidth;
    setResizing(true);
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';

    const onMove = (ev: PointerEvent) => {
      const maxW = Math.max(420, Math.min(window.innerWidth - 100, Math.floor(window.innerWidth * 0.9)));
      const next = Math.max(320, Math.min(maxW, Math.round(startWidth + (startX - ev.clientX))));
      setDrawerWidth(next);
    };
    const onUp = () => {
      setResizing(false);
      document.body.style.cursor = '';
      document.body.style.userSelect = '';
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      window.removeEventListener('pointercancel', onUp);
    };
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
    window.addEventListener('pointercancel', onUp);
  }

  useEffect(() => {
    try {
      localStorage.setItem('ancor.drawerWidth', String(drawerWidth));
    } catch {
      /* ignore */
    }
  }, [drawerWidth]);

  return (
    <ConfigProvider theme={antdThemeConfig}>
      <section
        ref={containerRef}
        className={isDrawer ? `ai-drawer ${resizing ? 'is-resizing' : ''}` : 'main-col'}
        style={
          isDrawer
            ? isMobile
              ? undefined
              : { width: drawerWidth, maxWidth: '90vw' }
            : { background: 'var(--bg-canvas)' }
        }
      >
        {isDrawer && !isMobile && (
          <div
            className="ai-drawer-resizer"
            role="separator"
            aria-orientation="vertical"
            aria-label="拖动调整对话栏宽度"
            onPointerDown={handleStartResize}
          />
        )}
        {/* Header */}
        <header ref={headerRef} className="chat-header">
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
              thread.request_id ? (
                <button
                  type="button"
                  className="chat-subtitle-link"
                  title="点击在左侧定位此需求"
                  onClick={() => onOpenRequest(thread.request_id!)}
                >
                  {thread.subtitle}
                </button>
              ) : (
                <div style={{ fontSize: 12, color: 'var(--fg-muted)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                  {thread.subtitle}
                </div>
              )
            )}
          </div>

          <div style={{ display: 'flex', alignItems: 'center', gap: 5, flexShrink: 0 }}>
            <button
              type="button"
              className="btn btn-sm btn-ghost btn-icon"
              onClick={openScopedSessions}
              title="历史会话"
            >
              {Icons.history}
            </button>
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

        {/* Contextual Sync Bar (shown only when stale or out-of-sync with left pane) */}
        {isDrawer && syncMeta && (syncMeta.isStale || (syncMeta.leftRequest && syncMeta.leftRequest.id !== thread.request_id && thread.kind !== 'create')) && (
          <div className={`chat-sync-bar ${syncMeta.isStale ? 'is-stale' : ''}`}>
            <span className="chat-sync-text">
              {syncMeta.isStale
                ? '当前对话对应的事项已处理完成'
                : `左侧正在看「${syncMeta.leftRequest?.title}」`}
            </span>
            {syncMeta.leftRequest && syncMeta.leftRequest.id !== thread.request_id ? (
              <button type="button" className="btn btn-sm btn-ai" onClick={syncMeta.onSyncToLeft}>
                同步过去
              </button>
            ) : (
              syncMeta.isStale && onClose && (
                <button type="button" className="btn btn-sm btn-ghost" onClick={onClose}>
                  关闭对话
                </button>
              )
            )}
          </div>
        )}

        {/* Messages Timeline powered by @ant-design/x Bubble + XMarkdown */}
        <div
          ref={scrollRef}
          className="scroll-area chat-timeline"
        >
          <div
            className="chat-timeline-inner"
            style={{ maxWidth: isDrawer ? '100%' : 760 }}
          >
            {messages.length === 0 && greeting && (
              <Bubble
                placement="start"
                variant="outlined"
                shape="corner"
                content={greeting}
                contentRender={(text) => (
                  <div className="md-body">
                    <XMarkdown content={String(text)} />
                  </div>
                )}
              />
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
                const parsed = parseUserMessage(m.content);
                return (
                  <Bubble
                    key={m.id}
                    placement="end"
                    shape="corner"
                    variant="filled"
                    classNames={{ content: 'chat-bubble-user' }}
                    content={m.content}
                    contentRender={() => (
                      <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                        {parsed.attachments.length > 0 && (
                          <div className="chat-msg-attachments">
                            {parsed.attachments.map((att, idx) => (
                              <span key={idx} className="chat-att-pill">
                                <FileTextOutlined /> {att.name}
                              </span>
                            ))}
                          </div>
                        )}
                        {parsed.text && (
                          <div style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{parsed.text}</div>
                        )}
                      </div>
                    )}
                  />
                );
              }

              const hasProposals = (m.proposal_ids || []).some((pid) => Boolean(proposals[pid]));
              return (
                <div key={m.id} className="chat-assistant-group">
                  <Bubble
                    placement="start"
                    shape="corner"
                    variant="outlined"
                    classNames={{ content: 'chat-bubble-assistant' }}
                    header={
                      m.tools && m.tools.length > 0 ? (
                        <details className="chat-tools-details">
                          <summary>已调用 {m.tools.length} 个工具</summary>
                          <div className="chat-tools-list">
                            {m.tools.map((t, idx) => (
                              <div key={idx} className="mono">• {t.name}</div>
                            ))}
                          </div>
                        </details>
                      ) : undefined
                    }
                    content={m.content}
                    contentRender={(text) => (
                      <div className="md-body">
                        <XMarkdown content={String(text)} />
                      </div>
                    )}
                    footer={
                      m.content ? (
                        <div className="chat-bubble-footer">
                          <CopyButton text={m.content} onToast={onToast} />
                          {m.model && <span className="mono" style={{ fontSize: 11, color: 'var(--fg-muted)' }}>{m.model}</span>}
                        </div>
                      ) : undefined
                    }
                  />
                  {hasProposals && (
                    <div className="chat-proposals-stack">
                      {(m.proposal_ids || []).map((pid) => {
                        const p = proposals[pid];
                        if (!p) return null;
                        return (
                          <ProposalCard
                            key={pid}
                            proposal={p}
                            onCommitted={(res) => {
                              loadMessages();
                              onDataChanged();
                              onProposalCommitted?.(res, p);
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
              );
            })}

            {streaming && (
              <div className="chat-assistant-group">
                <Bubble
                  placement="start"
                  shape="corner"
                  variant="outlined"
                  classNames={{ content: 'chat-bubble-assistant' }}
                  streaming
                  loading={!streamText}
                  loadingRender={() => (
                    <div style={{ fontSize: 13, color: 'var(--ai)', display: 'flex', alignItems: 'center', gap: 8 }}>
                      <span className="ai-pulse">●</span> {activeHarness.label} 正在思考…
                    </div>
                  )}
                  header={
                    streamTools.length > 0 ? (
                      <div style={{ fontSize: 12, color: 'var(--ai)', marginBottom: 4 }}>
                        正在调用：{streamTools[streamTools.length - 1].name}…
                      </div>
                    ) : undefined
                  }
                  content={streamText}
                  contentRender={(text) => (
                    <div className="md-body">
                      <XMarkdown content={String(text)} streaming={{ hasNextChunk: true }} />
                    </div>
                  )}
                />
                {streamProposals.length > 0 && (
                  <div className="chat-proposals-stack">
                    {streamProposals.map((pid) => {
                      const p = proposals[pid];
                      if (!p) return null;
                      return (
                        <ProposalCard
                          key={pid}
                          proposal={p}
                          onCommitted={(res) => {
                            loadMessages();
                            onDataChanged();
                            onProposalCommitted?.(res, p);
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
            )}
          </div>
        </div>

        {/* Composer powered by @ant-design/x Sender + Attachments + Prompts */}
        <footer className="chat-composer">
          <div style={{ maxWidth: isDrawer ? '100%' : 760, margin: '0 auto', display: 'flex', flexDirection: 'column', gap: 8 }}>
            {messages.length === 0 && quickPrompts.length > 0 && (
              <Prompts
                wrap
                items={quickPrompts.map((qp, idx) => ({ key: String(idx), description: qp }))}
                onItemClick={(info) => {
                  const desc = info.data.description;
                  if (typeof desc === 'string') handleSend(desc);
                }}
              />
            )}

            <Sender
              value={input}
              onChange={(val) => setInput(val)}
              onSubmit={() => handleSend()}
              onCancel={handleCancel}
              loading={streaming}
              header={attachmentHeader}
              prefix={
                <Badge dot={attachedFiles.length > 0 && !attachmentsOpen} offset={[-4, 4]}>
                  <Button
                    type="text"
                    icon={<PaperClipOutlined />}
                    onClick={() => setAttachmentsOpen((o) => !o)}
                    title="添加附件（支持文本、代码或图片）"
                  />
                </Badge>
              }
              onPasteFile={handlePasteFiles}
              autoSize={{ minRows: 1, maxRows: 5 }}
              placeholder="直接说你的想法…（支持 Markdown、拖拽/粘贴附件，/new 新建会话、/sessions 查看历史）"
            />
            <DraftStatus active={!!input || attachedFiles.length > 0} saved={draft.saved} disconnected={disconnected} />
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
                        <span style={{ fontSize: 13.5, fontWeight: 600, color: 'var(--fg-primary)', overflowWrap: 'anywhere' }}>
                          {item.preview || '（空白会话）'}
                        </span>
                        {isCurrent && <span className="badge badge-ai" style={{ fontSize: 11, flexShrink: 0 }}>当前</span>}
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
    </ConfigProvider>
  );
}
