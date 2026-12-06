import React from 'react';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import App from '../App';
import { apiUrl } from '../config/api';
import { clearSwrCache } from '../utils/swrCache';

jest.setTimeout(30000);

jest.mock('@auth0/auth0-react', () => ({
  Auth0Provider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  useAuth0: () => ({
    isLoading: false,
    isAuthenticated: true,
    user: { email: 'ops@tesserak.dev', given_name: 'Ops', family_name: 'Lead' },
    error: undefined,
    loginWithRedirect: jest.fn(),
    logout: jest.fn(),
    getAccessTokenSilently: jest.fn().mockResolvedValue('mock-auth0-jwt'),
  }),
}));

const mockRouteListeners = new Set<() => void>();
let mockPathname = '/overview';
let mockSearch = '';
const mockNavigate = jest.fn();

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
      const exactMatch = childArray.find((c) => c?.props?.path === mockPathname);
      const wildcardMatch = childArray.find((c) => c?.props?.path === '*');
      const match = exactMatch || wildcardMatch;
      return mockReact.createElement(mockReact.Fragment, null, match ? match.props.element : null);
    },
    Route: () => null,
    useNavigate: () => (to: string) => {
      mockNavigate(to);
      const [nextPath, nextQuery = ''] = String(to).split('?');
      mockPathname = nextPath || '/';
      mockSearch = nextQuery ? `?${nextQuery}` : '';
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
      return { pathname: mockPathname, search: mockSearch };
    },
  }),
  { virtual: true }
);

const sampleOverview = {
  integrationsCount: 2,
  connectedIntegrations: 2,
  resourcesCount: 3,
  driftedResources: 1,
  awsConnected: true,
  enabledGuardrails: 5,
  totalGuardrails: 5,
  pendingApprovals: 1,
  pipelinesCount: 2,
  healthyPipelines: 1,
  activeRunningPipelines: 0,
  complianceScore: 100,
  alerts: [
    {
      id: 'alert-pip-1',
      severity: 'error',
      category: 'CI/CD Failure',
      title: 'Pipeline Failed: api-gateway',
      detail: 'Run #4 failed at stage Guardrail Manifest Scan.',
      timestamp: '2026-11-25T00:00:00Z',
      actionPath: '/pipelines?pipelineId=pip-1',
      actionLabel: 'Inspect Trace',
    },
    {
      id: 'alert-drift-1',
      severity: 'warning',
      category: 'Cloud Drift',
      title: 'Drift Detected: logs-bucket (S3 Bucket)',
      detail: 'PublicAccessBlock incomplete',
      timestamp: '2026-11-25T00:05:00Z',
      actionPath: '/resources',
      actionLabel: 'Remediate',
    },
  ],
  recentDeployments: [
    {
      id: 'pip-2-r3',
      pipelineId: 'pip-2',
      pipelineName: 'checkout-service',
      repositoryUrl: 'https://github.com/org/checkout.git',
      branch: 'main',
      commitSha: 'a1b2c3d4',
      targetCluster: 'eks:prod-eks-core',
      namespace: 'payments',
      runNumber: 3,
      status: 'Succeeded',
      durationSec: 14.2,
      triggeredAt: '2026-11-25T00:10:00Z',
      triggeredBy: 'ops@tesserak.dev',
      stagesSummary: [
        { name: 'Git Checkout', status: 'Succeeded', durationSec: 2.1 },
        { name: 'Deploy to Cluster', status: 'Succeeded', durationSec: 6.4 },
      ],
    },
  ],
  recentPipelines: [],
};

const sampleClusters = [
  {
    name: 'prod-eks-core',
    status: 'ACTIVE',
    accountId: '123456789012',
    region: 'us-east-1',
    version: '1.30',
    endpoint: 'https://eks.us-east-1.amazonaws.com',
    stateStatus: 'differences_found',
    stateDifferences: ['version_mismatch'],
    createdAt: '2026-11-20T10:00:00Z',
  },
  {
    name: 'aws-console-eks',
    status: 'ACTIVE',
    accountId: '123456789012',
    region: 'us-east-1',
    version: '1.33',
    endpoint: 'https://eks2.us-east-1.amazonaws.com',
    stateStatus: 'missing_local',
    createdAt: '2026-11-20T09:00:00Z',
  },
];

describe('Overview vs Clusters route separation and visibility', () => {
  let mockFetch: jest.Mock;

  beforeEach(() => {
    jest.clearAllMocks();
    localStorage.clear();
    clearSwrCache();
    sessionStorage.clear();
    mockPathname = '/overview';
    mockSearch = '';
    localStorage.setItem('currentUser', 'ops@tesserak.dev');
    localStorage.setItem('authProvider', 'local');

    mockFetch = jest.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/api/overview')) {
        return Promise.resolve({
          ok: true,
          status: 200,
          json: async () => sampleOverview,
        } as Response);
      }
      if (url.endsWith('/clusters')) {
        return Promise.resolve({
          ok: true,
          status: 200,
          json: async () => sampleClusters,
        } as Response);
      }
      if (url.includes('/clusters/prod-eks-core/sync') && init?.method === 'POST') {
        return Promise.resolve({
          ok: true,
          status: 200,
          json: async () => ({ message: 'State synchronized successfully' }),
        } as Response);
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        json: async () => ({}),
      } as Response);
    }) as jest.Mock;
    global.fetch = mockFetch;
  });

  afterEach(() => {
    localStorage.clear();
  });

  test('route "/" redirects authenticated users to "/overview" and renders Platform Overview', async () => {
    mockPathname = '/';
    render(<App />);

    await waitFor(() => {
      expect(mockPathname).toBe('/overview');
    });
    expect(await screen.findByRole('heading', { name: /Platform Overview/i })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: /Alerts & Attention/i })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: /Recent Deployments/i })).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: /Kubernetes Clusters Inventory/i })).not.toBeInTheDocument();

    expect(await screen.findByText(/Pipeline Failed: api-gateway/i)).toBeInTheDocument();
    expect(screen.getByText(/Drift Detected: logs-bucket/i)).toBeInTheDocument();
    expect(screen.getByText(/EKS Drift Detected: prod-eks-core/i)).toBeInTheDocument();

    expect(screen.getByText('checkout-service')).toBeInTheDocument();
    expect(screen.getByText(/#3 · Succeeded/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /Logs/i }));
    expect(mockNavigate).toHaveBeenCalledWith('/pipelines?pipelineId=pip-2');
  });

  test('route "/clusters" renders dedicated EKS Clusters page instead of Overview', async () => {
    mockPathname = '/clusters';
    render(<App />);

    expect(await screen.findByRole('heading', { name: /^EKS Clusters$/i })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: /Kubernetes Clusters Inventory/i })).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: /Platform Overview/i })).not.toBeInTheDocument();

    expect(await screen.findByText('prod-eks-core')).toBeInTheDocument();
    expect(screen.getByText('aws-console-eks')).toBeInTheDocument();
    expect(screen.getByText('Needs Sync')).toBeInTheDocument();
    expect(screen.getByText('AWS Only')).toBeInTheDocument();
    expect(screen.getByText(/Missing \/ Deleted:/i)).toHaveTextContent('Missing / Deleted: 0');
    expect(screen.getByText(/Needs Sync:/i)).toHaveTextContent('Needs Sync: 2');

    const syncBtn = screen.getByRole('button', { name: /Sync prod-eks-core/i });
    fireEvent.click(syncBtn);

    await waitFor(() => {
      const syncCall = mockFetch.mock.calls.find(
        ([url]) => url === apiUrl('/clusters/prod-eks-core/sync')
      );
      expect(syncCall).toBeDefined();
    });
    const syncCall = mockFetch.mock.calls.find(
      ([url]) => url === apiUrl('/clusters/prod-eks-core/sync')
    );
    expect(syncCall?.[1]?.method).toBe('POST');
    const headers = new Headers(syncCall?.[1]?.headers);
    expect(headers.get('Authorization')).toBe('Bearer mock-auth0-jwt');
  });

  test('collapsed sidebar keeps clickable service icons and expanded drawer / header links navigate cleanly', async () => {
    mockPathname = '/overview';
    render(<App />);

    expect(await screen.findByRole('heading', { name: /Platform Overview/i })).toBeInTheDocument();

    // Expanded state: service name and row navigate cleanly
    fireEvent.click(screen.getByText('Clusters (EKS)'));
    expect(mockNavigate).toHaveBeenCalledWith('/clusters');

    // Header brand logo and quick service links navigate cleanly
    fireEvent.click(screen.getByRole('button', { name: 'Pipelines' }));
    expect(mockNavigate).toHaveBeenCalledWith('/pipelines');

    fireEvent.click(screen.getByRole('button', { name: 'Tesserak Home' }));
    expect(mockNavigate).toHaveBeenCalledWith('/overview');

    // Collapse via 3-bar toggle: service labels hide, preference persists in localStorage
    mockNavigate.mockClear();
    fireEvent.click(screen.getByRole('button', { name: /Toggle navigation drawer/i }));
    expect(localStorage.getItem('tesserak_sidebar_open')).toBe('false');

    const nav = screen.getByRole('navigation', { name: /Primary navigation/i });
    expect(within(nav).queryByText('Clusters (EKS)')).not.toBeInTheDocument();
    expect(within(nav).queryByText('Cloud Resources')).not.toBeInTheDocument();

    fireEvent.click(within(nav).getByRole('button', { name: 'Cloud Resources' }));
    expect(mockNavigate).toHaveBeenCalledWith('/resources');

    fireEvent.click(within(nav).getByRole('button', { name: 'Guardrails' }));
    expect(mockNavigate).toHaveBeenCalledWith('/guardrails');

    fireEvent.click(screen.getByRole('button', { name: 'Go to Overview' }));
    expect(mockNavigate).toHaveBeenCalledWith('/overview');

    // Re-expand via 3-bar toggle: service labels return
    fireEvent.click(screen.getByRole('button', { name: /Toggle navigation drawer/i }));
    expect(localStorage.getItem('tesserak_sidebar_open')).toBe('true');
    expect(within(nav).getByText('Clusters (EKS)')).toBeInTheDocument();
  });
});
