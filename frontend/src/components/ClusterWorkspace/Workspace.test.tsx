import React from 'react';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { clearSwrCache } from '../../utils/swrCache';
import { ClusterSummaryPanel, KubernetesFleet } from './Capacity';
import { ClusterAccessBanner } from './ClusterAccessBanner';
import { ClusterAccessPanel } from './ClusterAccessPanel';
import ResourceExplorer from './ResourceExplorer';
import { ClusterTarget, clusterApi, workspacePath } from './api';

jest.setTimeout(30000);

const mockNavigate = jest.fn();
jest.mock('react-router-dom', () => ({ useNavigate: () => mockNavigate }), { virtual: true });
jest.mock(
  './TerminalSurface',
  () =>
    (props: {
      ticketPath?: string;
      wsPath?: string;
      onStatus?: (frame: { type?: string; status?: string; code?: string; message?: string }) => void;
      onDisconnect?: (reason?: string) => void;
    }) => (
      <div data-testid="terminal-surface" data-ticket-path={props.ticketPath || ''} data-ws-path={props.wsPath || ''}>
        <span>Terminal stream</span>
        <button type="button" onClick={() => props.onStatus?.({ type: 'status', status: 'connected' })}>
          Simulate connected
        </button>
        <button
          type="button"
          onClick={() => {
            props.onStatus?.({ type: 'error', code: 'SHELL_EXITED' });
            props.onDisconnect?.();
          }}
        >
          Simulate shell exited
        </button>
      </div>
    )
);

const cluster: ClusterTarget = { accountId:'111111111111', region:'us-east-1', name:'shared-name' };
const another = { ...cluster, accountId:'222222222222', region:'eu-west-1' };
const amounts = { capacity: 4, allocatable: 3, requests: 2, limits: 6, usage:null };
const summary = { health:'warning', namespace:null, version:'v1.30', observed_at:'2026-01-01T10:00:00Z',
  nodes:{ total:3, ready:2, unschedulable:1 }, pods:{ total:8, pending:2, failed:0 }, cpu:amounts,
  memory:{ ...amounts, capacity:16 }, metrics_coverage:{ reporting:null, expected:3 }, unavailable:['metrics'], availability:{ metrics:'not_served' } };
const originalFetch = global.fetch;
const respond = (value: unknown, status = 200) => ({
  ok: status >= 200 && status < 300, status, headers: new Headers({ 'Content-Type':'application/json' }),
  json: async () => value, text: async () => JSON.stringify(value),
} as Response);
afterEach(() => {
  clearSwrCache();
  global.fetch = originalFetch;
});

test('reports unavailable measurements separately from overcommitted limits', async () => {
  global.fetch = jest.fn().mockResolvedValue(respond(summary));
  render(<ClusterSummaryPanel cluster={cluster} revision={0} navigate={mockNavigate} />);
  expect(await screen.findByText('16 GiB')).toBeInTheDocument();
  expect(screen.getByText('6 cores (200%)')).toBeInTheDocument();
  expect(screen.getAllByText('Unavailable')).toHaveLength(2);
  fireEvent.click(screen.getByRole('button', {name:'Investigate warnings'}));
  expect(mockNavigate).toHaveBeenCalledWith(`${workspacePath(cluster,'browse')}?kind=events&q=Warning`);
});

test('does not count a forbidden same-name cluster as healthy or include it in capacity', async () => {
  global.fetch = jest.fn(async input => {
    const url = String(input);
    if (url.endsWith('/api/kubernetes/fleet-summary')) {
      return respond({
        clusters: [
          { ...cluster, summary },
          { ...another, summary: null, summaryError: '403 Not permitted' },
        ],
      });
    }
    throw new Error(`Unexpected request: ${url}`);
  });
  render(<KubernetesFleet />);
  expect(await screen.findByText('403 Not permitted')).toBeVisible();
  expect(screen.getAllByText('1 of 2 clusters reporting')).toHaveLength(2);
  // The row's cluster name is the only navigation left in the table now that
  // "Inspect cluster" and "Browse" are gone; it opens the resource browser.
  fireEvent.click(screen.getAllByRole('button', {name:'shared-name'})[1]);
  expect(mockNavigate).toHaveBeenCalledWith(workspacePath(another,'browse'));
});

test('falls back to legacy clusters and summary endpoints on 404 but surfaces 500 errors without fallback', async () => {
  const legacyFetcher = jest.fn(async input => {
    const url = String(input);
    if (url.endsWith('/api/kubernetes/fleet-summary')) return respond({ detail: 'Not found' }, 404);
    if (url.endsWith('/api/kubernetes/clusters')) return respond({ clusters: [cluster, another] });
    if (url.endsWith(`${clusterApi(cluster)}/summary`)) return respond(summary);
    if (url.endsWith(`${clusterApi(another)}/summary`)) return respond({ detail: 'Not permitted' }, 403);
    throw new Error(`Unexpected request: ${url}`);
  });
  global.fetch = legacyFetcher;

  const { unmount } = render(<KubernetesFleet />);
  expect(await screen.findByText('403 Not permitted')).toBeVisible();
  expect(screen.getAllByText('1 of 2 clusters reporting')).toHaveLength(2);
  expect(legacyFetcher.mock.calls.some(([u]) => String(u).endsWith('/api/kubernetes/clusters'))).toBe(true);

  unmount();
  clearSwrCache();

  const failingFetcher = jest.fn(async input => {
    const url = String(input);
    if (url.endsWith('/api/kubernetes/fleet-summary')) {
      return respond({ detail: 'Fleet backend unavailable' }, 500);
    }
    throw new Error(`Should not fall back on 500: ${url}`);
  });
  global.fetch = failingFetcher;

  render(<KubernetesFleet />);
  expect(await screen.findByText('500 Fleet backend unavailable')).toBeVisible();
  expect(failingFetcher.mock.calls.some(([u]) => String(u).endsWith('/api/kubernetes/clusters'))).toBe(false);
  expect(failingFetcher.mock.calls.some(([u]) => String(u).includes('/summary'))).toBe(false);
});

describe('KubernetesFleet upgrade button', () => {
  /** A row shaped the way fleet-summary actually sends one. `version` on that
   *  payload is filled from the collector's summary, so it is the KUBELET version;
   *  `controlPlaneVersion` is the describe_cluster version and the only one that
   *  answers "is there a control plane hop?". Sending just `version` — as the first
   *  attempt at this fix did — compares the kubelet against the catalog. */
  const fleetRow = (controlPlaneVersion: string, kubeletVersion?: string) => ({
    ...cluster,
    version: kubeletVersion ?? controlPlaneVersion,
    controlPlaneVersion,
    status: 'ACTIVE',
    stateStatus: 'synced' as const,
    createdAt: '2026-01-01T00:00:00Z',
    summary: { ...summary, version: kubeletVersion ?? controlPlaneVersion },
  });

  const routeFleet = (rows: unknown[], latest: string | null = '1.37') => {
    global.fetch = jest.fn(async (input: any) => {
      const url = String(input);
      if (url.includes('/api/aws/eks-versions')) {
        return latest === null ? respond({ detail: 'catalog down' }, 500) : respond({ latest });
      }
      if (url.endsWith('/api/kubernetes/fleet-summary')) return respond({ clusters: rows });
      throw new Error(`Unexpected request: ${url}`);
    });
  };

  it('offers the control plane hop when the cluster is genuinely behind', async () => {
    routeFleet([fleetRow('1.34')]);
    render(<KubernetesFleet />);
    expect(await screen.findByRole('button', { name: /Upgrade to 1\.37/ })).toBeInTheDocument();
  });

  it('keeps a current cluster reachable for its node groups and add-ons', async () => {
    // The regression this file exists for. Gating on `isNewer(latest, current)` hid
    // the row's only entry point to the remaining steps for the whole window after
    // a control plane upgrade succeeded, which is exactly when the node groups are
    // still behind and the add-ons have not moved.
    routeFleet([fleetRow('1.37')]);
    render(<KubernetesFleet />);
    expect(await screen.findByRole('button', { name: /Check upgrades/i })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Upgrade to/ })).not.toBeInTheDocument();
  });

  it('does not compare against the kubelet gitVersion', async () => {
    // The control plane is on 1.37 and the region's newest is 1.37, so there is no
    // hop to offer. The kubelet still reports the pre-upgrade version, which is
    // normal and lasts a while after every upgrade. Reading `summary.version` here
    // said 1.36 < 1.37 and rendered "Upgrade to 1.37" — a button the backend
    // refuses, because a target is not newer than the cluster's current version.
    routeFleet([fleetRow('1.37', 'v1.36.2-eks-9ff89a9')]);
    render(<KubernetesFleet />);
    expect(await screen.findByRole('button', { name: /Check upgrades/i })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Upgrade to/ })).not.toBeInTheDocument();
  });

  /** Wait for the catalog lookup to have been made. The button is gated on it, so
   *  a negative assertion made before it settles would pass against a permanently
   *  broken button. */
  const catalogSettled = async () => {
    await waitFor(() =>
      expect((global.fetch as jest.Mock).mock.calls.some(([u]) => String(u).includes('eks-versions'))).toBe(true),
    );
  };

  it('offers no button for a deleted cluster whose version is a placeholder', async () => {
    // A deleted row carries the literal "unknown" (main.py:2193), which
    // compareVersions parses as [0] — older than every catalog version. Without a
    // digit test the row was offered "Upgrade to 1.37".
    routeFleet([{ ...cluster, version: 'unknown', status: 'NOT_AVAILABLE', stateStatus: 'deleted' }]);
    render(<KubernetesFleet />);
    await screen.findAllByText('shared-name');
    await catalogSettled();
    expect(screen.queryByRole('button', { name: /Upgrade/ })).not.toBeInTheDocument();
  });

  it('offers no button when the catalog cannot be read', async () => {
    routeFleet([fleetRow('1.34')], null);
    render(<KubernetesFleet />);
    await screen.findAllByText('shared-name');
    await catalogSettled();
    // The row still renders; only the button is withheld.
    expect(screen.getByText('1.34')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Upgrade/ })).not.toBeInTheDocument();
  });

  it('reads the control plane version, not the version field, when the two differ', async () => {
    /** The distinguishing case, and the one that caught the first attempt at this
     *  fix. A cluster on control plane 1.37 whose kubelet still reports 1.36.2:
     *  the payload's `version` is the kubelet's, so a row reading that offers
     *  "Upgrade to 1.37" for a control plane already on 1.37. Only
     *  `controlPlaneVersion` says the truth. */
    routeFleet([fleetRow('1.37', 'v1.36.2-eks-9ff89a9')]);
    render(<KubernetesFleet />);
    expect(await screen.findByRole('button', { name: /Check upgrades/i })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Upgrade to/ })).not.toBeInTheDocument();
  });

  it('still offers the hop when only the legacy version field is present', async () => {
    /** The legacy `/api/kubernetes/clusters` fallback fills `version` from
     *  describe_cluster and sends no `controlPlaneVersion`. Withholding the button
     *  there would silently remove the action on every fleet served by the
     *  fallback path. */
    routeFleet([{ ...cluster, version: '1.34', status: 'ACTIVE' }]);
    render(<KubernetesFleet />);
    expect(await screen.findByRole('button', { name: /Upgrade to 1\.37/ })).toBeInTheDocument();
  });
});

const podKind = {group:'core',version:'v1',resource:'pods',kind:'Pod',namespaced:true,can_list:true,can_get:true};
const row = {name:'web',namespace:'team',kind:'Pod',uid:'pod-uid',node:'worker-1',created_at:'2026-01-01T00:00:00Z',status:'Running'};
test('keeps namespace and list search in the link and pins a drill-down to the observed object UID', async () => {
  const navigate = jest.fn();
  global.fetch = jest.fn(async input => {
    const url = new URL(String(input));
    if (url.pathname.endsWith('/kinds')) return respond({items:[podKind],namespace:'team',partial:false});
    if (url.pathname.endsWith('/resources/core/v1/pods') && url.searchParams.get('namespace') === 'team') {
      return respond({items:[row],continue_token:'next-token',observed_at:summary.observed_at});
    }
    throw new Error('Unexpected request');
  });
  render(<ResourceExplorer cluster={cluster} revision={0} search={new URLSearchParams('kind=pods&ns=team&q=web')} onChange={navigate} />);
  fireEvent.click(await screen.findByText('web', {}, { timeout: 4000 }));
  const params: URLSearchParams = navigate.mock.calls[0][0];
  expect(Object.fromEntries(params.entries())).toMatchObject({kind:'pods', ns:'team', q:'web', object:'web', objectNs:'team', uid:'pod-uid'});
  fireEvent.click(screen.getByRole('button',{name:'Next page'}));
  expect(navigate.mock.calls[1][0].get('cursor')).toBe('next-token');
});

test('does not open logs for a replaced pod from an old bookmark', async () => {
  const fetcher = jest.fn(async input => {
    if (String(input).includes('/kinds')) return respond({items:[podKind],partial:false,namespace:'team'});
    return respond({detail:'The object UID has changed.'},409);
  });
  global.fetch = fetcher;
  render(<ResourceExplorer cluster={cluster} revision={0}
    search={new URLSearchParams('kind=pods&object=web&objectNs=team&uid=old&view=logs')} onChange={jest.fn()} />);
  expect(await screen.findByText('409 The object UID has changed.')).toBeVisible();
  await waitFor(() => expect(fetcher.mock.calls).toHaveLength(2));
  expect(fetcher.mock.calls.some(([u]) => String(u).includes('/logs'))).toBe(false);
});

const podDetail = {
  summary: row,
  metadata_only: false,
  containers: ['app'],
  manifest: {
    kind: 'Pod',
    metadata: { name: 'web', namespace: 'team', uid: 'pod-uid' },
    spec: { containers: [{ name: 'app' }] },
    status: { containerStatuses: [{ name: 'app', state: { running: { startedAt: '2026-01-01T00:00:00Z' } } }] },
  },
};

test('streams pod logs over SSE, filters displayed lines, and falls back to /logs on 404', async () => {
  const encode = (s: string) => Uint8Array.from(s, (c) => c.charCodeAt(0));
  const chunks = [
    encode('event: log\ndata: {"line":"2026-01-01T00:00:01Z INFO server started"}\n\n'),
    encode('event: log\ndata: {"line":"2026-01-01T00:00:02Z ERROR upstream timeout"}\n\n'),
    encode('event: end\ndata: {}\n\n'),
  ];
  let chunkIdx = 0;

  const fetcher = jest.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input));
    if (url.pathname.endsWith('/kinds')) {
      return respond({ items: [podKind], namespace: 'team', partial: false });
    }
    if (url.pathname.endsWith('/resources/core/v1/pods/web')) {
      return respond(podDetail);
    }
    if (url.pathname.endsWith('/logs/stream')) {
      if (url.searchParams.get('previous') === 'true') {
        return respond({ detail: 'Streaming endpoint not found' }, 404);
      }
      return {
        ok: true,
        status: 200,
        headers: new Headers({ 'Content-Type': 'text/event-stream' }),
        body: {
          getReader: () => ({
            read: async () =>
              chunkIdx < chunks.length
                ? { done: false, value: chunks[chunkIdx++] }
                : { done: true, value: undefined },
            cancel: async () => undefined,
          }),
        },
      } as unknown as Response;
    }
    if (url.pathname.endsWith('/logs')) {
      return respond({ text: 'previous container line 1\nprevious container line 2' });
    }
    throw new Error(`Unexpected request: ${url.toString()}`);
  });
  global.fetch = fetcher;

  render(
    <ResourceExplorer
      cluster={cluster}
      revision={0}
      search={new URLSearchParams('kind=pods&object=web&objectNs=team&uid=pod-uid&view=logs')}
      onChange={jest.fn()}
    />
  );

  expect(await screen.findByText(/INFO server started/)).toBeVisible();
  expect(screen.getByText(/ERROR upstream timeout/)).toBeVisible();

  fireEvent.change(screen.getByLabelText('Filter displayed lines'), { target: { value: 'ERROR' } });
  expect(screen.getByText(/ERROR upstream timeout/)).toBeVisible();
  expect(screen.queryByText(/INFO server started/)).not.toBeInTheDocument();

  fireEvent.change(screen.getByLabelText('Filter displayed lines'), { target: { value: '' } });
  fireEvent.click(screen.getByLabelText('Previous container'));

  expect(await screen.findByText(/previous container line 1/)).toBeVisible();
  expect(screen.getByText(/previous container line 2/)).toBeVisible();
  expect(fetcher.mock.calls.some(([u]) => new URL(String(u)).pathname.endsWith('/logs'))).toBe(true);
});

test('launches ephemeral debug container, polls until running, switches terminal, and handles SHELL_EXITED cleanly', async () => {
  let ephPolls = 0;
  let launched = false;

  const fetcher = jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input));
    if (url.pathname.endsWith('/kinds')) {
      return respond({ items: [podKind], namespace: 'team', partial: false });
    }
    if (url.pathname.endsWith('/pods/team/web/ephemeral-containers') && init?.method === 'POST') {
      launched = true;
      return respond({ name: 'debugger-xyz', image: 'nicolaka/netshoot:latest', targetContainerName: 'app' });
    }
    if (url.pathname.endsWith('/resources/core/v1/pods/web')) {
      if (!launched) return respond(podDetail);
      // Direct poll from PodTerminalTab omits uid; ResourceExplorer refresh includes uid
      if (!url.searchParams.get('uid')) {
        ephPolls += 1;
      }
      const running = ephPolls >= 2;
      return respond({
        ...podDetail,
        manifest: {
          ...podDetail.manifest,
          spec: {
            containers: [{ name: 'app' }],
            ephemeralContainers: [{ name: 'debugger-xyz' }],
          },
          status: {
            containerStatuses: [{ name: 'app', state: { running: { startedAt: '2026-01-01T00:00:00Z' } } }],
            ephemeralContainerStatuses: [
              {
                name: 'debugger-xyz',
                state: running
                  ? { running: { startedAt: '2026-01-01T00:01:00Z' } }
                  : { waiting: { reason: 'ContainerCreating' } },
              },
            ],
          },
        },
      });
    }
    throw new Error(`Unexpected request: ${url.toString()}`);
  });
  global.fetch = fetcher;

  render(
    <ResourceExplorer
      cluster={cluster}
      revision={0}
      search={new URLSearchParams('kind=pods&object=web&objectNs=team&uid=pod-uid&view=terminal')}
      onChange={jest.fn()}
    />
  );

  const initialSurface = await screen.findByTestId('terminal-surface');
  expect(initialSurface.getAttribute('data-ticket-path')).toContain('container=app');

  fireEvent.click(screen.getByRole('button', { name: 'Launch Ephemeral Container' }));
  const dialog = await screen.findByRole('dialog');
  fireEvent.click(within(dialog).getByRole('button', { name: 'Launch container' }));

  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument(), { timeout: 5000 });
  await waitFor(() =>
    expect(screen.getByTestId('terminal-surface').getAttribute('data-ticket-path')).toContain('container=debugger-xyz')
  );

  const postCall = fetcher.mock.calls.find(
    ([u, init]) => String(u).includes('/ephemeral-containers') && init?.method === 'POST'
  );
  expect(postCall).toBeDefined();
  expect(JSON.parse(String(postCall![1]?.body))).toMatchObject({
    image: 'nicolaka/netshoot:latest',
    targetContainer: 'app',
    namePrefix: 'debugger',
  });
  expect(ephPolls).toBeGreaterThanOrEqual(2);

  fireEvent.click(screen.getByRole('button', { name: 'Simulate shell exited' }));
  expect(await screen.findByText('Shell exited')).toBeVisible();
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
});

// --- EKS access entry grant flow (cluster-side 401) ---

// CRA enables resetMocks, so drive the permission probe through a deterministic global.
const canPlatformCalls: string[] = [];
jest.mock('../../auth/AuthContext', () => ({
  useTesserakAuth: () => ({
    canPlatform: (scope: string) => {
      canPlatformCalls.push(scope);
      return (globalThis as unknown as { __tesserakCanPlatform?: (s: string) => boolean }).__tesserakCanPlatform?.(
        scope
      ) ?? false;
    },
    activeOrg: {
      id: 'org-1',
      slug: 'test-org',
      name: 'Test Org',
      isPersonal: false,
      baseRole:
        (globalThis as unknown as { __tesserakBaseRole?: string }).__tesserakBaseRole ?? 'owner',
    },
  }),
}));
let canPlatformImpl: (scope: string) => boolean = () => true;

const ROLE_ARN = 'arn:aws:iam::111111111111:role/TesserakRole-deloitte';
const VIEW_POLICY = 'arn:aws:eks::aws:cluster-access-policy/AmazonEKSViewPolicy';
const auditEntry = {
  id: 'audit-1',
  userEmail: 'owner@example.com',
  action: 'grant',
  policyArn: VIEW_POLICY,
  status: 'succeeded',
  detail: 'created access entry',
  createdAt: '2026-01-01T00:00:00Z',
};

const bannerFetcher = (options: {
  methods?: string[];
  bodies?: unknown[];
  entries?: Array<typeof auditEntry>;
  grantResponse?: unknown;
  grantStatus?: number;
}) =>
  jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    options.methods?.push(`${init?.method || 'GET'} ${url.split('/api/kubernetes/')[1] || url}`);
    if (url.endsWith('/access-policies')) {
      return respond({
        levels: { view: { policyArn: VIEW_POLICY, description: 'Read-only cluster inspection.' } },
        defaultLevel: 'view',
      });
    }
    if (url.endsWith('/access-audit')) {
      return respond({ entries: options.entries ?? [auditEntry] });
    }
    if (url.endsWith('/grant-access') && init?.method === 'POST') {
      options.bodies?.push(JSON.parse(String(init.body)));
      return respond(options.grantResponse ?? { granted: true, entryCreated: true, principalArn: ROLE_ARN, policyLevel: 'view' }, options.grantStatus ?? 200);
    }
    if (url.endsWith('/grant-access') && init?.method === 'DELETE') return respond({ revoked: true });
    throw new Error(`Unexpected request: ${url}`);
  });

const deniedError =
  '401 Kubernetes cluster rejected the workspace AWS IAM identity (401 Unauthorized). Grant access via EKS Access Entries or aws-auth.';

const setCanManage = (allowed: boolean) => {
  canPlatformImpl = () => allowed;
  (globalThis as unknown as { __tesserakCanPlatform?: (s: string) => boolean }).__tesserakCanPlatform = canPlatformImpl;
};

const setBaseRole = (baseRole: string) => {
  (globalThis as unknown as { __tesserakBaseRole?: string }).__tesserakBaseRole = baseRole;
};

beforeEach(() => {
  canPlatformCalls.length = 0;
  setCanManage(true);
  setBaseRole('owner');
});

afterEach(() => {
  delete (globalThis as unknown as { __tesserakCanPlatform?: (s: string) => boolean }).__tesserakCanPlatform;
  delete (globalThis as unknown as { __tesserakBaseRole?: string }).__tesserakBaseRole;
});

test('cluster access banner defaults to the least-privilege policy and grants it', async () => {
  const methods: string[] = [];
  const bodies: unknown[] = [];
  global.fetch = bannerFetcher({ methods, bodies, entries: [] });

  render(<ClusterAccessBanner cluster={cluster} error={deniedError} />);

  expect(await screen.findByText('Cluster access required')).toBeVisible();
  expect(screen.getByText('Read-Only (AmazonEKSViewPolicy)')).toBeInTheDocument();
  expect(await screen.findByText(/Read-only cluster inspection/)).toBeInTheDocument();
  expect(canPlatformCalls).toContain('clusters:write');

  fireEvent.click(screen.getByRole('button', { name: 'Grant Cluster Access' }));

  await waitFor(() => expect(bodies).toEqual([{ policyLevel: 'view' }]));
  expect(await screen.findByText(/Created access entry for .* with view access\./)).toBeVisible();
  expect(methods.some((m) => m === 'POST 111111111111/us-east-1/shared-name/grant-access')).toBe(true);
});

test('owner can revoke cluster access only behind the confirmation dialog', async () => {
  const methods: string[] = [];
  global.fetch = bannerFetcher({ methods });

  render(<ClusterAccessBanner cluster={cluster} error={deniedError} />);

  fireEvent.click(await screen.findByRole('button', { name: 'Revoke Access' }));
  const dialog = await screen.findByRole('dialog');
  expect(within(dialog).getByText('Revoke cluster access')).toBeVisible();
  expect(methods.some((m) => m.includes('DELETE'))).toBe(false);

  fireEvent.click(within(dialog).getByRole('button', { name: 'Revoke Cluster Access' }));
  await waitFor(() => expect(methods.some((m) => m === 'DELETE 111111111111/us-east-1/shared-name/grant-access')).toBe(true));
});

test('CONFIG_MAP clusters get copy-pasteable aws-auth guidance instead of a grant', async () => {
  global.fetch = jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith('/access-policies')) {
      return respond({ levels: { view: { policyArn: VIEW_POLICY, description: 'Read-only.' } }, defaultLevel: 'view' });
    }
    if (url.endsWith('/access-audit')) return respond({ entries: [] });
    if (url.endsWith('/grant-access') && init?.method === 'POST') {
      return respond(
        {
          detail: {
            message: 'Cluster uses authenticationMode CONFIG_MAP.',
            granted: false,
            mode: 'CONFIG_MAP',
            principalArn: ROLE_ARN,
            eksctlCommand: 'eksctl create iamidentitymapping --cluster shared-name --role-arn ' + ROLE_ARN,
            awsAuthSnippet: '- rolearn: ' + ROLE_ARN,
          },
        },
        409
      );
    }
    throw new Error(`Unexpected request: ${url}`);
  });

  render(<ClusterAccessBanner cluster={cluster} error={deniedError} />);
  fireEvent.click(await screen.findByRole('button', { name: 'Grant Cluster Access' }));

  expect(await screen.findByText(/which does not support EKS access entries/)).toBeVisible();
  expect(screen.getByText(/eksctl create iamidentitymapping/)).toBeInTheDocument();
});

test('viewers are told to ask an owner and never see grant controls', async () => {
  setCanManage(false);
  setBaseRole('viewer');
  global.fetch = jest.fn(async (input: RequestInfo | URL) => {
    throw new Error(`Unexpected request: ${String(input)}`);
  });

  render(<ClusterAccessBanner cluster={cluster} error={deniedError} />);

  expect(await screen.findByText('Cluster access required')).toBeVisible();
  expect(screen.getByText(/Ask a workspace owner to grant Kubernetes access/)).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Grant Cluster Access' })).toBeNull();
  expect(screen.queryByRole('button', { name: 'Revoke Access' })).toBeNull();
});

// Grant/revoke mutates the shared workspace connector role, so admins with clusters:write
// must not get the controls even though Tesserak RBAC would allow them.
test('admins cannot grant cluster access and see a read-only note instead', async () => {
  setBaseRole('admin');
  global.fetch = jest.fn(async (input: RequestInfo | URL) => {
    throw new Error(`Unexpected request: ${String(input)}`);
  });

  render(<ClusterAccessBanner cluster={cluster} error={deniedError} />);

  expect(await screen.findByText('Cluster access required')).toBeVisible();
  expect(canPlatformCalls).toContain('clusters:write');
  expect(screen.queryByRole('button', { name: 'Grant Cluster Access' })).toBeNull();
  expect(screen.queryByRole('button', { name: 'Revoke Access' })).toBeNull();
  expect(screen.getByText(/Ask a workspace owner to grant Kubernetes access/)).toBeInTheDocument();
});

test('owners see the shared-connector-role helper text with the grant controls', async () => {
  const methods: string[] = [];
  global.fetch = bannerFetcher({ methods, entries: [] });

  render(<ClusterAccessBanner cluster={cluster} error={deniedError} />);

  expect(await screen.findByRole('button', { name: 'Grant Cluster Access' })).toBeVisible();
  expect(
    screen.getByText(/shared workspace AWS connector role, so it applies to every workspace member/)
  ).toBeInTheDocument();
});

test('banner stays hidden when the cluster read succeeds', () => {
  global.fetch = jest.fn();
  render(<ClusterAccessBanner cluster={cluster} error={null} />);
  expect(screen.queryByText('Cluster access required')).toBeNull();
});

// --- Owner-only Cluster Details panel (works while access is healthy) ---

const accessStatus = (overrides: Record<string, unknown> = {}) => ({
  available: true,
  supported: true,
  reason: '',
  authMode: 'API_AND_CONFIG_MAP',
  principalArn: ROLE_ARN,
  entryExists: true,
  currentLevel: 'cluster_admin',
  associatedPolicyArns: [VIEW_POLICY],
  levels: { view: { policyArn: VIEW_POLICY, description: 'Read-only cluster inspection.' } },
  eksctlCommand: '',
  awsAuthSnippet: '',
  ...overrides,
});

const panelFetcher = (options: {
  status?: Record<string, unknown>;
  methods?: string[];
  bodies?: unknown[];
  entries?: Array<typeof auditEntry>;
} = {}) =>
  jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    options.methods?.push(`${init?.method || 'GET'} ${url.split('/api/kubernetes/')[1] || url}`);
    if (url.endsWith('/access-status')) return respond(options.status ?? accessStatus());
    if (url.endsWith('/access-audit')) return respond({ entries: options.entries ?? [] });
    if (url.endsWith('/grant-access') && init?.method === 'POST') {
      const body = JSON.parse(String(init.body));
      options.bodies?.push(body);
      return respond({ granted: true, entryCreated: false, principalArn: ROLE_ARN, policyLevel: body.policyLevel });
    }
    if (url.endsWith('/grant-access') && init?.method === 'DELETE') return respond({ revoked: true });
    throw new Error(`Unexpected request: ${url}`);
  });

// The panel is the only place an owner can act while access answers 200, so it must
// preselect the live tier and refuse to re-send a tier that is already in place.
test('owner panel reports the live tier, preselects it and disables a no-op update', async () => {
  global.fetch = panelFetcher();

  render(<ClusterAccessPanel cluster={cluster} />);

  expect(await screen.findByText('Connector EKS Access')).toBeVisible();
  expect(screen.getByTestId('cluster-access-level')).toHaveTextContent('Cluster Admin');
  expect(screen.getByText(ROLE_ARN)).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Update Access' })).toBeDisabled();
  expect(screen.getByRole('button', { name: 'Revoke Access' })).toBeEnabled();
});

test('owner panel downgrades an existing grant to a lower tier', async () => {
  const methods: string[] = [];
  const bodies: unknown[] = [];
  global.fetch = panelFetcher({ methods, bodies, status: accessStatus({ currentLevel: 'cluster_admin' }) });

  render(<ClusterAccessPanel cluster={cluster} />);
  await screen.findByText('Connector EKS Access');

  fireEvent.mouseDown(screen.getByLabelText('Access policy'));
  fireEvent.click(await screen.findByRole('option', { name: /Read-Only \(AmazonEKSViewPolicy\)/ }));

  const update = await screen.findByRole('button', { name: 'Update Access' });
  await waitFor(() => expect(update).toBeEnabled());
  fireEvent.click(update);

  await waitFor(() => expect(bodies).toEqual([{ policyLevel: 'view' }]));
  expect(methods.some((m) => m === 'POST 111111111111/us-east-1/shared-name/grant-access')).toBe(true);
});

test('owner panel grants from a clean slate and offers no revoke while nothing exists', async () => {
  const bodies: unknown[] = [];
  global.fetch = panelFetcher({
    bodies,
    status: accessStatus({ entryExists: false, currentLevel: null, associatedPolicyArns: [] }),
  });

  render(<ClusterAccessPanel cluster={cluster} />);

  expect(await screen.findByText('Connector EKS Access')).toBeVisible();
  expect(screen.getByTestId('cluster-access-level')).toHaveTextContent('Not granted');
  expect(screen.queryByRole('button', { name: 'Revoke Access' })).toBeNull();

  const grant = await screen.findByRole('button', { name: 'Grant Access' });
  await waitFor(() => expect(grant).toBeEnabled());
  fireEvent.click(grant);

  await waitFor(() => expect(bodies).toEqual([{ policyLevel: 'view' }]));
});

test('owner panel revokes only behind the confirmation dialog and re-reads the status', async () => {
  const methods: string[] = [];
  global.fetch = panelFetcher({ methods });

  render(<ClusterAccessPanel cluster={cluster} />);
  fireEvent.click(await screen.findByRole('button', { name: 'Revoke Access' }));

  const dialog = await screen.findByRole('dialog');
  expect(within(dialog).getByText('Revoke cluster access')).toBeVisible();
  expect(methods.some((m) => m.includes('DELETE'))).toBe(false);

  fireEvent.click(within(dialog).getByRole('button', { name: 'Revoke Cluster Access' }));
  await waitFor(() =>
    expect(methods.some((m) => m === 'DELETE 111111111111/us-east-1/shared-name/grant-access')).toBe(true)
  );
});

test('panel surfaces the aws-auth remediation for CONFIG_MAP clusters without a grant attempt', async () => {
  const methods: string[] = [];
  global.fetch = panelFetcher({
    methods,
    status: accessStatus({
      supported: false,
      authMode: 'CONFIG_MAP',
      entryExists: null,
      currentLevel: null,
      associatedPolicyArns: [],
      eksctlCommand: 'eksctl create iamidentitymapping --cluster shared-name --role-arn ' + ROLE_ARN,
      awsAuthSnippet: '- rolearn: ' + ROLE_ARN,
    }),
  });

  render(<ClusterAccessPanel cluster={cluster} />);

  expect(await screen.findByText('Connector EKS Access')).toBeVisible();
  expect(screen.getByTestId('cluster-access-level')).toHaveTextContent('CONFIG_MAP');
  expect(screen.getByText(/which does not support EKS access entries/)).toBeVisible();
  expect(screen.getByText(/eksctl create iamidentitymapping/)).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: /Access$/ })).toBeNull();
  expect(methods.filter((m) => m.includes('grant-access'))).toEqual([]);
});

test('panel stays out of the way in delegated read-only deployments', async () => {
  global.fetch = panelFetcher({ status: accessStatus({ available: false, supported: false }) });

  render(<ClusterAccessPanel cluster={cluster} />);

  await waitFor(() => expect(global.fetch).toHaveBeenCalled());
  expect(screen.queryByText('Connector EKS Access')).toBeNull();
  expect(screen.queryByRole('button', { name: /Access$/ })).toBeNull();
});

// A member must not see a control they cannot use, and must not even trigger the reads
// that would reveal the connector's principal and tier.
test.each(['admin', 'operator', 'viewer'])('panel renders nothing and issues no requests for %s', async (baseRole) => {
  setBaseRole(baseRole);
  global.fetch = jest.fn(async (input: RequestInfo | URL) => {
    throw new Error(`Unexpected request: ${String(input)}`);
  });

  const { container } = render(<ClusterAccessPanel cluster={cluster} />);

  expect(container).toBeEmptyDOMElement();
  expect(global.fetch).not.toHaveBeenCalled();
});
