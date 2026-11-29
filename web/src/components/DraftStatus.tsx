import React, { useEffect, useState } from 'react';

export function DraftStatus({ active, saved, disconnected = false }: {
  active: boolean; saved: boolean; disconnected?: boolean;
}) {
  const [online, setOnline] = useState(navigator.onLine);
  useEffect(() => {
    const update = () => setOnline(navigator.onLine);
    window.addEventListener('online', update);
    window.addEventListener('offline', update);
    return () => { window.removeEventListener('online', update); window.removeEventListener('offline', update); };
  }, []);
  if (!active) return null;
  return <div className="draft-status" role="status" style={{ color: saved ? 'var(--fg-muted)' : 'var(--warn)' }}>
    {!saved ? '本机暂无法保存，草稿仅保留在当前页面'
      : !online || disconnected ? '连接中断，草稿已保存在本机' : '草稿已自动保存在本机'}
  </div>;
}
