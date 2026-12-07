import React, { useState, useEffect, useRef } from 'react';
import {
  Box,
  CardContent,
  Typography,
  Chip,
  IconButton,
  Stack,
  Tooltip,
} from '@mui/material';
import DeleteIcon from '@mui/icons-material/Delete';
import EditIcon from '@mui/icons-material/Edit';
import CloudIcon from '@mui/icons-material/Cloud';
import SecurityIcon from '@mui/icons-material/Security';
import KeyIcon from '@mui/icons-material/VpnKey';
import DnsIcon from '@mui/icons-material/Dns';
import VerifiedUserIcon from '@mui/icons-material/VerifiedUser';
import { useTesserakAuth } from '../../auth/AuthContext';
import { apiUrl } from '../../config/api';
import { ConfirmDeleteDialog } from '../ConfirmDeleteDialog';
import Perspective3DCard from '../Perspective3DCard';

export type AwsAuthMethod = 'access_key' | 'iam_role' | 'oidc_role' | 'host_role';

export type PermissionTier = 'FullManagement' | 'EksAndNetworking' | 'ReadOnlyAudit';

export interface Connector {
  id: string;
  accountName: string;
  type: 'aws';
  authMethod?: AwsAuthMethod;
  accessKey?: string;
  accessKeyMasked?: string;
  hasSecretKey?: boolean;
  hasExternalId?: boolean;
  region?: string;
  roleArn?: string;
  permissionTier?: PermissionTier | string;
  credentialHint?: string;
  clusterRoleArn?: string;
  nodeRoleArn?: string;
  status: 'connected' | 'disconnected' | 'error';
  createdAt: string;
  createdBy: string;
  lastUpdated: string;
  accountId?: string;
}

interface ConnectorListProps {
  connectors: Connector[];
  onDelete?: (id: string) => Promise<void> | void;
  onEdit?: (connector: Connector) => void;
  onStatusUpdate?: (updatedConnectors: Connector[]) => void;
}

const AUTH_METHOD_META: Record<
  AwsAuthMethod,
  { label: string; color: string; bgcolor: string; borderColor: string; icon: React.ReactElement }
> = {
  iam_role: {
    label: 'IAM Role',
    color: '#1d4ed8',
    bgcolor: '#eff6ff',
    borderColor: 'rgba(37, 99, 235, 0.35)',
    icon: <SecurityIcon sx={{ fontSize: 15, color: '#2563eb !important' }} />,
  },
  oidc_role: {
    label: 'OIDC Keyless',
    color: '#4338ca',
    bgcolor: '#eef2ff',
    borderColor: 'rgba(67, 56, 202, 0.35)',
    icon: <VerifiedUserIcon sx={{ fontSize: 15, color: '#4338ca !important' }} />,
  },
  host_role: {
    label: 'Host Role',
    color: '#0f172a',
    bgcolor: '#f1f5f9',
    borderColor: 'rgba(15, 23, 42, 0.25)',
    icon: <DnsIcon sx={{ fontSize: 15, color: '#0f172a !important' }} />,
  },
  access_key: {
    label: 'Access Key',
    color: '#334155',
    bgcolor: '#f8fafc',
    borderColor: 'rgba(15, 23, 42, 0.2)',
    icon: <KeyIcon sx={{ fontSize: 15, color: '#475569 !important' }} />,
  },
};

const PERMISSION_TIER_LABELS: Record<string, string> = {
  FullManagement: 'Full Management',
  EksAndNetworking: 'EKS & Networking',
  ReadOnlyAudit: 'Read-Only Audit',
};

const ConnectorList: React.FC<ConnectorListProps> = ({
  connectors,
  onDelete,
  onEdit,
  onStatusUpdate,
}) => {
  const [deleteTarget, setDeleteTarget] = useState<Connector | null>(null);
  const [deleting, setDeleting] = useState(false);
  const { userEmail: authEmail } = useTesserakAuth();
  const userEmail = authEmail || localStorage.getItem('currentUser') || '';
  const connectorsRef = useRef(connectors);
  connectorsRef.current = connectors;
  const onStatusUpdateRef = useRef(onStatusUpdate);
  onStatusUpdateRef.current = onStatusUpdate;
  const connectorIdsKey = connectors.map((c) => c.id).join(',');

  useEffect(() => {
    if (!connectorIdsKey || !userEmail) return;

    let cancelled = false;
    const checkStatus = async () => {
      try {
        const response = await fetch(apiUrl('/api/connections/status'), {
          headers: {
            'x-user-email': userEmail,
            Accept: 'application/json',
          },
        });

        if (!response.ok) throw new Error('Failed to check connections status');

        const statusList = await response.json();
        if (cancelled || !Array.isArray(statusList)) return;

        const currentConnectors = connectorsRef.current;
        const updatedConnectors = currentConnectors.map((conn) => {
          const status = statusList.find((s: Record<string, any>) => s.id === conn.id);
          if (!status) return conn;
          return {
            ...conn,
            status: status.status || conn.status,
            accountId: status.accountId ?? conn.accountId,
            authMethod: status.authMethod || conn.authMethod,
            roleArn: status.roleArn ?? conn.roleArn,
            permissionTier: status.permissionTier ?? conn.permissionTier,
            clusterRoleArn: status.clusterRoleArn ?? conn.clusterRoleArn,
            nodeRoleArn: status.nodeRoleArn ?? conn.nodeRoleArn,
            credentialHint: status.credentialHint ?? conn.credentialHint,
            region: status.region ?? conn.region,
          };
        });

        if (JSON.stringify(updatedConnectors) !== JSON.stringify(currentConnectors)) {
          onStatusUpdateRef.current?.(updatedConnectors);
        }
      } catch (error) {
        console.error('Error checking connections status:', error);
      }
    };

    void checkStatus();
    const interval = setInterval(checkStatus, 120000);
    return () => {
      cancelled = true;
      clearInterval(interval);
    };
  }, [connectorIdsKey, userEmail]);

  if (connectors.length === 0) {
    return (
      <Perspective3DCard
        perspective={1200}
        baseRotateX={2}
        baseRotateY={2}
        sx={{ p: 4, textAlign: 'center' }}
      >
        <CloudIcon sx={{ fontSize: 42, color: 'primary.light', mb: 1 }} />
        <Typography variant="h6" gutterBottom>
          No AWS Connections Yet
        </Typography>
        <Typography variant="body2" color="text.secondary">
          Connect an AWS account via IAM Role (CloudFormation), OIDC Keyless, Access Keys, or Host
          Profile to start discovering and provisioning EKS clusters.
        </Typography>
      </Perspective3DCard>
    );
  }

  return (
    <>
      <Stack spacing={2.5}>
        {connectors.map((connector) => {
          const method: AwsAuthMethod = connector.authMethod || 'access_key';
          const authMeta = AUTH_METHOD_META[method] || AUTH_METHOD_META.access_key;
          const tierLabel = connector.permissionTier
            ? PERMISSION_TIER_LABELS[connector.permissionTier] || connector.permissionTier
            : null;
          const credentialHint =
            connector.credentialHint ||
            connector.roleArn ||
            connector.accessKeyMasked ||
            connector.accessKey ||
            '';

          return (
            <Perspective3DCard
              key={connector.id}
              perspective={1200}
              baseRotateX={2}
              baseRotateY={2}
              hoverLiftZ={10}
            >
              <CardContent sx={{ p: 2.5 }}>
                <Box
                  sx={{
                    display: 'flex',
                    justifyContent: 'space-between',
                    alignItems: 'center',
                    gap: 1,
                  }}
                >
                  <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.25, minWidth: 0 }}>
                    <CloudIcon color="primary" />
                    <Typography variant="h6" sx={{ fontWeight: 700, color: '#09090b' }} noWrap>
                      {connector.accountName}
                    </Typography>
                  </Box>
                  <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.5, flexShrink: 0 }}>
                    {onEdit && (
                      <Tooltip title="Refresh / Edit Credentials">
                        <IconButton
                          aria-label={`Edit ${connector.accountName}`}
                          onClick={(event) => {
                            event.stopPropagation();
                            onEdit(connector);
                          }}
                          size="small"
                          sx={{ color: '#2563eb' }}
                        >
                          <EditIcon fontSize="small" />
                        </IconButton>
                      </Tooltip>
                    )}
                    {onDelete && (
                      <Tooltip title="Delete Connection">
                        <IconButton
                          aria-label={`Delete ${connector.accountName}`}
                          onClick={(event) => {
                            event.stopPropagation();
                            setDeleteTarget(connector);
                          }}
                          size="small"
                          color="error"
                        >
                          <DeleteIcon fontSize="small" />
                        </IconButton>
                      </Tooltip>
                    )}
                  </Box>
                </Box>

                <Box
                  sx={{
                    mt: 1.5,
                    display: 'flex',
                    gap: 1,
                    alignItems: 'center',
                    flexWrap: 'wrap',
                  }}
                >
                  <Chip
                    icon={authMeta.icon}
                    label={authMeta.label}
                    size="small"
                    sx={{
                      bgcolor: authMeta.bgcolor,
                      color: authMeta.color,
                      border: `1px solid ${authMeta.borderColor}`,
                      fontWeight: 700,
                    }}
                  />
                  <Chip
                    label={connector.status}
                    size="small"
                    color={connector.status === 'connected' ? 'success' : 'error'}
                    sx={{ fontWeight: 600 }}
                  />
                  {connector.accountId && (
                    <Chip
                      label={`Account: ${connector.accountId}`}
                      size="small"
                      sx={{
                        bgcolor: '#09090b',
                        color: '#ffffff',
                        fontWeight: 600,
                      }}
                    />
                  )}
                  {tierLabel && (
                    <Chip
                      label={tierLabel}
                      size="small"
                      variant="outlined"
                      sx={{
                        borderColor: 'rgba(15, 23, 42, 0.22)',
                        color: '#334155',
                        fontWeight: 600,
                      }}
                    />
                  )}
                  {connector.region && (
                    <Chip
                      label={connector.region}
                      size="small"
                      variant="outlined"
                      sx={{
                        borderColor: 'rgba(15, 23, 42, 0.16)',
                        color: '#475569',
                      }}
                    />
                  )}
                </Box>

                {credentialHint && (
                  <Typography
                    variant="caption"
                    sx={{
                      display: 'inline-block',
                      mt: 1.25,
                      px: 1.2,
                      py: 0.4,
                      borderRadius: 1.5,
                      bgcolor: '#f8fafc',
                      border: '1px solid rgba(15, 23, 42, 0.1)',
                      fontFamily: 'monospace',
                      color: '#0f172a',
                      wordBreak: 'break-all',
                    }}
                  >
                    {credentialHint}
                  </Typography>
                )}

                <Typography variant="body2" color="text.secondary" sx={{ mt: 1.5 }}>
                  Created by {connector.createdBy} on{' '}
                  {new Date(connector.createdAt).toLocaleDateString()}
                </Typography>
              </CardContent>
            </Perspective3DCard>
          );
        })}
      </Stack>

      <ConfirmDeleteDialog
        open={Boolean(deleteTarget)}
        title="Delete AWS Connection?"
        description={
          <>
            Are you sure you want to delete AWS connection{' '}
            <strong>{deleteTarget?.accountName}</strong>
            {deleteTarget?.accountId ? ` (Account ${deleteTarget.accountId})` : ''}? This action
            cannot be undone.
          </>
        }
        confirmLabel="Confirm Delete"
        loading={deleting}
        onCancel={() => !deleting && setDeleteTarget(null)}
        onConfirm={async () => {
          if (!deleteTarget || !onDelete) return;
          setDeleting(true);
          try {
            await onDelete(deleteTarget.id);
            setDeleteTarget(null);
          } finally {
            setDeleting(false);
          }
        }}
      />
    </>
  );
};

export default ConnectorList;
