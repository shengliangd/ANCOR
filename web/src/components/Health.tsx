import { useEffect, useState } from 'react';
import { api } from '../api/client';

export type Health = {
  daemon: {
    health: 'healthy' | 'starting' | 'restarting' | 'stopped' | 'stale' | 'unknown';
    pid: number | null;
    supervisor_pid: number | null;
    scan_age_seconds: number | null;
  };
  notifications: {
    available: boolean;
    channels: Record<string, Record<'pending' | 'sending' | 'sent' | 'retrying' | 'uncertain', number>>;
  };
};

const labels = {
  healthy: '调度正常', starting: '调度器启动中', restarting: '调度器等待重启',
  stopped: '调度器已停止', stale: '调度扫描超时', unknown: '调度状态未知',
};

export function useHealth() {
  const [health, setHealth] = useState<Health | null | undefined>();
  useEffect(() => {
    let disposed = false;
    let timer: number;
    async function poll() {
      try {
        const result = await api.health(AbortSignal.timeout(5000));
        if (!disposed) setHealth(result);
      } catch {
        if (!disposed) setHealth(null);
      }
      if (!disposed) timer = window.setTimeout(poll, 15000);
    }
    void poll();
    return () => { disposed = true; clearTimeout(timer); };
  }, []);
  return health;
}

export function HealthNotice({ health }: { health?: Health | null }) {
  if (health === undefined) return null;
  const alerts = [];
  if (!health) alerts.push('无法获取调度状态，正在重试');
  else {
    const { daemon, notifications } = health;
    if (daemon.health !== 'healthy' && daemon.health !== 'starting') {
      const age = daemon.scan_age_seconds;
      alerts.push(labels[daemon.health] + (age == null ? '' : `，上次成功扫描在 ${age} 秒前`));
    }
    if (!notifications.available) alerts.push('无法读取通知投递状态');
    for (const [name, counts] of Object.entries(notifications.channels)) {
      if (counts.retrying) alerts.push(`${name} 有 ${counts.retrying} 条通知等待重试`);
      if (counts.uncertain) alerts.push(`${name} 有 ${counts.uncertain} 条投递结果未知，请核实`);
    }
  }
  return alerts.length ? <div role="status" className="health-notice">{alerts.join(' · ')}</div> : null;
}

export function HealthDetails({ health }: { health?: Health | null }) {
  if (!health) return <div>{health === null ? '暂时无法获取状态' : '正在获取状态'}</div>;
  const { daemon, notifications } = health;
  return <>
    <strong style={{ color: daemon.health === 'healthy' ? 'var(--ok)' : 'var(--warn)' }}>
      {labels[daemon.health]} {daemon.pid && `(PID ${daemon.pid})`}
    </strong>
    <div>守护进程 {daemon.supervisor_pid ?? '未运行'}</div>
    <div>最近扫描 {daemon.scan_age_seconds == null ? '暂无记录' : `${daemon.scan_age_seconds} 秒前`}</div>
    {Object.entries(notifications.channels).map(([name, c]) => (
      <div key={name} style={{ marginTop: 8 }}>
        <b>{name} · 未关闭通知</b>
        <div>待发 {c.pending} · 发送中 {c.sending} · 已发 {c.sent}</div>
        <div>重试 {c.retrying} · 结果未知 {c.uncertain}</div>
      </div>
    ))}
  </>;
}
