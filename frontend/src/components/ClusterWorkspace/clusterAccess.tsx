import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Alert, AlertTitle, Box, Chip, Divider, MenuItem, Stack, TextField, Typography } from '@mui/material';
import { useTesserakAuth } from '../../auth/AuthContext';
import { ApiError, ClusterTarget, clusterApi, errorMessage, request } from './api';

/**
 * Shared EKS access-entry plumbing for the two surfaces that manage the workspace
 * connector role's grant:
 *
 * - `ClusterAccessBanner` — appears only once a cluster answers `401`, inside the workspace.
 * - `ClusterAccessPanel` — always visible to an owner in Cluster Details, while access works.
 *
 * Both drive the same `POST`/`DELETE .../grant-access` endpoints against an access entry
 * that every workspace member shares, so the state machine, the `409` CONFIG_MAP handling
 * and the audit trail live here once rather than being copied per surface.
 */

export interface AccessPolicyLevel {
  policyArn: string;
  description: string;
}

// Least privilege first: only the Cluster Terminal genuinely needs escalation.
export const POLICY_OPTIONS = [
  { value: 'view', label: 'Read-Only (AmazonEKSViewPolicy)' },
  { value: 'admin', label: 'Admin (AmazonEKSAdminPolicy)' },
  {
    value: 'cluster_admin',
    label: 'Cluster Admin (AmazonEKSClusterAdminPolicy — required for Terminal)',
  },
];

/** Short tier names for status chips, where the policy ARN would not fit. */
export const POLICY_LABELS: Record<string, string> = {
  view: 'Read-Only',
  admin: 'Admin',
  cluster_admin: 'Cluster Admin',
};

export interface ConfigMapGuidance {
  mode: string;
  principalArn?: string;
  eksctlCommand?: string;
  awsAuthSnippet?: string;
}

export interface AuditEntry {
  id: string;
  userEmail: string;
  action: string;
  policyArn: string;
  status: string;
  detail: string;
  createdAt: string;
}

/** Live access-entry state reported by `GET .../access-status`. */
export interface AccessStatus {
  /** False for delegated read-only deployments and connectors with no access entry path. */
  available: boolean;
  /** False when access entries are impossible (CONFIG_MAP, IAM user principal). */
  supported: boolean;
  reason: string;
  authMode: string;
  principalArn: string;
  /** `null` when the connector is too narrow to read its own policies, i.e. unknown. */
  entryExists: boolean | null;
  currentLevel: string | null;
  associatedPolicyArns: string[];
  levels: Record<string, AccessPolicyLevel>;
  eksctlCommand: string;
  awsAuthSnippet: string;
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
export const parseConfigMapGuidance = (error: unknown): ConfigMapGuidance | null => {
  if (!(error instanceof ApiError) || error.status !== 409) return null;
  const payload = error.payload as { detail?: unknown } | undefined;
  const detail = payload?.detail;
  if (detail && typeof detail === 'object') {
    const candidate = detail as ConfigMapGuidance;
    if (candidate.eksctlCommand) return candidate;
  }
  return null;
};

/**
 * Owner-only, and evaluated in this order on purpose: `canPlatform` is always probed so a
 * member without `clusters:write` is reported as lacking it even when they are an owner,
 * and an owner without the scope is not silently treated as privileged.
 */
export const useClusterAccessOwner = (): boolean => {
  const { canPlatform, activeOrg } = useTesserakAuth();
  return canPlatform('clusters:write') && activeOrg?.baseRole === 'owner';
};

export interface ClusterAccessOptions {
  /** When false the hook issues no requests at all and exposes no mutations. */
  enabled: boolean;
  /** Fired after a successful grant/revoke so the caller can revalidate its own data. */
  onMutated?: () => void;
}

/**
 * Owns the grant/revoke state machine shared by both surfaces: policy tiers, the audit
 * trail, busy/error flags and the structured `409` CONFIG_MAP guidance.
 */
export const useClusterAccess = (cluster: ClusterTarget, options: ClusterAccessOptions) => {
  const { enabled, onMutated } = options;
  // Keep the latest callback without re-running the effects below on every render.
  const onMutatedRef = useRef(onMutated);
  onMutatedRef.current = onMutated;

  const base = clusterApi(cluster);
  const [levels, setLevels] = useState<Record<string, AccessPolicyLevel>>({});
  const [policyLevel, setPolicyLevel] = useState('view');
  const [busy, setBusy] = useState(false);
  const [grantError, setGrantError] = useState('');
  const [guidance, setGuidance] = useState<ConfigMapGuidance | null>(null);
  const [granted, setGranted] = useState<string | null>(null);
  const [audit, setAudit] = useState<AuditEntry[]>([]);
  // A tier the owner picked by hand must survive a later background refresh.
  const policyTouched = useRef(false);

  const loadAudit = useCallback(async () => {
    if (!enabled) return;
    try {
      const res = await request<{ entries: AuditEntry[] }>(`${base}/access-audit`);
      setAudit(res.entries || []);
    } catch {
      setAudit([]);
    }
  }, [base, enabled]);

  /** Fetch the tier descriptors and, unless the owner already chose, adopt the default. */
  const loadLevels = useCallback(async () => {
    if (!enabled) return null;
    try {
      const res = await request<{ levels: Record<string, AccessPolicyLevel>; defaultLevel: string }>(
        `${base}/access-policies`
      );
      setLevels(res.levels || {});
      return res.defaultLevel || 'view';
    } catch {
      // POLICY_OPTIONS already lists every tier, so the dropdown stays usable.
      return null;
    }
  }, [base, enabled]);

  /** Adopt `preferred` (e.g. the live tier) as the dropdown value, never overriding a choice. */
  const ensurePolicyDefault = useCallback((preferred?: string | null) => {
    if (policyTouched.current) return;
    const next = preferred || 'view';
    setPolicyLevel((current) => (current === next ? current : next));
  }, []);

  const choosePolicyLevel = useCallback((level: string) => {
    policyTouched.current = true;
    setPolicyLevel(level);
  }, []);

  /**
   * Seed the tier descriptors from an `/access-status` payload, which already carries them,
   * so a surface that has the live status does not also need `/access-policies`. A real
   * `/access-policies` response still wins when both are available.
   */
  const adoptLevels = useCallback((next: Record<string, AccessPolicyLevel>) => {
    if (!next || Object.keys(next).length === 0) return;
    setLevels((current) => (Object.keys(current).length > 0 ? current : next));
  }, []);

  const grant = useCallback(async () => {
    setBusy(true);
    setGrantError('');
    setGuidance(null);
    try {
      const res = await request<{
        granted: boolean;
        entryCreated?: boolean;
        principalArn?: string;
        policyLevel?: string;
      }>(`${base}/grant-access`, {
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
        onMutatedRef.current?.();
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
  }, [base, loadAudit, policyLevel]);

  /** Resolves `true` only on success, so callers can close their confirmation dialog. */
  const revoke = useCallback(async (): Promise<boolean> => {
    setBusy(true);
    setGrantError('');
    try {
      await request(`${base}/grant-access`, { method: 'DELETE' });
      setGranted(null);
      await loadAudit();
      onMutatedRef.current?.();
      return true;
    } catch (e) {
      setGrantError(errorMessage(e));
      return false;
    } finally {
      setBusy(false);
    }
  }, [base, loadAudit]);

  // Loading stays caller-driven on purpose: the banner is mounted on every workspace page
  // but only renders once access has failed, so auto-fetching here would fire an
  // `/access-audit` request on every page an owner visits, working access or not.

  return {
    base,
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
    adoptLevels,
    grant,
    revoke,
  };
};

/** Copy-pasteable `eksctl` / `aws-auth` remediation for clusters without access entries. */
export const ConfigMapGuidanceAlert: React.FC<{ guidance: ConfigMapGuidance }> = ({ guidance }) => (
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
);

/** Most recent Tesserak-initiated access change, plus the three before it. */
export const AccessAuditTrail: React.FC<{ audit: AuditEntry[] }> = ({ audit }) => {
  const latest = audit[0];
  if (!latest) return null;
  return (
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
  );
};

/** Why the grant is workspace-wide, and why only the owner holds the lever. */
export const AccessSharedRoleNote: React.FC = () => (
  <Typography variant="caption" sx={{ color: '#475569' }}>
    This grants access to the shared workspace AWS connector role, so it applies to every workspace
    member. Only the workspace owner can change it; Tesserak workspace roles then control what each
    member may do on top of that AWS grant.
  </Typography>
);

/** Shown to members who cannot change the grant themselves. */
export const AccessAskOwnerNote: React.FC = () => (
  <Alert severity="info">
    Ask a workspace owner to grant Kubernetes access to the workspace connector role for this cluster.
    Access is shared by the whole workspace, so owners manage it alone — your Tesserak workspace
    permissions are unaffected by this message.
  </Alert>
);

/** The tier selector, shared so both surfaces offer the same three least-privilege tiers. */
export const AccessPolicySelect: React.FC<{
  levels: Record<string, AccessPolicyLevel>;
  value: string;
  onChange: (level: string) => void;
  disabled?: boolean;
}> = ({ levels, value, onChange, disabled = false }) => {
  const selected = levels[value];
  return (
    <Stack spacing={0.5}>
      <TextField
        select
        size="small"
        label="Access policy"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        disabled={disabled}
        sx={{ minWidth: { sm: 380, xs: '100%' } }}
        inputProps={{ 'aria-label': 'Access policy' }}
      >
        {POLICY_OPTIONS.map((option) => (
          <MenuItem key={option.value} value={option.value}>
            {option.label}
          </MenuItem>
        ))}
      </TextField>
      {selected && (
        <Typography variant="caption" sx={{ color: '#475569' }}>
          {selected.description} {selected.policyArn}
        </Typography>
      )}
    </Stack>
  );
};