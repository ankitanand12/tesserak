import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { Auth0Provider, useAuth0 } from '@auth0/auth0-react';
import { useNavigate } from 'react-router-dom';
import {
  clearSwrCache,
  getActiveSwrOrgId,
  getActiveSwrOrgOwner,
  setActiveSwrOrgId,
  setActiveSwrOrgOwner,
} from '../utils/swrCache';
import { apiUrl, getRuntimeAuth0Config, isBackendApiRequest } from '../config/api';
import type {
  AccountType,
  CreateOrgPayload,
  EffectivePermissionsSummary,
  OrgSummary,
  PolicyRule,
} from '../types/user';

export const POST_LOGIN_REDIRECT_KEY = 'tesserakReturnTo';

const isSafeWorkspaceRedirect = (path?: string | null): path is string =>
  Boolean(
    path &&
      path.startsWith('/') &&
      path !== '/' &&
      !path.startsWith('/?') &&
      !path.startsWith('/login') &&
      !path.startsWith('/register') &&
      !path.startsWith('/signup')
  );

export const isClusterSpecificPath = (pathname: string): boolean => {
  const clean = (pathname || '').replace(/\/+$/, '');
  if (!clean.startsWith('/clusters/')) return false;
  if (clean === '/clusters/workspaces/fleet') return false;
  return true;
};

export interface WorkspaceRouterBridge {
  getLocation: () => { pathname: string; search: string };
  navigate: (to: string, options?: { replace?: boolean }) => void;
}

export const peekPostLoginRedirect = (): string | null => {
  try {
    const saved = sessionStorage.getItem(POST_LOGIN_REDIRECT_KEY);
    return isSafeWorkspaceRedirect(saved) ? saved : null;
  } catch {
    return null;
  }
};

export const consumePostLoginRedirect = (): string => {
  try {
    const saved = sessionStorage.getItem(POST_LOGIN_REDIRECT_KEY);
    sessionStorage.removeItem(POST_LOGIN_REDIRECT_KEY);
    if (isSafeWorkspaceRedirect(saved)) {
      return saved;
    }
  } catch {
    // Ignore sessionStorage access errors
  }
  return '/overview';
};

export interface AuthSessionUser {
  email: string;
  firstName: string;
  lastName: string;
  accountType?: AccountType;
  organization?: string;
  avatarUrl?: string;
  authProvider: 'auth0' | 'auth0-demo-sso' | 'email' | 'local';
}

export interface Auth0LoginOptions {
  connection?: string;
  screen_hint?: 'signup' | 'login';
  login_hint?: string;
  returnTo?: string;
}

export interface LocalLoginOptions {
  token?: string;
  profile?: Partial<AuthSessionUser>;
}

interface TesserakAuthContextValue {
  sessionKey?: string;
  isAuthenticated: boolean;
  isLoading: boolean;
  userEmail: string | null;
  sessionUser: AuthSessionUser | null;
  isAuth0Configured: boolean;
  authMode: 'auth0' | 'local-fallback';
  authError: string | null;
  orgs: OrgSummary[];
  activeOrg: OrgSummary | null;
  activeOrgId: string;
  defaultOrgId: string;
  orgsLoading: boolean;
  orgsError: string | null;
  effectivePermissions: EffectivePermissionsSummary | null;
  canPlatform: (scope: string) => boolean;
  refreshAccess: () => Promise<void>;
  switchOrg: (orgId: string) => void;
  refreshOrgs: () => Promise<OrgSummary[]>;
  createOrg: (payload: CreateOrgPayload) => Promise<OrgSummary>;
  setDefaultOrg: (orgId: string) => Promise<void>;
  registerRouterBridge?: (bridge: WorkspaceRouterBridge | null) => void;
  loginWithLocal: (email: string, options?: LocalLoginOptions) => void;
  loginWithAuth0: (options?: Auth0LoginOptions) => Promise<void>;
  simulateAuth0Sso: (email: string, organization?: string) => void;
  logout: () => void;
  getAccessToken: () => Promise<string | null>;
}

const SESSION_TOKEN_KEY = 'tesserakSessionToken';

const resolveAuth0Identity = (auth0User: Record<string, any>) => {
  const sub = String(auth0User.sub || '').trim();
  const isGitHub = sub.toLowerCase().startsWith('github|');
  const nickname = String(auth0User.nickname || '').trim();
  const rawEmail = String(auth0User.email || '').trim().toLowerCase();
  const fallbackHandle =
    nickname.toLowerCase().replace(/[^a-z0-9._-]/g, '') ||
    sub.toLowerCase().replace(/[^a-z0-9._-]/g, '.');
  const email =
    rawEmail ||
    (isGitHub && fallbackHandle
      ? `${fallbackHandle}@users.noreply.github.com`
      : (sub || 'sso-user@tesserak.dev').toLowerCase());

  const fullName = String(auth0User.name || '').trim();
  const nameParts = fullName ? fullName.split(/\s+/) : [];
  const firstName =
    String(auth0User.given_name || '').trim() ||
    nameParts[0] ||
    nickname ||
    'SSO';
  const lastName =
    String(auth0User.family_name || '').trim() ||
    (nameParts.length > 1 ? nameParts.slice(1).join(' ') : '') ||
    (isGitHub ? 'GitHub' : 'User');
  const orgId = String(auth0User.org_id || '').trim();
  const defaultOrganization = orgId || (isGitHub ? 'GitHub SSO' : 'Auth0 Enterprise SSO');
  const picture = String(auth0User.picture || '').trim();

  return {
    email,
    firstName,
    lastName,
    orgId,
    defaultOrganization,
    picture,
  };
};

const TesserakAuthContext = createContext<TesserakAuthContextValue | null>(null);

const readStoredUserProfile = (
  email: string | null,
  profileRevision = 0
): AuthSessionUser | null => {
  if (!email || profileRevision < 0) return null;
  try {
    const users = JSON.parse(localStorage.getItem('users') || '{}');
    const profile = users[email] || {};
    const providerFlag = localStorage.getItem('authProvider');
    const authProvider: AuthSessionUser['authProvider'] =
      providerFlag === 'auth0' || providerFlag === 'auth0-demo-sso' || providerFlag === 'email'
        ? providerFlag
        : 'local';

    return {
      email,
      firstName: profile.firstName || email.split('@')[0] || 'Platform',
      lastName: profile.lastName || 'User',
      accountType: profile.accountType === 'organization' ? 'organization' : 'individual',
      organization: profile.organization || 'Tesserak Platform',
      avatarUrl: profile.avatarUrl,
      authProvider,
    };
  } catch {
    return {
      email,
      firstName: email.split('@')[0] || 'Platform',
      lastName: 'User',
      accountType: 'individual',
      authProvider: 'local',
    };
  }
};

const persistLocalProfile = (
  email: string,
  provider: AuthSessionUser['authProvider'],
  options?: LocalLoginOptions
) => {
  localStorage.setItem('currentUser', email);
  localStorage.setItem('authProvider', provider);
  if (options?.token) {
    localStorage.setItem(SESSION_TOKEN_KEY, options.token);
  }
  const users = JSON.parse(localStorage.getItem('users') || '{}');
  users[email] = {
    ...users[email],
    ...options?.profile,
    email,
  };
  localStorage.setItem('users', JSON.stringify(users));
};

const installBackendAuthInterceptor = (
  resolveToken: () => Promise<string | null>,
  resolveUserEmail: () => string | null,
  resolveOrgId: () => string
): (() => void) => {
  const origFetch = window.fetch.bind(window);
  let inflightTokenPromise: Promise<string | null> | null = null;

  const getSingleFlightToken = async (): Promise<string | null> => {
    if (!inflightTokenPromise) {
      inflightTokenPromise = resolveToken().finally(() => {
        inflightTokenPromise = null;
      });
    }
    return inflightTokenPromise;
  };

  window.fetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url =
      typeof input === 'string'
        ? input
        : input instanceof Request
        ? input.url
        : input.toString();

    if (isBackendApiRequest(url)) {
      const headers = new Headers(
        init?.headers || (input instanceof Request ? input.headers : undefined)
      );
      const activeEmail = resolveUserEmail();
      if (activeEmail) {
        headers.set('x-user-email', activeEmail);
      }
      const activeOrgId = resolveOrgId();
      if (activeOrgId && !headers.has('X-Org-Id')) {
        headers.set('X-Org-Id', activeOrgId);
      }
      try {
        const token = await getSingleFlightToken();
        if (token && !headers.has('Authorization')) {
          headers.set('Authorization', `Bearer ${token}`);
        }
      } catch (err) {
        console.warn('Auth token retrieval failed for backend request:', err);
      }
      return origFetch(input, { ...init, headers });
    }
    return origFetch(input, init);
  };

  return () => {
    window.fetch = origFetch;
  };
};

const normalizeOrgList = (raw: any): OrgSummary[] => {
  if (!Array.isArray(raw)) return [];
  return raw
    .filter((item) => item && typeof item.id === 'string' && item.id.trim().length > 0)
    .map((item) => ({
      id: String(item.id),
      slug: String(item.slug || item.id),
      name: String(item.name || item.slug || 'Workspace'),
      accountType: String(item.accountType || (item.isPersonal ? 'personal' : 'organization')),
      baseRole: String(item.baseRole || 'owner'),
      isPersonal: Boolean(item.isPersonal ?? item.accountType === 'personal'),
      isDefault: Boolean(item.isDefault ?? item.is_default ?? false),
      memberCount: typeof item.memberCount === 'number' ? item.memberCount : undefined,
      createdAt: typeof item.createdAt === 'string' ? item.createdAt : undefined,
      updatedAt: typeof item.updatedAt === 'string' ? item.updatedAt : undefined,
    }));
};

const useWorkspaceOrgs = (isAuthenticated: boolean, userEmail: string | null) => {
  const normalizedEmail = (userEmail || '').trim().toLowerCase() || null;
  const [orgs, setOrgs] = useState<OrgSummary[]>([]);
  const [activeOrgId, setActiveOrgId] = useState<string>(() => {
    const stored = getActiveSwrOrgId();
    return stored && stored !== 'default' ? stored : '';
  });
  const [defaultOrgId, setDefaultOrgId] = useState<string>('');
  const [orgsLoading, setOrgsLoading] = useState<boolean>(false);
  const [orgsError, setOrgsError] = useState<string | null>(null);

  const orgsRef = useRef<OrgSummary[]>(orgs);
  orgsRef.current = orgs;
  const activeOrgIdRef = useRef<string>(activeOrgId);
  activeOrgIdRef.current = activeOrgId;
  const prevEmailRef = useRef<string | null>(normalizedEmail);
  const refreshGenRef = useRef<number>(0);
  const inflightRefreshRef = useRef<{ gen: number; promise: Promise<OrgSummary[]> } | null>(null);
  const routerBridgeRef = useRef<WorkspaceRouterBridge | null>(null);

  const registerRouterBridge = useCallback((bridge: WorkspaceRouterBridge | null) => {
    routerBridgeRef.current = bridge;
  }, []);

  const readUrlWorkspaceParam = useCallback((): string => {
    const routerSearch = routerBridgeRef.current?.getLocation().search || '';
    const windowSearch = typeof window !== 'undefined' ? window.location.search || '' : '';
    const search = routerSearch || windowSearch;
    if (!search) return '';
    return (new URLSearchParams(search).get('workspace') || '').trim();
  }, []);

  const resetOrgs = useCallback(() => {
    refreshGenRef.current += 1;
    inflightRefreshRef.current = null;
    setActiveSwrOrgId('default');
    setActiveSwrOrgOwner(null);
    activeOrgIdRef.current = '';
    orgsRef.current = [];
    setActiveOrgId('');
    setDefaultOrgId('');
    setOrgs([]);
    setOrgsError(null);
    setOrgsLoading(false);
  }, []);

  useLayoutEffect(() => {
    const prevEmail = prevEmailRef.current;
    const storedOwner = getActiveSwrOrgOwner();

    if (prevEmail !== normalizedEmail) {
      prevEmailRef.current = normalizedEmail;
      if (normalizedEmail === null) {
        // Only clear persisted org state when an active authenticated user signs out / clears
        if (prevEmail !== null) {
          resetOrgs();
        }
      } else if (prevEmail === null) {
        // Hydrating null -> email (e.g. Auth0 initial loading -> resolved):
        // Preserve localStorage org ID if stored owner matches or is unset (migration),
        // and reset only when a different authenticated owner previously held it.
        if (storedOwner && storedOwner !== normalizedEmail) {
          resetOrgs();
        }
        setActiveSwrOrgOwner(normalizedEmail);
      } else {
        // Switching directly between two distinct authenticated emails
        resetOrgs();
        setActiveSwrOrgOwner(normalizedEmail);
      }
      return;
    }

    if (normalizedEmail) {
      if (storedOwner && storedOwner !== normalizedEmail) {
        resetOrgs();
      }
      setActiveSwrOrgOwner(normalizedEmail);
    }
  }, [normalizedEmail, resetOrgs]);

  const switchOrg = useCallback(
    (nextOrgId: string) => {
      const cleaned = (nextOrgId || '').trim();
      activeOrgIdRef.current = cleaned;
      setActiveSwrOrgId(cleaned || 'default');
      if (normalizedEmail) {
        setActiveSwrOrgOwner(normalizedEmail);
      }
      setActiveOrgId(cleaned);

      const targetOrg = orgsRef.current.find((o) => o.id === cleaned);
      const bridge = routerBridgeRef.current;
      if (targetOrg?.slug && bridge) {
        const { pathname, search } = bridge.getLocation();
        if (isClusterSpecificPath(pathname)) {
          bridge.navigate(`/clusters?workspace=${encodeURIComponent(targetOrg.slug)}`, {
            replace: true,
          });
        } else {
          const params = new URLSearchParams(search || '');
          if (params.get('workspace') !== targetOrg.slug) {
            params.set('workspace', targetOrg.slug);
            const qs = params.toString();
            bridge.navigate(`${pathname}${qs ? `?${qs}` : ''}`, { replace: true });
          }
        }
      }
    },
    [normalizedEmail]
  );

  const refreshOrgs = useCallback(async (): Promise<OrgSummary[]> => {
    if (!isAuthenticated || !normalizedEmail) {
      return [];
    }
    const reqGen = ++refreshGenRef.current;
    setOrgsLoading(true);
    setOrgsError(null);

    const resolveIfSuperseded = async (): Promise<OrgSummary[] | null> => {
      if (reqGen === refreshGenRef.current) {
        return null;
      }
      const latest = inflightRefreshRef.current;
      if (latest && latest.gen > reqGen) {
        return await latest.promise;
      }
      return [];
    };

    const runPromise: Promise<OrgSummary[]> = (async () => {
      try {
        const res = await fetch(apiUrl('/api/orgs'));
        const supersededAfterFetch = await resolveIfSuperseded();
        if (supersededAfterFetch !== null) {
          return supersededAfterFetch;
        }
        if (!res || !res.ok) {
          const errBody =
            res && typeof res.json === 'function' ? await res.json().catch(() => null) : null;
          const supersededAfterErrJson = await resolveIfSuperseded();
          if (supersededAfterErrJson !== null) {
            return supersededAfterErrJson;
          }
          const errMsg =
            (typeof errBody?.detail === 'string' && errBody.detail.trim()) ||
            (typeof errBody?.detail?.message === 'string' && errBody.detail.message.trim()) ||
            (typeof errBody?.message === 'string' && errBody.message.trim()) ||
            (res?.status
              ? `Failed to load workspaces (HTTP ${res.status})`
              : 'Failed to load workspaces');
          setOrgsError(errMsg);
          return [];
        }
        const data = await res.json().catch(() => null);
        const supersededAfterJson = await resolveIfSuperseded();
        if (supersededAfterJson !== null) {
          return supersededAfterJson;
        }
        if (!data || !Array.isArray(data.orgs)) {
          setOrgsError('Failed to load workspaces: invalid response from server');
          return [];
        }
        const rawNextOrgs = normalizeOrgList(data.orgs);
        const serverDefaultId =
          typeof data.defaultOrgId === 'string' && rawNextOrgs.some((o) => o.id === data.defaultOrgId)
            ? data.defaultOrgId
            : rawNextOrgs.find((o) => o.isDefault)?.id || '';
        const nextOrgs = rawNextOrgs.map((o) => ({
          ...o,
          isDefault: Boolean(o.isDefault || (serverDefaultId && o.id === serverDefaultId)),
        }));

        const urlWs = readUrlWorkspaceParam();
        const urlMatchedOrg = urlWs
          ? nextOrgs.find(
              (o) =>
                o.slug.toLowerCase() === urlWs.toLowerCase() ||
                o.id.toLowerCase() === urlWs.toLowerCase()
            )
          : undefined;

        const currentStored = getActiveSwrOrgId();
        const preferredId =
          activeOrgIdRef.current || (currentStored !== 'default' ? currentStored : '');

        let resolvedId = '';
        if (urlMatchedOrg) {
          resolvedId = urlMatchedOrg.id;
        } else if (preferredId && nextOrgs.some((o) => o.id === preferredId)) {
          resolvedId = preferredId;
        } else if (serverDefaultId) {
          resolvedId = serverDefaultId;
        } else if (
          typeof data.activeOrgId === 'string' &&
          nextOrgs.some((o) => o.id === data.activeOrgId)
        ) {
          resolvedId = data.activeOrgId;
        } else if (nextOrgs.length > 0) {
          resolvedId = nextOrgs[0].id;
        }

        const supersededBeforeCommit = await resolveIfSuperseded();
        if (supersededBeforeCommit !== null) {
          return supersededBeforeCommit;
        }
        orgsRef.current = nextOrgs;
        activeOrgIdRef.current = resolvedId;
        setActiveSwrOrgId(resolvedId || 'default');
        setActiveSwrOrgOwner(normalizedEmail);
        setActiveOrgId(resolvedId);
        setDefaultOrgId(serverDefaultId);
        setOrgs(nextOrgs);
        setOrgsError(null);
        return nextOrgs;
      } catch (err) {
        const supersededOnErr = await resolveIfSuperseded();
        if (supersededOnErr !== null) {
          return supersededOnErr;
        }
        setOrgsError(err instanceof Error ? err.message : 'Failed to load workspaces');
        return [];
      } finally {
        if (reqGen === refreshGenRef.current) {
          if (inflightRefreshRef.current?.gen === reqGen) {
            inflightRefreshRef.current = null;
          }
          setOrgsLoading(false);
        }
      }
    })();

    inflightRefreshRef.current = { gen: reqGen, promise: runPromise };
    return await runPromise;
  }, [isAuthenticated, normalizedEmail, readUrlWorkspaceParam]);

  useEffect(() => {
    if (!isAuthenticated || !normalizedEmail) return;
    void refreshOrgs();
  }, [isAuthenticated, normalizedEmail, refreshOrgs]);

  const createOrg = useCallback(
    async (payload: CreateOrgPayload): Promise<OrgSummary> => {
      const res = await fetch(apiUrl('/api/orgs'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: payload.name.trim(),
          ...(payload.slug?.trim() ? { slug: payload.slug.trim() } : {}),
          accountType: payload.accountType || 'organization',
        }),
      });
      if (!res) {
        throw new Error('Failed to create organization');
      }
      const body = typeof res.json === 'function' ? await res.json().catch(() => ({})) : {};
      if (!res.ok) {
        const msg =
          (typeof body?.detail === 'string' && body.detail) ||
          body?.detail?.message ||
          body?.message ||
          (res.status
            ? `Failed to create organization (HTTP ${res.status})`
            : 'Failed to create organization');
        throw new Error(msg);
      }
      const rawOrg = body?.org || body;
      const [created] = normalizeOrgList([rawOrg]);
      if (!created) {
        throw new Error('Organization created without a valid workspace ID');
      }
      const nextList = [...orgsRef.current.filter((o) => o.id !== created.id), created];
      orgsRef.current = nextList;
      setOrgs((prev) => {
        const filtered = prev.filter((o) => o.id !== created.id);
        return [...filtered, created];
      });
      switchOrg(created.id);
      return created;
    },
    [switchOrg]
  );

  const setDefaultOrg = useCallback(async (targetOrgId: string): Promise<void> => {
    const cleaned = (targetOrgId || '').trim();
    if (!cleaned) {
      throw new Error('Workspace ID is required');
    }
    const res = await fetch(
      apiUrl(`/api/orgs/${encodeURIComponent(cleaned)}/default`),
      { method: 'PUT' }
    );
    if (!res) {
      throw new Error('Failed to set default workspace');
    }
    const body = typeof res.json === 'function' ? await res.json().catch(() => ({})) : {};
    if (!res.ok) {
      const msg =
        (typeof body?.detail === 'string' && body.detail) ||
        body?.detail?.message ||
        body?.message ||
        (res.status
          ? `Failed to set default workspace (HTTP ${res.status})`
          : 'Failed to set default workspace');
      throw new Error(msg);
    }
    const resolvedDefault =
      typeof body?.defaultOrgId === 'string' && body.defaultOrgId.trim()
        ? body.defaultOrgId.trim()
        : cleaned;
    setDefaultOrgId(resolvedDefault);
    setOrgs((prev) => {
      const updated = prev.map((o) => ({
        ...o,
        isDefault: o.id === resolvedDefault,
      }));
      orgsRef.current = updated;
      return updated;
    });
  }, []);

  const activeOrg = useMemo(
    () => orgs.find((o) => o.id === activeOrgId) || orgs[0] || null,
    [orgs, activeOrgId]
  );

  return {
    orgs,
    activeOrg,
    activeOrgId,
    activeOrgIdRef,
    defaultOrgId,
    orgsLoading,
    orgsError,
    switchOrg,
    refreshOrgs,
    createOrg,
    setDefaultOrg,
    resetOrgs,
    registerRouterBridge,
    readUrlWorkspaceParam,
  };
};

const normalizePolicyRules = (raw: any): PolicyRule[] => {
  if (!Array.isArray(raw)) return [];
  return raw
    .filter((r) => r && typeof r === 'object')
    .map((r) => ({
      effect: r.effect === 'deny' ? 'deny' : 'allow',
      clusters: Array.isArray(r.clusters) ? r.clusters.map(String) : ['*'],
      namespaces: Array.isArray(r.namespaces) ? r.namespaces.map(String) : ['*'],
      k8sResources: Array.isArray(r.k8sResources ?? r.k8s_resources)
        ? (r.k8sResources ?? r.k8s_resources).map(String)
        : ['*'],
      actions: Array.isArray(r.actions) ? r.actions.map(String) : ['view'],
      platformScopes: Array.isArray(r.platformScopes ?? r.platform_scopes)
        ? (r.platformScopes ?? r.platform_scopes).map(String)
        : [],
    }));
};

const normalizeEffectivePermissions = (
  raw: any,
  fallbackOrgId: string,
  fallbackEmail: string | null,
  fallbackBaseRole?: string
): EffectivePermissionsSummary | null => {
  if (!raw || typeof raw !== 'object') return null;
  const payload = raw.effective && typeof raw.effective === 'object' ? raw.effective : raw;
  const hasAnyRbacField =
    'baseRole' in payload ||
    'base_role' in payload ||
    'platformScopes' in payload ||
    'platform_scopes' in payload ||
    'policyFingerprint' in payload ||
    'policy_fingerprint' in payload;
  if (!hasAnyRbacField) {
    return null;
  }

  return {
    orgId: String(payload.orgId ?? payload.org_id ?? fallbackOrgId),
    userEmail: String(payload.userEmail ?? payload.user_email ?? fallbackEmail ?? ''),
    baseRole: String(payload.baseRole ?? payload.base_role ?? fallbackBaseRole ?? 'owner'),
    groupIds: Array.isArray(payload.groupIds ?? payload.group_ids)
      ? (payload.groupIds ?? payload.group_ids).map(String)
      : undefined,
    groupNames: Array.isArray(payload.groupNames ?? payload.group_names)
      ? (payload.groupNames ?? payload.group_names).map(String)
      : undefined,
    groups: Array.isArray(payload.groups) ? payload.groups : [],
    platformScopes: Array.isArray(payload.platformScopes ?? payload.platform_scopes)
      ? (payload.platformScopes ?? payload.platform_scopes).map(String)
      : [],
    denyPlatformScopes: Array.isArray(payload.denyPlatformScopes ?? payload.deny_platform_scopes)
      ? (payload.denyPlatformScopes ?? payload.deny_platform_scopes).map(String)
      : [],
    allowRules: normalizePolicyRules(payload.allowRules ?? payload.allow_rules),
    denyRules: normalizePolicyRules(payload.denyRules ?? payload.deny_rules),
    policyFingerprint: String(payload.policyFingerprint ?? payload.policy_fingerprint ?? ''),
    isClusterAdmin: Boolean(payload.isClusterAdmin ?? payload.is_cluster_admin ?? false),
    clusterWide:
      typeof (payload.clusterWide ?? payload.cluster_wide) === 'boolean'
        ? Boolean(payload.clusterWide ?? payload.cluster_wide)
        : undefined,
    allowedNamespaces: Array.isArray(payload.allowedNamespaces ?? payload.allowed_namespaces)
      ? (payload.allowedNamespaces ?? payload.allowed_namespaces).map(String)
      : undefined,
    deniedNamespaces: Array.isArray(payload.deniedNamespaces ?? payload.denied_namespaces)
      ? (payload.deniedNamespaces ?? payload.denied_namespaces).map(String)
      : undefined,
  };
};

const matchesPlatformScope = (pattern: string, wanted: string): boolean => {
  const p = (pattern || '').trim();
  if (!p) return false;
  if (p === '*' || p === wanted) return true;
  if (p.endsWith(':*')) {
    return wanted.startsWith(p.slice(0, -1));
  }
  if (p.startsWith('*:')) {
    return wanted.endsWith(p.slice(1));
  }
  return false;
};

const useEffectiveAccess = (
  isAuthenticated: boolean,
  userEmail: string | null,
  activeOrgId: string,
  activeOrg: OrgSummary | null
) => {
  const [effectivePermissions, setEffectivePermissions] =
    useState<EffectivePermissionsSummary | null>(null);

  const normalizedEmail = (userEmail || '').trim().toLowerCase() || null;

  useLayoutEffect(() => {
    setEffectivePermissions(null);
  }, [isAuthenticated, normalizedEmail, activeOrgId]);

  const refreshAccess = useCallback(async (): Promise<void> => {
    if (!isAuthenticated || !normalizedEmail || !activeOrgId) {
      setEffectivePermissions(null);
      return;
    }
    try {
      const res = await fetch(
        apiUrl(`/api/orgs/${encodeURIComponent(activeOrgId)}/access/me`)
      );
      if (!res || !res.ok) {
        setEffectivePermissions(null);
        return;
      }
      const data = await res.json().catch(() => null);
      const parsed = normalizeEffectivePermissions(
        data,
        activeOrgId,
        normalizedEmail,
        activeOrg?.baseRole
      );
      setEffectivePermissions(parsed);
    } catch {
      setEffectivePermissions(null);
    }
  }, [isAuthenticated, normalizedEmail, activeOrgId, activeOrg?.baseRole]);

  useEffect(() => {
    if (!isAuthenticated || !normalizedEmail || !activeOrgId) {
      return;
    }
    void refreshAccess();
  }, [isAuthenticated, normalizedEmail, activeOrgId, refreshAccess]);

  const canPlatform = useCallback(
    (scope: string): boolean => {
      const wanted = (scope || '').trim();
      if (!wanted) return true;

      if (effectivePermissions) {
        if (effectivePermissions.baseRole === 'owner') return true;
        const explicitlyDeniedScope = (effectivePermissions.denyPlatformScopes || []).some(
          (pattern) => matchesPlatformScope(pattern, wanted)
        );
        if (explicitlyDeniedScope) return false;
        const explicitlyDenied = effectivePermissions.denyRules.some((rule) =>
          (rule.platformScopes || []).some((pattern) => matchesPlatformScope(pattern, wanted))
        );
        if (explicitlyDenied) return false;

        if (
          effectivePermissions.platformScopes.some((pattern) =>
            matchesPlatformScope(pattern, wanted)
          )
        ) {
          return true;
        }
        return effectivePermissions.allowRules.some((rule) =>
          (rule.platformScopes || []).some((pattern) => matchesPlatformScope(pattern, wanted))
        );
      }

      // Safe fallback while access/me is loading or mocked with {} in unit tests
      const role = (activeOrg?.baseRole || '').toLowerCase();
      if (!role) return true;
      if (role === 'owner') return true;
      if (role === 'admin') {
        return wanted !== 'org:delete' && wanted !== 'org:export';
      }
      if (role === 'viewer') {
        return wanted.endsWith(':read');
      }
      if (role === 'operator') {
        return ![
          'org:delete',
          'org:export',
          'members:manage',
          'groups:manage',
          'policies:manage',
        ].includes(wanted);
      }
      if (role === 'custom') {
        return false;
      }
      return true;
    },
    [effectivePermissions, activeOrg?.baseRole]
  );

  return {
    effectivePermissions,
    canPlatform,
    refreshAccess,
  };
};

const Auth0SdkBridge: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const {
    isLoading,
    isAuthenticated: auth0Authed,
    user: auth0User,
    error,
    loginWithRedirect,
    logout: auth0Logout,
    getAccessTokenSilently,
  } = useAuth0();

  const [localEmail, setLocalEmail] = useState<string | null>(() =>
    localStorage.getItem('currentUser')
  );
  const [localToken, setLocalToken] = useState<string | null>(() =>
    localStorage.getItem(SESSION_TOKEN_KEY)
  );
  const [authProvider, setAuthProvider] = useState<AuthSessionUser['authProvider']>(() => {
    const p = localStorage.getItem('authProvider');
    return p === 'auth0' || p === 'auth0-demo-sso' || p === 'email' ? p : 'local';
  });
  const [profileTick, setProfileTick] = useState(0);

  useEffect(() => {
    const handleProfileUpdate = () => setProfileTick((t) => t + 1);
    window.addEventListener('tesserak-profile-updated', handleProfileUpdate);
    return () => window.removeEventListener('tesserak-profile-updated', handleProfileUpdate);
  }, []);

  const lastSyncedSigRef = useRef<string>('');
  const hasAuth0User = Boolean(auth0User);
  const auth0Email = auth0User?.email;
  const auth0Sub = auth0User?.sub;
  const auth0Nickname = auth0User?.nickname;
  const auth0Picture = auth0User?.picture;
  const auth0GivenName = auth0User?.given_name;
  const auth0FamilyName = auth0User?.family_name;
  const auth0Name = auth0User?.name;
  const auth0OrgId = auth0User?.org_id;

  const auth0Identity = useMemo(() => {
    if (!hasAuth0User) return null;
    return resolveAuth0Identity({
      email: auth0Email,
      sub: auth0Sub,
      nickname: auth0Nickname,
      picture: auth0Picture,
      given_name: auth0GivenName,
      family_name: auth0FamilyName,
      name: auth0Name,
      org_id: auth0OrgId,
    });
  }, [
    hasAuth0User,
    auth0Email,
    auth0Sub,
    auth0Nickname,
    auth0Picture,
    auth0GivenName,
    auth0FamilyName,
    auth0Name,
    auth0OrgId,
  ]);

  useLayoutEffect(() => {
    if (auth0Authed && auth0Identity) {
      const {
        email,
        firstName,
        lastName,
        orgId,
        defaultOrganization,
        picture: ssoPicture,
      } = auth0Identity;
      const sig = `${email}|${ssoPicture}|${firstName}|${lastName}|${orgId}`;
      if (lastSyncedSigRef.current === sig) {
        return;
      }
      lastSyncedSigRef.current = sig;

      localStorage.setItem('currentUser', email);
      localStorage.setItem('authProvider', 'auth0');
      localStorage.removeItem(SESSION_TOKEN_KEY);
      const users = JSON.parse(localStorage.getItem('users') || '{}');
      users[email] = {
        ...users[email],
        email,
        firstName,
        lastName,
        accountType: orgId ? 'organization' : users[email]?.accountType || 'individual',
        organization: orgId || users[email]?.organization || defaultOrganization,
        avatarUrl: users[email]?.avatarUrl || ssoPicture,
      };
      localStorage.setItem('users', JSON.stringify(users));
      setAuthProvider('auth0');
      setLocalToken(null);
      setLocalEmail(email);
      setProfileTick((t) => t + 1);
    } else {
      lastSyncedSigRef.current = '';
    }
  }, [auth0Authed, auth0Identity]);

  const hasEmailSession = Boolean(localEmail && localToken);
  const effectiveEmail = auth0Authed
    ? (auth0Identity ? auth0Identity.email : localEmail || '').toLowerCase() || null
    : hasEmailSession
    ? localEmail
    : null;
  const isAuthed = Boolean(auth0Authed || hasEmailSession);

  const auth0AuthedRef = useRef(auth0Authed);
  auth0AuthedRef.current = auth0Authed;
  const localTokenRef = useRef(localToken);
  localTokenRef.current = localToken;
  const effectiveEmailRef = useRef(effectiveEmail);
  effectiveEmailRef.current = effectiveEmail;
  const getTokenRef = useRef(getAccessTokenSilently);
  getTokenRef.current = getAccessTokenSilently;
  const loginWithRedirectRef = useRef(loginWithRedirect);
  loginWithRedirectRef.current = loginWithRedirect;
  const auth0LogoutRef = useRef(auth0Logout);
  auth0LogoutRef.current = auth0Logout;

  const {
    orgs,
    activeOrg,
    activeOrgId,
    activeOrgIdRef,
    defaultOrgId,
    orgsLoading,
    orgsError,
    switchOrg,
    refreshOrgs,
    createOrg,
    setDefaultOrg,
    resetOrgs,
    registerRouterBridge,
    readUrlWorkspaceParam,
  } = useWorkspaceOrgs(isAuthed, effectiveEmail);

  const { effectivePermissions, canPlatform, refreshAccess } = useEffectiveAccess(
    isAuthed,
    effectiveEmail,
    activeOrgId,
    activeOrg
  );

  const hasBackendAuth = auth0Authed || Boolean(localToken);

  // Attach Auth0 RS256 JWT or signed email session token + normalized x-user-email + X-Org-Id to FastAPI requests
  useLayoutEffect(() => {
    if (!hasBackendAuth) return;
    return installBackendAuthInterceptor(
      async () => {
        if (auth0AuthedRef.current) {
          const { audience } = getRuntimeAuth0Config();
          const token = audience
            ? await getTokenRef.current({ authorizationParams: { audience } })
            : await getTokenRef.current();
          return token ?? null;
        }
        return localTokenRef.current;
      },
      () => effectiveEmailRef.current,
      () => activeOrgIdRef.current
    );
  }, [hasBackendAuth, activeOrgIdRef]);

  // Persist/hydrate Auth0 SSO user profile with PostgreSQL once authenticated
  useEffect(() => {
    if (!auth0Authed || !auth0Identity || !effectiveEmail) return;
    let active = true;
    const syncProfile = async () => {
      try {
        const res = await fetch(apiUrl('/api/profile'), {
          headers: { 'x-user-email': effectiveEmail },
        });
        if (!active || !res.ok) return;
        const dbProfile = await res.json();
        const users = JSON.parse(localStorage.getItem('users') || '{}');
        const existing = users[effectiveEmail] || {};
        const identity = auth0Identity;
        const ssoPicture = identity.picture;
        const resolvedAvatar =
          (dbProfile?.avatarUrl || '').trim() ||
          ssoPicture ||
          (existing.avatarUrl || '').trim();

        if (dbProfile && (dbProfile.firstName || dbProfile.avatarUrl)) {
          users[effectiveEmail] = {
            ...existing,
            ...dbProfile,
            avatarUrl: resolvedAvatar,
          };
          localStorage.setItem('users', JSON.stringify(users));
          setProfileTick((t) => t + 1);
          // Backfill DB if Auth0/Google/GitHub provided a picture but PostgreSQL had none yet
          if (!(dbProfile.avatarUrl || '').trim() && ssoPicture) {
            await fetch(apiUrl('/api/profile'), {
              method: 'PUT',
              headers: {
                'Content-Type': 'application/json',
                'x-user-email': effectiveEmail,
              },
              body: JSON.stringify({ avatarUrl: ssoPicture }),
            });
          }
          return;
        }
        await fetch(apiUrl('/api/profile'), {
          method: 'PUT',
          headers: {
            'Content-Type': 'application/json',
            'x-user-email': effectiveEmail,
          },
          body: JSON.stringify({
            firstName: identity.firstName,
            lastName: identity.lastName,
            accountType: identity.orgId ? 'organization' : 'individual',
            organization: identity.defaultOrganization,
            authProvider: 'auth0',
            avatarUrl: resolvedAvatar,
          }),
        });
      } catch {
        // Non-fatal profile sync fallback
      }
    };
    void syncProfile();
    return () => {
      active = false;
    };
  }, [auth0Authed, auth0Identity, effectiveEmail]);

  const sessionUser = useMemo(() => {
    const base = readStoredUserProfile(effectiveEmail, profileTick);
    if (!base) return null;
    return {
      ...base,
      avatarUrl: base.avatarUrl || auth0Picture || '',
      authProvider,
    };
  }, [effectiveEmail, authProvider, auth0Picture, profileTick]);

  const baseSessionKey = auth0Authed
    ? `auth0:${auth0Sub || effectiveEmail}`
    : `email:${effectiveEmail}`;
  const sessionKey = `${baseSessionKey}::${activeOrgId || 'default'}`;
  const authError = error?.message || null;

  const loginWithLocal = useCallback((email: string, options?: LocalLoginOptions) => {
    const provider: AuthSessionUser['authProvider'] = options?.token ? 'email' : 'local';
    persistLocalProfile(email, provider, options);
    setAuthProvider(provider);
    setLocalToken(options?.token || null);
    setLocalEmail(email);
    setProfileTick((t) => t + 1);
  }, []);

  const loginWithAuth0 = useCallback(async (options?: Auth0LoginOptions) => {
    const urlWs = readUrlWorkspaceParam();
    const baseReturnTo =
      (isSafeWorkspaceRedirect(options?.returnTo) ? options?.returnTo : null) ||
      peekPostLoginRedirect() ||
      '/overview';
    const targetReturnTo = (() => {
      if (!urlWs) return baseReturnTo;
      const [bp, rq = ''] = baseReturnTo.split('?');
      const params = new URLSearchParams(rq);
      if (!params.has('workspace')) {
        params.set('workspace', urlWs);
      }
      const qs = params.toString();
      return qs ? `${bp}?${qs}` : bp;
    })();
    await loginWithRedirectRef.current({
      appState: {
        returnTo: targetReturnTo,
      },
      authorizationParams: {
        ...(options?.connection ? { connection: options.connection } : {}),
        ...(options?.screen_hint ? { screen_hint: options.screen_hint } : {}),
        ...(options?.login_hint ? { login_hint: options.login_hint } : {}),
      },
    });
  }, [readUrlWorkspaceParam]);

  const simulateAuth0Sso = useCallback(
    (email: string, organization = 'Enterprise SSO') => {
      persistLocalProfile(email, 'auth0-demo-sso', {
        profile: {
          firstName: email.split('@')[0],
          lastName: 'SSO',
          accountType: 'organization',
          organization,
        },
      });
      setAuthProvider('auth0-demo-sso');
      setLocalEmail(email);
    },
    []
  );

  const logout = useCallback(() => {
    const wasAuth0 = auth0AuthedRef.current;
    resetOrgs();
    clearSwrCache();
    try {
      sessionStorage.removeItem(POST_LOGIN_REDIRECT_KEY);
    } catch {
      // Ignore sessionStorage access errors
    }
    localStorage.removeItem('currentUser');
    localStorage.removeItem('authProvider');
    localStorage.removeItem(SESSION_TOKEN_KEY);
    setAuthProvider('local');
    setLocalToken(null);
    setLocalEmail(null);
    if (wasAuth0) {
      auth0LogoutRef.current({ logoutParams: { returnTo: window.location.origin } });
    }
  }, [resetOrgs]);

  const getAccessToken = useCallback(async () => {
    if (auth0AuthedRef.current) {
      try {
        const { audience } = getRuntimeAuth0Config();
        const token = audience
          ? await getTokenRef.current({ authorizationParams: { audience } })
          : await getTokenRef.current();
        return token ?? null;
      } catch {
        return null;
      }
    }
    return localTokenRef.current;
  }, []);

  const value: TesserakAuthContextValue = useMemo(
    () => ({
      sessionKey,
      isAuthenticated: isAuthed,
      isLoading,
      userEmail: effectiveEmail,
      sessionUser,
      isAuth0Configured: true,
      authMode: 'auth0',
      authError,
      orgs,
      activeOrg,
      activeOrgId,
      defaultOrgId,
      orgsLoading,
      orgsError,
      effectivePermissions,
      canPlatform,
      refreshAccess,
      switchOrg,
      refreshOrgs,
      createOrg,
      setDefaultOrg,
      registerRouterBridge,
      loginWithLocal,
      loginWithAuth0,
      simulateAuth0Sso,
      logout,
      getAccessToken,
    }),
    [
      sessionKey,
      isAuthed,
      isLoading,
      effectiveEmail,
      sessionUser,
      authError,
      orgs,
      activeOrg,
      activeOrgId,
      defaultOrgId,
      orgsLoading,
      orgsError,
      effectivePermissions,
      canPlatform,
      refreshAccess,
      switchOrg,
      refreshOrgs,
      createOrg,
      setDefaultOrg,
      registerRouterBridge,
      loginWithLocal,
      loginWithAuth0,
      simulateAuth0Sso,
      logout,
      getAccessToken,
    ]
  );

  return (
    <TesserakAuthContext.Provider value={value}>
      {children}
    </TesserakAuthContext.Provider>
  );
};

const FallbackAuthBridge: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [localEmail, setLocalEmail] = useState<string | null>(() =>
    localStorage.getItem('currentUser')
  );
  const [localToken, setLocalToken] = useState<string | null>(() =>
    localStorage.getItem(SESSION_TOKEN_KEY)
  );
  const [authProvider, setAuthProvider] = useState<AuthSessionUser['authProvider']>(() => {
    const p = localStorage.getItem('authProvider');
    return p === 'auth0' || p === 'auth0-demo-sso' || p === 'email' ? p : 'local';
  });
  const [profileTick, setProfileTick] = useState(0);

  useEffect(() => {
    const handleProfileUpdate = () => setProfileTick((t) => t + 1);
    window.addEventListener('tesserak-profile-updated', handleProfileUpdate);
    return () => window.removeEventListener('tesserak-profile-updated', handleProfileUpdate);
  }, []);

  const localEmailRef = useRef(localEmail);
  localEmailRef.current = localEmail;
  const localTokenRef = useRef(localToken);
  localTokenRef.current = localToken;

  const isAuthed = Boolean(localEmail);
  const {
    orgs,
    activeOrg,
    activeOrgId,
    activeOrgIdRef,
    defaultOrgId,
    orgsLoading,
    orgsError,
    switchOrg,
    refreshOrgs,
    createOrg,
    setDefaultOrg,
    resetOrgs,
    registerRouterBridge,
  } = useWorkspaceOrgs(isAuthed, localEmail);

  const { effectivePermissions, canPlatform, refreshAccess } = useEffectiveAccess(
    isAuthed,
    localEmail,
    activeOrgId,
    activeOrg
  );

  const hasBackendAuth = Boolean(localToken || localEmail);

  useLayoutEffect(() => {
    if (!hasBackendAuth) return;
    return installBackendAuthInterceptor(
      async () => localTokenRef.current,
      () => localEmailRef.current,
      () => activeOrgIdRef.current
    );
  }, [hasBackendAuth, activeOrgIdRef]);

  const sessionUser = useMemo(() => {
    const base = readStoredUserProfile(localEmail, profileTick);
    return base ? { ...base, authProvider } : null;
  }, [localEmail, authProvider, profileTick]);

  const baseSessionKey = localEmail ? `local:${localEmail}` : 'local:anon';
  const sessionKey = `${baseSessionKey}::${activeOrgId || 'default'}`;

  const loginWithLocal = useCallback((email: string, options?: LocalLoginOptions) => {
    const provider: AuthSessionUser['authProvider'] = options?.token ? 'email' : 'local';
    persistLocalProfile(email, provider, options);
    setAuthProvider(provider);
    setLocalToken(options?.token || null);
    setLocalEmail(email);
    setProfileTick((t) => t + 1);
  }, []);

  const loginWithAuth0 = useCallback(async () => {
    throw new Error('AUTH0_NOT_CONFIGURED');
  }, []);

  const simulateAuth0Sso = useCallback(
    (email: string, organization = 'Auth0 Enterprise SSO (Dev Mode)') => {
      persistLocalProfile(email, 'auth0-demo-sso', {
        profile: {
          firstName: email.split('@')[0],
          lastName: 'SSO',
          accountType: 'organization',
          organization,
        },
      });
      setAuthProvider('auth0-demo-sso');
      setLocalEmail(email);
    },
    []
  );

  const logout = useCallback(() => {
    resetOrgs();
    clearSwrCache();
    try {
      sessionStorage.removeItem(POST_LOGIN_REDIRECT_KEY);
    } catch {
      // Ignore sessionStorage access errors
    }
    localStorage.removeItem('currentUser');
    localStorage.removeItem('authProvider');
    localStorage.removeItem(SESSION_TOKEN_KEY);
    setAuthProvider('local');
    setLocalToken(null);
    setLocalEmail(null);
  }, [resetOrgs]);

  const getAccessToken = useCallback(async () => localTokenRef.current, []);

  const value: TesserakAuthContextValue = useMemo(
    () => ({
      sessionKey,
      isAuthenticated: isAuthed,
      isLoading: false,
      userEmail: localEmail,
      sessionUser,
      isAuth0Configured: false,
      authMode: 'local-fallback',
      authError: null,
      orgs,
      activeOrg,
      activeOrgId,
      defaultOrgId,
      orgsLoading,
      orgsError,
      effectivePermissions,
      canPlatform,
      refreshAccess,
      switchOrg,
      refreshOrgs,
      createOrg,
      setDefaultOrg,
      registerRouterBridge,
      loginWithLocal,
      loginWithAuth0,
      simulateAuth0Sso,
      logout,
      getAccessToken,
    }),
    [
      sessionKey,
      isAuthed,
      localEmail,
      sessionUser,
      orgs,
      activeOrg,
      activeOrgId,
      defaultOrgId,
      orgsLoading,
      orgsError,
      effectivePermissions,
      canPlatform,
      refreshAccess,
      switchOrg,
      refreshOrgs,
      createOrg,
      setDefaultOrg,
      registerRouterBridge,
      loginWithLocal,
      loginWithAuth0,
      simulateAuth0Sso,
      logout,
      getAccessToken,
    ]
  );

  return (
    <TesserakAuthContext.Provider value={value}>
      {children}
    </TesserakAuthContext.Provider>
  );
};

export const TesserakAuthProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const navigate = useNavigate();
  const { domain, clientId, audience, isConfigured } = getRuntimeAuth0Config();

  if (isConfigured) {
    return (
      <Auth0Provider
        domain={domain}
        clientId={clientId}
        authorizationParams={{
          redirect_uri: window.location.origin,
          scope: 'openid profile email offline_access',
          ...(audience ? { audience } : {}),
        }}
        onRedirectCallback={(appState) => {
          const fromAppState =
            typeof appState?.returnTo === 'string' && isSafeWorkspaceRedirect(appState.returnTo)
              ? appState.returnTo
              : null;
          const target = fromAppState || consumePostLoginRedirect();
          try {
            sessionStorage.removeItem(POST_LOGIN_REDIRECT_KEY);
          } catch {
            // Ignore sessionStorage access errors
          }
          navigate(target, { replace: true });
        }}
        useRefreshTokens={true}
        useRefreshTokensFallback={true}
        cacheLocation="localstorage"
      >
        <Auth0SdkBridge>{children}</Auth0SdkBridge>
      </Auth0Provider>
    );
  }

  return <FallbackAuthBridge>{children}</FallbackAuthBridge>;
};

export const useTesserakAuth = (): TesserakAuthContextValue => {
  const ctx = useContext(TesserakAuthContext);
  if (!ctx) {
    throw new Error('useTesserakAuth must be used inside TesserakAuthProvider');
  }
  return ctx;
};
