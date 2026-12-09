import React, { useEffect, useState } from 'react';
import { Alert, Button, Chip, Divider, Stack, Typography } from '@mui/material';
import { ConfirmDeleteDialog } from '../ConfirmDeleteDialog';
import { ClusterTarget, clusterApi, errorMessage, request } from './api';
import {
  AccessAuditTrail,
  AccessPolicySelect,
  AccessSharedRoleNote,
  AccessStatus,
  ConfigMapGuidanceAlert,
  POLICY_LABELS,
  useClusterAccess,
  useClusterAccessOwner,
} from './clusterAccess';

interface ClusterAccessPanelProps {
  cluster: ClusterTarget;
}

/** Chip copy for every access-entry state the status endpoint can report. */
const statusChip = (status: AccessStatus): { label: string; color: 'success' | 'default' | 'warning' } => {
  if (!status.supported) return { label: status.authMode || 'No access entry', color: 'warning' };
  if (status.entryExists === null) return { label: 'Tier unknown', color: 'warning' };
  if (status.entryExists && status.currentLevel) {
    return { label: POLICY_LABELS[status.currentLevel] || status.currentLevel, color: 'success' };
  }
  if (status.entryExists) return { label: 'Entry, no Tesserak tier', color: 'warning' };
  return { label: 'Not granted', color: 'default' };
};

/**
 * Owner-only EKS access control for Cluster Details → Observability & Access.
 *
 * `ClusterAccessBanner` only appears once a cluster answers `401`, which means an owner
 * cannot see or change the grant while access is *working* — exactly when a tier needs
 * downgrading or revoking. This panel closes that gap, and renders nothing at all for
 * non-owners, so an `admin`, `operator` or `viewer` never sees a control they cannot use.
 */
export const ClusterAccessPanel: React.FC<ClusterAccessPanelProps> = ({ cluster }) => {
  const isOwner = useClusterAccessOwner();
  const [status, setStatus] = useState<AccessStatus | null>(null);
  const [statusError, setStatusError] = useState('');
  // Bumped after a grant/revoke so the chip can never report a tier we just changed.
  const [revision, setRevision] = useState(0);
  const [revokeOpen, setRevokeOpen] = useState(false);

  const {
    levels,
    policyLevel,
    choosePolicyLevel,
    ensurePolicyDefault,
    adoptLevels,
    busy,
    grantError,
    guidance,
    granted,
    setGranted,
    audit,
    loadAudit,
    grant,
    revoke,
  } = useClusterAccess(cluster, { enabled: isOwner, onMutated: () => setRevision((n) => n + 1) });

  // Depend on the target's primitives, not the `cluster` object: callers such as
  // ClusterDetails build a fresh literal every render, which would re-run this effect —
  // and its fetch — on every render it caused.
  const { accountId, region, name } = cluster;

  useEffect(() => {
    if (!isOwner) {
      setStatus(null);
      setStatusError('');
      return;
    }
    let active = true;
    const url = `${clusterApi({ accountId, region, name })}/access-status`;
    void loadAudit();
    void (async () => {
      try {
        const data = await request<AccessStatus>(url);
        if (!active) return;
        setStatus(data);
        setStatusError('');
        adoptLevels(data.levels);
        // Adopt the live tier so "Update Access" reads as a change from where we are.
        ensurePolicyDefault(data.currentLevel);
      } catch (e) {
        if (!active) return;
        setStatus(null);
        setStatusError(errorMessage(e));
      }
    })();
    return () => {
      active = false;
    };
  }, [isOwner, accountId, region, name, revision, loadAudit, adoptLevels, ensurePolicyDefault]);

  // Hooks above must run unconditionally; the owner gate is applied to the output.
  if (!isOwner) return null;

  if (statusError) {
    return <Alert severity="error">Cluster access status unavailable: {statusError}</Alert>;
  }
  // Nothing to manage here (delegated read-only deployment, or no connector for the account).
  if (!status || !status.available) return null;

  const chip = statusChip(status);
  const unchanged = status.supported && status.entryExists === true && status.currentLevel === policyLevel;

  return (
    <Stack spacing={1.5} sx={{ mt: 2 }}>
      <Divider />
      <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap" useFlexGap>
        <Typography variant="subtitle2" sx={{ fontWeight: 700 }}>
          Connector EKS Access
        </Typography>
        <Chip size="small" label={chip.label} color={chip.color} data-testid="cluster-access-level" />
        {status.principalArn && (
          <Typography variant="caption" sx={{ color: '#64748b' }}>
            {status.principalArn}
          </Typography>
        )}
      </Stack>

      {!status.supported && (
        <>
          {status.reason && <Alert severity="info">{status.reason}</Alert>}
          <ConfigMapGuidanceAlert
            guidance={{
              mode: status.authMode,
              principalArn: status.principalArn,
              eksctlCommand: status.eksctlCommand,
              awsAuthSnippet: status.awsAuthSnippet,
            }}
          />
        </>
      )}

      {status.supported && (
        <>
          {status.entryExists === null && status.reason && <Alert severity="info">{status.reason}</Alert>}
          <Stack direction={{ xs: 'column', sm: 'row' }} spacing={1.5} alignItems={{ sm: 'center' }}>
            <AccessPolicySelect
              levels={levels}
              value={policyLevel}
              onChange={choosePolicyLevel}
              disabled={busy}
            />
            <Button variant="contained" onClick={grant} disabled={busy || unchanged}>
              {busy ? 'Working…' : status.entryExists ? 'Update Access' : 'Grant Access'}
            </Button>
            {status.entryExists === true && (
              <Button color="error" onClick={() => setRevokeOpen(true)} disabled={busy}>
                Revoke Access
              </Button>
            )}
          </Stack>
          <AccessSharedRoleNote />
          {grantError && <Alert severity="error">{grantError}</Alert>}
          {granted && (
            <Alert severity="success" onClose={() => setGranted(null)}>
              {granted}
            </Alert>
          )}
          {guidance && <ConfigMapGuidanceAlert guidance={guidance} />}
        </>
      )}

      <AccessAuditTrail audit={audit} />

      <ConfirmDeleteDialog
        open={revokeOpen}
        title="Revoke cluster access"
        description={`This deletes the workspace connector role's EKS access entry for ${cluster.name} and disassociates every policy on it. Cluster Health and the Resource Browser will stop working for the whole workspace until access is granted again.`}
        confirmLabel="Revoke Cluster Access"
        loading={busy}
        onCancel={() => setRevokeOpen(false)}
        onConfirm={async () => {
          if (await revoke()) setRevokeOpen(false);
        }}
      />
    </Stack>
  );
};

export default ClusterAccessPanel;