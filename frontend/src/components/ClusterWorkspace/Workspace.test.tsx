import React from 'react';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { clearSwrCache } from '../../utils/swrCache';
import { ClusterSummaryPanel, KubernetesFleet } from './Capacity';
import ResourceExplorer from './ResourceExplorer';
import { ClusterTarget, clusterApi, workspacePath } from './api';

jest.setTimeout(30000);

const mockNavigate = jest.fn();
jest.mock('react-router-dom', () => ({ useNavigate: () => mockNavigate }), { virtual: true });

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
    if (url.endsWith('/api/kubernetes/clusters')) return respond({clusters:[cluster,another]});
    if (url.endsWith(`${clusterApi(cluster)}/summary`)) return respond(summary);
    if (url.endsWith(`${clusterApi(another)}/summary`)) return respond({detail:'Not permitted'},403);
    throw new Error('Unexpected request');
  });
  render(<KubernetesFleet />);
  expect(await screen.findByText('403 Not permitted')).toBeVisible();
  expect(screen.getAllByText('1 of 2 clusters reporting')).toHaveLength(2);
  fireEvent.click(screen.getAllByRole('button', {name:'Inspect cluster'})[1]);
  expect(mockNavigate).toHaveBeenCalledWith(workspacePath(another,'overview'));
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
