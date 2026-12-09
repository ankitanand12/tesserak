import React, { useState } from 'react';
import {
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Button,
  Box,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Tooltip,
  Typography,
} from '@mui/material';
import {
  Warning as WarningIcon,
  CheckCircle as CheckCircleIcon,
  Error as ErrorIcon,
  Sync as SyncIcon,
  DeleteOutline as DeleteIcon,
  ChevronRight as ChevronRightIcon,
  Terminal as TerminalIcon,
  AccountTree as BrowseIcon,
} from '@mui/icons-material';
import { Cluster } from '../types/cluster';

// Cobalt system tokens (frontend/src/styles/tokens.css is the source of truth)
const cobalt = {
  paper: '#f8fbfe',
  paper2: '#eff3f8',
  ink: '#111825',
  ink2: '#363e49',
  muted: '#5d646e',
  rule: '#dadee4',
  rule2: '#c2c8cf',
  graphite: '#121823',
  graphite2: '#1e2532',
  graphiteInk: '#e3e8ee',
  accent: '#0462d3',
  accentWash: '#e3f0ff',
  accentDeep: '#0040bb',
  error: '#be2323',
  success: '#21763c',
  warning: '#c47d04',
  display: '"Familjen Grotesk", system-ui, sans-serif',
  mono: '"JetBrains Mono", ui-monospace, monospace',
};

interface ClusterTableProps {
  clusters: Cluster[];
  onDeleteCluster: (name: string) => void;
  onSyncCluster?: (name: string) => void;
  onSelectCluster?: (name: string) => void;
  onOpenTerminal?: (cluster: Cluster) => void;
  onOpenBrowser?: (cluster: Cluster) => void;
  syncingCluster?: string | null;
  emptyMessage?: string;
}

// Status is text with one icon — never a filled chip.
const getStatusMeta = (status: string, deletedAt?: string | null) => {
  if (deletedAt || status === 'NOT_AVAILABLE' || status === 'FAILED') {
    return { color: cobalt.error };
  }
  if (status === 'ACTIVE') {
    return { color: cobalt.success };
  }
  return { color: cobalt.warning };
};

const getStateSyncMeta = (stateStatus: string) => {
  if (stateStatus === 'synced' || stateStatus === 'in_sync') {
    return { label: 'Synced', color: cobalt.accentDeep };
  }
  if (stateStatus === 'differences_found') {
    return { label: 'Needs Sync', color: cobalt.warning };
  }
  if (stateStatus === 'missing_local') {
    return { label: 'AWS Only', color: cobalt.ink2 };
  }
  if (stateStatus === 'deleted') {
    return { label: 'Deleted', color: cobalt.error };
  }
  return { label: 'Unknown', color: cobalt.muted };
};

const ClusterTable: React.FC<ClusterTableProps> = ({
  clusters,
  onDeleteCluster,
  onSyncCluster,
  onSelectCluster,
  onOpenTerminal,
  onOpenBrowser,
  syncingCluster,
  emptyMessage,
}) => {
  const [confirmTarget, setConfirmTarget] = useState<string | null>(null);

  const handleConfirmDelete = () => {
    if (!confirmTarget) return;
    const name = confirmTarget;
    setConfirmTarget(null);
    onDeleteCluster(name);
  };

  return (
    <>
      <TableContainer
        tabIndex={0}
        role="region"
        aria-label="Kubernetes clusters inventory"
        sx={{
          overflowX: 'auto',
          maxBlockSize: 540,
          '&:focus-visible': {
            outline: '2px solid var(--color-focus)',
            outlineOffset: '2px',
            borderRadius: 1,
          },
        }}
      >
        <Table size="small" stickyHeader>
          <TableHead>
            <TableRow
              sx={{
                '& th': {
                  bgcolor: cobalt.paper,
                  borderBottom: `1px solid ${cobalt.rule2}`,
                  fontWeight: 500,
                  color: cobalt.muted,
                  py: 1.4,
                  whiteSpace: 'nowrap',
                },
              }}
            >
              <TableCell component="th" scope="col">Cluster</TableCell>
              <TableCell component="th" scope="col">AWS Account</TableCell>
              <TableCell component="th" scope="col">Region</TableCell>
              <TableCell component="th" scope="col">K8s Version</TableCell>
              <TableCell component="th" scope="col">AWS Status</TableCell>
              <TableCell component="th" scope="col">State Sync</TableCell>
              <TableCell component="th" scope="col">Created</TableCell>
              <TableCell component="th" scope="col" align="right">Actions</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {clusters.length === 0 ? (
              <TableRow>
                <TableCell colSpan={8} align="center" sx={{ py: 5, borderBottom: 'none' }}>
                  <Typography variant="body2" color="text.secondary">
                    {emptyMessage ||
                      'No clusters found yet. Connect an AWS account or create a cluster to see live state.'}
                  </Typography>
                </TableCell>
              </TableRow>
            ) : (
              clusters.map((cluster) => {
                const statusMeta = getStatusMeta(cluster.status, cluster.deletedAt);
                const syncMeta = getStateSyncMeta(cluster.stateStatus);
                const isSyncing = syncingCluster === cluster.name;

                return (
                  <TableRow
                    key={cluster.name}
                    onClick={onSelectCluster ? () => onSelectCluster(cluster.name) : undefined}
                    sx={{
                      opacity: cluster.deletedAt ? 0.72 : 1,
                      backgroundColor: cluster.deletedAt ? 'rgba(17, 24, 37, 0.03)' : 'inherit',
                      cursor: onSelectCluster ? 'pointer' : 'default',
                      transition: 'background-color 120ms ease',
                      '&:hover': { bgcolor: cobalt.paper2 },
                      '&:hover .cluster-name-label': onSelectCluster
                        ? { color: cobalt.accentDeep, textDecoration: 'underline', textUnderlineOffset: '0.16em' }
                        : undefined,
                      '&:hover .cluster-inspect-chevron': onSelectCluster
                        ? { opacity: 1, transform: 'translateX(2px)', color: cobalt.accent }
                        : undefined,
                    }}
                  >
                    <TableCell component="th" scope="row" sx={{ fontWeight: 500, color: cobalt.ink, maxWidth: 260 }}>
                      <Box sx={{ display: 'inline-flex', alignItems: 'center', gap: 0.5 }}>
                        <Typography
                          variant="body2"
                          className="cluster-name-label"
                          sx={{ fontWeight: 500, fontFamily: cobalt.display, color: cobalt.ink, transition: 'color 120ms ease' }}
                        >
                          {cluster.name}
                        </Typography>
                        {onSelectCluster && (
                          <ChevronRightIcon
                            className="cluster-inspect-chevron"
                            sx={{
                              fontSize: 16,
                              color: cobalt.muted,
                              opacity: 0.75,
                              transition: 'transform 120ms ease, opacity 120ms ease, color 120ms ease',
                            }}
                          />
                        )}
                      </Box>
                      {cluster.endpoint && (
                        <Typography
                          variant="caption"
                          sx={{
                            fontFamily: cobalt.mono,
                            color: cobalt.muted,
                            display: 'block',
                            overflow: 'hidden',
                            textOverflow: 'ellipsis',
                            whiteSpace: 'nowrap',
                          }}
                          title={cluster.endpoint}
                        >
                          {cluster.endpoint}
                        </Typography>
                      )}
                    </TableCell>
                    <TableCell sx={{ fontFamily: cobalt.mono, fontSize: '0.78rem', color: cobalt.ink2 }}>
                      {cluster.accountId}
                    </TableCell>
                    <TableCell sx={{ color: cobalt.ink2 }}>{cluster.region}</TableCell>
                    <TableCell sx={{ fontFamily: cobalt.mono, fontSize: '0.78rem', color: cobalt.ink2 }}>
                      {cluster.version}
                    </TableCell>
                    <TableCell>
                      <Box
                        component="span"
                        sx={{
                          display: 'inline-flex',
                          alignItems: 'center',
                          gap: 0.75,
                          fontFamily: cobalt.display,
                          fontWeight: 500,
                          fontSize: '0.8rem',
                          color: statusMeta.color,
                        }}
                      >
                        {cluster.deletedAt ? (
                          <Tooltip
                            title={`Deleted ${
                              cluster.deletedBy === 'aws-console'
                                ? 'from AWS Console'
                                : 'using this tool'
                            }`}
                          >
                            <Box component="span" sx={{ display: 'inline-flex' }}>
                              <ErrorIcon sx={{ fontSize: 15, color: 'inherit' }} />
                            </Box>
                          </Tooltip>
                        ) : cluster.status === 'ACTIVE' ? (
                          <CheckCircleIcon sx={{ fontSize: 15, color: 'inherit' }} />
                        ) : cluster.status === 'CREATING' ? (
                          <CircularProgress size={13} sx={{ color: statusMeta.color }} />
                        ) : cluster.status === 'NOT_AVAILABLE' || cluster.status === 'FAILED' ? (
                          <ErrorIcon sx={{ fontSize: 15, color: 'inherit' }} />
                        ) : (
                          <WarningIcon sx={{ fontSize: 15, color: 'inherit' }} />
                        )}
                        {cluster.status}
                      </Box>
                    </TableCell>
                    <TableCell>
                      <Tooltip
                        title={
                          cluster.stateDifferences && cluster.stateDifferences.length > 0
                            ? cluster.stateDifferences.join(', ')
                            : syncMeta.label === 'AWS Only'
                            ? 'Exists on AWS EKS; click Sync to track in Tesserak state'
                            : syncMeta.label === 'Needs Sync'
                            ? 'Local state differs from AWS EKS; click Sync to reconcile'
                            : ''
                        }
                      >
                        <Box
                          component="span"
                          sx={{
                            display: 'inline-flex',
                            alignItems: 'center',
                            gap: 0.75,
                            fontFamily: cobalt.display,
                            fontWeight: 500,
                            fontSize: '0.8rem',
                            color: syncMeta.color,
                          }}
                        >
                          {syncMeta.label === 'Synced' && <CheckCircleIcon sx={{ fontSize: 15, color: 'inherit' }} />}
                          {syncMeta.label === 'Needs Sync' && <SyncIcon sx={{ fontSize: 15, color: 'inherit' }} />}
                          {syncMeta.label}
                        </Box>
                      </Tooltip>
                    </TableCell>
                    <TableCell sx={{ whiteSpace: 'nowrap', fontFamily: cobalt.mono, fontSize: '0.78rem', color: cobalt.ink2 }}>
                      {new Date(cluster.createdAt).toLocaleDateString()}
                      {cluster.deletedAt && (
                        <Box component="span" sx={{ color: cobalt.muted, ml: 1 }}>
                          (deleted: {new Date(cluster.deletedAt).toLocaleDateString()})
                        </Box>
                      )}
                    </TableCell>
                    <TableCell align="right" sx={{ whiteSpace: 'nowrap' }}>
                      {!cluster.deletedAt && (
                        <Box
                          sx={{ display: 'inline-flex', gap: 1, alignItems: 'center' }}
                          onClick={(e) => e.stopPropagation()}
                        >
                          {onOpenBrowser && cluster.status === 'ACTIVE' && (
                            <Tooltip title={`Open Resource Browser for ${cluster.name}`}>
                              <Button
                                variant="outlined"
                                size="small"
                                aria-label={`Browse ${cluster.name}`}
                                startIcon={<BrowseIcon fontSize="small" />}
                                onClick={(e) => {
                                  e.stopPropagation();
                                  onOpenBrowser(cluster);
                                }}
                              >
                                Browse
                              </Button>
                            </Tooltip>
                          )}
                          {onOpenTerminal && cluster.status === 'ACTIVE' && (
                            <Tooltip title={`Launch Cluster Terminal for ${cluster.name}`}>
                              <Button
                                variant="outlined"
                                size="small"
                                aria-label={`Terminal ${cluster.name}`}
                                startIcon={<TerminalIcon fontSize="small" />}
                                onClick={(e) => {
                                  e.stopPropagation();
                                  onOpenTerminal(cluster);
                                }}
                              >
                                Terminal
                              </Button>
                            </Tooltip>
                          )}
                          {onSyncCluster && (
                            <Button
                              variant="outlined"
                              size="small"
                              disabled={isSyncing}
                              aria-label={`Sync ${cluster.name}`}
                              startIcon={isSyncing ? <CircularProgress size={13} /> : <SyncIcon fontSize="small" />}
                              onClick={(e) => {
                                e.stopPropagation();
                                onSyncCluster(cluster.name);
                              }}
                            >
                              {isSyncing ? 'Syncing' : 'Sync'}
                            </Button>
                          )}
                          <Button
                            variant="outlined"
                            color="error"
                            size="small"
                            aria-label={`Delete ${cluster.name}`}
                            startIcon={<DeleteIcon fontSize="small" />}
                            onClick={(e) => {
                              e.stopPropagation();
                              setConfirmTarget(cluster.name);
                            }}
                          >
                            Delete
                          </Button>
                        </Box>
                      )}
                    </TableCell>
                  </TableRow>
                );
              })
            )}
          </TableBody>
        </Table>
      </TableContainer>

      <Dialog open={Boolean(confirmTarget)} onClose={() => setConfirmTarget(null)} maxWidth="xs" fullWidth>
        <DialogTitle
          sx={{
            bgcolor: cobalt.graphite2,
            color: cobalt.graphiteInk,
            fontFamily: cobalt.display,
            fontWeight: 500,
            fontSize: '1.05rem',
            letterSpacing: '-0.01em',
          }}
        >
          Delete EKS Cluster?
        </DialogTitle>
        <DialogContent sx={{ pt: '20px !important' }}>
          <Typography variant="body2" sx={{ color: cobalt.ink2 }}>
            This will initiate live AWS EKS cluster deletion for{' '}
            <strong>{confirmTarget}</strong> and record the deletion event in local cluster state.
          </Typography>
        </DialogContent>
        <DialogActions sx={{ px: 3, pb: 2.5 }}>
          <Button onClick={() => setConfirmTarget(null)} sx={{ color: cobalt.ink2 }}>
            Cancel
          </Button>
          <Button variant="contained" color="error" onClick={handleConfirmDelete}>
            Confirm Delete
          </Button>
        </DialogActions>
      </Dialog>
    </>
  );
};

export default ClusterTable;
