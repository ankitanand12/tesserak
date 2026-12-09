import React, { useEffect, useState } from 'react';
import { Alert, AlertTitle, Stack, Button, Typography } from '@mui/material';
import { ConfirmDeleteDialog } from '../ConfirmDeleteDialog';
import { ClusterTarget } from './api';
import {
  AccessAskOwnerNote,
  AccessAuditTrail,
  AccessPolicySelect,
  AccessSharedRoleNote,
  ConfigMapGuidanceAlert,
  isClusterAccessDenied,
  useClusterAccess,
  useClusterAccessOwner,
} from './clusterAccess';

interface ClusterAccessBannerProps {
  cluster: ClusterTarget;
  error?: string | null;
  onResolved?: () => void;
}

/**
 * Explains an EKS-side 401 and lets the workspace owner grant or revoke the connector
 * role's EKS access entry. Tesserak RBAC already succeeded at this point; this is the
 * cluster's own Kubernetes authorization layer.
 *
 * Only rendered on failure — an owner managing access while the cluster already answers
 * `200 OK` uses `ClusterAccessPanel` in Cluster Details instead.
 */
export const ClusterAccessBanner: React.FC<ClusterAccessBannerProps> = ({ cluster, error, onResolved }) => {
  const canManage = useClusterAccessOwner();
  const denied = isClusterAccessDenied(error);

  const {
    levels,
    policyLevel,
    choosePolicyLevel,
    ensurePolicyDefault,
    busy,
    grantError,
    guidance,
    granted,
    setGranted,
    audit,
    loadAudit,
    loadLevels,
    grant,
    revoke,
  } = useClusterAccess(cluster, { enabled: canManage, onMutated: onResolved });

  const [revokeOpen, setRevokeOpen] = useState(false);

  useEffect(() => {
    if (!canManage || !denied) return;
    let active = true;
    void loadLevels().then((defaultLevel) => {
      if (active) ensurePolicyDefault(defaultLevel);
    });
    void loadAudit();
    return () => {
      active = false;
    };
  }, [canManage, denied, loadLevels, loadAudit, ensurePolicyDefault]);

  if (!denied && !granted) return null;

  return (
    <Stack spacing={1.5}>
      {denied && (
        <Alert severity="warning">
          <AlertTitle>Cluster access required</AlertTitle>
          <Typography variant="body2">
            The Kubernetes API rejected the workspace AWS IAM identity for{' '}
            <strong>
              {cluster.name} · {cluster.accountId} · {cluster.region}
            </strong>
            . This cluster was created outside Tesserak, so its EKS access entries and{' '}
            <code>kube-system/aws-auth</code> do not yet trust the workspace connector role. Tesserak workspace
            permissions are unaffected — this is the cluster-side authorization layer.
          </Typography>
        </Alert>
      )}

      {!granted && canManage && (
        <Alert severity="info">
          <Stack spacing={1.5}>
            <Typography variant="subtitle2" sx={{ fontWeight: 700 }}>
              Grant cluster access to the workspace connector role
            </Typography>
            <Stack direction={{ xs: 'column', sm: 'row' }} spacing={1.5} alignItems={{ sm: 'center' }}>
              <AccessPolicySelect levels={levels} value={policyLevel} onChange={choosePolicyLevel} />
              <Button variant="contained" onClick={grant} disabled={busy}>
                {busy ? 'Working…' : 'Grant Cluster Access'}
              </Button>
              {audit.length > 0 && (
                <Button color="error" onClick={() => setRevokeOpen(true)} disabled={busy}>
                  Revoke Access
                </Button>
              )}
            </Stack>
            <AccessSharedRoleNote />
          </Stack>
        </Alert>
      )}

      {!canManage && denied && <AccessAskOwnerNote />}

      {grantError && <Alert severity="error">{grantError}</Alert>}

      {granted && (
        <Alert severity="success" onClose={() => setGranted(null)}>
          {granted} Retry the resource browser if the cluster has not accepted the new identity yet.
        </Alert>
      )}

      {guidance && <ConfigMapGuidanceAlert guidance={guidance} />}

      {canManage && <AccessAuditTrail audit={audit} />}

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

export default ClusterAccessBanner;