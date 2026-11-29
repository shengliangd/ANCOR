import React, { useCallback, useEffect, useRef, useState } from 'react';
import { api } from './api/client';
import { ChatSurface } from './components/ChatSurface';
import { BrandMark, Icons } from './components/Icons';
import { InboxView } from './components/InboxView';
import { RequestsView } from './components/RequestsView';
import { RuntimeView } from './components/RuntimeView';
import { useDraft } from './useDraft';
import type {
  ChatThread,
  HarnessOption,
  InboxPayload,
  NavTab,
  RequestDetailPayload,
  RequestSummary,
  ThemeMode,
  UiMode,
} from './types';

function useIsMobile() {
  const [isMobile, setIsMobile] = useState(() =>
    typeof window !== 'undefined' ? window.innerWidth < 768 : false
  );
  useEffect(() => {
    const mq = window.matchMedia('(max-width: 767px)');
    const onChange = () => setIsMobile(mq.matches);
    mq.addEventListener('change', onChange);
    return () => mq.removeEventListener('change', onChange);
  }, []);
  return isMobile;
}

export function App() {
  const isMobile = useIsMobile();

  const [theme, setTheme] = useState<ThemeMode>(() =>
    document.documentElement.dataset.theme === 'light' ? 'light' : 'dark'
  );
  const [uiMode, setUiMode] = useState<UiMode>(() => {
    try {
      return localStorage.getItem('ancor.uiMode') === 'advanced' ? 'advanced' : 'simple';
    } catch {
      return 'simple';
    }
  });
  const [nav, setNav] = useState<NavTab>('inbox');

  const [inbox, setInbox] = useState<InboxPayload | null>(null);
  const [requests, setRequests] = useState<RequestSummary[]>([]);
  const requestSelection = useDraft<string | null>('selected-request', null);
  const selectedReqId = requestSelection.value;
  const setSelectedReqId = requestSelection.set;
  const [reqDetail, setReqDetail] = useState<RequestDetailPayload | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const detailLoadId = useRef(0);
  const [mobileReqDetailOpen, setMobileReqDetailOpen] = useState(false);

  const [harnesses, setHarnesses] = useState<HarnessOption[]>([]);
  const [selectedHarnessId, setSelectedHarnessId] = useState<string>('config-default');

  const handleSelectHarness = useCallback(
    (presetId: string) => {
      setSelectedHarnessId(presetId);
      api.setActiveHarness(presetId).catch(() => {
        /* ignore if read-only config */
      });
    },
    []
  );

  const [globalThread, setGlobalThread] = useState<ChatThread | null>(null);
  const [drawerThread, setDrawerThread] = useState<{
    thread: ChatThread;
    greeting?: string;
    quickPrompts?: string[];
  } | null>(null);

  const [toast, setToast] = useState<string | null>(null);
  const showToast = useCallback((msg: string) => {
    setToast(msg);
  }, []);

  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 2600);
    return () => clearTimeout(t);
  }, [toast]);

  // Apply theme
  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    try {
      localStorage.setItem('ancor.theme', theme);
    } catch {
      /* ignore */
    }
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute('content', theme === 'light' ? '#F7F6F2' : '#0B121B');
  }, [theme]);

  // Persist UI mode
  useEffect(() => {
    try {
      localStorage.setItem('ancor.uiMode', uiMode);
    } catch {
      /* ignore */
    }
    if (uiMode === 'simple' && nav === 'runtime') {
      setNav('inbox');
    }
  }, [uiMode, nav]);

  const refreshAll = useCallback(async () => {
    try {
      const [boot, inb, reqs] = await Promise.all([
        api.bootstrap(),
        api.inbox(),
        api.listRequests(true),
      ]);
      setHarnesses(boot.harnesses || []);
      setSelectedHarnessId(boot.default_harness_id || 'config-default');
      setInbox(inb);
      setRequests(reqs.items || []);
      setSelectedReqId((prev) => {
        if (prev && reqs.items.some((r) => r.id === prev)) return prev;
        return reqs.items[0]?.id || null;
      });
    } catch {
      /* ignore transient fetch errors */
    }
  }, []);

  const refreshDetail = useCallback(async (id: string | null) => {
    const loadId = ++detailLoadId.current;
    setDetailError(null);
    if (!id) {
      setReqDetail(null);
      setDetailLoading(false);
      return;
    }
    setDetailLoading(true);
    try {
      const d = await api.getRequest(id);
      if (loadId === detailLoadId.current) setReqDetail(d);
    } catch (err: any) {
      if (loadId === detailLoadId.current) {
        setReqDetail(null);
        setDetailError(`需求详情加载失败：${err?.message || err}`);
      }
    } finally {
      if (loadId === detailLoadId.current) setDetailLoading(false);
    }
  }, []);

  useEffect(() => {
    refreshAll();
    api
      .createThread({
        scope_key: 'global',
        kind: 'global',
        title: 'AI 对话',
        subtitle: '全局视角 · 跨需求统筹或自由提问',
      })
      .then(setGlobalThread)
      .catch(() => {});
  }, [refreshAll]);

  useEffect(() => {
    refreshDetail(selectedReqId);
  }, [selectedReqId, refreshDetail]);

  // SSE live sync for DB changes
  useEffect(() => {
    const es = new EventSource('/api/web/stream');
    es.onmessage = (e) => {
      try {
        const msg = JSON.parse(e.data);
        if (msg.type === 'refresh') {
          refreshAll();
          if (selectedReqId) refreshDetail(selectedReqId);
        }
      } catch {
        /* ignore */
      }
    };
    return () => es.close();
  }, [refreshAll, refreshDetail, selectedReqId]);

  const handleDataChanged = useCallback(() => {
    refreshAll();
    if (selectedReqId) refreshDetail(selectedReqId);
  }, [refreshAll, refreshDetail, selectedReqId]);

  async function openContextualThread(opts: {
    scope_key: string;
    kind: string;
    title: string;
    subtitle?: string;
    request_id?: string | null;
    question_id?: string | null;
    greeting?: string;
    quickPrompts?: string[];
  }) {
    try {
      const th = await api.createThread({
        scope_key: opts.scope_key,
        kind: opts.kind,
        title: opts.title,
        subtitle: opts.subtitle,
        request_id: opts.request_id,
        question_id: opts.question_id,
        harness_preset_id: selectedHarnessId,
      });
      setDrawerThread({ thread: th, greeting: opts.greeting, quickPrompts: opts.quickPrompts });
    } catch (err: any) {
      showToast(`无法打开对话：${err?.message || err}`);
    }
  }

  function startNewRequestChat() {
    openContextualThread({
      scope_key: 'create',
      kind: 'create',
      title: '新建需求',
      subtitle: '先聊聊想法，AI 起草后由你微调并确认锚定',
      greeting:
        '说说你想交付什么？不用按格式写，告诉我目标、在意哪些边界或涉及哪些目录即可，我会先核实背景再给你出一份可直接修改的确认卡。',
    });
  }

  function startQuestionChat(requestId: string, questionId: string, requestTitle: string, body: string) {
    openContextualThread({
      scope_key: `question:${questionId}`,
      kind: 'question',
      title: '处理待确认问题',
      subtitle: requestTitle,
      request_id: requestId,
      question_id: questionId,
      greeting: `当前待确认问题：\n${body}\n\n你可以让我先去查相关文件或背景再给建议，也可以直接告诉我你的决定，我来为你起草回复提案。`,
    });
  }

  function startAcceptanceFeedbackChat(requestId: string, requestTitle: string) {
    openContextualThread({
      scope_key: `acceptance:${requestId}`,
      kind: 'request_changes',
      title: '讨论修改意见',
      subtitle: requestTitle,
      request_id: requestId,
      greeting: '有哪些地方还不符合预期？告诉我你的意见，我帮你整理成清晰的退回修改提案，确认后就会继续推进。',
    });
  }

  function startRequestChat(requestId: string, requestTitle: string) {
    openContextualThread({
      scope_key: `request:${requestId}`,
      kind: 'revise',
      title: '调整需求',
      subtitle: requestTitle,
      request_id: requestId,
      greeting: '你想怎么调整这份需求，或者想了解哪部分进展？直接说，涉及正式改动我会先给出可编辑的确认卡。',
    });
  }

  function openRequest(id: string) {
    setSelectedReqId(id);
    setNav('requests');
    setMobileReqDetailOpen(true);
    if (isMobile) setDrawerThread(null);
  }

  const inboxCount = inbox?.total || 0;
  const isAdv = uiMode === 'advanced';
  const mobileTitleMap: Record<NavTab, string> = {
    inbox: '待你处理',
    requests: '需求',
    ai: 'AI 对话',
    runtime: '系统与记忆',
  };

  return (
    <div className="app-shell">
      {/* PC Left Navigation Rail */}
      <nav className="nav-rail" aria-label="主导航">
        <div className="brand-mark" title="ANCOR">
          <BrandMark theme={theme} size={30} />
        </div>

        <button
          type="button"
          className={`rail-item ${nav === 'inbox' ? 'active' : ''}`}
          onClick={() => setNav('inbox')}
        >
          {Icons.inbox}
          <span>待办</span>
          {inboxCount > 0 && <span className="nav-badge">{inboxCount}</span>}
        </button>

        <button
          type="button"
          className={`rail-item ${nav === 'requests' ? 'active' : ''}`}
          onClick={() => setNav('requests')}
        >
          {Icons.reqs}
          <span>需求</span>
        </button>

        <button
          type="button"
          className={`rail-item subtle ${nav === 'ai' ? 'active' : ''}`}
          title="独立全局对话（处理具体事项建议直接在待办或需求内发起）"
          onClick={() => {
            setNav('ai');
            setDrawerThread(null);
          }}
        >
          {Icons.chat}
          <span>对话</span>
        </button>

        {isAdv && (
          <button
            type="button"
            className={`rail-item ${nav === 'runtime' ? 'active' : ''}`}
            onClick={() => setNav('runtime')}
          >
            {Icons.runtime}
            <span>系统</span>
          </button>
        )}

        <div className="rail-spacer" />

        <button
          type="button"
          className="rail-item"
          title={isAdv ? '当前：高级模式（点击切回简洁模式）' : '当前：简洁模式（点击切至高级模式）'}
          onClick={() => setUiMode(isAdv ? 'simple' : 'advanced')}
        >
          {Icons.sliders}
          <span>{isAdv ? '高级' : '简洁'}</span>
        </button>

        <button
          type="button"
          className="rail-item"
          title={theme === 'dark' ? '当前：黑夜主题（点击切至白天主题）' : '当前：白天主题（点击切至黑夜主题）'}
          onClick={() => setTheme(theme === 'dark' ? 'light' : 'dark')}
        >
          <span style={{ fontSize: 15, lineHeight: 1 }}>{theme === 'dark' ? '☾' : '☀'}</span>
          <span>{theme === 'dark' ? '黑夜' : '白天'}</span>
        </button>
      </nav>

      {/* Mobile Top Header */}
      {!(nav === 'requests' && mobileReqDetailOpen) && (
        <header className="mobile-header">
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <BrandMark theme={theme} size={24} />
            <span style={{ fontWeight: 700, fontSize: 15 }}>{mobileTitleMap[nav]}</span>
          </div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
            <button
              type="button"
              className="btn btn-sm btn-ghost"
              onClick={() => setUiMode(isAdv ? 'simple' : 'advanced')}
            >
              {isAdv ? '高级' : '简洁'}
            </button>
            <button
              type="button"
              className="btn btn-sm btn-ghost btn-icon"
              title={theme === 'dark' ? '当前：黑夜主题（点击切至白天主题）' : '当前：白天主题（点击切至黑夜主题）'}
              onClick={() => setTheme(theme === 'dark' ? 'light' : 'dark')}
            >
              {theme === 'dark' ? '☾' : '☀'}
            </button>
          </div>
        </header>
      )}

      {/* Main Content Area */}
      {nav === 'inbox' && (
        <main className="main-col">
          <InboxView
            inbox={inbox}
            requests={requests}
            onNewRequest={startNewRequestChat}
            onBrowseRequests={() => { setNav('requests'); setMobileReqDetailOpen(false); }}
            onRefresh={handleDataChanged}
            onOpenRequest={openRequest}
            onDiscussQuestion={startQuestionChat}
            onDiscussAcceptanceFeedback={startAcceptanceFeedbackChat}
            onToast={showToast}
          />
        </main>
      )}

      {nav === 'requests' && (
        <RequestsView
          uiMode={uiMode}
          isMobile={isMobile}
          requests={requests}
          selectedReqId={selectedReqId}
          detail={reqDetail}
          detailError={detailError}
          detailLoading={detailLoading}
          onRetryDetail={() => refreshDetail(selectedReqId)}
          mobileDetailOpen={mobileReqDetailOpen}
          onSelectRequest={(id) => {
            setSelectedReqId(id);
            setMobileReqDetailOpen(true);
          }}
          onMobileBack={() => setMobileReqDetailOpen(false)}
          onRefresh={handleDataChanged}
          onNewRequest={startNewRequestChat}
          onDiscussRequest={startRequestChat}
          onDiscussQuestion={startQuestionChat}
          onDiscussAcceptanceFeedback={startAcceptanceFeedbackChat}
          onToast={showToast}
        />
      )}

      {nav === 'ai' && globalThread && (
        <ChatSurface
          thread={globalThread}
          isDrawer={false}
          isMobile={isMobile}
          harnesses={harnesses}
          selectedHarnessId={selectedHarnessId}
          greeting="这里是独立 AI 对话入口。处理具体问题或某个需求时，也可以直接在对应卡片上发起上下文对话；这里适合跨需求统筹或自由提问。"
          onSelectHarness={handleSelectHarness}
          onSwitchThread={(th) => setGlobalThread(th)}
          onDataChanged={handleDataChanged}
          onOpenRequest={openRequest}
          onToast={showToast}
        />
      )}

      {nav === 'runtime' && isAdv && (
        <main className="main-col">
          <RuntimeView
            harnesses={harnesses}
            selectedHarnessId={selectedHarnessId}
            onSelectHarness={handleSelectHarness}
            onToast={showToast}
          />
        </main>
      )}

      {/* On-Demand Contextual AI Drawer */}
      {drawerThread && nav !== 'ai' && (
        <ChatSurface
          thread={drawerThread.thread}
          isDrawer={true}
          isMobile={isMobile}
          harnesses={harnesses}
          selectedHarnessId={selectedHarnessId}
          greeting={drawerThread.greeting}
          quickPrompts={drawerThread.quickPrompts}
          onSelectHarness={handleSelectHarness}
          onSwitchThread={(th) => setDrawerThread((prev) => (prev ? { ...prev, thread: th } : null))}
          onClose={() => setDrawerThread(null)}
          onDataChanged={handleDataChanged}
          onOpenRequest={openRequest}
          onToast={showToast}
        />
      )}

      {/* Mobile Bottom Tab Bar */}
      <nav
        className="mobile-bottom-nav"
        style={{ gridTemplateColumns: `repeat(${isAdv ? 4 : 3}, 1fr)` }}
        aria-label="移动端导航"
      >
        <button
          type="button"
          className={`m-tab ${nav === 'inbox' ? 'active' : ''}`}
          onClick={() => {
            setNav('inbox');
            setDrawerThread(null);
          }}
        >
          <span style={{ position: 'relative', display: 'inline-flex' }}>
            {Icons.inbox}
            {inboxCount > 0 && (
              <span className="nav-badge" style={{ top: -5, right: -9 }}>
                {inboxCount}
              </span>
            )}
          </span>
          <span>待办</span>
        </button>

        <button
          type="button"
          className={`m-tab ${nav === 'requests' ? 'active' : ''}`}
          onClick={() => {
            setNav('requests');
            setDrawerThread(null);
          }}
        >
          {Icons.reqs}
          <span>需求</span>
        </button>

        <button
          type="button"
          className={`m-tab ${nav === 'ai' ? 'ai-active' : ''}`}
          onClick={() => {
            setNav('ai');
            setDrawerThread(null);
          }}
        >
          {Icons.chat}
          <span>对话</span>
        </button>

        {isAdv && (
          <button
            type="button"
            className={`m-tab ${nav === 'runtime' ? 'active' : ''}`}
            onClick={() => {
              setNav('runtime');
              setDrawerThread(null);
            }}
          >
            {Icons.runtime}
            <span>系统</span>
          </button>
        )}
      </nav>

      {toast && <div className="toast">{toast}</div>}
    </div>
  );
}
