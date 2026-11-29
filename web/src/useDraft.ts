import { useCallback, useMemo, useRef, useSyncExternalStore } from 'react';
import type { SetStateAction } from 'react';

const PREFIX = 'ancor.draft.v1:';
const CHANGE = 'ancor:draft-change';
// Retain edits even if localStorage is blocked or full. The UI reports that they
// are only in memory; a failed write must never replace the current input.
const fallback = new Map<string, string | null>();

interface RecordValue<T> { version: 1; value: T; saved: boolean }

function snapshot(key: string): string | null {
  if (fallback.has(key)) return fallback.get(key)!;
  try { return localStorage.getItem(key); } catch { return null; }
}

function decode<T>(raw: string | null): RecordValue<T> | null {
  try {
    const data = raw ? JSON.parse(raw) : null;
    return data?.version === 1 && 'value' in data ? data : null;
  } catch { return null; }
}

function write<T>(key: string, value: T | undefined) {
  let raw = value === undefined ? null : JSON.stringify({ version: 1, value, saved: true });
  try {
    if (raw === null) localStorage.removeItem(key);
    else localStorage.setItem(key, raw);
    fallback.delete(key);
  } catch {
    raw = value === undefined ? null : JSON.stringify({ version: 1, value, saved: false });
    fallback.set(key, raw);
  }
  window.dispatchEvent(new CustomEvent(CHANGE, { detail: key }));
}

export function useDraft<T>(scope: string, initial: T) {
  const key = PREFIX + scope;
  const initialRef = useRef(initial);
  initialRef.current = initial;
  const subscribe = useCallback((notify: () => void) => {
    const changed = (event: Event) => {
      if (event instanceof StorageEvent) {
        if (event.storageArea === localStorage && (event.key === key || event.key === null)) {
          fallback.delete(key);
          notify();
        }
      } else if ((event as CustomEvent).detail === key) notify();
    };
    window.addEventListener(CHANGE, changed);
    window.addEventListener('storage', changed);
    return () => {
      window.removeEventListener(CHANGE, changed);
      window.removeEventListener('storage', changed);
    };
  }, [key]);
  const getSnapshot = useCallback(() => snapshot(key), [key]);
  const raw = useSyncExternalStore(subscribe, getSnapshot, () => null);
  const record = useMemo(() => decode<T>(raw), [raw]);
  const set = useCallback((update: SetStateAction<T>) => {
    const previous = decode<T>(snapshot(key))?.value ?? initialRef.current;
    const next = typeof update === 'function' ? (update as (value: T) => T)(previous) : update;
    // Save in the input event itself, so an immediate reload cannot beat a timer.
    write(key, next);
  }, [key]);
  const clear = useCallback(() => write(key, undefined), [key]);
  const clearIfUnchanged = useCallback((submitted: T) => {
    const current = decode<T>(snapshot(key));
    if (current && JSON.stringify(current.value) === JSON.stringify(submitted)) {
      write(key, undefined);
      return true;
    }
    return false;
  }, [key]);
  return { value: record?.value ?? initial, set, clear, clearIfUnchanged, hasDraft: record !== null, saved: record?.saved !== false };
}

export function useDraftField<T, K extends keyof T>(draft: ReturnType<typeof useDraft<T>>, field: K) {
  const set = useCallback((update: SetStateAction<T[K]>) => {
    draft.set((previous) => ({
      ...previous,
      [field]: typeof update === 'function' ? (update as (value: T[K]) => T[K])(previous[field]) : update,
    }));
  }, [draft.set, field]);
  return [draft.value[field], set] as const;
}
