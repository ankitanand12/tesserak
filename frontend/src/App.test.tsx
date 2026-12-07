import React from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import App from './App';
import {
  clearSwrCache,
  getActiveSwrOrgId,
  getActiveSwrOrgOwner,
  invalidateSwrCache,
  makeSwrKey,
  readSwrCache,
  setActiveSwrOrgId,
  setActiveSwrOrgOwner,
  writeSwrCache,
} from './utils/swrCache';

jest.setTimeout(60000);

const mockUseAuth0 = jest.fn();
let mockCurrentPathname = '/';
let mockCurrentSearch = '';
let mockCurrentParams: Record<string, string> = {};
const mockRouteListeners = new Set<() => void>();
const mockNavigate = jest.fn();

jest.mock('@auth0/auth0-react', () => ({
  Auth0Provider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  useAuth0: () => mockUseAuth0(),
}));

jest.mock(
  'react-router-dom',
  () => ({
    BrowserRouter: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
    Routes: ({ children }: { children: any }) => {
      const mockReact = require('react');
      const [, forceUpdate] = mockReact.useState(0);
      mockReact.useLayoutEffect(() => {
        const listener = () => forceUpdate((n: number) => n + 1);
        mockRouteListeners.add(listener);
        return () => {
          mockRouteListeners.delete(listener);
        };
      }, []);
      const childArray = mockReact.Children.toArray(children) as any[];
      const exactMatch = childArray.find((c) => c?.props?.path === mockCurrentPathname);
      let paramMatch: any = null;
      let matchedParams: Record<string, string> = {};
      if (!exactMatch) {
        for (const c of childArray) {
          const pattern = c?.props?.path;
          if (!pattern || pattern === '*' || !String(pattern).includes(':')) continue;
          const patParts = String(pattern).split('/').filter(Boolean);
          const curParts = String(mockCurrentPathname).split('/').filter(Boolean);
          if (patParts.length !== curParts.length) continue;
          const extracted: Record<string, string> = {};
          let ok = true;
          for (let i = 0; i < patParts.length; i += 1) {
            if (patParts[i].startsWith(':')) {
              extracted[patParts[i].slice(1)] = decodeURIComponent(curParts[i]);
            } else if (patParts[i] !== curParts[i]) {
              ok = false;
              break;
            }
          }
          if (ok) {
            paramMatch = c;
            matchedParams = extracted;
            break;
          }
        }
      }
      mockCurrentParams = matchedParams;
      const wildcardMatch = childArray.find((c) => c?.props?.path === '*');
      const match = exactMatch || paramMatch || wildcardMatch;
      return mockReact.createElement(mockReact.Fragment, null, match ? match.props.element : null);
    },
    Route: () => null,
    useParams: () => mockCurrentParams,
    useNavigate: () => (to: string, options?: any) => {
      mockNavigate(to, options);
      const [nextPath, nextQuery = ''] = String(to).split('?');
      mockCurrentPathname = nextPath || '/';
      mockCurrentSearch = nextQuery ? `?${nextQuery}` : '';
      mockRouteListeners.forEach((fn) => fn());
    },
    useLocation: () => {
      const mockReact = require('react');
      const [, forceUpdate] = mockReact.useState(0);
      mockReact.useLayoutEffect(() => {
        const listener = () => forceUpdate((n: number) => n + 1);
        mockRouteListeners.add(listener);
        return () => {
          mockRouteListeners.delete(listener);
        };
      }, []);
      return { pathname: mockCurrentPathname, search: mockCurrentSearch };
    },
  }),
  { virtual: true }
);

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  clearSwrCache();
  setActiveSwrOrgId('default');
  setActiveSwrOrgOwner(null);
  mockCurrentPathname = '/';
  mockCurrentSearch = '';
  mockCurrentParams = {};
  mockNavigate.mockClear();
  mockUseAuth0.mockReturnValue({
    isLoading: false,
    isAuthenticated: false,
    user: undefined,
    error: undefined,
    loginWithRedirect: jest.fn(),
    logout: jest.fn(),
    getAccessTokenSilently: jest.fn(),
  });
});

afterEach(() => {
  jest.restoreAllMocks();
});

test('renders Tesserak branding, Auth0 SSO, and dedicated /login and /register URLs', async () => {
  render(<App />);
  await waitFor(() => {
    expect(mockCurrentPathname).toBe('/login');
  });

  const brandElement = screen.getByRole('heading', { name: /Tesserak/i });
  expect(brandElement).toBeInTheDocument();
  expect(screen.getByText(/EKS Cluster Manager/i)).toBeInTheDocument();

  // Both Auth0 SSO and Email Sign In are visible
  expect(screen.getByRole('button', { name: /Continue with Auth0 SSO/i })).toBeInTheDocument();
  expect(screen.getByRole('button', { name: /Google SSO/i })).toBeInTheDocument();
  expect(screen.getByRole('button', { name: /GitHub SSO/i })).toBeInTheDocument();
  expect(screen.getByRole('button', { name: /Enterprise SAML/i })).toBeInTheDocument();
  expect(screen.getByRole('button', { name: /Sign In with Email/i })).toBeInTheDocument();

  // Create Account updates URL to /register and supports Individual and Organization
  fireEvent.click(screen.getByRole('tab', { name: /Create Account/i }));
  expect(mockCurrentPathname).toBe('/register');
  expect(screen.getByRole('button', { name: /^Individual account$/i })).toBeInTheDocument();
  expect(screen.getByRole('button', { name: /^Organization account$/i })).toBeInTheDocument();
  expect(screen.getByRole('button', { name: /Create Individual Account/i })).toBeInTheDocument();

  fireEvent.click(screen.getByRole('button', { name: /^Organization account$/i }));
  expect(screen.getByLabelText(/Organization Name/i)).toBeInTheDocument();
  expect(screen.getByRole('button', { name: /Create Organization Account/i })).toBeInTheDocument();
});

test('preserves Auth0 Google SSO picture when PostgreSQL profile returns empty avatarUrl', async () => {
  const origEnv = { ...process.env };
  process.env.REACT_APP_AUTH0_DOMAIN = 'tesserak.us.auth0.com';
  process.env.REACT_APP_AUTH0_CLIENT_ID = 'client-123';

  mockUseAuth0.mockReturnValue({
    isLoading: false,
    isAuthenticated: true,
    user: {
      email: 'ankit@tesserak.dev',
      given_name: 'Ankit',
      family_name: 'Anand',
      picture: 'https://lh3.googleusercontent.com/a/avatar-photo',
    },
    error: undefined,
    loginWithRedirect: jest.fn(),
    logout: jest.fn(),
    getAccessTokenSilently: jest.fn(async () => 'jwt-token'),
  });

  const putCalls: any[] = [];
  global.fetch = jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : input.toString();
    if (url.endsWith('/api/profile') && init?.method === 'PUT') {
      putCalls.push(JSON.parse(String(init.body || '{}')));
      return { ok: true, json: async () => ({ ok: true }) } as Response;
    }
    if (url.endsWith('/api/profile')) {
      return {
        ok: true,
        json: async () => ({
          email: 'ankit@tesserak.dev',
          firstName: 'Ankit',
          lastName: 'Anand',
          avatarUrl: '',
        }),
      } as Response;
    }
    return { ok: true, json: async () => ({}) } as Response;
  }) as any;

  render(<App />);

  await waitFor(() => {
    const imgs = document.querySelectorAll('img');
    const avatar = Array.from(imgs).find(
      (img) => img.getAttribute('src') === 'https://lh3.googleusercontent.com/a/avatar-photo'
    );
    expect(avatar).toBeTruthy();
    expect(avatar?.getAttribute('referrerpolicy')).toBe('no-referrer');
  });

  await waitFor(() => {
    expect(putCalls.some((p) => p.avatarUrl === 'https://lh3.googleusercontent.com/a/avatar-photo')).toBe(true);
  });

  process.env = origEnv;
});

test('triggers Auth0 GitHub connection redirect and hydrates private-email GitHub SSO profile cleanly', async () => {
  const origEnv = { ...process.env };
  process.env.REACT_APP_AUTH0_DOMAIN = 'tesserak.us.auth0.com';
  process.env.REACT_APP_AUTH0_CLIENT_ID = 'client-123';

  try {
    const loginWithRedirect = jest.fn().mockResolvedValue(undefined);
    mockUseAuth0.mockReturnValue({
      isLoading: false,
      isAuthenticated: false,
      user: undefined,
      error: undefined,
      loginWithRedirect,
      logout: jest.fn(),
      getAccessTokenSilently: jest.fn(),
    });

    const { unmount } = render(<App />);
    fireEvent.click(screen.getByRole('button', { name: /GitHub SSO/i }));

    await waitFor(() => {
      expect(loginWithRedirect).toHaveBeenCalledWith({
        appState: {
          returnTo: '/overview',
        },
        authorizationParams: {
          connection: 'github',
        },
      });
    });

    unmount();

    const putCalls: any[] = [];
    global.fetch = jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.endsWith('/api/profile') && init?.method === 'PUT') {
        putCalls.push(JSON.parse(String(init.body || '{}')));
        return { ok: true, json: async () => ({ ok: true }) } as Response;
      }
      if (url.endsWith('/api/profile')) {
        return {
          ok: true,
          json: async () => ({
            email: 'octocat@users.noreply.github.com',
            firstName: '',
            lastName: '',
            avatarUrl: '',
          }),
        } as Response;
      }
      return { ok: true, json: async () => ({}) } as Response;
    }) as any;

    mockUseAuth0.mockReturnValue({
      isLoading: false,
      isAuthenticated: true,
      user: {
        sub: 'github|998877',
        nickname: 'octocat',
        picture: 'https://avatars.githubusercontent.com/u/998877?v=4',
      },
      error: undefined,
      loginWithRedirect: jest.fn(),
      logout: jest.fn(),
      getAccessTokenSilently: jest.fn(async () => 'jwt-token'),
    });

    render(<App />);

    await waitFor(() => {
      expect(mockCurrentPathname).toBe('/overview');
      expect(screen.getByText('octocat@users.noreply.github.com')).toBeInTheDocument();
      expect(
        putCalls.some(
          (p) =>
            p.firstName === 'octocat' &&
            p.organization === 'GitHub SSO' &&
            p.avatarUrl === 'https://avatars.githubusercontent.com/u/998877?v=4'
        )
      ).toBe(true);
    });
  } finally {
    process.env = origEnv;
  }
});

test('switching between Sign In and Create Account clears form inputs', () => {
  render(<App />);

  const signInEmail = screen.getByLabelText(/Email Address/i) as HTMLInputElement;
  const signInPassword = screen.getByLabelText(/^Password/i) as HTMLInputElement;
  fireEvent.change(signInEmail, { target: { value: 'leak@example.com' } });
  fireEvent.change(signInPassword, { target: { value: 'secret123' } });
  expect(signInEmail.value).toBe('leak@example.com');

  fireEvent.click(screen.getByRole('tab', { name: /Create Account/i }));
  expect((screen.getByLabelText(/Email Address/i) as HTMLInputElement).value).toBe('');
  expect((screen.getByLabelText(/^Password/i) as HTMLInputElement).value).toBe('');

  fireEvent.change(screen.getByLabelText(/First Name/i), { target: { value: 'Manoj' } });
  fireEvent.change(screen.getByLabelText(/Email Address/i), { target: { value: 'manoj@example.com' } });
  fireEvent.change(screen.getByLabelText(/^Password/i), { target: { value: 'pass1234' } });

  fireEvent.click(screen.getByRole('tab', { name: /^Sign In$/i }));
  expect((screen.getByLabelText(/Email Address/i) as HTMLInputElement).value).toBe('');
  expect((screen.getByLabelText(/^Password/i) as HTMLInputElement).value).toBe('');
});

test('completes Individual signup via OTP verification and transitions into workspace with Auth0 connected', async () => {
  const origEnv = { ...process.env };
  process.env.REACT_APP_AUTH0_DOMAIN = 'tesserak.us.auth0.com';
  process.env.REACT_APP_AUTH0_CLIENT_ID = 'client-123';

  try {
    global.fetch = jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.endsWith('/api/auth/email/register')) {
        return {
          ok: true,
          json: async () => ({
            verificationRequired: true,
            email: 'manoj@example.com',
            accountType: 'individual',
            organization: 'Individual Workspace',
            deliveryMode: 'dev-preview',
            devOtp: '654321',
            message: 'Verification code generated for manoj@example.com.',
          }),
        } as Response;
      }
      if (url.endsWith('/api/auth/email/verify-otp')) {
        const body = JSON.parse(String(init?.body || '{}'));
        if (body.otp !== '654321') {
          return { ok: false, json: async () => ({ detail: 'Invalid OTP' }) } as Response;
        }
        return {
          ok: true,
          json: async () => ({
            verified: true,
            token: 'tesserak.ind-payload.sig',
            user: {
              email: 'manoj@example.com',
              firstName: 'Manoj',
              lastName: 'Kumar',
              accountType: 'individual',
              organization: 'Individual Workspace',
              authProvider: 'email',
            },
            message: 'Individual account verified and created for manoj@example.com.',
          }),
        } as Response;
      }
      return { ok: true, json: async () => ({}) } as Response;
    }) as any;

    render(<App />);
    fireEvent.click(screen.getByRole('tab', { name: /Create Account/i }));
    fireEvent.change(screen.getByLabelText(/First Name/i), { target: { value: 'Manoj' } });
    fireEvent.change(screen.getByLabelText(/Last Name/i), { target: { value: 'Kumar' } });
    fireEvent.change(screen.getByLabelText(/Email Address/i), { target: { value: 'manoj@example.com' } });
    fireEvent.change(screen.getByLabelText(/^Password/i), { target: { value: 'password123' } });
    fireEvent.click(screen.getByRole('button', { name: /Create Individual Account/i }));

    await waitFor(() => {
      expect(screen.getByText(/Verify Email Address/i)).toBeInTheDocument();
      expect(screen.getByText('654321')).toBeInTheDocument();
    });

    fireEvent.change(screen.getByLabelText(/Verification Code/i), { target: { value: '654321' } });
    fireEvent.click(screen.getByRole('button', { name: /Verify Email & Create Account/i }));

    await waitFor(() => {
      expect(mockCurrentPathname).toBe('/overview');
      expect(screen.getAllByText('Individual Email Account').length).toBeGreaterThan(0);
      expect(screen.getByText('manoj@example.com')).toBeInTheDocument();
      expect(
        screen.getByText(/Individual account verified and created for manoj@example\.com\./i)
      ).toBeInTheDocument();
    });
  } finally {
    process.env = origEnv;
  }
});

test('completes Organization signup OTP verification and Email Sign In with Auth0 connected', async () => {
  const origEnv = { ...process.env };
  process.env.REACT_APP_AUTH0_DOMAIN = 'tesserak.us.auth0.com';
  process.env.REACT_APP_AUTH0_CLIENT_ID = 'client-123';

  try {
    global.fetch = jest.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.endsWith('/api/auth/email/register')) {
        return {
          ok: true,
          json: async () => ({
            verificationRequired: true,
            email: 'lead@acme.io',
            accountType: 'organization',
            organization: 'Acme Cloud',
            deliveryMode: 'dev-preview',
            devOtp: '112233',
            message: 'Verification code generated for lead@acme.io.',
          }),
        } as Response;
      }
      if (url.endsWith('/api/auth/email/verify-otp')) {
        return {
          ok: true,
          json: async () => ({
            verified: true,
            token: 'tesserak.org-payload.sig',
            user: {
              email: 'lead@acme.io',
              firstName: 'Priya',
              lastName: 'Nair',
              accountType: 'organization',
              organization: 'Acme Cloud',
              authProvider: 'email',
            },
            message: 'Organization account verified and created for Acme Cloud.',
          }),
        } as Response;
      }
      if (url.endsWith('/api/auth/email/login')) {
        return {
          ok: true,
          json: async () => ({
            token: 'tesserak.org-login.sig',
            user: {
              email: 'lead@acme.io',
              firstName: 'Priya',
              lastName: 'Nair',
              accountType: 'organization',
              organization: 'Acme Cloud',
              authProvider: 'email',
            },
          }),
        } as Response;
      }
      return { ok: true, json: async () => ({}) } as Response;
    }) as any;

    const { unmount } = render(<App />);
    fireEvent.click(screen.getByRole('tab', { name: /Create Account/i }));
    fireEvent.click(screen.getByRole('button', { name: /^Organization account$/i }));
    fireEvent.change(screen.getByLabelText(/First Name/i), { target: { value: 'Priya' } });
    fireEvent.change(screen.getByLabelText(/Last Name/i), { target: { value: 'Nair' } });
    fireEvent.change(screen.getByLabelText(/Organization Name/i), { target: { value: 'Acme Cloud' } });
    fireEvent.change(screen.getByLabelText(/Work Email/i), { target: { value: 'lead@acme.io' } });
    fireEvent.change(screen.getByLabelText(/^Password/i), { target: { value: 'orgpass123' } });
    fireEvent.click(screen.getByRole('button', { name: /Create Organization Account/i }));

    await waitFor(() => {
      expect(screen.getByText(/Organization · Acme Cloud/i)).toBeInTheDocument();
      expect(screen.getByText('112233')).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: /Use Code/i }));
    fireEvent.click(screen.getByRole('button', { name: /Verify Email & Create Account/i }));

    await waitFor(() => {
      expect(mockCurrentPathname).toBe('/overview');
      expect(screen.getAllByText('Org Account · Acme Cloud').length).toBeGreaterThan(0);
      expect(
        screen.getByText(/Organization account verified and created for Acme Cloud\./i)
      ).toBeInTheDocument();
    });

    unmount();
    localStorage.clear();
    sessionStorage.clear();
    mockCurrentPathname = '/clusters';

    // Visiting a protected route while signed out redirects to /login and restores /clusters after Sign In
    render(<App />);
    await waitFor(() => {
      expect(mockCurrentPathname).toBe('/login');
    });
    fireEvent.change(screen.getByLabelText(/Email Address/i), { target: { value: 'lead@acme.io' } });
    fireEvent.change(screen.getByLabelText(/^Password/i), { target: { value: 'orgpass123' } });
    fireEvent.click(screen.getByRole('button', { name: /Sign In with Email/i }));

    await waitFor(() => {
      expect(mockCurrentPathname).toBe('/clusters');
      expect(screen.getAllByText('Org Account · Acme Cloud').length).toBeGreaterThan(0);
      expect(screen.getByText(/Signed in as lead@acme\.io · Acme Cloud\./i)).toBeInTheDocument();
    });
  } finally {
    process.env = origEnv;
  }
});

test('uses relative proxy URL on VS Code DevTunnel origin and honors REACT_APP_API_URL during registration', async () => {
  const origEnv = { ...process.env };
  const origLocation = window.location;
  const calledUrls: string[] = [];

  try {
    delete process.env.REACT_APP_API_URL;
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: {
        ...origLocation,
        hostname: 'vjlqwwj3-3000.inc1.devtunnels.ms',
        origin: 'https://vjlqwwj3-3000.inc1.devtunnels.ms',
      },
    });

    global.fetch = jest.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString();
      calledUrls.push(url);
      return {
        ok: true,
        json: async () => ({
          verificationRequired: true,
          email: 'tunnel@example.com',
          accountType: 'individual',
          organization: 'Individual Workspace',
          deliveryMode: 'dev-preview',
          devOtp: '123456',
        }),
      } as Response;
    }) as any;

    const { unmount } = render(<App />);
    fireEvent.click(screen.getByRole('tab', { name: /Create Account/i }));
    fireEvent.change(screen.getByLabelText(/First Name/i), { target: { value: 'Tunnel' } });
    fireEvent.change(screen.getByLabelText(/Last Name/i), { target: { value: 'User' } });
    fireEvent.change(screen.getByLabelText(/Email Address/i), { target: { value: 'tunnel@example.com' } });
    fireEvent.change(screen.getByLabelText(/^Password/i), { target: { value: 'pass1234' } });
    fireEvent.click(screen.getByRole('button', { name: /Create Individual Account/i }));

    await waitFor(() => {
      expect(calledUrls).toContain('/api/auth/email/register');
      expect(calledUrls.some((u) => u.includes('localhost:8000'))).toBe(false);
    });

    unmount();
    calledUrls.length = 0;

    // Now test explicit REACT_APP_API_URL while mounting directly at /register
    expect(mockCurrentPathname).toBe('/register');
    process.env.REACT_APP_API_URL = 'https://vjlqwwj3-8000.inc1.devtunnels.ms';
    render(<App />);
    fireEvent.change(screen.getByLabelText(/First Name/i), { target: { value: 'Tunnel' } });
    fireEvent.change(screen.getByLabelText(/Last Name/i), { target: { value: 'User' } });
    fireEvent.change(screen.getByLabelText(/Email Address/i), { target: { value: 'tunnel2@example.com' } });
    fireEvent.change(screen.getByLabelText(/^Password/i), { target: { value: 'pass1234' } });
    fireEvent.click(screen.getByRole('button', { name: /Create Individual Account/i }));

    await waitFor(() => {
      expect(calledUrls).toContain('https://vjlqwwj3-8000.inc1.devtunnels.ms/api/auth/email/register');
    });
  } finally {
    process.env = origEnv;
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: origLocation,
    });
  }
});

test('isolates SWR cache entries by userEmail and orgId', () => {
  expect(getActiveSwrOrgId()).toBe('default');
  expect(makeSwrKey('Alice@Example.com', 'clusters')).toBe('alice@example.com::default::clusters');

  setActiveSwrOrgId('org-alpha');
  expect(getActiveSwrOrgId()).toBe('org-alpha');
  expect(localStorage.getItem('tesserak_active_org_id')).toBe('org-alpha');
  expect(makeSwrKey('Alice@Example.com', 'clusters')).toBe('alice@example.com::org-alpha::clusters');

  writeSwrCache('alice@example.com', 'clusters', [{ name: 'alpha-eks' }]);
  expect(readSwrCache<any[]>('alice@example.com', 'clusters')).toEqual([{ name: 'alpha-eks' }]);

  setActiveSwrOrgId('org-beta');
  expect(readSwrCache<any[]>('alice@example.com', 'clusters')).toBeUndefined();
  writeSwrCache('alice@example.com', 'clusters', [{ name: 'beta-eks' }]);
  expect(readSwrCache<any[]>('alice@example.com', 'clusters')).toEqual([{ name: 'beta-eks' }]);
  expect(readSwrCache<any[]>('alice@example.com', 'clusters', 60000, 'org-alpha')).toEqual([
    { name: 'alpha-eks' },
  ]);

  invalidateSwrCache('alice@example.com', 'clusters', 'org-alpha');
  expect(readSwrCache<any[]>('alice@example.com', 'clusters', 60000, 'org-alpha')).toBeUndefined();
  expect(readSwrCache<any[]>('alice@example.com', 'clusters', 60000, 'org-beta')).toEqual([
    { name: 'beta-eks' },
  ]);

  setActiveSwrOrgId('default');
  expect(localStorage.getItem('tesserak_active_org_id')).toBeNull();
});

test('renders Workspace Switcher, injects X-Org-Id in local-fallback mode, supports + Create Organization, and resets on logout', async () => {
  const origEnv = { ...process.env };
  delete process.env.REACT_APP_AUTH0_DOMAIN;
  delete process.env.REACT_APP_AUTH0_CLIENT_ID;
  localStorage.setItem('currentUser', 'dev@tesserak.dev');
  localStorage.setItem('tesserak_active_org_id', 'stale-org-999');
  mockCurrentPathname = '/overview';

  const recordedHeaders: Array<{ url: string; userEmail: string | null; orgId: string | null }> = [];
  let createdOrgCount = 0;

  try {
    global.fetch = jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      const headers = new Headers(init?.headers || (input instanceof Request ? input.headers : undefined));
      recordedHeaders.push({
        url,
        userEmail: headers.get('x-user-email'),
        orgId: headers.get('X-Org-Id'),
      });

      if (url.endsWith('/api/orgs') && (!init?.method || init.method === 'GET')) {
        return {
          ok: true,
          json: async () => ({
            activeOrgId: 'org-personal-1',
            orgs: [
              {
                id: 'org-personal-1',
                slug: 'dev-personal',
                name: 'Personal Workspace',
                accountType: 'personal',
                baseRole: 'owner',
                isPersonal: true,
              },
              {
                id: 'org-team-2',
                slug: 'acme-cloud',
                name: 'Acme Cloud',
                accountType: 'organization',
                baseRole: 'admin',
                isPersonal: false,
              },
            ],
          }),
        } as Response;
      }

      if (url.endsWith('/api/orgs') && init?.method === 'POST') {
        createdOrgCount += 1;
        const payload = JSON.parse(String(init.body || '{}'));
        return {
          ok: true,
          status: 201,
          json: async () => ({
            id: `org-created-${createdOrgCount}`,
            slug: payload.slug || 'platform-ops',
            name: payload.name,
            accountType: 'organization',
            baseRole: 'owner',
            isPersonal: false,
          }),
        } as Response;
      }

      return { ok: true, json: async () => ({}) } as Response;
    }) as any;

    render(<App />);

    // Stale tesserak_active_org_id reconciles to org-personal-1 and renders switcher
    await waitFor(() => {
      expect(screen.getByTestId('workspace-switcher')).toHaveTextContent('Personal Workspace');
      expect(localStorage.getItem('tesserak_active_org_id')).toBe('org-personal-1');
    });

    // Subsequent backend API requests in local-fallback mode carry x-user-email + X-Org-Id
    await waitFor(() => {
      expect(
        recordedHeaders.some(
          (h) =>
            h.url.includes('/api/overview') &&
            h.userEmail === 'dev@tesserak.dev' &&
            h.orgId === 'org-personal-1'
        )
      ).toBe(true);
    });

    // Switch workspace to Acme Cloud
    fireEvent.click(screen.getByTestId('workspace-switcher'));
    fireEvent.click(screen.getByText('Acme Cloud'));

    await waitFor(() => {
      expect(screen.getByTestId('workspace-switcher')).toHaveTextContent('Acme Cloud');
      expect(localStorage.getItem('tesserak_active_org_id')).toBe('org-team-2');
      expect(
        recordedHeaders.some(
          (h) => h.url.includes('/api/overview') && h.orgId === 'org-team-2'
        )
      ).toBe(true);
    });

    // Create a new organization via + Create Organization dialog
    fireEvent.click(screen.getByTestId('workspace-switcher'));
    fireEvent.click(screen.getByText(/\+ Create Organization/i));

    fireEvent.change(screen.getByLabelText(/Organization Name/i), {
      target: { value: 'Platform Ops' },
    });
    fireEvent.change(screen.getByLabelText(/Workspace Slug/i), {
      target: { value: 'platform-ops' },
    });
    fireEvent.click(screen.getByRole('button', { name: /Create Workspace/i }));

    await waitFor(() => {
      expect(screen.getByTestId('workspace-switcher')).toHaveTextContent('Platform Ops');
      expect(localStorage.getItem('tesserak_active_org_id')).toBe('org-created-1');
    });

    // Sign out clears tesserak_active_org_id and resets SWR org to default
    fireEvent.click(screen.getByRole('button', { name: /Open user menu/i }));
    fireEvent.click(screen.getByText(/Sign Out/i));

    await waitFor(() => {
      expect(localStorage.getItem('tesserak_active_org_id')).toBeNull();
      expect(getActiveSwrOrgId()).toBe('default');
    });
  } finally {
    process.env = origEnv;
  }
});

test('supports Workspace Backup export validation and import inside Settings', async () => {
  localStorage.setItem('currentUser', 'owner@tesserak.dev');
  localStorage.setItem('tesserakSessionToken', 'tesserak.owner-payload.sig');
  mockCurrentPathname = '/settings';

  const exportCalls: any[] = [];
  const importCalls: any[] = [];

  global.fetch = jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : input.toString();
    if (url.endsWith('/api/orgs') && (!init?.method || init.method === 'GET')) {
      const orgList: any[] = [
        {
          id: 'org-owner-1',
          slug: 'core-infra',
          name: 'Core Infra',
          accountType: 'organization',
          baseRole: 'owner',
          isPersonal: false,
        },
      ];
      if (importCalls.length > 0) {
        orgList.push({
          id: 'org-imported-9',
          slug: 'core-infra-imported',
          name: 'Core Infra Restored',
          accountType: 'organization',
          baseRole: 'owner',
          isPersonal: false,
        });
      }
      return {
        ok: true,
        json: async () => ({
          activeOrgId: 'org-owner-1',
          orgs: orgList,
        }),
      } as Response;
    }
    if (url.endsWith('/api/orgs/org-owner-1/export') && init?.method === 'POST') {
      exportCalls.push(JSON.parse(String(init.body || '{}')));
      return {
        ok: true,
        json: async () => ({
          schemaVersion: 'tesserak.org.bundle/v1',
          organization: { slug: 'core-infra', name: 'Core Infra', accountType: 'organization' },
          data: {},
        }),
      } as Response;
    }
    if (url.endsWith('/api/orgs/import') && init?.method === 'POST') {
      importCalls.push(JSON.parse(String(init.body || '{}')));
      return {
        ok: true,
        json: async () => ({
          organization: {
            id: 'org-imported-9',
            slug: 'core-infra-imported',
            name: 'Core Infra Restored',
            accountType: 'organization',
            baseRole: 'owner',
            isPersonal: false,
          },
        }),
      } as Response;
    }
    return { ok: true, json: async () => ({}) } as Response;
  }) as any;

  render(<App />);

  await waitFor(() => {
    expect(screen.getByTestId('workspace-switcher')).toHaveTextContent('Core Infra');
    expect(screen.getByRole('tab', { name: /Workspace & Backup/i })).toBeInTheDocument();
  });

  fireEvent.click(screen.getByRole('tab', { name: /Workspace & Backup/i }));

  await waitFor(() => {
    expect(screen.getByLabelText(/Include encrypted credentials & secrets/i)).toBeInTheDocument();
  });

  // Enable includeSecrets and verify passphrase >= 8 chars validation
  fireEvent.click(screen.getByLabelText(/Include encrypted credentials & secrets/i));
  fireEvent.change(screen.getByLabelText(/Export Passphrase/i), { target: { value: 'short' } });
  fireEvent.click(screen.getByRole('button', { name: /Export Workspace Bundle/i }));

  await waitFor(() => {
    expect(screen.getByText(/Passphrase must be at least 8 characters/i)).toBeInTheDocument();
    expect(exportCalls).toHaveLength(0);
  });

  fireEvent.change(screen.getByLabelText(/Export Passphrase/i), {
    target: { value: 'super-secret-pass' },
  });
  fireEvent.click(screen.getByRole('button', { name: /Export Workspace Bundle/i }));

  await waitFor(() => {
    expect(exportCalls).toEqual([
      { includeSecrets: true, passphrase: 'super-secret-pass' },
    ]);
    expect(screen.getByText(/Encrypted workspace bundle exported/i)).toBeInTheDocument();
  });

  // Import a workspace bundle
  fireEvent.change(screen.getByLabelText(/^Bundle JSON/i), {
    target: {
      value: JSON.stringify({
        schemaVersion: 'tesserak.org.bundle/v1',
        organization: { slug: 'core-infra', name: 'Core Infra', accountType: 'organization' },
        data: {},
      }),
    },
  });
  fireEvent.change(screen.getByLabelText(/Target Workspace Name/i), {
    target: { value: 'Core Infra Restored' },
  });
  fireEvent.click(screen.getByRole('button', { name: /Import Workspace/i }));

  await waitFor(() => {
    expect(importCalls).toHaveLength(1);
    expect(importCalls[0].targetName).toBe('Core Infra Restored');
    expect(screen.getByTestId('workspace-switcher')).toHaveTextContent('Core Infra Restored');
    expect(screen.getByText(/Imported workspace "Core Infra Restored" successfully/i)).toBeInTheDocument();
  });
});

test('Auth0 fetch interceptor omits authorizationParams when audience is empty and passes it when configured', async () => {
  const origEnv = { ...process.env };

  try {
    // 1. Audience empty -> getAccessTokenSilently() called with no arguments
    process.env.REACT_APP_AUTH0_DOMAIN = 'tesserak.us.auth0.com';
    process.env.REACT_APP_AUTH0_CLIENT_ID = 'client-123';
    delete process.env.REACT_APP_AUTH0_AUDIENCE;
    mockCurrentPathname = '/overview';

    const getAccessTokenNoAud = jest.fn(async () => 'opaque-userinfo-token');
    mockUseAuth0.mockReturnValue({
      isLoading: false,
      isAuthenticated: true,
      user: {
        email: 'audless@tesserak.dev',
        given_name: 'Aud',
        family_name: 'Less',
      },
      error: undefined,
      loginWithRedirect: jest.fn(),
      logout: jest.fn(),
      getAccessTokenSilently: getAccessTokenNoAud,
    });

    const recordedAuthHeaders: Array<string | null> = [];
    global.fetch = jest.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      recordedAuthHeaders.push(headers.get('Authorization'));
      return { ok: true, json: async () => ({}) } as Response;
    }) as any;

    const { unmount } = render(<App />);

    await waitFor(() => {
      expect(getAccessTokenNoAud).toHaveBeenCalled();
      expect(recordedAuthHeaders).toContain('Bearer opaque-userinfo-token');
    });
    expect(getAccessTokenNoAud).toHaveBeenCalledWith();
    unmount();

    // 2. Audience configured -> getAccessTokenSilently({ authorizationParams: { audience } })
    process.env.REACT_APP_AUTH0_AUDIENCE = 'https://api.tesserak.local';
    const getAccessTokenWithAud = jest.fn(async () => 'rs256-jwt-token');
    mockUseAuth0.mockReturnValue({
      isLoading: false,
      isAuthenticated: true,
      user: {
        email: 'audfull@tesserak.dev',
        given_name: 'Aud',
        family_name: 'Full',
      },
      error: undefined,
      loginWithRedirect: jest.fn(),
      logout: jest.fn(),
      getAccessTokenSilently: getAccessTokenWithAud,
    });

    recordedAuthHeaders.length = 0;
    render(<App />);

    await waitFor(() => {
      expect(getAccessTokenWithAud).toHaveBeenCalledWith({
        authorizationParams: { audience: 'https://api.tesserak.local' },
      });
      expect(recordedAuthHeaders).toContain('Bearer rs256-jwt-token');
    });
  } finally {
    process.env = origEnv;
  }
});

test('useWorkspaceOrgs flags malformed /api/orgs and preserves orgsError across createOrg until refreshOrgs succeeds', async () => {
  localStorage.setItem('currentUser', 'dev@tesserak.dev');
  localStorage.setItem('tesserakSessionToken', 'tesserak.dev.sig');
  mockCurrentPathname = '/settings';

  let orgsResponse: any = { unexpected: true };
  global.fetch = jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : input.toString();
    if (url.endsWith('/api/auth/status')) {
      return {
        ok: true,
        json: async () => ({ mode: 'email-session', auth0Configured: false, devHeaderAuthEnabled: false }),
      } as Response;
    }
    if (url.endsWith('/api/orgs') && (!init?.method || init.method === 'GET')) {
      return { ok: true, json: async () => orgsResponse } as Response;
    }
    if (url.endsWith('/api/orgs') && init?.method === 'POST') {
      const payload = JSON.parse(String(init.body || '{}'));
      return {
        ok: true,
        status: 201,
        json: async () => ({
          id: 'org-created-err',
          slug: payload.slug || 'created-ws',
          name: payload.name,
          accountType: 'organization',
          baseRole: 'owner',
          isPersonal: false,
        }),
      } as Response;
    }
    return { ok: true, json: async () => ({}) } as Response;
  }) as any;

  render(<App />);

  await waitFor(() => {
    expect(screen.getByRole('tab', { name: /Workspace & Backup/i })).toBeInTheDocument();
  });
  fireEvent.click(screen.getByRole('tab', { name: /Workspace & Backup/i }));

  await waitFor(() => {
    expect(
      screen.getByText('Failed to load workspaces: invalid response from server')
    ).toBeInTheDocument();
  });

  // Create an organization while list-load error is present -> orgsError stays visible until Retry
  fireEvent.click(screen.getByTestId('workspace-switcher'));
  fireEvent.click(screen.getByText(/\+ Create Organization/i));
  fireEvent.change(screen.getByLabelText(/Organization Name/i), {
    target: { value: 'Recovered Team' },
  });
  fireEvent.click(screen.getByRole('button', { name: /Create Workspace/i }));

  await waitFor(() => {
    expect(screen.getByTestId('workspace-switcher')).toHaveTextContent('Recovered Team');
  });
  // Changing activeOrgId remounts Settings routes onto General; navigate back to Workspace & Backup
  fireEvent.click(screen.getByRole('tab', { name: /Workspace & Backup/i }));
  expect(
    await screen.findByText('Failed to load workspaces: invalid response from server')
  ).toBeInTheDocument();

  // Retry succeeds with valid /api/orgs payload and clears orgsError
  orgsResponse = {
    activeOrgId: 'org-created-err',
    orgs: [
      {
        id: 'org-created-err',
        slug: 'recovered-team',
        name: 'Recovered Team',
        accountType: 'organization',
        baseRole: 'owner',
        isPersonal: false,
      },
    ],
  };
  fireEvent.click(screen.getByRole('button', { name: /Retry/i }));

  await waitFor(() => {
    expect(
      screen.queryByText('Failed to load workspaces: invalid response from server')
    ).not.toBeInTheDocument();
  });
});

test('useWorkspaceOrgs drops stale in-flight /api/orgs responses after logout via refreshGenRef', async () => {
  localStorage.setItem('currentUser', 'stale@tesserak.dev');
  localStorage.setItem('tesserakSessionToken', 'tesserak.stale.sig');
  mockCurrentPathname = '/overview';

  let resolveSlowOrgs!: (res: Response) => void;
  global.fetch = jest.fn((input: RequestInfo | URL) => {
    const url = typeof input === 'string' ? input : input.toString();
    if (url.endsWith('/api/orgs')) {
      return new Promise<Response>((resolve) => {
        resolveSlowOrgs = resolve;
      });
    }
    return Promise.resolve({ ok: true, json: async () => ({}) } as Response);
  }) as any;

  render(<App />);
  await waitFor(() => {
    expect(resolveSlowOrgs).toBeDefined();
  });

  // Sign out while /api/orgs is still pending
  fireEvent.click(screen.getByRole('button', { name: /Open user menu/i }));
  fireEvent.click(screen.getByText(/Sign Out/i));

  await waitFor(() => {
    expect(localStorage.getItem('tesserak_active_org_id')).toBeNull();
  });

  // Resolve slow in-flight /api/orgs after logout and let promises settle -> must NOT re-populate active org
  await act(async () => {
    resolveSlowOrgs({
      ok: true,
      json: async () => ({
        activeOrgId: 'org-zombie',
        orgs: [
          {
            id: 'org-zombie',
            slug: 'zombie',
            name: 'Zombie Org',
            accountType: 'personal',
            baseRole: 'owner',
            isPersonal: true,
          },
        ],
      }),
    } as Response);
    await Promise.resolve();
    await Promise.resolve();
  });

  expect(localStorage.getItem('tesserak_active_org_id')).toBeNull();
  expect(getActiveSwrOrgId()).toBe('default');
});

test('Auth0 null -> email hydration preserves active workspace on refresh and resets only when a different user signs in', async () => {
  const origEnv = { ...process.env };
  process.env.REACT_APP_AUTH0_DOMAIN = 'tesserak.us.auth0.com';
  process.env.REACT_APP_AUTH0_CLIENT_ID = 'client-123';

  try {
    setActiveSwrOrgId('org-acme-2');
    setActiveSwrOrgOwner('alice@acme.io');
    mockCurrentPathname = '/overview';

    // Phase 1: Auth0 initially renders with isLoading: true (effectiveEmail: null)
    mockUseAuth0.mockReturnValue({
      isLoading: true,
      isAuthenticated: false,
      user: undefined,
      error: undefined,
      loginWithRedirect: jest.fn(),
      logout: jest.fn(),
      getAccessTokenSilently: jest.fn(),
    });

    global.fetch = jest.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.endsWith('/api/orgs')) {
        return {
          ok: true,
          json: async () => ({
            activeOrgId: 'org-personal-1',
            defaultOrgId: 'org-personal-1',
            orgs: [
              {
                id: 'org-personal-1',
                slug: 'alice-personal',
                name: 'Personal Workspace',
                accountType: 'personal',
                baseRole: 'owner',
                isPersonal: true,
                isDefault: true,
              },
              {
                id: 'org-acme-2',
                slug: 'acme-prod',
                name: 'Acme Prod',
                accountType: 'organization',
                baseRole: 'owner',
                isPersonal: false,
                isDefault: false,
              },
            ],
          }),
        } as Response;
      }
      if (url.endsWith('/api/profile')) {
        return {
          ok: true,
          json: async () => ({ email: 'alice@acme.io', firstName: 'Alice', lastName: 'Doe' }),
        } as Response;
      }
      return { ok: true, json: async () => ({}) } as Response;
    }) as any;

    const { rerender, unmount } = render(<App />);
    expect(localStorage.getItem('tesserak_active_org_id')).toBe('org-acme-2');

    // Phase 2: Same user hydrates (null -> alice@acme.io) -> must NOT wipe tesserak_active_org_id
    mockUseAuth0.mockReturnValue({
      isLoading: false,
      isAuthenticated: true,
      user: { email: 'alice@acme.io', given_name: 'Alice', family_name: 'Doe' },
      error: undefined,
      loginWithRedirect: jest.fn(),
      logout: jest.fn(),
      getAccessTokenSilently: jest.fn(async () => 'jwt-alice'),
    });
    rerender(<App />);

    await waitFor(() => {
      expect(screen.getByTestId('workspace-switcher')).toHaveTextContent('Acme Prod');
      expect(localStorage.getItem('tesserak_active_org_id')).toBe('org-acme-2');
      expect(getActiveSwrOrgOwner()).toBe('alice@acme.io');
      expect(mockCurrentSearch).toBe('?workspace=acme-prod');
    });
    unmount();

    // Phase 3: Different user (bob@other.io) signs in on same browser -> must reset alice's org ID
    mockCurrentPathname = '/overview';
    mockCurrentSearch = '';
    mockUseAuth0.mockReturnValue({
      isLoading: false,
      isAuthenticated: true,
      user: { email: 'bob@other.io', given_name: 'Bob', family_name: 'Lee' },
      error: undefined,
      loginWithRedirect: jest.fn(),
      logout: jest.fn(),
      getAccessTokenSilently: jest.fn(async () => 'jwt-bob'),
    });
    global.fetch = jest.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.endsWith('/api/orgs')) {
        return {
          ok: true,
          json: async () => ({
            activeOrgId: 'org-bob-1',
            defaultOrgId: 'org-bob-1',
            orgs: [
              {
                id: 'org-bob-1',
                slug: 'bob-personal',
                name: 'Bob Personal',
                accountType: 'personal',
                baseRole: 'owner',
                isPersonal: true,
                isDefault: true,
              },
            ],
          }),
        } as Response;
      }
      return { ok: true, json: async () => ({}) } as Response;
    }) as any;

    render(<App />);
    await waitFor(() => {
      expect(screen.getByTestId('workspace-switcher')).toHaveTextContent('Bob Personal');
      expect(localStorage.getItem('tesserak_active_org_id')).toBe('org-bob-1');
      expect(getActiveSwrOrgOwner()).toBe('bob@other.io');
    });
  } finally {
    process.env = origEnv;
  }
});

test('syncs ?workspace=<slug> on deep link, redirects, workspace switches, cluster paths, and sets default workspace from switcher', async () => {
  localStorage.setItem('currentUser', 'dev@tesserak.dev');
  localStorage.setItem('tesserakSessionToken', 'tesserak.dev.sig');
  // Deep link to /dashboard?workspace=acme-prod while localStorage points elsewhere
  localStorage.setItem('tesserak_active_org_id', 'org-personal-1');
  mockCurrentPathname = '/dashboard';
  mockCurrentSearch = '?workspace=acme-prod';

  const putDefaultCalls: string[] = [];
  let orgsState = [
    {
      id: 'org-personal-1',
      slug: 'dev-personal',
      name: 'Personal Workspace',
      accountType: 'personal',
      baseRole: 'owner',
      isPersonal: true,
      isDefault: true,
    },
    {
      id: 'org-acme-2',
      slug: 'acme-prod',
      name: 'Acme Prod',
      accountType: 'organization',
      baseRole: 'owner',
      isPersonal: false,
      isDefault: false,
    },
  ];

  global.fetch = jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : input.toString();
    const method = (init?.method || 'GET').toUpperCase();
    if (url.endsWith('/api/orgs') && method === 'GET') {
      const currentDefaultId = orgsState.find((o) => o.isDefault)?.id || 'org-personal-1';
      return {
        ok: true,
        json: async () => ({
          activeOrgId: currentDefaultId,
          defaultOrgId: currentDefaultId,
          orgs: orgsState,
        }),
      } as Response;
    }
    if (url.endsWith('/api/orgs/org-acme-2/default') && method === 'PUT') {
      putDefaultCalls.push('org-acme-2');
      orgsState = orgsState.map((o) => ({ ...o, isDefault: o.id === 'org-acme-2' }));
      return {
        ok: true,
        json: async () => ({
          defaultOrgId: 'org-acme-2',
          org: orgsState[1],
        }),
      } as Response;
    }
    return { ok: true, json: async () => ({}) } as Response;
  }) as any;

  const { unmount } = render(<App />);

  // /dashboard?workspace=acme-prod redirects to /overview?workspace=acme-prod and selects Acme Prod
  await waitFor(() => {
    expect(mockCurrentPathname).toBe('/overview');
    expect(mockCurrentSearch).toBe('?workspace=acme-prod');
    expect(screen.getByTestId('workspace-switcher')).toHaveTextContent('Acme Prod');
    expect(localStorage.getItem('tesserak_active_org_id')).toBe('org-acme-2');
  });

  // Clicking star button in Workspace Switcher sets Acme Prod as default without switching away
  fireEvent.click(screen.getByTestId('workspace-switcher'));
  const setDefBtn = await screen.findByRole('button', {
    name: /Set Acme Prod as default workspace/i,
  });
  fireEvent.click(setDefBtn);

  await waitFor(() => {
    expect(putDefaultCalls).toEqual(['org-acme-2']);
    expect(screen.getByText('Acme Prod is now your default workspace.')).toBeInTheDocument();
  });

  // Switching to Personal Workspace updates URL to ?workspace=dev-personal
  fireEvent.click(screen.getByText('Personal Workspace'));
  await waitFor(() => {
    expect(screen.getByTestId('workspace-switcher')).toHaveTextContent('Personal Workspace');
    expect(mockCurrentSearch).toBe('?workspace=dev-personal');
  });
  unmount();

  // Switching workspaces while on a cluster-specific path redirects safely to /clusters?workspace=<new-slug>
  localStorage.setItem('tesserak_active_org_id', 'org-personal-1');
  mockCurrentPathname = '/clusters/111122223333/us-east-1/prod-eks/browse';
  mockCurrentSearch = '?ns=default&workspace=dev-personal';

  const { unmount: unmount2 } = render(<App />);
  await waitFor(() => {
    expect(screen.getByTestId('workspace-switcher')).toHaveTextContent('Personal Workspace');
  });

  fireEvent.click(screen.getByTestId('workspace-switcher'));
  fireEvent.click(await screen.findByText('Acme Prod'));

  await waitFor(() => {
    expect(mockCurrentPathname).toBe('/clusters');
    expect(mockCurrentSearch).toBe('?workspace=acme-prod');
    expect(screen.getByTestId('workspace-switcher')).toHaveTextContent('Acme Prod');
  });
  unmount2();

  // Fresh tab opening '/' without ?workspace= or localStorage lands directly in server defaultOrgId (acme-prod)
  localStorage.removeItem('tesserak_active_org_id');
  localStorage.removeItem('tesserak_active_org_owner');
  mockCurrentPathname = '/';
  mockCurrentSearch = '';

  render(<App />);
  await waitFor(() => {
    expect(mockCurrentPathname).toBe('/overview');
    expect(mockCurrentSearch).toBe('?workspace=acme-prod');
    expect(screen.getByTestId('workspace-switcher')).toHaveTextContent('Acme Prod');
  });
});

