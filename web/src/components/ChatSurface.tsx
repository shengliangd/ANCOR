import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Badge, Button, ConfigProvider, theme as antdTheme } from 'antd';
import {
  ArrowDownOutlined,
  CloudUploadOutlined,
  CopyOutlined,
  CheckOutlined,
  EditOutlined,
  FolderOpenOutlined,
  PaperClipOutlined,
  FileTextOutlined,
  ReloadOutlined,
  RollbackOutlined,
} from '@ant-design/icons';
import { Attachments, Bubble, Prompts, Sender } from '@ant-design/x';
import type { AttachmentsProps } from '@ant-design/x';
import XMarkdown from '@ant-design/x-markdown';
import type { UploadFile } from 'antd';
import { api } from '../api/client';
import type {
  BackendModelsPayload,
  ChatAttachment,
  ChatMessage,
  ChatMode,
  ChatThread,
  ChatToolTrace,
  HarnessOption,
  ProposalItem,
  RequestSummary,
  ThemeMode,
} from '../types';
import { ConfirmDialog } from './ConfirmDialog';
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

function fileToBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ''));
    reader.onerror = () => reject(reader.error || new Error('读取文件失败'));
    reader.readAsDataURL(file);
  });
}

async function prepareAttachments(
  threadId: string,
  files: UploadFile[],
): Promise<{ textBlocks: string[]; uploaded: ChatAttachment[] }> {
  const textBlocks: string[] = [];
  const uploaded: ChatAttachment[] = [];
  for (const item of files) {
    const raw = item.originFileObj;
    if (!raw) continue;
    const name = raw.name || item.name || '未命名文件';
    const ext = name.split('.').pop()?.toLowerCase() || '';
    if (raw.type.startsWith('image/')) {
      const dataUrl = await fileToBase64(raw);
      const saved = await api.uploadThreadAttachment(threadId, {
        filename: name,
        mime: raw.type || 'image/png',
        data_base64: dataUrl,
      });
      uploaded.push(saved);
    } else if (isTextFile(raw)) {
      try {
        const slice = raw.slice(0, MAX_TEXT_ATTACHMENT_BYTES);
        const text = await slice.text();
        const truncNote = raw.size > MAX_TEXT_ATTACHMENT_BYTES ? '\n…（文件超过 64 KB，已截断）' : '';
        textBlocks.push(`[附件: ${name}]\n\`\`\`${ext}\n${text}${truncNote}\n\`\`\``);
      } catch {
        textBlocks.push(`[附件: ${name} (${fmtBytes(raw.size)})]`);
      }
    } else {
      textBlocks.push(`[附件: ${name} (${raw.type || 'binary'}, ${fmtBytes(raw.size)})]`);
    }
  }
  return { textBlocks, uploaded };
}

function fmtTokens(n: number): string {
  if (!Number.isFinite(n)) return '';
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`;
  return String(Math.round(n));
}

function formatUsageBadge(usage?: Record<string, any> | null): string | null {
  if (!usage || typeof usage !== 'object') return null;
  const totalObj = usage.total && typeof usage.total === 'object' ? usage.total : usage;
  const input = Number(totalObj.input_tokens ?? totalObj.inputTokens ?? totalObj.prompt_tokens ?? 0);
  const output = Number(totalObj.output_tokens ?? totalObj.outputTokens ?? totalObj.completion_tokens ?? 0);
  const total = Number(totalObj.total_tokens ?? totalObj.totalTokens ?? (input + output));
  const ctxWindow = Number(usage.model_context_window ?? usage.modelContextWindow ?? totalObj.context_window ?? 0);
  if (ctxWindow > 0 && total > 0) {
    const pct = Math.min(100, Math.round((total / ctxWindow) * 100));
    return `ctx ${fmtTokens(total)}/${fmtTokens(ctxWindow)} (${pct}%)`;
  }
  if (input > 0 || output > 0) {
    return `${fmtTokens(input)} in · ${fmtTokens(output)} out`;
  }
  if (total > 0) {
    return `${fmtTokens(total)} tok`;
  }
  return null;
}

function ThinkingBlock({
  text,
  streaming,
  hasMainText,
}: {
  text: string;
  streaming?: boolean;
  hasMainText?: boolean;
}) {
  const [open, setOpen] = useState<boolean>(Boolean(streaming && !hasMainText));
  const userToggledRef = useRef(false);

  useEffect(() => {
    if (!streaming || userToggledRef.current) return;
    setOpen(!hasMainText);
  }, [streaming, hasMainText]);

  return (
    <details
      className="chat-thinking-details"
      open={open}
      onToggle={(e) => {
        const next = (e.currentTarget as HTMLDetailsElement).open;
        if (next !== open) {
          userToggledRef.current = true;
          setOpen(next);
        }
      }}
    >
      <summary>
        {streaming && !hasMainText ? '正在思考…' : '思考过程'}
      </summary>
      <div className="chat-thinking-body">{text}</div>
    </details>
  );
}

function ToolTraceCards({
  tools,
  streaming,
}: {
  tools: ChatToolTrace[];
  streaming?: boolean;
}) {
  if (!tools || tools.length === 0) return null;
  const running = tools.filter((t) => t.status === 'running');
  const summaryText = streaming && running.length > 0
    ? `正在调用：${running[running.length - 1].name}（共 ${tools.length} 项）`
    : `已调用 ${tools.length} 个工具`;

  return (
    <details className="chat-tools-details" open={Boolean(streaming && running.length > 0)}>
      <summary>{summaryText}</summary>
      <div className="chat-tools-list">
        {tools.map((t, idx) => {
          const st = t.status || 'done';
          const dotCls = st === 'running' ? 'is-running' : st === 'error' ? 'is-error' : 'is-done';
          return (
            <div key={t.id || idx} className="chat-tool-card">
              <div className="chat-tool-card-head">
                <span className="chat-tool-card-name mono">
                  <span className={`chat-tool-dot ${dotCls}`} />
                  {t.name}
                </span>
                <span className="mono" style={{ fontSize: 11, color: 'var(--fg-muted)', flexShrink: 0 }}>
                  {st === 'running'
                    ? '执行中…'
                    : t.duration_ms !== undefined
                      ? `${t.duration_ms}ms`
                      : st === 'error'
                        ? '失败'
                        : '完成'}
                </span>
              </div>
              {t.args_summary && (
                <div className="chat-tool-io mono">入参: {t.args_summary}</div>
              )}
              {t.result_summary && (
                <div className="chat-tool-io mono">结果: {t.result_summary}</div>
              )}
            </div>
          );
        })}
      </div>
    </details>
  );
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
  const [streamThinking, setStreamThinking] = useState('');
  const [streamTools, setStreamTools] = useState<ChatToolTrace[]>([]);
  const [streamProposals, setStreamProposals] = useState<string[]>([]);
  const [streamError, setStreamError] = useState<string | null>(null);
  const [menuOpen, setMenuOpen] = useState(false);
  const [sessionsModalOpen, setSessionsModalOpen] = useState(false);
  const [scopedSessions, setScopedSessions] = useState<ChatThread[]>([]);
  const [attachmentsOpen, setAttachmentsOpen] = useState(false);
  const [attachedFiles, setAttachedFiles] = useState<UploadFile[]>([]);
  const [showScrollToBottom, setShowScrollToBottom] = useState(false);
  const [defaultWorkspace, setDefaultWorkspace] = useState<string>('');
  const [modelsInfo, setModelsInfo] = useState<BackendModelsPayload | null>(null);
  const [editingCwd, setEditingCwd] = useState(false);
  const [cwdDraft, setCwdDraft] = useState(thread.cwd || '');
  const [updatingMode, setUpdatingMode] = useState(false);
  const [editingMsgId, setEditingMsgId] = useState<number | null>(null);
  const [editingMsgText, setEditingMsgText] = useState('');
  const [pendingAction, setPendingAction] = useState<{
    kind: 'recall' | 'edit';
    message: ChatMessage;
    editedText?: string;
    pendingProposalsCount: number;
    committedProposalsCount: number;
    affectedMessagesCount: number;
  } | null>(null);
  const [actionBusy, setActionBusy] = useState(false);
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
  const stickToBottomRef = useRef(true);
  const abortRef = useRef<AbortController | null>(null);
  const currentThread = useRef(thread.id);
  currentThread.current = thread.id;

  const chatMode: ChatMode = thread.mode === 'workspace' ? 'workspace' : 'ancor';

  useEffect(() => {
    setCwdDraft(thread.cwd || defaultWorkspace || '');
    setEditingCwd(false);
  }, [thread.id, thread.cwd, defaultWorkspace]);

  useEffect(() => {
    api.chatHarnesses()
      .then((res) => {
        if (res.default_workspace) setDefaultWorkspace(res.default_workspace);
      })
      .catch(() => {});
  }, []);

  useEffect(() => {
    let cancelled = false;
    api.chatModels(selectedHarnessId)
      .then((res) => {
        if (!cancelled) setModelsInfo(res);
      })
      .catch(() => {
        if (!cancelled) setModelsInfo(null);
      });
    return () => {
      cancelled = true;
    };
  }, [selectedHarnessId]);

  const availableModels = modelsInfo?.models || [];
  const selectedModelId = thread.model || '';
  const effectiveModelId = selectedModelId || modelsInfo?.default_model || '';
  const activeModelObj = useMemo(
    () => availableModels.find((m) => m.id === effectiveModelId),
    [availableModels, effectiveModelId]
  );
  const effectiveEffort =
    thread.reasoning_effort ||
    (selectedModelId
      ? activeModelObj?.default_effort || modelsInfo?.default_effort
      : modelsInfo?.default_effort || activeModelObj?.default_effort) ||
    '';
  const availableEfforts = useMemo(() => {
    if (activeModelObj?.efforts?.length) return activeModelObj.efforts;
    if (modelsInfo?.adapter === 'agy') return ['low', 'medium', 'high', 'xhigh', 'max'];
    return ['low', 'medium', 'high', 'xhigh'];
  }, [activeModelObj, modelsInfo?.adapter]);

  async function handleModelChange(nextModel: string) {
    if (updatingMode || streaming) return;
    setUpdatingMode(true);
    try {
      const targetModelObj = availableModels.find((m) => m.id === nextModel);
      const currentEffort = thread.reasoning_effort || '';
      const nextEffort =
        currentEffort && targetModelObj?.efforts?.length && !targetModelObj.efforts.includes(currentEffort)
          ? ''
          : currentEffort;
      const updated = await api.updateThread(thread.id, {
        model: nextModel || null,
        ...(nextEffort !== currentEffort ? { reasoning_effort: nextEffort || null } : {}),
      });
      onSwitchThread(updated);
      onToast(nextModel ? `已切换模型：${targetModelObj?.label || nextModel}` : '已恢复默认模型');
    } catch (err: any) {
      onToast(`切换模型失败：${err?.message || err}`);
    } finally {
      setUpdatingMode(false);
    }
  }

  async function handleEffortChange(nextEffort: string) {
    if (updatingMode || streaming) return;
    setUpdatingMode(true);
    try {
      const updated = await api.updateThread(thread.id, { reasoning_effort: nextEffort || null });
      onSwitchThread(updated);
      onToast(nextEffort ? `已切换思考强度：${nextEffort}` : '已恢复默认思考强度');
    } catch (err: any) {
      onToast(`切换思考强度失败：${err?.message || err}`);
    } finally {
      setUpdatingMode(false);
    }
  }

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
    if (ev.type === 'rolled_back' && ev.truncated_from_id) {
      setMessages((prev) => prev.filter((m) => m.id < ev.truncated_from_id));
      onDataChanged();
    } else if (ev.type === 'user_message' && ev.message) {
      setMessages((prev) =>
        prev.some((m) => m.id === ev.message.id) ? prev : [...prev, ev.message]
      );
    } else if (ev.type === 'system' && ev.message) {
      setMessages((prev) =>
        prev.some((m) => m.id === ev.message.id) ? prev : [...prev, ev.message]
      );
    } else if (ev.type === 'thinking' && ev.text) {
      setStreamThinking((prev) => prev + ev.text);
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
            ? { ...t, ...(ev.tool || {}), status: ev.tool?.status || 'done' }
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
      setStreamThinking('');
      setStreamTools([]);
      setStreamProposals([]);
      setStreamError(null);
    } else if (ev.type === 'error' && ev.error) {
      setStreamError(String(ev.error));
    }
  }

  useEffect(() => {
    let cancelled = false;
    const ac = new AbortController();
    setStreamText('');
    setStreamThinking('');
    setStreamTools([]);
    setStreamProposals([]);
    setStreamError(null);
    setMenuOpen(false);
    setStreaming(false);
    setDisconnected(false);
    setAttachedFiles([]);
    setAttachmentsOpen(false);
    setEditingMsgId(null);
    stickToBottomRef.current = true;
    setShowScrollToBottom(false);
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

  function handleTimelineScroll() {
    const el = scrollRef.current;
    if (!el) return;
    const dist = el.scrollHeight - el.scrollTop - el.clientHeight;
    const nearBottom = dist <= 80;
    stickToBottomRef.current = nearBottom;
    setShowScrollToBottom(!nearBottom);
  }

  function scrollToBottom(smooth = true) {
    const el = scrollRef.current;
    if (!el) return;
    stickToBottomRef.current = true;
    setShowScrollToBottom(false);
    el.scrollTo({ top: el.scrollHeight, behavior: smooth ? 'smooth' : 'auto' });
  }

  useEffect(() => {
    if (scrollRef.current && stickToBottomRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [messages, streamText, streamThinking, streamTools, streamProposals, streamError]);

  async function handleModeChange(nextMode: ChatMode) {
    if (updatingMode || streaming || nextMode === chatMode) return;
    setUpdatingMode(true);
    try {
      const nextCwd = nextMode === 'workspace' ? (thread.cwd || defaultWorkspace || undefined) : thread.cwd;
      const updated = await api.updateThread(thread.id, {
        mode: nextMode,
        ...(nextMode === 'workspace' && nextCwd ? { cwd: nextCwd } : {}),
      });
      onSwitchThread(updated);
      onToast(nextMode === 'workspace' ? '已切换至工作区执行模式（可读写/执行）' : '已切换至 ANCOR 需求模式（只读沙箱）');
    } catch (err: any) {
      onToast(`切换模式失败：${err?.message || err}`);
    } finally {
      setUpdatingMode(false);
    }
  }

  async function handleSaveCwd() {
    const trimmed = cwdDraft.trim();
    if (!trimmed) {
      onToast('工作目录不能为空');
      return;
    }
    setUpdatingMode(true);
    try {
      const updated = await api.updateThread(thread.id, { mode: 'workspace', cwd: trimmed });
      setEditingCwd(false);
      onSwitchThread(updated);
      onToast(`已更新工作目录：${updated.cwd || trimmed}`);
    } catch (err: any) {
      onToast(`更新工作目录失败：${err?.message || err}`);
    } finally {
      setUpdatingMode(false);
    }
  }

  function inspectTruncationImpact(targetMsgId: number) {
    const affected = messages.filter((m) => m.id >= targetMsgId);
    const seen = new Set<string>();
    let pendingProposalsCount = 0;
    let committedProposalsCount = 0;
    for (const m of affected) {
      for (const pid of m.proposal_ids || []) {
        if (seen.has(pid)) continue;
        seen.add(pid);
        const p = proposals[pid];
        if (!p || p.status === 'pending') pendingProposalsCount += 1;
        else if (p.status === 'committed') committedProposalsCount += 1;
      }
    }
    return { affectedMessagesCount: affected.length, pendingProposalsCount, committedProposalsCount };
  }

  function requestRecall(msg: ChatMessage) {
    if (streaming) return;
    const impact = inspectTruncationImpact(msg.id);
    setPendingAction({ kind: 'recall', message: msg, ...impact });
  }

  function requestEditAndResend(msg: ChatMessage, editedText: string) {
    if (streaming) return;
    const nextText = editedText.trim();
    if (!nextText && !(msg.attachments && msg.attachments.length > 0)) {
      onToast('消息内容不能为空');
      return;
    }
    const impact = inspectTruncationImpact(msg.id);
    if (impact.pendingProposalsCount > 0 || impact.committedProposalsCount > 0 || impact.affectedMessagesCount > 2) {
      setPendingAction({ kind: 'edit', message: msg, editedText: nextText, ...impact });
    } else {
      void executeEditMessage(msg, nextText);
    }
  }

  async function executeRecallMessage(msg: ChatMessage) {
    setActionBusy(true);
    try {
      const res = await api.recallThreadMessage(thread.id, msg.id);
      setPendingAction(null);
      setEditingMsgId(null);
      await loadMessages();
      onDataChanged();
      const suffix = res.discarded_proposal_ids.length > 0
        ? `（已同步丢弃 ${res.discarded_proposal_ids.length} 条未提交提案）`
        : '';
      onToast(`已撤回消息并同步回滚上下文${suffix}`);
    } catch (err: any) {
      onToast(`撤回失败：${err?.message || err}`);
    } finally {
      setActionBusy(false);
    }
  }

  async function executeEditMessage(msg: ChatMessage, nextText: string) {
    setPendingAction(null);
    setEditingMsgId(null);
    setStreaming(true);
    setDisconnected(false);
    setStreamText('');
    setStreamThinking('');
    setStreamTools([]);
    setStreamProposals([]);
    setStreamError(null);
    stickToBottomRef.current = true;
    const ac = new AbortController();
    abortRef.current = ac;
    const clientMessageId = `${Date.now()}-${Math.random().toString(36).slice(2)}`;
    try {
      await api.editThreadMessage(
        thread.id,
        msg.id,
        {
          content: nextText,
          preset_id: selectedHarnessId,
          client_message_id: clientMessageId,
          attachments: msg.attachments || [],
        },
        (ev) => {
          if (currentThread.current === thread.id) applyStreamEvent(ev);
        },
        ac.signal
      );
    } catch (err: any) {
      if (err?.name !== 'AbortError') {
        if (currentThread.current === thread.id) {
          setDisconnected(true);
          setStreamError(`编辑重发失败：${err?.message || err}`);
        }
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

  async function retryLastTurn(erroredAssistantMsgId?: number) {
    if (streaming) return;
    let targetUser: ChatMessage | undefined;
    if (erroredAssistantMsgId !== undefined) {
      const idx = messages.findIndex((m) => m.id === erroredAssistantMsgId);
      for (let i = idx - 1; i >= 0; i--) {
        if (messages[i].role === 'user') {
          targetUser = messages[i];
          break;
        }
      }
    } else {
      for (let i = messages.length - 1; i >= 0; i--) {
        if (messages[i].role === 'user') {
          targetUser = messages[i];
          break;
        }
      }
    }
    if (!targetUser) return;
    await executeEditMessage(targetUser, targetUser.content);
  }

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
    let uploadedAttachments: ChatAttachment[] = [];
    if (hasFiles) {
      try {
        const prepared = await prepareAttachments(thread.id, attachedFiles);
        uploadedAttachments = prepared.uploaded;
        finalContent = [baseText, ...prepared.textBlocks].filter(Boolean).join('\n\n');
      } catch (err: any) {
        onToast(`附件上传失败：${err?.message || err}`);
        return;
      }
    }

    setStreaming(true);
    setDisconnected(false);
    setStreamText('');
    setStreamThinking('');
    setStreamTools([]);
    setStreamProposals([]);
    setStreamError(null);
    stickToBottomRef.current = true;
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
        {
          content: finalContent,
          preset_id: selectedHarnessId,
          client_message_id: submitted.clientMessageId,
          attachments: uploadedAttachments,
        },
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
        if (currentThread.current === thread.id) {
          setDisconnected(true);
          setStreamError(`对话连接失败：${err?.message || err}`);
        }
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

        {/* Chat Mode Switcher & Workspace CWD Bar */}
        <div className="chat-mode-bar">
          <div className="chat-mode-pills" role="group" aria-label="对话模式">
            <button
              type="button"
              className={`chat-mode-pill ${chatMode === 'ancor' ? 'active' : ''}`}
              disabled={updatingMode || streaming}
              onClick={() => handleModeChange('ancor')}
              title="只读沙箱 + ANCOR 需求协作约束，适合需求澄清与提案确认"
            >
              ANCOR 需求（只读）
            </button>
            <button
              type="button"
              className={`chat-mode-pill is-workspace ${chatMode === 'workspace' ? 'active' : ''}`}
              disabled={updatingMode || streaming}
              onClick={() => handleModeChange('workspace')}
              title="允许读写指定工作目录并直接执行命令，不强行走 ANCOR 提案"
            >
              工作区执行（读写）
            </button>
          </div>

          <div className="chat-model-controls">
            {availableModels.length > 0 && (
              <select
                className="chat-model-select mono"
                aria-label="选择模型"
                title="选择本会话使用的模型"
                disabled={updatingMode || streaming}
                value={effectiveModelId}
                onChange={(e) => handleModelChange(e.target.value)}
              >
                {!effectiveModelId && (
                  <option value="" disabled>
                    选择模型
                  </option>
                )}
                {effectiveModelId && !availableModels.some((m) => m.id === effectiveModelId) && (
                  <option value={effectiveModelId}>{effectiveModelId}</option>
                )}
                {availableModels.map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.label}
                  </option>
                ))}
              </select>
            )}
            <select
              className="chat-model-select mono"
              aria-label="选择思考强度"
              title="选择本会话的 Reasoning Effort 强度"
              disabled={updatingMode || streaming}
              value={effectiveEffort}
              onChange={(e) => handleEffortChange(e.target.value)}
              style={{ maxWidth: 132 }}
            >
              {!effectiveEffort && (
                <option value="" disabled>
                  思考强度
                </option>
              )}
              {availableEfforts.map((eff) => (
                <option key={eff} value={eff}>
                  强度：{eff}
                </option>
              ))}
            </select>
          </div>

          {chatMode === 'workspace' && (
            <div className="chat-cwd-bar">
              {editingCwd ? (
                <form
                  onSubmit={(e) => { e.preventDefault(); void handleSaveCwd(); }}
                  style={{ display: 'flex', alignItems: 'center', gap: 5, width: '100%' }}
                >
                  <input
                    type="text"
                    className="input mono"
                    aria-label="工作目录路径"
                    value={cwdDraft}
                    onChange={(e) => setCwdDraft(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Escape') {
                        setEditingCwd(false);
                        setCwdDraft(thread.cwd || defaultWorkspace || '');
                      }
                    }}
                    autoFocus
                    disabled={updatingMode}
                    style={{ fontSize: 11.5, padding: '3px 8px', flex: 1, minWidth: 120 }}
                  />
                  <button type="submit" className="btn btn-sm btn-primary" disabled={updatingMode}>保存</button>
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost"
                    disabled={updatingMode}
                    onClick={() => {
                      setEditingCwd(false);
                      setCwdDraft(thread.cwd || defaultWorkspace || '');
                    }}
                  >
                    取消
                  </button>
                </form>
              ) : (
                <button
                  type="button"
                  className="chat-cwd-chip mono"
                  onClick={() => {
                    setCwdDraft(thread.cwd || defaultWorkspace || '');
                    setEditingCwd(true);
                  }}
                  title={`当前工作目录：${thread.cwd || defaultWorkspace || '默认'}（点击修改）`}
                >
                  <FolderOpenOutlined style={{ marginRight: 5 }} />
                  {thread.cwd || defaultWorkspace || '设置工作目录'}
                </button>
              )}
            </div>
          )}
        </div>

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
        <div className="chat-timeline-wrap">
          <div
            ref={scrollRef}
            className="scroll-area chat-timeline"
            onScroll={handleTimelineScroll}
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
                const imgAtts = (m.attachments || []).filter((a) => a.mime?.startsWith('image/') || /\.(png|jpe?g|webp|gif)$/i.test(a.name || ''));
                const isEditingThis = editingMsgId === m.id;
                return (
                  <div key={m.id} className="chat-user-group">
                    <Bubble
                      placement="end"
                      shape="corner"
                      variant="filled"
                      classNames={{ content: 'chat-bubble-user' }}
                      content={m.content}
                      contentRender={() => (
                        isEditingThis ? (
                          <div style={{ display: 'flex', flexDirection: 'column', gap: 8, minWidth: isMobile ? 220 : 300 }}>
                            <textarea
                              className="input"
                              rows={3}
                              value={editingMsgText}
                              onChange={(e) => setEditingMsgText(e.target.value)}
                              onKeyDown={(e) => {
                                if (e.key === 'Escape') {
                                  setEditingMsgId(null);
                                } else if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
                                  e.preventDefault();
                                  requestEditAndResend(m, editingMsgText);
                                }
                              }}
                              autoFocus
                              style={{ width: '100%', fontSize: 13.5, resize: 'vertical' }}
                            />
                            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 6 }}>
                              <button type="button" className="btn btn-sm btn-ghost" onClick={() => setEditingMsgId(null)}>
                                取消
                              </button>
                              <button
                                type="button"
                                className="btn btn-sm btn-primary"
                                onClick={() => requestEditAndResend(m, editingMsgText)}
                              >
                                保存并重发
                              </button>
                            </div>
                          </div>
                        ) : (
                          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                            {imgAtts.length > 0 && (
                              <div className="chat-msg-attachments">
                                {imgAtts.map((att) => (
                                  <a
                                    key={att.id}
                                    href={att.url}
                                    target="_blank"
                                    rel="noopener noreferrer"
                                    className="chat-att-thumb-link"
                                    title={att.name}
                                  >
                                    <img src={att.url} alt={att.name} className="chat-att-thumb" />
                                  </a>
                                ))}
                              </div>
                            )}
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
                        )
                      )}
                    />
                    {!isEditingThis && !streaming && (
                      <div className="chat-user-actions">
                        <CopyButton text={m.content} onToast={onToast} />
                        <Button
                          type="text"
                          size="small"
                          icon={<EditOutlined />}
                          title="编辑并重发"
                          aria-label="编辑并重发"
                          style={{ color: 'var(--fg-muted)' }}
                          onClick={() => {
                            setEditingMsgId(m.id);
                            setEditingMsgText(m.content);
                          }}
                        />
                        <Button
                          type="text"
                          size="small"
                          icon={<ReloadOutlined />}
                          title="重新发送"
                          aria-label="重新发送"
                          style={{ color: 'var(--fg-muted)' }}
                          onClick={() => requestEditAndResend(m, m.content)}
                        />
                        <Button
                          type="text"
                          size="small"
                          icon={<RollbackOutlined />}
                          title="撤回此消息及后续回复"
                          aria-label="撤回消息"
                          style={{ color: 'var(--fg-muted)' }}
                          onClick={() => requestRecall(m)}
                        />
                      </div>
                    )}
                  </div>
                );
              }

              const hasProposals = (m.proposal_ids || []).some((pid) => Boolean(proposals[pid]));
              const usageLabel = formatUsageBadge(m.usage);
              const hasContent = Boolean(m.content && m.content.trim());
              const assistantHeader =
                (m.thinking || (m.tools && m.tools.length > 0)) ? (
                  <div>
                    {m.thinking && <ThinkingBlock text={m.thinking} />}
                    {m.tools && m.tools.length > 0 && <ToolTraceCards tools={m.tools} />}
                  </div>
                ) : undefined;
              const assistantFooter =
                (hasContent || m.model || usageLabel || m.error_text) ? (
                  <div className="chat-bubble-footer" style={{ flexWrap: 'wrap' }}>
                    {hasContent && <CopyButton text={m.content} onToast={onToast} />}
                    {m.error_text && !streaming && (
                      <Button
                        type="text"
                        size="small"
                        icon={<ReloadOutlined />}
                        onClick={() => retryLastTurn(m.id)}
                        style={{ color: 'var(--ai)' }}
                      >
                        重试
                      </Button>
                    )}
                    {m.model && <span className="mono" style={{ fontSize: 11, color: 'var(--fg-muted)' }}>{m.model}</span>}
                    {usageLabel && <span className="mono" style={{ fontSize: 11, color: 'var(--fg-muted)' }}>· {usageLabel}</span>}
                  </div>
                ) : undefined;
              return (
                <div key={m.id} className="chat-assistant-group">
                  {hasContent ? (
                    <Bubble
                      placement="start"
                      shape="corner"
                      variant="outlined"
                      classNames={{ content: 'chat-bubble-assistant' }}
                      header={assistantHeader}
                      content={m.content}
                      contentRender={(text) => (
                        <div className="md-body">
                          <XMarkdown content={String(text)} />
                        </div>
                      )}
                      footer={assistantFooter}
                    />
                  ) : (
                    <>
                      {assistantHeader}
                      {assistantFooter}
                    </>
                  )}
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

            {streaming && (() => {
              const hasStreamHeader = Boolean(streamThinking || streamTools.length > 0);
              const hasStreamContent = Boolean(streamText && streamText.trim());
              const streamHeaderNode = hasStreamHeader ? (
                <div>
                  {streamThinking && (
                    <ThinkingBlock text={streamThinking} streaming hasMainText={hasStreamContent} />
                  )}
                  {streamTools.length > 0 && <ToolTraceCards tools={streamTools} streaming />}
                </div>
              ) : undefined;
              return (
                <div className="chat-assistant-group">
                  {!hasStreamHeader || hasStreamContent ? (
                    <Bubble
                      placement="start"
                      shape="corner"
                      variant="outlined"
                      classNames={{ content: 'chat-bubble-assistant' }}
                      streaming
                      loading={!hasStreamContent && !hasStreamHeader}
                      loadingRender={() => (
                        <div style={{ fontSize: 13, color: 'var(--ai)', display: 'flex', alignItems: 'center', gap: 8 }}>
                          <span className="ai-pulse">●</span> {activeHarness.label} 正在思考…
                        </div>
                      )}
                      header={streamHeaderNode}
                      content={streamText}
                      contentRender={(text) => (
                        text ? (
                          <div className="md-body">
                            <XMarkdown content={String(text)} streaming={{ hasNextChunk: true }} />
                          </div>
                        ) : null
                      )}
                    />
                  ) : (
                    streamHeaderNode
                  )}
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
              );
            })()}

            {streamError && !streaming && (
              <div className="chat-error-banner" role="alert">
                <div style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', flex: 1 }}>
                  {streamError}
                </div>
                <button
                  type="button"
                  className="btn btn-sm btn-ai"
                  onClick={() => {
                    setStreamError(null);
                    void retryLastTurn();
                  }}
                >
                  <ReloadOutlined /> 重试
                </button>
              </div>
            )}
            </div>
          </div>

          {showScrollToBottom && (
            <button
              type="button"
              className="chat-scroll-bottom-btn"
              onClick={() => scrollToBottom(true)}
            >
              <ArrowDownOutlined /> {streaming ? '回到底部（生成中）' : '回到底部'}
            </button>
          )}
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

        {pendingAction && (
          <ConfirmDialog
            open
            title={pendingAction.kind === 'recall' ? '确认撤回此消息？' : '确认编辑并重新生成？'}
            confirmLabel={pendingAction.kind === 'recall' ? '确认撤回' : '确认重发'}
            confirmClassName={pendingAction.kind === 'recall' ? 'btn-danger' : 'btn-primary'}
            busy={actionBusy}
            onClose={() => setPendingAction(null)}
            onConfirm={() => {
              if (pendingAction.kind === 'recall') {
                void executeRecallMessage(pendingAction.message);
              } else {
                void executeEditMessage(pendingAction.message, pendingAction.editedText || '');
              }
            }}
          >
            <p style={{ margin: 0, fontSize: 13.5, color: 'var(--fg-secondary)', lineHeight: 1.55 }}>
              将移除此条及后续共 <strong>{pendingAction.affectedMessagesCount}</strong> 条消息，并同步回滚底层 CLI 会话上下文。
            </p>
            {pendingAction.pendingProposalsCount > 0 && (
              <p style={{ margin: '8px 0 0', fontSize: 13, color: 'var(--warn, #e5a54b)' }}>
                注意：后续消息中包含 <strong>{pendingAction.pendingProposalsCount}</strong> 条未提交提案，撤回后将自动丢弃。
              </p>
            )}
            {pendingAction.committedProposalsCount > 0 && (
              <p style={{ margin: '8px 0 0', fontSize: 13, color: 'var(--fg-muted)' }}>
                提示：其中 <strong>{pendingAction.committedProposalsCount}</strong> 条已锚定提交的提案会继续保留在 ANCOR 需求中，不会被撤销。
              </p>
            )}
          </ConfirmDialog>
        )}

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
