import React from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import ConnectorForm from './ConnectorForm';
import ConnectorList, { Connector } from './ConnectorList';
import { Integrations } from '../../pages/Integrations';
import { apiUrl } from '../../config/api';
import { clearSwrCache } from '../../utils/swrCache';

jest.setTimeout(30000);

jest.mock(
  'react-router-dom',
  () => ({
    useNavigate: () => jest.fn(),
    useLocation: () => ({ search: '' }),
  }),
  { virtual: true }
);

jest.mock('../../auth/AuthContext', () => ({
  useTesserakAuth: () => ({
    userEmail: 'ops@tesserak.io',
  }),
}));

const DEFAULT_ONBOARDING_CONFIG = {
  callerArn: 'arn:aws:iam::999988887777:role/TesserakControlPlane',
  callerError: null,
  tesserakIdentifier: 'ab12cd34ef56',
  externalId: 'tsrk-0011223344556677',
  cfnQuickCreateAvailable: false,
  cfnTemplateS3Url: null,
  hostRoleEnabled: false,
  defaultRegion: 'us-east-1',
};

describe('ConnectorForm submit lock, multi-method onboarding, and ConnectorList', () => {
  const originalFetch = global.fetch;
  const originalOpen = window.open;
  const originalCreateObjectURL = window.URL.createObjectURL;
  const originalRevokeObjectURL = window.URL.revokeObjectURL;

  beforeEach(() => {
    clearSwrCache();
    localStorage.setItem('currentUser', 'ops@tesserak.io');
    window.open = jest.fn();
    window.URL.createObjectURL = jest.fn(() => 'blob:tesserak-cfn');
    window.URL.revokeObjectURL = jest.fn();
  });

  afterEach(() => {
    cleanup();
    jest.useRealTimers();
    global.fetch = originalFetch;
    window.open = originalOpen;
    window.URL.createObjectURL = originalCreateObjectURL;
    window.URL.revokeObjectURL = originalRevokeObjectURL;
    jest.clearAllMocks();
  });

  test('new connections default to OIDC Keyless (Recommended) with auth-method buttons ordered OIDC -> IAM Role -> Access Keys', async () => {
    global.fetch = jest.fn().mockImplementation(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/api/connections/onboarding-config')) {
        return {
          ok: true,
          status: 200,
          json: async () => DEFAULT_ONBOARDING_CONFIG,
        } as Response;
      }
      return { ok: false, status: 404, json: async () => ({}) } as Response;
    });

    render(<ConnectorForm onSubmit={jest.fn()} />);

    // OIDC Keyless is the default selected method for new connections
    const oidcBtn = screen.getByRole('button', { name: /OIDC Keyless \(Recommended\)/i });
    expect(oidcBtn).toHaveAttribute('aria-pressed', 'true');
    expect(
      screen.getByRole('button', { name: /IAM Role \(Recommended\)/i })
    ).toHaveAttribute('aria-pressed', 'false');
    expect(
      screen.getByRole('button', { name: /Access Keys \(Direct\)/i })
    ).toHaveAttribute('aria-pressed', 'false');

    // DOM order: OIDC Keyless -> IAM Role -> Access Keys (host_role hidden by default)
    const toggleGroup = oidcBtn.closest('[role="group"]') as HTMLElement;
    const toggleButtons = Array.from(
      toggleGroup.querySelectorAll('[role="button"], button')
    ).filter((btn) => /OIDC Keyless|IAM Role|Access Keys|Host \/ EC2/.test(btn.textContent || ''));
    expect(toggleButtons.map((btn) => btn.textContent)).toEqual([
      expect.stringContaining('OIDC Keyless (Recommended)'),
      expect.stringContaining('IAM Role (Recommended)'),
      expect.stringContaining('Access Keys (Direct)'),
    ]);
    expect(
      screen.queryByRole('button', { name: /Host \/ EC2 Instance Profile/i })
    ).not.toBeInTheDocument();
  });

  test('prevents duplicate submissions on rapid multiple clicks while saving (Access Keys)', async () => {
    global.fetch = jest.fn().mockImplementation(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/api/connections/onboarding-config')) {
        return {
          ok: true,
          status: 200,
          json: async () => DEFAULT_ONBOARDING_CONFIG,
        } as Response;
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({ status: 'success', accountId: '123456789012' }),
      } as Response;
    });

    let resolveSave!: () => void;
    const onSubmit = jest.fn(
      () =>
        new Promise<void>((resolve) => {
          resolveSave = resolve;
        })
    );

    render(<ConnectorForm onSubmit={onSubmit} />);

    // Default is OIDC Keyless; switch to Access Keys (Direct) and verify no Session Token field exists
    fireEvent.click(screen.getByRole('button', { name: /Access Keys \(Direct\)/i }));
    expect(screen.queryByLabelText(/Session Token/i)).not.toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(/Account Name/i), {
      target: { value: 'Deloitte' },
    });
    fireEvent.change(screen.getByLabelText(/AWS Access Key/i), {
      target: { value: 'AKIATESTKEY123456' },
    });
    fireEvent.change(screen.getByLabelText(/AWS Secret Key/i), {
      target: { value: 'secret-value-123' },
    });

    fireEvent.click(screen.getByRole('button', { name: /Test Connection/i }));
    expect(await screen.findByText(/Connected successfully!/i)).toBeInTheDocument();

    const submitBtn = screen.getByRole('button', { name: /^Submit$/i });
    fireEvent.click(submitBtn);
    fireEvent.click(submitBtn);
    fireEvent.click(submitBtn);

    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit).toHaveBeenCalledWith(
      expect.objectContaining({
        authMethod: 'access_key',
        accessKey: 'AKIATESTKEY123456',
        secretKey: 'secret-value-123',
        accountName: 'Deloitte',
      })
    );
    expect(await screen.findByRole('button', { name: /Saving.../i })).toBeDisabled();

    await act(async () => {
      resolveSave();
    });

    await waitFor(() => {
      expect(screen.getByRole('button', { name: /^Submit$/i })).toBeEnabled();
    });
  });

  test('renders submission error inside form if onSubmit rejects (Access Keys)', async () => {
    global.fetch = jest.fn().mockImplementation(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/api/connections/onboarding-config')) {
        return {
          ok: true,
          status: 200,
          json: async () => DEFAULT_ONBOARDING_CONFIG,
        } as Response;
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({ status: 'success', accountId: '123456789012' }),
      } as Response;
    });

    const onSubmit = jest.fn().mockRejectedValue(new Error('AWS STS validation failed'));

    render(<ConnectorForm onSubmit={onSubmit} />);

    fireEvent.click(screen.getByRole('button', { name: /Access Keys \(Direct\)/i }));

    fireEvent.change(screen.getByLabelText(/AWS Access Key/i), {
      target: { value: 'AKIATESTKEY123456' },
    });
    fireEvent.change(screen.getByLabelText(/AWS Secret Key/i), {
      target: { value: 'secret-value-123' },
    });

    fireEvent.click(screen.getByRole('button', { name: /Test Connection/i }));
    expect(await screen.findByText(/Connected successfully!/i)).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /^Submit$/i }));
    });

    expect(await screen.findByText(/AWS STS validation failed/i)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^Submit$/i })).toBeEnabled();
  });

  test('guided IAM Role onboarding: loads onboarding-config, Permission Tier, downloads CFN YAML, and auto-polls every 5s', async () => {
    jest.useFakeTimers();

    let testCalls = 0;
    const testBodies: any[] = [];
    global.fetch = jest.fn().mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/api/connections/onboarding-config')) {
        return {
          ok: true,
          status: 200,
          json: async () => DEFAULT_ONBOARDING_CONFIG,
        } as Response;
      }
      if (url.includes('/api/connections/cloudformation-template')) {
        return {
          ok: true,
          status: 200,
          text: async () => 'AWSTemplateFormatVersion: "2010-09-09"\n',
        } as Response;
      }
      if (url.includes('/api/connections/test')) {
        testCalls += 1;
        testBodies.push(JSON.parse(String(init?.body || '{}')));
        if (testCalls === 1) {
          return {
            ok: false,
            status: 400,
            json: async () => ({ detail: 'AccessDenied: stack still creating' }),
          } as Response;
        }
        return {
          ok: true,
          status: 200,
          json: async () => ({
            status: 'success',
            accountId: '123456789012',
            authMethod: 'iam_role',
            roleArn: 'arn:aws:iam::123456789012:role/TesserakRole-ab12cd34ef56',
            permissionTier: 'EksAndNetworking',
            clusterRoleArn: 'arn:aws:iam::123456789012:role/TesserakEKSClusterRole-ab12cd34ef56',
            nodeRoleArn: 'arn:aws:iam::123456789012:role/TesserakEKSNodeGroupRole-ab12cd34ef56',
          }),
        } as Response;
      }
      return { ok: false, status: 404, json: async () => ({}) } as Response;
    });

    const onSubmit = jest.fn().mockResolvedValue(undefined);
    render(<ConnectorForm onSubmit={onSubmit} />);

    // Default is OIDC Keyless; switch to IAM Role (Recommended) for guided CFN onboarding
    fireEvent.click(screen.getByRole('button', { name: /IAM Role \(Recommended\)/i }));

    // Wait for onboarding-config hydration
    expect(await screen.findByText(/ID: ab12cd34ef56/i)).toBeInTheDocument();
    expect(screen.getByText(/ExternalId: tsrk-0011223344556677/i)).toBeInTheDocument();

    // Change Permission Tier to EksAndNetworking
    fireEvent.mouseDown(screen.getByLabelText(/Permission Tier/i));
    fireEvent.click(await screen.findByRole('option', { name: /EKS & Networking Only/i }));
    expect(screen.getByText(/PermissionTier=EksAndNetworking/i)).toBeInTheDocument();

    // Enter 12-digit AWS Account ID -> computed predictable Role ARN appears
    fireEvent.change(screen.getByLabelText(/AWS Account ID/i), {
      target: { value: '123456789012' },
    });
    expect(
      screen.getByText('arn:aws:iam::123456789012:role/TesserakRole-ab12cd34ef56')
    ).toBeInTheDocument();

    // Click Launch CloudFormation Stack -> downloads YAML, opens console, starts 5s polling
    const anchorClickSpy = jest
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(() => {});
    try {
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: /Launch CloudFormation Stack/i }));
      });
    } finally {
      anchorClickSpy.mockRestore();
    }

    expect(global.fetch).toHaveBeenCalledWith(
      apiUrl('/api/connections/cloudformation-template'),
      expect.any(Object)
    );
    expect(window.open).toHaveBeenCalledWith(
      expect.stringContaining('#/stacks/create/template'),
      '_blank',
      'noopener,noreferrer'
    );
    expect(
      await screen.findByText(/Waiting for CloudFormation stack in AWS Console/i)
    ).toBeInTheDocument();

    // First poll at 5s fails (stack still creating)
    await act(async () => {
      jest.advanceTimersByTime(5000);
    });
    await waitFor(() => expect(testCalls).toBe(1));
    expect(screen.getByText(/Waiting for CloudFormation stack in AWS Console/i)).toBeInTheDocument();

    // Second poll at 10s succeeds & auto-stops polling
    await act(async () => {
      jest.advanceTimersByTime(5000);
    });
    await waitFor(() => expect(testCalls).toBe(2));
    expect(await screen.findByText(/Connected successfully!/i)).toBeInTheDocument();
    expect(
      screen.queryByText(/Waiting for CloudFormation stack in AWS Console/i)
    ).not.toBeInTheDocument();

    expect(testBodies[1]).toEqual(
      expect.objectContaining({
        authMethod: 'iam_role',
        accountId: '123456789012',
        roleArn: 'arn:aws:iam::123456789012:role/TesserakRole-ab12cd34ef56',
        externalId: 'tsrk-0011223344556677',
        permissionTier: 'EksAndNetworking',
      })
    );

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /^Submit$/i }));
    });
    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({
          authMethod: 'iam_role',
          accountId: '123456789012',
          roleArn: 'arn:aws:iam::123456789012:role/TesserakRole-ab12cd34ef56',
          externalId: 'tsrk-0011223344556677',
          permissionTier: 'EksAndNetworking',
          clusterRoleArn: 'arn:aws:iam::123456789012:role/TesserakEKSClusterRole-ab12cd34ef56',
          nodeRoleArn: 'arn:aws:iam::123456789012:role/TesserakEKSNodeGroupRole-ab12cd34ef56',
        })
      );
    });
  });

  test('opens AWS Quick-Create Stack URL when cfnQuickCreateAvailable is true', async () => {
    global.fetch = jest.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({
        ...DEFAULT_ONBOARDING_CONFIG,
        cfnQuickCreateAvailable: true,
        cfnTemplateS3Url: 'https://tesserak-templates.s3.amazonaws.com/tesserak-aws-role.yml',
      }),
    } as Response);

    render(<ConnectorForm onSubmit={jest.fn()} />);
    expect(await screen.findByText(/ID: ab12cd34ef56/i)).toBeInTheDocument();

    // Default is OIDC Keyless; switch to IAM Role (Recommended) for the CFN Quick-Create flow
    fireEvent.click(screen.getByRole('button', { name: /IAM Role \(Recommended\)/i }));

    fireEvent.click(screen.getByRole('button', { name: /Launch CloudFormation Stack/i }));

    expect(window.open).toHaveBeenCalledWith(
      expect.stringContaining('#/stacks/create/review?'),
      '_blank',
      'noopener,noreferrer'
    );
    const openedUrl = (window.open as jest.Mock).mock.calls[0][0] as string;
    expect(openedUrl).toContain('templateURL=https%3A%2F%2Ftesserak-templates.s3.amazonaws.com');
    expect(openedUrl).toContain('param_TesserakIdentifier=ab12cd34ef56');
    expect(openedUrl).toContain('param_ExternalId=tsrk-0011223344556677');
    expect(global.fetch).not.toHaveBeenCalledWith(
      apiUrl('/api/connections/cloudformation-template'),
      expect.anything()
    );
  });

  test('gates Host / EC2 Instance Profile option on hostRoleEnabled and supports 1-click test & submit', async () => {
    const fetchMock = jest.fn().mockImplementation(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/api/connections/onboarding-config')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ ...DEFAULT_ONBOARDING_CONFIG, hostRoleEnabled: false }),
        } as Response;
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({ status: 'success', accountId: '444455556666', authMethod: 'host_role' }),
      } as Response;
    });
    global.fetch = fetchMock;

    const { unmount } = render(<ConnectorForm onSubmit={jest.fn()} />);
    expect(await screen.findByText(/ID: ab12cd34ef56/i)).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: /Host \/ EC2 Instance Profile/i })
    ).not.toBeInTheDocument();
    unmount();

    // Now enable hostRoleEnabled
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/api/connections/onboarding-config')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ ...DEFAULT_ONBOARDING_CONFIG, hostRoleEnabled: true }),
        } as Response;
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({ status: 'success', accountId: '444455556666', authMethod: 'host_role' }),
      } as Response;
    });

    const onSubmit = jest.fn().mockResolvedValue(undefined);
    render(<ConnectorForm onSubmit={onSubmit} />);

    const hostBtn = await screen.findByRole('button', { name: /Host \/ EC2 Instance Profile/i });
    fireEvent.click(hostBtn);

    fireEvent.click(screen.getByRole('button', { name: /Test Connection/i }));
    expect(await screen.findByText(/Connected successfully!/i)).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /^Submit$/i }));
    });
    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({
          authMethod: 'host_role',
          accountId: '444455556666',
        })
      );
    });
  });

  test('ConnectorList renders auth-method chips, permission tier, credential hint, edit callback, and ConfirmDeleteDialog', async () => {
    global.fetch = jest.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => [],
    } as Response);

    const connectors: Connector[] = [
      {
        id: 'conn-role-1',
        accountName: 'Prod EKS Role',
        type: 'aws',
        authMethod: 'iam_role',
        roleArn: 'arn:aws:iam::111122223333:role/TesserakRole-ab12cd34ef56',
        permissionTier: 'FullManagement',
        credentialHint: 'arn:aws:iam::111122223333:role/TesserakRole-ab12cd34ef56',
        accountId: '111122223333',
        region: 'us-west-2',
        status: 'connected',
        createdAt: '2026-12-06T00:00:00Z',
        createdBy: 'ops@tesserak.io',
        lastUpdated: '2026-12-06T00:00:00Z',
      },
      {
        id: 'conn-oidc-1',
        accountName: 'OIDC Audit',
        type: 'aws',
        authMethod: 'oidc_role',
        roleArn: 'arn:aws:iam::222233334444:role/OidcAudit',
        permissionTier: 'ReadOnlyAudit',
        accountId: '222233334444',
        status: 'connected',
        createdAt: '2026-12-06T00:00:00Z',
        createdBy: 'ops@tesserak.io',
        lastUpdated: '2026-12-06T00:00:00Z',
      },
      {
        id: 'conn-ak-1',
        accountName: 'Legacy Keys',
        type: 'aws',
        authMethod: 'access_key',
        accessKeyMasked: 'AKIA••••••••7890',
        accountId: '333344445555',
        status: 'connected',
        createdAt: '2026-12-06T00:00:00Z',
        createdBy: 'ops@tesserak.io',
        lastUpdated: '2026-12-06T00:00:00Z',
      },
      {
        id: 'conn-host-1',
        accountName: 'EC2 Host',
        type: 'aws',
        authMethod: 'host_role',
        credentialHint: 'host:444455556666',
        accountId: '444455556666',
        status: 'connected',
        createdAt: '2026-12-06T00:00:00Z',
        createdBy: 'ops@tesserak.io',
        lastUpdated: '2026-12-06T00:00:00Z',
      },
    ];

    const onEdit = jest.fn();
    const onDelete = jest.fn().mockResolvedValue(undefined);

    render(<ConnectorList connectors={connectors} onEdit={onEdit} onDelete={onDelete} />);

    expect(screen.getByText('IAM Role')).toBeInTheDocument();
    expect(screen.getByText('OIDC Keyless')).toBeInTheDocument();
    expect(screen.getByText('Access Key')).toBeInTheDocument();
    expect(screen.getByText('Host Role')).toBeInTheDocument();
    expect(screen.getByText('Full Management')).toBeInTheDocument();
    expect(screen.getByText('Read-Only Audit')).toBeInTheDocument();
    expect(screen.getByText('Account: 111122223333')).toBeInTheDocument();
    expect(screen.getByText('AKIA••••••••7890')).toBeInTheDocument();
    expect(screen.getByText('host:444455556666')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Edit Prod EKS Role' }));
    expect(onEdit).toHaveBeenCalledWith(connectors[0]);

    fireEvent.click(screen.getByRole('button', { name: 'Delete Legacy Keys' }));
    expect(await screen.findByText('Delete AWS Connection?')).toBeInTheDocument();
    expect(onDelete).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    });
    expect(onDelete).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Delete Legacy Keys' }));
    expect(await screen.findByText('Delete AWS Connection?')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Confirm Delete' }));
    await waitFor(() => {
      expect(onDelete).toHaveBeenCalledWith('conn-ak-1');
    });
  });

  test('Integrations page supports in-place PATCH edit/refresh of an existing AWS connector', async () => {
    const patchCalls: Array<{ url: string; body: any }> = [];
    const initialConnector: Connector = {
      id: 'aws_conn_edit_1',
      accountName: 'Sandbox AWS',
      type: 'aws',
      authMethod: 'iam_role',
      roleArn: 'arn:aws:iam::123456789012:role/TesserakRole-ab12cd34ef56',
      permissionTier: 'EksAndNetworking',
      credentialHint: 'arn:aws:iam::123456789012:role/TesserakRole-ab12cd34ef56',
      accountId: '123456789012',
      region: 'us-east-1',
      hasExternalId: true,
      status: 'connected',
      createdAt: '2026-12-06T00:00:00Z',
      createdBy: 'ops@tesserak.io',
      lastUpdated: '2026-12-06T00:00:00Z',
    };

    global.fetch = jest.fn().mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      const method = (init?.method || 'GET').toUpperCase();
      if (url.includes('/api/integrations')) {
        return { ok: true, status: 200, json: async () => [] } as Response;
      }
      if (url === apiUrl('/api/connections')) {
        return { ok: true, status: 200, json: async () => [initialConnector] } as Response;
      }
      if (url.includes('/api/connections/status')) {
        return { ok: true, status: 200, json: async () => [] } as Response;
      }
      if (url.includes('/api/connections/onboarding-config')) {
        return { ok: true, status: 200, json: async () => DEFAULT_ONBOARDING_CONFIG } as Response;
      }
      if (url.includes('/api/connections/aws_conn_edit_1') && method === 'PATCH') {
        const body = JSON.parse(String(init?.body || '{}'));
        patchCalls.push({ url, body });
        return {
          ok: true,
          status: 200,
          json: async () => ({ ...initialConnector, ...body }),
        } as Response;
      }
      return { ok: true, status: 200, json: async () => ({}) } as Response;
    });

    render(<Integrations />);

    // Open AWS IAM Raw tab
    fireEvent.click(await screen.findByRole('tab', { name: /AWS IAM Raw \(1\)/i }));
    expect(await screen.findByText('Sandbox AWS')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Edit Sandbox AWS' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText(/Refresh \/ Edit AWS Connector/i)).toBeInTheDocument();

    // Update Account Name without needing to re-test when credentials didn't change
    const nameInput = within(dialog).getByLabelText(/Account Name/i);
    fireEvent.change(nameInput, { target: { value: 'Prod EKS Renamed' } });

    await act(async () => {
      fireEvent.click(within(dialog).getByRole('button', { name: /Save Changes/i }));
    });

    await waitFor(() => expect(patchCalls).toHaveLength(1));
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    });
    expect(patchCalls[0].url).toBe(apiUrl('/api/connections/aws_conn_edit_1'));
    expect(patchCalls[0].body).toEqual(
      expect.objectContaining({
        accountName: 'Prod EKS Renamed',
        permissionTier: 'EksAndNetworking',
      })
    );
    // Ensure unchanged externalId wasn't overwritten
    expect(patchCalls[0].body.externalId).toBeUndefined();
  });

  test('validates 12-digit Account ID, supports Custom Role ARN & companion role overrides, and shows callerError warning', async () => {
    const testPayloads: any[] = [];
    global.fetch = jest.fn().mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/api/connections/onboarding-config')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ...DEFAULT_ONBOARDING_CONFIG,
            callerArn: null,
            callerError: 'No AWS credentials configured for control plane.',
          }),
        } as Response;
      }
      if (url.includes('/api/connections/test')) {
        testPayloads.push(JSON.parse(String(init?.body || '{}')));
        return {
          ok: true,
          status: 200,
          json: async () => ({
            status: 'success',
            accountId: '555566667777',
          }),
        } as Response;
      }
      return { ok: true, status: 200, json: async () => ({}) } as Response;
    });

    const onSubmit = jest.fn().mockResolvedValue(undefined);
    render(<ConnectorForm onSubmit={onSubmit} />);

    // Default is OIDC Keyless; switch to IAM Role (Recommended) to exercise the role-ARN flow
    fireEvent.click(screen.getByRole('button', { name: /IAM Role \(Recommended\)/i }));

    expect(
      await screen.findByText(/No AWS credentials configured for control plane/i)
    ).toBeInTheDocument();

    // Partial Account ID triggers validation error and disables Test Connection
    fireEvent.change(screen.getByLabelText(/AWS Account ID/i), {
      target: { value: '12345' },
    });
    expect(screen.getByText(/Must be a 12-digit AWS Account ID/i)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Test Connection/i })).toBeDisabled();

    // Expand Custom Role ARN & Companion Role Overrides
    fireEvent.click(screen.getByRole('button', { name: /Custom Role ARN & Companion Role Overrides/i }));
    fireEvent.change(screen.getByLabelText(/Custom Role ARN/i), {
      target: { value: 'arn:aws:iam::555566667777:role/CustomPlatformRole' },
    });
    fireEvent.change(screen.getByLabelText(/External ID Override/i), {
      target: { value: 'custom-ext-id-99' },
    });
    fireEvent.change(screen.getByLabelText(/EKS Cluster Role ARN/i), {
      target: { value: 'arn:aws:iam::555566667777:role/CustomClusterRole' },
    });
    fireEvent.change(screen.getByLabelText(/EKS Node Group Role ARN/i), {
      target: { value: 'arn:aws:iam::555566667777:role/CustomNodeRole' },
    });

    const testBtn = screen.getByRole('button', { name: /Test Connection/i });
    expect(testBtn).toBeEnabled();
    fireEvent.click(testBtn);

    expect(await screen.findByText(/Connected successfully!/i)).toBeInTheDocument();
    expect(testPayloads[0]).toEqual(
      expect.objectContaining({
        authMethod: 'iam_role',
        roleArn: 'arn:aws:iam::555566667777:role/CustomPlatformRole',
        externalId: 'custom-ext-id-99',
        clusterRoleArn: 'arn:aws:iam::555566667777:role/CustomClusterRole',
        nodeRoleArn: 'arn:aws:iam::555566667777:role/CustomNodeRole',
      })
    );

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /^Submit$/i }));
    });
    expect(onSubmit).toHaveBeenCalledWith(
      expect.objectContaining({
        roleArn: 'arn:aws:iam::555566667777:role/CustomPlatformRole',
        externalId: 'custom-ext-id-99',
        accountId: '555566667777',
        clusterRoleArn: 'arn:aws:iam::555566667777:role/CustomClusterRole',
        nodeRoleArn: 'arn:aws:iam::555566667777:role/CustomNodeRole',
      })
    );
  });

  test('stops 5s auto-polling when user clicks Stop and handles onboarding-config fetch failure gracefully', async () => {
    jest.useFakeTimers();
    let testCalls = 0;

    global.fetch = jest.fn().mockImplementation(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/api/connections/onboarding-config')) {
        return {
          ok: true,
          status: 200,
          json: async () => DEFAULT_ONBOARDING_CONFIG,
        } as Response;
      }
      if (url.includes('/api/connections/cloudformation-template')) {
        return {
          ok: true,
          status: 200,
          text: async () => 'AWSTemplateFormatVersion: "2010-09-09"\n',
        } as Response;
      }
      if (url.includes('/api/connections/test')) {
        testCalls += 1;
        return { ok: false, status: 400, json: async () => ({ detail: 'Not ready' }) } as Response;
      }
      return { ok: false, status: 500, json: async () => ({ detail: 'Server error' }) } as Response;
    });

    const { unmount } = render(<ConnectorForm onSubmit={jest.fn()} />);
    expect(await screen.findByText(/ID: ab12cd34ef56/i)).toBeInTheDocument();

    // Default is OIDC Keyless; switch to IAM Role (Recommended) for the CFN polling flow
    fireEvent.click(screen.getByRole('button', { name: /IAM Role \(Recommended\)/i }));

    fireEvent.change(screen.getByLabelText(/AWS Account ID/i), {
      target: { value: '123456789012' },
    });

    const anchorClickSpy = jest
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(() => {});
    try {
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: /Launch CloudFormation Stack/i }));
      });
    } finally {
      anchorClickSpy.mockRestore();
    }

    expect(await screen.findByText(/Waiting for CloudFormation stack in AWS Console/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Stop/i }));
    expect(
      screen.queryByText(/Waiting for CloudFormation stack in AWS Console/i)
    ).not.toBeInTheDocument();

    await act(async () => {
      jest.advanceTimersByTime(10000);
    });
    expect(testCalls).toBe(0);
    unmount();

    // Now test onboarding-config network failure resilience
    jest.useRealTimers();
    global.fetch = jest.fn().mockRejectedValue(new Error('Network down'));
    render(<ConnectorForm onSubmit={jest.fn()} />);
    expect(
      await screen.findByText(/Unable to reach onboarding-config endpoint/i)
    ).toBeInTheDocument();
    // Switching to Access Keys still works cleanly
    fireEvent.click(screen.getByRole('button', { name: /Access Keys \(Direct\)/i }));
    expect(screen.getByLabelText(/AWS Access Key/i)).toBeInTheDocument();
  });

  test('edit mode blocks saving invalid/cleared Account ID, clears stale companion roles on account change, and stops polling if Account ID becomes invalid', async () => {
    const existingRoleConn: Connector = {
      id: 'aws_conn_edit_2',
      accountName: 'Acct A',
      type: 'aws',
      authMethod: 'iam_role',
      roleArn: 'arn:aws:iam::111111111111:role/TesserakRole-ab12cd34ef56',
      accountId: '111111111111',
      region: 'us-east-1',
      permissionTier: 'FullManagement',
      clusterRoleArn: 'arn:aws:iam::111111111111:role/TesserakEKSClusterRole-ab12cd34ef56',
      nodeRoleArn: 'arn:aws:iam::111111111111:role/TesserakEKSNodeGroupRole-ab12cd34ef56',
      hasExternalId: true,
      status: 'connected',
      createdAt: '2026-12-06T00:00:00Z',
      createdBy: 'ops@tesserak.io',
      lastUpdated: '2026-12-06T00:00:00Z',
    };

    const testBodies: any[] = [];
    global.fetch = jest.fn().mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/api/connections/onboarding-config')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ...DEFAULT_ONBOARDING_CONFIG,
            cfnQuickCreateAvailable: true,
            cfnTemplateS3Url: 'https://tesserak-templates.s3.amazonaws.com/tesserak-aws-role.yml',
          }),
        } as Response;
      }
      if (url.includes('/api/connections/test')) {
        testBodies.push(JSON.parse(String(init?.body || '{}')));
        return {
          ok: true,
          status: 200,
          json: async () => ({
            status: 'success',
            accountId: '222222222222',
            roleArn: 'arn:aws:iam::222222222222:role/TesserakRole-ab12cd34ef56',
            clusterRoleArn: 'arn:aws:iam::222222222222:role/TesserakEKSClusterRole-ab12cd34ef56',
            nodeRoleArn: 'arn:aws:iam::222222222222:role/TesserakEKSNodeGroupRole-ab12cd34ef56',
          }),
        } as Response;
      }
      return { ok: true, status: 200, json: async () => ({}) } as Response;
    });

    const onSubmit = jest.fn().mockResolvedValue(undefined);
    render(<ConnectorForm existingConnector={existingRoleConn} onSubmit={onSubmit} />);

    expect(await screen.findByText(/ID: ab12cd34ef56/i)).toBeInTheDocument();
    const saveBtn = screen.getByRole('button', { name: /Save Changes/i });
    expect(saveBtn).toBeEnabled();

    // Launch stack -> starts polling because Account ID is valid
    fireEvent.click(screen.getByRole('button', { name: /Launch CloudFormation Stack/i }));
    expect(
      await screen.findByText(/Waiting for CloudFormation stack in AWS Console/i)
    ).toBeInTheDocument();

    // Making Account ID invalid stops polling banner AND disables Save Changes
    const acctInput = screen.getByLabelText(/AWS Account ID/i);
    fireEvent.change(acctInput, { target: { value: '12345' } });
    expect(
      screen.queryByText(/Waiting for CloudFormation stack in AWS Console/i)
    ).not.toBeInTheDocument();
    expect(saveBtn).toBeDisabled();

    // Clearing Account ID also keeps Save Changes disabled
    fireEvent.change(acctInput, { target: { value: '' } });
    expect(saveBtn).toBeDisabled();

    // Entering new valid Account B ID clears stale Account A companion roles before testing
    fireEvent.change(acctInput, { target: { value: '222222222222' } });
    expect(saveBtn).toBeDisabled();

    fireEvent.click(screen.getByRole('button', { name: /Test Connection/i }));
    expect(await screen.findByText(/Connected successfully!/i)).toBeInTheDocument();

    expect(testBodies[0].clusterRoleArn).toBeUndefined();
    expect(testBodies[0].nodeRoleArn).toBeUndefined();

    await act(async () => {
      fireEvent.click(saveBtn);
    });
    expect(onSubmit).toHaveBeenCalledWith(
      expect.objectContaining({
        authMethod: 'iam_role',
        accountId: '222222222222',
        roleArn: 'arn:aws:iam::222222222222:role/TesserakRole-ab12cd34ef56',
        clusterRoleArn: 'arn:aws:iam::222222222222:role/TesserakEKSClusterRole-ab12cd34ef56',
        nodeRoleArn: 'arn:aws:iam::222222222222:role/TesserakEKSNodeGroupRole-ab12cd34ef56',
      })
    );
  });

  test('Integrations surfaces delete network failure without leaving broken state', async () => {
    const initialConnector: Connector = {
      id: 'aws_conn_del_1',
      accountName: 'Delete Fail AWS',
      type: 'aws',
      authMethod: 'access_key',
      accessKeyMasked: 'AKIA••••••••1234',
      accountId: '123456789012',
      region: 'us-east-1',
      status: 'connected',
      createdAt: '2026-12-06T00:00:00Z',
      createdBy: 'ops@tesserak.io',
      lastUpdated: '2026-12-06T00:00:00Z',
    };

    global.fetch = jest.fn().mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      const method = (init?.method || 'GET').toUpperCase();
      if (url.includes('/api/integrations')) {
        return { ok: true, status: 200, json: async () => [] } as Response;
      }
      if (url === apiUrl('/api/connections')) {
        return { ok: true, status: 200, json: async () => [initialConnector] } as Response;
      }
      if (url.includes('/api/connections/status')) {
        return { ok: true, status: 200, json: async () => [] } as Response;
      }
      if (url.includes('/api/connections/aws_conn_del_1') && method === 'DELETE') {
        throw new Error('Delete socket timeout');
      }
      return { ok: true, status: 200, json: async () => ({}) } as Response;
    });

    render(<Integrations />);
    fireEvent.click(await screen.findByRole('tab', { name: /AWS IAM Raw \(1\)/i }));
    expect(await screen.findByText('Delete Fail AWS')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Delete Delete Fail AWS' }));
    expect(await screen.findByText('Delete AWS Connection?')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Confirm Delete' }));

    expect(await screen.findByText(/Delete socket timeout/i)).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    });
  });

  test('Phase 5 OIDC Keyless mode: renders issuer & computed sub claim, TrustMode=OIDC CLI/Quick-Create URL, 5s polling, and submits oidc_role', async () => {
    jest.useFakeTimers();

    const OIDC_READY_CONFIG = {
      ...DEFAULT_ONBOARDING_CONFIG,
      cfnQuickCreateAvailable: true,
      cfnTemplateS3Url: 'https://tesserak-templates.s3.amazonaws.com/tesserak-aws-role.yml',
      oidcIssuerUrl: 'https://id.tesserak.example.com',
      oidcReady: true,
      oidcLocalhostWarning: false,
      oidcSubjectTemplate: 'org:<orgId>:aws:<accountId>',
      orgId: 'org-acme-1',
    };

    const writeTextMock = jest.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: writeTextMock },
    });

    let testCalls = 0;
    const testBodies: any[] = [];
    global.fetch = jest.fn().mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/api/connections/onboarding-config')) {
        return {
          ok: true,
          status: 200,
          json: async () => OIDC_READY_CONFIG,
        } as Response;
      }
      if (url.includes('/api/connections/test')) {
        testCalls += 1;
        testBodies.push(JSON.parse(String(init?.body || '{}')));
        return {
          ok: true,
          status: 200,
          json: async () => ({
            status: 'success',
            accountId: '123456789012',
            authMethod: 'oidc_role',
            roleArn: 'arn:aws:iam::123456789012:role/TesserakRole-ab12cd34ef56',
            permissionTier: 'FullManagement',
            clusterRoleArn: 'arn:aws:iam::123456789012:role/TesserakEKSClusterRole-ab12cd34ef56',
            nodeRoleArn: 'arn:aws:iam::123456789012:role/TesserakEKSNodeGroupRole-ab12cd34ef56',
          }),
        } as Response;
      }
      return { ok: true, status: 200, json: async () => ({}) } as Response;
    });

    const onSubmit = jest.fn().mockResolvedValue(undefined);
    render(<ConnectorForm onSubmit={onSubmit} />);

    expect(await screen.findByText(/ID: ab12cd34ef56/i)).toBeInTheDocument();

    // Switch to OIDC Keyless
    fireEvent.click(screen.getByRole('button', { name: /OIDC Keyless/i }));

    expect(screen.getByText(/How it works — Guided OIDC Keyless Setup/i)).toBeInTheDocument();
    expect(screen.queryByText(/Public HTTPS OIDC Issuer Required for AWS IAM/i)).not.toBeInTheDocument();
    expect(screen.getByText('https://id.tesserak.example.com')).toBeInTheDocument();
    expect(screen.getByText('org:org-acme-1:aws:<12-digit-account-id>')).toBeInTheDocument();
    expect(screen.getByText('aud: sts.amazonaws.com')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Copy OIDC Subject' })).toBeDisabled();

    // Enter 12-digit AWS Account ID -> computed sub claim & TrustMode=OIDC CLI appear
    fireEvent.change(screen.getByLabelText(/AWS Account ID/i), {
      target: { value: '123456789012' },
    });
    expect(screen.getByText('org:org-acme-1:aws:123456789012')).toBeInTheDocument();
    expect(screen.getByText(/--stack-name tesserak-iam-ab12cd34ef56/i)).toHaveTextContent(
      'TrustMode=OIDC'
    );
    expect(screen.getByText(/TesserakOidcIssuerUrl=https:\/\/id\.tesserak\.example\.com/i)).toBeInTheDocument();
    expect(screen.getByText(/TesserakOidcSubject=org:org-acme-1:aws:123456789012/i)).toBeInTheDocument();

    // Copy buttons copy issuer URL and computed sub claim
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Copy OIDC Issuer URL' }));
      fireEvent.click(screen.getByRole('button', { name: 'Copy OIDC Subject' }));
    });
    expect(writeTextMock).toHaveBeenCalledWith('https://id.tesserak.example.com');
    expect(writeTextMock).toHaveBeenCalledWith('org:org-acme-1:aws:123456789012');

    // Expand overrides and set Existing OIDC Provider ARN
    fireEvent.click(screen.getByRole('button', { name: /Custom Role ARN & Companion Role Overrides/i }));
    fireEvent.change(screen.getByLabelText(/Existing OIDC Provider ARN/i), {
      target: { value: 'arn:aws:iam::123456789012:oidc-provider/id.tesserak.example.com' },
    });
    expect(
      screen.getByText(/ExistingOidcProviderArn=arn:aws:iam::123456789012:oidc-provider\/id\.tesserak\.example\.com/i)
    ).toBeInTheDocument();

    // Launch Quick-Create Stack URL with TrustMode=OIDC parameters -> starts 5s polling
    fireEvent.click(screen.getByRole('button', { name: /Launch CloudFormation Stack/i }));
    expect(window.open).toHaveBeenCalledTimes(1);
    const openedUrl = (window.open as jest.Mock).mock.calls[0][0] as string;
    const parsedQuery = new URLSearchParams(openedUrl.slice(openedUrl.lastIndexOf('?') + 1));
    expect(parsedQuery.get('param_TrustMode')).toBe('OIDC');
    expect(parsedQuery.get('param_TesserakOidcIssuerUrl')).toBe('https://id.tesserak.example.com');
    expect(parsedQuery.get('param_TesserakOidcSubject')).toBe('org:org-acme-1:aws:123456789012');
    expect(parsedQuery.get('param_ExistingOidcProviderArn')).toBe(
      'arn:aws:iam::123456789012:oidc-provider/id.tesserak.example.com'
    );
    expect(parsedQuery.get('param_ExternalId')).toBeNull();

    expect(
      await screen.findByText(/Waiting for CloudFormation stack in AWS Console/i)
    ).toBeInTheDocument();

    // 5s poll succeeds and stops polling
    await act(async () => {
      jest.advanceTimersByTime(5000);
    });
    await waitFor(() => expect(testCalls).toBe(1));
    expect(await screen.findByText(/Connected successfully!/i)).toBeInTheDocument();
    expect(testBodies[0]).toEqual(
      expect.objectContaining({
        authMethod: 'oidc_role',
        accountId: '123456789012',
        roleArn: 'arn:aws:iam::123456789012:role/TesserakRole-ab12cd34ef56',
      })
    );
    expect(testBodies[0].externalId).toBeUndefined();

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /^Submit$/i }));
    });
    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({
          authMethod: 'oidc_role',
          accountId: '123456789012',
          roleArn: 'arn:aws:iam::123456789012:role/TesserakRole-ab12cd34ef56',
          clusterRoleArn: 'arn:aws:iam::123456789012:role/TesserakEKSClusterRole-ab12cd34ef56',
          nodeRoleArn: 'arn:aws:iam::123456789012:role/TesserakEKSNodeGroupRole-ab12cd34ef56',
        })
      );
    });
    expect(onSubmit.mock.calls[0][0].externalId).toBeUndefined();
  });

  test('Phase 5 OIDC localhost warning shows static OIDC bundle download and omits http issuer from Quick-Create URL', async () => {
    const LOCAL_OIDC_CONFIG = {
      ...DEFAULT_ONBOARDING_CONFIG,
      cfnQuickCreateAvailable: true,
      cfnTemplateS3Url: 'https://tesserak-templates.s3.amazonaws.com/tesserak-aws-role.yml',
      oidcIssuerUrl: 'http://localhost:8000',
      oidcReady: false,
      oidcLocalhostWarning: true,
      oidcSubjectTemplate: 'org:<orgId>:aws:<accountId>',
      orgId: 'org-local-1',
    };

    const bundlePayload = {
      issuerUrl: 'http://localhost:8000',
      openidConfiguration: { issuer: 'http://localhost:8000', jwks_uri: 'http://localhost:8000/.well-known/jwks.json' },
      jwks: { keys: [{ kty: 'RSA', kid: 'kid1', use: 'sig', alg: 'RS256', n: 'abc', e: 'AQAB' }] },
    };

    global.fetch = jest.fn().mockImplementation(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/api/connections/onboarding-config')) {
        return { ok: true, status: 200, json: async () => LOCAL_OIDC_CONFIG } as Response;
      }
      if (url.includes('/api/connections/oidc-bundle')) {
        return { ok: true, status: 200, json: async () => bundlePayload } as Response;
      }
      return { ok: true, status: 200, json: async () => ({}) } as Response;
    });

    render(<ConnectorForm onSubmit={jest.fn()} />);
    expect(await screen.findByText(/ID: ab12cd34ef56/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /OIDC Keyless/i }));
    expect(screen.getByText(/Public HTTPS OIDC Issuer Required for AWS IAM/i)).toBeInTheDocument();

    const downloadedMeta: Array<{ download: string; href: string }> = [];
    const origCreateElement = document.createElement.bind(document);
    const createElSpy = jest.spyOn(document, 'createElement').mockImplementation((tagName: string) => {
      const el = origCreateElement(tagName);
      if (tagName.toLowerCase() === 'a') {
        jest.spyOn(el as HTMLAnchorElement, 'click').mockImplementation(() => {
          downloadedMeta.push({
            download: (el as HTMLAnchorElement).download,
            href: (el as HTMLAnchorElement).href,
          });
        });
      }
      return el;
    });

    try {
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: /Download Static OIDC Bundle \(\.json\)/i }));
      });
    } finally {
      createElSpy.mockRestore();
    }

    expect(global.fetch).toHaveBeenCalledWith(apiUrl('/api/connections/oidc-bundle'), expect.any(Object));
    expect(downloadedMeta).toEqual([{ download: 'tesserak-oidc-bundle.json', href: 'blob:tesserak-cfn' }]);

    // Quick-Create URL does not inject invalid http://localhost:8000 into param_TesserakOidcIssuerUrl
    fireEvent.change(screen.getByLabelText(/AWS Account ID/i), { target: { value: '123456789012' } });
    // CLI deploy command also avoids emitting http://localhost:8000 for TrustMode=OIDC
    expect(screen.queryByText(/TesserakOidcIssuerUrl=http:\/\/localhost:8000/i)).not.toBeInTheDocument();
    expect(
      screen.getByText(/TesserakOidcIssuerUrl=<YOUR_HTTPS_OIDC_ISSUER_URL>/i)
    ).toBeInTheDocument();

    // Invalid Existing OIDC Provider ARN disables Launch CloudFormation Stack
    fireEvent.click(screen.getByRole('button', { name: /Custom Role ARN & Companion Role Overrides/i }));
    const existingProviderInput = screen.getByLabelText(/Existing OIDC Provider ARN/i);
    fireEvent.change(existingProviderInput, {
      target: { value: 'arn:aws:iam::123:oidc-provider/bad' },
    });
    expect(screen.getByRole('button', { name: /Launch CloudFormation Stack/i })).toBeDisabled();

    // Valid Existing OIDC Provider ARN re-enables Launch CloudFormation Stack & omits redundant http issuer in CLI
    fireEvent.change(existingProviderInput, {
      target: { value: 'arn:aws:iam::123456789012:oidc-provider/cdn.example.com' },
    });
    expect(screen.queryByText(/TesserakOidcIssuerUrl=/i)).not.toBeInTheDocument();
    expect(
      screen.getByText(/ExistingOidcProviderArn=arn:aws:iam::123456789012:oidc-provider\/cdn\.example\.com/i)
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /Launch CloudFormation Stack/i }));
    const openedUrl = (window.open as jest.Mock).mock.calls[0][0] as string;
    const parsedQuery = new URLSearchParams(openedUrl.slice(openedUrl.lastIndexOf('?') + 1));
    expect(parsedQuery.get('param_TrustMode')).toBe('OIDC');
    expect(parsedQuery.get('param_TesserakOidcIssuerUrl')).toBeNull();
    expect(parsedQuery.get('param_TesserakOidcSubject')).toBe('org:org-local-1:aws:123456789012');
    expect(parsedQuery.get('param_ExistingOidcProviderArn')).toBe(
      'arn:aws:iam::123456789012:oidc-provider/cdn.example.com'
    );
  });

  test('Phase 5 handles OIDC bundle download failure cleanly and requires re-test when switching iam_role -> oidc_role in edit mode', async () => {
    const existingRoleConnector: Connector = {
      id: 'aws_iam_to_oidc_1',
      accountName: 'Switch Role',
      type: 'aws',
      authMethod: 'iam_role',
      roleArn: 'arn:aws:iam::222233334444:role/TesserakRole-ab12cd34ef56',
      permissionTier: 'FullManagement',
      accountId: '222233334444',
      region: 'us-east-1',
      hasExternalId: true,
      status: 'connected',
      createdAt: '2026-12-06T00:00:00Z',
      createdBy: 'ops@tesserak.io',
      lastUpdated: '2026-12-06T00:00:00Z',
    };

    global.fetch = jest.fn().mockImplementation(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/api/connections/onboarding-config')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ...DEFAULT_ONBOARDING_CONFIG,
            oidcIssuerUrl: 'https://id.tesserak.example.com',
            oidcReady: true,
            oidcLocalhostWarning: false,
            orgId: 'org-switch-ui',
          }),
        } as Response;
      }
      if (url.includes('/api/connections/oidc-bundle')) {
        return {
          ok: false,
          status: 503,
          json: async () => ({ detail: 'OIDC bundle temporarily unavailable' }),
        } as Response;
      }
      if (url.includes('/api/connections/test')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            status: 'success',
            accountId: '222233334444',
            authMethod: 'oidc_role',
            roleArn: 'arn:aws:iam::222233334444:role/TesserakRole-ab12cd34ef56',
          }),
        } as Response;
      }
      return { ok: true, status: 200, json: async () => ({}) } as Response;
    });

    const onSubmit = jest.fn().mockResolvedValue(undefined);
    render(<ConnectorForm existingConnector={existingRoleConnector} onSubmit={onSubmit} />);

    expect(await screen.findByText(/ID: ab12cd34ef56/i)).toBeInTheDocument();
    const saveBtn = screen.getByRole('button', { name: /Save Changes/i });
    expect(saveBtn).toBeEnabled();

    // Switching iam_role -> oidc_role marks credentials dirty and requires re-testing
    fireEvent.click(screen.getByRole('button', { name: /OIDC Keyless/i }));
    expect(saveBtn).toBeDisabled();

    // Bundle failure surfaces alert cleanly and re-enables download button
    const bundleBtn = screen.getByRole('button', { name: /Download Static OIDC Bundle \(\.json\)/i });
    await act(async () => {
      fireEvent.click(bundleBtn);
    });
    expect(await screen.findByText(/OIDC bundle temporarily unavailable/i)).toBeInTheDocument();
    expect(bundleBtn).toBeEnabled();

    // Re-test succeeds -> Save Changes enables and submits oidc_role without externalId
    fireEvent.click(screen.getByRole('button', { name: /Test Connection/i }));
    expect(await screen.findByText(/Connected successfully!/i)).toBeInTheDocument();
    expect(saveBtn).toBeEnabled();

    await act(async () => {
      fireEvent.click(saveBtn);
    });
    expect(onSubmit).toHaveBeenCalledWith(
      expect.objectContaining({
        authMethod: 'oidc_role',
        accountId: '222233334444',
        roleArn: 'arn:aws:iam::222233334444:role/TesserakRole-ab12cd34ef56',
      })
    );
    expect(onSubmit.mock.calls[0][0].externalId).toBeUndefined();
  });

  test('Phase 5 edit mode supports existing oidc_role connector PATCH updates', async () => {
    const existingOidcConnector: Connector = {
      id: 'aws_oidc_edit_1',
      accountName: 'Prod OIDC',
      type: 'aws',
      authMethod: 'oidc_role',
      roleArn: 'arn:aws:iam::222233334444:role/TesserakRole-ab12cd34ef56',
      permissionTier: 'ReadOnlyAudit',
      credentialHint: 'arn:aws:iam::222233334444:role/TesserakRole-ab12cd34ef56',
      accountId: '222233334444',
      region: 'us-west-2',
      status: 'connected',
      createdAt: '2026-12-06T00:00:00Z',
      createdBy: 'ops@tesserak.io',
      lastUpdated: '2026-12-06T00:00:00Z',
    };

    global.fetch = jest.fn().mockImplementation(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/api/connections/onboarding-config')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ...DEFAULT_ONBOARDING_CONFIG,
            oidcIssuerUrl: 'https://id.tesserak.example.com',
            oidcReady: true,
            oidcLocalhostWarning: false,
            orgId: 'org-acme-1',
          }),
        } as Response;
      }
      return { ok: true, status: 200, json: async () => ({}) } as Response;
    });

    const onSubmit = jest.fn().mockResolvedValue(undefined);
    render(<ConnectorForm existingConnector={existingOidcConnector} onSubmit={onSubmit} />);

    expect(await screen.findByText(/ID: ab12cd34ef56/i)).toBeInTheDocument();
    expect(screen.getByText('org:org-acme-1:aws:222233334444')).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(/Account Name/i), {
      target: { value: 'Prod OIDC Updated' },
    });
    const saveBtn = screen.getByRole('button', { name: /Save Changes/i });
    expect(saveBtn).toBeEnabled();

    await act(async () => {
      fireEvent.click(saveBtn);
    });
    expect(onSubmit).toHaveBeenCalledWith(
      expect.objectContaining({
        authMethod: 'oidc_role',
        accountName: 'Prod OIDC Updated',
        accountId: '222233334444',
        roleArn: 'arn:aws:iam::222233334444:role/TesserakRole-ab12cd34ef56',
      })
    );
  });
});
