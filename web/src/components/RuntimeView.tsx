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

export function RuntimeView({ harnesses, selectedHarnessId, onSelectHarness, onToast }: Props) {
  const [sys, setSys] = useState<Record<string, any> | null>(null);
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
    api.systemStatus().then(setSys).catch(() => {});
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
            高级模式工程视图 · Daemon 调度状态、本地 Harness 健康度与记忆库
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

        <section className="card" style={{ padding: 18, display: 'flex', flexDirection: 'column', gap: 10 }}>
          <h3 style={{ margin: 0, fontSize: 14, fontWeight: 700 }}>本地 AI Harness 预设</h3>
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
