import React, { useEffect, useRef, useState } from 'react';
import { api } from '../api/client';
import type { HarnessOption } from '../types';
import { useDraft } from '../useDraft';
import { ConfirmDialog } from './ConfirmDialog';
import { DraftStatus } from './DraftStatus';

interface Props {
  harnesses: HarnessOption[];
  selectedHarnessId: string;
  onSelectHarness: (id: string) => void;
  onToast: (msg: string) => void;
}

interface RouteTarget {
  backend: string;
  argsText: string;
}

interface CategoryChain {
  name: string;
  targets: RouteTarget[];
}

const CATEGORY_HINTS: Record<string, string> = {
  root: 'L0 全局协调（只读）',
  lead: 'L1 需求负责人（统筹拆解）',
  judge: '独立验收评审（只读）',
  research: 'L2 科研与实验',
  coding: 'L2 代码与脚本开发',
  oracle: 'L2 重度推理攻关',
  fast: 'L2 轻量快速任务',
};

function formatArgs(args: string[] | undefined): string {
  if (!args?.length) return '';
  return args.map((a) => (/\s/.test(a) ? JSON.stringify(a) : a)).join(' ');
}

function parseArgs(text: string): string[] {
  const out: string[] = [];
  const re = /"((?:\\.|[^"\\])*)"|'([^']*)'|(\S+)/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(text)) !== null) {
    if (m[1] !== undefined) out.push(m[1].replace(/\\(.)/g, '$1'));
    else if (m[2] !== undefined) out.push(m[2]);
    else if (m[3] !== undefined) out.push(m[3]);
  }
  return out;
}

function categoriesToChains(raw: Record<string, any> | undefined): CategoryChain[] {
  if (!raw || typeof raw !== 'object') return [];
  return Object.entries(raw).map(([name, cfg]) => {
    const targets: RouteTarget[] = [
      { backend: String(cfg?.backend || ''), argsText: formatArgs(cfg?.args) },
      ...((Array.isArray(cfg?.fallbacks) ? cfg.fallbacks : []).map((fb: any) => ({
        backend: String(fb?.backend || ''),
        argsText: formatArgs(fb?.args),
      })) as RouteTarget[]),
    ];
    return { name, targets };
  });
}

function chainsToPayload(chains: CategoryChain[]) {
  const out: Record<
    string,
    { backend: string; args: string[]; fallbacks: Array<{ backend: string; args: string[] }> }
  > = {};
  for (const chain of chains) {
    const name = chain.name.trim().toLowerCase();
    if (!name || chain.targets.length === 0) continue;
    const [primary, ...rest] = chain.targets;
    out[name] = {
      backend: primary.backend,
      args: parseArgs(primary.argsText),
      fallbacks: rest.map((t) => ({ backend: t.backend, args: parseArgs(t.argsText) })),
    };
  }
  return out;
}

export function RuntimeView({ harnesses, selectedHarnessId, onSelectHarness, onToast }: Props) {
  const [sys, setSys] = useState<Record<string, any> | null>(null);
  const [chains, setChains] = useState<CategoryChain[]>([]);
  const [savedSnapshot, setSavedSnapshot] = useState<string>('[]');
  const [savingCats, setSavingCats] = useState(false);
  const [catError, setCatError] = useState<string | null>(null);
  const [newCatName, setNewCatName] = useState('');

  const [memItems, setMemItems] = useState<Array<Record<string, any>>>([]);
  const selection = useDraft<string | null>('memory-selection', null);
  const selectedPath = selection.value;
  const currentPath = useRef(selectedPath);
  currentPath.current = selectedPath;
  const setSelectedPath = selection.set;
  const [document, setDocument] = useState<{ path: string; content: string; hash?: string } | null>(null);
  const draft = useDraft<{ content: string; baseHash?: string } | null>(`memory:${selectedPath}`, null);
  const loaded = document?.path === selectedPath;
  const docContent = draft.value?.content ?? (loaded ? document.content : '');
  const hasUnsavedChanges = loaded && docContent !== document.content;
  const [saving, setSaving] = useState(false);
  const [showSaveConfirm, setShowSaveConfirm] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  useEffect(() => {
    api
      .systemStatus()
      .then((res) => {
        setSys(res);
        const initial = categoriesToChains(res?.categories);
        setChains(initial);
        setSavedSnapshot(JSON.stringify(initial));
      })
      .catch(() => {});
    api
      .memoryIndex()
      .then((res) => {
        setMemItems(res.items || []);
        if (res.items?.length) setSelectedPath((current) =>
          res.items.some((item: Record<string, any>) => item.path === current) ? current : res.items[0].path
        );
      })
      .catch(() => {});
  }, []);

  useEffect(() => {
    if (!selectedPath) return;
    let cancelled = false;
    api
      .memoryRead(selectedPath)
      .then((res) => {
        if (!cancelled) setDocument({ path: selectedPath, content: res.content || '', hash: res.hash });
      })
      .catch(() => {});
    return () => { cancelled = true; };
  }, [selectedPath]);

  const availableBackends: string[] = Array.isArray(sys?.backends) && sys.backends.length
    ? sys.backends
    : Array.from(new Set(harnesses.map((h) => h.backend))).sort();

  const catsDirty = JSON.stringify(chains) !== savedSnapshot;

  function updateChain(catIdx: number, updater: (chain: CategoryChain) => CategoryChain) {
    setCatError(null);
    setChains((prev) => prev.map((c, i) => (i === catIdx ? updater(c) : c)));
  }

  function moveTarget(catIdx: number, targetIdx: number, delta: -1 | 1) {
    updateChain(catIdx, (c) => {
      const nextIdx = targetIdx + delta;
      if (nextIdx < 0 || nextIdx >= c.targets.length) return c;
      const copy = [...c.targets];
      const [item] = copy.splice(targetIdx, 1);
      copy.splice(nextIdx, 0, item);
      return { ...c, targets: copy };
    });
  }

  function addFallback(catIdx: number) {
    updateChain(catIdx, (c) => {
      const used = new Set(c.targets.map((t) => t.backend));
      const nextBackend = availableBackends.find((b) => !used.has(b)) || availableBackends[0] || 'agy';
      return { ...c, targets: [...c.targets, { backend: nextBackend, argsText: '' }] };
    });
  }

  function removeTarget(catIdx: number, targetIdx: number) {
    updateChain(catIdx, (c) => {
      if (c.targets.length <= 1) return c;
      return { ...c, targets: c.targets.filter((_, i) => i !== targetIdx) };
    });
  }

  function addCategory() {
    const clean = newCatName.trim().toLowerCase();
    if (!clean) return;
    if (chains.some((c) => c.name === clean)) {
      setCatError(`Category "${clean}" 已存在`);
      return;
    }
    setCatError(null);
    const defaultBe = availableBackends[0] || 'agy';
    setChains((prev) => [...prev, { name: clean, targets: [{ backend: defaultBe, argsText: '' }] }]);
    setNewCatName('');
  }

  function removeCategory(catIdx: number) {
    setCatError(null);
    setChains((prev) => prev.filter((_, i) => i !== catIdx));
  }

  async function saveCategoryRoutes() {
    setSavingCats(true);
    setCatError(null);
    try {
      const res = await api.updateCategories(chainsToPayload(chains));
      const updated = categoriesToChains(res.categories);
      setChains(updated);
      setSavedSnapshot(JSON.stringify(updated));
      setSys((prev) => (prev ? { ...prev, categories: res.categories } : prev));
      onToast(
        res.persisted
          ? 'Category 路由已写入 config.yaml，Daemon 将自动热加载生效'
          : 'Category 路由已在内存中更新（当前未绑定配置文件）'
      );
    } catch (err: any) {
      setCatError(`保存失败：${err?.message || err}`);
    } finally {
      setSavingCats(false);
    }
  }

  async function saveDoc() {
    if (!selectedPath || !loaded) return;
    setSaving(true);
    setSaveError(null);
    try {
      const res = await api.memoryWrite({
        path: selectedPath,
        content: docContent,
        expected_hash: draft.value?.baseHash ?? document.hash,
      });
      if (currentPath.current === selectedPath) setDocument({ path: selectedPath, content: docContent, hash: res.hash ? String(res.hash) : document.hash });
      draft.clearIfUnchanged(draft.value);
      setShowSaveConfirm(false);
      onToast('记忆文档已保存');
    } catch (err: any) {
      setSaveError(`保存失败：${err?.message || err}`);
    } finally {
      setSaving(false);
    }
  }

  const daemonRunning = Boolean(sys?.daemon?.running);

  return (
    <div className="page-pad scroll-area">
      <div className="page-inner wide">
        <div>
          <h1 style={{ fontSize: 20, fontWeight: 700, margin: 0 }}>系统与长期记忆</h1>
          <p style={{ fontSize: 13, color: 'var(--fg-muted)', margin: '4px 0 0' }}>
            高级模式工程视图 · Daemon 调度状态、Category 后端路由与长期记忆库
          </p>
        </div>

        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: 12 }}>
          <div className="card" style={{ padding: 16 }}>
            <div style={{ fontSize: 12, fontWeight: 700, color: 'var(--fg-muted)', marginBottom: 6 }}>Daemon 调度器</div>
            <div style={{ fontWeight: 700, color: daemonRunning ? 'var(--ok)' : 'var(--warn)' }}>
              {daemonRunning ? `● 运行中 (PID ${sys?.daemon?.pid})` : '○ 未运行'}
            </div>
          </div>
          <div className="card" style={{ padding: 16 }}>
            <div style={{ fontSize: 12, fontWeight: 700, color: 'var(--fg-muted)', marginBottom: 6 }}>配置文件</div>
            <div className="mono" style={{ fontSize: 12, wordBreak: 'break-all' }}>
              {sys?.config_path || '默认内置配置'}
            </div>
          </div>
        </div>

        <section className="card" style={{ padding: 18, display: 'flex', flexDirection: 'column', gap: 12 }}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 8 }}>
            <div>
              <h3 style={{ margin: 0, fontSize: 14, fontWeight: 700 }}>集群资源占用（按需求）</h3>
              <div style={{ fontSize: 12, color: 'var(--fg-muted)', marginTop: 2 }}>
                实时汇总当前活跃外部任务的资源占卡情况
              </div>
            </div>
            <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center' }}>
              {Object.entries((sys?.resources?.active_usage || {}) as Record<string, number>)
                .filter(([, v]) => typeof v === 'number' && v > 0)
                .map(([k, v]) => {
                  const limit = sys?.resources?.global_limits?.[k];
                  const num = Number.isInteger(v) ? String(v) : Number(v.toFixed(2)).toString();
                  return (
                    <span key={k} className="badge badge-ai mono" style={{ fontSize: 12 }}>
                      总计 {k.toUpperCase()} ×{num}{limit ? ` / ${limit}` : ''}
                    </span>
                  );
                })}
            </div>
          </div>
          {!Array.isArray(sys?.resources_by_request) || sys.resources_by_request.length === 0 ? (
            <div style={{ fontSize: 13, color: 'var(--fg-muted)' }}>当前无需求占用集群资源。</div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              {(() => {
                const items = sys.resources_by_request as Array<{
                  request_id: string;
                  short_id: string;
                  title: string;
                  status: string;
                  usage: Record<string, number>;
                  goals: Array<{ goal_id: string; usage: Record<string, number> }>;
                }>;
                const totalGpu = Number(sys?.resources?.active_usage?.gpu || 0);
                return items.map((item) => {
                  const itemGpu = Number(item.usage?.gpu || 0);
                  const pct = totalGpu > 0 && itemGpu > 0 ? Math.min(100, Math.round((itemGpu / totalGpu) * 100)) : 0;
                  return (
                    <div
                      key={item.request_id}
                      style={{
                        borderRadius: 10,
                        padding: '10px 12px',
                        background: 'var(--bg-elevated)',
                        border: '1px solid var(--border-subtle)',
                        display: 'flex',
                        flexDirection: 'column',
                        gap: 6,
                      }}
                    >
                      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, flexWrap: 'wrap' }}>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
                          <span className="mono" style={{ fontSize: 11.5, color: 'var(--fg-muted)' }}>{item.short_id}</span>
                          <span style={{ fontWeight: 600, fontSize: 13 }}>{item.title}</span>
                        </div>
                        <div style={{ display: 'flex', gap: 5, flexWrap: 'wrap' }}>
                          {Object.entries(item.usage).map(([k, v]) => (
                            <span
                              key={k}
                              className="badge mono"
                              style={{
                                fontSize: 11.5,
                                background: 'var(--ai-soft, rgba(65,194,203,0.16))',
                                color: 'var(--ai-fg, var(--fg-primary))',
                                fontWeight: 700,
                              }}
                            >
                              {k.toUpperCase()} ×{Number.isInteger(v) ? v : Number(v.toFixed(2))}
                            </span>
                          ))}
                        </div>
                      </div>
                      {pct > 0 && (
                        <div style={{ height: 5, borderRadius: 99, background: 'var(--border-subtle)', overflow: 'hidden' }}>
                          <div style={{ width: `${pct}%`, height: '100%', background: 'var(--ai-border, #41C2CB)' }} />
                        </div>
                      )}
                      {item.goals.length > 0 && (
                        <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                          {item.goals.map((g) => (
                            <span key={g.goal_id} className="mono" style={{ fontSize: 11, color: 'var(--fg-muted)' }}>
                              {g.goal_id} ({Object.entries(g.usage).map(([k, v]) => `${k.toUpperCase()}×${Number.isInteger(v) ? v : v}`).join(', ')})
                            </span>
                          ))}
                        </div>
                      )}
                    </div>
                  );
                });
              })()}
            </div>
          )}
        </section>

        <section className="card" style={{ padding: 18, display: 'flex', flexDirection: 'column', gap: 12 }}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 10 }}>
            <div>
              <h3 style={{ margin: 0, fontSize: 14, fontWeight: 700 }}>Category 后端路由与优先级</h3>
              <div style={{ fontSize: 12, color: 'var(--fg-muted)', marginTop: 2 }}>
                #1 为主后端，其余按顺序作为 Fallback；保存后直接写入 config.yaml，Daemon 自动热加载（无需重启）
              </div>
            </div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
              <input
                type="text"
                className="input mono"
                style={{ width: 130, height: 30, fontSize: 12, padding: '0 8px' }}
                placeholder="新 category 名"
                value={newCatName}
                onChange={(e) => setNewCatName(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') addCategory();
                }}
              />
              <button type="button" className="btn btn-sm" onClick={addCategory} disabled={!newCatName.trim()}>
                + 新增
              </button>
              {catsDirty && (
                <button
                  type="button"
                  className="btn btn-sm btn-ghost"
                  disabled={savingCats}
                  onClick={() => {
                    setChains(JSON.parse(savedSnapshot));
                    setCatError(null);
                  }}
                >
                  重置
                </button>
              )}
              <button
                type="button"
                className="btn btn-sm btn-human"
                disabled={savingCats || !catsDirty}
                onClick={saveCategoryRoutes}
              >
                {savingCats ? '保存中…' : '保存路由'}
              </button>
            </div>
          </div>

          {catError && (
            <div style={{ fontSize: 12.5, color: 'var(--danger, #e5534b)', padding: '6px 10px', borderRadius: 8, background: 'var(--bg-elevated)' }}>
              {catError}
            </div>
          )}

          {chains.length === 0 ? (
            <div style={{ fontSize: 13, color: 'var(--fg-muted)' }}>当前未配置任何 category。</div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
              {chains.map((chain, catIdx) => (
                <div
                  key={chain.name}
                  style={{
                    borderRadius: 11,
                    padding: 12,
                    background: 'var(--bg-elevated)',
                    border: '1px solid var(--border-subtle)',
                    display: 'flex',
                    flexDirection: 'column',
                    gap: 8,
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                      <span className="mono" style={{ fontWeight: 700, fontSize: 13.5 }}>{chain.name}</span>
                      {CATEGORY_HINTS[chain.name] && (
                        <span style={{ fontSize: 11.5, color: 'var(--fg-muted)' }}>{CATEGORY_HINTS[chain.name]}</span>
                      )}
                    </div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                      <button
                        type="button"
                        className="btn btn-sm"
                        style={{ height: 24, padding: '0 8px', fontSize: 11.5 }}
                        onClick={() => addFallback(catIdx)}
                      >
                        + 备选
                      </button>
                      <button
                        type="button"
                        className="btn btn-sm btn-ghost"
                        style={{ height: 24, padding: '0 6px', fontSize: 11.5, color: 'var(--fg-muted)' }}
                        onClick={() => removeCategory(catIdx)}
                        title="删除此 category"
                      >
                        删除
                      </button>
                    </div>
                  </div>

                  <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                    {chain.targets.map((target, tIdx) => (
                      <div
                        key={tIdx}
                        style={{
                          display: 'grid',
                          gridTemplateColumns: '64px 56px 110px 1fr 28px',
                          alignItems: 'center',
                          gap: 8,
                        }}
                      >
                        <span
                          className="badge"
                          style={{
                            fontSize: 11,
                            textAlign: 'center',
                            background: tIdx === 0 ? 'var(--ai-soft, rgba(65,194,203,0.16))' : undefined,
                            color: tIdx === 0 ? 'var(--ai-fg, var(--fg-primary))' : 'var(--fg-muted)',
                            fontWeight: tIdx === 0 ? 700 : 500,
                          }}
                        >
                          {tIdx === 0 ? '#1 主用' : `#${tIdx + 1} 备选`}
                        </span>

                        <div style={{ display: 'flex', gap: 3 }}>
                          <button
                            type="button"
                            className="btn btn-sm btn-ghost"
                            style={{ height: 26, width: 26, padding: 0, fontSize: 12 }}
                            disabled={tIdx === 0}
                            onClick={() => moveTarget(catIdx, tIdx, -1)}
                            title="提高优先级"
                          >
                            ↑
                          </button>
                          <button
                            type="button"
                            className="btn btn-sm btn-ghost"
                            style={{ height: 26, width: 26, padding: 0, fontSize: 12 }}
                            disabled={tIdx === chain.targets.length - 1}
                            onClick={() => moveTarget(catIdx, tIdx, 1)}
                            title="降低优先级"
                          >
                            ↓
                          </button>
                        </div>

                        <select
                          className="input mono"
                          style={{ height: 28, fontSize: 12, padding: '0 6px' }}
                          value={target.backend}
                          onChange={(e) =>
                            updateChain(catIdx, (c) => ({
                              ...c,
                              targets: c.targets.map((t, i) => (i === tIdx ? { ...t, backend: e.target.value } : t)),
                            }))
                          }
                        >
                          {availableBackends.map((be) => (
                            <option key={be} value={be}>
                              {be}
                            </option>
                          ))}
                        </select>

                        <input
                          type="text"
                          className="input mono"
                          style={{ height: 28, fontSize: 12, padding: '0 8px', width: '100%' }}
                          placeholder="CLI 参数，例如 --model gemini-4-neon-medium"
                          value={target.argsText}
                          onChange={(e) =>
                            updateChain(catIdx, (c) => ({
                              ...c,
                              targets: c.targets.map((t, i) => (i === tIdx ? { ...t, argsText: e.target.value } : t)),
                            }))
                          }
                        />

                        <button
                          type="button"
                          className="btn btn-sm btn-ghost"
                          style={{ height: 26, width: 26, padding: 0, fontSize: 13, color: 'var(--fg-muted)' }}
                          disabled={chain.targets.length <= 1}
                          onClick={() => removeTarget(catIdx, tIdx)}
                          title="移除此项"
                        >
                          ×
                        </button>
                      </div>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          )}
        </section>

        <section className="card" style={{ padding: 18, display: 'flex', flexDirection: 'column', gap: 10 }}>
          <h3 style={{ margin: 0, fontSize: 14, fontWeight: 700 }}>本地 AI Harness 预设（Web 对话入口）</h3>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(260px, 1fr))', gap: 10 }}>
            {harnesses.map((h) => (
              <div
                key={h.id}
                style={{
                  borderRadius: 11,
                  padding: 12,
                  background: 'var(--bg-elevated)',
                  border: `1px solid ${h.id === selectedHarnessId ? 'var(--ai-border)' : 'var(--border-subtle)'}`,
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  gap: 10,
                }}
              >
                <div style={{ minWidth: 0 }}>
                  <div style={{ fontWeight: 600, fontSize: 13.5, display: 'flex', alignItems: 'center', gap: 6 }}>
                    <span
                      style={{
                        width: 8,
                        height: 8,
                        borderRadius: '50%',
                        background: h.available ? 'var(--ok)' : 'var(--fg-muted)',
                      }}
                    />
                    {h.label}
                  </div>
                  <div className="mono" style={{ fontSize: 11.5, color: 'var(--fg-muted)', marginTop: 2 }}>
                    {h.detail}
                  </div>
                </div>
                {h.available ? (
                  <button
                    type="button"
                    className={`btn btn-sm ${h.id === selectedHarnessId ? 'btn-ai' : ''}`}
                    onClick={() => {
                      onSelectHarness(h.id);
                      onToast(`当前对话 Harness 已切换为：${h.label}`);
                    }}
                  >
                    {h.id === selectedHarnessId ? '使用中' : '切换'}
                  </button>
                ) : (
                  <span className="badge" style={{ fontSize: 11 }}>未安装</span>
                )}
              </div>
            ))}
          </div>
        </section>

        <section className="card" style={{ padding: 18, display: 'flex', flexDirection: 'column', gap: 12 }}>
          <h3 style={{ margin: 0, fontSize: 14, fontWeight: 700 }}>ANCOR 长期记忆库</h3>
          {memItems.length === 0 ? (
            <div style={{ fontSize: 13, color: 'var(--fg-muted)' }}>当前记忆库为空。</div>
          ) : (
            <>
              <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                {memItems.map((m) => (
                  <button
                    key={m.path}
                    type="button"
                    className={`btn btn-sm ${selectedPath === m.path ? 'btn-ai' : ''}`}
                    onClick={() => setSelectedPath(m.path)}
                  >
                    {m.path}
                  </button>
                ))}
              </div>
              {selectedPath && (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                  <textarea
                    rows={8}
                    className="textarea mono"
                    style={{ fontSize: 12.5, lineHeight: 1.6 }}
                    value={docContent}
                    disabled={saving || !loaded}
                    onChange={(e) => draft.set({ content: e.target.value, baseHash: draft.value?.baseHash ?? document?.hash })}
                  />
                  <DraftStatus active={draft.hasDraft} saved={draft.saved} />
                  <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
                    <button
                      type="button"
                      className="btn btn-sm btn-human"
                      disabled={saving || !loaded || !hasUnsavedChanges}
                      onClick={() => {
                        setSaveError(null);
                        setShowSaveConfirm(true);
                      }}
                    >
                      保存修改
                    </button>
                  </div>
                </div>
              )}
            </>
          )}
        </section>
      </div>

      <ConfirmDialog
        open={showSaveConfirm}
        title="确认覆盖长期记忆文档？"
        description="确认后将直接写入 ANCOR 长期记忆库，后续所有执行任务都会读取更新后的内容。"
        confirmLabel="确认保存"
        busy={saving}
        busyLabel="正在保存…"
        error={saveError}
        onConfirm={saveDoc}
        onClose={() => setShowSaveConfirm(false)}
      >
        {selectedPath && loaded && (
          <div
            style={{
              borderRadius: 9,
              padding: '10px 12px',
              background: 'var(--bg-elevated)',
              fontSize: 12.5,
              marginBottom: 12,
              display: 'flex',
              flexDirection: 'column',
              gap: 4,
            }}
          >
            <div className="mono" style={{ fontWeight: 600, color: 'var(--fg-primary)' }}>
              {selectedPath}
            </div>
            <div style={{ color: 'var(--fg-muted)' }}>
              原 {document.content.split('\n').length} 行（{document.content.length} 字符） → 新 {docContent.split('\n').length} 行（{docContent.length} 字符）
            </div>
          </div>
        )}
      </ConfirmDialog>
    </div>
  );
}
