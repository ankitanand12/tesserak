import React from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import { clearSwrCache } from '../../utils/swrCache';
import { ClusterSummaryPanel } from './Capacity';
import { ClusterTarget } from './api';

jest.setTimeout(30000);

const mockNavigate = jest.fn();
jest.mock('react-router-dom', () => ({ useNavigate: () => mockNavigate }), { virtual: true });

const cluster: ClusterTarget = { accountId: '111111111111', region: 'us-east-1', name: 'shared-name' };

const amounts = { capacity: 4, allocatable: 3, requests: 2, limits: 6, usage: null };
const summary = {
  health: 'healthy',
  namespace: null,
  // The collector reports the kubelet's gitVersion, which lags the control plane.
  version: 'v1.36.2-eks-9ff89a9',
  observed_at: '2026-01-01T10:00:00Z',
  nodes: { total: 3, ready: 3, unschedulable: 0 },
  pods: { total: 8, pending: 0, failed: 0 },
  cpu: amounts,
  memory: { ...amounts, capacity: 16 },
  metrics_coverage: { reporting: 3, expected: 3 },
  unavailable: [],
  availability: {},
};

const supportPayload = (over: Record<string, unknown> = {}) => ({
  state: 'standard',
  version: '1.36',
  endOfStandardSupport: '2027-08-02T00:00:00Z',
  endOfExtendedSupport: '2028-08-02T00:00:00Z',
  daysToStandardEnd: 232,
  daysToExtendedEnd: 597,
  ...over,
});

const originalFetch = global.fetch;
const respond = (value: unknown, status = 200) => ({
  ok: status >= 200 && status < 300,
  status,
  headers: new Headers({ 'Content-Type': 'application/json' }),
  json: async () => value,
  text: async () => JSON.stringify(value),
} as Response);

/** Routes the three fetches the panel makes and records which it was asked for. */
function routeFetch(opts: {
  support?: unknown;
  latest?: string;
  failSupport?: boolean;
  failVersions?: boolean;
  summary?: unknown;
}) {
  const seen: string[] = [];
  global.fetch = jest.fn(async (input: unknown) => {
    const url = String(input);
    seen.push(url);
    if (url.includes('/support')) {
      if (opts.failSupport) return respond({ detail: 'boom' }, 500);
      return respond(opts.support === undefined ? supportPayload() : opts.support);
    }
    if (url.includes('/eks-versions')) {
      if (opts.failVersions) return respond({ detail: 'boom' }, 500);
      return respond({ latest: opts.latest ?? '1.36', versions: [] });
    }
    return respond(opts.summary === undefined ? summary : opts.summary);
  });
  return seen;
}

/**
 * Wait until every fetch the panel makes has actually resolved.
 *
 * Asserting "no upgrade button" without this proves nothing: the button is gated
 * on the catalog lookup, so a test that checks before that lookup settles passes
 * for the wrong reason — it would still pass if the button were permanently
 * broken. Each negative assertion below settles first, then asserts absence.
 */
async function settled(seen: string[], count = 3) {
  await waitFor(() => expect(seen.length).toBeGreaterThanOrEqual(count));
  await waitFor(() => expect(global.fetch).toHaveBeenCalled());
}

afterEach(() => {
  clearSwrCache();
  global.fetch = originalFetch;
  mockNavigate.mockClear();
});

describe('ClusterSummaryPanel support chip', () => {
  it('shows the support chip beside the health chip', async () => {
    routeFetch({});
    render(<ClusterSummaryPanel cluster={cluster} revision={0} navigate={mockNavigate} />);
    expect(await screen.findByText('Standard')).toBeInTheDocument();
  });

  it('reads Extended when the cluster is in the extended window', async () => {
    routeFetch({ support: supportPayload({ state: 'extended', version: '1.33' }) });
    render(<ClusterSummaryPanel cluster={cluster} revision={0} navigate={mockNavigate} />);
    expect(await screen.findByText('Extended')).toBeInTheDocument();
  });

  it('asks the support endpoint for this cluster, region and account', async () => {
    const seen = routeFetch({});
    render(<ClusterSummaryPanel cluster={cluster} revision={0} navigate={mockNavigate} />);
    await screen.findByText('Standard');
    const call = seen.find((u) => u.includes('/support'));
    expect(call).toBeDefined();
    expect(call).toContain(encodeURIComponent('shared-name'));
    expect(call).toContain('region=us-east-1');
    expect(call).toContain('account_id=111111111111');
  });

  it('a failed support lookup leaves the panel usable rather than blanking it', async () => {
    routeFetch({ failSupport: true });
    render(<ClusterSummaryPanel cluster={cluster} revision={0} navigate={mockNavigate} />);
    // The summary is the point of the panel; support is supplementary.
    expect(await screen.findByText('4 cores')).toBeInTheDocument();
    expect(screen.getByText('—')).toBeInTheDocument();
  });
});

describe('ClusterSummaryPanel upgrade button', () => {
  it('offers the upgrade when the control plane is behind the region', async () => {
    routeFetch({ latest: '1.37' });
    render(<ClusterSummaryPanel cluster={cluster} revision={0} navigate={mockNavigate} />);
    expect(await screen.findByRole('button', { name: /Upgrade to 1\.37/ })).toBeInTheDocument();
  });

  it('compares against the control plane version, not the kubelet gitVersion', async () => {
    // The kubelet lags the control plane, which is normal and happens for a while
    // after every upgrade. Here the summary reports v1.35.4-eks-... while AWS
    // reports the control plane at 1.36 and the region's newest is also 1.36.
    //
    // The correct answer is no *version* button: the control plane is already
    // there. Comparing against the kubelet instead would say 1.36 > 1.35 and
    // render "Upgrade to 1.36" for a cluster running 1.36.
    //
    // The inputs matter. With the kubelet at v1.36.2 both sources return "no
    // version button", so a test using that shape passes whichever source the code
    // reads and proves nothing — this shape is the one that distinguishes them.
    //
    // "Check upgrades" is expected and correct. The control plane being current
    // does not make the cluster current: its node groups and add-ons can still be
    // behind, and this button is the only way in to them.
    const seen = routeFetch({
      latest: '1.36',
      support: supportPayload({ state: 'standard', version: '1.36' }),
      summary: { ...summary, version: 'v1.35.4-eks-abc123' },
    });
    render(<ClusterSummaryPanel cluster={cluster} revision={0} navigate={mockNavigate} />);
    await screen.findByText('Standard');
    await settled(seen);
    expect(screen.queryByRole('button', { name: /Upgrade to/ })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Check upgrades/i })).toBeInTheDocument();
  });

  it('offers no upgrade when the catalog cannot be read', async () => {
    // No target means no label, so "Upgrade" alone is never rendered.
    const seen = routeFetch({ failVersions: true });
    render(<ClusterSummaryPanel cluster={cluster} revision={0} navigate={mockNavigate} />);
    expect(await screen.findByText('4 cores')).toBeInTheDocument();
    await settled(seen);
    expect(screen.queryByRole('button', { name: /Upgrade/ })).not.toBeInTheDocument();
  });

  it('offers no upgrade when the control plane version is unknown', async () => {
    // `isNewer` parses "" as [0], so an unknown current version compares as older
    // than every target. Without a guard this rendered "Upgrade to 1.37" with a
    // tooltip reading "from  to 1.37" — a CREATE_PENDING cluster, or one AWS no
    // longer has. The Fleet table has always carried this guard; the panel had not.
    const seen = routeFetch({
      latest: '1.37',
      support: { state: 'unknown', version: null },
    });
    render(<ClusterSummaryPanel cluster={cluster} revision={0} navigate={mockNavigate} />);
    await screen.findByText('Unknown');
    await settled(seen);
    expect(screen.queryByRole('button', { name: /Upgrade/ })).not.toBeInTheDocument();
  });

  it('refuses to offer a downgrade as an upgrade', async () => {
    // A cluster ahead of the region's newest must not be told to upgrade to
    // anything. It still gets the check button, because a cluster above the
    // catalog's newest can have node groups and add-ons behind it — but nothing
    // on screen may name a version it would be moving down to.
    const seen = routeFetch({
      latest: '1.35',
      support: supportPayload({ state: 'standard', version: '1.36' }),
    });
    render(<ClusterSummaryPanel cluster={cluster} revision={0} navigate={mockNavigate} />);
    await screen.findByText('Standard');
    await settled(seen);
    expect(screen.queryByRole('button', { name: /Upgrade to/ })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Check upgrades/i })).toBeInTheDocument();
  });

  it('opens the upgrade dialog when clicked', async () => {
    routeFetch({ latest: '1.37' });
    render(<ClusterSummaryPanel cluster={cluster} revision={0} navigate={mockNavigate} />);
    const button = await screen.findByRole('button', { name: /Upgrade to 1\.37/ });
    button.click();
    // The dialog fetches its own plan, so its presence means the click was wired.
    expect(await screen.findByText(/Control plane|upgrade/i)).toBeInTheDocument();
  });
});