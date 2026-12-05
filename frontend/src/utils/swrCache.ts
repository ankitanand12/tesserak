interface CacheEntry<T = any> {
  data: T;
  fetchedAt: number;
}

const cacheStore = new Map<string, CacheEntry>();
const inflightRequests = new Map<string, Promise<any>>();

const DEFAULT_REVALIDATE_AFTER_MS = 3000;
const DEFAULT_MAX_AGE_MS = 30 * 60 * 1000;

const STORAGE_PREFIX = 'tesserak_swr::';
const MAX_ENTRY_BYTES = 260_000;

function readStorageEntry<T>(fullKey: string, maxAgeMs: number): CacheEntry<T> | undefined {
  if (typeof window === 'undefined') return undefined;
  try {
    const raw = window.localStorage.getItem(`${STORAGE_PREFIX}${fullKey}`);
    if (!raw) return undefined;
    const parsed = JSON.parse(raw) as CacheEntry<T>;
    if (!parsed || typeof parsed.fetchedAt !== 'number') return undefined;
    if (Date.now() - parsed.fetchedAt > maxAgeMs) {
      window.localStorage.removeItem(`${STORAGE_PREFIX}${fullKey}`);
      return undefined;
    }
    return parsed;
  } catch {
    return undefined;
  }
}

function evictOldestSwrStorage(count: number = 6): void {
  if (typeof window === 'undefined') return;
  try {
    const entries: Array<{ key: string; fetchedAt: number }> = [];
    for (let i = 0; i < window.localStorage.length; i += 1) {
      const storageKey = window.localStorage.key(i);
      if (!storageKey || !storageKey.startsWith(STORAGE_PREFIX)) continue;
      let ts = 0;
      try {
        const parsed = JSON.parse(window.localStorage.getItem(storageKey) || '{}');
        if (typeof parsed?.fetchedAt === 'number') ts = parsed.fetchedAt;
      } catch {
        ts = 0;
      }
      entries.push({ key: storageKey, fetchedAt: ts });
    }
    entries.sort((a, b) => a.fetchedAt - b.fetchedAt);
    entries.slice(0, count).forEach((e) => window.localStorage.removeItem(e.key));
  } catch {
    // Ignore storage access errors
  }
}

function writeStorageEntry<T>(fullKey: string, entry: CacheEntry<T>): void {
  if (typeof window === 'undefined') return;
  try {
    const encoded = JSON.stringify(entry);
    if (encoded.length > MAX_ENTRY_BYTES) return;
    try {
      window.localStorage.setItem(`${STORAGE_PREFIX}${fullKey}`, encoded);
    } catch {
      evictOldestSwrStorage(8);
      window.localStorage.setItem(`${STORAGE_PREFIX}${fullKey}`, encoded);
    }
  } catch {
    // Ignore storage quota or private-mode restrictions
  }
}

function removeStorageEntries(match?: (fullKey: string) => boolean): void {
  if (typeof window === 'undefined') return;
  try {
    for (const store of [window.localStorage, window.sessionStorage]) {
      const keysToDelete: string[] = [];
      for (let i = 0; i < store.length; i += 1) {
        const storageKey = store.key(i);
        if (!storageKey || !storageKey.startsWith(STORAGE_PREFIX)) continue;
        const fullKey = storageKey.slice(STORAGE_PREFIX.length);
        if (!match || match(fullKey)) {
          keysToDelete.push(storageKey);
        }
      }
      keysToDelete.forEach((k) => store.removeItem(k));
    }
  } catch {
    // Ignore storage access errors
  }
}

export const makeSwrKey = (userEmail: string, key: string): string =>
  `${(userEmail || 'anon').trim().toLowerCase()}::${key}`;

export function readSwrCache<T>(
  userEmail: string,
  key: string,
  maxAgeMs: number = DEFAULT_MAX_AGE_MS
): T | undefined {
  const fullKey = makeSwrKey(userEmail, key);
  const entry = cacheStore.get(fullKey);
  if (entry) {
    if (Date.now() - entry.fetchedAt > maxAgeMs) {
      cacheStore.delete(fullKey);
      removeStorageEntries((k) => k === fullKey);
      return undefined;
    }
    return entry.data as T;
  }
  const stored = readStorageEntry<T>(fullKey, maxAgeMs);
  if (stored) {
    cacheStore.set(fullKey, stored);
    return stored.data;
  }
  return undefined;
}

export function writeSwrCache<T>(userEmail: string, key: string, data: T): void {
  const fullKey = makeSwrKey(userEmail, key);
  const entry: CacheEntry<T> = { data, fetchedAt: Date.now() };
  cacheStore.set(fullKey, entry);
  writeStorageEntry(fullKey, entry);
}

export function clearSwrCache(): void {
  cacheStore.clear();
  inflightRequests.clear();
  removeStorageEntries();
}

export function invalidateSwrCache(userEmail?: string, keyPrefix?: string): void {
  if (!userEmail && !keyPrefix) {
    cacheStore.clear();
    inflightRequests.clear();
    removeStorageEntries();
    return;
  }
  const emailPrefix = userEmail ? `${userEmail.trim().toLowerCase()}::` : '';
  const shouldRemove = (fullKey: string) => {
    if (emailPrefix && !fullKey.startsWith(emailPrefix)) return false;
    const rawKey = emailPrefix ? fullKey.slice(emailPrefix.length) : fullKey.split('::')[1] || fullKey;
    return !keyPrefix || rawKey.startsWith(keyPrefix);
  };
  for (const store of [cacheStore, inflightRequests]) {
    for (const fullKey of Array.from(store.keys())) {
      if (shouldRemove(fullKey)) {
        store.delete(fullKey);
      }
    }
  }
  removeStorageEntries(shouldRemove);
}

export async function fetchWithSwr<T>(
  userEmail: string,
  key: string,
  fetcher: () => Promise<T>,
  options?: { force?: boolean; dedupeWindowMs?: number }
): Promise<T> {
  const fullKey = makeSwrKey(userEmail, key);
  const force = Boolean(options?.force);
  const dedupeWindowMs = options?.dedupeWindowMs ?? DEFAULT_REVALIDATE_AFTER_MS;

  if (!force) {
    const existing = cacheStore.get(fullKey);
    if (existing && Date.now() - existing.fetchedAt < dedupeWindowMs) {
      return existing.data as T;
    }
    const inflight = inflightRequests.get(fullKey);
    if (inflight) {
      return inflight as Promise<T>;
    }
  }

  const reqPromise = fetcher()
    .then((result) => {
      const entry = { data: result, fetchedAt: Date.now() };
      cacheStore.set(fullKey, entry);
      writeStorageEntry(fullKey, entry);
      return result;
    })
    .finally(() => {
      inflightRequests.delete(fullKey);
    });

  inflightRequests.set(fullKey, reqPromise);
  return reqPromise;
}
