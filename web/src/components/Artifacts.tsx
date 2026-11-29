import React, { useEffect, useRef, useState } from 'react';
import XMarkdown from '@ant-design/x-markdown';
import { api } from '../api/client';
import type { ArtifactItem } from '../types';

type ArtifactKind = 'image' | 'html' | 'markdown' | 'text' | 'other';

const IMAGE_MIME: Record<string, string> = {
  png: 'image/png',
  jpg: 'image/jpeg',
  jpeg: 'image/jpeg',
  gif: 'image/gif',
  webp: 'image/webp',
  bmp: 'image/bmp',
  ico: 'image/x-icon',
  svg: 'image/svg+xml',
};

function getExt(path: string): string {
  const name = path.split('/').pop() || path;
  const idx = name.lastIndexOf('.');
  return idx >= 0 ? name.slice(idx + 1).toLowerCase() : '';
}

function getArtifactKind(item: ArtifactItem): ArtifactKind {
  const ext = getExt(item.path);
  if (ext in IMAGE_MIME) return 'image';
  if (ext === 'html' || ext === 'htm') return 'html';
  if (ext === 'md' || ext === 'markdown') return 'markdown';
  if (item.previewable) return 'text';
  return 'other';
}

function useBlobUrl(url: string | null, mime: string | null) {
  const [blobUrl, setBlobUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    if (!url || !mime) {
      setBlobUrl(null);
      setFailed(false);
      return;
    }
    let cancelled = false;
    let created: string | null = null;
    setFailed(false);
    fetch(url)
      .then((res) => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        return res.blob();
      })
      .then((raw) => {
        if (cancelled) return;
        const typed = new Blob([raw], { type: mime });
        created = URL.createObjectURL(typed);
        setBlobUrl(created);
      })
      .catch(() => {
        if (!cancelled) setFailed(true);
      });
    return () => {
      cancelled = true;
      if (created) URL.revokeObjectURL(created);
    };
  }, [url, mime]);

  return { blobUrl, failed };
}

function ArtifactImageThumb({
  requestId,
  path,
  name,
  onOpen,
}: {
  requestId: string;
  path: string;
  name: string;
  onOpen: () => void;
}) {
  const ext = getExt(path);
  const mime = IMAGE_MIME[ext] || 'image/png';
  const { blobUrl, failed } = useBlobUrl(api.artifactURL(requestId, path), mime);

  if (failed) return null;
  return (
    <button
      type="button"
      className="artifact-thumb-btn"
      onClick={onOpen}
      title={`点击预览 ${name}`}
    >
      {blobUrl ? (
        <img src={blobUrl} alt={name} className="artifact-thumb-img" loading="lazy" />
      ) : (
        <div className="artifact-thumb-skeleton">加载预览…</div>
      )}
    </button>
  );
}

type PreviewState =
  | { kind: 'image'; path: string; name: string; blobUrl: string }
  | { kind: 'html'; path: string; name: string; content: string; mode: 'render' | 'source' }
  | { kind: 'markdown'; path: string; name: string; content: string; truncated: boolean; mode: 'source' | 'render' }
  | { kind: 'text'; path: string; name: string; content: string; truncated: boolean };

export function Artifacts({ requestId, items, onToast }: {
  requestId: string; items: ArtifactItem[]; onToast: (message: string) => void;
}) {
  const [preview, setPreview] = useState<PreviewState | null>(null);
  const [loading, setLoading] = useState<string | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const previewBlobRef = useRef<string | null>(null);

  useEffect(() => {
    if (preview) dialog.current?.showModal();
  }, [preview]);

  useEffect(() => {
    return () => {
      if (previewBlobRef.current) {
        URL.revokeObjectURL(previewBlobRef.current);
        previewBlobRef.current = null;
      }
    };
  }, []);

  function closePreview() {
    if (previewBlobRef.current) {
      URL.revokeObjectURL(previewBlobRef.current);
      previewBlobRef.current = null;
    }
    setPreview(null);
  }

  async function showPreview(item: ArtifactItem) {
    const kind = getArtifactKind(item);
    const name = item.path.split('/').pop() || item.path;
    setLoading(item.path);
    try {
      if (kind === 'image') {
        const res = await fetch(api.artifactURL(requestId, item.path));
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const raw = await res.blob();
        const mime = IMAGE_MIME[getExt(item.path)] || 'image/png';
        if (previewBlobRef.current) URL.revokeObjectURL(previewBlobRef.current);
        const blobUrl = URL.createObjectURL(new Blob([raw], { type: mime }));
        previewBlobRef.current = blobUrl;
        setPreview({ kind: 'image', path: item.path, name, blobUrl });
      } else if (kind === 'html') {
        const res = await fetch(api.artifactURL(requestId, item.path));
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const content = await res.text();
        setPreview({ kind: 'html', path: item.path, name, content, mode: 'render' });
      } else if (kind === 'markdown') {
        const result = await api.previewArtifact(requestId, item.path);
        setPreview({ kind: 'markdown', path: item.path, name, ...result, mode: 'source' });
      } else {
        const result = await api.previewArtifact(requestId, item.path);
        setPreview({ kind: 'text', path: item.path, name, ...result });
      }
    } catch (error: any) {
      onToast(`无法预览：${error?.message || error}`);
    } finally {
      setLoading(null);
    }
  }

  function openHtmlInNewTab(content: string) {
    const blob = new Blob([content], { type: 'text/html;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    window.open(url, '_blank', 'noopener,noreferrer');
    setTimeout(() => URL.revokeObjectURL(url), 60_000);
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
      {items.map((item) => {
        const kind = getArtifactKind(item);
        const name = item.path.split('/').pop() || item.path;
        const canPreview = item.available && (kind === 'image' || kind === 'html' || item.previewable);
        const previewLabel =
          kind === 'image' ? '预览图片' : kind === 'html' ? '预览网页' : '预览内容';
        const typeTag =
          kind === 'image' ? '图片' : kind === 'html' ? '网页' : kind === 'markdown' ? '文档' : getExt(item.path).toUpperCase();

        return (
          <div className={`artifact-item ${kind === 'image' && item.available ? 'has-thumb' : ''}`} key={item.path}>
            {kind === 'image' && item.available && (
              <ArtifactImageThumb
                requestId={requestId}
                path={item.path}
                name={name}
                onOpen={() => showPreview(item)}
              />
            )}
            <div className="artifact-meta">
              <div className="artifact-title-row">
                <span className="artifact-name">{name}</span>
                {typeTag && <span className="chip mono artifact-type-chip">{typeTag}</span>}
              </div>
              {item.desc && item.desc !== name && (
                <div className="artifact-description">{item.desc}</div>
              )}
              <code className="artifact-path">{item.path}</code>
              <div className="artifact-actions">
                {canPreview && (
                  <button
                    type="button"
                    className="btn btn-sm btn-ai"
                    disabled={loading === item.path}
                    onClick={() => showPreview(item)}
                  >
                    {loading === item.path ? '正在加载…' : previewLabel}
                  </button>
                )}
                {item.available ? (
                  <a className="btn btn-sm" href={api.artifactURL(requestId, item.path)} download>下载文件</a>
                ) : (
                  <span className="artifact-unavailable">文件当前不可用</span>
                )}
                <button type="button" className="btn btn-sm btn-ghost" onClick={() => copyPath(item.path)}>复制路径</button>
              </div>
            </div>
          </div>
        );
      })}

      {preview && (
        <dialog
          ref={dialog}
          className={`workbench-dialog artifact-preview ${preview.kind === 'html' ? 'artifact-preview-wide' : ''}`}
          aria-label="交付成果预览"
          onClick={(e) => {
            const el = dialog.current;
            if (!el || e.target !== el) return;
            const rect = el.getBoundingClientRect();
            if (e.clientX < rect.left || e.clientX > rect.right || e.clientY < rect.top || e.clientY > rect.bottom) {
              el.close();
            }
          }}
          onClose={closePreview}
        >
          <div className="dialog-heading artifact-preview-header">
            <h3 style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', minWidth: 0 }}>
              {preview.name}
            </h3>
            <div className="artifact-preview-controls">
              {preview.kind === 'html' && (
                <>
                  <div className="seg seg-compact">
                    <button
                      type="button"
                      className={preview.mode === 'render' ? 'active' : ''}
                      onClick={() => setPreview({ ...preview, mode: 'render' })}
                    >
                      网页视图
                    </button>
                    <button
                      type="button"
                      className={preview.mode === 'source' ? 'active' : ''}
                      onClick={() => setPreview({ ...preview, mode: 'source' })}
                    >
                      源码
                    </button>
                  </div>
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost"
                    onClick={() => openHtmlInNewTab(preview.content)}
                  >
                    新标签页打开
                  </button>
                </>
              )}
              {preview.kind === 'markdown' && (
                <div className="seg seg-compact">
                  <button
                    type="button"
                    className={preview.mode === 'source' ? 'active' : ''}
                    onClick={() => setPreview({ ...preview, mode: 'source' })}
                  >
                    源码
                  </button>
                  <button
                    type="button"
                    className={preview.mode === 'render' ? 'active' : ''}
                    onClick={() => setPreview({ ...preview, mode: 'render' })}
                  >
                    渲染视图
                  </button>
                </div>
              )}
              {preview.kind === 'image' && (
                <a className="btn btn-sm btn-ghost" href={preview.blobUrl} target="_blank" rel="noreferrer">
                  新标签页打开
                </a>
              )}
              <button type="button" className="btn btn-sm" onClick={() => dialog.current?.close()} autoFocus>
                关闭预览
              </button>
            </div>
          </div>

          {preview.kind === 'image' && (
            <div className="artifact-image-stage">
              <img src={preview.blobUrl} alt={preview.name} className="artifact-image-full" />
            </div>
          )}

          {preview.kind === 'html' && (
            preview.mode === 'render' ? (
              <iframe
                className="artifact-iframe"
                title={preview.name}
                sandbox="allow-scripts allow-forms allow-popups"
                srcDoc={preview.content}
              />
            ) : (
              <pre>{preview.content}</pre>
            )
          )}

          {preview.kind === 'markdown' && (
            preview.mode === 'render' ? (
              <div className="artifact-md-render md-body">
                <XMarkdown content={preview.content} />
              </div>
            ) : (
              <pre>{preview.content}</pre>
            )
          )}

          {preview.kind === 'text' && <pre>{preview.content}</pre>}

          {(preview.kind === 'text' || preview.kind === 'markdown') && preview.truncated && (
            <p className="artifact-truncated-note">内容较长，仅预览前 64 KB，下载文件可查看完整内容。</p>
          )}
        </dialog>
      )}
    </div>
  );
}
