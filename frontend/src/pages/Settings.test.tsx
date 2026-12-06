import React from 'react';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { TesserakAuthProvider } from '../auth/AuthContext';
import { Settings } from './Settings';
import { clearSwrCache, setActiveSwrOrgId } from '../utils/swrCache';

jest.setTimeout(90000);

jest.mock('@auth0/auth0-react', () => ({
  Auth0Provider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  useAuth0: () => ({
    isLoading: false,
    isAuthenticated: false,
    user: undefined,
    error: undefined,
    loginWithRedirect: jest.fn(),
    logout: jest.fn(),
    getAccessTokenSilently: jest.fn(),
  }),
}));

jest.mock(
  'react-router-dom',
  () => ({
    useNavigate: () => jest.fn(),
  }),
  { virtual: true }
);

const ORG_ID = 'org-acme-1';

interface MockRbacState {
  orgs: any[];
  members: any[];
  invites: any[];
  pendingInvites: any[];
  groups: any[];
  policies: any[];
  bindings: any[];
  calls: Array<{ method: string; url: string; body?: any }>;
}

const createMockFetch = (state: MockRbacState) =>
  jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const rawUrl = typeof input === 'string' ? input : input.toString();
    const url = rawUrl.replace(/^https?:\/\/[^/]+/, '');
    const method = (init?.method || 'GET').toUpperCase();
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    state.calls.push({ method, url, body });

    if (url === '/api/auth/status') {
      return {
        ok: true,
        json: async () => ({ mode: 'local', auth0Configured: false, database: 'postgresql' }),
      } as Response;
    }

    if (url === '/api/orgs' && method === 'GET') {
      return {
        ok: true,
        json: async () => ({ activeOrgId: state.orgs[0]?.id || ORG_ID, orgs: state.orgs }),
      } as Response;
    }

    if (url === `/api/orgs/${ORG_ID}` && method === 'PATCH') {
      state.orgs[0] = { ...state.orgs[0], ...body };
      return { ok: true, json: async () => state.orgs[0] } as Response;
    }

    if (url === `/api/orgs/${ORG_ID}/access/me` && method === 'GET') {
      return {
        ok: true,
        json: async () => ({
          orgId: ORG_ID,
          userEmail: 'owner@tesserak.dev',
          baseRole: 'owner',
          groupIds: [],
          groupNames: [],
          groups: [],
          platformScopes: ['*'],
          denyPlatformScopes: [],
          allowRules: [],
          denyRules: [],
          policyFingerprint: 'fp-owner-abc123',
          isClusterAdmin: true,
        }),
      } as Response;
    }

    if (url === '/api/orgs/invites/pending' && method === 'GET') {
      return {
        ok: true,
        json: async () => ({ invites: state.pendingInvites }),
      } as Response;
    }

    if (url === '/api/orgs/invites/accept' && method === 'POST') {
      const targetId = body?.inviteId || 'pending-1';
      const accepted = state.pendingInvites.find((i) => i.id === targetId);
      state.pendingInvites = state.pendingInvites.filter((i) => i.id !== targetId);
      if (accepted && !state.orgs.some((o) => o.id === accepted.orgId)) {
        state.orgs.push({
          id: accepted.orgId,
          slug: accepted.orgSlug || 'partner-org',
          name: accepted.orgName || 'Partner Org',
          accountType: 'organization',
          baseRole: accepted.baseRole || 'operator',
          isPersonal: false,
        });
      }
      return {
        ok: true,
        json: async () => ({
          status: 'accepted',
          orgId: accepted?.orgId || 'org-partner-2',
          orgName: accepted?.orgName || 'Partner Org',
          baseRole: accepted?.baseRole || 'operator',
        }),
      } as Response;
    }

    if (url === `/api/orgs/${ORG_ID}/members` && method === 'GET') {
      return { ok: true, json: async () => ({ members: state.members }) } as Response;
    }

    if (url.startsWith(`/api/orgs/${ORG_ID}/members/`) && method === 'PATCH') {
      const email = decodeURIComponent(url.split('/').pop() || '');
      state.members = state.members.map((m) =>
        m.userEmail === email ? { ...m, baseRole: body.baseRole } : m
      );
      const updated = state.members.find((m) => m.userEmail === email);
      return { ok: true, json: async () => updated || {} } as Response;
    }

    if (url.startsWith(`/api/orgs/${ORG_ID}/members/`) && method === 'DELETE') {
      const email = decodeURIComponent(url.split('/').pop() || '');
      state.members = state.members.filter((m) => m.userEmail !== email);
      return { ok: true, json: async () => ({ status: 'deleted', userEmail: email }) } as Response;
    }

    if (url === `/api/orgs/${ORG_ID}/invites` && method === 'GET') {
      return { ok: true, json: async () => ({ invites: state.invites }) } as Response;
    }

    if (url === `/api/orgs/${ORG_ID}/invites` && method === 'POST') {
      const created = {
        id: `inv-${state.invites.length + 1}`,
        orgId: ORG_ID,
        email: body.email,
        baseRole: body.baseRole,
        groupIds: body.groupIds || [],
        status: 'pending',
        invitedBy: 'owner@tesserak.dev',
      };
      state.invites.push(created);
      return {
        ok: true,
        status: 201,
        json: async () => ({ invite: created, token: 'tok-plain-123' }),
      } as Response;
    }

    if (url.startsWith(`/api/orgs/${ORG_ID}/invites/`) && method === 'DELETE') {
      const id = decodeURIComponent(url.split('/').pop() || '');
      state.invites = state.invites.filter((i) => i.id !== id);
      return { ok: true, json: async () => ({ status: 'revoked', id }) } as Response;
    }

    if (url === `/api/orgs/${ORG_ID}/groups` && method === 'GET') {
      return { ok: true, json: async () => ({ groups: state.groups }) } as Response;
    }

    if (url === `/api/orgs/${ORG_ID}/groups` && method === 'POST') {
      const created = {
        id: `grp-${state.groups.length + 1}`,
        orgId: ORG_ID,
        name: body.name,
        description: body.description || '',
        members: body.members || [],
      };
      state.groups.push(created);
      return { ok: true, status: 201, json: async () => created } as Response;
    }

    if (url.endsWith('/members') && url.includes(`/api/orgs/${ORG_ID}/groups/`) && method === 'PUT') {
      const parts = url.split('/');
      const groupId = decodeURIComponent(parts[parts.length - 2]);
      state.groups = state.groups.map((g) =>
        g.id === groupId ? { ...g, members: body.members || [] } : g
      );
      const updated = state.groups.find((g) => g.id === groupId);
      return { ok: true, json: async () => updated || {} } as Response;
    }

    if (url.startsWith(`/api/orgs/${ORG_ID}/groups/`) && method === 'DELETE') {
      const id = decodeURIComponent(url.split('/').pop() || '');
      state.groups = state.groups.filter((g) => g.id !== id);
      return { ok: true, json: async () => ({ status: 'deleted', id }) } as Response;
    }

    if (url === `/api/orgs/${ORG_ID}/policies` && method === 'GET') {
      return { ok: true, json: async () => ({ policies: state.policies }) } as Response;
    }

    if (url === `/api/orgs/${ORG_ID}/policies` && method === 'POST') {
      const created = {
        id: `pol-${state.policies.length + 1}`,
        orgId: ORG_ID,
        name: body.name,
        description: body.description || '',
        rules: body.rules || [],
      };
      state.policies.push(created);
      return { ok: true, status: 201, json: async () => created } as Response;
    }

    if (url.startsWith(`/api/orgs/${ORG_ID}/policies/`) && method === 'DELETE') {
      const id = decodeURIComponent(url.split('/').pop() || '');
      state.policies = state.policies.filter((p) => p.id !== id);
      return { ok: true, json: async () => ({ status: 'deleted', id }) } as Response;
    }

    if (url === `/api/orgs/${ORG_ID}/policy-bindings` && method === 'GET') {
      return { ok: true, json: async () => ({ bindings: state.bindings }) } as Response;
    }

    if (url === `/api/orgs/${ORG_ID}/policy-bindings` && method === 'POST') {
      const pol = state.policies.find((p) => p.id === body.policyId);
      const created = {
        id: `bind-${state.bindings.length + 1}`,
        orgId: ORG_ID,
        policyId: body.policyId,
        policyName: pol?.name,
        subjectType: body.subjectType,
        subjectId: body.subjectId,
      };
      state.bindings.push(created);
      return { ok: true, status: 201, json: async () => created } as Response;
    }

    if (url.startsWith(`/api/orgs/${ORG_ID}/policy-bindings/`) && method === 'DELETE') {
      const id = decodeURIComponent(url.split('/').pop() || '');
      state.bindings = state.bindings.filter((b) => b.id !== id);
      return { ok: true, json: async () => ({ status: 'deleted', id }) } as Response;
    }

    if (url.startsWith(`/api/orgs/${ORG_ID}/access/preview`) && method === 'GET') {
      const emailMatch = url.match(/userEmail=([^&]+)/);
      const targetEmail = emailMatch ? decodeURIComponent(emailMatch[1]) : 'dev@tesserak.dev';
      return {
        ok: true,
        json: async () => ({
          orgId: ORG_ID,
          userEmail: targetEmail,
          baseRole: 'custom',
          groupIds: ['grp-1'],
          groupNames: ['payments-oncall'],
          groups: [{ id: 'grp-1', name: 'payments-oncall' }],
          platformScopes: ['clusters:read'],
          denyPlatformScopes: ['org:delete'],
          allowRules: [
            {
              effect: 'allow',
              clusters: ['prod-eks'],
              namespaces: ['payments'],
              k8sResources: ['pods', 'pods/log', 'pods/exec'],
              actions: ['view', 'logs', 'exec'],
              platformScopes: ['clusters:read'],
            },
          ],
          denyRules: [
            {
              effect: 'deny',
              clusters: ['*'],
              namespaces: ['kube-system'],
              k8sResources: ['secrets'],
              actions: ['*'],
              platformScopes: [],
            },
          ],
          policyFingerprint: 'sha256-deadbeef9988',
          isClusterAdmin: false,
        }),
      } as Response;
    }

    if (url === `/api/orgs/${ORG_ID}/export` && method === 'POST') {
      return {
        ok: true,
        json: async () => ({
          schemaVersion: 'tesserak.org.bundle/v1',
          organization: { slug: 'acme-cloud', name: 'Acme Cloud', accountType: 'organization' },
          data: {},
        }),
      } as Response;
    }

    return { ok: true, json: async () => ({}) } as Response;
  });

const seedState = (): MockRbacState => ({
  orgs: [
    {
      id: ORG_ID,
      slug: 'acme-cloud',
      name: 'Acme Cloud',
      accountType: 'organization',
      baseRole: 'owner',
      isPersonal: false,
    },
    {
      id: 'org-personal-1',
      slug: 'owner-personal',
      name: 'Personal Workspace',
      accountType: 'personal',
      baseRole: 'owner',
      isPersonal: true,
    },
  ],
  members: [
    {
      orgId: ORG_ID,
      userEmail: 'owner@tesserak.dev',
      baseRole: 'owner',
      groupIds: [],
      groupNames: [],
    },
    {
      orgId: ORG_ID,
      userEmail: 'dev@tesserak.dev',
      baseRole: 'viewer',
      groupIds: ['grp-1'],
      groupNames: ['payments-oncall'],
    },
  ],
  invites: [
    {
      id: 'inv-existing-1',
      orgId: ORG_ID,
      email: 'pending-out@tesserak.dev',
      baseRole: 'operator',
      groupIds: ['grp-1'],
      status: 'pending',
    },
  ],
  pendingInvites: [
    {
      id: 'pending-in-1',
      orgId: 'org-partner-2',
      orgName: 'Partner Cloud',
      orgSlug: 'partner-cloud',
      email: 'owner@tesserak.dev',
      baseRole: 'operator',
      invitedBy: 'lead@partner.io',
    },
  ],
  groups: [
    {
      id: 'grp-1',
      orgId: ORG_ID,
      name: 'payments-oncall',
      description: 'Payments namespace SREs',
      members: ['dev@tesserak.dev'],
    },
  ],
  policies: [
    {
      id: 'pol-existing-1',
      orgId: ORG_ID,
      name: 'readonly-pods',
      description: 'Allow viewing pods',
      rules: [
        {
          effect: 'allow',
          clusters: ['*'],
          namespaces: ['default'],
          k8sResources: ['pods'],
          actions: ['view'],
          platformScopes: ['clusters:read'],
        },
      ],
    },
  ],
  bindings: [],
  calls: [],
});

const renderSettings = (state: MockRbacState) => {
  localStorage.setItem('currentUser', 'owner@tesserak.dev');
  localStorage.setItem('tesserakSessionToken', 'tesserak.owner.sig');
  localStorage.setItem('tesserak_active_org_id', ORG_ID);
  global.fetch = createMockFetch(state) as any;

  return render(
    <TesserakAuthProvider>
      <Settings />
    </TesserakAuthProvider>
  );
};

const ORIGINAL_FETCH = global.fetch;

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  clearSwrCache();
  setActiveSwrOrgId('default');
});

afterEach(() => {
  cleanup();
  global.fetch = ORIGINAL_FETCH;
  jest.restoreAllMocks();
});

test('renders all 6 RBAC and Workspace tabs inside Settings', async () => {
  const state = seedState();
  renderSettings(state);

  await waitFor(() => {
    expect(screen.getByRole('tab', { name: /General & Auth0/i })).toBeInTheDocument();
  });
  expect(screen.getByRole('tab', { name: /Members & Invites/i })).toBeInTheDocument();
  expect(screen.getByRole('tab', { name: /^Groups$/i })).toBeInTheDocument();
  expect(screen.getByRole('tab', { name: /Custom Policies/i })).toBeInTheDocument();
  expect(screen.getByRole('tab', { name: /Effective Access Preview/i })).toBeInTheDocument();
  expect(screen.getByRole('tab', { name: /Workspace & Backup/i })).toBeInTheDocument();
});

test('supports Members & Invites: invite creation, role update, ConfirmDeleteDialog removal, and accepting pending invite', async () => {
  const state = seedState();
  renderSettings(state);

  await waitFor(() => {
    expect(screen.getByRole('tab', { name: /Members & Invites \(1\)/i })).toBeInTheDocument();
  });

  fireEvent.click(screen.getByRole('tab', { name: /Members & Invites/i }));

  await waitFor(() => {
    expect(screen.getByText('dev@tesserak.dev')).toBeInTheDocument();
    expect(screen.getByText('Partner Cloud')).toBeInTheDocument();
  });

  // Accept incoming invite
  fireEvent.click(screen.getByRole('button', { name: /Accept Invite/i }));
  await waitFor(() => {
    expect(state.calls.some((c) => c.url === '/api/orgs/invites/accept' && c.method === 'POST')).toBe(
      true
    );
    expect(screen.getByText(/Joined Partner Cloud as operator/i)).toBeInTheDocument();
  });

  // Invite a teammate
  fireEvent.change(screen.getByLabelText(/Teammate Email/i), {
    target: { value: 'sre@acme.io' },
  });
  fireEvent.click(screen.getByRole('button', { name: /Send Invite/i }));

  await waitFor(() => {
    expect(
      state.calls.some(
        (c) =>
          c.url === `/api/orgs/${ORG_ID}/invites` &&
          c.method === 'POST' &&
          c.body?.email === 'sre@acme.io' &&
          c.body?.baseRole === 'operator'
      )
    ).toBe(true);
    expect(screen.getByText('tok-plain-123')).toBeInTheDocument();
  });

  // Update member base role
  const devRoleSelect = screen.getByLabelText('Role for dev@tesserak.dev');
  const devSelectBtn = within(devRoleSelect).getByRole('combobox');
  fireEvent.mouseDown(devSelectBtn);
  fireEvent.click(await screen.findByRole('option', { name: 'operator' }));

  await waitFor(() => {
    expect(
      state.calls.some(
        (c) =>
          c.url === `/api/orgs/${ORG_ID}/members/dev%40tesserak.dev` &&
          c.method === 'PATCH' &&
          c.body?.baseRole === 'operator'
      )
    ).toBe(true);
  });

  // Remove member guarded by ConfirmDeleteDialog
  fireEvent.click(screen.getByRole('button', { name: 'Remove member dev@tesserak.dev' }));
  expect(screen.getByText(/Remove Organization Member/i)).toBeInTheDocument();
  expect(
    state.calls.some(
      (c) => c.url === `/api/orgs/${ORG_ID}/members/dev%40tesserak.dev` && c.method === 'DELETE'
    )
  ).toBe(false);

  fireEvent.click(screen.getByRole('button', { name: /^Remove Member$/i }));
  await waitFor(() => {
    expect(
      state.calls.some(
        (c) => c.url === `/api/orgs/${ORG_ID}/members/dev%40tesserak.dev` && c.method === 'DELETE'
      )
    ).toBe(true);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  // Revoke outgoing invite guarded by ConfirmDeleteDialog
  fireEvent.click(screen.getByRole('button', { name: 'Revoke invite pending-out@tesserak.dev' }));
  expect(screen.getByText(/Revoke Organization Invite/i)).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: /^Revoke Invite$/i }));
  await waitFor(() => {
    expect(
      state.calls.some(
        (c) => c.url === `/api/orgs/${ORG_ID}/invites/inv-existing-1` && c.method === 'DELETE'
      )
    ).toBe(true);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });
});

test('supports Groups: create group, assign members, and delete via ConfirmDeleteDialog', async () => {
  const state = seedState();
  renderSettings(state);

  await waitFor(() => {
    expect(screen.getByRole('tab', { name: /^Groups$/i })).toBeInTheDocument();
  });
  fireEvent.click(screen.getByRole('tab', { name: /^Groups$/i }));

  await waitFor(() => {
    expect(screen.getByText('payments-oncall')).toBeInTheDocument();
  });

  // Create group
  fireEvent.change(screen.getByLabelText(/Group Name/i), {
    target: { value: 'platform-admins' },
  });
  fireEvent.change(screen.getByLabelText(/Group Description/i), {
    target: { value: 'Core EKS team' },
  });
  fireEvent.click(screen.getByRole('button', { name: /Create Group/i }));

  await waitFor(() => {
    expect(
      state.calls.some(
        (c) =>
          c.url === `/api/orgs/${ORG_ID}/groups` &&
          c.method === 'POST' &&
          c.body?.name === 'platform-admins'
      )
    ).toBe(true);
    expect(screen.getByText('platform-admins')).toBeInTheDocument();
  });

  // Assign members to payments-oncall
  const manageBtns = screen.getAllByRole('button', { name: /Manage Members/i });
  fireEvent.click(manageBtns[0]);
  fireEvent.change(screen.getByLabelText(/Add member email/i), {
    target: { value: 'alice@acme.io' },
  });
  fireEvent.click(screen.getByRole('button', { name: /^Add$/i }));
  fireEvent.click(screen.getByRole('button', { name: /Save Group Members/i }));

  await waitFor(() => {
    expect(
      state.calls.some(
        (c) =>
          c.url === `/api/orgs/${ORG_ID}/groups/grp-1/members` &&
          c.method === 'PUT' &&
          c.body?.members?.includes('alice@acme.io')
      )
    ).toBe(true);
  });

  // Delete group via ConfirmDeleteDialog
  fireEvent.click(screen.getByRole('button', { name: 'Delete group payments-oncall' }));
  expect(screen.getByText(/Permanently delete group/i)).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: /^Delete Group$/i }));

  await waitFor(() => {
    expect(
      state.calls.some(
        (c) => c.url === `/api/orgs/${ORG_ID}/groups/grp-1` && c.method === 'DELETE'
      )
    ).toBe(true);
  });
});

test('supports Custom Policies: visual rule builder, user/group binding, and ConfirmDeleteDialog deletion', async () => {
  const state = seedState();
  renderSettings(state);

  await waitFor(() => {
    expect(screen.getByRole('tab', { name: /Custom Policies/i })).toBeInTheDocument();
  });
  fireEvent.click(screen.getByRole('tab', { name: /Custom Policies/i }));

  await waitFor(() => {
    expect(screen.getByText('readonly-pods')).toBeInTheDocument();
  });

  // Use Pod-Only Namespace preset and save custom policy
  fireEvent.click(screen.getByRole('button', { name: /Preset: Pod-Only Namespace/i }));
  fireEvent.change(screen.getByLabelText(/Namespaces \(comma-separated\)/i), {
    target: { value: 'checkout' },
  });
  fireEvent.click(screen.getByRole('button', { name: /Save Policy/i }));

  await waitFor(() => {
    const postPol = state.calls.find(
      (c) => c.url === `/api/orgs/${ORG_ID}/policies` && c.method === 'POST'
    );
    expect(postPol).toBeTruthy();
    expect(postPol?.body?.rules?.[0]).toMatchObject({
      effect: 'allow',
      namespaces: ['checkout'],
      k8sResources: ['pods', 'pods/log', 'pods/exec'],
      actions: ['view', 'logs', 'exec'],
    });
  });

  // Bind policy to a user
  const policySelect = screen.getByLabelText(/^Policy$/i);
  fireEvent.mouseDown(policySelect);
  fireEvent.click(await screen.findByRole('option', { name: 'readonly-pods' }));

  const targetUserSelect = screen.getByLabelText(/Target User/i);
  fireEvent.mouseDown(targetUserSelect);
  fireEvent.click(await screen.findByRole('option', { name: 'dev@tesserak.dev' }));

  fireEvent.click(screen.getByRole('button', { name: /Bind Policy/i }));

  await waitFor(() => {
    expect(
      state.calls.some(
        (c) =>
          c.url === `/api/orgs/${ORG_ID}/policy-bindings` &&
          c.method === 'POST' &&
          c.body?.policyId === 'pol-existing-1' &&
          c.body?.subjectType === 'user' &&
          c.body?.subjectId === 'dev@tesserak.dev'
      )
    ).toBe(true);
    expect(screen.getByRole('button', { name: 'Remove binding readonly-pods dev@tesserak.dev' })).toBeInTheDocument();
  });

  // Remove binding via ConfirmDeleteDialog
  fireEvent.click(screen.getByRole('button', { name: 'Remove binding readonly-pods dev@tesserak.dev' }));
  expect(screen.getByText(/Remove Policy Binding/i)).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: /^Remove Binding$/i }));

  await waitFor(() => {
    expect(
      state.calls.some(
        (c) => c.url === `/api/orgs/${ORG_ID}/policy-bindings/bind-1` && c.method === 'DELETE'
      )
    ).toBe(true);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  // Delete policy via ConfirmDeleteDialog
  fireEvent.click(screen.getByRole('button', { name: 'Delete policy readonly-pods' }));
  expect(screen.getByText(/Delete Access Policy/i)).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: /^Delete Policy$/i }));

  await waitFor(() => {
    expect(
      state.calls.some(
        (c) => c.url === `/api/orgs/${ORG_ID}/policies/pol-existing-1` && c.method === 'DELETE'
      )
    ).toBe(true);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });
});

test('supports Effective Access Preview and Workspace & Backup tab integration', async () => {
  const state = seedState();
  renderSettings(state);

  await waitFor(() => {
    expect(screen.getByRole('tab', { name: /Effective Access Preview/i })).toBeInTheDocument();
  });

  fireEvent.click(screen.getByRole('tab', { name: /Effective Access Preview/i }));

  await waitFor(() => {
    expect(screen.getByText(/Base Role: custom/i)).toBeInTheDocument();
    expect(screen.getByText(/Least-Privilege Scoped/i)).toBeInTheDocument();
    expect(screen.getByText(/Fingerprint: sha256-deadbeef9988/i)).toBeInTheDocument();
    expect(screen.getByText('payments-oncall')).toBeInTheDocument();
    expect(screen.getByText('clusters:read')).toBeInTheDocument();
    expect(screen.getByText('org:delete')).toBeInTheDocument();
    expect(screen.getByText(/ns: payments/i)).toBeInTheDocument();
    expect(screen.getByText(/ns: kube-system/i)).toBeInTheDocument();
  });

  // Verify Workspace & Backup tab still works cleanly
  fireEvent.click(screen.getByRole('tab', { name: /Workspace & Backup/i }));

  await waitFor(() => {
    expect(screen.getByLabelText(/^Workspace Name/i)).toHaveValue('Acme Cloud');
  });

  fireEvent.click(screen.getByRole('button', { name: /Export Workspace Bundle/i }));
  await waitFor(() => {
    expect(
      state.calls.some((c) => c.url === `/api/orgs/${ORG_ID}/export` && c.method === 'POST')
    ).toBe(true);
    expect(screen.getByText(/Redacted workspace bundle exported/i)).toBeInTheDocument();
  });
});
