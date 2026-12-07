interface CacheEntry<T = any> {
  data: T;
  fetchedAt: number;
}

const cacheStore = new Map<string, CacheEntry>();
const inflightRequests = new Map<string, Promise<any>>();

const DEFAULT_REVALIDATE_AFTER_MS = 3000;
const DEFAULT_MAX_AGE_MS = 30 * 60 * 1000;

const STORAGE_PREFIX = 'tesserak_swr::';
const ACTIVE_ORG_STORAGE_KEY = 'tesserak_active_org_id';
const ACTIVE_ORG_OWNER_STORAGE_KEY = 'tesserak_active_org_owner';
const MAX_ENTRY_BYTES = 260_000;

let inMemoryActiveOrgId = 'default';
let inMemoryActiveOrgOwner: string | null = null;

export function getActiveSwrOrgId(): string {
  if (typeof window !== 'undefined') {
    try {
      const stored = (window.localStorage.getItem(ACTIVE_ORG_STORAGE_KEY) || '').trim();
      return stored || 'default';
    } catch {
      return inMemoryActiveOrgId || 'default';
    }
  }
  return inMemoryActiveOrgId || 'default';
}

export function setActiveSwrOrgId(orgId?: string | null): string {
  const normalized = (orgId || '').trim();
  const resolved = !normalized || normalized === 'default' ? 'default' : normalized;
  inMemoryActiveOrgId = resolved;
  if (typeof window !== 'undefined') {
    try {
      if (resolved === 'default') {
        window.localStorage.removeItem(ACTIVE_ORG_STORAGE_KEY);
      } else {
        window.localStorage.setItem(ACTIVE_ORG_STORAGE_KEY, resolved);
      }
    } catch {
      // Ignore storage access errors
    }
  }
  return resolved;
}

export function getActiveSwrOrgOwner(): string | null {
  if (typeof window !== 'undefined') {
    try {
      const stored = (window.localStorage.getItem(ACTIVE_ORG_OWNER_STORAGE_KEY) || '')
        .trim()
        .toLowerCase();
      return stored || null;
    } catch {
      return inMemoryActiveOrgOwner;
    }
  }
  return inMemoryActiveOrgOwner;
}

export function setActiveSwrOrgOwner(ownerEmail?: string | null): string | null {
  const normalized = (ownerEmail || '').trim().toLowerCase() || null;
  inMemoryActiveOrgOwner = normalized;
  if (typeof window !== 'undefined') {
    try {
      if (!normalized) {
        window.localStorage.removeItem(ACTIVE_ORG_OWNER_STORAGE_KEY);
      } else {
        window.localStorage.setItem(ACTIVE_ORG_OWNER_STORAGE_KEY, normalized);
      }
    } catch {
      // Ignore storage access errors
    }
  }
  return normalized;
}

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

export const makeSwrKey = (userEmail: string, key: string, orgId?: string): string => {
  const normalizedEmail = (userEmail || 'anon').trim().toLowerCase();
  const resolvedOrg = (orgId !== undefined ? orgId : getActiveSwrOrgId()).trim() || 'default';
  return `${normalizedEmail}::${resolvedOrg}::${key}`;
};

export function readSwrCache<T>(
  userEmail: string,
  key: string,
  maxAgeMs: number = DEFAULT_MAX_AGE_MS,
  orgId?: string
): T | undefined {
  const fullKey = makeSwrKey(userEmail, key, orgId);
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

export function writeSwrCache<T>(userEmail: string, key: string, data: T, orgId?: string): void {
  const fullKey = makeSwrKey(userEmail, key, orgId);
  const entry: CacheEntry<T> = { data, fetchedAt: Date.now() };
  cacheStore.set(fullKey, entry);
  writeStorageEntry(fullKey, entry);
}

export function clearSwrCache(): void {
  cacheStore.clear();
  inflightRequests.clear();
  removeStorageEntries();
}

export function invalidateSwrCache(userEmail?: string, keyPrefix?: string, orgId?: string): void {
  if (!userEmail && !keyPrefix && !orgId) {
    cacheStore.clear();
    inflightRequests.clear();
    removeStorageEntries();
    return;
  }
  const normalizedEmail = userEmail ? userEmail.trim().toLowerCase() : '';
  const targetOrg =
    orgId !== undefined ? orgId.trim() || 'default' : keyPrefix ? getActiveSwrOrgId() : undefined;

  const shouldRemove = (fullKey: string) => {
    const firstSep = fullKey.indexOf('::');
    const emailPart = firstSep >= 0 ? fullKey.slice(0, firstSep) : fullKey;
    const afterEmail = firstSep >= 0 ? fullKey.slice(firstSep + 2) : '';
    const secondSep = afterEmail.indexOf('::');
    const orgPart = secondSep >= 0 ? afterEmail.slice(0, secondSep) : 'default';
    const rawKey = secondSep >= 0 ? afterEmail.slice(secondSep + 2) : afterEmail;

    if (normalizedEmail && emailPart !== normalizedEmail) return false;
    if (targetOrg && orgPart !== targetOrg) return false;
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
  options?: { force?: boolean; dedupeWindowMs?: number; orgId?: string }
): Promise<T> {
  const fullKey = makeSwrKey(userEmail, key, options?.orgId);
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
