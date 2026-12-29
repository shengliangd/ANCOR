import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api } from './api/client';
import { ChatSurface } from './components/ChatSurface';
import { BrandMark, Icons } from './components/Icons';
import { InboxView } from './components/InboxView';
import { RequestsView } from './components/RequestsView';
import { HealthNotice, useHealth } from './components/Health';
import { RuntimeView } from './components/RuntimeView';
import { useDraft } from './useDraft';
import type {
  ChatThread,
  HandledInboxItem,
  HarnessOption,
  InboxPayload,
  NavTab,
  ProposalItem,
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

interface ThreadSession {
  thread: ChatThread;
  greeting?: string;
  quickPrompts?: string[];
}

type DrawerTab = 'requests' | 'inbox';

export function App() {
  const isMobile = useIsMobile();
  const health = useHealth();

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
  const suppressAutoSelectRef = useRef(false);
  const [mobileReqDetailOpen, setMobileReqDetailOpen] = useState(false);

  const [harnesses, setHarnesses] = useState<HarnessOption[]>([]);
  const [selectedHarnessId, setSelectedHarnessId] = useState<string>('config-default');

  const handleSelectHarness = useCallback((presetId: string) => {
    setSelectedHarnessId(presetId);
    api.setActiveHarness(presetId).catch(() => {
      /* ignore if read-only config */
    });
  }, []);

  const [globalThread, setGlobalThread] = useState<ChatThread | null>(null);
  const [drawersByNav, setDrawersByNav] = useState<Partial<Record<DrawerTab, ThreadSession>>>({});
  const [justUpdatedReq, setJustUpdatedReq] = useState<{ id: string; token: number } | null>(null);
  const [handledItems, setHandledItems] = useState<HandledInboxItem[]>(() => {
    try {
      const raw = localStorage.getItem('ancor.handledInbox');
      const parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) ? parsed : [];
    } catch {
      return [];
    }
  });

  const recordHandledItem = useCallback((item: Omit<HandledInboxItem, 'ts'>) => {
    setHandledItems((prev) => {
      const next: HandledInboxItem[] = [
        { ...item, ts: Date.now() },
        ...prev.filter((x) => x.id !== item.id),
      ].slice(0, 30);
      try {
        localStorage.setItem('ancor.handledInbox', JSON.stringify(next));
      } catch {
        /* ignore */
      }
      return next;
    });
  }, []);

  const activeDrawerTab: DrawerTab | null = nav === 'requests' || nav === 'inbox' ? nav : null;
  const drawerThread: ThreadSession | null = activeDrawerTab ? drawersByNav[activeDrawerTab] || null : null;

  const setDrawerForTab = useCallback((tab: DrawerTab, updater: ThreadSession | null | ((prev: ThreadSession | null) => ThreadSession | null)) => {
    setDrawersByNav((prev) => {
      const current = prev[tab] || null;
      const next = typeof updater === 'function' ? updater(current) : updater;
      if (next === current) return prev;
      if (!next) {
        const copy = { ...prev };
        delete copy[tab];
        return copy;
      }
      return { ...prev, [tab]: next };
    });
  }, []);

  const [toast, setToast] = useState<string | null>(null);
  const showToast = useCallback((msg: string) => {
    setToast(msg);
  }, []);

  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 2600);
    return () => clearTimeout(t);
  }, [toast]);

  useEffect(() => {
    if (!justUpdatedReq) return;
    const t = setTimeout(() => setJustUpdatedReq(null), 2400);
    return () => clearTimeout(t);
  }, [justUpdatedReq]);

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
        if (suppressAutoSelectRef.current) return null;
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

  const openContextualThread = useCallback(
    async (opts: {
      targetTab: DrawerTab;
      scope_key: string;
      kind: string;
      title: string;
      subtitle?: string;
      request_id?: string | null;
      question_id?: string | null;
      greeting?: string;
      quickPrompts?: string[];
    }) => {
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
        setDrawerForTab(opts.targetTab, { thread: th, greeting: opts.greeting, quickPrompts: opts.quickPrompts });
      } catch (err: any) {
        showToast(`无法打开对话：${err?.message || err}`);
      }
    },
    [selectedHarnessId, showToast, setDrawerForTab]
  );

  function startNewRequestChat(targetTab: DrawerTab = nav === 'inbox' ? 'inbox' : 'requests') {
    if (targetTab === 'requests') {
      suppressAutoSelectRef.current = true;
      setSelectedReqId(null);
      setMobileReqDetailOpen(false);
    }
    openContextualThread({
      targetTab,
      scope_key: 'create',
      kind: 'create',
      title: '新建需求',
      subtitle: '先聊聊想法，AI 起草后由你微调并确认锚定',
      greeting:
        '说说你想交付什么？不用按格式写，告诉我目标、在意哪些边界或涉及哪些目录即可，我会先核实背景再给你出一份可直接修改的确认卡。',
    });
  }

  function startQuestionChat(targetTab: DrawerTab, requestId: string, questionId: string, requestTitle: string, body: string) {
    openContextualThread({
      targetTab,
      scope_key: `question:${questionId}`,
      kind: 'question',
      title: '处理待确认问题',
      subtitle: requestTitle,
      request_id: requestId,
      question_id: questionId,
      greeting: `当前待确认问题：\n${body}\n\n你可以让我先去查相关文件或背景再给建议，也可以直接告诉我你的决定，我来为你起草回复提案。`,
    });
  }

  function startAcceptanceFeedbackChat(targetTab: DrawerTab, requestId: string, requestTitle: string) {
    openContextualThread({
      targetTab,
      scope_key: `acceptance:${requestId}`,
      kind: 'request_changes',
      title: '讨论修改意见',
      subtitle: requestTitle,
      request_id: requestId,
      greeting: '有哪些地方还不符合预期？告诉我你的意见，我帮你整理成清晰的退回修改提案，确认后就会继续推进。',
    });
  }

  const startRequestChat = useCallback(
    (requestId: string, requestTitle: string) => {
      openContextualThread({
        targetTab: 'requests',
        scope_key: `request:${requestId}`,
        kind: 'revise',
        title: '调整需求',
        subtitle: requestTitle,
        request_id: requestId,
        greeting: '你想怎么调整这份需求，或者想了解哪部分进展？直接说，涉及正式改动我会先给出可编辑的确认卡。',
      });
    },
    [openContextualThread]
  );

  // Sync the 'requests' tab drawer when switching/clearing requests inside Requests view
  const requestsDrawer = drawersByNav.requests || null;
  useEffect(() => {
    if (!requestsDrawer || nav !== 'requests') return;
    if (requestsDrawer.thread.kind === 'create') return;
    if (!selectedReqId) {
      setDrawerForTab('requests', null);
      return;
    }
    if (requestsDrawer.thread.request_id === selectedReqId) return;
    const target = requests.find((r) => r.id === selectedReqId);
    if (!target) return;
    startRequestChat(target.id, target.title);
  }, [selectedReqId, nav, requestsDrawer?.thread.request_id, requestsDrawer?.thread.kind, requests, startRequestChat, setDrawerForTab]);

  function switchNav(next: NavTab) {
    setNav(next);
  }

  function openRequest(id: string) {
    suppressAutoSelectRef.current = false;
    setSelectedReqId(id);
    setNav('requests');
    setMobileReqDetailOpen(true);
    if (isMobile) setDrawerForTab('requests', null);
  }

  // Right -> Left instant focus & visual pulse after committing a proposal in chat
  const handleProposalCommitted = useCallback(
    (result: Record<string, any>, proposal: ProposalItem, sourceTab: DrawerTab | null) => {
      refreshAll();
      const targetReqId = typeof result?.request_id === 'string' ? result.request_id : proposal.request_id;
      const ops = proposal.operations || [];
      const reqTitle =
        proposal.request_title ||
        (targetReqId ? requests.find((r) => r.id === targetReqId)?.title : '') ||
        '需求更新';

      // Record handled inbox actions (acceptance feedback, acceptance, question replies)
      const feedbackOp = ops.find((o) => o.op === 'request_changes');
      const acceptOp = ops.find((o) => o.op === 'accept');
      const replyOp = ops.find((o) => o.op === 'reply' || o.op === 'resolve_question');
      if (feedbackOp) {
        recordHandledItem({
          id: `reqchg:${result?.change_id || proposal.id}`,
          tag: '已反馈',
          title: reqTitle,
          detail: feedbackOp.feedback || '已提交修改意见，需求将继续推进',
          requestId: targetReqId,
        });
      } else if (acceptOp) {
        recordHandledItem({
          id: `accept:${targetReqId || proposal.id}`,
          tag: '已验收',
          title: reqTitle,
          detail: '已确认验收并结项',
          requestId: targetReqId,
        });
      } else if (replyOp) {
        recordHandledItem({
          id: `q:${replyOp.question_id || proposal.id}`,
          tag: '已回复',
          title: reqTitle,
          detail: replyOp.body || replyOp.reason || '已回复待确认问题',
          requestId: targetReqId,
          questionId: replyOp.question_id || null,
        });
      }

      if (targetReqId) {
        refreshDetail(targetReqId);
        if (sourceTab) {
          setSelectedReqId(targetReqId);
          setJustUpdatedReq({ id: targetReqId, token: Date.now() });
          if (drawersByNav[sourceTab]?.thread.kind === 'create') {
            setDrawerForTab(sourceTab, null);
            setNav('requests');
            setMobileReqDetailOpen(true);
          }
        }
      } else if (selectedReqId) {
        refreshDetail(selectedReqId);
      }
    },
    [refreshAll, refreshDetail, selectedReqId, setSelectedReqId, drawersByNav, setDrawerForTab, requests, recordHandledItem]
  );

  // Compute active chat context for left-side highlighting & drawer sync bar
  const activeChatContext = useMemo(() => {
    if (!drawerThread || nav === 'ai') return null;
    return {
      requestId: drawerThread.thread.request_id || null,
      questionId: drawerThread.thread.question_id || null,
      kind: drawerThread.thread.kind,
    };
  }, [drawerThread, nav]);

  const leftSelectedReq = useMemo(
    () => (nav === 'requests' && selectedReqId ? requests.find((r) => r.id === selectedReqId) || null : null),
    [nav, selectedReqId, requests]
  );

  const drawerIsStale = useMemo(() => {
    if (!drawerThread || !inbox) return false;
    const th = drawerThread.thread;
    if (th.kind === 'question' && th.question_id) {
      return !inbox.questions.some((q) => q.id === th.question_id && (q.replies || []).length === 0);
    }
    if (th.kind === 'request_changes' && th.request_id) {
      return !inbox.acceptances.some((a) => a.request.id === th.request_id);
    }
    return false;
  }, [drawerThread, inbox]);

  const inboxCount = useMemo(() => {
    if (!inbox) return 0;
    const pendingQuestions = (inbox.questions || []).filter((q) => (q.replies || []).length === 0).length;
    return (
      (inbox.proposals || []).length +
      pendingQuestions +
      (inbox.acceptances || []).length +
      (inbox.notifications || []).length
    );
  }, [inbox]);

  const normalizedRequests = useMemo(() => {
    if (!inbox) return requests;
    const pendingByReq = new Map<string, number>();
    for (const q of inbox.questions || []) {
      if ((q.replies || []).length === 0) {
        pendingByReq.set(q.request_id, (pendingByReq.get(q.request_id) || 0) + 1);
      }
    }
    return requests.map((r) => ({
      ...r,
      open_questions_count: pendingByReq.get(r.id) || 0,
    }));
  }, [requests, inbox]);
  const isAdv = uiMode === 'advanced';
  const mobileTitleMap: Record<NavTab, string> = {
    inbox: '待你处理',
    requests: '需求',
    ai: 'AI 对话',
    runtime: '系统与记忆',
  };

  return (
    <>
    <HealthNotice health={health} />
    <div className="app-shell">
      {/* PC Left Navigation Rail */}
      <nav className="nav-rail" aria-label="主导航">
        <div className="brand-mark" title="ANCOR">
          <BrandMark theme={theme} size={30} />
        </div>

        <button
          type="button"
          className={`rail-item ${nav === 'requests' ? 'active' : ''}`}
          onClick={() => switchNav('requests')}
        >
          {Icons.reqs}
          <span>需求</span>
        </button>

        <button
          type="button"
          className={`rail-item ${nav === 'inbox' ? 'active' : ''}`}
          onClick={() => switchNav('inbox')}
        >
          {Icons.inbox}
          <span>待办</span>
          {inboxCount > 0 && <span className="nav-badge">{inboxCount}</span>}
        </button>

        <button
          type="button"
          className={`rail-item subtle ${nav === 'ai' ? 'active' : ''}`}
          title="独立全局对话（处理具体事项建议直接在待办或需求内发起）"
          onClick={() => switchNav('ai')}
        >
          {Icons.chat}
          <span>对话</span>
        </button>

        {isAdv && (
          <button
            type="button"
            className={`rail-item ${nav === 'runtime' ? 'active' : ''}`}
            onClick={() => switchNav('runtime')}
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
            handledItems={handledItems}
            onRecordHandled={recordHandledItem}
            activeChatContext={activeChatContext}
            onNewRequest={() => startNewRequestChat('inbox')}
            onBrowseRequests={() => { setNav('requests'); setMobileReqDetailOpen(false); }}
            onRefresh={handleDataChanged}
            onOpenRequest={openRequest}
            onDiscussQuestion={(reqId, qId, title, body) => startQuestionChat('inbox', reqId, qId, title, body)}
            onDiscussAcceptanceFeedback={(reqId, title) => startAcceptanceFeedbackChat('inbox', reqId, title)}
            onToast={showToast}
          />
        </main>
      )}

      {nav === 'requests' && (
        <RequestsView
          uiMode={uiMode}
          isMobile={isMobile}
          requests={normalizedRequests}
          selectedReqId={selectedReqId}
          detail={reqDetail}
          detailError={detailError}
          detailLoading={detailLoading}
          activeChatContext={activeChatContext}
          isCreatingRequest={drawersByNav.requests?.thread.kind === 'create'}
          justUpdatedToken={justUpdatedReq && justUpdatedReq.id === selectedReqId ? justUpdatedReq.token : null}
          onRetryDetail={() => refreshDetail(selectedReqId)}
          mobileDetailOpen={mobileReqDetailOpen}
          onSelectRequest={(id) => {
            suppressAutoSelectRef.current = id === null;
            setSelectedReqId(id);
            setMobileReqDetailOpen(id !== null);
          }}
          onMobileBack={() => setMobileReqDetailOpen(false)}
          onRefresh={handleDataChanged}
          onNewRequest={() => startNewRequestChat('requests')}
          onDiscussRequest={startRequestChat}
          onDiscussQuestion={(reqId, qId, title, body) => startQuestionChat('requests', reqId, qId, title, body)}
          onDiscussAcceptanceFeedback={(reqId, title) => startAcceptanceFeedbackChat('requests', reqId, title)}
          onToast={showToast}
        />
      )}

      {nav === 'ai' && globalThread && (
        <ChatSurface
          thread={globalThread}
          isDrawer={false}
          isMobile={isMobile}
          theme={theme}
          harnesses={harnesses}
          selectedHarnessId={selectedHarnessId}
          greeting="这里是独立 AI 对话入口。处理具体问题或某个需求时，也可以直接在对应卡片上发起上下文对话；这里适合跨需求统筹或自由提问。"
          onSelectHarness={handleSelectHarness}
          onSwitchThread={(th) => setGlobalThread(th)}
          onDataChanged={handleDataChanged}
          onProposalCommitted={(res, prop) => handleProposalCommitted(res, prop, null)}
          onOpenRequest={openRequest}
          onToast={showToast}
        />
      )}

      {nav === 'runtime' && isAdv && (
        <main className="main-col">
          <RuntimeView
            health={health}
            harnesses={harnesses}
            selectedHarnessId={selectedHarnessId}
            onSelectHarness={handleSelectHarness}
            onToast={showToast}
          />
        </main>
      )}

      {/* On-Demand Contextual AI Drawer (scoped per top-level tab) */}
      {drawerThread && activeDrawerTab && (
        <ChatSurface
          thread={drawerThread.thread}
          isDrawer={true}
          isMobile={isMobile}
          theme={theme}
          harnesses={harnesses}
          selectedHarnessId={selectedHarnessId}
          greeting={drawerThread.greeting}
          quickPrompts={drawerThread.quickPrompts}
          syncMeta={{
            isStale: drawerIsStale,
            leftRequest: leftSelectedReq,
            onSyncToLeft: () => {
              if (leftSelectedReq) {
                startRequestChat(leftSelectedReq.id, leftSelectedReq.title);
              }
            },
          }}
          onSelectHarness={handleSelectHarness}
          onSwitchThread={(th) => setDrawerForTab(activeDrawerTab, (prev) => (prev ? { ...prev, thread: th } : null))}
          onClose={() => setDrawerForTab(activeDrawerTab, null)}
          onDataChanged={handleDataChanged}
          onProposalCommitted={(res, prop) => handleProposalCommitted(res, prop, activeDrawerTab)}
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
          className={`m-tab ${nav === 'requests' ? 'active' : ''}`}
          onClick={() => switchNav('requests')}
        >
          {Icons.reqs}
          <span>需求</span>
        </button>

        <button
          type="button"
          className={`m-tab ${nav === 'inbox' ? 'active' : ''}`}
          onClick={() => switchNav('inbox')}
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
          className={`m-tab ${nav === 'ai' ? 'ai-active' : ''}`}
          onClick={() => switchNav('ai')}
        >
          {Icons.chat}
          <span>对话</span>
        </button>

        {isAdv && (
          <button
            type="button"
            className={`m-tab ${nav === 'runtime' ? 'active' : ''}`}
            onClick={() => switchNav('runtime')}
          >
            {Icons.runtime}
            <span>系统</span>
          </button>
        )}
      </nav>

      {toast && <div className="toast">{toast}</div>}
    </div>
    </>
  );
}
