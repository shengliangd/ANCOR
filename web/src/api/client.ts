import type {
  ChatMessage,
  ChatThread,
  HarnessOption,
  InboxPayload,
  ProposalItem,
  RequestDetailPayload,
  RequestSummary,
} from '../types';

const BASE = '/api/web';

async function reqJSON<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(BASE + path, {
    headers: { 'Content-Type': 'application/json', ...(init?.headers || {}) },
    ...init,
  });
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const data = await res.json();
      if (data?.detail) detail = String(data.detail);
    } catch {
      /* ignore */
    }
    throw new Error(detail);
  }
  return res.json() as Promise<T>;
}

export const api = {
  health: (signal: AbortSignal) =>
    reqJSON<import('../components/Health').Health>('/health', { signal, cache: 'no-store' }),
  bootstrap: () =>
    reqJSON<{
      inbox_count: number;
      active_requests_count: number;
      harnesses: HarnessOption[];
      default_harness_id: string;
      daemon: Record<string, any>;
      resources: Record<string, any>;
    }>('/bootstrap'),

  inbox: () => reqJSON<InboxPayload>('/inbox'),

  setInboxDimmed: (key: string, dimmed: boolean) =>
    reqJSON<{ items: Record<string, number> }>('/inbox/dimmed', {
      method: 'POST',
      body: JSON.stringify({ key, dimmed }),
    }),

  listRequests: (includeClosed = true) =>
    reqJSON<{ items: RequestSummary[]; count: number }>(
      `/requests?include_closed=${includeClosed ? 'true' : 'false'}`
    ),

  getRequest: (id: string) => reqJSON<RequestDetailPayload>(`/requests/${encodeURIComponent(id)}`),
  getRequestOrganization: () =>
    reqJSON<{ groups: Array<{ id: string; name: string; collapsed: boolean; requestIds: string[] }>; ungroupedOrder: string[]; ungroupedCollapsed: boolean }>(
      '/requests/organization',
    ),
  saveRequestOrganization: (body: {
    groups: Array<{ id: string; name: string; collapsed: boolean; requestIds: string[] }>;
    ungroupedOrder: string[];
    ungroupedCollapsed: boolean;
  }) =>
    reqJSON<{ groups: Array<{ id: string; name: string; collapsed: boolean; requestIds: string[] }>; ungroupedOrder: string[]; ungroupedCollapsed: boolean }>(
      '/requests/organization',
      {
        method: 'PUT',
        body: JSON.stringify(body),
      },
    ),
  renameRequest: (id: string, title: string) =>
    reqJSON<{ request_id: string; title: string; previous_title: string; title_version: number; changed: boolean }>(
      `/requests/${encodeURIComponent(id)}/title`,
      { method: 'PATCH', body: JSON.stringify({ title }) },
    ),
  acceptRequest: (id: string) => reqJSON<Record<string, any>>(`/requests/${encodeURIComponent(id)}/accept`, { method: 'POST' }),
  artifactURL: (id: string, path: string) => `${BASE}/requests/${encodeURIComponent(id)}/artifact?${new URLSearchParams({ path })}`,
  previewArtifact: (id: string, path: string) => reqJSON<{ content: string; truncated: boolean }>(
    `/requests/${encodeURIComponent(id)}/artifact?${new URLSearchParams({ path, preview: 'true' })}`
  ),

  proposeChange: (payload: {
    request_id?: string | null;
    operations: Array<Record<string, any>>;
    input: string;
    base?: Record<string, number>;
  }) => reqJSON<ProposalItem>('/changes/propose', { method: 'POST', body: JSON.stringify(payload) }),

  commitChange: (
    changeId: string,
    payload?: { override_operations?: Array<Record<string, any>>; input?: string }
  ) =>
    reqJSON<Record<string, any>>(`/changes/${encodeURIComponent(changeId)}/commit`, {
      method: 'POST',
      body: JSON.stringify(payload || {}),
    }),

  discardChange: (changeId: string) =>
    reqJSON<{ discarded: boolean }>(`/changes/${encodeURIComponent(changeId)}`, {
      method: 'DELETE',
    }),

  respondNotification: (id: string, answer: string) =>
    reqJSON<Record<string, any>>(`/notifications/${encodeURIComponent(id)}/respond`, {
      method: 'POST',
      body: JSON.stringify({ answer }),
    }),

  sendSignal: (text: string) =>
    reqJSON<Record<string, any>>('/signals', { method: 'POST', body: JSON.stringify({ text }) }),

  systemStatus: () => reqJSON<Record<string, any>>('/system/status'),

  updateCategories: (
    categories: Record<
      string,
      { backend: string; args: string[]; fallbacks: Array<{ backend: string; args: string[] }> }
    >
  ) =>
    reqJSON<{ categories: Record<string, any>; persisted: boolean }>('/system/categories', {
      method: 'PUT',
      body: JSON.stringify({ categories }),
    }),

  memoryIndex: (q?: string) =>
    reqJSON<{ items: Array<Record<string, any>> }>(
      q ? `/memory?q=${encodeURIComponent(q)}` : '/memory'
    ),

  memoryRead: (path: string) =>
    reqJSON<{ path: string; content: string; hash?: string }>(
      `/memory/doc?path=${encodeURIComponent(path)}`
    ),

  memoryWrite: (payload: { path: string; content: string; expected_hash?: string }) =>
    reqJSON<Record<string, any>>('/memory/doc', { method: 'PUT', body: JSON.stringify(payload) }),

  chatHarnesses: () => reqJSON<{ items: HarnessOption[]; default_id: string; default_workspace?: string }>('/chat/harnesses'),

  chatModels: (presetId?: string, refresh = false) => {
    const params = new URLSearchParams();
    if (presetId) params.set('preset_id', presetId);
    if (refresh) params.set('refresh', 'true');
    const qs = params.toString();
    return reqJSON<import('../types').BackendModelsPayload>(qs ? `/chat/models?${qs}` : '/chat/models');
  },

  setActiveHarness: (presetId: string) =>
    reqJSON<{ preset_id: string; persisted: boolean }>('/chat/harness', {
      method: 'PUT',
      body: JSON.stringify({ preset_id: presetId }),
    }),

  listThreads: (scopeKey?: string) =>
    reqJSON<{ items: ChatThread[] }>(
      scopeKey ? `/chat/threads?scope_key=${encodeURIComponent(scopeKey)}` : '/chat/threads'
    ),

  createThread: (payload: {
    thread_id?: string;
    scope_key?: string;
    kind: string;
    title: string;
    subtitle?: string;
    request_id?: string | null;
    question_id?: string | null;
    harness_preset_id?: string | null;
    mode?: 'ancor' | 'workspace';
    cwd?: string | null;
    force_new?: boolean;
  }) => reqJSON<ChatThread>('/chat/threads', { method: 'POST', body: JSON.stringify(payload) }),

  updateThread: (
    threadId: string,
    payload: { mode?: 'ancor' | 'workspace'; cwd?: string | null; model?: string | null; reasoning_effort?: string | null }
  ) =>
    reqJSON<ChatThread>(`/chat/threads/${encodeURIComponent(threadId)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),

  uploadThreadAttachment: (
    threadId: string,
    payload: { filename: string; mime: string; data_base64: string }
  ) =>
    reqJSON<{ id: string; name: string; mime: string; size: number; path: string; url: string }>(
      `/chat/threads/${encodeURIComponent(threadId)}/uploads`,
      { method: 'POST', body: JSON.stringify(payload) }
    ),

  recallThreadMessage: (threadId: string, messageId: number) =>
    reqJSON<{
      thread_id: string;
      truncated_from_id: number;
      deleted_count: number;
      turns_removed: number;
      rollback_strategy: string;
      discarded_proposal_ids: string[];
      retained_committed_proposal_ids: string[];
    }>(`/chat/threads/${encodeURIComponent(threadId)}/messages/${messageId}/recall`, {
      method: 'POST',
    }),

  async editThreadMessage(
    threadId: string,
    messageId: number,
    payload: { content: string; preset_id?: string | null; client_message_id: string; attachments?: Array<Record<string, any>> },
    onEvent: (ev: Record<string, any>) => void,
    signal?: AbortSignal
  ): Promise<void> {
    const res = await fetch(`${BASE}/chat/threads/${encodeURIComponent(threadId)}/messages/${messageId}/edit`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal,
    });
    if (!res.ok || !res.body) {
      let detail = `HTTP ${res.status}`;
      try {
        const j = await res.json();
        if (j?.detail) detail = j.detail;
      } catch {
        /* ignore */
      }
      throw new Error(detail);
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const chunks = buffer.split('\n\n');
      buffer = chunks.pop() || '';
      for (const chunk of chunks) {
        for (const line of chunk.split('\n')) {
          if (line.startsWith('data: ')) {
            try {
              onEvent(JSON.parse(line.slice(6)));
            } catch {
              /* ignore malformed frame */
            }
          }
        }
      }
    }
  },

  getThreadMessages: (threadId: string) =>
    reqJSON<{
      thread: ChatThread;
      messages: ChatMessage[];
      proposals: Record<string, ProposalItem>;
    }>(`/chat/threads/${encodeURIComponent(threadId)}/messages`),

  cancelThreadTurn: (threadId: string) =>
    reqJSON<{ cancelled: boolean }>(`/chat/threads/${encodeURIComponent(threadId)}/cancel`, {
      method: 'POST',
    }),

  async reattachThreadTurn(
    threadId: string,
    onEvent: (ev: Record<string, any>) => void,
    signal?: AbortSignal
  ): Promise<boolean> {
    const res = await fetch(`${BASE}/chat/threads/${encodeURIComponent(threadId)}/live`, {
      method: 'GET',
      signal,
    });
    const ct = res.headers.get('content-type') || '';
    if (!res.ok || !res.body || !ct.includes('text/event-stream')) {
      return false;
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const chunks = buffer.split('\n\n');
      buffer = chunks.pop() || '';
      for (const chunk of chunks) {
        for (const line of chunk.split('\n')) {
          if (line.startsWith('data: ')) {
            try {
              onEvent(JSON.parse(line.slice(6)));
            } catch {
              /* ignore */
            }
          }
        }
      }
    }
    return true;
  },

  async streamThreadMessage(
    threadId: string,
    payload: { content: string; preset_id?: string | null; client_message_id: string; attachments?: Array<Record<string, any>> },
    onEvent: (ev: Record<string, any>) => void,
    signal?: AbortSignal
  ): Promise<void> {
    const res = await fetch(`${BASE}/chat/threads/${encodeURIComponent(threadId)}/messages`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal,
    });
    if (!res.ok || !res.body) {
      throw new Error(`HTTP ${res.status}`);
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const chunks = buffer.split('\n\n');
      buffer = chunks.pop() || '';
      for (const chunk of chunks) {
        for (const line of chunk.split('\n')) {
          if (line.startsWith('data: ')) {
            try {
              onEvent(JSON.parse(line.slice(6)));
            } catch {
              /* ignore malformed frame */
            }
          }
        }
      }
    }
  },
};
