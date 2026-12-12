import React from 'react';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import ClusterDetails from './ClusterDetails';
import ClusterTable from '../components/ClusterTable';
import { Cluster } from '../types/cluster';
import { clearSwrCache } from '../utils/swrCache';

jest.setTimeout(150000);

const mockNavigate = jest.fn();

jest.mock(
  'react-router-dom',
  () => ({
    useNavigate: () => mockNavigate,
    useParams: () => ({ clusterName: 'tesserak' }),
  }),
  { virtual: true }
);

// Driven through globals because CRA resets mocks between tests and the Observability &
// Access panel gates on the workspace role (`ClusterAccessPanel` is owner-only).
const setAccessRole = (baseRole?: string) => {
  if (baseRole === undefined) {
    delete (globalThis as unknown as { __tesserakBaseRole?: string }).__tesserakBaseRole;
  } else {
    (globalThis as unknown as { __tesserakBaseRole?: string }).__tesserakBaseRole = baseRole;
  }
};

jest.mock('../auth/AuthContext', () => ({
  useTesserakAuth: () => ({
    userEmail: 'test@tesserak.dev',
    canPlatform: () => true,
    activeOrg: {
      id: 'org-1',
      slug: 'test-org',
      name: 'Test Org',
      isPersonal: false,
      baseRole: (globalThis as unknown as { __tesserakBaseRole?: string }).__tesserakBaseRole ?? 'owner',
    },
  }),
}));

const sampleClusterDetail = {
  name: 'tesserak',
  accountId: '162655485574',
  region: 'us-east-1',
  status: 'ACTIVE',
  stateStatus: 'synced',
  awsMissing: false,
  cluster: {
    name: 'tesserak',
    arn: 'arn:aws:eks:us-east-1:162655485574:cluster/tesserak',
    createdAt: '2026-11-25T13:00:00Z',
    version: '1.34',
    platformVersion: 'eks.5',
    endpoint: 'https://ABCDEF123456.gr7.us-east-1.eks.amazonaws.com',
    roleArn: 'arn:aws:iam::162655485574:role/tesserak-eks-role',
    status: 'ACTIVE',
    certificateAuthority: 'LS0tLS1CRUdJTiBDRVJUSUZJQ0FURS0tLS0t',
    oidcIssuer: 'https://oidc.eks.us-east-1.amazonaws.com/id/EXAMPLED539D4633E53DE1B716D3041E',
    logging: [
      { types: ['api', 'audit'], enabled: true },
      { types: ['scheduler'], enabled: false },
    ],
    encryptionConfig: [
      {
        resources: ['secrets'],
        provider: { keyArn: 'arn:aws:kms:us-east-1:162655485574:key/kms-123' },
      },
    ],
    accessConfig: {
      authenticationMode: 'API_AND_CONFIG_MAP',
      bootstrapClusterCreatorAdminPermissions: true,
    },
    upgradePolicy: { supportType: 'STANDARD' },
    health: { issues: [] },
  },
  networking: {
    vpc: {
      vpcId: 'vpc-0d8a17ab04fc40a71',
      name: 'tesserak-vpc',
      cidrBlock: '10.0.0.0/16',
      isDefault: false,
    },
    subnets: [
      {
        subnetId: 'subnet-111aaa',
        name: 'private-a',
        cidrBlock: '10.0.1.0/24',
        availabilityZone: 'us-east-1a',
        mapPublicIpOnLaunch: false,
        isPublic: false,
        availableIpAddressCount: 248,
      },
      {
        subnetId: 'subnet-222bbb',
        name: 'public-a',
        cidrBlock: '10.0.2.0/24',
        availabilityZone: 'us-east-1a',
        mapPublicIpOnLaunch: true,
        isPublic: true,
        availableIpAddressCount: 240,
      },
    ],
    securityGroups: [
      {
        groupId: 'sg-0cluster123',
        groupName: 'eks-cluster-sg-tesserak',
        description: 'EKS created security group',
        isClusterSecurityGroup: true,
      },
    ],
    clusterSecurityGroupId: 'sg-0cluster123',
    endpointPublicAccess: true,
    endpointPrivateAccess: true,
    publicAccessCidrs: ['0.0.0.0/0'],
    kubernetesNetworkConfig: {
      serviceIpv4Cidr: '10.100.0.0/16',
      ipFamily: 'ipv4',
    },
  },
  nodegroups: [
    {
      nodegroupName: 'ng-workers',
      nodegroupArn: 'arn:aws:eks:us-east-1:162655485574:nodegroup/tesserak/ng-workers/ng-123',
      status: 'ACTIVE',
      instanceTypes: ['t3.medium'],
      amiType: 'AL2023_x86_64_STANDARD',
      capacityType: 'ON_DEMAND',
      diskSize: 20,
      version: '1.34',
      releaseVersion: '1.34.1-20261119',
      nodeRole: 'arn:aws:iam::162655485574:role/tesserak-node-role',
      scalingConfig: { minSize: 1, desiredSize: 2, maxSize: 4 },
      subnets: ['subnet-111aaa', 'subnet-222bbb'],
      resources: { autoScalingGroups: [{ name: 'eks-ng-workers-asg-1' }] },
      labels: { workload: 'general' },
      taints: [{ key: 'dedicated', value: 'gpu', effect: 'NO_SCHEDULE' }],
      updateConfig: { maxUnavailable: 1, updateStrategy: 'DEFAULT' },
      tags: { ManagedBy: 'Tesserak' },
      updateHistory: [{ id: 'ng-upd-1', type: 'VersionUpdate', status: 'Successful', createdAt: '2026-11-25T13:05:00Z' }],
    },
  ],
  workerNodes: [
    {
      instanceId: 'i-0worker123456',
      name: 'tesserak-ng-node-1',
      nodeName: 'ip-10-0-1-42.ec2.internal',
      nodegroupName: 'ng-workers',
      instanceType: 't3.medium',
      capacityType: 'ON_DEMAND',
      availabilityZone: 'us-east-1a',
      subnetId: 'subnet-111aaa',
      amiId: 'ami-0134recommended',
      architecture: 'amd64',
      operatingSystem: 'linux',
      osImage: 'Amazon Linux 2023.10',
      kernelVersion: '6.12.115-140.210.amzn2023.x86_64',
      containerRuntimeVersion: 'containerd://2.1.7',
      kubeletVersion: 'v1.34.1-eks',
      privateIpAddress: '10.0.1.42',
      state: 'running',
      k8sStatus: 'Ready',
      createdAt: '2026-11-25T13:02:00Z',
      allocation: {
        cpu: {
          capacityMillicores: 2000,
          allocatableMillicores: 1930,
          systemReservedMillicores: 70,
          workloadReservedMillicores: 250,
          availableMillicores: 1680,
        },
        memory: {
          capacityBytes: 4294967296,
          allocatableBytes: 3758096384,
          systemReservedBytes: 536870912,
          workloadReservedBytes: 268435456,
          availableBytes: 3489660928,
        },
        pods: { max: 17, used: 1, available: 16 },
        ephemeralStorage: {
          capacityBytes: 21474836480,
          allocatableBytes: 19327352832,
          systemReservedBytes: 2147483648,
          availableBytes: 19327352832,
        },
      },
      conditions: [
        { type: 'Ready', status: 'True', message: 'kubelet is posting ready status' },
      ],
      taints: [],
      labels: { 'kubernetes.io/hostname': 'ip-10-0-1-42.ec2.internal' },
      annotations: { 'node.alpha.kubernetes.io/ttl': '0' },
      rawNode: { kind: 'Node', metadata: { name: 'ip-10-0-1-42.ec2.internal' } },
    },
  ],
  pods: [
    {
      name: 'demo-app-pod-1',
      namespace: 'default',
      status: 'Running',
      phase: 'Running',
      ready: '1/1',
      restarts: 0,
      podIp: '10.0.1.88',
      hostIp: '10.0.1.42',
      nodeName: 'ip-10-0-1-42.ec2.internal',
      createdAt: '2026-11-25T13:10:00Z',
      lastTransitionTime: '2026-11-25T13:10:30Z',
      controlledBy: [{ kind: 'ReplicaSet', name: 'demo-app-rs-abc' }],
      qosClass: 'Burstable',
      serviceAccountName: 'default',
      conditions: [{ type: 'Ready', status: 'True', lastTransitionTime: '2026-11-25T13:10:30Z' }],
      containers: [
        {
          name: 'demo-app',
          image: 'nginx:1.26.1',
          ready: true,
          started: true,
          restartCount: 0,
          state: { status: 'Running', startedAt: '2026-11-25T13:10:25Z' },
          ports: [{ containerPort: 80, protocol: 'TCP' }],
        },
      ],
      raw: { kind: 'Pod', metadata: { name: 'demo-app-pod-1', namespace: 'default' } },
    },
  ],
  fargateProfiles: [],
  addons: [
    {
      addonName: 'vpc-cni',
      addonVersion: 'v1.22.4-eksbuild.14',
      status: 'ACTIVE',
      health: { issues: [] },
    },
  ],
  communityAddons: [
    {
      id: 'ingress-nginx',
      name: 'Ingress NGINX',
      releaseName: 'ingress-nginx',
      namespace: 'ingress-nginx',
      chart: 'ingress-nginx',
      version: '4.12.1',
      requestedVersion: '4.12.1',
      status: 'NOT_INSTALLED',
      source: 'requested',
      details: 'Selected during setup; click Install via Helm to deploy onto cluster.',
    },
  ],
  updateHistory: [
    {
      id: 'upd-12345',
      type: 'VersionUpdate',
      status: 'Successful',
      createdAt: '2026-11-25T13:15:00Z',
    },
  ],
  localState: {
    lastUpdated: '2026-11-25T13:20:00Z',
    history: [
      { timestamp: '2026-11-25T13:01:00Z', type: 'cluster_created', details: {} },
    ],
    differences: [],
  },
  tags: {
    env: 'non-prod',
    owner: 'platform',
  },
};

describe('ClusterTable clickable navigation', () => {
  const sampleRows: Cluster[] = [
    {
      name: 'tesserak',
      accountId: '162655485574',
      region: 'us-east-1',
      status: 'ACTIVE',
      version: '1.34',
      endpoint: 'https://eks.example.com',
      stateStatus: 'synced',
      createdAt: '2026-11-25T13:00:00Z',
    },
  ];

  test('clicking row invokes onSelectCluster while Sync and Delete stop propagation', () => {
    const onSelect = jest.fn();
    const onSync = jest.fn();
    const onDelete = jest.fn();

    render(
      <ClusterTable
        clusters={sampleRows}
        onSelectCluster={onSelect}
        onSyncCluster={onSync}
        onDeleteCluster={onDelete}
      />
    );

    fireEvent.click(screen.getByLabelText('Sync tesserak'));
    expect(onSync).toHaveBeenCalledWith('tesserak');
    expect(onSelect).not.toHaveBeenCalled();

    fireEvent.click(screen.getByLabelText('Delete tesserak'));
    expect(screen.getByText('Delete EKS Cluster?')).toBeInTheDocument();
    expect(onSelect).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));

    fireEvent.click(screen.getByText('tesserak'));
    expect(onSelect).toHaveBeenCalledWith('tesserak');
  });
});

describe('ClusterDetails page', () => {
  beforeEach(() => {
    clearSwrCache();
    mockNavigate.mockReset();
    localStorage.clear();
    setAccessRole('owner');
  });

  afterEach(() => {
    jest.restoreAllMocks();
    setAccessRole(undefined);
  });

  test('renders AWS EKS control plane, compute, networking, observability, history, and tags tabs', async () => {
    const fetchMock = jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.endsWith('/access-status')) {
        return {
          ok: true,
          json: async () => ({
            available: true,
            supported: true,
            reason: '',
            authMode: 'API_AND_CONFIG_MAP',
            principalArn: 'arn:aws:iam::162655485574:role/tesserak-eks-role',
            entryExists: true,
            currentLevel: 'cluster_admin',
            associatedPolicyArns: ['arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy'],
            levels: {},
            eksctlCommand: '',
            awsAuthSnippet: '',
          }),
        } as Response;
      }
      if (url.endsWith('/access-audit')) {
        return { ok: true, json: async () => ({ entries: [] }) } as Response;
      }
      if (url.endsWith('/clusters/tesserak/sync') && init?.method === 'POST') {
        return {
          ok: true,
          json: async () => ({ message: 'Cluster synced' }),
        } as Response;
      }
      if (url.includes('/api/aws/eks-ami/162655485574/us-east-1')) {
        return {
          ok: true,
          json: async () => ({ amiId: 'ami-0134recommended', kubernetesVersion: '1.34' }),
        } as Response;
      }
      if (url.endsWith('/clusters/tesserak/nodegroups') && init?.method === 'POST') {
        return {
          ok: true,
          json: async () => ({ nodegroupName: 'tesserak-ng', status: 'CREATING' }),
        } as Response;
      }
      if (url.endsWith('/clusters/tesserak/nodegroups/ng-workers') && init?.method === 'PATCH') {
        return {
          ok: true,
          json: async () => ({ id: 'upd-scale-1', status: 'InProgress' }),
        } as Response;
      }
      if (url.endsWith('/clusters/tesserak/nodegroups/ng-workers') && init?.method === 'DELETE') {
        return {
          ok: true,
          json: async () => ({ nodegroupName: 'ng-workers', status: 'DELETING' }),
        } as Response;
      }
      if (url.endsWith('/clusters/tesserak')) {
        return {
          ok: true,
          json: async () => sampleClusterDetail,
        } as Response;
      }
      return {
        ok: false,
        json: async () => ({ detail: `Unexpected URL ${url}` }),
      } as Response;
    });
    global.fetch = fetchMock as any;

    render(<ClusterDetails />);

    // Overview & Config tab (default tab 0)
    await waitFor(() => {
      expect(screen.getByText('arn:aws:eks:us-east-1:162655485574:cluster/tesserak')).toBeInTheDocument();
    });
    expect(screen.getByText('State Synced')).toBeInTheDocument();
    expect(screen.getByText('https://ABCDEF123456.gr7.us-east-1.eks.amazonaws.com')).toBeInTheDocument();

    // Compute & Add-ons tab (tab 1): Nodes table hides Instance ID column like AWS Console
    fireEvent.click(screen.getByRole('tab', { name: /Compute & Add-ons/i }));
    expect(screen.getAllByText('ng-workers').length).toBeGreaterThan(0);
    expect(screen.queryByText('i-0worker123456')).not.toBeInTheDocument();
    expect(screen.getAllByText('demo-app-pod-1').length).toBeGreaterThan(0);
    expect(screen.getByText('10.0.1.88')).toBeInTheDocument();
    expect(screen.getByText('vpc-cni')).toBeInTheDocument();
    expect(screen.getByText('v1.22.4-eksbuild.14')).toBeInTheDocument();

    // Add Node Group dialog
    fireEvent.click(screen.getByRole('button', { name: 'Add Node Group' }));
    await waitFor(
      () => {
        expect(screen.getByDisplayValue('ami-0134recommended')).toBeInTheDocument();
      },
      { timeout: 3000 }
    );
    fireEvent.click(screen.getByRole('button', { name: 'Create Node Group' }));
    await waitFor(
      () => {
        expect(screen.getByText('Node group "tesserak-ng" creation initiated on AWS EKS.')).toBeInTheDocument();
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
      },
      { timeout: 10000 }
    );

    // Scale Node Group dialog
    fireEvent.click(await screen.findByRole('button', { name: 'Scale' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Apply Scaling' }));
    await waitFor(
      () => {
        expect(screen.getByText('Scaling update started for node group "ng-workers".')).toBeInTheDocument();
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
      },
      { timeout: 10000 }
    );

    // Delete Node Group dialog
    fireEvent.click(await screen.findByRole('button', { name: 'Delete' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Confirm Delete' }));
    await waitFor(
      () => {
        expect(screen.getByText('Node group "ng-workers" deletion initiated.')).toBeInTheDocument();
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
      },
      { timeout: 10000 }
    );

    // Networking tab (tab 2)
    fireEvent.click(await screen.findByRole('tab', { name: /Networking/i }));
    expect(screen.getByText('tesserak-vpc (vpc-0d8a17ab04fc40a71)')).toBeInTheDocument();
    expect(screen.getByText('sg-0cluster123')).toBeInTheDocument();
    expect(screen.getByText('10.100.0.0/16 (ipv4)')).toBeInTheDocument();

    // Observability & Access tab (tab 3)
    fireEvent.click(screen.getByRole('tab', { name: /Observability & Access/i }));
    expect(screen.getByText('api: Enabled')).toBeInTheDocument();
    expect(screen.getByText('API_AND_CONFIG_MAP')).toBeInTheDocument();
    expect(
      screen.getByText('https://oidc.eks.us-east-1.amazonaws.com/id/EXAMPLED539D4633E53DE1B716D3041E')
    ).toBeInTheDocument();
    // Owners manage the connector's EKS access entry here, while access still works.
    await waitFor(() => {
      expect(screen.getByText('Connector EKS Access')).toBeInTheDocument();
    });
    expect(screen.getByTestId('cluster-access-level')).toHaveTextContent('Cluster Admin');
    expect(fetchMock.mock.calls.some(([input]) => String(input).endsWith('/access-status'))).toBe(true);


    // Update & State History tab (tab 4)
    fireEvent.click(screen.getByRole('tab', { name: /Update & State History/i }));
    expect(screen.getByText('VersionUpdate')).toBeInTheDocument();
    expect(screen.getByText('cluster_created')).toBeInTheDocument();

    // Tags tab (tab 5)
    fireEvent.click(screen.getByRole('tab', { name: /Tags/i }));
    expect(screen.getByText('env')).toBeInTheDocument();
    expect(screen.getByText('non-prod')).toBeInTheDocument();

    // Sync AWS State button triggers POST /clusters/tesserak/sync and shows confirmation banner
    fireEvent.click(screen.getByRole('button', { name: 'Sync AWS State' }));
    await waitFor(() => {
      expect(screen.getByText('Synchronized "tesserak" with live AWS EKS state.')).toBeInTheDocument();
    });
  });

  // The access entry is shared by every workspace member, so a member must not even be
  // offered the control — nor trigger the reads that would reveal the connector's principal.
  test('non-owners see no connector access controls in Observability & Access', async () => {
    setAccessRole('admin');
    const accessRequests: string[] = [];
    global.fetch = (async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/access-status') || url.endsWith('/access-audit')) accessRequests.push(url);
      if (url.endsWith('/clusters/tesserak')) {
        return { ok: true, json: async () => sampleClusterDetail } as Response;
      }
      return { ok: false, status: 404, json: async () => ({}), text: async () => '' } as Response;
    }) as any;

    render(<ClusterDetails />);
    await waitFor(() => {
      expect(screen.getByText('arn:aws:eks:us-east-1:162655485574:cluster/tesserak')).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('tab', { name: /Observability & Access/i }));

    // The tab still renders its own content for everyone.
    expect(screen.getByText('API_AND_CONFIG_MAP')).toBeInTheDocument();
    expect(screen.queryByText('Connector EKS Access')).toBeNull();
    expect(screen.queryByRole('button', { name: /Update Access|Grant Access|Revoke Access/ })).toBeNull();
    expect(accessRequests).toEqual([]);
  });

  // ClusterDetails rebuilds the `cluster` prop as a fresh literal on every render, so an
  // effect keyed on that object would refetch on any unrelated page re-render.
  test('parent re-renders do not refetch the connector access status', async () => {
    const statusCalls: string[] = [];
    global.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith('/access-status')) {
        statusCalls.push(url);
        return {
          ok: true,
          json: async () => ({
            available: true,
            supported: true,
            reason: '',
            authMode: 'API_AND_CONFIG_MAP',
            principalArn: 'arn:aws:iam::162655485574:role/tesserak-eks-role',
            entryExists: true,
            currentLevel: 'cluster_admin',
            associatedPolicyArns: ['arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy'],
            levels: {},
            eksctlCommand: '',
            awsAuthSnippet: '',
          }),
        } as Response;
      }
      if (url.endsWith('/access-audit')) {
        return { ok: true, json: async () => ({ entries: [] }) } as Response;
      }
      if (url.endsWith('/clusters/tesserak/sync') && init?.method === 'POST') {
        return { ok: true, json: async () => ({ message: 'Cluster synced' }) } as Response;
      }
      if (url.endsWith('/clusters/tesserak')) {
        return { ok: true, json: async () => sampleClusterDetail } as Response;
      }
      return { ok: false, status: 404, json: async () => ({}), text: async () => '' } as Response;
    }) as any;

    render(<ClusterDetails />);
    await waitFor(() => {
      expect(screen.getByText('arn:aws:eks:us-east-1:162655485574:cluster/tesserak')).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole('tab', { name: /Observability & Access/i }));
    await waitFor(() => expect(screen.getByText('Connector EKS Access')).toBeInTheDocument());
    const afterMount = statusCalls.length;
    expect(afterMount).toBe(1);

    // `Sync AWS State` re-renders the page without leaving the Observability & Access tab.
    fireEvent.click(screen.getByRole('button', { name: /Sync AWS State/i }));
    await waitFor(() => {
      expect(screen.getByText(/Synchronized "tesserak" with live AWS EKS state\./)).toBeInTheDocument();
    });

    expect(statusCalls.length).toBe(afterMount);
    expect(screen.getByText('Connector EKS Access')).toBeInTheDocument();
  });

  test('opens clickable Node Inspector with Instance ID, 10 pods per page pagination, and Raw JSON view', async () => {
    const paginatedDetail = {
      ...sampleClusterDetail,
      pods: [
        ...sampleClusterDetail.pods,
        ...Array.from({ length: 14 }, (_, idx) => ({
          name: `worker-pod-${idx + 2}`,
          namespace: 'kube-system',
          status: 'Running',
          phase: 'Running',
          ready: '1/1',
          restarts: 0,
          podIp: `10.0.1.${100 + idx}`,
          nodeName: 'ip-10-0-1-42.ec2.internal',
          createdAt: '2026-11-25T13:09:00Z',
        })),
      ],
    };
    global.fetch = jest.fn(async () => ({
      ok: true,
      json: async () => paginatedDetail,
    })) as any;

    render(<ClusterDetails />);

    fireEvent.click(await screen.findByRole('tab', { name: /Compute & Add-ons/i }));
    const nodeButtons = screen.getAllByRole('button', { name: 'ip-10-0-1-42.ec2.internal' });
    fireEvent.click(nodeButtons[0]);

    const dialog = await screen.findByRole('dialog');
    expect(await within(dialog).findByText('6.12.115-140.210.amzn2023.x86_64')).toBeInTheDocument();
    expect(within(dialog).getByText('i-0worker123456')).toBeInTheDocument();
    expect(within(dialog).getByText('Capacity allocation')).toBeInTheDocument();
    expect(within(dialog).getByText('Pods on Node (15)')).toBeInTheDocument();
    expect(within(dialog).getByText('1–10 of 15')).toBeInTheDocument();
    expect(within(dialog).queryByText('worker-pod-15')).not.toBeInTheDocument();

    fireEvent.click(within(dialog).getByRole('button', { name: 'Pods page 2' }));
    expect(within(dialog).getByText('11–15 of 15')).toBeInTheDocument();
    expect(within(dialog).getByText('worker-pod-15')).toBeInTheDocument();

    fireEvent.click(within(dialog).getByRole('button', { name: 'Raw view' }));
    expect(within(dialog).getByText(/RAW KUBERNETES NODE/i)).toBeInTheDocument();
  });

  const createNodeGroupAndPodFetchMock = () =>
    jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/api/aws/eks-ami/162655485574/us-east-1')) {
        return {
          ok: true,
          json: async () => ({ amiId: 'ami-0134recommended', kubernetesVersion: '1.34' }),
        } as Response;
      }
      if (url.includes('/pods/default/demo-app-pod-1/restart') && init?.method === 'POST') {
        return {
          ok: true,
          json: async () => ({
            status: 'restarting',
            message: 'Pod "demo-app-pod-1" in namespace "default" restart triggered.',
          }),
        } as Response;
      }
      if (url.includes('/community-addons') && init?.method === 'POST') {
        return {
          ok: true,
          json: async () => ({
            id: 'ingress-nginx',
            name: 'Ingress NGINX',
            namespace: 'ingress-nginx',
            status: 'installed',
          }),
        } as Response;
      }
      if (url.includes('/pods/default/demo-app-pod-1/events')) {
        return {
          ok: true,
          json: async () => ({
            events: [
              {
                type: 'Warning',
                reason: 'BackOff',
                count: 2,
                source: 'kubelet',
                message: 'Back-off restarting failed container',
                lastSeen: '2026-11-25T13:12:00Z',
              },
            ],
          }),
        } as Response;
      }
      if (url.includes('/pods/default/demo-app-pod-1') && init?.method === 'DELETE') {
        return {
          ok: true,
          json: async () => ({
            status: 'deleting',
            message: 'Pod "demo-app-pod-1" in namespace "default" deletion requested.',
          }),
        } as Response;
      }
      return {
        ok: true,
        json: async () => sampleClusterDetail,
      } as Response;
    });

  test('displays Public/Private subnet labels when adding nodegroup and opens Node Group details', async () => {
    global.fetch = createNodeGroupAndPodFetchMock() as any;

    render(<ClusterDetails />);
    fireEvent.click(await screen.findByRole('tab', { name: /Compute & Add-ons/i }));

    // 1. Add Node Group dialog labels Public/Private worker subnets clearly,
    //    and preselects only the private ones (preselecting all of them reproduces
    //    Ec2SubnetInvalidConfiguration whenever a subnet lacks auto-assign public IP).
    fireEvent.click(screen.getByRole('button', { name: 'Add Node Group' }));
    const ngDialog = await screen.findByRole('dialog');
    expect(within(ngDialog).getByText('private-a (subnet-111aaa) · Private')).toBeInTheDocument();
    expect(within(ngDialog).queryByText('public-a (subnet-222bbb) · Public')).not.toBeInTheDocument();

    fireEvent.mouseDown(within(ngDialog).getByLabelText('Worker Subnets'));
    expect(await screen.findByText('public-a (subnet-222bbb)')).toBeInTheDocument();
    expect(screen.getByText('Public')).toBeInTheDocument();

    fireEvent.click(within(ngDialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument(), { timeout: 10000 });

    // 2. Clickable Node Group details modal with AWS EKS tabs
    fireEvent.click(screen.getByRole('button', { name: 'ng-workers' }));
    const ngDetails = await screen.findByRole('dialog');
    expect(within(ngDetails).getByText('Node group configuration')).toBeInTheDocument();
    expect(
      within(ngDetails).getByText('arn:aws:eks:us-east-1:162655485574:nodegroup/tesserak/ng-workers/ng-123')
    ).toBeInTheDocument();
    expect(within(ngDetails).getByText('Private')).toBeInTheDocument();
    expect(within(ngDetails).getByText('Public')).toBeInTheDocument();

    fireEvent.click(within(ngDetails).getByRole('tab', { name: /Kubernetes labels/i }));
    expect(within(ngDetails).getByText('workload')).toBeInTheDocument();
    fireEvent.click(within(ngDetails).getByRole('tab', { name: /Kubernetes taints/i }));
    expect(within(ngDetails).getByText('dedicated')).toBeInTheDocument();
    fireEvent.click(within(ngDetails).getByRole('tab', { name: /Update history/i }));
    expect(within(ngDetails).getByText('ng-upd-1')).toBeInTheDocument();
    fireEvent.click(within(ngDetails).getByRole('tab', { name: /Tags/i }));
    expect(within(ngDetails).getByText('ManagedBy')).toBeInTheDocument();
    fireEvent.click(within(ngDetails).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument(), { timeout: 10000 });
  });

  test('opens Pod details modal with live events, raw view, Restart/Delete and installs Community Add-on', async () => {
    global.fetch = createNodeGroupAndPodFetchMock() as any;

    render(<ClusterDetails />);
    fireEvent.click(await screen.findByRole('tab', { name: /Compute & Add-ons/i }));

    // 3. Clickable Pod details modal with containers, live events, raw view, Restart & Delete actions
    fireEvent.click(screen.getByRole('button', { name: 'demo-app-pod-1' }));
    const podDetails = await screen.findByRole('dialog');
    expect(within(podDetails).getByText('ReplicaSet/demo-app-rs-abc')).toBeInTheDocument();
    expect(within(podDetails).getByText('Containers (1)')).toBeInTheDocument();
    expect(within(podDetails).getByText('nginx:1.26.1')).toBeInTheDocument();
    expect(await within(podDetails).findByText('BackOff', {}, { timeout: 5000 })).toBeInTheDocument();
    expect(within(podDetails).getByText('Back-off restarting failed container')).toBeInTheDocument();

    fireEvent.click(within(podDetails).getByRole('button', { name: 'Raw view' }));
    expect(within(podDetails).getByText(/RAW KUBERNETES POD MANIFEST/i)).toBeInTheDocument();
    fireEvent.click(within(podDetails).getByRole('button', { name: 'Structured view' }));

    // Trigger Restart Pod with confirmation
    fireEvent.click(within(podDetails).getByRole('button', { name: 'Restart Pod' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Confirm Restart Pod' }, { timeout: 5000 }));
    expect(
      await screen.findByText('Pod "demo-app-pod-1" in namespace "default" restart triggered.', {}, { timeout: 10000 })
    ).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument(), { timeout: 10000 });

    // Trigger Delete Pod from table row with confirmation
    fireEvent.click(screen.getByRole('button', { name: 'Delete pod demo-app-pod-1' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Confirm Delete Pod' }, { timeout: 5000 }));
    expect(
      await screen.findByText('Pod "demo-app-pod-1" in namespace "default" deletion requested.', {}, { timeout: 10000 })
    ).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument(), { timeout: 10000 });

    // 4. Community / Helm Add-ons section renders requested Ingress NGINX & allows Helm install
    expect(screen.getByText('Community / Helm Add-ons (1)')).toBeInTheDocument();
    expect(screen.getByText('Ingress NGINX')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Install via Helm' }));
    expect(
      await screen.findByText(
        'Installed community add-on "Ingress NGINX" via Helm in namespace "ingress-nginx".',
        {},
        { timeout: 10000 }
      )
    ).toBeInTheDocument();
  });

  const setupMultiAddonTest = (opts: boolean | { holdConcurrentInstalls?: boolean; holdUninstall?: boolean } = false) => {
    const holdConcurrentInstalls = typeof opts === 'boolean' ? opts : Boolean(opts.holdConcurrentInstalls);
    const holdUninstall = typeof opts === 'boolean' ? false : Boolean(opts.holdUninstall);
    let resolveFirstInstall: ((value: Response) => void) | null = null;
    let resolveSecondInstall: ((value: Response) => void) | null = null;
    let resolveUninstallReq: ((value: Response) => void) | null = null;
    const postedBodies: Array<{ addonId: string; valuesYaml?: string }> = [];

    const multiAddonDetail = {
      ...sampleClusterDetail,
      communityAddons: [
        {
          id: 'ingress-nginx',
          name: 'Ingress NGINX',
          releaseName: 'ingress-nginx',
          namespace: 'ingress-nginx',
          chart: 'ingress-nginx',
          version: '4.12.1',
          status: 'NOT_INSTALLED',
          details: 'Ready to install.',
        },
        {
          id: 'metrics-server',
          name: 'Metrics Server',
          releaseName: 'metrics-server',
          namespace: 'kube-system',
          chart: 'metrics-server',
          version: '3.12.2',
          status: 'NOT_INSTALLED',
          details: 'Ready to install.',
        },
        {
          id: 'argo-cd',
          name: 'Argo CD',
          releaseName: 'argocd',
          namespace: 'argocd',
          chart: 'argo-cd',
          version: '7.8.0',
          status: 'DEPLOYED',
          details: 'Release "argocd" has been upgraded.',
          logs: '$ helm upgrade --install argocd argo/argo-cd -n argocd\nRelease "argocd" deployed.',
          notes: 'Argo CD installed successfully.',
          presetValuesYaml: 'server:\n  ingress:\n    enabled: true\n',
          accessHints: ['Configure server.ingress.hosts in custom values.yaml for your domain.'],
        },
      ],
    };

    const fetchMock = jest.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/community-addons/argo-cd/details')) {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            id: 'argo-cd',
            releaseName: 'argocd',
            namespace: 'argocd',
            helmStatus: { status: 'deployed', last_deployed: '2026-11-27T15:00:00Z' },
            notes: 'Argo CD installed successfully.',
            presetValuesYaml: 'server:\n  ingress:\n    enabled: true\n',
            accessHints: ['Configure server.ingress.hosts in custom values.yaml for your domain.'],
            logs: '$ helm upgrade --install argocd argo/argo-cd -n argocd\nRelease "argocd" deployed.',
            resources: {
              pods: [],
              services: [
                {
                  name: 'argocd-server',
                  type: 'LoadBalancer',
                  clusterIP: '10.100.1.10',
                  externalEndpoints: ['a123.elb.us-east-1.amazonaws.com'],
                  ports: ['443/TCP'],
                },
              ],
              ingresses: [],
            },
            events: [
              {
                type: 'Normal',
                reason: 'Scheduled',
                involvedKind: 'Pod',
                involvedName: 'argocd-server-0',
                message: 'Successfully assigned argocd/argocd-server-0',
                lastSeen: '2026-11-27T15:00:00Z',
              },
            ],
          }),
        } as Response);
      }
      if (url.includes('/community-addons/argo-cd') && init?.method === 'DELETE') {
        if (holdUninstall && !resolveUninstallReq) {
          return new Promise<Response>((resolve) => {
            resolveUninstallReq = resolve;
          });
        }
        return Promise.resolve({
          ok: true,
          json: async () => ({
            status: 'uninstalled',
            id: 'argo-cd',
            logs: '$ helm uninstall argocd -n argocd\nrelease "argocd" uninstalled',
            message: 'release "argocd" uninstalled',
          }),
        } as Response);
      }
      if (url.includes('/community-addons') && init?.method === 'POST') {
        const parsed = JSON.parse(String(init.body || '{}'));
        postedBodies.push(parsed);
        if (holdConcurrentInstalls && parsed.addonId === 'ingress-nginx' && !resolveFirstInstall) {
          return new Promise<Response>((resolve) => {
            resolveFirstInstall = resolve;
          });
        }
        if (holdConcurrentInstalls && parsed.addonId === 'metrics-server' && !resolveSecondInstall) {
          return new Promise<Response>((resolve) => {
            resolveSecondInstall = resolve;
          });
        }
        return Promise.resolve({
          ok: true,
          json: async () => ({ id: parsed.addonId, namespace: 'argocd', status: 'installed' }),
        } as Response);
      }
      return Promise.resolve({
        ok: true,
        json: async () => multiAddonDetail,
      } as Response);
    });
    global.fetch = fetchMock as any;

    return {
      postedBodies,
      resolveFirst: (resp: Response) => resolveFirstInstall?.(resp),
      resolveSecond: (resp: Response) => resolveSecondInstall?.(resp),
      resolveUninstall: (resp: Response) => resolveUninstallReq?.(resp),
    };
  };

  test('tracks concurrent Helm install loading per add-on independently', async () => {
    const ctx = setupMultiAddonTest(true);

    render(<ClusterDetails />);
    fireEvent.click(await screen.findByRole('tab', { name: /Compute & Add-ons/i }));

    // Clicking second add-on must keep first button in disabled "Installing..." state
    const installButtons = screen.getAllByRole('button', { name: 'Install via Helm' });
    expect(installButtons).toHaveLength(2);
    fireEvent.click(installButtons[0]);
    fireEvent.click(installButtons[1]);

    await waitFor(
      () => {
        const installingBtns = screen.getAllByRole('button', { name: 'Installing...' });
        expect(installingBtns).toHaveLength(2);
        expect(installingBtns[0]).toBeDisabled();
        expect(installingBtns[1]).toBeDisabled();
      },
      { timeout: 15000, interval: 200 }
    );

    ctx.resolveFirst({
      ok: true,
      json: async () => ({ id: 'ingress-nginx', namespace: 'ingress-nginx', status: 'installed' }),
    } as Response);
    ctx.resolveSecond({
      ok: true,
      json: async () => ({ id: 'metrics-server', namespace: 'kube-system', status: 'installed' }),
    } as Response);
    await waitFor(
      () => expect(screen.queryByRole('button', { name: 'Installing...' })).not.toBeInTheDocument(),
      { timeout: 15000, interval: 200 }
    );
  });

  test('opens AWS & Community add-on details modals with logs, events, domain hints, custom values, and uninstall', async () => {
    const ctx = setupMultiAddonTest(false);

    render(<ClusterDetails />);
    fireEvent.click(await screen.findByRole('tab', { name: /Compute & Add-ons/i }));

    // 1. Click AWS Add-on name to inspect AWS Add-on Details modal
    fireEvent.click(screen.getByRole('button', { name: 'vpc-cni' }));
    const awsAddonModal = await screen.findByRole('dialog');
    expect(within(awsAddonModal).getByRole('tab', { name: 'Details & Configuration' })).toBeInTheDocument();
    expect(within(awsAddonModal).getAllByText('v1.22.4-eksbuild.14').length).toBeGreaterThan(0);
    fireEvent.click(within(awsAddonModal).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument(), { timeout: 10000 });

    // 2. Click Community Add-on (Argo CD) to inspect logs, events, domain/access guide, custom values & uninstall
    fireEvent.click(screen.getByRole('button', { name: 'Argo CD' }));
    const helmModal = await screen.findByRole('dialog');
    expect(await within(helmModal).findByText('Domain & Access Guide', {}, { timeout: 10000 })).toBeInTheDocument();
    expect(within(helmModal).getByText('a123.elb.us-east-1.amazonaws.com')).toBeInTheDocument();

    fireEvent.click(within(helmModal).getByRole('tab', { name: /Install Logs & Events/i }));
    expect(within(helmModal).getByText(/helm upgrade --install argocd/i)).toBeInTheDocument();
    expect(within(helmModal).getByText('Scheduled')).toBeInTheDocument();

    fireEvent.click(within(helmModal).getByRole('tab', { name: /Custom Values/i }));
    fireEvent.click(within(helmModal).getByRole('button', { name: 'Load Preset / Domain Template' }));
    fireEvent.click(within(helmModal).getByRole('button', { name: 'Upgrade with Custom Values' }));
    await waitFor(
      () =>
        expect(
          ctx.postedBodies.some((b) => b.addonId === 'argo-cd' && (b.valuesYaml || '').includes('enabled: true'))
        ).toBe(true),
      { timeout: 10000 }
    );

    // Uninstall flow closes confirmation modal immediately & keeps details modal open on Logs tab
    const uninstallBtn = within(helmModal).getByRole('button', { name: 'Uninstall' });
    await waitFor(() => expect(uninstallBtn).not.toBeDisabled(), { timeout: 10000 });
    fireEvent.click(uninstallBtn);
    fireEvent.click(await screen.findByRole('button', { name: 'Confirm Uninstall' }, { timeout: 5000 }));
    expect(
      await within(helmModal).findByText('Uninstalled community add-on "Argo CD" via Helm.', {}, { timeout: 10000 })
    ).toBeInTheDocument();
    expect(within(helmModal).getByText(/release "argocd" uninstalled/i)).toBeInTheDocument();
  });

  test('closes confirmation dialog immediately on uninstall, displays Uninstalling... and uninstall logs cleanly', async () => {
    const ctx = setupMultiAddonTest({ holdUninstall: true });

    render(<ClusterDetails />);
    fireEvent.click(await screen.findByRole('tab', { name: /Compute & Add-ons/i }));

    fireEvent.click(screen.getByRole('button', { name: 'Argo CD' }));
    const helmModal = await screen.findByRole('dialog');
    await within(helmModal).findByText('Domain & Access Guide', {}, { timeout: 10000 });

    fireEvent.click(within(helmModal).getByRole('button', { name: 'Uninstall' }));
    expect(await screen.findByText('Uninstall Community Add-on?')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Confirm Uninstall' }));

    // Confirmation popup must disappear right away while details modal switches to Logs & shows Uninstalling...
    await waitFor(
      () => expect(screen.queryByText('Uninstall Community Add-on?')).not.toBeInTheDocument(),
      { timeout: 5000 }
    );
    expect(within(helmModal).getByText('UNINSTALLING')).toBeInTheDocument();
    expect(within(helmModal).getByRole('button', { name: 'Uninstalling...' })).toBeDisabled();
    expect(within(helmModal).getByText(/\$ helm uninstall argocd -n argocd/i)).toBeInTheDocument();
    // Background table must also say Uninstalling... (aria-hidden while modal is open) and never Installing...
    expect(screen.queryByText('Installing...')).not.toBeInTheDocument();
    expect(screen.getAllByText('Uninstalling...').length).toBeGreaterThanOrEqual(2);

    ctx.resolveUninstall({
      ok: true,
      json: async () => ({
        status: 'uninstalled',
        id: 'argo-cd',
        logs: '$ helm uninstall argocd -n argocd\nrelease "argocd" uninstalled',
        message: 'release "argocd" uninstalled',
      }),
    } as Response);

    expect(
      await within(helmModal).findByText('Uninstalled community add-on "Argo CD" via Helm.', {}, { timeout: 10000 })
    ).toBeInTheDocument();
    expect(within(helmModal).getByText(/release "argocd" uninstalled/i)).toBeInTheDocument();

    // Closing and opening another add-on must never leak any confirmation dialog
    fireEvent.click(within(helmModal).getByRole('button', { name: 'Close add-on details' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument(), { timeout: 10000 });
    fireEvent.click(screen.getByRole('button', { name: 'Metrics Server' }));
    await screen.findByRole('dialog');
    expect(screen.queryByText('Uninstall Community Add-on?')).not.toBeInTheDocument();
  });

  test('filters shared namespace pods to selected community add-on and caches live details', async () => {
    let resolveDetails: ((val: Response) => void) | null = null;
    let detailsFetchCount = 0;

    const sharedNsDetail = {
      ...sampleClusterDetail,
      pods: [
        {
          name: 'aws-load-balancer-controller-76dcd88787-2xp2t',
          namespace: 'kube-system',
          status: 'Running',
          ready: '1/1',
          restarts: 0,
          podIp: '10.42.1.10',
          nodeName: 'ip-10-0-1-10.ec2.internal',
          labels: {
            'app.kubernetes.io/name': 'aws-load-balancer-controller',
            'app.kubernetes.io/instance': 'aws-load-balancer-controller',
          },
        },
        {
          name: 'aws-node-12345',
          namespace: 'kube-system',
          status: 'Running',
          ready: '2/2',
          restarts: 0,
          podIp: '10.42.1.11',
          nodeName: 'ip-10-0-1-10.ec2.internal',
          labels: { 'k8s-app': 'aws-node' },
        },
        {
          name: 'coredns-5d9b55bc77-6562h',
          namespace: 'kube-system',
          status: 'Running',
          ready: '1/1',
          restarts: 0,
          podIp: '10.42.1.12',
          nodeName: 'ip-10-0-1-10.ec2.internal',
          labels: { 'k8s-app': 'kube-dns' },
        },
      ],
      communityAddons: [
        {
          id: 'aws-load-balancer-controller',
          name: 'aws-load-balancer-controller',
          releaseName: 'aws-load-balancer-controller',
          namespace: 'kube-system',
          chart: 'aws-load-balancer-controller-1.11.0',
          version: 'v2.11.0',
          status: 'DEPLOYED',
          details: '2026-07-28 10:00:00',
        },
      ],
    };

    global.fetch = jest.fn((input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/community-addons/aws-load-balancer-controller/details')) {
        detailsFetchCount += 1;
        return new Promise<Response>((resolve) => {
          resolveDetails = resolve;
        });
      }
      return Promise.resolve({
        ok: true,
        json: async () => sharedNsDetail,
      } as Response);
    }) as any;

    render(<ClusterDetails />);
    fireEvent.click(await screen.findByRole('tab', { name: /Compute & Add-ons/i }));

    fireEvent.click(screen.getByRole('button', { name: 'aws-load-balancer-controller' }));
    const helmModal = await screen.findByRole('dialog');

    // Before live details finish loading, Overview shows loading state & Pods tab filters ONLY add-on pods
    expect(within(helmModal).getByText(/Loading live Services, Ingress endpoints/i)).toBeInTheDocument();
    fireEvent.click(within(helmModal).getByRole('tab', { name: /Install Logs & Events/i }));
    expect(within(helmModal).getByText('Add-on Pods (1)')).toBeInTheDocument();
    expect(within(helmModal).getByText('aws-load-balancer-controller-76dcd88787-2xp2t')).toBeInTheDocument();
    expect(within(helmModal).queryByText('aws-node-12345')).not.toBeInTheDocument();
    expect(within(helmModal).queryByText('coredns-5d9b55bc77-6562h')).not.toBeInTheDocument();

    resolveDetails!({
      ok: true,
      json: async () => ({
        id: 'aws-load-balancer-controller',
        releaseName: 'aws-load-balancer-controller',
        namespace: 'kube-system',
        helmStatus: { status: 'deployed' },
        notes: 'AWS Load Balancer Controller installed!',
        resources: {
          pods: [sharedNsDetail.pods[0]],
          services: [
            {
              name: 'aws-load-balancer-webhook-service',
              type: 'ClusterIP',
              clusterIP: '172.20.138.52',
              ports: ['443/TCP'],
            },
          ],
          ingresses: [],
        },
        events: [],
      }),
    } as Response);

    fireEvent.click(within(helmModal).getByRole('tab', { name: /Overview & Access/i }));
    expect(await within(helmModal).findByText('aws-load-balancer-webhook-service', {}, { timeout: 10000 })).toBeInTheDocument();
    expect(detailsFetchCount).toBe(1);

    // Reopening serves cached details immediately without duplicate backend fetch
    fireEvent.click(within(helmModal).getByRole('button', { name: 'Close add-on details' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument(), { timeout: 10000 });
    fireEvent.click(screen.getByRole('button', { name: 'aws-load-balancer-controller' }));
    const reopened = await screen.findByRole('dialog');
    expect(await within(reopened).findByText('aws-load-balancer-webhook-service')).toBeInTheDocument();
    expect(detailsFetchCount).toBe(1);
  });
});

describe('ClusterDetails version support and upgrade', () => {
  const originalFetch = global.fetch;

  const respond = (value: unknown, status = 200) => ({
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers({ 'Content-Type': 'application/json' }),
    json: async () => value,
    text: async () => JSON.stringify(value),
  } as Response);

  const supportPayload = (over: Record<string, unknown> = {}) => ({
    state: 'standard',
    version: '1.34',
    endOfStandardSupport: '2027-08-02T00:00:00Z',
    endOfExtendedSupport: '2028-08-02T00:00:00Z',
    daysToStandardEnd: 232,
    daysToExtendedEnd: 597,
    ...over,
  });

  /** Routes the reads this page makes and records every URL it was asked for. */
  function routeFetch(opts: {
    support?: unknown;
    latest?: string;
    failSupport?: boolean;
    failVersions?: boolean;
    detail?: unknown;
  }) {
    const seen: string[] = [];
    global.fetch = jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      seen.push(url);
      if (url.includes('/support')) {
        return opts.failSupport ? respond({ detail: 'boom' }, 500) : respond(opts.support ?? supportPayload());
      }
      if (url.includes('/eks-versions')) {
        return opts.failVersions ? respond({ detail: 'boom' }, 500) : respond({ latest: opts.latest ?? '1.34' });
      }
      if (url.endsWith('/access-status')) {
        return respond({ available: false, supported: false, reason: '' });
      }
      if (url.endsWith('/access-audit')) {
        return respond({ entries: [] });
      }
      if (url.endsWith('/clusters/tesserak/sync')) {
        return respond({ message: 'Cluster synced' });
      }
      if (url.endsWith('/clusters/tesserak')) {
        return respond(opts.detail ?? sampleClusterDetail);
      }
      return respond({ detail: `Unexpected URL ${url}` }, 404);
    });
    return seen;
  }

  /** Wait for both new reads to have been asked for before asserting absence.
   *
   *  Asserting "no upgrade button" without this proves nothing: the button is gated
   *  on the catalog lookup, so a check that runs before it settles would also pass
   *  against a permanently broken button. */
  const settled = async (seen: string[]) => {
    await waitFor(() => expect(seen.some((u) => u.includes('/support'))).toBe(true));
    await waitFor(() => expect(seen.some((u) => u.includes('/eks-versions'))).toBe(true));
  };

  beforeEach(() => {
    clearSwrCache();
    mockNavigate.mockReset();
    localStorage.clear();
    setAccessRole('owner');
  });

  afterEach(() => {
    jest.restoreAllMocks();
    setAccessRole(undefined);
    global.fetch = originalFetch;
  });

  it('shows the backend support window on the version card', async () => {
    routeFetch({ support: supportPayload({ state: 'extended', version: '1.33' }) });
    render(<ClusterDetails />);
    expect(await screen.findByText('Extended')).toBeInTheDocument();
    // The raw AWS tier still belongs on the page once, as the labelled
    // "Upgrade Support Policy" row in Control Plane Configuration. It used to be
    // printed twice — there and unlabelled on the version card, where it sat beside
    // the chip and would have read "Extended … STANDARD" for one extended cluster.
    expect(screen.getAllByText('STANDARD')).toHaveLength(1);
  });

  it('asks the support endpoint for this cluster, region and account', async () => {
    const seen = routeFetch({});
    render(<ClusterDetails />);
    await screen.findByText('Standard');
    const call = seen.find((u) => u.includes('/support'));
    expect(call).toBeDefined();
    expect(call).toContain(encodeURIComponent('tesserak'));
    expect(call).toContain('region=us-east-1');
    expect(call).toContain('account_id=162655485574');
  });

  it('offers the upgrade when the region runs a newer control plane', async () => {
    routeFetch({ latest: '1.37' });
    render(<ClusterDetails />);
    expect(await screen.findByRole('button', { name: /Upgrade to 1\.37/ })).toBeInTheDocument();
  });

  it('offers no upgrade when the cluster is already current', async () => {
    const seen = routeFetch({ latest: '1.34' });
    render(<ClusterDetails />);
    await screen.findByText('Standard');
    await settled(seen);
    expect(screen.queryByRole('button', { name: /Upgrade/ })).not.toBeInTheDocument();
  });

  it('refuses to offer a downgrade as an upgrade', async () => {
    const seen = routeFetch({
      latest: '1.33',
      support: supportPayload({ state: 'standard', version: '1.34' }),
    });
    render(<ClusterDetails />);
    await screen.findByText('Standard');
    await settled(seen);
    expect(screen.queryByRole('button', { name: /Upgrade/ })).not.toBeInTheDocument();
  });

  it('offers no upgrade when the catalog cannot be read', async () => {
    // No target means no label, so "Upgrade" alone is never rendered.
    const seen = routeFetch({ failVersions: true });
    render(<ClusterDetails />);
    await screen.findByText('Standard');
    await settled(seen);
    expect(screen.queryByRole('button', { name: /Upgrade/ })).not.toBeInTheDocument();
  });

  it('falls back to the raw AWS tier when the support read fails', async () => {
    // The version card has always carried AWS's own `upgradePolicy.supportType`. A
    // failed support read must not leave a blank there where the customer expects an
    // answer, so the raw tier takes the chip's place — two occurrences: the card and
    // the labelled "Upgrade Support Policy" row.
    const seen = routeFetch({ failSupport: true, latest: '1.37' });
    render(<ClusterDetails />);
    expect((await screen.findAllByText('STANDARD')).length).toBe(2);
    await settled(seen);
    // The catalog read is independent of the support read, so the button still works.
    expect(screen.getByRole('button', { name: /Upgrade to 1\.37/ })).toBeInTheDocument();
  });

  it('offers no upgrade for a cluster with no version', async () => {
    // `isNewer` parses "" as [0], so it is true against any target. Without a guard
    // this rendered "Upgrade to 1.37" with a tooltip reading "from  to 1.37".
    //
    // This is the awsMissing shape: the cluster is gone from AWS but local state
    // remembers it, so `cluster` is null, the support read 500s, and the catalog read
    // still succeeds — all three inputs lining up the wrong way.
    const seen = routeFetch({
      detail: { ...sampleClusterDetail, status: 'NOT_AVAILABLE', stateStatus: 'deleted', awsMissing: true, cluster: null },
      failSupport: true,
      latest: '1.37',
    });
    render(<ClusterDetails />);
    await waitFor(() => expect(screen.getByText('NOT_AVAILABLE')).toBeInTheDocument());
    await settled(seen);
    expect(screen.queryByRole('button', { name: /Upgrade/ })).not.toBeInTheDocument();
  });

  it('re-reads the support window when the version changes under the page', async () => {
    // The chip and the upgrade target are derived from a version, so they are only
    // correct while that version is the one the tab was opened with. Sync returns a
    // new version here; the support read has to follow it rather than keep describing
    // the old one beside a version line that has already moved on.
    let version = '1.34';
    const seen: string[] = [];
    global.fetch = jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      seen.push(url);
      if (url.includes('/support')) return respond(supportPayload({ version }));
      if (url.includes('/eks-versions')) return respond({ latest: '1.37' });
      if (url.endsWith('/access-status')) return respond({ available: false, supported: false, reason: '' });
      if (url.endsWith('/access-audit')) return respond({ entries: [] });
      if (url.endsWith('/clusters/tesserak/sync')) {
        version = '1.35';
        return respond({ message: 'Cluster synced' });
      }
      if (url.endsWith('/clusters/tesserak')) {
        return respond({ ...sampleClusterDetail, cluster: { ...sampleClusterDetail.cluster, version } });
      }
      return respond({ detail: `Unexpected URL ${url}` }, 404);
    });

    render(<ClusterDetails />);
    await screen.findByText('Standard');
    const before = seen.filter((u) => u.includes('/support')).length;
    expect(before).toBe(1);

    fireEvent.click(screen.getByRole('button', { name: /Sync AWS State/i }));
    // The card now reads 1.35, so the support window for it has to be re-read.
    expect(await screen.findByText('1.35')).toBeInTheDocument();
    await waitFor(() => expect(seen.filter((u) => u.includes('/support')).length).toBeGreaterThan(before));
  });

  it('opens the upgrade dialog when clicked', async () => {
    const seen = routeFetch({ latest: '1.37' });
    render(<ClusterDetails />);
    const button = await screen.findByRole('button', { name: /Upgrade to 1\.37/ });
    // fireEvent, not button.click(): the click flips state, and a raw click leaves
    // React's update un-acted, which React 19 reports as an error.
    fireEvent.click(button);
    // The dialog fetches its own plan, so its presence means the click was wired.
    expect(await screen.findByRole('dialog')).toBeInTheDocument();
    expect(seen.some((u) => u.includes('/upgrade-plan'))).toBe(true);
  });
});
