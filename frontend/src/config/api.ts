declare global {
  interface Window {
    __TESSERAK_CONFIG__?: {
      API_URL?: string;
      AUTH0_DOMAIN?: string;
      AUTH0_CLIENT_ID?: string;
      AUTH0_AUDIENCE?: string;
    };
  }
}

export interface RuntimeAuth0Config {
  domain: string;
  clientId: string;
  audience: string;
  isConfigured: boolean;
}

const LOCAL_DEV_HOSTS = new Set(['localhost', '127.0.0.1', '::1', '[::1]']);

const normalizeBaseUrl = (raw?: string | null): string => {
  const trimmed = (raw || '').trim();
  if (!trimmed || trimmed === '/') {
    return '';
  }
  let end = trimmed.length;
  while (end > 0 && trimmed.charCodeAt(end - 1) === 47) {
    end -= 1;
  }
  return trimmed.slice(0, end);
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

const readRuntimeOrEnv = (runtimeValue?: string, envValue?: string): string => {
  const runtimeTrimmed = (runtimeValue || '').trim();
  if (runtimeTrimmed) {
    return runtimeTrimmed;
  }
  return (envValue || '').trim();
};

export const getRuntimeAuth0Config = (): RuntimeAuth0Config => {
  const runtimeConfig = typeof window !== 'undefined' ? window.__TESSERAK_CONFIG__ : undefined;
  const domain = readRuntimeOrEnv(runtimeConfig?.AUTH0_DOMAIN, process.env.REACT_APP_AUTH0_DOMAIN);
  const clientId = readRuntimeOrEnv(runtimeConfig?.AUTH0_CLIENT_ID, process.env.REACT_APP_AUTH0_CLIENT_ID);
  const audience = readRuntimeOrEnv(runtimeConfig?.AUTH0_AUDIENCE, process.env.REACT_APP_AUTH0_AUDIENCE);
  const isConfigured =
    Boolean(domain && clientId) &&
    !domain.includes('your-tenant') &&
    !clientId.includes('your-auth0');

  return {
    domain,
    clientId,
    audience,
    isConfigured,
  };
};
