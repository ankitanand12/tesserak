import React, { lazy, Suspense, useCallback, useEffect, useState } from 'react';
import {
  Alert,
  Box,
  Breadcrumbs,
  Button,
  Chip,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  LinearProgress,
  MenuItem,
  Stack,
  Tab,
  Tabs,
  TextField,
  Typography,
} from '@mui/material';
import {
  Add as AddIcon,
  Refresh as RefreshIcon,
  Terminal as TerminalIcon,
} from '@mui/icons-material';
import { useLocation, useNavigate, useParams } from 'react-router-dom';
import { useTesserakAuth } from '../auth/AuthContext';
import {
  ClusterTarget,
  clusterApi,
  errorMessage,
  request,
  scopePath,
  useClusterRead,
  workspacePath,
} from '../components/ClusterWorkspace/api';
import ClusterDetails from './ClusterDetails';
import { ClusterSummaryPanel } from '../components/ClusterWorkspace/Capacity';
import { ClusterAccessBanner } from '../components/ClusterWorkspace/ClusterAccessBanner';
import ResourceExplorer from '../components/ClusterWorkspace/ResourceExplorer';

const ClusterToolbox = lazy(() => import('../components/ClusterWorkspace/ClusterToolbox'));

interface PageProps {
  page: 'overview' | 'browse' | 'terminal';
}

const SAMPLE_YAML = `apiVersion: v1
kind: ConfigMap
metadata:
  name: tesserak-sample-config
  namespace: default
data:
  managed-by: tesserak
`;

// Keep the EKS inspector for legacy bookmarks, but don't guess between enrolled namesakes.
export function LegacyClusterRoute() {
  const { clusterName } = useParams();
  const { sessionUser } = useTesserakAuth();
  const navigate = useNavigate();
  const verified = sessionUser?.authProvider === 'auth0' || sessionUser?.authProvider === 'email';
  const directory = useClusterRead<{ clusters: ClusterTarget[] }>(verified ? '/api/kubernetes/clusters' : null);
  if (directory.loading) return <LinearProgress aria-label="Resolving cluster bookmark" />;
  const matches = directory.data?.clusters.filter((c) => c.name === clusterName) || [];
  if (matches.length > 1) {
    return (
      <Stack spacing={2}>
        <Typography variant="h5" component="h1">
          Choose the cluster for this bookmark
        </Typography>
        <Typography>{clusterName} is enrolled in more than one location. Choose an account and region.</Typography>
        {matches.map((c) => (
          <Button
            variant="outlined"
            key={scopePath(c)}
            onClick={() => navigate(workspacePath(c, 'overview'), { replace: true })}
          >
            {c.name} · {c.accountId} · {c.region}
          </Button>
        ))}
      </Stack>
    );
  }
  return (
    <>
      {directory.error && (
        <Alert severity="warning">
          Could not resolve enrolled Kubernetes workspaces: {directory.error}. Showing the existing AWS connector view.
        </Alert>
      )}
      <ClusterDetails />
    </>
  );
}

const ClusterWorkspace: React.FC<PageProps> = ({ page }) => {
  const { accountId, region, clusterName } = useParams();
  const { sessionKey, userEmail } = useTesserakAuth();
  if (!accountId || !region || !clusterName) return <Alert severity="error">Incomplete cluster address.</Alert>;
  return (
    <Workspace
      key={JSON.stringify([sessionKey || userEmail, accountId, region, clusterName])}
      cluster={{ accountId, region, name: clusterName }}
      page={page}
    />
  );
};

function Workspace({ cluster, page }: PageProps & { cluster: ClusterTarget }) {
  const navigate = useNavigate();
  const location = useLocation();
  const [revision, refresh] = useState(0);
  const search = new URLSearchParams(location.search);
  const autostart = search.get('autostart') === '1';
  const initialNode = search.get('node') || '';

  const [terminalIntent, setTerminalIntent] = useState(() => (page === 'terminal' && autostart ? 1 : 0));
  const [createOpen, setCreateOpen] = useState(false);
  const [manifestText, setManifestText] = useState(SAMPLE_YAML);
  const [applyBusy, setApplyBusy] = useState(false);
  const [applyResult, setApplyResult] = useState('');
  const [applyError, setApplyError] = useState('');

  const consumeTerminalIntent = useCallback(() => setTerminalIntent(0), []);

  useEffect(() => {
    if (page === 'terminal' && autostart) {
      setTerminalIntent((n) => (n > 0 ? n : 1));
    }
  }, [page, autostart]);

  const directory = useClusterRead<{ clusters: ClusterTarget[] }>('/api/kubernetes/clusters');
  const fleet = directory.data?.clusters || [];
  const base = clusterApi(cluster);
  // A cluster-side 401 means the EKS access entry is missing, not that RBAC denied you.
  const summary = useClusterRead<Record<string, unknown>>(`${base}/summary`);

  const openPage = (next: PageProps['page']) => {
    const namespace = search.get('ns');
    const qs = new URLSearchParams();
    if (namespace) qs.set('ns', namespace);
    if (next === 'terminal') qs.set('autostart', '1');
    const context = qs.toString() ? `?${qs}` : '';
    navigate(workspacePath(cluster, next) + context);
  };

  const handleApplyManifest = async () => {
    setApplyBusy(true);
    setApplyError('');
    setApplyResult('');
    try {
      const res = await request<{ applied: Array<{ kind: string; name: string; namespace?: string; action: string }> }>(
        `${base}/resources/apply`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ yaml: manifestText, default_namespace: search.get('ns') || 'default' }),
        }
      );
      setApplyResult(
        res.applied
          .map((a) => `${a.action.toUpperCase()} ${a.kind}/${a.name}${a.namespace ? ` (${a.namespace})` : ''}`)
          .join(' · ')
      );
      refresh((r) => r + 1);
    } catch (e) {
      setApplyError(errorMessage(e));
    } finally {
      setApplyBusy(false);
    }
  };

  return (
    <Stack spacing={2.5}>
      <Breadcrumbs aria-label="Cluster workspace">
        <Button size="small" onClick={() => navigate('/clusters')}>
          Clusters
        </Button>
        <Button size="small" onClick={() => navigate('/clusters/workspaces/fleet')}>
          Resource Browser Fleet
        </Button>
        <Typography color="text.primary">{cluster.name}</Typography>
      </Breadcrumbs>

      <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 1.5 }}>
        <Box>
          <Stack direction="row" spacing={1.5} alignItems="center" flexWrap="wrap">
            <Typography component="h1" variant="h4" sx={{ fontWeight: 800, color: '#09090b' }}>
              {cluster.name}
            </Typography>
            {fleet.length > 1 && (
              <TextField
                select
                size="small"
                label="Switch cluster"
                value={scopePath(cluster)}
                onChange={(e) => {
                  const chosen = fleet.find((c) => scopePath(c) === e.target.value);
                  if (chosen) navigate(workspacePath(chosen, page));
                }}
                sx={{ minWidth: 200 }}
              >
                {fleet.map((c) => (
                  <MenuItem key={scopePath(c)} value={scopePath(c)}>
                    {c.name} ({c.region})
                  </MenuItem>
                ))}
              </TextField>
            )}
          </Stack>
          <Stack direction="row" spacing={1} alignItems="center" sx={{ mt: 0.5 }}>
            <Typography variant="body2" color="text.secondary">
              AWS {cluster.accountId} · {cluster.region}
            </Typography>
            <Chip size="small" label="Kubernetes" />
          </Stack>
        </Box>

        <Stack direction="row" spacing={1} flexWrap="wrap">
          <Button
            size="small"
            variant="outlined"
            onClick={() => navigate(`/clusters/${encodeURIComponent(cluster.name)}`)}
          >
            EKS Control Plane
          </Button>
          <Button
            size="small"
            variant="contained"
            startIcon={<AddIcon />}
            onClick={() => {
              setApplyError('');
              setApplyResult('');
              setCreateOpen(true);
            }}
          >
            Create Resource
          </Button>
          {page !== 'terminal' && (
            <Button size="small" variant="outlined" startIcon={<RefreshIcon />} onClick={() => refresh((r) => r + 1)}>
              Refresh data
            </Button>
          )}
        </Stack>
      </Box>

      {applyResult && (
        <Alert severity="success" onClose={() => setApplyResult('')}>
          {applyResult}
        </Alert>
      )}

      <Tabs value={page} onChange={(_, next: PageProps['page']) => openPage(next)} variant="scrollable" aria-label="Cluster views">
        <Tab value="overview" label="Cluster health" />
        <Tab value="browse" label="Resource browser" />
        <Tab
          value="terminal"
          icon={<TerminalIcon fontSize="small" />}
          iconPosition="start"
          label="Terminal"
          onClick={() => setTerminalIntent((n) => n + 1)}
        />
      </Tabs>

      {page === 'overview' && (
        <Stack spacing={2}>
          <ClusterAccessBanner
            cluster={cluster}
            error={summary.error || directory.error}
            onResolved={() => refresh((r) => r + 1)}
          />
          <ClusterSummaryPanel
            cluster={cluster}
            revision={revision}
            navigate={navigate}
            onUpgradeStarted={() => refresh((r) => r + 1)}
          />
        </Stack>
      )}

      {page === 'browse' && (
        <Stack spacing={2}>
          <ClusterAccessBanner
            cluster={cluster}
            error={summary.error || directory.error}
            onResolved={() => refresh((r) => r + 1)}
          />
          <ResourceExplorer
            cluster={cluster}
            search={search}
            revision={revision}
            onChange={(next, replace = false) => navigate(`${workspacePath(cluster, 'browse')}?${next}`, { replace })}
          />
        </Stack>
      )}

      {page === 'terminal' && (
        <Stack spacing={2}>
          <ClusterAccessBanner
            cluster={cluster}
            error={summary.error || directory.error}
            onResolved={() => refresh((r) => r + 1)}
          />
          <Suspense fallback={<LinearProgress aria-label="Loading terminal tools" />}>
            <ClusterToolbox
              cluster={cluster}
              base={base}
              namespace={search.get('ns') || ''}
              initialNode={initialNode}
              launchIntent={terminalIntent}
              consumeIntent={consumeTerminalIntent}
            />
          </Suspense>
        </Stack>
      )}

      <Dialog open={createOpen} onClose={() => setCreateOpen(false)} maxWidth="md" fullWidth>
        <DialogTitle sx={{ bgcolor: '#09090b', color: '#ffffff', fontWeight: 700 }}>
          Create / Apply Kubernetes Resource ({cluster.name})
        </DialogTitle>
        <DialogContent sx={{ pt: '16px !important' }}>
          <Stack spacing={1.5}>
            <Typography variant="body2" color="text.secondary">
              Paste YAML manifests (one or multiple documents separated by <code>---</code>) to create or update resources directly in the cluster.
            </Typography>
            {applyError && <Alert severity="error">{applyError}</Alert>}
            <TextField
              multiline
              minRows={12}
              maxRows={20}
              fullWidth
              value={manifestText}
              onChange={(e) => setManifestText(e.target.value)}
              inputProps={{ style: { fontFamily: 'monospace', fontSize: '0.84rem' } }}
            />
          </Stack>
        </DialogContent>
        <DialogActions sx={{ px: 3, pb: 2 }}>
          <Button onClick={() => setCreateOpen(false)}>Cancel</Button>
          <Button variant="contained" onClick={handleApplyManifest} disabled={applyBusy || !manifestText.trim()}>
            {applyBusy ? 'Applying...' : 'Apply YAML'}
          </Button>
        </DialogActions>
      </Dialog>
    </Stack>
  );
}

export default ClusterWorkspace;
