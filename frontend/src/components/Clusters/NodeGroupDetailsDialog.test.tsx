import React from 'react';
import { fireEvent, render, screen, within } from '@testing-library/react';
import { NodeGroupDetailsDialog } from './NodeGroupDetailsDialog';

jest.setTimeout(30000);

/**
 * The reason a node group update failed has to be on the same screen as the chip
 * that says it failed.
 *
 * AWS returns `errorCode`, `errorMessage` and the affected `resourceIds`. Both
 * update-history tables already declared the `errors` field in their types and
 * rendered none of it, so a failed update read as a red "Failed" with nothing
 * behind it and the customer had to open the AWS console to learn that EKS could
 * not evict pods off one node. That is the exact trip this product exists to
 * remove, and it was found by running a real upgrade: the tesserak-ng update on
 * 2026-12-12 failed with PodEvictionFailure and the UI showed only "Failed".
 */

const ng = (over: Record<string, unknown> = {}) => ({
  nodegroupName: 'tesserak-ng',
  nodegroupArn: 'arn:aws:eks:us-east-1:111111111111:nodegroup/tesserak/tesserak-ng/x',
  clusterName: 'tesserak',
  version: '1.36',
  releaseVersion: '1.36.7-20261204',
  createdAt: '2026-12-10 16:37:03',
  modifiedAt: '2026-12-12 18:57:38',
  status: 'ACTIVE',
  capacityType: 'SPOT',
  scalingConfig: { minSize: 1, maxSize: 2, desiredSize: 1 },
  instanceTypes: ['t3.medium'],
  subnets: [],
  amiType: 'AL2023_x86_64_STANDARD',
  nodeRole: 'arn:aws:iam::111111111111:role/NodeRole',
  labels: {},
  resources: { autoScalingGroups: [{ name: 'eks-tesserak-ng' }] },
  diskSize: 20,
  health: { issues: [] },
  updateConfig: { maxUnavailable: 1 },
  tags: {},
  ...over,
});

const openOnUpdateHistory = () => {
  fireEvent.click(screen.getByRole('tab', { name: /update history/i }));
};

describe('NodeGroupDetailsDialog update history', () => {
  it('shows why a failed update failed, not just that it failed', async () => {
    render(
      <NodeGroupDetailsDialog
        onClose={() => {}}
        nodegroup={ng({
          updateHistory: [{
            id: '86fcc6aa-48ac-35e9-8694-8dcd15f95466',
            type: 'VersionUpdate',
            status: 'Failed',
            createdAt: '2026-12-12 18:57:38',
            params: [{ type: 'Version', value: '1.37' }],
            errors: [{
              errorCode: 'PodEvictionFailure',
              errorMessage: 'Reached max retries while trying to evict pods from nodes in node group tesserak-ng',
              resourceIds: ['ip-10-42-1-49.ec2.internal'],
            }],
          }],
        })}
        workerNodes={[]}
      />
    );
    openOnUpdateHistory();

    // The status alone is not enough — the customer must not have to leave the page.
    expect(screen.getByText('Failed')).toBeInTheDocument();
    expect(await screen.findByText('PodEvictionFailure')).toBeInTheDocument();
    expect(screen.getByText(/Reached max retries while trying to evict pods/)).toBeInTheDocument();
    expect(screen.getByText(/ip-10-42-1-49\.ec2\.internal/)).toBeInTheDocument();
  });

  it('shows nothing extra for an update that succeeded', async () => {
    render(
      <NodeGroupDetailsDialog
        onClose={() => {}}
        nodegroup={ng({
          updateHistory: [{
            id: 'u-ok', type: 'VersionUpdate', status: 'Successful',
            createdAt: '2026-12-12 18:57:38', errors: [],
          }],
        })}
        workerNodes={[]}
      />
    );
    openOnUpdateHistory();
    expect(await screen.findByText('Successful')).toBeInTheDocument();
    expect(screen.queryByText(/PodEvictionFailure/)).toBeNull();
  });

  it('survives an update that failed without an error payload', async () => {
    // AWS has been known to report a terminal status with an empty errors list.
    // Rendering must not throw on the missing array.
    render(
      <NodeGroupDetailsDialog
        onClose={() => {}}
        nodegroup={ng({
          updateHistory: [{
            id: 'u-noerr', type: 'VersionUpdate', status: 'Failed',
            createdAt: '2026-12-12 18:57:38',
          }],
        })}
        workerNodes={[]}
      />
    );
    openOnUpdateHistory();
    expect(await screen.findByText('Failed')).toBeInTheDocument();
  });

  it('names the code when AWS sends a message-less error', async () => {
    render(
      <NodeGroupDetailsDialog
        onClose={() => {}}
        nodegroup={ng({
          updateHistory: [{
            id: 'u-codeonly', type: 'VersionUpdate', status: 'Failed',
            createdAt: '2026-12-12 18:57:38',
            errors: [{ errorCode: 'InsufficientCapacityError' }],
          }],
        })}
        workerNodes={[]}
      />
    );
    openOnUpdateHistory();
    expect(await screen.findByText('InsufficientCapacityError')).toBeInTheDocument();
  });

  it('says the node group has not been updated when there is no history', async () => {
    render(
      <NodeGroupDetailsDialog onClose={() => {}} nodegroup={ng()} workerNodes={[]} />
    );
    openOnUpdateHistory();
    expect(await screen.findByText(/has not been updated/i)).toBeInTheDocument();
  });
});