const MINUTE = 60_000;
const HOUR = 3_600_000;
const DAY = 86_400_000;

/** Accept epoch seconds or milliseconds and normalise to milliseconds. */
export function toMillis(ts?: number | null): number | null {
  if (ts == null || !Number.isFinite(ts) || ts <= 0) return null;
  return ts < 1e12 ? ts * 1000 : ts;
}

const pad = (n: number) => String(n).padStart(2, '0');

/** Absolute local timestamp, e.g. 2026-11-30 17:45. */
export function formatAbsolute(ts?: number | null): string {
  const ms = toMillis(ts);
  if (ms == null) return '';
  const d = new Date(ms);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** Relative timestamp in Chinese, e.g. 刚刚 / 3 分钟前 / 3 小时前 / 2 天前. */
export function formatRelative(ts: number, now = Date.now()): string {
  const diff = now - ts;
  if (diff < MINUTE) return '刚刚';
  if (diff < HOUR) return `${Math.floor(diff / MINUTE)} 分钟前`;
  if (diff < DAY) return `${Math.floor(diff / HOUR)} 小时前`;
  if (diff < 7 * DAY) return `${Math.floor(diff / DAY)} 天前`;
  const d = new Date(ts);
  const sameYear = d.getFullYear() === new Date(now).getFullYear();
  return sameYear
    ? `${d.getMonth() + 1}月${d.getDate()}日`
    : `${d.getFullYear()}年${d.getMonth() + 1}月${d.getDate()}日`;
}
