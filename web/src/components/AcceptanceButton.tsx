import React, { useEffect, useRef, useState } from 'react';
import { api } from '../api/client';
import type { ArtifactItem } from '../types';
import { Artifacts } from './Artifacts';
import { Icons } from './Icons';

export function AcceptanceButton({ requestId, title, summary, artifacts, onAccepted, onToast }: {
  requestId: string; title: string; summary?: string; artifacts: ArtifactItem[];
  onAccepted: () => void; onToast: (message: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    if (open) dialog.current?.showModal();
  }, [open]);

  async function confirm() {
    setBusy(true);
    setError(null);
    try {
      await api.acceptRequest(requestId);
      setOpen(false);
      onToast('已验收通过');
      onAccepted();
    } catch (error: any) {
      setError(`验收失败：${error?.message || error}`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <button type="button" className="btn btn-sm btn-ok" onClick={() => { setError(null); setOpen(true); }}>
        {Icons.check} 验收交付
      </button>
      {open && (
        <dialog
          ref={dialog}
          className="workbench-dialog"
          aria-labelledby={`accept-title-${requestId}`}
          onClick={(e) => {
            if (busy) return;
            const el = dialog.current;
            if (!el || e.target !== el) return;
            const rect = el.getBoundingClientRect();
            if (e.clientX < rect.left || e.clientX > rect.right || e.clientY < rect.top || e.clientY > rect.bottom) {
              el.close();
            }
          }}
          onCancel={(event) => { if (busy) event.preventDefault(); }}
          onClose={() => setOpen(false)}
        >
          <h3 id={`accept-title-${requestId}`}>确认验收此需求？</h3>
          <strong>{title}</strong>
          {summary && <p>{summary}</p>}
          {artifacts.length > 0 && <Artifacts requestId={requestId} items={artifacts} onToast={onToast} />}
          <p>请先核对交付成果。确认后，该需求将标记为已验收并结束本轮交付。</p>
          {error && <p role="alert" style={{ color: 'var(--err)' }}>{error}</p>}
          <div className="dialog-actions">
            <button type="button" className="btn" disabled={busy} onClick={() => dialog.current?.close()} autoFocus>暂不验收</button>
            <button type="button" className="btn btn-ok" disabled={busy} onClick={confirm}>{busy ? '正在提交…' : '确认验收并结项'}</button>
          </div>
        </dialog>
      )}
    </>
  );
}
