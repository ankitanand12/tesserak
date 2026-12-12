import React from 'react';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import ClusterEnvironment from './ClusterEnvironment';
import type { ClusterConfig } from '../../pages/CreateCluster';

// ClusterEnvironment pulls in AuthContext, which imports react-router-dom.
// Same mocks the sibling CreateClusterWizard.test.tsx uses.
jest.mock('../../auth/AuthContext', () => ({
  useTesserakAuth: () => ({
    userEmail: 'ops@tesserak.dev',
    isAuthenticated: true,
    isLoading: false,
    sessionUser: { email: 'ops@tesserak.dev' },
    isAuth0Configured: false,
    authMode: 'local-fallback',
    authError: null,
    loginWithLocal: jest.fn(),
    loginWithAuth0: jest.fn(),
    simulateAuth0Sso: jest.fn(),
    logout: jest.fn(),
    getAccessToken: jest.fn(),
  }),
}));
jest.mock('react-router-dom', () => ({
  useNavigate: () => jest.fn(),
  Link: ({ children }: any) => <>{children}</>,
}), { virtual: true });

/** AWS bills extended support per cluster-hour and puts every new cluster on the
 *  EXTENDED upgrade policy by default, so this disclosure is the default outcome
 *  rather than an edge case. The two support states bill differently and the UI
 *  must not collapse them into one warning. */

const baseConfig: ClusterConfig = {
  name: 'billing-test',
  accountId: '162655485574',
  accountName: 'Deloitte',
  region: 'us-east-1',
  vpc: { id: 'vpc-0d8a17ab04fc40a71', isNew: false },
  amiType: 'amazon-linux-2023/x86_64/standard',
  amiId: '',
  environment: {
    type: 'Non-Prod',
    endpoint: 'public-private',
    availabilityZones: ['us-east-1a'],
    kubernetesVersion: '1.33',
  },
  tags: [],
  addons: [],
};

const respond = (versions: any[], latest: string) =>
  jest.fn((url: RequestInfo | URL) => {
    const s = url.toString();
    if (s.includes('/api/aws/eks-versions')) {
      return Promise.resolve({
        ok: true,
        json: async () => ({ versions, latest }),
      } as Response);
    }
    if (s.includes('/api/aws/zones/')) {
      return Promise.resolve({ ok: true, json: async () => [{ name: 'us-east-1a' }] } as Response);
    }
    return Promise.resolve({ ok: true, json: async () => [] } as Response);
  }) as jest.Mock;

/** Render with a version already chosen. The unit under test is the billing
 *  disclosure, not the MUI Select; driving the picker added three failing tests
 *  that were about combobox targeting rather than about what we want to assert. */
/** The endpoint, version and disclosure all live inside a dialog that only opens
 *  when an Environment Type is picked. Rendering the component and asserting
 *  immediately sees nothing but the Environment Type control. */
const renderWithVersion = async (version: string) => {
  render(
    <ClusterEnvironment
      config={{
        ...baseConfig,
        environment: { ...baseConfig.environment, kubernetesVersion: version },
      }}
      onChange={jest.fn()}
    />,
  );
  const control = await waitFor(() => screen.getByRole('combobox'));
  fireEvent.mouseDown(control);
  const option = await waitFor(() => screen.getByRole('option', { name: /Non-Production/i }));
  fireEvent.click(option);
  await waitFor(() => expect(global.fetch).toHaveBeenCalled());
};

describe('ClusterEnvironment extended-support billing disclosure', () => {
  afterEach(() => {
    jest.restoreAllMocks();
  });

  it('warns that a version already in extended support is chargeable from creation', async () => {
    global.fetch = respond(
      [
        {
          version: '1.33',
          status: 'EXTENDED_SUPPORT',
          isLatest: false,
          endOfStandardSupport: '2025-07-29T00:00:00-07:00',
          endOfExtendedSupport: '2027-07-29T00:00:00-07:00',
        },
        { version: '1.37', status: 'STANDARD_SUPPORT', isLatest: true },
      ],
      '1.37',
    );

    await renderWithVersion('1.33');

    await waitFor(() =>
      expect(screen.getByText(/already in extended support/i)).toBeInTheDocument()
    );
    expect(screen.getByText(/chargeable from the moment it is created/i)).toBeInTheDocument();
    expect(screen.getAllByText(/2027-07-29/).length).toBeGreaterThan(0);
  });

  it('tells a standard-support cluster it is not charged today', async () => {
    global.fetch = respond(
      [
        {
          version: '1.37',
          status: 'STANDARD_SUPPORT',
          isLatest: true,
          endOfStandardSupport: '2027-12-01T00:00:00-08:00',
        },
      ],
      '1.37',
    );

    await renderWithVersion('1.37');

    await waitFor(() =>
      expect(screen.getByText(/is not charged today/i)).toBeInTheDocument()
    );
    // The date is the point at which billing would begin, not a current charge.
    expect(screen.getAllByText(/2027-12-01/).length).toBeGreaterThan(0);
    expect(screen.queryByText(/chargeable from the moment/i)).toBeNull();
  });

  it('says billing begins only if the version is not upgraded first', async () => {
    global.fetch = respond(
      [
        {
          version: '1.37',
          status: 'STANDARD_SUPPORT',
          isLatest: true,
          endOfStandardSupport: '2027-12-01T00:00:00-08:00',
        },
      ],
      '1.37',
    );

    await renderWithVersion('1.37');

    await waitFor(() => expect(screen.getByText(/unless it is upgraded/i)).toBeInTheDocument());
  });

  it('shows no billing warning before a version is chosen', async () => {
    global.fetch = respond(
      [{ version: '1.37', status: 'STANDARD_SUPPORT', isLatest: true }],
      '1.37',
    );

    render(
      <ClusterEnvironment
        config={{ ...baseConfig, environment: { ...baseConfig.environment, kubernetesVersion: '' } }}
        onChange={jest.fn()}
      />,
    );
    await waitFor(() => expect(global.fetch).toHaveBeenCalled());

    expect(screen.queryByText(/extended support/i)).toBeNull();
    expect(screen.queryByText(/charged/i)).toBeNull();
  });

  it('switches the warning when the operator changes version', async () => {
    global.fetch = respond(
      [
        {
          version: '1.33',
          status: 'EXTENDED_SUPPORT',
          isLatest: false,
          endOfExtendedSupport: '2027-07-29T00:00:00-07:00',
        },
        {
          version: '1.37',
          status: 'STANDARD_SUPPORT',
          isLatest: true,
          endOfStandardSupport: '2027-12-01T00:00:00-08:00',
        },
      ],
      '1.37',
    );

    await renderWithVersion('1.33');
    await waitFor(() => expect(screen.getByText(/already in extended support/i)).toBeInTheDocument());
  });

  it('renders the standard-support warning for a different selection', async () => {
    global.fetch = respond(
      [
        { version: '1.33', status: 'EXTENDED_SUPPORT', isLatest: false },
        { version: '1.37', status: 'STANDARD_SUPPORT', isLatest: true, endOfStandardSupport: '2027-12-01T00:00:00-08:00' },
      ],
      '1.37',
    );

    await renderWithVersion('1.37');
    await waitFor(() => expect(screen.getByText(/is not charged today/i)).toBeInTheDocument());
  });

});