import { useEffect, useState } from 'react';
import { apiUrl } from '../../config/api';
import {
  getActiveSwrOrgId,
  invalidateSwrCache,
  readSwrCache,
  writeSwrCache,
} from '../../utils/swrCache';

export interface ClusterTarget {
  accountId: string;
  region: string;
  name: string;
}

export const scopePath = (cluster: ClusterTarget) =>
  [cluster.accountId, cluster.region, cluster.name].map(encodeURIComponent).join('/');

export const workspacePath = (cluster: ClusterTarget, page: 'overview' | 'browse' | 'terminal') =>
  `/clusters/${scopePath(cluster)}/${page}`;

export const clusterApi = (cluster: ClusterTarget) => `/api/kubernetes/${scopePath(cluster)}`;

export function withQuery(path: string, values: Record<string, string | undefined>) {
  const search = new URLSearchParams();
  Object.entries(values).forEach(([key, value]) => {
    if (value) search.set(key, value);
  });
  return search.toString() ? `${path}?${search}` : path;
}

export class ApiError extends Error {
  readonly status: number;
  /** Parsed JSON body, when the server returned one, so callers can read structured details. */
  readonly payload: unknown;

  constructor(status: number, message: string, payload?: unknown) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.payload = payload;
  }
}

export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(apiUrl(path), { cache: 'no-store', ...init });
  if (!response.ok) {
    const body = await response.text();
    let detail = '';
    let payload: unknown;
    if (response.headers.get('content-type')?.includes('application/json')) {
      try {
        const error = JSON.parse(body);
        payload = error;
        if (typeof error.detail === 'string') detail = error.detail;
        else if (typeof error.detail?.message === 'string') detail = error.detail.message;
      } catch {
        detail = body.trim();
      }
    }
    throw new ApiError(response.status, `${response.status} ${detail || response.statusText || 'Request failed'}`, payload);
  }
  if (response.status === 204) return undefined as T;
  return response.json();
}

export const errorMessage = (error: unknown) =>
  error instanceof Error ? error.message : 'Unexpected Kubernetes request error';

type ReadResult<T> = { data?: T; error?: string; loading: boolean };

export function currentSwrUser(): string {
  try {
    return (typeof localStorage !== 'undefined' && localStorage.getItem('currentUser')) || 'anon';
  } catch {
    return 'anon';
  }
}

export function currentSwrOrg(): string {
  return getActiveSwrOrgId();
}

function isSwrCacheableUrl(url: string | null): url is string {
  if (!url) return false;
  if (url.includes('/terminal/')) return false;
  if (url.includes('/logs/stream') || url.includes('/logs?') || url.endsWith('/logs')) return false;
  return true;
}

export function withBackendRefreshParam(url: string): string {
  const supportsRefresh =
    url === '/api/kubernetes/clusters' ||
    url.startsWith('/api/kubernetes/clusters?') ||
    url === '/api/kubernetes/fleet-summary' ||
    url.startsWith('/api/kubernetes/fleet-summary?') ||
    /\/summary(\?|$)/.test(url) ||
    /\/kinds(\?|$)/.test(url) ||
    /\/resources\//.test(url) ||
    /\/nodes\/[^/]+\/detail(\?|$)/.test(url) ||
    /\/terminal\/options(\?|$)/.test(url);
  if (!supportsRefresh) return url;
  if (/[?&]refresh=/.test(url)) return url;
  return url.includes('?') ? `${url}&refresh=true` : `${url}?refresh=true`;
}

// Scope the result to the complete URL even during the render before effect cleanup,
// serving instant browser SWR cache while silently revalidating from the backend.
export function useClusterRead<T>(url: string | null, revision = 0): ReadResult<T> {
  const swrOrg = currentSwrOrg();
  const key = `${swrOrg}:${revision}:${url}`;
  const swrEligible = isSwrCacheableUrl(url);
  const swrUser = currentSwrUser();
  const swrKey = url ? `k8s::${url}` : '';
  const initialCached =
    swrEligible && revision === 0 ? readSwrCache<T>(swrUser, swrKey, 30 * 60 * 1000, swrOrg) : undefined;

  const [result, setResult] = useState<{ key: string; url: string | null; data?: T; error?: string } | undefined>(() =>
    initialCached !== undefined ? { key, url, data: initialCached } : undefined
  );

  useEffect(() => {
    if (url === null) return;
    const controller = new AbortController();
    const user = currentSwrUser();
    const org = currentSwrOrg();
    const cacheKey = `k8s::${url}`;

    if (revision > 0 && swrEligible) {
      invalidateSwrCache(user, cacheKey, org);
    } else if (swrEligible) {
      const cached = readSwrCache<T>(user, cacheKey, 30 * 60 * 1000, org);
      if (cached !== undefined) {
        setResult((prev) => (prev?.key === key && prev.data !== undefined ? prev : { key, url, data: cached }));
      }
    }

    const fetchUrl = revision > 0 ? withBackendRefreshParam(url) : url;
    request<T>(fetchUrl, { signal: controller.signal }).then(
      (data) => {
        if (controller.signal.aborted) return;
        if (swrEligible) {
          writeSwrCache(user, cacheKey, data, org);
        }
        setResult({ key, url, data });
      },
      (error) => {
        if (controller.signal.aborted) return;
        setResult((prev) =>
          prev?.key === key && prev.data !== undefined ? prev : { key, url, error: errorMessage(error) }
        );
      }
    );
    return () => controller.abort();
  }, [key, url, revision, swrEligible, swrOrg]);

  if (url === null) return { loading: false };
  if (result?.key === key) {
    return { ...result, loading: false };
  }
  if (result?.url === url && result.data !== undefined) {
    return { data: result.data, loading: true };
  }
  if (initialCached !== undefined) {
    return { data: initialCached, loading: false };
  }
  return { loading: true };
}
