import React, { useEffect, useMemo, useRef, useState } from 'react';
import XMarkdown from '@ant-design/x-markdown';
import { api } from '../api/client';
import {
  normalizePriority,
  PRIORITY_META,
  PRIORITY_ORDER,
  type ChangeRecord,
  type FieldKey,
  type GoalItem,
  type PriorityLevel,
  type RequestDetailPayload,
  type RequestSummary,
  type StagingOp,
  type UiMode,
} from '../types';
import { Icons } from './Icons';
import { ProposalCard } from './ProposalCard';
import { AcceptanceButton } from './AcceptanceButton';
import { ConfirmDialog } from './ConfirmDialog';
import { Artifacts } from './Artifacts';
import { useDraft, useDraftField } from '../useDraft';
import { DraftStatus } from './DraftStatus';
import {
  createGroup,
  deleteGroup,
  loadRequestOrganization,
  moveRequest,
  organizeRequests,
  renameGroup,
  reorderGroups,
  saveRequestOrganization,
  toggleGroupCollapsed,
  type RequestOrganizationState,
} from './requestOrganization';

const FIELD_ORDER: Array<{ key: FieldKey; label: string }> = [
  { key: 'outcome', label: '目标' },
  { key: 'constraint', label: '约束' },
  { key: 'advice', label: '建议' },
  { key: 'context', label: '背景' },
];

const FIELD_LABEL: Record<string, string> = {
  outcome: '目标',
  constraint: '约束',
  advice: '建议',
  context: '背景',
};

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

function resolveRequestBadge(status: string, openQuestionsCount: number, runningGoalsCount: number) {
  if (status === 'active' && openQuestionsCount > 0 && runningGoalsCount === 0) {
    return {
      primary: { label: '待处理', cls: 'badge-warn', dot: 'var(--warn)' },
      showPendingTag: false,
    };
  }
  return {
    primary: STATUS_META[status] || STATUS_META.active,
    showPendingTag: status === 'active' && openQuestionsCount > 0 && runningGoalsCount > 0,
  };
}

function goalTimestamp(g: GoalItem): number {
  const shifts = g.shifts || [];
  let latest = 0;
  for (const s of shifts) {
    latest = Math.max(latest, s.finished_at || 0, s.started_at || 0);
  }
  const raw = g as any;
  return Math.max(latest, Number(raw.updated_at) || 0, Number(raw.created_at) || 0);
}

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
  if (first === 'title') return '修改需求标题';
  if (first === 'priority') return '调整需求优先级';
  return `修订了 ${ops.length} 项需求内容`;
}

function describeOp(op: Record<string, any>): { tag: string; cls: string; text: string } {
  const kind = op.op;
  const fieldLbl = op.field ? FIELD_LABEL[op.field] || op.field : '';
  if (kind === 'create') {
    const pm = PRIORITY_META[normalizePriority(op.priority)];
    return { tag: '创建', cls: 'badge-ok', text: `${op.title || '初始化需求内容'}（${pm.label}）` };
  }
  if (kind === 'append') return { tag: `新增${fieldLbl ? `·${fieldLbl}` : ''}`, cls: 'badge-ok', text: op.body || '' };
  if (kind === 'replace') return { tag: `修改${fieldLbl ? `·${fieldLbl}` : ''}`, cls: 'badge-warn', text: op.body || '' };
  if (kind === 'invalidate') return { tag: '移除条目', cls: 'badge-err', text: op.old_body || `版本 ${(op.version_id || '').slice(0, 8)}` };
  if (kind === 'title') return { tag: '标题', cls: 'badge-ai', text: op.title || '' };
  if (kind === 'priority') {
    const pm = PRIORITY_META[normalizePriority(op.priority)];
    return { tag: '优先级', cls: pm.cls, text: `调整为${pm.label}` };
  }
  if (kind === 'request_changes') return { tag: '退回修改', cls: 'badge-warn', text: op.feedback || '' };
  if (kind === 'accept') return { tag: '验收', cls: 'badge-ok', text: '验收通过并结项' };
  if (kind === 'pause') return { tag: '暂停', cls: 'badge-warn', text: op.reason || '暂停推进' };
  if (kind === 'resume') return { tag: '恢复', cls: 'badge-ok', text: op.reason || '恢复推进' };
  if (kind === 'cancel') return { tag: '取消', cls: 'badge-err', text: op.reason || '取消需求' };
  return { tag: kind || '变更', cls: '', text: op.body || op.reason || '' };
}

interface SpecVersionSnapshot {
  generation: number;
  changeId: string;
  actor: string;
  timestamp: number;
  title: string;
  summary: string;
  fields: Record<FieldKey, string[]>;
  ops: Array<{ tag: string; cls: string; text: string }>;
  isApproximate: boolean;
}

const CONTENT_OPS = new Set(['create', 'append', 'replace', 'invalidate', 'title']);

function buildSpecVersions(detail: RequestDetailPayload): SpecVersionSnapshot[] {
  const chrono = [...(detail.changes || [])].reverse();
  const snapshots: SpecVersionSnapshot[] = [];
  let fields: Record<FieldKey, string[]> = { outcome: [], constraint: [], advice: [], context: [] };
  let title = detail.request.title;
  let approx = false;

  for (const c of chrono) {
    const ops = c.operations || [];
    const touchesContent = ops.some((o) => CONTENT_OPS.has(o.op)) || Boolean((c.result as any)?.content_changed);
    if (!touchesContent) continue;

    const nextFields: Record<FieldKey, string[]> = {
      outcome: [...fields.outcome],
      constraint: [...fields.constraint],
      advice: [...fields.advice],
      context: [...fields.context],
    };

    for (const op of ops) {
      if (op.op === 'create') {
        if (op.title) title = op.title;
        const f = op.fields || {};
        for (const k of ['outcome', 'constraint', 'advice', 'context'] as FieldKey[]) {
          nextFields[k] = Array.isArray(f[k]) ? [...f[k]] : [];
        }
      } else if (op.op === 'append' && op.field && op.body) {
        const k = op.field as FieldKey;
        if (nextFields[k]) nextFields[k].push(op.body);
      } else if (op.op === 'replace') {
        approx = true;
        const k = (op.field as FieldKey) || 'outcome';
        if (op.body && nextFields[k] && !nextFields[k].includes(op.body)) {
          nextFields[k].push(op.body);
        }
      } else if (op.op === 'invalidate') {
        approx = true;
      } else if (op.op === 'title' && op.title) {
        title = op.title;
      }
    }

    fields = nextFields;
    const gen = c.result?.generation || (snapshots.length ? snapshots[snapshots.length - 1].generation + 1 : 1);
    const existingIdx = snapshots.findIndex((s) => s.generation === gen);
    const snap: SpecVersionSnapshot = {
      generation: gen,
      changeId: c.id,
      actor: c.actor === 'web-user' ? '你' : c.actor,
      timestamp: c.committed_at || c.created_at,
      title,
      summary: summarizeChange(ops),
      fields: nextFields,
      ops: ops.map(describeOp),
      isApproximate: approx,
    };
    if (existingIdx >= 0) {
      snapshots[existingIdx] = snap;
    } else {
      snapshots.push(snap);
    }
  }

  // Ensure current generation is always represented accurately
  const curGen = detail.request.generation || 1;
  const curFields: Record<FieldKey, string[]> = {
    outcome: (detail.fields.outcome || []).map((p) => p.body),
    constraint: (detail.fields.constraint || []).map((p) => p.body),
    advice: (detail.fields.advice || []).map((p) => p.body),
    context: (detail.fields.context || []).map((p) => p.body),
  };
  const curIdx = snapshots.findIndex((s) => s.generation === curGen);
  if (curIdx >= 0) {
    snapshots[curIdx] = {
      ...snapshots[curIdx],
      title: detail.request.title,
      fields: curFields,
      isApproximate: false,
    };
  } else {
    snapshots.push({
      generation: curGen,
      changeId: 'current',
      actor: '当前',
      timestamp: 0,
      title: detail.request.title,
      summary: '当前版本',
      fields: curFields,
      ops: [],
      isApproximate: false,
    });
  }

  return snapshots.sort((a, b) => b.generation - a.generation);
}

interface DeliveryRound {
  id: string;
  label: string;
  roundNum: number;
  timestamp: number;
  summary: string;
  decision?: 'accept' | 'reject' | 'escalate';
  items: RequestDetailPayload['artifacts'];
}

function buildDeliveryVersions(detail: RequestDetailPayload): DeliveryRound[] {
  const byPath = new Map(detail.artifacts.map((a) => [a.path, a]));
  const resolveItems = (raw: Array<{ path?: string; desc?: string }>): RequestDetailPayload['artifacts'] => {
    const out: RequestDetailPayload['artifacts'] = [];
    const seen = new Set<string>();
    for (const item of raw) {
      const p = typeof item === 'string' ? item : item?.path;
      if (!p || seen.has(p)) continue;
      seen.add(p);
      const known = byPath.get(p);
      if (known) {
        out.push({ ...known, desc: (typeof item === 'object' && item?.desc) || known.desc });
      }
    }
    return out;
  };

  const rawRounds: Array<{
    id: string;
    timestamp: number;
    summary: string;
    decision?: 'accept' | 'reject' | 'escalate';
    items: RequestDetailPayload['artifacts'];
  }> = [];

  // 1. Collect rounds from Judge verdicts (each verdict represents a submitted delivery round)
  for (const v of detail.judge_verdicts || []) {
    const rawList: Array<{ path?: string; desc?: string }> =
      v.artifacts && v.artifacts.length > 0
        ? v.artifacts
        : (v.evidence?.artifacts || []).map((p) => ({ path: p }));
    const items = resolveItems(rawList);
    if (items.length > 0) {
      rawRounds.push({
        id: `verdict:${v.id}`,
        timestamp: v.created_at || 0,
        summary: v.decision === 'accept' ? '核验通过' : v.decision === 'reject' ? '核验退回' : '升级待确认',
        decision: v.decision,
        items,
      });
    }
  }

  // 2. Collect rounds from completed goals that produced artifacts (if not identical to an existing round)
  const existingKeys = new Set(rawRounds.map((r) => r.items.map((i) => i.path).sort().join('|')));
  for (const g of detail.goals || []) {
    const gArtifacts = ((g as any).result?.artifacts || []) as Array<{ path?: string; desc?: string }>;
    const items = resolveItems(gArtifacts);
    if (items.length === 0) continue;
    const key = items.map((i) => i.path).sort().join('|');
    if (existingKeys.has(key)) continue;
    existingKeys.add(key);
    rawRounds.push({
      id: `goal:${g.goal_id}`,
      timestamp: goalTimestamp(g),
      summary: g.status === 'completed' ? '阶段交付' : '产出文件',
      items,
    });
  }

  // Fallback: single round with all current artifacts
  if (rawRounds.length === 0 && detail.artifacts.length > 0) {
    rawRounds.push({
      id: 'all',
      timestamp: 0,
      summary: '当前交付',
      items: detail.artifacts,
    });
  }

  // Sort oldest-first to assign round numbers, then return newest-first
  rawRounds.sort((a, b) => a.timestamp - b.timestamp);
  const numbered: DeliveryRound[] = rawRounds.map((r, idx) => ({
    ...r,
    roundNum: idx + 1,
    label: `第 ${idx + 1} 版`,
  }));
  return numbered.reverse();
}

interface ActiveChatContext {
  requestId?: string | null;
  questionId?: string | null;
  kind?: string;
}

interface Props {
  uiMode: UiMode;
  isMobile: boolean;
  requests: RequestSummary[];
  selectedReqId: string | null;
  detail: RequestDetailPayload | null;
  detailError: string | null;
  detailLoading: boolean;
  activeChatContext?: ActiveChatContext | null;
  isCreatingRequest?: boolean;
  justUpdatedToken?: number | null;
  onRetryDetail: () => void;
  mobileDetailOpen: boolean;
  onSelectRequest: (id: string | null) => void;
  onMobileBack: () => void;
  onRefresh: () => void;
  onNewRequest: () => void;
  onDiscussRequest: (requestId: string, title: string) => void;
  onDiscussQuestion: (requestId: string, questionId: string, title: string, body: string) => void;
  onDiscussAcceptanceFeedback: (requestId: string, title: string) => void;
  onToast: (msg: string) => void;
}

function formatResourceBadges(usage?: Record<string, number>): Array<{ key: string; label: string }> {
  if (!usage) return [];
  return Object.entries(usage)
    .filter(([, v]) => typeof v === 'number' && v > 0)
    .sort(([a], [b]) => (a === 'gpu' ? -1 : b === 'gpu' ? 1 : a.localeCompare(b)))
    .map(([k, v]) => {
      const num = Number.isInteger(v) ? String(v) : Number(v.toFixed(2)).toString();
      return { key: k, label: `${k.toUpperCase()} ×${num}` };
    });
}

export function RequestsView({
  uiMode,
  isMobile,
  requests,
  selectedReqId,
  detail,
  detailError,
  detailLoading,
  activeChatContext,
  isCreatingRequest = false,
  justUpdatedToken,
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
  const [filter, setFilter] = useState<'open' | 'attention' | 'paused' | 'all'>(() =>
    requests.some(
      (r) => !['accepted', 'cancelled', 'invalidated', 'paused'].includes(r.status)
    )
      ? 'open'
      : 'all'
  );
  const [query, setQuery] = useState('');
  const [orgState, setOrgState] = useState<RequestOrganizationState>(() => loadRequestOrganization());
  const [addingGroup, setAddingGroup] = useState(false);
  const [newGroupName, setNewGroupName] = useState('');
  const [renamingGroupId, setRenamingGroupId] = useState<string | null>(null);
  const [renameGroupName, setRenameGroupName] = useState('');
  const [dragItem, setDragItem] = useState<{ type: 'request' | 'group'; id: string } | null>(null);
  const [dropTarget, setDropTarget] = useState<{
    type: 'request' | 'group' | 'ungrouped';
    id: string | null;
    pos?: 'before' | 'after';
  } | null>(null);
  const [subTab, setSubTab] = useState<'spec' | 'artifacts' | 'progress' | 'goals' | 'judge' | 'audit'>('spec');
  const [viewingGen, setViewingGen] = useState<number | null>(null);
  const [viewingDeliveryId, setViewingDeliveryId] = useState<string | null>(null);
  const lastInitializedReq = useRef<string | null>(null);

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
  const [showPauseConfirm, setShowPauseConfirm] = useState(false);
  const [pauseReason, setPauseReason] = useState('');
  const [pauseError, setPauseError] = useState<string | null>(null);
  const [showPriorityConfirm, setShowPriorityConfirm] = useState(false);
  const [targetPriority, setTargetPriority] = useState<PriorityLevel>('medium');
  const [priorityError, setPriorityError] = useState<string | null>(null);
  const [expandedQuestionId, setExpandedQuestionId] = useState<string | null>(null);
  const [selectedGoalId, setSelectedGoalId] = useState<string | null>(null);
  const [editingTitle, setEditingTitle] = useState(false);
  const [titleDraft, setTitleDraft] = useState('');
  const [renamingTitle, setRenamingTitle] = useState(false);
  const [busy, setBusy] = useState(false);

  const req = detail?.request.id === selectedReqId ? detail.request : undefined;
  const artifactsCount = (detail?.artifacts || []).length;

  // When switching to a different request, choose the most relevant default tab:
  // delivered/accepted requests with artifacts open to Deliverables; active requests open to Spec.
  useEffect(() => {
    if (!req) return;
    if (lastInitializedReq.current === req.id) return;
    lastInitializedReq.current = req.id;
    setViewingGen(null);
    setViewingDeliveryId(null);
    setEditingTitle(false);
    setTitleDraft(req.title);
    if ((req.status === 'awaiting_acceptance' || req.status === 'accepted') && artifactsCount > 0) {
      setSubTab('artifacts');
    } else {
      setSubTab('spec');
    }
  }, [req?.id, req?.status, artifactsCount]);

  // When right-side chat commits a change to this request, jump to latest spec view
  useEffect(() => {
    if (!justUpdatedToken) return;
    setViewingGen(null);
    setSubTab('spec');
  }, [justUpdatedToken]);

  const effectiveTab = useMemo(() => {
    if (subTab === 'artifacts' && artifactsCount === 0) return 'spec';
    if (!isAdv) {
      if (subTab === 'progress' || subTab === 'artifacts') return subTab;
      return 'spec';
    }
    return subTab === 'progress' ? 'goals' : subTab;
  }, [isAdv, subTab, artifactsCount]);

  const specVersions = useMemo(() => (detail ? buildSpecVersions(detail) : []), [detail]);
  const deliveryVersions = useMemo(() => (detail ? buildDeliveryVersions(detail) : []), [detail]);
  const activeDeliveryRound = useMemo(() => {
    if (!deliveryVersions.length) return null;
    if (viewingDeliveryId === 'all') return null;
    return deliveryVersions.find((r) => r.id === viewingDeliveryId) || deliveryVersions[0];
  }, [deliveryVersions, viewingDeliveryId]);
  const activeVersion = useMemo(() => {
    if (!req || viewingGen === null || viewingGen === req.generation) return null;
    return specVersions.find((v) => v.generation === viewingGen) || null;
  }, [req, viewingGen, specVersions]);

  const pausedCount = useMemo(() => requests.filter((r) => r.status === 'paused').length, [requests]);

  const totalResourceSummary = useMemo(() => {
    const totals: Record<string, number> = {};
    let reqCount = 0;
    for (const r of requests) {
      const entries = Object.entries(r.resource_usage || {}).filter(([, v]) => typeof v === 'number' && v > 0);
      if (entries.length) {
        reqCount += 1;
        for (const [k, v] of entries) {
          totals[k] = (totals[k] || 0) + v;
        }
      }
    }
    return { badges: formatResourceBadges(totals), reqCount };
  }, [requests]);

  const filteredRequests = useMemo(() => {
    const q = query.trim().toLowerCase();
    return requests.filter((r) => {
      const isTerm = r.status === 'accepted' || r.status === 'cancelled' || r.status === 'invalidated';
      const isPaused = r.status === 'paused';
      const needsAttn = !isTerm && !isPaused && (r.open_questions_count > 0 || r.status === 'awaiting_acceptance');
      if (filter === 'open' && (isTerm || isPaused)) return false;
      if (filter === 'attention' && !needsAttn) return false;
      if (filter === 'paused' && !isPaused) return false;
      if (q && !`${r.title} ${isAdv ? r.id : ''}`.toLowerCase().includes(q)) return false;
      return true;
    });
  }, [requests, filter, query, isAdv]);

  const organized = useMemo(() => organizeRequests(filteredRequests, orgState), [filteredRequests, orgState]);
  const orgHydratedRef = useRef(false);

  useEffect(() => {
    let cancelled = false;
    api
      .getRequestOrganization()
      .then((remote) => {
        if (cancelled) return;
        orgHydratedRef.current = true;
        const hasRemote =
          remote.groups.length > 0 || remote.ungroupedOrder.length > 0 || remote.ungroupedCollapsed;
        if (hasRemote) {
          setOrgState(remote);
          saveRequestOrganization(remote);
        } else {
          const local = loadRequestOrganization();
          if (local.groups.length > 0 || local.ungroupedOrder.length > 0 || local.ungroupedCollapsed) {
            api.saveRequestOrganization(local).catch(() => {});
          }
        }
      })
      .catch(() => {
        orgHydratedRef.current = true;
      });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    saveRequestOrganization(orgState);
    if (!orgHydratedRef.current) return;
    api.saveRequestOrganization(orgState).catch(() => {});
  }, [orgState]);

  // Clear selection when filter/search hides the currently selected request
  const prevFilterRef = useRef({ filter, query });
  useEffect(() => {
    const changed = prevFilterRef.current.filter !== filter || prevFilterRef.current.query !== query;
    prevFilterRef.current = { filter, query };
    if (!changed || !selectedReqId) return;
    if (!filteredRequests.some((r) => r.id === selectedReqId)) {
      onSelectRequest(null);
    }
  }, [filter, query, filteredRequests, selectedReqId, onSelectRequest]);

  function handleSelect(id: string | null) {
    setSelectedGoalId(null);
    setViewingGen(null);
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
    const r = detail.request;
    draft.set((current) => ({
      ...current,
      base: current.stagingOps.length && current.base ? current.base : {
        generation: r.generation, title_version: r.title_version, control_version: r.control_version,
      },
    }));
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

  function startTitleEdit() {
    if (!req) return;
    setTitleDraft(req.title);
    setEditingTitle(true);
  }

  function cancelTitleEdit() {
    setEditingTitle(false);
    if (req) setTitleDraft(req.title);
  }

  async function saveTitleEdit() {
    if (!req || renamingTitle) return;
    const next = titleDraft.trim();
    if (!next) {
      onToast('需求名称不能为空');
      return;
    }
    if (next.length > 80) {
      onToast('需求名称不能超过 80 个字符');
      return;
    }
    if (next === req.title) {
      setEditingTitle(false);
      return;
    }
    setRenamingTitle(true);
    try {
      await api.renameRequest(req.id, next);
      setEditingTitle(false);
      onToast('已更新需求名称');
      onRefresh();
    } catch (err: any) {
      onToast(`改名失败：${err?.message || err}`);
    } finally {
      setRenamingTitle(false);
    }
  }

  function openPauseConfirm() {
    if (!detail) return;
    setPauseReason('');
    setPauseError(null);
    setShowPauseConfirm(true);
  }

  async function confirmTogglePause() {
    if (!detail) return;
    const isPaused = detail.request.status === 'paused';
    const defaultReason = isPaused ? '用户在网页端恢复推进' : '用户在网页端暂停推进';
    const reason = pauseReason.trim() || defaultReason;
    setBusy(true);
    setPauseError(null);
    try {
      const op = isPaused
        ? { op: 'resume', reason }
        : { op: 'pause', reason };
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
      setShowPauseConfirm(false);
      onToast(isPaused ? '已恢复推进' : '已暂停推进');
      onRefresh();
    } catch (err: any) {
      setPauseError(`操作失败：${err?.message || err}`);
    } finally {
      setBusy(false);
    }
  }

  function openPriorityModal() {
    if (!detail) return;
    setTargetPriority(normalizePriority(detail.request.priority));
    setPriorityError(null);
    setShowPriorityConfirm(true);
  }

  async function confirmPriorityChange() {
    if (!detail) return;
    const currentPrio = normalizePriority(detail.request.priority);
    if (targetPriority === currentPrio) {
      setShowPriorityConfirm(false);
      return;
    }
    setBusy(true);
    setPriorityError(null);
    try {
      const label = PRIORITY_META[targetPriority].label;
      const prop = await api.proposeChange({
        request_id: detail.request.id,
        operations: [{ op: 'priority', priority: targetPriority }],
        input: `用户在网页端调整需求优先级为${label}`,
        base: {
          generation: detail.request.generation,
          title_version: detail.request.title_version,
          control_version: detail.request.control_version,
        },
      });
      await api.commitChange(prop.id);
      setShowPriorityConfirm(false);
      onToast(`已调整优先级为${label}`);
      onRefresh();
    } catch (err: any) {
      setPriorityError(`操作失败：${err?.message || err}`);
    } finally {
      setBusy(false);
    }
  }

  const showRoster = !isMobile || !mobileDetailOpen;
  const showDetail = !isMobile || mobileDetailOpen;

  const allOpenQs = (detail?.questions || []).filter((q) => q.state === 'open');
  const openQs = allOpenQs.filter((q) => (q.replies || []).length === 0);
  const repliedQs = allOpenQs.filter((q) => (q.replies || []).length > 0);
  const runningGoalsCount = (detail?.goals || []).filter((g) => g.status === 'running').length;
  const latestVerdict = detail?.judge_verdicts?.[0];
  const headerBadge = req
    ? resolveRequestBadge(req.status, openQs.length, runningGoalsCount)
    : { primary: STATUS_META.active, showPendingTag: false };
  const st = headerBadge.primary;

  const tabs: Array<{ key: typeof subTab; label: string; count?: number; dot?: boolean; countTone?: 'ok' | 'warn' }> = isAdv
    ? [
        { key: 'spec', label: '需求内容' },
        ...(artifactsCount > 0 ? [{ key: 'artifacts' as const, label: '交付成果', dot: true }] : []),
        { key: 'goals', label: '执行树 Goals', count: openQs.length > 0 ? openQs.length : undefined, countTone: 'warn' as const },
        { key: 'judge', label: '核验 Judge' },
        { key: 'audit', label: '审计 Audit' },
      ]
    : [
        { key: 'spec', label: '需求内容' },
        { key: 'progress', label: '推进进展', count: openQs.length > 0 ? openQs.length : undefined, countTone: 'warn' as const },
        ...(artifactsCount > 0 ? [{ key: 'artifacts' as const, label: '交付成果', dot: true }] : []),
      ];

  const selectedGoal: GoalItem | undefined =
    detail?.goals.find((g) => g.goal_id === selectedGoalId) || detail?.goals[0];

  const editable =
    !!req && !activeVersion && req.status !== 'accepted' && req.status !== 'cancelled' && !req.target_status;

  const emptyFields = useMemo(() => {
    if (!detail || activeVersion) return [];
    return FIELD_ORDER.filter(({ key }) => {
      const pts = detail.fields[key] || [];
      const appended = stagingOps.filter((o) => o.op === 'append' && o.field === key);
      return pts.length === 0 && appended.length === 0 && addingField !== key;
    });
  }, [detail, activeVersion, stagingOps, addingField]);

  const visibleFields = useMemo(() => {
    if (!detail) return [];
    if (activeVersion) {
      return FIELD_ORDER.filter(({ key }) => (activeVersion.fields[key] || []).length > 0);
    }
    return FIELD_ORDER.filter(({ key }) => {
      const pts = detail.fields[key] || [];
      const appended = stagingOps.filter((o) => o.op === 'append' && o.field === key);
      return pts.length > 0 || appended.length > 0 || addingField === key;
    });
  }, [detail, activeVersion, stagingOps, addingField]);

  return (
    <>
      {showRoster && (
        <aside className="roster-col">
          <div style={{ padding: 14, borderBottom: '1px solid var(--border-subtle)', display: 'flex', flexDirection: 'column', gap: 10 }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6 }}>
              <span style={{ fontWeight: 700, fontSize: 15 }}>需求</span>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                <button
                  type="button"
                  className="btn btn-sm"
                  title="新建自定义分组"
                  onClick={() => {
                    setAddingGroup((v) => !v);
                    setNewGroupName('');
                  }}
                >
                  + 分组
                </button>
                <button type="button" className="btn btn-sm btn-human" onClick={onNewRequest}>
                  {Icons.plus} 新建
                </button>
              </div>
            </div>
            {addingGroup && (
              <form
                style={{ display: 'flex', gap: 6 }}
                onSubmit={(e) => {
                  e.preventDefault();
                  if (newGroupName.trim()) {
                    setOrgState((prev) => createGroup(prev, newGroupName));
                  }
                  setAddingGroup(false);
                  setNewGroupName('');
                }}
              >
                <input
                  className="input"
                  style={{ flex: 1, padding: '5px 8px', fontSize: 12.5 }}
                  placeholder="输入分组名称…"
                  autoFocus
                  value={newGroupName}
                  onChange={(e) => setNewGroupName(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Escape') {
                      setAddingGroup(false);
                      setNewGroupName('');
                    }
                  }}
                />
                <button type="submit" className="btn btn-sm btn-human">
                  确定
                </button>
              </form>
            )}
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
                ['paused', pausedCount > 0 ? `已暂停 (${pausedCount})` : '已暂停'],
                ['all', '全部'],
              ] as const).map(([k, lbl]) => (
                <button key={k} type="button" className={filter === k ? 'active' : ''} onClick={() => setFilter(k)}>
                  {lbl}
                </button>
              ))}
            </div>
            {totalResourceSummary.badges.length > 0 && (
              <div
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  gap: 6,
                  flexWrap: 'wrap',
                  padding: '6px 9px',
                  borderRadius: 9,
                  background: 'var(--bg-elevated)',
                  border: '1px solid var(--border-subtle)',
                  fontSize: 11.5,
                }}
              >
                <span style={{ color: 'var(--fg-muted)', fontWeight: 600 }}>
                  集群占用（{totalResourceSummary.reqCount} 个需求）
                </span>
                <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
                  {totalResourceSummary.badges.map((b) => (
                    <span key={b.key} className="badge badge-ai mono" style={{ fontSize: 11, padding: '1px 6px' }}>
                      {b.label}
                    </span>
                  ))}
                </div>
              </div>
            )}
          </div>

          <div
            className="scroll-area"
            style={{ flex: 1, padding: 10, display: 'flex', flexDirection: 'column', gap: 6 }}
            onClick={(e) => {
              if (e.target === e.currentTarget && selectedReqId) {
                handleSelect(null);
              }
            }}
          >
            {(() => {
              const visibleUngroupedIds = organized.ungrouped.map((r) => r.id);
              const renderRequestCard = (item: RequestSummary, groupId: string | null) => {
                const badge = resolveRequestBadge(item.status, item.open_questions_count, item.running_goals_count);
                const ist = badge.primary;
                const prioMeta = PRIORITY_META[normalizePriority(item.priority)];
                const active = item.id === selectedReqId && (!isMobile || mobileDetailOpen);
                const isDragging = dragItem?.type === 'request' && dragItem.id === item.id;
                const isDropBefore = dropTarget?.type === 'request' && dropTarget.id === item.id && dropTarget.pos === 'before';
                const isDropAfter = dropTarget?.type === 'request' && dropTarget.id === item.id && dropTarget.pos === 'after';

                return (
                  <div
                    key={item.id}
                    draggable
                    onDragStart={(e) => {
                      e.stopPropagation();
                      setDragItem({ type: 'request', id: item.id });
                      e.dataTransfer.effectAllowed = 'move';
                      e.dataTransfer.setData('text/plain', item.id);
                    }}
                    onDragOver={(e) => {
                      if (!dragItem || dragItem.type !== 'request' || dragItem.id === item.id) return;
                      e.preventDefault();
                      e.stopPropagation();
                      const rect = e.currentTarget.getBoundingClientRect();
                      const pos = e.clientY - rect.top > rect.height / 2 ? 'after' : 'before';
                      setDropTarget({ type: 'request', id: item.id, pos });
                    }}
                    onDrop={(e) => {
                      if (!dragItem || dragItem.type !== 'request' || dragItem.id === item.id) return;
                      e.preventDefault();
                      e.stopPropagation();
                      const placeAfter = dropTarget?.type === 'request' && dropTarget.id === item.id && dropTarget.pos === 'after';
                      setOrgState((prev) =>
                        moveRequest(prev, dragItem.id, groupId, item.id, placeAfter, visibleUngroupedIds),
                      );
                      setDragItem(null);
                      setDropTarget(null);
                    }}
                    onDragEnd={() => {
                      setDragItem(null);
                      setDropTarget(null);
                    }}
                    onClick={() => handleSelect(item.id)}
                    style={{
                      borderRadius: 11,
                      padding: 12,
                      cursor: 'grab',
                      opacity: isDragging ? 0.45 : 1,
                      background: active ? 'var(--bg-selected)' : 'transparent',
                      border: `1px solid ${active ? 'var(--ai-border)' : 'transparent'}`,
                      borderTop: isDropBefore ? '2px solid var(--ai-border)' : undefined,
                      borderBottom: isDropAfter ? '2px solid var(--ai-border)' : undefined,
                      transition: 'background 140ms ease, opacity 140ms ease',
                    }}
                  >
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6, marginBottom: 4, flexWrap: 'wrap' }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 5, flexWrap: 'wrap' }}>
                        <span className={`badge ${ist.cls}`} style={{ fontSize: 11, padding: '1px 7px' }}>
                          {ist.label}
                        </span>
                        <span className={`badge ${prioMeta.cls}`} style={{ fontSize: 11, padding: '1px 7px' }}>
                          {prioMeta.label}
                        </span>
                        {badge.showPendingTag && (
                          <span className="badge badge-warn" style={{ fontSize: 11, padding: '1px 7px' }}>
                            待确认
                          </span>
                        )}
                        {activeChatContext?.requestId === item.id && (
                          <span className="badge badge-ai" style={{ fontSize: 10.5, padding: '1px 6px' }}>
                            对话中
                          </span>
                        )}
                        {formatResourceBadges(item.resource_usage).map((rb) => (
                          <span
                            key={rb.key}
                            className="badge mono"
                            style={{
                              fontSize: 10.5,
                              padding: '1px 6px',
                              background: 'var(--ai-soft, rgba(65,194,203,0.16))',
                              color: 'var(--ai-fg, var(--fg-primary))',
                              fontWeight: 700,
                            }}
                          >
                            {rb.label}
                          </span>
                        ))}
                      </div>
                      {isAdv && (
                        <span className="mono" style={{ fontSize: 11, color: 'var(--fg-muted)' }}>
                          {item.id.slice(0, 8)} · g{item.generation}
                        </span>
                      )}
                    </div>
                    <div style={{ fontSize: 13.5, fontWeight: 600, lineHeight: 1.4, overflowWrap: 'anywhere' }}>{item.title}</div>
                  </div>
                );
              };

              return (
                <>
                  {organized.grouped.map(({ group, items }) => {
                    const isGroupDrop = dropTarget?.type === 'group' && dropTarget.id === group.id;
                    return (
                      <div key={group.id} style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                        <div
                          draggable
                          onDragStart={(e) => {
                            e.stopPropagation();
                            setDragItem({ type: 'group', id: group.id });
                            e.dataTransfer.effectAllowed = 'move';
                            e.dataTransfer.setData('text/plain', group.id);
                          }}
                          onDragOver={(e) => {
                            if (!dragItem) return;
                            if (dragItem.type === 'group' && dragItem.id === group.id) return;
                            e.preventDefault();
                            e.stopPropagation();
                            setDropTarget({ type: 'group', id: group.id });
                          }}
                          onDrop={(e) => {
                            if (!dragItem) return;
                            e.preventDefault();
                            e.stopPropagation();
                            if (dragItem.type === 'request') {
                              setOrgState((prev) => moveRequest(prev, dragItem.id, group.id, undefined, false, visibleUngroupedIds));
                            } else if (dragItem.type === 'group' && dragItem.id !== group.id) {
                              setOrgState((prev) => reorderGroups(prev, dragItem.id, group.id));
                            }
                            setDragItem(null);
                            setDropTarget(null);
                          }}
                          onDragEnd={() => {
                            setDragItem(null);
                            setDropTarget(null);
                          }}
                          style={{
                            display: 'flex',
                            alignItems: 'center',
                            justifyContent: 'space-between',
                            gap: 6,
                            padding: '5px 8px',
                            borderRadius: 8,
                            fontSize: 12,
                            fontWeight: 600,
                            color: 'var(--fg-secondary)',
                            background: isGroupDrop ? 'var(--bg-selected)' : 'var(--bg-subtle, rgba(128,128,128,0.06))',
                            border: `1px solid ${isGroupDrop ? 'var(--ai-border)' : 'transparent'}`,
                            cursor: 'pointer',
                            userSelect: 'none',
                          }}
                          onClick={() => setOrgState((prev) => toggleGroupCollapsed(prev, group.id))}
                        >
                          <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0, flex: 1 }}>
                            <span style={{ fontSize: 10, color: 'var(--fg-muted)' }}>{group.collapsed ? '▸' : '▾'}</span>
                            {renamingGroupId === group.id ? (
                              <input
                                className="input"
                                style={{ padding: '1px 6px', fontSize: 12, flex: 1 }}
                                autoFocus
                                value={renameGroupName}
                                onClick={(e) => e.stopPropagation()}
                                onChange={(e) => setRenameGroupName(e.target.value)}
                                onBlur={() => {
                                  if (renameGroupName.trim()) {
                                    setOrgState((prev) => renameGroup(prev, group.id, renameGroupName));
                                  }
                                  setRenamingGroupId(null);
                                }}
                                onKeyDown={(e) => {
                                  if (e.key === 'Enter') {
                                    if (renameGroupName.trim()) {
                                      setOrgState((prev) => renameGroup(prev, group.id, renameGroupName));
                                    }
                                    setRenamingGroupId(null);
                                  } else if (e.key === 'Escape') {
                                    setRenamingGroupId(null);
                                  }
                                }}
                              />
                            ) : (
                              <span
                                style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
                                onDoubleClick={(e) => {
                                  e.stopPropagation();
                                  setRenamingGroupId(group.id);
                                  setRenameGroupName(group.name);
                                }}
                                title="双击重命名分组"
                              >
                                {group.name}
                              </span>
                            )}
                            <span style={{ fontSize: 11, color: 'var(--fg-muted)', fontWeight: 400 }}>({items.length})</span>
                          </div>
                          <div style={{ display: 'flex', alignItems: 'center', gap: 4 }} onClick={(e) => e.stopPropagation()}>
                            <button
                              type="button"
                              title="重命名分组"
                              style={{ background: 'none', border: 'none', color: 'var(--fg-muted)', cursor: 'pointer', padding: '0 3px', fontSize: 11 }}
                              onClick={() => {
                                setRenamingGroupId(group.id);
                                setRenameGroupName(group.name);
                              }}
                            >
                              ✎
                            </button>
                            <button
                              type="button"
                              title="删除分组（需求将移回未分组）"
                              style={{ background: 'none', border: 'none', color: 'var(--fg-muted)', cursor: 'pointer', padding: '0 3px', fontSize: 13, lineHeight: 1 }}
                              onClick={() => setOrgState((prev) => deleteGroup(prev, group.id))}
                            >
                              ×
                            </button>
                          </div>
                        </div>
                        {!group.collapsed && (
                          <div style={{ display: 'flex', flexDirection: 'column', gap: 4, paddingLeft: 4 }}>
                            {items.map((item) => renderRequestCard(item, group.id))}
                            {items.length === 0 && (
                              <div style={{ fontSize: 11.5, color: 'var(--fg-muted)', padding: '6px 10px' }}>
                                拖拽需求到此处
                              </div>
                            )}
                          </div>
                        )}
                      </div>
                    );
                  })}

                  {organized.grouped.length > 0 ? (
                    <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                      <div
                        onDragOver={(e) => {
                          if (!dragItem || dragItem.type !== 'request') return;
                          e.preventDefault();
                          e.stopPropagation();
                          setDropTarget({ type: 'ungrouped', id: null });
                        }}
                        onDrop={(e) => {
                          if (!dragItem || dragItem.type !== 'request') return;
                          e.preventDefault();
                          e.stopPropagation();
                          setOrgState((prev) => moveRequest(prev, dragItem.id, null, undefined, false, visibleUngroupedIds));
                          setDragItem(null);
                          setDropTarget(null);
                        }}
                        onClick={() => setOrgState((prev) => toggleGroupCollapsed(prev, null))}
                        style={{
                          display: 'flex',
                          alignItems: 'center',
                          gap: 6,
                          padding: '5px 8px',
                          borderRadius: 8,
                          fontSize: 12,
                          fontWeight: 600,
                          color: 'var(--fg-muted)',
                          background: dropTarget?.type === 'ungrouped' ? 'var(--bg-selected)' : 'transparent',
                          border: `1px solid ${dropTarget?.type === 'ungrouped' ? 'var(--ai-border)' : 'transparent'}`,
                          cursor: 'pointer',
                          userSelect: 'none',
                        }}
                      >
                        <span style={{ fontSize: 10 }}>{orgState.ungroupedCollapsed ? '▸' : '▾'}</span>
                        <span>未分组</span>
                        <span style={{ fontSize: 11, fontWeight: 400 }}>({organized.ungrouped.length})</span>
                      </div>
                      {!orgState.ungroupedCollapsed && organized.ungrouped.map((item) => renderRequestCard(item, null))}
                    </div>
                  ) : (
                    organized.ungrouped.map((item) => renderRequestCard(item, null))
                  )}
                </>
              );
            })()}
            {filteredRequests.length === 0 && (
              <div style={{ textAlign: 'center', padding: '32px 12px', color: 'var(--fg-muted)', fontSize: 13 }}>
                {filter === 'open' && requests.some((r) => r.status === 'paused')
                  ? '暂无进行中的需求，已暂停的需求可在“全部”中查看'
                  : '暂无匹配需求'}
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
                {detailError || (detailLoading ? '正在加载需求详情…' : isCreatingRequest ? '正在右侧与 AI 起草新需求' : '选择左侧需求查看详情')}
              </div>
              {detailError ? (
                <button type="button" className="btn" disabled={detailLoading} onClick={onRetryDetail}>重新加载</button>
              ) : !detailLoading && !isCreatingRequest && (
                <button type="button" className="btn btn-human" onClick={onNewRequest}>
                  {Icons.plus} 和 AI 一起创建新需求
                </button>
              )}
            </div>
          ) : (
            <>
              <header className="req-detail-header">
                <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
                  <div style={{ minWidth: 0, flex: '1 1 220px' }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap', marginBottom: 6 }}>
                      {isMobile && (
                        <button type="button" className="btn btn-sm btn-ghost btn-icon" onClick={onMobileBack}>
                          {Icons.back}
                        </button>
                      )}
                      <span className={`badge ${st.cls}`}>{st.label}</span>
                      {(() => {
                        const pm = PRIORITY_META[normalizePriority(req.priority)];
                        const canEditPrio =
                          !req.target_status &&
                          req.status !== 'accepted' &&
                          req.status !== 'cancelled' &&
                          req.status !== 'invalidated';
                        return canEditPrio ? (
                          <button
                            type="button"
                            className={`badge ${pm.cls}`}
                            style={{ cursor: 'pointer' }}
                            title="点击调整需求优先级"
                            disabled={busy}
                            onClick={openPriorityModal}
                          >
                            {pm.label} ▾
                          </button>
                        ) : (
                          <span className={`badge ${pm.cls}`}>{pm.label}</span>
                        );
                      })()}
                      {headerBadge.showPendingTag && (
                        <span className="badge badge-warn">待确认</span>
                      )}
                      {req.target_status && (
                        <span className="badge badge-warn">切换中 → {STATUS_META[req.target_status]?.label || req.target_status}</span>
                      )}
                      {formatResourceBadges(detail.resource_usage).map((rb) => (
                        <span
                          key={rb.key}
                          className="badge mono"
                          style={{
                            background: 'var(--ai-soft, rgba(65,194,203,0.16))',
                            color: 'var(--ai-fg, var(--fg-primary))',
                            fontWeight: 700,
                          }}
                        >
                          占用 {rb.label}
                        </span>
                      ))}
                      {isAdv && (
                        <span className="chip mono" style={{ fontSize: 11.5 }}>
                          {req.id.slice(0, 8)} · gen {req.generation}
                        </span>
                      )}
                    </div>
                    {editingTitle ? (
                      <form
                        onSubmit={(e) => { e.preventDefault(); void saveTitleEdit(); }}
                        style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap', marginTop: 2 }}
                      >
                        <input
                          type="text"
                          className="input"
                          aria-label="需求名称"
                          value={titleDraft}
                          maxLength={80}
                          autoFocus
                          disabled={renamingTitle}
                          onChange={(e) => setTitleDraft(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === 'Escape') {
                              e.preventDefault();
                              cancelTitleEdit();
                            }
                          }}
                          style={{ fontSize: 16, fontWeight: 600, padding: '4px 10px', minWidth: 220, flex: '1 1 260px' }}
                        />
                        <button type="submit" className="btn btn-sm btn-primary" disabled={renamingTitle || !titleDraft.trim()}>
                          {renamingTitle ? '保存中…' : '保存'}
                        </button>
                        <button type="button" className="btn btn-sm btn-ghost" disabled={renamingTitle} onClick={cancelTitleEdit}>
                          取消
                        </button>
                      </form>
                    ) : (
                      <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
                        <h2
                          style={{ margin: 0, fontSize: 18, fontWeight: 700, lineHeight: 1.35, letterSpacing: '-0.015em', overflowWrap: 'anywhere' }}
                          onDoubleClick={startTitleEdit}
                          title="双击修改需求名称（仅用于展示，不影响运行）"
                        >
                          {req.title}
                        </h2>
                        <button
                          type="button"
                          className="btn btn-sm btn-ghost btn-icon"
                          aria-label="修改需求名称"
                          title="修改需求名称（仅用于展示，不影响运行）"
                          onClick={startTitleEdit}
                          style={{ flexShrink: 0, opacity: 0.7 }}
                        >
                          {Icons.edit}
                        </button>
                      </div>
                    )}
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                    <button type="button" className="btn btn-sm btn-ghost" onClick={() => setShowHistoryModal(true)}>
                      {Icons.history} {!isMobile && '变更记录'}
                    </button>
                    {(req.status === 'active' || req.status === 'paused') && !req.target_status && (
                      <button type="button" className="btn btn-sm" disabled={busy} onClick={openPauseConfirm}>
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
                    <span>{t.label}</span>
                    {t.count !== undefined && (
                      <span className={`sub-tab-count ${t.countTone === 'warn' ? 'warn' : ''}`}>{t.count}</span>
                    )}
                    {t.dot && <span className="sub-tab-dot" aria-hidden="true" />}
                  </button>
                ))}
              </div>

              <div className="page-pad scroll-area">
                <div className={`page-inner ${effectiveTab === 'spec' || effectiveTab === 'artifacts' ? 'spec-wide' : ''}`}>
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

                  {openQs.length > 0 && (effectiveTab === 'progress' || effectiveTab === 'goals') && (
                    <div className="card disclosure-card disclosure-warn">
                      {openQs.map((q) => {
                        const isOpen = expandedQuestionId === q.id;
                        const isChatting = activeChatContext?.questionId === q.id;
                        return (
                          <div key={q.id} className={`disclosure-item ${isChatting ? 'chat-focus-ring' : ''}`}>
                            <div
                              className="disclosure-row"
                              role="button"
                              tabIndex={0}
                              aria-expanded={isOpen}
                              onClick={() => setExpandedQuestionId(isOpen ? null : q.id)}
                              onKeyDown={(e) => {
                                if (e.key === 'Enter' || e.key === ' ') {
                                  e.preventDefault();
                                  setExpandedQuestionId(isOpen ? null : q.id);
                                }
                              }}
                            >
                              <div className="disclosure-summary">
                                <span className="badge badge-warn">需要你确认</span>
                                {isChatting && <span className="badge badge-ai" style={{ fontSize: 11, padding: '1px 6px' }}>对话中</span>}
                                <span className="disclosure-title">{req.title}</span>
                              </div>
                              <div className="disclosure-right">
                                <button
                                  type="button"
                                  className="btn btn-sm btn-human"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    onDiscussQuestion(req.id, q.id, req.title, q.body);
                                  }}
                                >
                                  和 AI 处理
                                </button>
                                <span className={`disclosure-chevron ${isOpen ? 'open' : ''}`} aria-hidden="true">▾</span>
                              </div>
                            </div>
                            {isOpen && (
                              <div className="disclosure-body">
                                <div className="md-body" style={{ fontSize: 13.5 }}>
                                  <XMarkdown content={q.body} />
                                </div>
                              </div>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  )}

                  {req.status === 'awaiting_acceptance' && (effectiveTab === 'progress' || effectiveTab === 'goals' || effectiveTab === 'artifacts') && (() => {
                    const accOpen = expandedQuestionId === `acc-banner:${req.id}`;
                    return (
                      <div className="card disclosure-card" style={{ background: 'var(--review-soft)', borderColor: 'transparent' }}>
                        <div
                          className="disclosure-row"
                          role="button"
                          tabIndex={0}
                          aria-expanded={accOpen}
                          onClick={() => setExpandedQuestionId(accOpen ? null : `acc-banner:${req.id}`)}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter' || e.key === ' ') {
                              e.preventDefault();
                              setExpandedQuestionId(accOpen ? null : `acc-banner:${req.id}`);
                            }
                          }}
                        >
                          <div className="disclosure-summary">
                            <span className="badge badge-review">待验收</span>
                            <span className="disclosure-title">已交付，等待你的最终验收</span>
                          </div>
                          <div className="disclosure-right">
                            <button
                              type="button"
                              className="btn btn-sm"
                              onClick={(e) => {
                                e.stopPropagation();
                                onDiscussAcceptanceFeedback(req.id, req.title);
                              }}
                            >
                              聊修改意见
                            </button>
                            <span onClick={(e) => e.stopPropagation()}>
                              <AcceptanceButton requestId={req.id} title={req.title} summary={latestVerdict?.summary}
                                artifacts={detail.artifacts || []} onAccepted={onRefresh} onToast={onToast} />
                            </span>
                            {latestVerdict?.summary && (
                              <span className={`disclosure-chevron ${accOpen ? 'open' : ''}`} aria-hidden="true">▾</span>
                            )}
                          </div>
                        </div>
                        {accOpen && latestVerdict?.summary && (
                          <div className="disclosure-body">
                            <div className="md-body" style={{ fontSize: 13.5, color: 'var(--fg-secondary)' }}>
                              <XMarkdown content={latestVerdict.summary} />
                            </div>
                          </div>
                        )}
                      </div>
                    );
                  })()}

                  {/* TAB: ARTIFACTS */}
                  {effectiveTab === 'artifacts' && (detail.artifacts || []).length > 0 && (() => {
                    const isAll = viewingDeliveryId === 'all';
                    const latestRound = deliveryVersions[0];
                    const shownItems = isAll ? detail.artifacts : (activeDeliveryRound?.items || detail.artifacts);
                    const isHistorical = !isAll && activeDeliveryRound && latestRound && activeDeliveryRound.id !== latestRound.id;
                    return (
                      <div className="spec-layout">
                        <section className="card delivery-section" style={{ flex: 1, minWidth: 0 }}>
                          {isHistorical && activeDeliveryRound && (
                            <div className="spec-history-banner" style={{ margin: '-18px -18px 4px', borderRadius: 'var(--radius-lg) var(--radius-lg) 0 0' }}>
                              <div style={{ minWidth: 0, flex: 1 }}>
                                <strong>正在查看历史交付 {activeDeliveryRound.label}</strong>
                                <span style={{ color: 'var(--fg-secondary)', marginLeft: 8 }}>
                                  {activeDeliveryRound.summary}{activeDeliveryRound.timestamp ? ` · ${fmtTime(activeDeliveryRound.timestamp)}` : ''}
                                </span>
                              </div>
                              <button
                                type="button"
                                className="btn btn-sm btn-ai"
                                onClick={() => setViewingDeliveryId(null)}
                              >
                                返回最新交付
                              </button>
                            </div>
                          )}
                          <div className="delivery-heading">
                            <h3>交付成果</h3>
                            <span className="badge badge-ok">{shownItems.length} 个文件</span>
                          </div>
                          <Artifacts requestId={req.id} items={shownItems} onToast={onToast} />
                        </section>

                        <aside className="spec-version-rail" aria-label="交付版本历史">
                          <div className="spec-rail-heading">
                            <span>交付版本</span>
                            <span className="spec-section-count">{deliveryVersions.length}</span>
                          </div>
                          <div className="spec-rail-list">
                            {deliveryVersions.map((round, idx) => {
                              const isLatest = idx === 0;
                              const isSelected = !isAll && activeDeliveryRound?.id === round.id;
                              return (
                                <button
                                  key={round.id}
                                  type="button"
                                  className={`spec-ver-item ${isSelected ? 'active' : ''}`}
                                  onClick={() => setViewingDeliveryId(isLatest ? null : round.id)}
                                >
                                  <span className="spec-ver-dot" />
                                  <div className="spec-ver-meta">
                                    <div className="spec-ver-top">
                                      <span className="spec-ver-num mono">{round.label}</span>
                                      {isLatest && <span className="spec-ver-cur">最新</span>}
                                    </div>
                                    <div className="spec-ver-summary">
                                      {round.summary} · {round.items.length} 个文件
                                    </div>
                                    {round.timestamp > 0 && (
                                      <div className="spec-ver-time">{fmtTime(round.timestamp)}</div>
                                    )}
                                  </div>
                                </button>
                              );
                            })}
                            {deliveryVersions.length > 1 && (
                              <button
                                type="button"
                                className={`spec-ver-item ${isAll ? 'active' : ''}`}
                                onClick={() => setViewingDeliveryId('all')}
                              >
                                <span className="spec-ver-dot" />
                                <div className="spec-ver-meta">
                                  <div className="spec-ver-top">
                                    <span className="spec-ver-num">全部文件</span>
                                  </div>
                                  <div className="spec-ver-summary">汇总共 {detail.artifacts.length} 个文件</div>
                                </div>
                              </button>
                            )}
                          </div>
                        </aside>
                      </div>
                    );
                  })()}

                  {/* TAB: SPEC */}
                  {effectiveTab === 'spec' && (
                    <>
                      <DraftStatus active={stagingOps.length > 0 || !!editingVersionId || !!addingField || Object.values(addDrafts).some(Boolean)} saved={draft.saved} />

                      {detail.content_mode === 'legacy' ? (
                        <section className="card" style={{ padding: 18 }}>
                          <pre style={{ margin: 0, whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', fontFamily: 'inherit', fontSize: 14 }}>
                            {req.brief}
                          </pre>
                        </section>
                      ) : (
                        <div className="spec-layout">
                          <section className={`card spec-sheet ${justUpdatedToken ? 'spec-just-updated' : ''}`}>
                            {/* Historical version read-only banner */}
                            {activeVersion && (
                              <div className="spec-history-banner">
                                <div style={{ minWidth: 0, flex: 1 }}>
                                  <strong>正在查看历史版本 v{activeVersion.generation}</strong>
                                  <span style={{ color: 'var(--fg-secondary)', marginLeft: 8 }}>
                                    {activeVersion.actor}{activeVersion.timestamp ? ` · ${fmtTime(activeVersion.timestamp)}` : ''} · {activeVersion.summary}
                                  </span>
                                </div>
                                <button
                                  type="button"
                                  className="btn btn-sm btn-ai"
                                  onClick={() => setViewingGen(null)}
                                >
                                  返回当前版本
                                </button>
                              </div>
                            )}

                          {/* Unified compact field sections */}
                          <div className="spec-sections">
                            {visibleFields.map(({ key, label }) => {
                              if (activeVersion) {
                                const items = activeVersion.fields[key] || [];
                                return (
                                  <div key={key} className="spec-section">
                                    <div className="spec-section-head">
                                      <h3 className="spec-section-title">{label}</h3>
                                      <span className="spec-section-count">{items.length}</span>
                                    </div>
                                    <ul className="spec-list">
                                      {items.map((body, idx) => (
                                        <li key={idx} className="spec-row readonly">
                                          <span className="spec-dot" />
                                          <span className="spec-text">{body}</span>
                                        </li>
                                      ))}
                                    </ul>
                                  </div>
                                );
                              }

                              const pts = detail.fields[key] || [];
                              const appended = stagingOps.filter((o) => o.op === 'append' && o.field === key);
                              return (
                                <div key={key} className="spec-section">
                                  <div className="spec-section-head">
                                    <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                                      <h3 className="spec-section-title">{label}</h3>
                                      <span className="spec-section-count">{pts.length + appended.length}</span>
                                    </div>
                                    {editable && (
                                      <button
                                        type="button"
                                        className="btn btn-sm btn-ghost spec-add-btn"
                                        aria-label={`补充${label}`}
                                        aria-expanded={addingField === key}
                                        aria-controls={`append-${key}`}
                                        onClick={() => setAddingField(key)}
                                      >
                                        {Icons.plus} 补充
                                      </button>
                                    )}
                                  </div>

                                  <div className="spec-list">
                                    {pts.map((pt) => {
                                      const sr = stagingOps.find((o) => o.op === 'replace' && o.version_id === pt.version_id);
                                      const sd = stagingOps.find((o) => o.op === 'invalidate' && o.version_id === pt.version_id);
                                      if (editingVersionId === pt.version_id) {
                                        return (
                                          <div key={pt.version_id} className="spec-edit-box">
                                            <textarea
                                              rows={2}
                                              className="textarea"
                                              style={{ background: 'var(--bg-surface)', fontSize: 13.5 }}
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
                                          className={`spec-row ${sd ? 'is-del' : sr ? 'is-mod' : ''}`}
                                        >
                                          <span className="spec-dot" />
                                          <p className="spec-text">{sr ? sr.new_body : pt.body}</p>
                                          {editable && (
                                            <div className="spec-row-actions">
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
                                      <div key={o.id} className="spec-row is-add">
                                        <span className="spec-dot" />
                                        <span className="spec-text">+ {o.new_body}</span>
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
                                        className="spec-edit-box"
                                        onSubmit={(e) => {
                                          e.preventDefault();
                                          stageAppend(key);
                                        }}
                                      >
                                        <input
                                          autoFocus
                                          className="input"
                                          style={{ padding: '7px 11px', fontSize: 13 }}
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
                                </div>
                              );
                            })}

                            {/* Compact inline add buttons for empty fields */}
                            {editable && emptyFields.length > 0 && (
                              <div className="spec-empty-adds">
                                <span style={{ fontSize: 12, color: 'var(--fg-muted)' }}>补充其他栏目：</span>
                                {emptyFields.map(({ key, label }) => (
                                  <button
                                    key={key}
                                    type="button"
                                    className="chip spec-empty-chip"
                                    aria-label={`补充${label}`}
                                    aria-expanded={addingField === key}
                                    aria-controls={`append-${key}`}
                                    onClick={() => setAddingField(key)}
                                  >
                                    {Icons.plus} {label}
                                  </button>
                                ))}
                              </div>
                            )}

                            {/* Historical version change operations breakdown */}
                            {activeVersion && activeVersion.ops.length > 0 && (
                              <div className="spec-section">
                                <div className="spec-section-head">
                                  <h3 className="spec-section-title">本版本变更明细</h3>
                                </div>
                                <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                                  {activeVersion.ops.map((op, idx) => (
                                    <div key={idx} className="spec-op-line">
                                      <span className={`badge ${op.cls}`} style={{ fontSize: 11, padding: '1px 7px', flexShrink: 0 }}>
                                        {op.tag}
                                      </span>
                                      <span style={{ fontSize: 13, color: 'var(--fg-secondary)', overflowWrap: 'anywhere' }}>
                                        {op.text}
                                      </span>
                                    </div>
                                  ))}
                                </div>
                              </div>
                            )}

                            {/* Grants integrated compactly inside spec sheet */}
                            {!activeVersion && detail.grants.length > 0 && (
                              <div className="spec-section">
                                <div className="spec-section-head">
                                  <h3 className="spec-section-title">已授予权限</h3>
                                  <span className="spec-section-count">{detail.grants.length}</span>
                                </div>
                                <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                                  {detail.grants.map((g) => (
                                    <div key={g.id} className="spec-row readonly">
                                      <span className="spec-dot" />
                                      <span className="spec-text" style={{ fontSize: 13 }}>
                                        <strong>{g.action}</strong> · {g.target}
                                        <span style={{ color: 'var(--fg-muted)' }}>（{g.scope}）</span>
                                      </span>
                                    </div>
                                  ))}
                                </div>
                              </div>
                            )}
                          </div>
                          </section>

                          {/* Right-side Version History Rail (newest to oldest) */}
                          <aside className="spec-version-rail" aria-label="需求版本历史">
                            <div className="spec-rail-heading">
                              <span>版本历史</span>
                              <span className="spec-section-count">{specVersions.length}</span>
                            </div>
                            <div className="spec-rail-list">
                              {specVersions.map((ver) => {
                                const isCur = ver.generation === req.generation;
                                const isSelected = activeVersion
                                  ? activeVersion.generation === ver.generation
                                  : isCur;
                                return (
                                  <button
                                    key={ver.generation}
                                    type="button"
                                    className={`spec-ver-item ${isSelected ? 'active' : ''}`}
                                    onClick={() => setViewingGen(isCur ? null : ver.generation)}
                                  >
                                    <span className="spec-ver-dot" />
                                    <div className="spec-ver-meta">
                                      <div className="spec-ver-top">
                                        <span className="spec-ver-num mono">v{ver.generation}</span>
                                        {isCur && <span className="spec-ver-cur">当前</span>}
                                      </div>
                                      <div className="spec-ver-summary">{ver.summary}</div>
                                      {ver.timestamp > 0 && (
                                        <div className="spec-ver-time">{fmtTime(ver.timestamp)}</div>
                                      )}
                                    </div>
                                  </button>
                                );
                              })}
                            </div>
                          </aside>
                        </div>
                      )}
                    </>
                  )}

                  {/* TAB: SIMPLE PROGRESS */}
                  {effectiveTab === 'progress' && (() => {
                    type ProgressEvent =
                      | { kind: 'goal'; id: string; ts: number; order: number; goal: GoalItem }
                      | { kind: 'reply'; id: string; ts: number; order: number; question: (typeof repliedQs)[number] };
                    const events: ProgressEvent[] = [
                      ...detail.goals.map((g, idx) => ({
                        kind: 'goal' as const,
                        id: `goal:${g.goal_id}`,
                        ts: goalTimestamp(g),
                        order: idx,
                        goal: g,
                      })),
                      ...repliedQs.map((q, idx) => ({
                        kind: 'reply' as const,
                        id: `rep:${q.id}`,
                        ts: q.replies?.[q.replies.length - 1]?.created_at || q.created_at || 0,
                        order: idx,
                        question: q,
                      })),
                    ].sort((a, b) => (b.ts - a.ts) || (b.order - a.order));

                    return (
                      <>
                        {events.length === 0 && openQs.length === 0 && (
                          <section className="card progress-card">
                            <p className="progress-text" style={{ margin: 0, fontSize: 14, color: 'var(--fg-secondary)' }}>
                              {detail.progress_summary}
                            </p>
                          </section>
                        )}

                        {events.length > 0 && (
                          <section className="card progress-card">
                            <h3 style={{ margin: 0, fontSize: 14, fontWeight: 700 }}>推进步骤</h3>
                            {events.map((ev) => {
                              if (ev.kind === 'reply') {
                                const q = ev.question;
                                const isOpen = expandedQuestionId === ev.id;
                                return (
                                  <div key={ev.id} className="card disclosure-card" style={{ background: 'var(--bg-elevated)', borderColor: 'transparent' }}>
                                    <div
                                      className="disclosure-row"
                                      role="button"
                                      tabIndex={0}
                                      aria-expanded={isOpen}
                                      onClick={() => setExpandedQuestionId(isOpen ? null : ev.id)}
                                      onKeyDown={(e) => {
                                        if (e.key === 'Enter' || e.key === ' ') {
                                          e.preventDefault();
                                          setExpandedQuestionId(isOpen ? null : ev.id);
                                        }
                                      }}
                                    >
                                      <div className="disclosure-summary">
                                        <span className="badge badge-ok">已回复</span>
                                        <span className="disclosure-title">已回复待确认问题</span>
                                      </div>
                                      <div className="disclosure-right">
                                        {ev.ts > 0 && <span style={{ fontSize: 11.5, color: 'var(--fg-muted)' }}>{fmtTime(ev.ts)}</span>}
                                        <span className={`disclosure-chevron ${isOpen ? 'open' : ''}`} aria-hidden="true">▾</span>
                                      </div>
                                    </div>
                                    {isOpen && (
                                      <div className="disclosure-body">
                                        <div className="md-body" style={{ fontSize: 13.5, color: 'var(--fg-secondary)' }}>
                                          <XMarkdown content={q.body} />
                                        </div>
                                        {(q.replies || []).map((rep) => (
                                          <div key={rep.id} style={{ borderRadius: 9, padding: '8px 12px', background: 'var(--bg-surface)', fontSize: 13 }}>
                                            <span style={{ fontSize: 11.5, fontWeight: 700, color: 'var(--ok)', marginRight: 8 }}>你的回复</span>
                                            <span className="progress-text">{rep.body}</span>
                                          </div>
                                        ))}
                                      </div>
                                    )}
                                  </div>
                                );
                              }

                              const g = ev.goal;
                              const gst = STATUS_META[g.status] || STATUS_META.active;
                              const isOpen = expandedQuestionId === ev.id;
                              return (
                                <div key={ev.id} className="card disclosure-card" style={{ background: 'var(--bg-elevated)', borderColor: 'transparent' }}>
                                  <div
                                    className="disclosure-row"
                                    role="button"
                                    tabIndex={0}
                                    aria-expanded={isOpen}
                                    onClick={() => setExpandedQuestionId(isOpen ? null : ev.id)}
                                    onKeyDown={(e) => {
                                      if (e.key === 'Enter' || e.key === ' ') {
                                        e.preventDefault();
                                        setExpandedQuestionId(isOpen ? null : ev.id);
                                      }
                                    }}
                                  >
                                    <div className="disclosure-summary">
                                      <span className={`badge ${gst.cls}`}>
                                        {g.status === 'running' && (
                                          <span
                                            className="pulse-running"
                                            style={{ width: 6, height: 6, borderRadius: '50%', background: gst.dot }}
                                          />
                                        )}
                                        {gst.label}
                                      </span>
                                      <span className="disclosure-title">{g.objective}</span>
                                    </div>
                                    <div className="disclosure-right">
                                      {ev.ts > 0 && <span style={{ fontSize: 11.5, color: 'var(--fg-muted)' }}>{fmtTime(ev.ts)}</span>}
                                      <span className={`disclosure-chevron ${isOpen ? 'open' : ''}`} aria-hidden="true">▾</span>
                                    </div>
                                  </div>
                                  {isOpen && (
                                    <div className="disclosure-body">
                                      <p className="progress-text" style={{ margin: 0, fontSize: 13.5, lineHeight: 1.65 }}>
                                        {g.objective}
                                      </p>
                                      {g.wait?.reason && (
                                        <div className="progress-text" style={{ fontSize: 13, color: 'var(--warn)' }}>
                                          等待：{g.wait.reason}
                                        </div>
                                      )}
                                      {g.handoff?.verified_progress && (
                                        <div className="progress-text" style={{ fontSize: 13, color: 'var(--fg-secondary)' }}>
                                          {Array.isArray(g.handoff.verified_progress)
                                            ? g.handoff.verified_progress.join('；')
                                            : g.handoff.verified_progress}
                                        </div>
                                      )}
                                    </div>
                                  )}
                                </div>
                              );
                            })}
                          </section>
                        )}
                      </>
                    );
                  })()}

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
                                  className="goal-tree-row"
                                  style={{
                                    paddingLeft: 16 + depth * (isMobile ? 14 : 22),
                                    background: isSel ? 'var(--bg-selected)' : 'transparent',
                                  }}
                                >
                                  <span style={{ width: 8, height: 8, borderRadius: '50%', background: gst.dot, flexShrink: 0 }} />
                                  <span className="mono" style={{ fontSize: 12, fontWeight: 700, color: 'var(--ai)', flexShrink: 0 }}>{g.goal_id}</span>
                                  <span className="goal-tree-obj">{g.objective}</span>
                                  {g.backend && <span className="chip mono" style={{ fontSize: 11, flexShrink: 0 }}>{g.backend}</span>}
                                  <span className={`badge ${gst.cls}`} style={{ fontSize: 11, padding: '1px 7px', flexShrink: 0 }}>{gst.label}</span>
                                </div>
                              );
                            })}
                          </div>

                          {selectedGoal && (
                            <div className="card progress-card" style={{ fontSize: 13 }}>
                              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                                <span className="mono" style={{ fontWeight: 700, color: 'var(--ai)' }}>{selectedGoal.goal_id}</span>
                                {selectedGoal.category && <span className="chip mono">category: {selectedGoal.category}</span>}
                                {(selectedGoal.observed_models || []).length > 0 && (
                                  <span className="chip mono" style={{ maxWidth: '100%', overflowWrap: 'anywhere' }}>
                                    model: {(selectedGoal.observed_models || []).map((m) => m.model).filter(Boolean).join(' → ')}
                                  </span>
                                )}
                              </div>
                              <div className="progress-text" style={{ fontWeight: 600, fontSize: 14.5 }}>{selectedGoal.objective}</div>
                              <div className="progress-text" style={{ color: 'var(--fg-muted)', fontSize: 12.5 }}>完成标准：{selectedGoal.done_criteria}</div>

                              {selectedGoal.budget && (
                                <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                                  {Object.entries(selectedGoal.budget.limits || {}).map(([k, v]) => (
                                    <span key={k} className="chip mono">{k}: {v}</span>
                                  ))}
                                  {Object.entries(selectedGoal.budget.allowed || {}).map(([k, vals]) => (
                                    <span key={k} className="chip mono" style={{ color: 'var(--ai)', overflowWrap: 'anywhere' }}>
                                      {k}=[{vals.join(',')}]
                                    </span>
                                  ))}
                                </div>
                              )}

                              {selectedGoal.handoff && (
                                <div style={{ borderRadius: 10, padding: 12, background: 'var(--bg-elevated)', display: 'flex', flexDirection: 'column', gap: 4, minWidth: 0 }}>
                                  <div style={{ fontSize: 11.5, fontWeight: 700, color: 'var(--fg-muted)' }}>Shift Handoff</div>
                                  <div className="progress-text">
                                    <strong>进展：</strong>
                                    {Array.isArray(selectedGoal.handoff.verified_progress)
                                      ? selectedGoal.handoff.verified_progress.join('；')
                                      : selectedGoal.handoff.verified_progress}
                                  </div>
                                  {selectedGoal.handoff.next_step && (
                                    <div className="progress-text"><strong>下一步：</strong>{selectedGoal.handoff.next_step}</div>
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
                                        flexWrap: 'wrap',
                                        gap: 6,
                                        fontSize: 12,
                                      }}
                                    >
                                      <span className="mono">
                                        Shift #{sh.shift_seq} · {sh.backend || 'default'}
                                      </span>
                                      <span style={{ color: 'var(--fg-muted)', overflowWrap: 'anywhere' }}>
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
                            <div className="md-body">
                              <XMarkdown content={v.summary} />
                            </div>
                            {v.evidence?.coverage && v.evidence.coverage.length > 0 && (
                              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                                {v.evidence.coverage.map((c, idx) => (
                                  <div key={idx} style={{ borderRadius: 10, padding: 10, background: 'var(--bg-elevated)', fontSize: 12.5 }}>
                                    <div style={{ fontWeight: 600, color: c.satisfied ? 'var(--ok)' : 'var(--err)' }}>
                                      {c.satisfied ? '✓ 满足' : '✕ 未满足'} · <span className="mono">{c.version_id.slice(0, 8)}</span>
                                    </div>
                                    <div className="progress-text" style={{ color: 'var(--fg-secondary)', marginTop: 4 }}>{c.evidence}</div>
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
                          <div style={{ display: 'flex', justifyContent: 'space-between', flexWrap: 'wrap', gap: 6, fontSize: 12.5 }}>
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
                    <div style={{ color: 'var(--err)', textDecoration: 'line-through', opacity: 0.7, marginBottom: 4, overflowWrap: 'anywhere' }}>
                      {o.old_body}
                    </div>
                  )}
                  {o.new_body && <div style={{ overflowWrap: 'anywhere' }}>{o.new_body}</div>}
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

      {/* Human-Friendly History Modal with Version Jump */}
      {showHistoryModal && detail && req && (
        <div className="modal-backdrop" onClick={() => setShowHistoryModal(false)}>
          <div className="modal-panel" onClick={(e) => e.stopPropagation()}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
              <h3 style={{ margin: 0, fontSize: 16 }}>需求变更记录</h3>
              <button type="button" className="btn btn-sm btn-ghost btn-icon" onClick={() => setShowHistoryModal(false)}>
                {Icons.x}
              </button>
            </div>
            <div className="scroll-area" style={{ display: 'flex', flexDirection: 'column', gap: 8, maxHeight: 380 }}>
              {detail.changes.map((c: ChangeRecord) => {
                const gen = c.result?.generation;
                const hasVer = gen !== undefined && specVersions.some((v) => v.generation === gen);
                return (
                  <div key={c.id} style={{ borderRadius: 11, padding: 12, background: 'var(--bg-elevated)', display: 'flex', flexDirection: 'column', gap: 6 }}>
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8, fontSize: 12, color: 'var(--fg-muted)' }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                        <span>{c.actor === 'web-user' ? '你' : c.actor}</span>
                        {gen !== undefined && <span className="chip mono" style={{ fontSize: 10.5, padding: '1px 6px' }}>v{gen}</span>}
                      </div>
                      <span>{fmtTime(c.committed_at || c.created_at)}</span>
                    </div>
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
                      <div style={{ fontSize: 13.5, fontWeight: 600 }}>{summarizeChange(c.operations)}</div>
                      {hasVer && (
                        <button
                          type="button"
                          className="btn btn-sm btn-ghost"
                          onClick={() => {
                            setViewingGen(gen === req.generation ? null : gen!);
                            setSubTab('spec');
                            setShowHistoryModal(false);
                          }}
                        >
                          查看 v{gen}
                        </button>
                      )}
                    </div>
                    {c.operations.length > 0 && (
                      <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                        {c.operations.slice(0, 4).map((op, i) => {
                          const d = describeOp(op);
                          return (
                            <div key={i} className="spec-op-line">
                              <span className={`badge ${d.cls}`} style={{ fontSize: 10.5, padding: '1px 6px', flexShrink: 0 }}>{d.tag}</span>
                              <span style={{ fontSize: 12, color: 'var(--fg-secondary)', overflowWrap: 'anywhere' }}>{d.text}</span>
                            </div>
                          );
                        })}
                        {c.operations.length > 4 && (
                          <span style={{ fontSize: 11.5, color: 'var(--fg-muted)' }}>… 另有 {c.operations.length - 4} 项变更</span>
                        )}
                      </div>
                    )}
                  </div>
                );
              })}
              {detail.changes.length === 0 && (
                <div style={{ textAlign: 'center', color: 'var(--fg-muted)', padding: 20 }}>暂无变更记录</div>
              )}
            </div>
          </div>
        </div>
      )}

      {req && (
        <ConfirmDialog
          open={showPauseConfirm}
          title={req.status === 'paused' ? '确认恢复推进此需求？' : '确认暂停此需求？'}
          description={
            req.status === 'paused'
              ? '确认后将锚定恢复操作，后台调度器会重新唤醒并继续推进该需求。'
              : '确认后将锚定暂停操作，正在推进的后台目标会停止调度，直至你主动恢复。'
          }
          confirmLabel={req.status === 'paused' ? '确认恢复推进' : '确认暂停需求'}
          confirmClassName={req.status === 'paused' ? 'btn-ok' : 'btn-human'}
          busy={busy}
          error={pauseError}
          onConfirm={confirmTogglePause}
          onClose={() => setShowPauseConfirm(false)}
        >
          <div style={{ marginBottom: 12 }}>
            <strong style={{ display: 'block', marginBottom: 8 }}>{req.title}</strong>
            <label style={{ display: 'block', fontSize: 12, color: 'var(--fg-muted)', marginBottom: 4 }}>
              原因备注（可选）
            </label>
            <input
              className="input"
              placeholder={req.status === 'paused' ? '用户在网页端恢复推进' : '用户在网页端暂停推进'}
              value={pauseReason}
              disabled={busy}
              onChange={(e) => setPauseReason(e.target.value)}
            />
          </div>
        </ConfirmDialog>
      )}

      {req && (
        <ConfirmDialog
          open={showPriorityConfirm}
          title="调整需求优先级"
          description="确认后将锚定新的需求优先级并唤醒协调者感知，不会重置当前内容版本（generation）或已验证的交付成果。"
          confirmLabel="确认调整优先级"
          confirmClassName="btn-human"
          busy={busy}
          error={priorityError}
          onConfirm={confirmPriorityChange}
          onClose={() => setShowPriorityConfirm(false)}
        >
          <div style={{ marginBottom: 12, display: 'flex', flexDirection: 'column', gap: 10 }}>
            <strong style={{ display: 'block' }}>{req.title}</strong>
            <div style={{ fontSize: 12, color: 'var(--fg-muted)' }}>
              当前优先级：{PRIORITY_META[normalizePriority(req.priority)].label}
            </div>
            <div className="seg">
              {PRIORITY_ORDER.map((lvl) => (
                <button
                  key={lvl}
                  type="button"
                  disabled={busy}
                  className={targetPriority === lvl ? 'active' : ''}
                  onClick={() => setTargetPriority(lvl)}
                >
                  {PRIORITY_META[lvl].label}
                </button>
              ))}
            </div>
          </div>
        </ConfirmDialog>
      )}
    </>
  );
}
