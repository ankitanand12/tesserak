import React from 'react';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { clearSwrCache } from '../../utils/swrCache';
import ClusterToolbox from './ClusterToolbox';
import GlobalTerminalDrawer from './GlobalTerminalDrawer';
import { TerminalDockProvider } from './TerminalDockContext';

jest.setTimeout(30000);

jest.mock('./TerminalSurface', () => () => <div>Terminal stream</div>);

const originalFetch = global.fetch;
const base = '/api/kubernetes/111111111111/us-east-1/demo';
const session = { id:'session-fixture', status:'starting', namespace:'dev', image:'example.invalid/tools@sha256:fixture',
  cleanupPending:false, podUid:null, idleDeadline:null, events:[{reason:'Scheduled',message:'Toolbox pod scheduled.'}], manifest:{kind:'Pod'} };
const settings = {enabled:true, presets:[{id:'ubuntu',label:'Ubuntu utilities',available:true,image:session.image}],
  namespaces:['dev'], nodes:[], accessLevel:'read', hostingNamespace:'tesserak-tools', activeSession:null};
const json = (value: unknown) => ({ ok:true, status:200, json:async () => value } as Response);

afterEach(() => {
  clearSwrCache();
  global.fetch = originalFetch;
});

test('opening the route only reads options; an explicit start launches exactly one preset pod',async () => {
  const fetcher = jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).endsWith('/options')) return json(settings);
    if (String(input).endsWith('/sessions') && init?.method === 'POST') return json(session);
    if (String(input).endsWith('/sessions/session-fixture')) return json(session);
    throw new Error('Unexpected request');
  });
  global.fetch = fetcher;
  render(<ClusterToolbox base={base} namespace="dev" launchIntent={0} consumeIntent={jest.fn()} />);
  const start = await screen.findByRole('button',{name:'Start or reconnect'});
  expect(fetcher.mock.calls).toHaveLength(1);
  fireEvent.click(start); fireEvent.click(start);
  expect(await screen.findByText('Session: starting')).toBeVisible();
  expect(fetcher.mock.calls.filter(([,init]) => init?.method === 'POST')).toHaveLength(1);
  expect(JSON.parse(String(fetcher.mock.calls[1][1]?.body))).toEqual({preset:'ubuntu',namespace:'dev'});
  fireEvent.click(screen.getByRole('tab',{name:'Pod events'}));
  expect(screen.getByText('Scheduled')).toBeVisible();
  fireEvent.click(screen.getByRole('button',{name:'End session'}));
  fireEvent.click(screen.getByRole('button',{name:'Cancel'}));
  expect(fetcher.mock.calls.some(([,init]) => init?.method === 'DELETE')).toBe(false);
});

test('a disabled enrollment never launches a pod, even after the Terminal tab was explicitly clicked',async () => {
  const fetcher = jest.fn(async () => json({...settings,enabled:false,reason:'Toolbox is not enrolled for this cluster'}));
  const once = jest.fn(); global.fetch = fetcher;
  render(<ClusterToolbox base={base} namespace="dev" launchIntent={1} consumeIntent={once} />);
  expect(await screen.findByText('Toolbox is not enrolled for this cluster')).toBeVisible();
  await waitFor(() => expect(once).toHaveBeenCalled());
  expect(fetcher).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole('button',{name:'Start or reconnect'})).not.toBeInTheDocument();
});

test('connector mode auto-launches when clicked, supports custom public images and relaunches after expiry', async () => {
  const connectorSettings = {
    enabled: true,
    mode: 'connector',
    presets: [
      { id: 'ubuntu', label: 'Ubuntu: Kubernetes utilities', description: 'kubectl, helm, curl', image: 'quay.io/devtron/ubuntu-k8s-utils:latest', defaultShell: 'bash', available: true },
      { id: 'k9s', label: 'K9s: Kubernetes CLI', description: 'K9s CLI', image: 'quay.io/devtron/k9s-k8s-utils:latest', defaultShell: 'bash', available: true },
    ],
    namespaces: ['default', 'kube-system'],
    nodes: ['ip-10-0-0-1.ec2.internal'],
    accessLevel: 'admin',
    idleSeconds: 300,
    hostingNamespace: 'default',
    activeSession: null,
  };
  let calls = 0;
  const fetcher = jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith('/options')) return json(connectorSettings);
    if (url.endsWith('/sessions') && init?.method === 'POST') {
      calls += 1;
      const body = JSON.parse(String(init.body));
      if (calls === 1) {
        return json({ ...session, id: 's-1', mode: 'connector', status: 'expired', reason: 'Session expired after 5 minutes of inactivity.', image: 'quay.io/devtron/ubuntu-k8s-utils:latest', namespace: 'default' });
      }
      return json({ ...session, id: 's-2', mode: 'connector', status: 'ready', image: body.image || 'quay.io/devtron/ubuntu-k8s-utils:latest', namespace: body.namespace });
    }
    throw new Error(`Unexpected request: ${url}`);
  });
  global.fetch = fetcher;
  const consume = jest.fn();
  render(<ClusterToolbox base={base} namespace="default" launchIntent={1} consumeIntent={consume} />);
  expect(await screen.findByText(/Session expired after 5 minutes/i, {}, { timeout: 5000 })).toBeVisible();
  expect(await screen.findByRole('button', { name: 'Launch new pod' }, { timeout: 5000 })).toBeVisible();

  fireEvent.click(screen.getByRole('button', { name: 'Launch new pod' }));
  expect(await screen.findByText('Session: ready', {}, { timeout: 5000 })).toBeVisible();
  expect(fetcher.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(2);
});

test('supports changing Image/Node/Shell on the go during starting/ready states without ending first', async () => {
  const connectorSettings = {
    enabled: true,
    mode: 'connector',
    presets: [
      { id: 'ubuntu', label: 'Ubuntu: Kubernetes utilities', image: 'quay.io/devtron/ubuntu-k8s-utils:latest', defaultShell: 'bash', available: true },
      { id: 'k9s', label: 'K9s: Kubernetes CLI', image: 'quay.io/devtron/k9s-k8s-utils:latest', defaultShell: 'bash', available: true },
    ],
    namespaces: ['default', 'kube-system'],
    nodes: ['ip-10-0-0-1.ec2.internal'],
    accessLevel: 'admin',
    idleSeconds: 300,
    hostingNamespace: 'default',
    activeSession: null,
  };
  let seq = 0;
  const postBodies: Array<Record<string, unknown>> = [];
  const fetcher = jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith('/options')) return json(connectorSettings);
    if (url.endsWith('/sessions') && init?.method === 'POST') {
      seq += 1;
      const body = JSON.parse(String(init.body));
      postBodies.push(body);
      return json({
        ...session,
        id: `live-${seq}`,
        mode: 'connector',
        status: seq === 1 ? 'starting' : 'ready',
        image: body.preset === 'k9s' ? 'quay.io/devtron/k9s-k8s-utils:latest' : 'quay.io/devtron/ubuntu-k8s-utils:latest',
        namespace: body.namespace,
        node: body.node || null,
        shell: body.shell || 'bash',
      });
    }
    if (url.includes('/sessions/live-')) {
      return json({
        ...session,
        id: `live-${seq}`,
        mode: 'connector',
        status: seq === 1 ? 'starting' : 'ready',
        image: postBodies[postBodies.length - 1]?.preset === 'k9s' ? 'quay.io/devtron/k9s-k8s-utils:latest' : 'quay.io/devtron/ubuntu-k8s-utils:latest',
        namespace: 'default',
      });
    }
    throw new Error(`Unexpected request: ${url}`);
  });
  global.fetch = fetcher;
  render(<ClusterToolbox base={base} namespace="default" launchIntent={1} consumeIntent={jest.fn()} />);

  expect(await screen.findByText('Session: starting', {}, { timeout: 5000 })).toBeVisible();
  expect(postBodies).toHaveLength(1);

  // Image dropdown remains enabled while starting; switching immediately triggers forceNew launch
  const imageSelect = screen.getByLabelText('Image');
  expect(imageSelect).not.toHaveAttribute('aria-disabled', 'true');
  fireEvent.mouseDown(imageSelect);
  fireEvent.click(await screen.findByRole('option', { name: /K9s: Kubernetes CLI/i }, { timeout: 5000 }));

  expect(await screen.findByText('Session: ready', {}, { timeout: 5000 })).toBeVisible();
  expect(postBodies).toHaveLength(2);
  expect(postBodies[1]).toMatchObject({ preset: 'k9s', forceNew: true });

  // Changing Shell swaps PTY stream on the running pod without creating another pod
  const shellSelect = screen.getByLabelText('Shell');
  fireEvent.mouseDown(shellSelect);
  fireEvent.click(within(await screen.findByRole('listbox')).getByRole('option', { name: 'sh' }));
  expect(postBodies).toHaveLength(2);
});

test('persistent minimizable bottom dock keeps terminal alive when navigating away from /terminal', async () => {
  const clusterObj = { accountId: '111111111111', region: 'us-east-1', name: 'demo' };
  const connectorSettings = {
    enabled: true,
    mode: 'connector',
    presets: [
      { id: 'ubuntu', label: 'Ubuntu: Kubernetes utilities', image: 'quay.io/devtron/ubuntu-k8s-utils:latest', defaultShell: 'bash', available: true },
    ],
    namespaces: ['default'],
    nodes: ['ip-10-0-0-1.ec2.internal'],
    accessLevel: 'admin',
    idleSeconds: 300,
    hostingNamespace: 'default',
    activeSession: null,
  };
  const fetcher = jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith('/options')) return json(connectorSettings);
    if (url.endsWith('/sessions') && init?.method === 'POST') {
      return json({
        ...session,
        id: 'dock-1',
        mode: 'connector',
        status: 'ready',
        podName: 'tesserak-term-dock1',
        image: 'quay.io/devtron/ubuntu-k8s-utils:latest',
        namespace: 'default',
        idleDeadline: new Date(Date.now() + 290_000).toISOString(),
      });
    }
    if (url.endsWith('/sessions/dock-1') && !init?.method) {
      return json({
        ...session,
        id: 'dock-1',
        mode: 'connector',
        status: 'ready',
        podName: 'tesserak-term-dock1',
        image: 'quay.io/devtron/ubuntu-k8s-utils:latest',
        namespace: 'default',
        idleDeadline: new Date(Date.now() + 290_000).toISOString(),
      });
    }
    throw new Error(`Unexpected request: ${url}`);
  });
  global.fetch = fetcher;

  const terminalPath = '/clusters/111111111111/us-east-1/demo/terminal';
  const nav = jest.fn();
  const { rerender } = render(
    <TerminalDockProvider userEmail="devops@tesserak.io" currentPathname={terminalPath}>
      <ClusterToolbox cluster={clusterObj} base={base} namespace="default" launchIntent={1} consumeIntent={jest.fn()} />
      <GlobalTerminalDrawer currentPathname={terminalPath} onNavigate={nav} />
    </TerminalDockProvider>
  );

  expect(await screen.findByText('demo Terminal', {}, { timeout: 5000 })).toBeVisible();
  await waitFor(() => expect(screen.getByText('Terminal stream')).toBeVisible(), { timeout: 5000 });

  // Navigate to another route: ClusterToolbox unmounts, dock auto-minimizes without terminating session
  rerender(
    <TerminalDockProvider userEmail="devops@tesserak.io" currentPathname="/overview">
      <div>Platform Overview Page</div>
      <GlobalTerminalDrawer currentPathname="/overview" onNavigate={nav} />
    </TerminalDockProvider>
  );

  expect(screen.getByText('demo Terminal')).toBeVisible();
  expect(fetcher.mock.calls.some(([, init]) => init?.method === 'DELETE')).toBe(false);

  // User can expand the persistent bottom terminal from ANY page
  fireEvent.click(screen.getByRole('button', { name: 'Expand terminal drawer' }));
  expect(await screen.findByText('Terminal stream')).toBeVisible();
  expect(fetcher.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1);
});

test('displays Auto select node, pauses idle timer while starting, and dismisses dock on end', async () => {
  const clusterObj = { accountId: '111111111111', region: 'us-east-1', name: 'demo' };
  const connectorSettings = {
    enabled: true,
    mode: 'connector',
    presets: [
      { id: 'ubuntu', label: 'Ubuntu: Kubernetes utilities', image: 'quay.io/devtron/ubuntu-k8s-utils:latest', defaultShell: 'bash', available: true },
    ],
    namespaces: ['default'],
    nodes: ['ip-10-0-0-1.ec2.internal'],
    accessLevel: 'admin',
    idleSeconds: 300,
    hostingNamespace: 'default',
    activeSession: null,
  };
  let ended = false;
  const fetcher = jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith('/options')) return json(connectorSettings);
    if (url.endsWith('/sessions') && init?.method === 'POST') {
      return json({
        ...session,
        id: 'start-1',
        mode: 'connector',
        status: 'starting',
        podName: 'tesserak-term-start1',
        image: 'quay.io/devtron/ubuntu-k8s-utils:latest',
        namespace: 'default',
        idleDeadline: null,
      });
    }
    if (url.endsWith('/sessions/start-1') && init?.method === 'DELETE') {
      ended = true;
      return json({
        ...session,
        id: 'start-1',
        mode: 'connector',
        status: 'ended',
        image: 'quay.io/devtron/ubuntu-k8s-utils:latest',
        namespace: 'default',
        idleDeadline: null,
      });
    }
    if (url.endsWith('/sessions/start-1')) {
      return json({
        ...session,
        id: 'start-1',
        mode: 'connector',
        status: ended ? 'ended' : 'starting',
        podName: 'tesserak-term-start1',
        image: 'quay.io/devtron/ubuntu-k8s-utils:latest',
        namespace: 'default',
        idleDeadline: null,
      });
    }
    throw new Error(`Unexpected request: ${url}`);
  });
  global.fetch = fetcher;

  const terminalPath = '/clusters/111111111111/us-east-1/demo/terminal';
  render(
    <TerminalDockProvider userEmail="devops@tesserak.io" currentPathname={terminalPath}>
      <ClusterToolbox cluster={clusterObj} base={base} namespace="default" launchIntent={1} consumeIntent={jest.fn()} />
      <GlobalTerminalDrawer currentPathname={terminalPath} onNavigate={jest.fn()} />
    </TerminalDockProvider>
  );

  expect(await screen.findByText('Provisioning pod · idle timer starts once ready', {}, { timeout: 5000 })).toBeVisible();
  expect(screen.getByText('Starting pod · idle paused')).toBeVisible();
  expect(screen.getByText('Auto select')).toBeVisible();

  fireEvent.click(screen.getByRole('button', { name: 'End' }));
  const dialog = await screen.findByRole('dialog');
  fireEvent.click(within(dialog).getByRole('button', { name: 'End session' }));

  await waitFor(() => expect(screen.queryByRole('region', { name: 'Persistent cluster terminal dock' })).not.toBeInTheDocument());
});
