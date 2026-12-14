import React, { useEffect, useMemo, useState } from 'react';
import {
  Alert,
  Box,
  Button,
  Chip,
  Grid,
  IconButton,
  LinearProgress,
  MenuItem,
  Paper,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
} from '@mui/material';
import {
  CheckCircle as HealthyIcon,
  ErrorOutline as ErrorIcon,
  Refresh as RefreshIcon,
  Storage as NodeIcon,
  Terminal as TerminalIcon,
  WarningAmber as WarningIcon,
} from '@mui/icons-material';
import { Cell, Pie, PieChart, Tooltip as RechartsTooltip } from 'recharts';
import { useNavigate } from 'react-router-dom';
import { invalidateSwrCache, readSwrCache, writeSwrCache } from '../../utils/swrCache';
import {
  ApiError,
  ClusterTarget,
  clusterApi,
  currentSwrUser,
  errorMessage,
  request,
  scopePath,
  useClusterRead,
  withBackendRefreshParam,
  withQuery,
  workspacePath,
} from './api';
import ClusterUpgradeDialog from './ClusterUpgradeDialog';
import SupportChip from '../SupportChip';
import { upgradeButtonCopy } from './versionCompare';
import type { ClusterSupport } from '../../types/cluster';

/** One entry per region: the newest EKS version AWS will create a control plane at.
 *  Fetched once per distinct region rather than once per row, because the upgrade
 *  button's label only needs the target, and the backend caches this per region. */
interface RegionLatest {
  latest: string;
  error: string;
}

interface Amounts {
  capacity: number | null;
  allocatable: number | null;
  requests: number | null;
  limits: number | null;
  usage: number | null;
}

interface NodeErrorInfo {
  name?: string;
  conditions?: string[];
}

interface NodeMiniRow {
  name?: string;
  instanceType?: string;
  unschedulable?: boolean;
  errors?: string[];
  cpuCapacity?: number;
  memoryCapacityGiB?: number;
  cpuAllocatable?: number;
  memoryAllocatableGiB?: number;
}

interface Summary {
  observed_at: string;
  health: string;
  version: string | null;
  namespace: string | null;
  nodes: { total: number; ready: number; unschedulable: number } | null;
  pods: { total: number; pending: number; failed: number } | null;
  cpu: Amounts;
  memory: Amounts;
  metrics_coverage: { reporting: number | null; expected: number | null };
  unavailable: string[];
  availability: Record<string, string>;
  node_errors?: NodeErrorInfo[];
  instance_types?: Array<{ type: string; count: number }>;
  node_items?: NodeMiniRow[];
}

interface ExtendedClusterTarget extends ClusterTarget {
  status?: string;
  version?: string;
  endpoint?: string;
  /** The control plane version, from describe_cluster. Distinct from `version`,
   *  which the fleet-summary endpoint fills from the collector's summary and is
   *  therefore the kubelet's gitVersion. The two disagree for a while after every
   *  upgrade, and only this one answers "is there a control plane hop?". */
  controlPlaneVersion?: string;
}

function quantity(value: number | null | undefined, memory: boolean) {
  if (value == null) return 'Unavailable';
  return `${value.toLocaleString(undefined, { maximumFractionDigits: 2 })} ${memory ? 'GiB' : 'cores'}`;
}

function proportion(value: number | null, base: number | null) {
  return value == null || !base ? '' : ` (${Math.round((100 * value) / base)}%)`;
}

function pctNum(value: number | null, base: number | null): number | null {
  if (value == null || !base) return null;
  return Math.round((100 * value) / base);
}


function HealthChip({ health }: { health: string }) {
  const h = (health || '').toLowerCase();
  const color =
    h === 'healthy'
      ? { bg: '#dcfce7', fg: '#16a34a' }
      : h === 'warning'
      ? { bg: '#fef3c7', fg: '#d97706' }
      : { bg: '#f1f5f9', fg: '#475569' };
  return (
    <Chip
      size="small"
      label={health || 'unknown'}
      sx={{ bgcolor: color.bg, color: color.fg, fontWeight: 700, textTransform: 'capitalize' }}
    />
  );
}

function BarRow({
  label,
  value,
  max,
  color = '#2563eb',
  rightLabel,
}: {
  label: string;
  value: number;
  max: number;
  color?: string;
  rightLabel: string;
}) {
  const pct = max > 0 ? Math.min(100, Math.round((100 * value) / max)) : 0;
  return (
    <Box sx={{ display: 'flex', flexDirection: 'column', gap: 0.5 }}>
      <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 1 }}>
        <Typography variant="body2" sx={{ fontWeight: 600, color: '#09090b' }}>
          {label}
        </Typography>
        <Typography variant="caption" sx={{ fontWeight: 700, color: '#475569' }}>
          {rightLabel}
        </Typography>
      </Box>
      <LinearProgress
        variant="determinate"
        value={pct}
        sx={{
          height: 8,
          borderRadius: 4,
          bgcolor: '#e2e8f0',
          '& .MuiLinearProgress-bar': { bgcolor: color, borderRadius: 4 },
        }}
      />
    </Box>
  );
}

export function ClusterSummaryPanel({
  cluster,
  revision,
  navigate,
  onUpgradeStarted,
}: {
  cluster: ClusterTarget;
  revision: number;
  navigate: (url: string) => void;
  /** Called after an upgrade starts. The parent owns `revision`, so it is the
   *  parent that can actually refetch this panel. */
  onUpgradeStarted?: () => void;
}) {
  const { data, loading, error } = useClusterRead<Summary>(`${clusterApi(cluster)}/summary`, revision);

  // Support state and the region's newest version. The cluster workspace does not go
  // through the /clusters list that carries `support` on each row, so it reads both
  // itself. Both are best-effort: a failed lookup leaves the chip reading "—" and no
  // upgrade button, and never blocks the summary.
  const [support, setSupport] = useState<ClusterSupport | null>(null);
  const [regionLatest, setRegionLatest] = useState('');
  const [upgradeOpen, setUpgradeOpen] = useState(false);

  useEffect(() => {
    let cancelled = false;
    const abort = new AbortController();
    const accountQuery = new URLSearchParams();
    if (cluster.region) accountQuery.set('region', cluster.region);
    if (cluster.accountId) accountQuery.set('account_id', cluster.accountId);

    (async () => {
      try {
        const res = await request<ClusterSupport | null>(
          `/clusters/${encodeURIComponent(cluster.name)}/support?${accountQuery}`,
          { signal: abort.signal },
        );
        if (!cancelled) setSupport(res || null);
      } catch {
        if (!cancelled) setSupport(null);
      }
      try {
        const versions = await request<{ latest?: string }>(
          `/api/aws/eks-versions?${new URLSearchParams({ region: cluster.region })}`,
          { signal: abort.signal },
        );
        if (!cancelled) setRegionLatest(versions?.latest || '');
      } catch {
        if (!cancelled) setRegionLatest('');
      }
    })();

    return () => {
      cancelled = true;
      abort.abort();
    };
  }, [cluster.accountId, cluster.region, cluster.name, revision]);

  if (loading) return <LinearProgress aria-label="Collecting Kubernetes health" />;
  if (error || !data) return <Alert severity="warning">{error || 'Cluster summary unavailable'}</Alert>;

  // The control plane version, not the kubelet's. `data.version` above is the
  // collector's gitVersion, which lags the control plane during and after an
  // upgrade; `support.version` is what AWS reports for the cluster itself, and is
  // what an upgrade actually moves.
  const controlPlaneVersion = support?.version || '';
  // "Does this cluster have anything to upgrade?", not "is the control plane
  // behind?". A current control plane still leaves node groups and add-ons behind,
  // and this panel was the only way in to them. The Fleet table below keeps the
  // control-plane-only gate on purpose: it renders one row per cluster and cannot
  // afford a plan read per row, so it stays a glance at the control plane.
  const upgradeCopy = upgradeButtonCopy(regionLatest, controlPlaneVersion);

  const browse = workspacePath(cluster, 'browse');
  const totalNodes = data.nodes?.total ?? 0;
  const unschedulableNodes = data.nodes?.unschedulable ?? 0;
  const schedulableNodes = Math.max(0, totalNodes - unschedulableNodes);
  const nodeErrors = data.node_errors || [];
  const schedulingData = totalNodes
    ? [
        { name: 'Schedulable', value: schedulableNodes, color: '#22c55e' },
        { name: 'Unschedulable', value: unschedulableNodes, color: '#f59e0b' },
      ].filter((d) => d.value > 0)
    : [];

  return (
    <Stack spacing={2.5}>
      {/* KPI Header Cards */}
      <Grid container spacing={2}>
        <Grid item xs={12} sm={6} md={3}>
          <Paper
            variant="outlined"
            sx={{ p: 2, borderRadius: 2, bgcolor: '#09090b', color: '#ffffff', borderColor: 'rgba(37,99,235,0.4)' }}
          >
            <Typography variant="caption" sx={{ color: '#93c5fd', fontWeight: 700 }}>
              CLUSTER HEALTH &amp; VERSION
            </Typography>
            <Stack direction="row" spacing={1} alignItems="center" sx={{ mt: 0.75 }}>
              <HealthChip health={data.health} />
              <Typography variant="h6" sx={{ fontWeight: 800 }}>
                {data.version || 'Unknown'}
              </Typography>
              <SupportChip support={support} />
            </Stack>
            <Typography variant="caption" sx={{ color: '#cbd5e1', display: 'block', mt: 0.75 }}>
              Observed {new Date(data.observed_at).toLocaleString()}
              {data.namespace ? ` · NS ${data.namespace}` : ''}
            </Typography>
            {upgradeCopy && (
              <Tooltip title={upgradeCopy.title}>
                <span>
                  <Button
                    size="small"
                    variant="contained"
                    color="warning"
                    onClick={() => setUpgradeOpen(true)}
                    sx={{ mt: 1.25, fontWeight: 700, textTransform: 'none' }}
                  >
                    {upgradeCopy.label}
                  </Button>
                </span>
              </Tooltip>
            )}
          </Paper>
        </Grid>

        <Grid item xs={12} sm={6} md={3}>
          <Paper variant="outlined" sx={{ p: 2, borderRadius: 2 }}>
            <Typography variant="caption" sx={{ color: '#64748b', fontWeight: 700 }}>
              TOTAL CPU CAPACITY
            </Typography>
            <Typography variant="h5" sx={{ fontWeight: 800, mt: 0.5, color: '#09090b' }}>
              {data.cpu.capacity == null ? '—' : `${data.cpu.capacity.toFixed(2)} Cores`}
            </Typography>
            <Typography variant="caption" sx={{ color: '#475569' }}>
              Requests: {pctNum(data.cpu.requests, data.cpu.allocatable) ?? '—'}% · Limits:{' '}
              {pctNum(data.cpu.limits, data.cpu.allocatable) ?? '—'}% of allocatable
            </Typography>
          </Paper>
        </Grid>

        <Grid item xs={12} sm={6} md={3}>
          <Paper variant="outlined" sx={{ p: 2, borderRadius: 2 }}>
            <Typography variant="caption" sx={{ color: '#64748b', fontWeight: 700 }}>
              TOTAL MEMORY CAPACITY
            </Typography>
            <Typography variant="h5" sx={{ fontWeight: 800, mt: 0.5, color: '#09090b' }}>
              {data.memory.capacity == null ? '—' : `${data.memory.capacity.toFixed(2)} Gi`}
            </Typography>
            <Typography variant="caption" sx={{ color: '#475569' }}>
              Requests: {pctNum(data.memory.requests, data.memory.allocatable) ?? '—'}% · Limits:{' '}
              {pctNum(data.memory.limits, data.memory.allocatable) ?? '—'}% of allocatable
            </Typography>
          </Paper>
        </Grid>

        <Grid item xs={12} sm={6} md={3}>
          <Paper variant="outlined" sx={{ p: 2, borderRadius: 2 }}>
            <Typography variant="caption" sx={{ color: '#64748b', fontWeight: 700 }}>
              NODE ERRORS &amp; SCHEDULING
            </Typography>
            <Stack direction="row" spacing={1} alignItems="center" sx={{ mt: 0.5 }}>
              {nodeErrors.length === 0 ? (
                <>
                  <HealthyIcon sx={{ color: '#16a34a', fontSize: 22 }} />
                  <Typography variant="h6" sx={{ fontWeight: 800, color: '#09090b' }}>
                    No node errors
                  </Typography>
                </>
              ) : (
                <>
                  <ErrorIcon sx={{ color: '#dc2626', fontSize: 22 }} />
                  <Typography variant="h6" sx={{ fontWeight: 800, color: '#dc2626' }}>
                    {nodeErrors.length} node{nodeErrors.length > 1 ? 's' : ''} with alerts
                  </Typography>
                </>
              )}
            </Stack>
            <Typography variant="caption" sx={{ color: '#475569' }}>
              {totalNodes
                ? `${schedulableNodes} schedulable · ${unschedulableNodes} unschedulable`
                : 'Node metrics unavailable'}
            </Typography>
          </Paper>
        </Grid>
      </Grid>

      {/* Quick Navigation Strip */}
      <Stack direction="row" flexWrap="wrap" alignItems="center" gap={1}>
        <Button variant="outlined" size="small" onClick={() => navigate(withQuery(browse, { kind: 'nodes' }))}>
          {data.nodes
            ? `Nodes: ${data.nodes.ready}/${data.nodes.total} ready · ${data.nodes.unschedulable} unschedulable`
            : 'Nodes: unavailable'}
        </Button>
        {data.pods && (
          <Button
            variant="outlined"
            size="small"
            onClick={() => navigate(withQuery(browse, { kind: 'pods', ns: data.namespace || undefined }))}
          >
            Pods: {data.pods.total} · {data.pods.pending} pending · {data.pods.failed} failed
          </Button>
        )}
        <Button
          variant="outlined"
          size="small"
          color="warning"
          startIcon={<WarningIcon />}
          onClick={() => navigate(withQuery(browse, { kind: 'events', q: 'Warning' }))}
        >
          Investigate warnings
        </Button>
        <Button
          variant="contained"
          size="small"
          startIcon={<TerminalIcon />}
          onClick={() => navigate(`${workspacePath(cluster, 'terminal')}?autostart=1`)}
        >
          Open cluster terminal
        </Button>
      </Stack>

      {!!data.unavailable.length && (
        <Alert severity="warning">
          Partial data: {data.unavailable.map((k) => `${k} (${data.availability[k]})`).join(', ')}
        </Alert>
      )}

      {/* Resource Allocation Table (preserves test selectors & formatting) */}
      <TableContainer component={Paper} variant="outlined" sx={{ borderRadius: 2 }}>
        <Table size="small" aria-label="Kubernetes resource allocation">
          <TableHead>
            <TableRow sx={{ bgcolor: '#f8fafc' }}>
              {['Resource', 'Capacity', 'Allocatable', 'Requested', 'Limits', 'Measured usage'].map((label) => (
                <TableCell key={label} sx={{ fontWeight: 700 }}>
                  {label}
                </TableCell>
              ))}
            </TableRow>
          </TableHead>
          <TableBody>
            {(['cpu', 'memory'] as const).map((k) => (
              <TableRow key={k}>
                <TableCell component="th" scope="row" sx={{ fontWeight: 700 }}>
                  {k === 'cpu' ? 'CPU' : 'Memory'}
                </TableCell>
                {(['capacity', 'allocatable', 'requests', 'limits', 'usage'] as const).map((col) => (
                  <TableCell key={col}>
                    {quantity(data[k][col], k === 'memory')}
                    {col === 'requests' || col === 'limits' ? proportion(data[k][col], data[k].allocatable) : ''}
                  </TableCell>
                ))}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </TableContainer>

      {/* Node Scheduling Donut + Instance Types Breakdown */}
      {(schedulingData.length > 0 || (data.instance_types && data.instance_types.length > 0)) && (
        <Grid container spacing={2}>
          {schedulingData.length > 0 && (
            <Grid item xs={12} md={5}>
              <Paper variant="outlined" sx={{ p: 2, borderRadius: 2, height: '100%' }}>
                <Typography variant="subtitle2" sx={{ fontWeight: 700, mb: 1 }}>
                  Node Scheduling Status
                </Typography>
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 2 }}>
                  <Box sx={{ width: 130, height: 130, display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                    <PieChart width={130} height={130}>
                      <Pie
                        data={schedulingData}
                        dataKey="value"
                        nameKey="name"
                        innerRadius={36}
                        outerRadius={54}
                        paddingAngle={2}
                      >
                        {schedulingData.map((entry) => (
                          <Cell key={entry.name} fill={entry.color} />
                        ))}
                      </Pie>
                      <RechartsTooltip />
                    </PieChart>
                  </Box>
                  <Stack spacing={0.75}>
                    <Typography variant="body2" sx={{ fontWeight: 700, color: '#16a34a' }}>
                      ● Schedulable: {schedulableNodes}
                    </Typography>
                    <Typography variant="body2" sx={{ fontWeight: 700, color: '#d97706' }}>
                      ● Unschedulable: {unschedulableNodes}
                    </Typography>
                    <Typography variant="caption" color="text.secondary">
                      Metrics reporting: {data.metrics_coverage.reporting ?? 'unknown'} /{' '}
                      {data.metrics_coverage.expected ?? 'unknown'} nodes
                    </Typography>
                  </Stack>
                </Box>
              </Paper>
            </Grid>
          )}
          {data.instance_types && data.instance_types.length > 0 && (
            <Grid item xs={12} md={7}>
              <Paper variant="outlined" sx={{ p: 2, borderRadius: 2, height: '100%' }}>
                <Typography variant="subtitle2" sx={{ fontWeight: 700, mb: 1.5 }}>
                  Worker Node Instance Breakdown ({totalNodes} nodes)
                </Typography>
                <Stack spacing={1.25}>
                  {data.instance_types.map((it) => (
                    <BarRow
                      key={it.type}
                      label={it.type}
                      value={it.count}
                      max={totalNodes}
                      rightLabel={`${it.count} node${it.count === 1 ? '' : 's'}`}
                    />
                  ))}
                </Stack>
              </Paper>
            </Grid>
          )}
        </Grid>
      )}

      {nodeErrors.length > 0 && (
        <Alert severity="error">
          Nodes reporting pressure/readiness alerts:{' '}
          {nodeErrors.map((e) => `${e.name} (${(e.conditions || []).join(', ')})`).join(' · ')}
        </Alert>
      )}

      <Typography variant="caption" color="text.secondary">
        Percentages compare requests and limits with allocatable resources, not current usage. Metrics coverage:{' '}
        {data.metrics_coverage.reporting ?? 'unknown'} of {data.metrics_coverage.expected ?? 'unknown'} nodes.
      </Typography>

      {upgradeOpen && (
        <ClusterUpgradeDialog
          clusterName={cluster.name}
          region={cluster.region || ''}
          accountId={cluster.accountId || ''}
          open={upgradeOpen}
          onClose={() => setUpgradeOpen(false)}
          onStarted={() => {
            setUpgradeOpen(false);
            // The control plane version is about to change underneath this page, so
            // the cached summary and support read are both stale the moment it starts.
            // `revision` is owned by the parent, which is what can actually refetch.
            invalidateSwrCache(currentSwrUser(), `k8s::${clusterApi(cluster)}/summary`);
            onUpgradeStarted?.();
          }}
        />
      )}
    </Stack>
  );
}

type FleetEntry = { cluster: ExtendedClusterTarget; summary?: Summary; error?: string };

interface FleetSummaryItem extends ExtendedClusterTarget {
  accessMode?: string;
  namespace?: string | null;
  summary?: Summary | null;
  summaryError?: string | null;
  cached?: boolean;
}

interface FleetSummaryResponse {
  clusters: FleetSummaryItem[];
  observed_at?: string;
}

function mapFleetSummaryResponse(
  fleet: FleetSummaryResponse,
  swrUser?: string
): { clusters: ExtendedClusterTarget[]; entries: Record<string, FleetEntry> } {
  const clusters: ExtendedClusterTarget[] = [];
  const entries: Record<string, FleetEntry> = {};
  for (const item of fleet.clusters || []) {
    const cluster: ExtendedClusterTarget = {
      accountId: item.accountId,
      region: item.region,
      name: item.name,
      status: item.status,
      version: item.version,
      endpoint: item.endpoint,
      controlPlaneVersion: item.controlPlaneVersion,
    };
    clusters.push(cluster);
    const key = scopePath(cluster);
    if (item.summaryError) {
      entries[key] = { cluster, error: item.summaryError };
    } else if (item.summary) {
      entries[key] = { cluster, summary: item.summary };
      if (swrUser) {
        writeSwrCache(swrUser, `k8s::${clusterApi(cluster)}/summary`, item.summary);
      }
    } else {
      entries[key] = { cluster, error: 'Cluster summary unavailable' };
    }
  }
  return { clusters, entries };
}

export function KubernetesFleet() {
  const navigate = useNavigate();
  const [revision, setRevision] = useState(0);
  const [query, setQuery] = useState('');
  const [statusFilter, setStatusFilter] = useState<'all' | 'healthy' | 'warning' | 'error'>('all');
  const [countMode, setCountMode] = useState<'region' | 'version'>('region');
  const [nodeMode, setNodeMode] = useState<'cluster' | 'instance'>('cluster');
  const [regionLatest, setRegionLatest] = useState<Record<string, RegionLatest>>({});
  const [upgradeTarget, setUpgradeTarget] = useState<ClusterTarget | null>(null);

  const [fleetState, setFleetState] = useState<{
    clusters?: ExtendedClusterTarget[];
    entries: Record<string, FleetEntry>;
    loading: boolean;
    error: string;
  }>(() => {
    const swrUser = currentSwrUser();
    const cached = readSwrCache<FleetSummaryResponse>(swrUser, 'k8s::/api/kubernetes/fleet-summary', 30 * 60 * 1000);
    if (cached) {
      const mapped = mapFleetSummaryResponse(cached);
      return { clusters: mapped.clusters, entries: mapped.entries, loading: false, error: '' };
    }
    return { clusters: undefined, entries: {}, loading: true, error: '' };
  });

  useEffect(() => {
    const abort = new AbortController();
    const swrUser = currentSwrUser();
    const fleetCacheKey = 'k8s::/api/kubernetes/fleet-summary';

    if (revision > 0) {
      invalidateSwrCache(swrUser, fleetCacheKey);
      invalidateSwrCache(swrUser, 'k8s::/api/kubernetes/clusters');
      setFleetState((prev) => ({ ...prev, loading: true, error: '' }));
    } else {
      const cached = readSwrCache<FleetSummaryResponse>(swrUser, fleetCacheKey, 30 * 60 * 1000);
      if (cached) {
        const mapped = mapFleetSummaryResponse(cached);
        setFleetState({ clusters: mapped.clusters, entries: mapped.entries, loading: false, error: '' });
      }
    }

    const loadLegacyFallback = async () => {
      try {
        const clustersUrl =
          revision > 0 ? withBackendRefreshParam('/api/kubernetes/clusters') : '/api/kubernetes/clusters';
        const data = await request<{ clusters: ExtendedClusterTarget[] }>(clustersUrl, { signal: abort.signal });
        if (abort.signal.aborted) return;
        const list = data?.clusters || [];
        writeSwrCache(swrUser, 'k8s::/api/kubernetes/clusters', data);

        const cachedEntries: Record<string, FleetEntry> = {};
        if (revision > 0) {
          list.forEach((c) => invalidateSwrCache(swrUser, `k8s::${clusterApi(c)}/summary`));
        } else {
          list.forEach((c) => {
            const cachedSummary = readSwrCache<Summary>(swrUser, `k8s::${clusterApi(c)}/summary`, 30 * 60 * 1000);
            if (cachedSummary) {
              cachedEntries[scopePath(c)] = { cluster: c, summary: cachedSummary };
            }
          });
        }
        setFleetState({ clusters: list, entries: cachedEntries, loading: false, error: '' });

        if (!list.length) return;
        let index = 0;
        const worker = async () => {
          while (!abort.signal.aborted && index < list.length) {
            const cluster = list[index++];
            const summaryPath = `${clusterApi(cluster)}/summary`;
            const fetchUrl = revision > 0 ? withBackendRefreshParam(summaryPath) : summaryPath;
            let entry: FleetEntry;
            try {
              const summary = await request<Summary>(fetchUrl, { signal: abort.signal });
              writeSwrCache(swrUser, `k8s::${summaryPath}`, summary);
              entry = { cluster, summary };
            } catch (e) {
              if (abort.signal.aborted) return;
              const fallbackCached = cachedEntries[scopePath(cluster)];
              entry = fallbackCached ? fallbackCached : { cluster, error: errorMessage(e) };
            }
            if (!abort.signal.aborted) {
              setFleetState((prev) => ({
                ...prev,
                entries: {
                  ...prev.entries,
                  [scopePath(cluster)]: entry,
                },
              }));
            }
          }
        };
        for (let i = 0; i < Math.min(3, list.length); ++i) void worker();
      } catch (e) {
        if (abort.signal.aborted) return;
        setFleetState((prev) => ({ ...prev, loading: false, error: errorMessage(e) }));
      }
    };

    const fleetUrl =
      revision > 0 ? withBackendRefreshParam('/api/kubernetes/fleet-summary') : '/api/kubernetes/fleet-summary';

    request<FleetSummaryResponse>(fleetUrl, { signal: abort.signal }).then(
      (fleet) => {
        if (abort.signal.aborted) return;
        writeSwrCache(swrUser, fleetCacheKey, fleet);
        const mapped = mapFleetSummaryResponse(fleet, swrUser);
        setFleetState({ clusters: mapped.clusters, entries: mapped.entries, loading: false, error: '' });
      },
      (err) => {
        if (abort.signal.aborted) return;
        const isNotFoundOrNotAllowed =
          (err instanceof ApiError && (err.status === 404 || err.status === 405)) ||
          /^(404|405)\b/.test(errorMessage(err));
        if (isNotFoundOrNotAllowed) {
          void loadLegacyFallback();
          return;
        }
        setFleetState((prev) => ({ ...prev, loading: false, error: errorMessage(err) }));
      }
    );

    return () => abort.abort();
  }, [revision]);

  const { clusters, entries, loading, error } = fleetState;
  const summaries = Object.values(entries).flatMap((entry) => (entry.summary ? [entry.summary] : []));

  const visible = useMemo(() => {
    return (clusters || []).filter((c) => {
      const entry = entries[scopePath(c)];
      const h = (entry?.summary?.health || '').toLowerCase();
      if (statusFilter === 'healthy' && h !== 'healthy') return false;
      if (statusFilter === 'warning' && h !== 'warning') return false;
      if (statusFilter === 'error' && !entry?.error && h !== 'unknown') return false;
      const hay = `${c.name} ${c.accountId} ${c.region} ${entry?.summary?.health || ''} ${entry?.summary?.version || ''}`;
      return hay.toLowerCase().includes(query.toLowerCase());
    });
  }, [clusters, entries, query, statusFilter]);

  // One lookup per distinct region among the visible rows. The button's label needs
  // only the target version, and the backend caches the catalog per region for five
  // minutes, so a fleet of fifty clusters in three regions costs three calls.
  useEffect(() => {
    const regions = Array.from(
      new Set(visible.map((c) => c.region).filter((r): r is string => Boolean(r))),
    );
    if (!regions.length) return;

    const abort = new AbortController();
    let cancelled = false;

    (async () => {
      const next: Record<string, RegionLatest> = {};
      await Promise.all(
        regions.map(async (region) => {
          try {
            const data = await request<{ latest?: string }>(
              `/api/aws/eks-versions?${new URLSearchParams({ region })}`,
              { signal: abort.signal },
            );
            next[region] = { latest: data?.latest || '', error: '' };
          } catch (err) {
            // A failed lookup means no button, not a broken row. The cluster list
            // itself must still render.
            next[region] = { latest: '', error: errorMessage(err) || 'Versions unavailable' };
          }
        }),
      );
      if (!cancelled) setRegionLatest(next);
    })();

    return () => {
      cancelled = true;
      abort.abort();
    };
  }, [visible]);

  const totalNodes = summaries.reduce((acc, s) => acc + (s.nodes?.total || 0), 0);
  const readyNodes = summaries.reduce((acc, s) => acc + (s.nodes?.ready || 0), 0);
  const unschedulableNodes = summaries.reduce((acc, s) => acc + (s.nodes?.unschedulable || 0), 0);
  const totalNodeErrors = summaries.reduce((acc, s) => acc + (s.node_errors?.length || 0), 0);
  const healthyClusters = summaries.filter((s) => s.health === 'healthy').length;

  const schedulableFleet = Math.max(0, totalNodes - unschedulableNodes);
  const schedulingChartData = totalNodes
    ? [
        { name: 'Schedulable', value: schedulableFleet, color: '#22c55e' },
        { name: 'Unschedulable', value: unschedulableNodes, color: '#f59e0b' },
      ].filter((d) => d.value > 0)
    : [];

  const clusterCountsBreakdown = useMemo(() => {
    const map = new Map<string, number>();
    (clusters || []).forEach((c) => {
      const s = entries[scopePath(c)]?.summary;
      const key = countMode === 'region' ? c.region : s?.version || c.version || 'Collecting';
      map.set(key, (map.get(key) || 0) + 1);
    });
    return Array.from(map.entries()).sort((a, b) => b[1] - a[1]);
  }, [clusters, entries, countMode]);

  const nodeCountsBreakdown = useMemo(() => {
    if (nodeMode === 'cluster') {
      return (clusters || [])
        .map((c) => [c.name, entries[scopePath(c)]?.summary?.nodes?.total || 0] as const)
        .sort((a, b) => b[1] - a[1]);
    }
    const map = new Map<string, number>();
    summaries.forEach((s) => {
      (s.instance_types || []).forEach((it) => {
        map.set(it.type, (map.get(it.type) || 0) + it.count);
      });
    });
    return Array.from(map.entries()).sort((a, b) => b[1] - a[1]);
  }, [clusters, entries, summaries, nodeMode]);

  return (
    <Stack spacing={2.5}>
      <Box sx={{ display: 'flex', justifyContent: 'space-between', flexWrap: 'wrap', gap: 1.5, alignItems: 'center' }}>
        <Box>
          <Button size="small" onClick={() => navigate('/clusters')} sx={{ px: 0 }}>
            ← Back to EKS inventory
          </Button>
          <Typography component="h1" variant="h4" sx={{ fontWeight: 800, color: '#09090b' }}>
            Kubernetes fleet &amp; resource browser
          </Typography>
          <Typography color="text.secondary" variant="body2">
            Live capacity, node health, resource utilization, and direct browser/terminal access across your EKS clusters.
          </Typography>
        </Box>
        <Button variant="outlined" startIcon={<RefreshIcon />} onClick={() => setRevision((r) => r + 1)}>
          Refresh fleet
        </Button>
      </Box>

      {loading && <LinearProgress aria-label="Loading clusters" />}
      {error && <Alert severity="error">{error}</Alert>}
      {clusters?.length === 0 && (
        <Alert severity="info">
          No EKS clusters found for this account yet. Connect your AWS IAM credentials in Integrations or launch an EKS cluster.
        </Alert>
      )}

      {!!clusters?.length && (
        <>
          {/* Fleet Overview Top KPI Cards (matching overview_med.mp4) */}
          <Grid container spacing={2}>
            {(['cpu', 'memory'] as const).map((k) => {
              const values = summaries.map((s) => s[k].capacity).filter((value): value is number => value !== null);
              return (
                <Grid item xs={12} sm={6} md={3} key={k}>
                  <Paper variant="outlined" sx={{ p: 2, borderRadius: 2, height: '100%' }}>
                    <Typography variant="overline" color="text.secondary" sx={{ fontWeight: 700 }}>
                      Total {k === 'cpu' ? 'CPU' : 'Memory'} capacity
                    </Typography>
                    <Typography variant="h5" sx={{ fontWeight: 800, color: '#09090b' }}>
                      {quantity(values.length ? values.reduce((a, b) => a + b, 0) : null, k === 'memory')}
                    </Typography>
                    <Typography variant="caption" color="text.secondary">
                      {values.length} of {clusters.length} clusters reporting
                    </Typography>
                  </Paper>
                </Grid>
              );
            })}

            <Grid item xs={12} sm={6} md={3}>
              <Paper variant="outlined" sx={{ p: 2, borderRadius: 2, height: '100%' }}>
                <Typography variant="overline" color="text.secondary" sx={{ fontWeight: 700 }}>
                  Node Errors &amp; Fleet Health
                </Typography>
                <Typography variant="h5" sx={{ fontWeight: 800, color: totalNodeErrors ? '#dc2626' : '#16a34a' }}>
                  {totalNodeErrors === 0 ? 'No node errors' : `${totalNodeErrors} node alerts`}
                </Typography>
                <Typography variant="caption" color="text.secondary">
                  {healthyClusters}/{clusters.length} Healthy · {readyNodes}/{totalNodes} Nodes Ready
                </Typography>
              </Paper>
            </Grid>

            <Grid item xs={12} sm={6} md={3}>
              <Paper variant="outlined" sx={{ p: 2, borderRadius: 2, height: '100%' }}>
                <Typography variant="overline" color="text.secondary" sx={{ fontWeight: 700 }}>
                  Node Scheduling
                </Typography>
                <Stack direction="row" alignItems="center" spacing={1.5} sx={{ mt: 0.5 }}>
                  {schedulingChartData.length > 0 ? (
                    <Box sx={{ width: 64, height: 64, display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                      <PieChart width={64} height={64}>
                        <Pie data={schedulingChartData} dataKey="value" innerRadius={18} outerRadius={28}>
                          {schedulingChartData.map((d) => (
                            <Cell key={d.name} fill={d.color} />
                          ))}
                        </Pie>
                      </PieChart>
                    </Box>
                  ) : (
                    <NodeIcon sx={{ color: '#94a3b8' }} />
                  )}
                  <Box>
                    <Typography variant="body2" sx={{ fontWeight: 700, color: '#09090b' }}>
                      {schedulableFleet} Schedulable
                    </Typography>
                    <Typography variant="caption" color="text.secondary">
                      {unschedulableNodes} Unschedulable
                    </Typography>
                  </Box>
                </Stack>
              </Paper>
            </Grid>
          </Grid>

          {/* Breakdown Charts: Cluster Counts + Cluster Capacity & Resource Allocation + Node Counts */}
          {summaries.length > 0 && (
            <Grid container spacing={2}>
              <Grid item xs={12} md={4}>
                <Paper variant="outlined" sx={{ p: 2, borderRadius: 2, height: '100%' }}>
                  <Stack direction="row" justifyContent="space-between" alignItems="center" sx={{ mb: 1.5 }}>
                    <Typography variant="subtitle2" sx={{ fontWeight: 700 }}>
                      Cluster Counts
                    </Typography>
                    <ToggleButtonGroup
                      size="small"
                      exclusive
                      value={countMode}
                      onChange={(_, v) => v && setCountMode(v)}
                    >
                      <ToggleButton value="region">Region</ToggleButton>
                      <ToggleButton value="version">Version</ToggleButton>
                    </ToggleButtonGroup>
                  </Stack>
                  <Stack spacing={1.25}>
                    {clusterCountsBreakdown.map(([label, count]) => (
                      <BarRow
                        key={label}
                        label={label}
                        value={count}
                        max={clusters.length}
                        rightLabel={`${count} cluster${count === 1 ? '' : 's'}`}
                      />
                    ))}
                  </Stack>
                </Paper>
              </Grid>

              <Grid item xs={12} md={4}>
                <Paper variant="outlined" sx={{ p: 2, borderRadius: 2, height: '100%' }}>
                  <Typography variant="subtitle2" sx={{ fontWeight: 700, mb: 1.5 }}>
                    Cluster Capacity &amp; Allocation
                  </Typography>
                  <Stack spacing={1.5}>
                    {(clusters || []).map((c) => {
                      const s = entries[scopePath(c)]?.summary;
                      const cpuReq = pctNum(s?.cpu.requests ?? null, s?.cpu.allocatable ?? null);
                      const memReq = pctNum(s?.memory.requests ?? null, s?.memory.allocatable ?? null);
                      return (
                        <Box key={scopePath(c)} sx={{ borderBottom: '1px solid #f1f5f9', pb: 1 }}>
                          <Typography variant="body2" sx={{ fontWeight: 700, mb: 0.5 }}>
                            {c.name}
                          </Typography>
                          <Typography variant="caption" color="text.secondary" sx={{ display: 'block' }}>
                            CPU Cap: {quantity(s?.cpu.capacity, false)} · Req: {cpuReq ?? '—'}% · Mem Cap:{' '}
                            {quantity(s?.memory.capacity, true)} · Req: {memReq ?? '—'}%
                          </Typography>
                        </Box>
                      );
                    })}
                  </Stack>
                </Paper>
              </Grid>

              <Grid item xs={12} md={4}>
                <Paper variant="outlined" sx={{ p: 2, borderRadius: 2, height: '100%' }}>
                  <Stack direction="row" justifyContent="space-between" alignItems="center" sx={{ mb: 1.5 }}>
                    <Typography variant="subtitle2" sx={{ fontWeight: 700 }}>
                      Node Counts
                    </Typography>
                    <ToggleButtonGroup
                      size="small"
                      exclusive
                      value={nodeMode}
                      onChange={(_, v) => v && setNodeMode(v)}
                    >
                      <ToggleButton value="cluster">By Cluster</ToggleButton>
                      <ToggleButton value="instance">Instance Type</ToggleButton>
                    </ToggleButtonGroup>
                  </Stack>
                  <Stack spacing={1.25}>
                    {nodeCountsBreakdown.map(([label, count], idx) => (
                      <BarRow
                        key={`${idx}-${label}`}
                        label={label}
                        value={count}
                        max={Math.max(1, totalNodes)}
                        color="#0ea5e9"
                        rightLabel={`${count} node${count === 1 ? '' : 's'}`}
                      />
                    ))}
                  </Stack>
                </Paper>
              </Grid>
            </Grid>
          )}

          {/* Filter Bar */}
          <Stack direction="row" gap={1.5} flexWrap="wrap" alignItems="center">
            <TextField
              size="small"
              label="Filter by cluster, health, region or account"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              sx={{ minWidth: 280 }}
            />
            <TextField
              select
              size="small"
              label="Health filter"
              value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value as typeof statusFilter)}
              sx={{ minWidth: 160 }}
            >
              <MenuItem value="all">All Clusters</MenuItem>
              <MenuItem value="healthy">Healthy</MenuItem>
              <MenuItem value="warning">Warning</MenuItem>
              <MenuItem value="error">Unavailable / Error</MenuItem>
            </TextField>
          </Stack>

          {/* Fleet Cluster Inventory Table */}
          <TableContainer component={Paper} variant="outlined" sx={{ borderRadius: 2 }}>
            <Table size="small" aria-label="Kubernetes fleet health">
              <TableHead>
                <TableRow sx={{ bgcolor: '#f8fafc' }}>
                  {[
                    'Cluster',
                    'Account / Region',
                    'Health',
                    'Ready / Total',
                    'Node Errors',
                    'K8s Version',
                    'CPU Capacity',
                    'Memory Capacity',
                    'Observed',
                    'Actions',
                  ].map((s) => (
                    <TableCell key={s} sx={{ fontWeight: 700, whiteSpace: 'nowrap' }}>
                      {s}
                    </TableCell>
                  ))}
                </TableRow>
              </TableHead>
              <TableBody>
                {visible.map((cluster) => {
                  const entry = entries[scopePath(cluster)];
                  const s = entry?.summary;
                  const errCount = s?.node_errors?.length ?? 0;
                  return (
                    <TableRow key={scopePath(cluster)} hover>
                      <TableCell sx={{ fontWeight: 700, whiteSpace: 'nowrap' }}>
                        <Stack direction="row" spacing={0.5} alignItems="center">
                          <Button
                            size="small"
                            onClick={() => navigate(workspacePath(cluster, 'browse'))}
                            sx={{ p: 0, minWidth: 0, fontWeight: 700, textTransform: 'none' }}
                          >
                            {cluster.name}
                          </Button>
                          <Tooltip title={`Open terminal for ${cluster.name}`}>
                            <IconButton
                              size="small"
                              aria-label={`Open terminal for ${cluster.name}`}
                              onClick={() => navigate(`${workspacePath(cluster, 'terminal')}?autostart=1`)}
                              sx={{ color: '#2563eb' }}
                            >
                              <TerminalIcon fontSize="small" />
                            </IconButton>
                          </Tooltip>
                        </Stack>
                      </TableCell>
                      <TableCell sx={{ fontFamily: 'monospace', fontSize: '0.82rem' }}>
                        {cluster.accountId} · {cluster.region}
                      </TableCell>
                      <TableCell>{entry?.error || (s ? <HealthChip health={s.health} /> : 'Collecting…')}</TableCell>
                      <TableCell>{s?.nodes ? `${s.nodes.ready} / ${s.nodes.total}` : '—'}</TableCell>
                      <TableCell>{s ? (errCount > 0 ? <Chip size="small" color="error" label={errCount} /> : '0') : '—'}</TableCell>
                      <TableCell>{s?.version || cluster.version || '—'}</TableCell>
                      <TableCell>{s ? quantity(s.cpu.capacity, false) : '—'}</TableCell>
                      <TableCell>{s ? quantity(s.memory.capacity, true) : '—'}</TableCell>
                      <TableCell>{s ? new Date(s.observed_at).toLocaleTimeString() : '—'}</TableCell>
                      <TableCell sx={{ whiteSpace: 'nowrap' }}>
                        <Stack direction="row" spacing={0.5}>
                          {/* Only the upgrade action lives here. "Inspect cluster" and
                              "Browse" were both navigation to the same two workspace
                              pages the cluster name already opens — the name goes to
                              browse, and the workspace's own tabs reach overview from
                              there — so the Actions column repeated them twice per row
                              and pushed the one action that changes something out to
                              the right edge. */}
                          {(() => {
                            // The control plane version, not the collector's.
                            //
                            // `version` on a fleet-summary row is the summary's, which
                            // is the kubelet's gitVersion, and the two disagree for a
                            // while after every upgrade. Comparing the kubelet against
                            // the catalog rendered "Upgrade to 1.37" for a cluster whose
                            // control plane was already 1.37 — a dead button, since the
                            // backend refuses a target no newer than the cluster's
                            // current version. Same defect the workspace panel and the
                            // cluster page each lost once for reading the collector
                            // instead of AWS.
                            //
                            // The fallback is deliberate, not lazy. The legacy
                            // `/api/kubernetes/clusters` path fills `version` from
                            // describe_cluster, so there `version` already is the control
                            // plane version and `controlPlaneVersion` is absent. The
                            // access-enrolled fleet path has neither — no describe_cluster
                            // runs there — so it degrades to the kubelet version rather
                            // than losing the button.
                            const current = cluster.controlPlaneVersion || cluster.version || '';
                            const latest = regionLatest[cluster.region || '']?.latest || '';
                            const copy = upgradeButtonCopy(latest, current);
                            // No label without a target. The button says what it will do,
                            // so a bare "Upgrade" is never rendered.
                            if (!copy) return null;
                            return (
                              <Tooltip title={copy.title}>
                                <span>
                                  <Button
                                    size="small"
                                    variant="contained"
                                    color="warning"
                                    onClick={() => setUpgradeTarget(cluster)}
                                  >
                                    {copy.label}
                                  </Button>
                                </span>
                              </Tooltip>
                            );
                          })()}
                        </Stack>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </TableContainer>

          {!visible.length && <Typography>No clusters match this filter.</Typography>}
        </>
      )}

      {upgradeTarget && (
        <ClusterUpgradeDialog
          clusterName={upgradeTarget.name}
          region={upgradeTarget.region || ''}
          accountId={upgradeTarget.accountId || ''}
          open={Boolean(upgradeTarget)}
          onClose={() => setUpgradeTarget(null)}
          onStarted={() => {
            // The control plane version is about to change under the list, so the
            // cached fleet summary and cluster list are both now wrong.
            const swrUser = currentSwrUser();
            invalidateSwrCache(swrUser, 'k8s::/api/kubernetes/fleet-summary');
            invalidateSwrCache(swrUser, 'k8s::/api/kubernetes/clusters');
            setRevision((r) => r + 1);
          }}
        />
      )}
    </Stack>
  );
}
