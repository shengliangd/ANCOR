import React, { useEffect, useRef, useState } from 'react';
import { api } from '../api/client';
import type { ArtifactItem } from '../types';

export function Artifacts({ requestId, items, onToast }: {
  requestId: string; items: ArtifactItem[]; onToast: (message: string) => void;
}) {
  const [preview, setPreview] = useState<{ path: string; content: string; truncated: boolean } | null>(null);
  const [loading, setLoading] = useState<string | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    if (preview) dialog.current?.showModal();
  }, [preview]);

  async function showPreview(item: ArtifactItem) {
    setLoading(item.path);
    try {
      const result = await api.previewArtifact(requestId, item.path);
      setPreview({ path: item.path, ...result });
    } catch (error: any) {
      onToast(`无法预览：${error?.message || error}`);
    } finally {
      setLoading(null);
    }
  }

  async function copyPath(path: string) {
    try {
      // Clipboard API may be unavailable when accessing the Workbench over HTTP.
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(path);
      } else {
        const input = document.createElement('textarea');
        input.value = path;
        input.style.position = 'fixed';
        input.style.opacity = '0';
        document.body.appendChild(input);
        input.select();
        const copied = document.execCommand('copy');
        input.remove();
        if (!copied) throw new Error('请手动选择文件路径复制');
      }
      onToast('已复制文件路径');
    } catch (error: any) {
      onToast(`复制失败：${error?.message || error}`);
    }
  }

  return (
    <div className="artifact-list">
      {items.map((item) => (
        <div className="artifact-item" key={item.path}>
          <div className="artifact-name">{item.path.split('/').pop()}</div>
          <div className="artifact-description">{item.desc}</div>
          <code className="artifact-path">{item.path}</code>
          <div className="artifact-actions">
            {item.available && item.previewable && (
              <button type="button" className="btn btn-sm btn-ai" disabled={loading === item.path} onClick={() => showPreview(item)}>
                {loading === item.path ? '正在加载…' : '预览内容'}
              </button>
            )}
            {item.available ? (
              <a className="btn btn-sm" href={api.artifactURL(requestId, item.path)} download>下载文件</a>
            ) : <span className="artifact-unavailable">文件当前不可用</span>}
            <button type="button" className="btn btn-sm btn-ghost" onClick={() => copyPath(item.path)}>复制路径</button>
          </div>
        </div>
      ))}
      {preview && (
        <dialog ref={dialog} className="workbench-dialog artifact-preview" aria-label="交付成果预览" onClose={() => setPreview(null)}>
          <div className="dialog-heading">
            <h3>{preview.path.split('/').pop()}</h3>
            <button type="button" className="btn btn-sm" onClick={() => dialog.current?.close()} autoFocus>关闭预览</button>
          </div>
          <pre>{preview.content}</pre>
          {preview.truncated && <p>内容较长，仅预览前 64 KB，下载文件可查看完整内容。</p>}
        </dialog>
      )}
    </div>
  );
}
