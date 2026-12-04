import { normalizePriority, PRIORITY_META, type RequestSummary } from '../types';

export interface RequestGroup {
  id: string;
  name: string;
  collapsed: boolean;
  requestIds: string[];
}

export interface RequestOrganizationState {
  groups: RequestGroup[];
  ungroupedOrder: string[];
  ungroupedCollapsed: boolean;
}

const STORAGE_KEY = 'ancor.requestOrganization.v1';

export const DEFAULT_ORG_STATE: RequestOrganizationState = {
  groups: [],
  ungroupedOrder: [],
  ungroupedCollapsed: false,
};

export function loadRequestOrganization(): RequestOrganizationState {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return DEFAULT_ORG_STATE;
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object') return DEFAULT_ORG_STATE;
    const groups: RequestGroup[] = Array.isArray(parsed.groups)
      ? parsed.groups
          .filter((g: any) => g && typeof g.id === 'string' && typeof g.name === 'string')
          .map((g: any) => ({
            id: g.id,
            name: g.name,
            collapsed: Boolean(g.collapsed),
            requestIds: Array.isArray(g.requestIds) ? g.requestIds.filter((id: any) => typeof id === 'string') : [],
          }))
      : [];
    const ungroupedOrder: string[] = Array.isArray(parsed.ungroupedOrder)
      ? parsed.ungroupedOrder.filter((id: any) => typeof id === 'string')
      : [];
    return {
      groups,
      ungroupedOrder,
      ungroupedCollapsed: Boolean(parsed.ungroupedCollapsed),
    };
  } catch {
    return DEFAULT_ORG_STATE;
  }
}

export function saveRequestOrganization(state: RequestOrganizationState): void {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
  } catch {
    // Ignore storage quota / privacy mode errors
  }
}

export function organizeRequests(
  requests: RequestSummary[],
  state: RequestOrganizationState,
): {
  grouped: Array<{ group: RequestGroup; items: RequestSummary[] }>;
  ungrouped: RequestSummary[];
} {
  const byId = new Map(requests.map((r) => [r.id, r]));
  const assigned = new Set<string>();

  const grouped = state.groups.map((group) => {
    const items: RequestSummary[] = [];
    for (const id of group.requestIds) {
      const req = byId.get(id);
      if (req && !assigned.has(id)) {
        items.push(req);
        assigned.add(id);
      }
    }
    return { group, items };
  });

  const ungrouped: RequestSummary[] = [];
  for (const id of state.ungroupedOrder) {
    const req = byId.get(id);
    if (req && !assigned.has(id)) {
      ungrouped.push(req);
      assigned.add(id);
    }
  }
  const untracked = requests.filter((req) => !assigned.has(req.id));
  untracked.sort(
    (a, b) =>
      PRIORITY_META[normalizePriority(a.priority)].rank -
      PRIORITY_META[normalizePriority(b.priority)].rank,
  );
  for (const req of untracked) {
    ungrouped.push(req);
    assigned.add(req.id);
  }

  return { grouped, ungrouped };
}

export function createGroup(state: RequestOrganizationState, name: string): RequestOrganizationState {
  const trimmed = name.trim();
  if (!trimmed) return state;
  const id = `grp-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;
  return {
    ...state,
    groups: [...state.groups, { id, name: trimmed, collapsed: false, requestIds: [] }],
  };
}

export function renameGroup(state: RequestOrganizationState, groupId: string, name: string): RequestOrganizationState {
  const trimmed = name.trim();
  if (!trimmed) return state;
  return {
    ...state,
    groups: state.groups.map((g) => (g.id === groupId ? { ...g, name: trimmed } : g)),
  };
}

export function deleteGroup(state: RequestOrganizationState, groupId: string): RequestOrganizationState {
  const target = state.groups.find((g) => g.id === groupId);
  if (!target) return state;
  const remaining = target.requestIds.filter((id) => !state.ungroupedOrder.includes(id));
  return {
    ...state,
    groups: state.groups.filter((g) => g.id !== groupId),
    ungroupedOrder: [...remaining, ...state.ungroupedOrder],
  };
}

export function toggleGroupCollapsed(state: RequestOrganizationState, groupId: string | null): RequestOrganizationState {
  if (groupId === null) {
    return { ...state, ungroupedCollapsed: !state.ungroupedCollapsed };
  }
  return {
    ...state,
    groups: state.groups.map((g) => (g.id === groupId ? { ...g, collapsed: !g.collapsed } : g)),
  };
}

export function moveRequest(
  state: RequestOrganizationState,
  requestId: string,
  targetGroupId: string | null,
  targetRequestId?: string,
  placeAfter = false,
  visibleUngroupedIds: string[] = [],
): RequestOrganizationState {
  // Remove requestId from all groups and ungroupedOrder
  const groups = state.groups.map((g) => ({
    ...g,
    requestIds: g.requestIds.filter((id) => id !== requestId),
  }));
  // Seed ungroupedOrder with any visible ungrouped IDs not yet tracked so relative ordering is preserved
  const baseUngrouped = [...state.ungroupedOrder.filter((id) => id !== requestId)];
  for (const id of visibleUngroupedIds) {
    if (id !== requestId && !baseUngrouped.includes(id)) {
      baseUngrouped.push(id);
    }
  }

  if (targetGroupId === null) {
    if (targetRequestId && targetRequestId !== requestId) {
      const idx = baseUngrouped.indexOf(targetRequestId);
      if (idx >= 0) {
        baseUngrouped.splice(placeAfter ? idx + 1 : idx, 0, requestId);
        return { ...state, groups, ungroupedOrder: baseUngrouped };
      }
    }
    baseUngrouped.push(requestId);
    return { ...state, groups, ungroupedOrder: baseUngrouped };
  }

  const nextGroups = groups.map((g) => {
    if (g.id !== targetGroupId) return g;
    const ids = [...g.requestIds];
    if (targetRequestId && targetRequestId !== requestId) {
      const idx = ids.indexOf(targetRequestId);
      if (idx >= 0) {
        ids.splice(placeAfter ? idx + 1 : idx, 0, requestId);
        return { ...g, collapsed: false, requestIds: ids };
      }
    }
    ids.push(requestId);
    return { ...g, collapsed: false, requestIds: ids };
  });

  return { ...state, groups: nextGroups, ungroupedOrder: baseUngrouped };
}

export function reorderGroups(
  state: RequestOrganizationState,
  sourceGroupId: string,
  targetGroupId: string,
  placeAfter = false,
): RequestOrganizationState {
  if (sourceGroupId === targetGroupId) return state;
  const srcIdx = state.groups.findIndex((g) => g.id === sourceGroupId);
  if (srcIdx < 0) return state;
  const next = [...state.groups];
  const [moved] = next.splice(srcIdx, 1);
  const tgtIdx = next.findIndex((g) => g.id === targetGroupId);
  if (tgtIdx < 0) {
    next.push(moved);
  } else {
    next.splice(placeAfter ? tgtIdx + 1 : tgtIdx, 0, moved);
  }
  return { ...state, groups: next };
}
