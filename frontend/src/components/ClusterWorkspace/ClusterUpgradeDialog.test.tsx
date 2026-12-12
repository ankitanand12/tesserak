import React from 'react';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import ClusterUpgradeDialog from './ClusterUpgradeDialog';

jest.setTimeout(30000);

const respond = (body: unknown, status = 200) =>
  Promise.resolve({
    ok: status >= 200 && status < 300,
    status,
    json: () => Promise.resolve(body),
    text: () => Promise.resolve(JSON.stringify(body)),
  } as Response);

type Overrides = Record<string, any>;

const plan = (over: Overrides = {}) => ({
  clusterName: 'demo',
  region: 'us-east-1',
  accountId: '123456789012',
  clusterStatus: 'ACTIVE',
  currentVersion: '1.33',
  latestVersion: '1.37',
  upgradeAvailable: true,
  steps: [
    {
      kind: 'control_plane',
      name: 'Control plane',
      nodegroupName: '',
      currentVersion: '1.33',
      targetVersion: '1.34',
      status: 'available',
      reason: '',
    },
  ],
  unavailableReason: '',
  ...over,
});

const rollbackPlan = (over: Overrides = {}) => ({
  clusterName: 'demo',
  region: 'us-east-1',
  clusterStatus: 'ACTIVE',
  currentVersion: '1.35',
  rollbackTarget: '1.34',
  eligible: true,
  reason: '',
  nodeGroupsToReplace: [],
  needsExtendedPolicy: false,
  currentPolicy: 'EXTENDED',
  ...over,
});

/** Fetch double that routes by URL suffix and records what was called. */
const mockFetch = (opts: Overrides = {}) => {
  const calls: { method: string; url: string; body?: unknown }[] = [];
  global.fetch = jest.fn(async (input: any, init?: any) => {
    const url = String(input);
    const method = init?.method || 'GET';
    calls.push({ method, url, body: init?.body ? JSON.parse(String(init.body)) : undefined });

    if (opts.failPlan && url.includes('/upgrade-plan')) throw new Error('network down');
    if (opts.failRollback && url.includes('/rollback-plan')) throw new Error('network down');

    if (url.includes('/upgrade-plan')) return respond(plan(opts.plan));
    if (url.includes('/rollback-plan')) return respond(rollbackPlan(opts.rollback));
    if (url.includes('/upgrade-status')) return respond(opts.statusBody ?? { update: { status: 'InProgress' } });
    if (url.includes('/upgrade') && method === 'POST') {
      return respond(opts.upgradeResult ?? {
        clusterName: 'demo', fromVersion: '1.33', toVersion: '1.34',
        updateId: 'upd-1', status: 'InProgress', forced: false,
      });
    }
    if (url.includes('/rollback') && method === 'POST') {
      return respond(opts.rollbackResult ?? {
        clusterName: 'demo', fromVersion: '1.35', toVersion: '1.34',
        updateId: 'rb-1', status: 'InProgress', nodeGroupsToReplace: [],
      });
    }
    if (url.includes('/nodegroups/') && method === 'POST') {
      return respond({ clusterName: 'demo', nodegroupName: 'ng-a', fromVersion: '1.33', toVersion: '1.34', updateId: 'ng-1', status: 'InProgress', forced: false });
    }
    if (url.includes('/addons/upgrade') && method === 'POST') {
      return respond({ clusterName: 'demo', addonName: 'vpc-cni', fromVersion: 'v1.18.0', toVersion: '(latest compatible)', updateId: 'ad-1', status: 'InProgress', resolveConflicts: 'PRESERVE' });
    }
    throw new Error(`Unexpected request: ${url}`);
  }) as any;
  return calls;
};

const baseProps = {
  clusterName: 'demo',
  region: 'us-east-1',
  accountId: '123456789012',
  open: true,
  onClose: jest.fn(),
};

beforeEach(() => {
  (global as any).fetch = undefined;
  jest.restoreAllMocks();
});

describe('ClusterUpgradeDialog — plan', () => {
  it('shows the plan target, not the newest available version', async () => {
    mockFetch({});
    render(<ClusterUpgradeDialog {...baseProps} />);
    // latestVersion is 1.37 but the step targets 1.34 — one hop, not a jump.
    await waitFor(() =>
      expect(screen.getAllByText(/to 1\.34/).length).toBeGreaterThan(0)
    );
    expect(screen.queryByText(/1\.37/)).toBeNull();
  });

  it('labels the confirm button with its target', async () => {
    mockFetch({});
    render(<ClusterUpgradeDialog {...baseProps} />);
    const button = await waitFor(() => screen.getByRole('button', { name: /Upgrade to 1\.34/i }));
    expect(button).toBeInTheDocument();
  });

  it('states that the hop moves one minor version at a time', async () => {
    mockFetch({});
    render(<ClusterUpgradeDialog {...baseProps} />);
    await waitFor(() => expect(screen.getByText(/One hop per upgrade/i)).toBeInTheDocument());
  });

  it('shows an un-upgradable cluster the reason rather than nothing', async () => {
    mockFetch({ plan: { upgradeAvailable: false, steps: [], unavailableReason: 'Cluster is UPDATING; upgrades require an ACTIVE cluster.' } });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await waitFor(() => expect(screen.getByText(/upgrades require an ACTIVE cluster/i)).toBeInTheDocument());
    expect(screen.queryByRole('button', { name: /^Upgrade to/ })).toBeNull();
  });

  it('keeps the rollback control reachable when upgrade is unavailable', async () => {
    mockFetch({ plan: { upgradeAvailable: false, steps: [], unavailableReason: 'Already on the latest supported version.' } });
    render(<ClusterUpgradeDialog {...baseProps} />);
    const button = await waitFor(() =>
      screen.getByRole('button', { name: /Check rollback eligibility/i })
    );
    expect(button).toBeInTheDocument();
  });

  it('surfaces a plan load failure with a retry rather than an empty dialog', async () => {
    mockFetch({ failPlan: true });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await waitFor(() => expect(screen.getByRole('button', { name: /Retry/i })).toBeInTheDocument());
  });
});

describe('ClusterUpgradeDialog — upgrade execution', () => {
  it('posts the plan target, never latestVersion', async () => {
    const calls = mockFetch({});
    render(<ClusterUpgradeDialog {...baseProps} />);
    const button = await waitFor(() => screen.getByRole('button', { name: /Upgrade to 1\.34/i }));
    fireEvent.click(button);

    await waitFor(() => {
      const post = calls.find((c) => c.method === 'POST' && c.url.includes('/upgrade'));
      expect(post).toBeTruthy();
    });
    const post = calls.find((c) => c.method === 'POST' && c.url.includes('/upgrade'))!;
    // The regression this guards: posting `latestVersion` would offer a 4-minor jump.
    expect(post.body).toEqual({ targetVersion: '1.34' });
  });

  it('starts polling status once an update is accepted', async () => {
    const calls = mockFetch({});
    render(<ClusterUpgradeDialog {...baseProps} />);
    const button = await waitFor(() => screen.getByRole('button', { name: /Upgrade to 1\.34/i }));
    fireEvent.click(button);

    await waitFor(() =>
      expect(calls.some((c) => c.url.includes('/upgrade-status'))).toBe(true)
    );
  });

  it('polls with the update id so it reads the right update', async () => {
    const calls = mockFetch({});
    render(<ClusterUpgradeDialog {...baseProps} />);
    const button = await waitFor(() => screen.getByRole('button', { name: /Upgrade to 1\.34/i }));
    fireEvent.click(button);

    await waitFor(() =>
      expect(calls.some((c) => c.url.includes('update_id=upd-1'))).toBe(true)
    );
  });

  it('shows progress while the update is running', async () => {
    mockFetch({});
    render(<ClusterUpgradeDialog {...baseProps} />);
    const button = await waitFor(() => screen.getByRole('button', { name: /Upgrade to 1\.34/i }));
    fireEvent.click(button);
    await waitFor(() => expect(screen.getByText(/Upgrade in progress/i)).toBeInTheDocument());
  });

  it('shows a completed update as complete', async () => {
    mockFetch({ statusBody: { update: { status: 'Successful' } } });
    render(<ClusterUpgradeDialog {...baseProps} />);
    const button = await waitFor(() => screen.getByRole('button', { name: /Upgrade to 1\.34/i }));
    fireEvent.click(button);
    await waitFor(() => expect(screen.getByText(/Upgrade complete/i)).toBeInTheDocument());
  });

  it('shows a failed update and its error', async () => {
    mockFetch({
      statusBody: {
        update: {
          status: 'Failed',
          errors: [{ errorCode: 'InsufficientAccessDeniedException', errorMessage: 'no permission' }],
        },
      },
    });
    render(<ClusterUpgradeDialog {...baseProps} />);
    const button = await waitFor(() => screen.getByRole('button', { name: /Upgrade to 1\.34/i }));
    fireEvent.click(button);
    await waitFor(() => expect(screen.getByText(/Upgrade failed/i)).toBeInTheDocument());
    expect(screen.getByText(/no permission/)).toBeInTheDocument();
  });

  it('warns that the State Sync column will need syncing', async () => {
    mockFetch({ statusBody: { update: { status: 'Successful' } } });
    render(<ClusterUpgradeDialog {...baseProps} />);
    const button = await waitFor(() => screen.getByRole('button', { name: /Upgrade to 1\.34/i }));
    fireEvent.click(button);
    await waitFor(() => expect(screen.getByText(/Needs Sync/i)).toBeInTheDocument());
  });
});

describe('ClusterUpgradeDialog — rollback panel', () => {
  const openRollback = async () => {
    const button = await waitFor(() => screen.getByRole('button', { name: /Roll back…/i }));
    fireEvent.click(button);
    await waitFor(() => expect(screen.getByRole('button', { name: /^Roll back to 1\.34$/i })).toBeInTheDocument());
  };

  it('reaches the rollback panel from the plan view', async () => {
    mockFetch({});
    render(<ClusterUpgradeDialog {...baseProps} />);
    await openRollback();
    expect(screen.getByText(/Roll the control plane back from/i)).toBeInTheDocument();
  });

  it('states how the rollback window was measured when it is an estimate', async () => {
    // AWS publishes no upgrade completion timestamp, so when there is no
    // Tesserak-side record the window is anchored on the update's creation time and
    // is an upper bound. The backend computed this caveat into a variable and never
    // sent it, so the operator was told "7 days" without being told it might be
    // shorter. The design said that would be stated rather than hidden.
    mockFetch({
      rollback: {
        windowNote:
          ' (estimated from the update\'s creation time; AWS publishes no completion timestamp, so the real window may be shorter)',
      },
    });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await openRollback();
    expect(await screen.findByText(/no completion timestamp/i)).toBeInTheDocument();
    expect(screen.getByText(/may be shorter/i)).toBeInTheDocument();
  });

  it('says nothing about the window when the backend sent no note', async () => {
    mockFetch({});
    render(<ClusterUpgradeDialog {...baseProps} />);
    await openRollback();
    expect(screen.getByText(/Roll the control plane back from/i)).toBeInTheDocument();
    expect(screen.queryByText(/may be shorter/i)).toBeNull();
  });

  it('shows an ineligible cluster the reason instead of a button', async () => {
    mockFetch({
      rollback: {
        eligible: false,
        rollbackTarget: '',
        reason: 'AWS holds no update record for this cluster, which means it was created at its current version.',
      },
    });
    render(<ClusterUpgradeDialog {...baseProps} />);
    // Not openRollback: an ineligible plan has no rollback button to wait for,
    // which is precisely the behaviour under test.
    const open = await waitFor(() => screen.getByRole('button', { name: /Roll back…/i }));
    fireEvent.click(open);
    await waitFor(() =>
      expect(screen.getByText(/created at its current version/i)).toBeInTheDocument()
    );
    expect(screen.queryByRole('button', { name: /^Roll back to/ })).toBeNull();
  });

  it('warns about extended support cost before allowing the rollback', async () => {
    mockFetch({
      rollback: { needsExtendedPolicy: true, currentPolicy: 'STANDARD' },
    });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await openRollback();
    await waitFor(() => expect(screen.getByText(/This costs money\./i)).toBeInTheDocument());
    expect(screen.getByText(/billed per cluster-hour/i)).toBeInTheDocument();
  });

  it('requires confirming node group replacement before the button enables', async () => {
    mockFetch({
      rollback: { nodeGroupsToReplace: ['ng-old'], currentVersion: '1.35', rollbackTarget: '1.34' },
    });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await openRollback();

    const go = await waitFor(() => screen.getByRole('button', { name: /^Roll back to 1\.34$/i }));
    expect(go).toBeDisabled();
    expect(screen.getByText(/EKS cannot downgrade a node group/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('checkbox'));
    await waitFor(() => expect(go).toBeEnabled());
  });

  it('posts the confirmation flag once checked', async () => {
    const calls = mockFetch({
      rollback: { nodeGroupsToReplace: ['ng-old'], currentVersion: '1.35', rollbackTarget: '1.34' },
    });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await openRollback();
    fireEvent.click(screen.getByRole('checkbox'));
    const go = await waitFor(() => screen.getByRole('button', { name: /^Roll back to 1\.34$/i }));
    fireEvent.click(go);

    await waitFor(() => {
      const post = calls.find((c) => c.method === 'POST' && c.url.includes('/rollback'));
      expect(post).toBeTruthy();
    });
    const post = calls.find((c) => c.method === 'POST' && c.url.includes('/rollback'))!;
    expect(post.body).toEqual({ confirmNodeGroupsReplaced: true });
  });

  it('always says add-ons are not rolled back', async () => {
    mockFetch({});
    render(<ClusterUpgradeDialog {...baseProps} />);
    await openRollback();
    await waitFor(() =>
      expect(screen.getByText(/rolled back/i)).toBeInTheDocument()
    );
  });

  it('surfaces a rollback plan failure with a retry', async () => {
    mockFetch({ failRollback: true });
    render(<ClusterUpgradeDialog {...baseProps} />);
    const button = await waitFor(() => screen.getByRole('button', { name: /Roll back…/i }));
    fireEvent.click(button);
    await waitFor(() => expect(screen.getByRole('button', { name: /Retry/i })).toBeInTheDocument());
  });
});

describe('ClusterUpgradeDialog — component steps', () => {
  it('offers a per-node-group upgrade for a step the backend can execute', async () => {
    mockFetch({
      plan: {
        steps: [
          { kind: 'control_plane', name: 'Control plane', nodegroupName: '', currentVersion: '1.33', targetVersion: '1.34', status: 'available', reason: '' },
          { kind: 'nodegroup', name: 'ng-a', nodegroupName: 'ng-a', currentVersion: '1.33', targetVersion: '1.34', status: 'available', reason: '' },
        ],
      },
    });
    render(<ClusterUpgradeDialog {...baseProps} />);
    const button = await waitFor(() => screen.getByRole('button', { name: /^Upgrade$/i }));
    expect(button).toBeInTheDocument();
    expect(screen.getByText(/ng-a/)).toBeInTheDocument();
  });

  it('shows a launch-template node group with its reason and no button', async () => {
    mockFetch({
      plan: {
        steps: [
          { kind: 'control_plane', name: 'Control plane', nodegroupName: '', currentVersion: '1.33', targetVersion: '1.34', status: 'available', reason: '' },
          { kind: 'nodegroup', name: 'ng-lt', nodegroupName: 'ng-lt', currentVersion: '1.33', targetVersion: '1.34', status: 'not_applicable', reason: 'Deployed with a launch template; update the template version instead.' },
        ],
      },
    });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await waitFor(() => expect(screen.getByText(/launch template/i)).toBeInTheDocument());
    expect(screen.getByText(/Not applicable/i)).toBeInTheDocument();
  });

  it('offers an add-on update', async () => {
    mockFetch({
      plan: {
        steps: [
          { kind: 'control_plane', name: 'Control plane', nodegroupName: '', currentVersion: '1.33', targetVersion: '1.34', status: 'available', reason: '' },
          { kind: 'addon', name: 'vpc-cni', nodegroupName: '', currentVersion: 'v1.18.0', targetVersion: '', status: 'available', reason: 'AWS resolves the latest version compatible with the cluster.' },
        ],
      },
    });
    render(<ClusterUpgradeDialog {...baseProps} />);
    const button = await waitFor(() => screen.getByRole('button', { name: /^Update$/i }));
    expect(button).toBeInTheDocument();
    expect(screen.getByText(/vpc-cni/)).toBeInTheDocument();
  });

  it('posts the add-on name without a conflict mode, leaving the backend default in place', async () => {
    const calls = mockFetch({
      plan: {
        steps: [
          { kind: 'control_plane', name: 'Control plane', nodegroupName: '', currentVersion: '1.33', targetVersion: '1.34', status: 'available', reason: '' },
          { kind: 'addon', name: 'vpc-cni', nodegroupName: '', currentVersion: 'v1.18.0', targetVersion: '', status: 'available', reason: '' },
        ],
      },
    });
    render(<ClusterUpgradeDialog {...baseProps} />);
    const button = await waitFor(() => screen.getByRole('button', { name: /^Update$/i }));
    fireEvent.click(button);
    await waitFor(() => {
      const post = calls.find((c) => c.url.includes('/addons/upgrade'));
      expect(post).toBeTruthy();
    });
    const post = calls.find((c) => c.url.includes('/addons/upgrade'))!;
    expect(post.body).toEqual({ addonName: 'vpc-cni' });
  });
});