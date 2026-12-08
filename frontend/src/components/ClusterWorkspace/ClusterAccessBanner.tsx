import React, { useCallback, useEffect, useState } from 'react';
import {
  Alert,
  AlertTitle,
  Box,
  Button,
  Chip,
  Divider,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from '@mui/material';
import { ConfirmDeleteDialog } from '../ConfirmDeleteDialog';
import { useTesserakAuth } from '../../auth/AuthContext';
import { ApiError, clusterApi, errorMessage, request } from './api';

export interface AccessPolicyLevel {
  policyArn: string;
  description: string;
}

// Least privilege first: only the Cluster Terminal genuinely needs escalation.
const POLICY_OPTIONS = [
  { value: 'view', label: 'Read-Only (AmazonEKSViewPolicy)' },
  { value: 'admin', label: 'Admin (AmazonEKSAdminPolicy)' },
  {
    value: 'cluster_admin',
    label: 'Cluster Admin (AmazonEKSClusterAdminPolicy — required for Terminal)',
  },
];

interface GrantResult {
  granted: boolean;
  entryCreated?: boolean;
  principalArn?: string;
  policyLevel?: string;
}

interface ConfigMapGuidance {
  mode: string;
  principalArn?: string;
  eksctlCommand?: string;
  awsAuthSnippet?: string;
}

interface AuditEntry {
  id: string;
  userEmail: string;
  action: string;
  policyArn: string;
  status: string;
  detail: string;
  createdAt: string;
}

const ACCESS_HINT = 'rejected the workspace AWS IAM identity';

/** True when a failure came from the cluster's Kubernetes API, not from Tesserak RBAC. */
export const isClusterAccessDenied = (error: unknown): boolean => {
  const message =
    error instanceof ApiError ? error.message : error instanceof Error ? error.message : String(error ?? '');
  if (error instanceof ApiError && error.status === 401) return true;
  return message.includes(ACCESS_HINT) || /^401(\D|$)/.test(message);
};

/** The backend returns structured aws-auth guidance as a 409 JSON detail. */
const parseConfigMapGuidance = (error: unknown): ConfigMapGuidance | null => {
  if (!(error instanceof ApiError) || error.status !== 409) return null;
  const payload = error.payload as { detail?: unknown } | undefined;
  const detail = payload?.detail;
  if (detail && typeof detail === 'object') {
    const candidate = detail as ConfigMapGuidance;
    if (candidate.eksctlCommand) return candidate;
  }
  return null;
};

interface ClusterAccessBannerProps {
  cluster: { accountId: string; region: string; name: string };
  error?: string | null;
  onResolved?: () => void;
}

/**
 * Explains an EKS-side 401 and lets the workspace owner grant or revoke the connector
 * role's EKS access entry. Tesserak RBAC already succeeded at this point; this is the
 * cluster's own Kubernetes authorization layer.
 *
 * Grant/revoke is owner-only: the entry is shared by every workspace member, so an admin
 * could otherwise downgrade or revoke access for the owner and operators.
 */
export const ClusterAccessBanner: React.FC<ClusterAccessBannerProps> = ({ cluster, error, onResolved }) => {
  const { canPlatform, activeOrg } = useTesserakAuth();
  const isOwner = activeOrg?.baseRole === 'owner';
  const canManage = canPlatform('clusters:write') && isOwner;
  const base = clusterApi(cluster);
  const denied = isClusterAccessDenied(error);

  const [levels, setLevels] = useState<Record<string, AccessPolicyLevel>>({});
  const [policyLevel, setPolicyLevel] = useState('view');
  const [busy, setBusy] = useState(false);
  const [grantError, setGrantError] = useState('');
  const [guidance, setGuidance] = useState<ConfigMapGuidance | null>(null);
  const [granted, setGranted] = useState<string | null>(null);
  const [revokeOpen, setRevokeOpen] = useState(false);
  const [audit, setAudit] = useState<AuditEntry[]>([]);

  const loadAudit = useCallback(async () => {
    if (!canManage) return;
    try {
      const res = await request<{ entries: AuditEntry[] }>(`${base}/access-audit`);
      setAudit(res.entries || []);
    } catch {
      setAudit([]);
    }
  }, [base, canManage]);

  useEffect(() => {
    if (!canManage || !denied) return;
    let active = true;
    request<{ levels: Record<string, AccessPolicyLevel>; defaultLevel: string }>(`${base}/access-policies`)
      .then((res) => {
        if (!active) return;
        setLevels(res.levels || {});
        setPolicyLevel(res.defaultLevel || 'view');
      })
      .catch(() => undefined);
    void loadAudit();
    return () => {
      active = false;
    };
  }, [base, canManage, denied, loadAudit]);

  if (!denied && !granted) return null;

  const grant = async () => {
    setBusy(true);
    setGrantError('');
    setGuidance(null);
    try {
      const res = await request<GrantResult>(`${base}/grant-access`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ policyLevel }),
      });
      if (res.granted) {
        setGranted(
          `${res.entryCreated ? 'Created' : 'Reused'} access entry for ${
            res.principalArn || 'the workspace role'
          } with ${res.policyLevel} access.`
        );
        await loadAudit();
        onResolved?.();
      }
    } catch (e) {
      const structured = parseConfigMapGuidance(e);
      if (structured) {
        setGuidance(structured);
      } else {
        setGrantError(errorMessage(e));
      }
    } finally {
      setBusy(false);
    }
  };

  const revoke = async () => {
    setBusy(true);
    setGrantError('');
    try {
      await request(`${base}/grant-access`, { method: 'DELETE' });
      setGranted(null);
      setRevokeOpen(false);
      await loadAudit();
      onResolved?.();
    } catch (e) {
      setGrantError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  };

  const selected = levels[policyLevel];
  const latest = audit[0];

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
              <TextField
                select
                size="small"
                label="Access policy"
                value={policyLevel}
                onChange={(e) => setPolicyLevel(e.target.value)}
                sx={{ minWidth: { sm: 380, xs: '100%' } }}
                inputProps={{ 'aria-label': 'Access policy' }}
              >
                {POLICY_OPTIONS.map((option) => (
                  <MenuItem key={option.value} value={option.value}>
                    {option.label}
                  </MenuItem>
                ))}
              </TextField>
              <Button variant="contained" onClick={grant} disabled={busy}>
                {busy ? 'Working…' : 'Grant Cluster Access'}
              </Button>
              {audit.length > 0 && (
                <Button color="error" onClick={() => setRevokeOpen(true)} disabled={busy}>
                  Revoke Access
                </Button>
              )}
            </Stack>
            <Typography variant="caption" sx={{ color: '#475569' }}>
              This grants access to the shared workspace AWS connector role, so it applies to every workspace
              member. Only the workspace owner can change it; Tesserak workspace roles then control what each
              member may do on top of that AWS grant.
            </Typography>
            {selected && (
              <Typography variant="caption" sx={{ color: '#475569' }}>
                {selected.description} {selected.policyArn}
              </Typography>
            )}
          </Stack>
        </Alert>
      )}

      {!canManage && denied && (
        <Alert severity="info">
          Ask a workspace owner to grant Kubernetes access to the workspace connector role for this cluster.
          Access is shared by the whole workspace, so owners manage it alone — your Tesserak workspace
          permissions are unaffected by this message.
        </Alert>
      )}

      {grantError && <Alert severity="error">{grantError}</Alert>}

      {granted && (
        <Alert severity="success" onClose={() => setGranted(null)}>
          {granted} Retry the resource browser if the cluster has not accepted the new identity yet.
        </Alert>
      )}

      {guidance && (
        <Alert severity="warning">
          <AlertTitle>
            This cluster uses <code>{guidance.mode}</code>, which does not support EKS access entries
          </AlertTitle>
          <Typography variant="body2" sx={{ mb: 1 }}>
            Map the workspace IAM role in <code>kube-system/aws-auth</code> using your cluster-creator
            credentials:
          </Typography>
          <Box
            component="pre"
            sx={{
              m: 0,
              p: 1.5,
              bgcolor: '#09090b',
              color: '#e2e8f0',
              borderRadius: 2,
              fontSize: 12,
              overflowX: 'auto',
            }}
          >
            {guidance.eksctlCommand}
          </Box>
          {guidance.awsAuthSnippet && (
            <Box
              component="pre"
              sx={{
                m: 0,
                mt: 1,
                p: 1.5,
                bgcolor: '#09090b',
                color: '#e2e8f0',
                borderRadius: 2,
                fontSize: 12,
                overflowX: 'auto',
              }}
            >
              {guidance.awsAuthSnippet}
            </Box>
          )}
        </Alert>
      )}

      {canManage && latest && (
        <Stack spacing={0.5}>
          <Divider />
          <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap" useFlexGap>
            <Typography variant="caption" sx={{ color: '#475569' }}>
              Last access change:
            </Typography>
            <Chip size="small" label={latest.action} color={latest.action === 'grant' ? 'success' : 'default'} />
            <Chip size="small" label={latest.status} color={latest.status === 'succeeded' ? 'success' : 'error'} />
            <Typography variant="caption" sx={{ color: '#475569' }}>
              {latest.userEmail} · {latest.createdAt} · {latest.detail}
            </Typography>
          </Stack>
          {audit.slice(1, 4).map((entry) => (
            <Typography key={entry.id} variant="caption" sx={{ color: '#64748b' }}>
              {entry.action} · {entry.status} · {entry.userEmail} · {entry.createdAt}
            </Typography>
          ))}
        </Stack>
      )}

      <ConfirmDeleteDialog
        open={revokeOpen}
        title="Revoke cluster access"
        description={`This deletes the workspace connector role's EKS access entry for ${cluster.name} and disassociates every policy on it. Cluster Health and the Resource Browser will stop working for the whole workspace until access is granted again.`}
        confirmLabel="Revoke Cluster Access"
        loading={busy}
        onCancel={() => setRevokeOpen(false)}
        onConfirm={revoke}
      />
    </Stack>
  );
};

export default ClusterAccessBanner;