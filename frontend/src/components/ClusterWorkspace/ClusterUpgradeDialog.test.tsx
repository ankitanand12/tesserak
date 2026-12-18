import React from 'react';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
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

  /** Open the panel without waiting for the rollback button.
   *
   *  An ineligible plan never renders that button, so `openRollback` would time out
   *  on exactly the plans where the actionable content matters most — the refused
   *  rollback that still offers add-on or node group moves. */
  const openRollbackPanel = async () => {
    const button = await waitFor(() => screen.getByRole('button', { name: /Roll back…/i }));
    fireEvent.click(button);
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

  it('separates the window label from the note it appends', async () => {
    // The backend's notes begin with a space. Stripping leading whitespace on this
    // side removed the only separator and the caption read
    // "Window measured(from the upgrade Tesserak performed)". Seen on the live panel.
    mockFetch({ rollback: { windowNote: ' (from the upgrade Tesserak performed)' } });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await openRollback();

    const caption = await screen.findByText(/from the upgrade Tesserak performed/i);
    expect(caption.textContent).toMatch(/Window measured\s+\(from the upgrade/);
  });

  it('separates the label even when the backend sends no leading space', async () => {
    // The spacing must not depend on the backend remembering to send one.
    mockFetch({ rollback: { windowNote: '(from the upgrade Tesserak performed)' } });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await openRollback();

    const caption = await screen.findByText(/from the upgrade Tesserak performed/i);
    expect(caption.textContent).toMatch(/Window measured\s+\(from the upgrade/);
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

  it('offers to roll the node group back and gates the button on confirming', async () => {
    mockFetch({
      rollback: { nodeGroupsToReplace: ['ng-old'], currentVersion: '1.35', rollbackTarget: '1.34' },
    });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await openRollback();

    const go = await waitFor(() => screen.getByRole('button', { name: /^Roll back to 1\.34$/i }));
    expect(go).toBeDisabled();
    // The instruction is actionable now. It used to read "create a replacement at
    // 1.34", which `CreateNodegroup` does not permit — it only accepts the cluster's
    // own version — so it sent the operator somewhere that does not exist.
    expect(
      screen.getByRole('button', { name: /Roll .ng-old. back to 1\.34/i }),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole('checkbox'));
    await waitFor(() => expect(go).toBeEnabled());
  });

  it('posts the node group downgrade at the rollback target', async () => {
    const calls = mockFetch({
      rollback: { nodeGroupsToReplace: ['ng-old'], currentVersion: '1.35', rollbackTarget: '1.34' },
    });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await openRollback();

    const roll = await waitFor(() =>
      screen.getByRole('button', { name: /Roll .ng-old. back to 1\.34/i }),
    );
    fireEvent.click(roll);

    await waitFor(() => {
      expect(
        calls.find((c) => c.method === 'POST' && c.url.includes('/nodegroups/ng-old/upgrade')),
      ).toBeTruthy();
    });
    const post = calls.find(
      (c) => c.method === 'POST' && c.url.includes('/nodegroups/ng-old/upgrade'),
    )!;
    expect(post.body).toEqual({ targetVersion: '1.34' });
  });

  it('offers to move an incompatible add-on when the rollback is refused', async () => {
    mockFetch({
      rollback: {
        eligible: false,
        reason: 'Add-ons are not rolled back and AWS blocks this rollback.',
        addonsToDowngrade: [
          { name: 'kube-proxy', currentVersion: 'v1.37.0-eksbuild.48', targetVersion: 'v1.36.0-eksbuild.74' },
        ],
      },
    });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await openRollbackPanel();

    // The refusal and the way out render together. Showing only the reason left the
    // operator with a dead end and no indication of which add-on to move.
    expect(await screen.findByText(/Add-ons are not rolled back/i)).toBeInTheDocument();
    expect(
      screen.getByRole('button', { name: /Move .kube-proxy./ }),
    ).toBeInTheDocument();
  });

  it('posts the add-on move with an explicit version', async () => {
    const calls = mockFetch({
      rollback: {
        eligible: false,
        reason: 'blocked',
        addonsToDowngrade: [
          { name: 'kube-proxy', currentVersion: 'v1.37.0-eksbuild.48', targetVersion: 'v1.36.0-eksbuild.74' },
        ],
      },
    });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await openRollbackPanel();

    const move = await waitFor(() => screen.getByRole('button', { name: /Move .kube-proxy./ }));
    fireEvent.click(move);

    await waitFor(() => {
      expect(calls.find((c) => c.method === 'POST' && c.url.includes('/addons/upgrade'))).toBeTruthy();
    });
    const post = calls.find((c) => c.method === 'POST' && c.url.includes('/addons/upgrade'))!;
    // The version is named explicitly. Letting the endpoint resolve "newest
    // compatible" would pick a 1.37 build and leave the insight failing.
    expect(post.body).toEqual({
      addonName: 'kube-proxy',
      addonVersion: 'v1.36.0-eksbuild.74',
    });
    // After AWS accepts the move, the button stays disabled as in-progress rather
    // than immediately refetching a stale pre-action plan with a live button.
    const inFlightBtn = await screen.findByRole('button', { name: /Moving .kube-proxy. \(in progress\)/i });
    expect(inFlightBtn).toBeDisabled();
    expect(calls.filter((c) => c.url.includes('/rollback-plan'))).toHaveLength(1);
  });

  it('polls the rollback plan after an add-on move and unlocks once AWS settles', async () => {
    jest.useFakeTimers();
    try {
      let rollbackReads = 0;
      global.fetch = jest.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method || 'GET').toUpperCase();
        if (url.includes('/upgrade-plan')) {
          return respond(plan());
        }
        if (url.includes('/rollback-plan')) {
          rollbackReads += 1;
          const body = rollbackReads === 1
            ? {
                clusterName: 'prod-eks',
                region: 'us-east-1',
                clusterStatus: 'ACTIVE',
                currentVersion: '1.37',
                rollbackTarget: '1.36',
                eligible: false,
                reason: 'Move kube-proxy first.',
                nodeGroupsToReplace: [],
                addonsToDowngrade: [
                  { name: 'kube-proxy', currentVersion: 'v1.37.0-eksbuild.48', targetVersion: 'v1.36.0-eksbuild.74' },
                ],
                needsExtendedPolicy: false,
                currentPolicy: 'STANDARD',
              }
            : {
                clusterName: 'prod-eks',
                region: 'us-east-1',
                clusterStatus: 'ACTIVE',
                currentVersion: '1.37',
                rollbackTarget: '1.36',
                eligible: true,
                reason: '',
                nodeGroupsToReplace: [],
                addonsToDowngrade: [],
                needsExtendedPolicy: false,
                currentPolicy: 'STANDARD',
              };
          return respond(body);
        }
        if (method === 'POST' && url.includes('/addons/upgrade')) {
          return respond({ updateId: 'upd-1', status: 'InProgress' });
        }
        return respond({});
      });

      render(<ClusterUpgradeDialog {...baseProps} />);
      await openRollbackPanel();

      const move = await waitFor(() => screen.getByRole('button', { name: /Move .kube-proxy./ }));
      fireEvent.click(move);

      expect(
        await screen.findByRole('button', { name: /Moving .kube-proxy. \(in progress\)/i }),
      ).toBeDisabled();
      expect(rollbackReads).toBe(1);

      await act(async () => {
        jest.advanceTimersByTime(5000);
      });

      expect(await screen.findByRole('button', { name: /^Roll back to 1\.36$/i })).toBeEnabled();
      expect(rollbackReads).toBe(2);
    } finally {
      jest.useRealTimers();
    }
  });

  it('shows a node group rollback as in progress when the backend reports it updating', async () => {
    mockFetch({
      rollback: {
        nodeGroupsToReplace: ['ng-old'],
        nodeGroupsInProgress: ['ng-old'],
        currentVersion: '1.35',
        rollbackTarget: '1.34',
      },
    });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await openRollback();

    const btn = await screen.findByRole('button', { name: /Rolling .ng-old. back \(in progress\)/i });
    expect(btn).toBeDisabled();
  });

  it('names a stuck add-on without offering a button', async () => {
    mockFetch({
      rollback: {
        eligible: false,
        reason: 'blocked',
        addonsToDowngrade: [
          { name: 'kube-proxy', currentVersion: 'v1.37.0-eksbuild.48', targetVersion: '' },
        ],
      },
    });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await openRollbackPanel();

    // An empty target means no build satisfies both the target and the cluster's
    // current version, so there is nothing to click. Saying so beats rendering a
    // button that the backend would reject.
    expect(await waitFor(() => screen.getByText(/cannot be moved first/i))).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Move .kube-proxy./ })).toBeNull();
  });

  it('offers a single enabled Cancel to close the dialog and Back to return to the upgrade view', async () => {
    mockFetch({ rollback: { eligible: false, reason: 'The last in-place upgrade was 9 days ago.' } });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await openRollbackPanel();

    // Only one Cancel button should appear (in the dialog footer) and it must close
    // the dialog directly, while Back inside RollbackPanel returns to the upgrade view.
    const back = await screen.findByRole('button', { name: /^Back$/i });
    expect(back).toBeEnabled();
    const cancels = screen.getAllByRole('button', { name: /^Cancel$/i });
    expect(cancels).toHaveLength(1);
    expect(cancels[0]).toBeEnabled();

    fireEvent.click(back);
    expect(await screen.findByText(/What this covers/i)).toBeInTheDocument();
    expect(baseProps.onClose).not.toHaveBeenCalled();

    await openRollbackPanel();
    await screen.findByRole('button', { name: /^Back$/i });
    fireEvent.click(screen.getByRole('button', { name: /^Cancel$/i }));
    expect(baseProps.onClose).toHaveBeenCalledTimes(1);
  });

  it('renders an older backend that sends no addonsToDowngrade', async () => {
    mockFetch({ rollback: { eligible: true } });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await openRollback();

    await waitFor(() => expect(screen.getByRole('button', { name: /^Roll back to 1\.34$/i })).toBeInTheDocument());
    expect(screen.queryByText(/cannot be moved first/i)).toBeNull();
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

  it('shows progress and polls after a rollback starts, not only an upgrade', async () => {
    // The rollback result used to go straight to the page, which closes the dialog —
    // so pressing the button that starts a multi-minute recovery operation made the
    // dialog vanish with no way to see whether it ran. It now feeds the same progress
    // view and poll the upgrade path already had.
    const calls = mockFetch({});
    render(<ClusterUpgradeDialog {...baseProps} />);
    await openRollback();
    fireEvent.click(screen.getByRole('button', { name: /^Roll back to 1\.34$/i }));

    await waitFor(() =>
      expect(screen.getByText(/AWS is rolling back to 1\.34/i)).toBeInTheDocument()
    );
    await waitFor(() =>
      expect(calls.some((c) => c.url.includes('/upgrade-status') && c.url.includes('update_id=rb-1'))).toBe(true)
    );
  });

  it('names the rollback direction rather than calling it an upgrade', async () => {
    mockFetch({});
    render(<ClusterUpgradeDialog {...baseProps} />);
    await openRollback();
    fireEvent.click(screen.getByRole('button', { name: /^Roll back to 1\.34$/i }));

    await waitFor(() => expect(screen.getByRole('heading', { name: /Rollback in progress/i })).toBeInTheDocument());
    // The upgrade path must keep its own wording; a shared view that always says
    // "upgrade" would misreport a rollback as forward progress.
    expect(screen.queryByText(/AWS is upgrading/i)).toBeNull();
  });

  it('keeps saying upgrade for a control plane upgrade', async () => {
    mockFetch({});
    render(<ClusterUpgradeDialog {...baseProps} />);
    fireEvent.click(await waitFor(() => screen.getByRole('button', { name: /Upgrade to 1\.34/i })));

    await waitFor(() => expect(screen.getByRole('heading', { name: /Upgrade in progress/i })).toBeInTheDocument());
    expect(screen.queryByText(/Rollback in progress/i)).toBeNull();
  });

  it('tells a rollback operator add-ons stay where they are', async () => {
    // The trailing note only renders at a terminal status, so the poll has to answer
    // Successful rather than the default InProgress.
    mockFetch({ statusBody: { update: { status: 'Successful' } } });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await openRollback();
    fireEvent.click(screen.getByRole('button', { name: /^Roll back to 1\.34$/i }));

    await waitFor(() => expect(screen.getByText(/Add-ons are never rolled back/i)).toBeInTheDocument());
    // The upgrade note advises bringing node groups *up* to the target, which inverts
    // when the target is a lower version.
    expect(screen.queryByText(/Bring each node group up to/i)).toBeNull();
  });

  it('leaves an enabled Close behind after a rollback completes', async () => {
    // `rollbackOpen` stays true once the panel has started a rollback, and the footer
    // button used to be disabled on it alone — so the result view offered no enabled
    // way out. Gate it on the panel actually being on screen instead.
    mockFetch({ statusBody: { update: { status: 'Successful' } } });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await openRollback();
    fireEvent.click(screen.getByRole('button', { name: /^Roll back to 1\.34$/i }));

    // `waitFor` retries on a thrown assertion, not on a returned undefined, so the
    // enabled-button check has to be an expect inside it rather than a value returned
    // out of it — otherwise this resolves immediately against the disabled button and
    // fails without ever giving the result view time to render.
    const enabledClose = () =>
      screen.getAllByRole('button', { name: /^Close$/i })
        .find((b) => !(b as HTMLButtonElement).disabled) as HTMLButtonElement | undefined;

    await waitFor(() => expect(enabledClose()).toBeDefined());
    fireEvent.click(enabledClose()!);
    expect(baseProps.onClose).toHaveBeenCalled();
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

  it('counts a blocked node group separately from one that can be upgraded', async () => {
    mockFetch({
      plan: {
        steps: [
          { kind: 'control_plane', name: 'Control plane', nodegroupName: '', currentVersion: '1.33', targetVersion: '1.34', status: 'available', reason: '' },
          { kind: 'nodegroup', name: 'ng-a', nodegroupName: 'ng-a', currentVersion: '1.33', targetVersion: '1.34', status: 'available', reason: '' },
          { kind: 'nodegroup', name: 'ng-lt', nodegroupName: 'ng-lt', currentVersion: '1.33', targetVersion: '1.34', status: 'not_applicable', reason: 'Deployed with a launch template; update the template version instead.' },
        ],
      },
    });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await waitFor(() => expect(screen.getByText(/cannot be moved from here/i)).toBeInTheDocument());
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

/** The state a cluster sits in from the moment its control plane upgrade succeeds
 *  until its node groups catch up. The backend used to answer this with an empty
 *  plan, and every entry point to the dialog was gated on the control plane being
 *  behind, so the remaining steps were unreachable. */
const postControlPlanePlan = {
  currentVersion: '1.37',
  latestVersion: '1.37',
  upgradeAvailable: true,
  steps: [
    { kind: 'nodegroup', name: 'tesserak-ng', nodegroupName: 'tesserak-ng', currentVersion: '1.36', targetVersion: '1.37', status: 'available', reason: '' },
    { kind: 'addon', name: 'aws-ebs-csi-driver', nodegroupName: '', currentVersion: 'v1.25.0-eksbuild.1', targetVersion: 'v1.31.0-eksbuild.1', status: 'available', reason: '' },
  ],
  unavailableReason: '',
};

describe('ClusterUpgradeDialog — after the control plane is done', () => {
  it('offers the node group upgrade when the control plane is already current', async () => {
    mockFetch({ plan: postControlPlanePlan });
    render(<ClusterUpgradeDialog {...baseProps} />);
    const button = await waitFor(() => screen.getByRole('button', { name: /^Upgrade$/i }));
    expect(button).toBeInTheDocument();
    expect(screen.getByText(/tesserak-ng/)).toBeInTheDocument();
  });

  it('offers the add-on update when the control plane is already current', async () => {
    mockFetch({ plan: postControlPlanePlan });
    render(<ClusterUpgradeDialog {...baseProps} />);
    const button = await waitFor(() => screen.getByRole('button', { name: /^Update$/i }));
    expect(button).toBeInTheDocument();
  });

  it('does not describe a move the control plane is not going to make', async () => {
    mockFetch({ plan: postControlPlanePlan });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await waitFor(() => expect(screen.getByText(/tesserak-ng/)).toBeInTheDocument());
    // There is no control plane step, so naming a target for one is a lie, and
    // posting it would be refused: the backend rejects a target no newer than the
    // cluster's current version.
    expect(screen.queryByText(/This moves the control plane/i)).not.toBeInTheDocument();
    expect(screen.getByText(/already on/i)).toBeInTheDocument();
  });

  it('hides the control plane confirm button when there is no control plane step', async () => {
    mockFetch({ plan: postControlPlanePlan });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await waitFor(() => expect(screen.getByRole('button', { name: /^Upgrade$/i })).toBeInTheDocument());
    expect(screen.queryByRole('button', { name: /^Upgrade to /i })).not.toBeInTheDocument();
  });

  it('shows blocked steps rather than only the reason there is no work', async () => {
    mockFetch({
      plan: {
        currentVersion: '1.37',
        latestVersion: '1.37',
        upgradeAvailable: false,
        steps: [
          { kind: 'nodegroup', name: 'ng-lt', nodegroupName: 'ng-lt', currentVersion: '1.36', targetVersion: '1.37', status: 'not_applicable', reason: 'Deployed with a launch template; update the template’s version instead.' },
        ],
        unavailableReason: '',
      },
    });
    render(<ClusterUpgradeDialog {...baseProps} />);
    // The group IS behind and cannot move this way. Saying only "no upgrades are
    // available" hides the one thing the operator needs to act on.
    await waitFor(() => expect(screen.getByText(/launch template/i)).toBeInTheDocument());
    expect(screen.queryByText(/cannot be upgraded/i)).not.toBeInTheDocument();
  });

  it('calls a fully current cluster current rather than un-upgradable', async () => {
    mockFetch({
      plan: {
        currentVersion: '1.37',
        latestVersion: '1.37',
        upgradeAvailable: false,
        steps: [],
        unavailableReason: '',
      },
    });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await waitFor(() => expect(screen.getByRole('button', { name: /Check rollback eligibility/i })).toBeInTheDocument());
    expect(screen.getByText(/No upgrades are available/i)).toBeInTheDocument();
    expect(screen.queryByText(/cannot be upgraded/i)).not.toBeInTheDocument();
  });

  it('posts the node group upgrade for a post-control-plane plan', async () => {
    const calls = mockFetch({ plan: postControlPlanePlan });
    render(<ClusterUpgradeDialog {...baseProps} />);
    const button = await waitFor(() => screen.getByRole('button', { name: /^Upgrade$/i }));
    fireEvent.click(button);
    await waitFor(() => {
      expect(calls.find((c) => c.url.includes('/nodegroups/tesserak-ng'))).toBeTruthy();
    });
  });

  it('tells the operator to use the row buttons when there is no control plane hop', async () => {
    mockFetch({ plan: postControlPlanePlan });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await waitFor(() => expect(screen.getByText(/tesserak-ng/)).toBeInTheDocument());
    // "once the control plane is back to ACTIVE" is meaningless here: it is
    // already current and was never part of this plan.
    expect(screen.queryByText(/back to ACTIVE/i)).not.toBeInTheDocument();
    expect(screen.getByText(/Use Upgrade on each row/i)).toBeInTheDocument();
  });

  it('shows post-hop add-on notice only when control plane work is present', async () => {
    const caption = 'Add-on updates for 1.34 will appear after the control plane upgrade finishes.';
    mockFetch({});
    const { unmount } = render(<ClusterUpgradeDialog {...baseProps} />);
    await waitFor(() => expect(screen.getByText(caption)).toBeInTheDocument());
    unmount();

    mockFetch({ plan: postControlPlanePlan });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await waitFor(() => expect(screen.getByText(/tesserak-ng/)).toBeInTheDocument());
    expect(
      screen.queryByText(/Add-on updates for .* will appear after the control plane upgrade finishes\./i),
    ).toBeNull();
  });
});

describe('ClusterUpgradeDialog — unreadable reads', () => {
  /** A category read that was refused and a category that is genuinely empty produce
   *  an identical step list. The backend sends `warnings` so the two can be told
   *  apart; without it the operator reads a hole in the plan as a clean bill of
   *  health, which is the same class of wrong answer as a stale version. */
  it('shows a denied read rather than presenting an empty list as nothing to do', async () => {
    mockFetch({
      plan: {
        currentVersion: '1.35',
        latestVersion: '1.35',
        upgradeAvailable: false,
        steps: [],
        unavailableReason: 'Some of this cluster could not be read, so the plan is incomplete. See the warnings below.',
        warnings: ['Could not list add-ons: eks:ListAddons denied'],
      },
    });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await waitFor(() => expect(screen.getByText(/Could not list add-ons/)).toBeInTheDocument());
    const alerts = screen.getAllByRole('alert').map((a) => a.textContent || '');
    // The reason and the warning are separate alerts; what matters is that both the
    // "incomplete" caveat and the specific denied read reach the screen.
    expect(alerts.some((a) => /incomplete/i.test(a))).toBe(true);
    expect(alerts.some((a) => /Could not list add-ons/.test(a))).toBe(true);
  });

  it('names the add-on that could not be read', async () => {
    mockFetch({
      plan: {
        steps: [
          { kind: 'control_plane', name: 'Control plane', nodegroupName: '', currentVersion: '1.35', targetVersion: '1.36', status: 'available', reason: '' },
        ],
        unavailableReason: '',
        warnings: ['Could not read 1 add-on(s): coredns. They are not in the list below.'],
      },
    });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await waitFor(() => expect(screen.getByText(/coredns/)).toBeInTheDocument());
  });

  it('shows nothing when every read succeeded', async () => {
    mockFetch({ plan: postControlPlanePlan });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await waitFor(() => expect(screen.getByRole('button', { name: /^Upgrade$/i })).toBeInTheDocument());
    const alerts = screen.queryAllByRole('alert');
    expect(alerts.some((a) => /could not/i.test(a.textContent || ''))).toBe(false);
  });

  it('treats a plan with no warnings field as clean rather than as an error', async () => {
    // An older backend sends no `warnings` key at all. Absence must not render a
    // warning, and must not crash.
    mockFetch({ plan: { ...postControlPlanePlan, warnings: undefined } });
    render(<ClusterUpgradeDialog {...baseProps} />);
    await waitFor(() => expect(screen.getByRole('button', { name: /^Upgrade$/i })).toBeInTheDocument());
  });
});