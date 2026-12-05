interface CacheEntry<T = any> {
  data: T;
  fetchedAt: number;
}

const cacheStore = new Map<string, CacheEntry>();
const inflightRequests = new Map<string, Promise<any>>();

const DEFAULT_REVALIDATE_AFTER_MS = 3000;
const DEFAULT_MAX_AGE_MS = 5 * 60 * 1000;

const SESSION_STORAGE_PREFIX = 'tesserak_swr::';
const MAX_SESSION_BYTES = 260_000;

function readSessionEntry<T>(fullKey: string, maxAgeMs: number): CacheEntry<T> | undefined {
  if (typeof window === 'undefined') return undefined;
  try {
    const raw = window.sessionStorage.getItem(`${SESSION_STORAGE_PREFIX}${fullKey}`);
    if (!raw) return undefined;
    const parsed = JSON.parse(raw) as CacheEntry<T>;
    if (!parsed || typeof parsed.fetchedAt !== 'number') return undefined;
    if (Date.now() - parsed.fetchedAt > maxAgeMs) {
      window.sessionStorage.removeItem(`${SESSION_STORAGE_PREFIX}${fullKey}`);
      return undefined;
    }
    return parsed;
  } catch {
    return undefined;
  }
}

function writeSessionEntry<T>(fullKey: string, entry: CacheEntry<T>): void {
  if (typeof window === 'undefined') return;
  try {
    const encoded = JSON.stringify(entry);
    if (encoded.length <= MAX_SESSION_BYTES) {
      window.sessionStorage.setItem(`${SESSION_STORAGE_PREFIX}${fullKey}`, encoded);
    }
  } catch {
    // Ignore storage quota or private-mode restrictions
  }
}

function removeSessionEntries(match?: (fullKey: string) => boolean): void {
  if (typeof window === 'undefined') return;
  try {
    const keysToDelete: string[] = [];
    for (let i = 0; i < window.sessionStorage.length; i += 1) {
      const storageKey = window.sessionStorage.key(i);
      if (!storageKey || !storageKey.startsWith(SESSION_STORAGE_PREFIX)) continue;
      const fullKey = storageKey.slice(SESSION_STORAGE_PREFIX.length);
      if (!match || match(fullKey)) {
        keysToDelete.push(storageKey);
      }
    }
    keysToDelete.forEach((k) => window.sessionStorage.removeItem(k));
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
      removeSessionEntries((k) => k === fullKey);
      return undefined;
    }
    return entry.data as T;
  }
  const stored = readSessionEntry<T>(fullKey, maxAgeMs);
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
  writeSessionEntry(fullKey, entry);
}

export function clearSwrCache(): void {
  cacheStore.clear();
  inflightRequests.clear();
  removeSessionEntries();
}

export function invalidateSwrCache(userEmail?: string, keyPrefix?: string): void {
  if (!userEmail && !keyPrefix) {
    cacheStore.clear();
    inflightRequests.clear();
    removeSessionEntries();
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
  removeSessionEntries(shouldRemove);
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
      writeSessionEntry(fullKey, entry);
      return result;
    })
    .finally(() => {
      inflightRequests.delete(fullKey);
    });

  inflightRequests.set(fullKey, reqPromise);
  return reqPromise;
}
