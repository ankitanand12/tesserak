declare global {
  interface Window {
    __TESSERAK_CONFIG__?: {
      API_URL?: string;
    };
  }
}

const LOCAL_DEV_HOSTS = new Set(['localhost', '127.0.0.1', '::1', '[::1]']);

const normalizeBaseUrl = (raw?: string | null): string => {
  const trimmed = (raw || '').trim();
  if (!trimmed || trimmed === '/') {
    return '';
  }
  return trimmed.replace(/\/+$/, '');
};

const resolveConfiguredUrl = (): string | null => {
  if (typeof window !== 'undefined' && window.__TESSERAK_CONFIG__?.API_URL !== undefined) {
    return normalizeBaseUrl(window.__TESSERAK_CONFIG__.API_URL);
  }
  if (process.env.REACT_APP_API_URL !== undefined) {
    return normalizeBaseUrl(process.env.REACT_APP_API_URL);
  }
  return null;
};

/**
 * Resolve the FastAPI backend base URL.
 *
 * Priority:
 * 1. Runtime/build configuration (`window.__TESSERAK_CONFIG__.API_URL` or `REACT_APP_API_URL`)
 * 2. Empty string (same-origin proxy path like `/api/...`) when served over a non-localhost host
 *    such as a VS Code DevTunnel, reverse proxy, or Kubernetes Ingress
 * 3. `http://localhost:8000` for local localhost development and JSDOM test runs
 */
export const getApiBaseUrl = (): string => {
  const configured = resolveConfiguredUrl();
  if (configured !== null) {
    return configured;
  }

  if (typeof window !== 'undefined') {
    const hostname = (window.location?.hostname || '').toLowerCase();
    if (hostname && !LOCAL_DEV_HOSTS.has(hostname)) {
      return '';
    }
  }

  return 'http://localhost:8000';
};

export const apiUrl = (path: string): string => {
  const cleanPath = path.startsWith('/') ? path : `/${path}`;
  const base = getApiBaseUrl();
  return base ? `${base}${cleanPath}` : cleanPath;
};

export const getApiDisplayOrigin = (): string => {
  const base = getApiBaseUrl();
  if (base) {
    return base;
  }
  if (typeof window !== 'undefined' && window.location?.origin) {
    return window.location.origin;
  }
  return 'configured backend service';
};

export const isBackendApiRequest = (url: string): boolean => {
  if (!url || url.includes('/api/auth/')) {
    return false;
  }
  const base = getApiBaseUrl();
  if (base) {
    return url.startsWith(`${base}/`) || url === base;
  }
  if (url.startsWith('/api/') || url.startsWith('/clusters')) {
    return true;
  }
  if (typeof window !== 'undefined' && window.location?.origin) {
    const origin = window.location.origin;
    if (url.startsWith(`${origin}/api/`) || url.startsWith(`${origin}/clusters`)) {
      return true;
    }
  }
  return false;
};
