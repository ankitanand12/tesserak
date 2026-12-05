import React, { lazy, Suspense, useEffect, useMemo, useState } from 'react';
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Chip,
  FormControlLabel,
  Grid,
  IconButton,
  LinearProgress,
  Menu,
  MenuItem,
  Paper,
  Stack,
  Switch,
  Tab,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Tabs,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
} from '@mui/material';
import {
  Close as CloseIcon,
  ContentCopy as CopyIcon,
  DeleteOutline as DeleteIcon,
  Download as DownloadIcon,
  MoreVert as MoreVertIcon,
  PauseCircleOutline as PauseIcon,
  PlayArrow as PlayIcon,
  Terminal as TerminalIcon,
  WarningAmber as WarningIcon,
} from '@mui/icons-material';
import { useNavigate } from 'react-router-dom';
import { stringify } from 'yaml';
import { formatClusterDateTime, getPodStatusChipColor } from '../Clusters/NodeDetailsDialog';
import { ConfirmDeleteDialog } from '../ConfirmDeleteDialog';
import { ClusterTarget, clusterApi, request, useClusterRead, withQuery, workspacePath } from './api';

const TerminalSurface = lazy(() => import('./TerminalSurface'));

interface ApiKind {
  group: string;
  version: string;
  resource: string;
  kind: string;
  namespaced: boolean;
  can_list: boolean;
  can_get: boolean;
}

interface ResourceRow {
  name: string;
  namespace: string | null;
  uid: string | null;
  kind: string;
  status: string | null;
  created_at: string | null;
  ready?: number | boolean | string;
  desired?: number;
  unschedulable?: boolean;
  node?: string;
  pod_ip?: string;
  restarts?: number;
  roles?: string;
  errors?: number;
  kubelet_version?: string;
  internal_ip?: string;
  cpu_capacity?: string;
  memory_capacity?: string;
  service_type?: string;
  cluster_ip?: string;
  ports?: number[] | string;
  schedule?: string;
  suspended?: boolean;
  active?: number;
  succeeded?: number;
  failed?: number;
  reason?: string;
  type?: string;
  message?: string;
  source?: string;
  count?: number;
  last_seen?: string;
  hosts?: string;
  address?: string;
  involved_object?: {
    api_version: string | null;
    kind: string | null;
    name: string | null;
    namespace: string | null;
    uid: string | null;
  };
}

interface ResourceDetail {
  summary: ResourceRow;
  manifest: Record<string, unknown>;
  metadata_only: boolean;
  containers: string[];
}

interface NodeDetailResponse {
  overview: {
    name: string;
    uid?: string;
    status: string;
    roles: string;
    kubeletVersion?: string;
    unschedulable: boolean;
    createdAt?: string;
    internalIp?: string;
    externalIp?: string;
    osImage?: string;
    architecture?: string;
    kernelVersion?: string;
    containerRuntime?: string;
    instanceType?: string;
    zone?: string;
  };
  resources: Array<{
    resource: string;
    requestsPct: number | null;
    requestsText: string;
    limitsPct: number | null;
    limitsText: string;
    usageText: string;
    allocatableText: string;
    capacityText: string;
  }>;
  labels: Record<string, string>;
  annotations: Record<string, string>;
  taints: Array<{ key?: string; value?: string; effect?: string }>;
  conditions: Array<{ type?: string; status?: string; reason?: string; message?: string; lastTransitionTime?: string }>;
  pods: Array<{
    name: string;
    namespace: string;
    uid?: string;
    status: string;
    restarts: number;
    cpuReq: number;
    cpuReqPct: number;
    cpuLim: number;
    cpuLimPct: number;
    memReqMiB: number;
    memReqPct: number;
    memLimMiB: number;
    memLimPct: number;
    created_at?: string;
  }>;
  manifest: Record<string, unknown>;
}

interface PinnedTab {
  key: string;
  label: string;
  group: string;
  version: string;
  kind: string;
  object: string;
  objectNs: string;
  uid: string;
}

type ResourcePage = { items: ResourceRow[]; continue_token: string | null; observed_at: string };
type Navigation = (search: URLSearchParams, replace?: boolean) => void;

const EXTRA_KEYS = [
  'roles',
  'errors',
  'ready',
  'restarts',
  'node',
  'pod_ip',
  'unschedulable',
  'service_type',
  'cluster_ip',
  'ports',
  'hosts',
  'address',
  'schedule',
  'suspended',
  'active',
  'succeeded',
  'failed',
  'type',
  'reason',
  'message',
  'source',
  'count',
  'last_seen',
] as const;

const cells = (r: ResourceRow): Record<string, string> =>
  Object.fromEntries(
    EXTRA_KEYS.filter((k) => r[k] != null && r[k] !== '').map((k) => [k.replace(/_/g, ' '), String(r[k])])
  );

const preStyle = {
  bgcolor: '#09090b',
  color: '#f1f5f9',
  p: 2,
  borderRadius: 1.5,
  border: '1px solid rgba(37, 99, 235, 0.35)',
  overflow: 'auto',
  maxHeight: '56vh',
  fontSize: '0.82rem',
  lineHeight: 1.5,
  whiteSpace: 'pre',
};

const gvr = (k: ApiKind) => [k.group || 'core', k.version, k.resource].map(encodeURIComponent).join('/');

const BUILTIN_GROUPS = new Set(['core', 'apps', 'batch', 'autoscaling', 'policy']);

function category(k: ApiKind) {
  if (['nodes', 'namespaces', 'events'].includes(k.resource)) return 'Cluster';
  if (['pods', 'replicationcontrollers'].includes(k.resource) || ['apps', 'batch'].includes(k.group)) {
    return 'Workloads';
  }
  if (['services', 'endpoints', 'endpointslices'].includes(k.resource) || /networking|discovery/.test(k.group)) {
    return 'Networking';
  }
  if (
    ['secrets', 'configmaps', 'persistentvolumes', 'persistentvolumeclaims', 'poddisruptionbudgets', 'storageclasses'].includes(
      k.resource
    ) ||
    /storage/.test(k.group)
  ) {
    return 'Config & Storage';
  }
  if (/rbac|authorization/.test(k.group) || k.resource === 'serviceaccounts') return 'Access';
  if (
    !BUILTIN_GROUPS.has(k.group || 'core') &&
    !k.group.endsWith('.k8s.io') &&
    !k.group.endsWith('k8s.io')
  ) {
    return 'Custom Resource';
  }
  return 'Other kinds';
}

function stripManagedFields(manifest: Record<string, unknown>, hide: boolean): Record<string, unknown> {
  if (!hide) return manifest;
  const meta = manifest.metadata as Record<string, unknown> | undefined;
  if (!meta || !('managedFields' in meta)) return manifest;
  const { managedFields: _omitted, ...cleanMeta } = meta;
  return { ...manifest, metadata: cleanMeta };
}

function ObjectEvents({ url }: { url: string }) {
  const { data, error, loading } = useClusterRead<ResourcePage>(url);
  if (loading) return <LinearProgress aria-label="Loading object events" />;
  if (error || !data) return <Alert severity="warning">{error || 'Events unavailable'}</Alert>;
  if (!data.items.length) return <Typography>No recent events for this object.</Typography>;
  return (
    <Stack spacing={1}>
      {data.items.map((e, i) => (
        <Alert key={e.uid || i} severity={e.type === 'Warning' ? 'warning' : 'info'}>
          <strong>{e.reason}</strong> · {formatClusterDateTime(e.last_seen)} · {e.count ?? 1} occurrence(s)
          {e.message ? ` — ${e.message}` : ''}
        </Alert>
      ))}
    </Stack>
  );
}

function PodLogs({ base, item }: { base: string; item: ResourceDetail }) {
  const [container, setContainer] = useState(item.containers?.[0] || '');
  const [previous, setPrevious] = useState(false);
  const [follow, setFollow] = useState(false);
  const [tail, setTail] = useState('100');
  const [filter, setFilter] = useState('');
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    if (!follow) return;
    const timer = window.setInterval(() => setRevision((n) => n + 1), 5000);
    return () => window.clearInterval(timer);
  }, [follow]);

  const url = withQuery(`${base}/logs`, {
    namespace: item.summary.namespace || undefined,
    pod: item.summary.name,
    container,
    previous: String(previous),
    tail,
  });
  const { data, loading, error } = useClusterRead<{ text: string }>(container ? url : null, revision);
  const lines = data?.text.split('\n') || [];
  const filteredLines = lines.filter((line) => !filter || line.toLowerCase().includes(filter.toLowerCase()));
  const text = filteredLines.join('\n');

  const download = () => {
    if (text == null) return;
    const blobUrl = URL.createObjectURL(new Blob([text], { type: 'text/plain' }));
    const link = document.createElement('a');
    link.href = blobUrl;
    link.download = `${item.summary.name}-${container}.log`;
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(blobUrl), 0);
  };

  return (
    <Stack spacing={1.5}>
      <Stack direction="row" flexWrap="wrap" gap={1} alignItems="center">
        <TextField
          select
          size="small"
          label="Container"
          value={container}
          onChange={(e) => setContainer(e.target.value)}
          sx={{ minWidth: 150 }}
        >
          {(item.containers || []).map((c) => (
            <MenuItem key={c} value={c}>
              {c}
            </MenuItem>
          ))}
        </TextField>
        <TextField select size="small" label="Tail lines" value={tail} onChange={(e) => setTail(e.target.value)}>
          {['50', '100', '500', '1000'].map((n) => (
            <MenuItem key={n} value={n}>
              {n} lines
            </MenuItem>
          ))}
        </TextField>
        <FormControlLabel
          control={<Checkbox checked={previous} onChange={(e) => setPrevious(e.target.checked)} />}
          label="Previous container"
        />
        <Button
          size="small"
          variant={follow ? 'contained' : 'outlined'}
          color={follow ? 'warning' : 'primary'}
          startIcon={follow ? <PauseIcon /> : <PlayIcon />}
          onClick={() => setFollow((f) => !f)}
        >
          {follow ? 'Pause live tail' : 'Refresh every 5s'}
        </Button>
        <TextField
          size="small"
          label="Filter displayed lines"
          placeholder="grep e.g. ERROR"
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
        />
        <Button startIcon={<DownloadIcon />} onClick={download} disabled={!text}>
          Download displayed logs
        </Button>
      </Stack>
      {loading && <LinearProgress aria-label="Loading container output" />}
      {error && <Alert severity="warning">{error}</Alert>}
      {!container && <Alert severity="info">No container is available for log inspection.</Alert>}
      {data && <Box component="pre" sx={preStyle}>{text || 'No matching log lines.'}</Box>}
    </Stack>
  );
}

function PodTerminalTab({
  base,
  namespace,
  podName,
  containers,
}: {
  base: string;
  namespace: string;
  podName: string;
  containers: string[];
}) {
  const [container, setContainer] = useState(containers[0] || '');
  const [shell, setShell] = useState<'bash' | 'sh'>('bash');
  const [connSeq, setConnSeq] = useState(1);
  const [err, setErr] = useState('');

  if (!container) {
    return <Alert severity="info">No running container available to attach in this pod.</Alert>;
  }

  return (
    <Stack spacing={1.5}>
      <Stack direction="row" spacing={1.5} flexWrap="wrap" alignItems="center">
        <TextField
          select
          size="small"
          label="Container"
          value={container}
          onChange={(e) => {
            setContainer(e.target.value);
            setConnSeq((n) => n + 1);
          }}
          sx={{ minWidth: 160 }}
        >
          {containers.map((c) => (
            <MenuItem key={c} value={c}>
              {c}
            </MenuItem>
          ))}
        </TextField>
        <TextField
          select
          size="small"
          label="Shell"
          value={shell}
          onChange={(e) => {
            setShell(e.target.value as 'bash' | 'sh');
            setConnSeq((n) => n + 1);
          }}
          sx={{ minWidth: 110 }}
        >
          <MenuItem value="bash">bash</MenuItem>
          <MenuItem value="sh">sh</MenuItem>
        </TextField>
        <Button size="small" variant="outlined" onClick={() => setConnSeq((n) => n + 1)}>
          Reconnect shell
        </Button>
      </Stack>
      {err && <Alert severity="warning">{err}</Alert>}
      <Suspense fallback={<LinearProgress aria-label="Loading container terminal" />}>
        <TerminalSurface
          key={`${podName}-${container}-${shell}-${connSeq}`}
          ticketPath={`${base}/pods/${encodeURIComponent(namespace)}/${encodeURIComponent(podName)}/exec-ticket?container=${encodeURIComponent(container)}&shell=${shell}`}
          wsPath={`${base}/pods/${encodeURIComponent(namespace)}/${encodeURIComponent(podName)}/exec`}
          onDisconnect={(reason) => setErr(reason || '')}
        />
      </Suspense>
    </Stack>
  );
}

function NodeInspector({
  cluster,
  base,
  nodeName,
  fallbackDetail,
  revision,
  tab,
  onTabChange,
  onPickPod,
  onRefresh,
  onDeleted,
}: {
  cluster: ClusterTarget;
  base: string;
  nodeName: string;
  fallbackDetail?: ResourceDetail;
  revision: number;
  tab: string;
  onTabChange: (t: string) => void;
  onPickPod: (ns: string, name: string, uid?: string) => void;
  onRefresh: () => void;
  onDeleted: () => void;
}) {
  const navigate = useNavigate();
  const detailReq = useClusterRead<NodeDetailResponse>(`${base}/nodes/${encodeURIComponent(nodeName)}/detail`, revision);
  const [metaTab, setMetaTab] = useState<'labels' | 'annotations' | 'taints'>('labels');
  const [showAllMeta, setShowAllMeta] = useState(false);
  const [hideManaged, setHideManaged] = useState(true);
  const [busy, setBusy] = useState(false);
  const [actionErr, setActionErr] = useState('');
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [copied, setCopied] = useState(false);

  const nd = detailReq.data;
  const manifestObj = nd?.manifest || fallbackDetail?.manifest;

  const toggleCordon = async () => {
    if (!nd) return;
    setBusy(true);
    setActionErr('');
    try {
      await request(`${base}/nodes/${encodeURIComponent(nodeName)}/cordon`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ unschedulable: !nd.overview.unschedulable }),
      });
      onRefresh();
    } catch (e) {
      setActionErr(e instanceof Error ? e.message : 'Unable to update node scheduling state.');
    } finally {
      setBusy(false);
    }
  };

  const deleteNode = async () => {
    setBusy(true);
    setActionErr('');
    try {
      await request(`${base}/resources/core/v1/nodes/${encodeURIComponent(nodeName)}`, { method: 'DELETE' });
      setConfirmDelete(false);
      onDeleted();
    } catch (e) {
      setActionErr(e instanceof Error ? e.message : 'Unable to delete node.');
      setConfirmDelete(false);
    } finally {
      setBusy(false);
    }
  };

  if (!nd && detailReq.loading) return <LinearProgress aria-label="Loading node details" />;
  if (!nd && fallbackDetail) {
    // Graceful enrolled read-only fallback
    return (
      <Stack spacing={1.5}>
        <Typography variant="h6">Node · {nodeName}</Typography>
        <Box component="pre" sx={preStyle}>{stringify(stripManagedFields(fallbackDetail.manifest, hideManaged))}</Box>
      </Stack>
    );
  }
  if (!nd) return <Alert severity="warning">{detailReq.error || 'Node details unavailable'}</Alert>;

  const yamlText = manifestObj ? stringify(stripManagedFields(manifestObj, hideManaged)) : '';
  const kvEntries = metaTab === 'labels' ? Object.entries(nd.labels || {}) : Object.entries(nd.annotations || {});
  const visibleKv = showAllMeta ? kvEntries : kvEntries.slice(0, 8);

  return (
    <Stack spacing={2}>
      <Box sx={{ display: 'flex', justifyContent: 'space-between', flexWrap: 'wrap', gap: 1, alignItems: 'center' }}>
        <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap">
          <Typography variant="h6" sx={{ fontWeight: 800 }}>
            node/{nd.overview.name}
          </Typography>
          <Chip size="small" label={nd.overview.status} color={getPodStatusChipColor(nd.overview.status)} />
          {nd.overview.unschedulable && <Chip size="small" label="Cordoned (SchedulingDisabled)" color="warning" />}
        </Stack>
        <Stack direction="row" spacing={1} flexWrap="wrap">
          <Button
            size="small"
            variant="outlined"
            startIcon={<TerminalIcon />}
            onClick={() => navigate(`${workspacePath(cluster, 'terminal')}?autostart=1&node=${encodeURIComponent(nodeName)}`)}
          >
            Debug on Node
          </Button>
          <Button size="small" variant="outlined" disabled={busy} onClick={toggleCordon}>
            {nd.overview.unschedulable ? 'Uncordon' : 'Cordon'}
          </Button>
          <Button
            size="small"
            variant="outlined"
            color="error"
            startIcon={<DeleteIcon />}
            disabled={busy}
            onClick={() => setConfirmDelete(true)}
          >
            Delete
          </Button>
        </Stack>
      </Box>

      {actionErr && <Alert severity="error">{actionErr}</Alert>}

      <Tabs value={['summary', 'manifest', 'conditions', 'events'].includes(tab) ? tab : 'summary'} onChange={(_, v) => onTabChange(v)}>
        <Tab value="summary" label="Summary" />
        <Tab value="manifest" label="YAML" />
        <Tab value="conditions" label="Node Conditions" />
        <Tab value="events" label="Events" />
      </Tabs>

      {tab === 'summary' && (
        <Grid container spacing={2}>
          <Grid item xs={12} md={4}>
            <Paper variant="outlined" sx={{ p: 2, borderRadius: 2 }}>
              <Typography variant="subtitle2" sx={{ fontWeight: 800, mb: 1.5 }}>
                Node overview
              </Typography>
              <Stack spacing={1}>
                {[
                  ['Name', nd.overview.name],
                  ['Status', nd.overview.status],
                  ['Roles', nd.overview.roles],
                  ['K8s version', nd.overview.kubeletVersion || '—'],
                  ['Unschedulable', String(nd.overview.unschedulable)],
                  ['Created at', formatClusterDateTime(nd.overview.createdAt)],
                  ['Internal IP', nd.overview.internalIp || '—'],
                  ['External IP', nd.overview.externalIp || '—'],
                  ['Instance type', nd.overview.instanceType || '—'],
                  ['Zone', nd.overview.zone || '—'],
                  ['Architecture', nd.overview.architecture || '—'],
                  ['OS Image', nd.overview.osImage || '—'],
                  ['Kernel version', nd.overview.kernelVersion || '—'],
                  ['Runtime', nd.overview.containerRuntime || '—'],
                ].map(([k, v]) => (
                  <Box key={k}>
                    <Typography variant="caption" color="text.secondary" sx={{ display: 'block' }}>
                      {k}
                    </Typography>
                    <Typography variant="body2" sx={{ fontWeight: 600, wordBreak: 'break-all' }}>
                      {v}
                    </Typography>
                  </Box>
                ))}
              </Stack>
            </Paper>
          </Grid>

          <Grid item xs={12} md={8}>
            <Stack spacing={2}>
              {/* Resource Table */}
              <Paper variant="outlined" sx={{ borderRadius: 2, overflow: 'hidden' }}>
                <Box sx={{ px: 2, py: 1.25, bgcolor: '#f8fafc', borderBottom: '1px solid #e2e8f0' }}>
                  <Typography variant="subtitle2" sx={{ fontWeight: 700 }}>
                    Resource Allocation
                  </Typography>
                </Box>
                <TableContainer>
                  <Table size="small">
                    <TableHead>
                      <TableRow>
                        <TableCell>Resource</TableCell>
                        <TableCell>Requests</TableCell>
                        <TableCell>Limits</TableCell>
                        <TableCell>Usage</TableCell>
                        <TableCell>Allocatable</TableCell>
                        <TableCell>Capacity</TableCell>
                      </TableRow>
                    </TableHead>
                    <TableBody>
                      {nd.resources.map((r) => (
                        <TableRow key={r.resource}>
                          <TableCell sx={{ fontWeight: 700 }}>{r.resource}</TableCell>
                          <TableCell>
                            {r.requestsPct != null ? `${r.requestsPct}% (${r.requestsText})` : r.requestsText}
                          </TableCell>
                          <TableCell>
                            {r.limitsPct != null ? `${r.limitsPct}% (${r.limitsText})` : r.limitsText}
                          </TableCell>
                          <TableCell>{r.usageText}</TableCell>
                          <TableCell>{r.allocatableText}</TableCell>
                          <TableCell>{r.capacityText}</TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </TableContainer>
              </Paper>

              {/* Labels / Annotations / Taints */}
              <Paper variant="outlined" sx={{ p: 2, borderRadius: 2 }}>
                <Tabs value={metaTab} onChange={(_, v) => setMetaTab(v)} sx={{ mb: 1.5 }}>
                  <Tab value="labels" label={`Labels (${Object.keys(nd.labels || {}).length})`} />
                  <Tab value="annotations" label={`Annotations (${Object.keys(nd.annotations || {}).length})`} />
                  <Tab value="taints" label={`Taints (${(nd.taints || []).length})`} />
                </Tabs>
                {metaTab === 'taints' ? (
                  nd.taints?.length ? (
                    <Table size="small">
                      <TableHead>
                        <TableRow>
                          <TableCell>Key</TableCell>
                          <TableCell>Value</TableCell>
                          <TableCell>Effect</TableCell>
                        </TableRow>
                      </TableHead>
                      <TableBody>
                        {nd.taints.map((t, idx) => (
                          <TableRow key={idx}>
                            <TableCell sx={{ fontFamily: 'monospace' }}>{t.key}</TableCell>
                            <TableCell sx={{ fontFamily: 'monospace' }}>{t.value || '—'}</TableCell>
                            <TableCell>{t.effect}</TableCell>
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                  ) : (
                    <Typography variant="body2" color="text.secondary">
                      No Taints configured on this node.
                    </Typography>
                  )
                ) : (
                  <>
                    <Table size="small">
                      <TableBody>
                        {visibleKv.map(([k, v]) => (
                          <TableRow key={k}>
                            <TableCell sx={{ fontFamily: 'monospace', fontWeight: 600, width: '44%' }}>{k}</TableCell>
                            <TableCell sx={{ fontFamily: 'monospace', wordBreak: 'break-all' }}>{v}</TableCell>
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                    {kvEntries.length > 8 && (
                      <Button size="small" onClick={() => setShowAllMeta((s) => !s)} sx={{ mt: 1 }}>
                        {showAllMeta ? 'Show less' : `Show all (${kvEntries.length})`}
                      </Button>
                    )}
                  </>
                )}
              </Paper>

              {/* Pods running on node */}
              <Paper variant="outlined" sx={{ borderRadius: 2, overflow: 'hidden' }}>
                <Box sx={{ px: 2, py: 1.25, bgcolor: '#f8fafc', borderBottom: '1px solid #e2e8f0' }}>
                  <Typography variant="subtitle2" sx={{ fontWeight: 700 }}>
                    Pods on this Node ({nd.pods.length})
                  </Typography>
                </Box>
                <TableContainer sx={{ maxHeight: 360 }}>
                  <Table size="small" stickyHeader>
                    <TableHead>
                      <TableRow>
                        <TableCell>Namespace</TableCell>
                        <TableCell>Pod</TableCell>
                        <TableCell>Status</TableCell>
                        <TableCell>CPU Req</TableCell>
                        <TableCell>CPU Lim</TableCell>
                        <TableCell>Mem Req</TableCell>
                        <TableCell>Mem Lim</TableCell>
                      </TableRow>
                    </TableHead>
                    <TableBody>
                      {nd.pods.map((p) => (
                        <TableRow key={`${p.namespace}/${p.name}`} hover>
                          <TableCell>{p.namespace}</TableCell>
                          <TableCell>
                            <Button
                              size="small"
                              onClick={() => onPickPod(p.namespace, p.name, p.uid)}
                              sx={{ p: 0, textTransform: 'none', fontWeight: 700 }}
                            >
                              {p.name}
                            </Button>
                          </TableCell>
                          <TableCell>
                            <Chip size="small" label={p.status} color={getPodStatusChipColor(p.status)} />
                          </TableCell>
                          <TableCell>{p.cpuReqPct}%</TableCell>
                          <TableCell>{p.cpuLimPct}%</TableCell>
                          <TableCell>{p.memReqPct}%</TableCell>
                          <TableCell>{p.memLimPct}%</TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </TableContainer>
              </Paper>
            </Stack>
          </Grid>
        </Grid>
      )}

      {tab === 'manifest' && (
        <Stack spacing={1}>
          <Stack direction="row" justifyContent="space-between" alignItems="center">
            <FormControlLabel
              control={<Switch checked={hideManaged} onChange={(e) => setHideManaged(e.target.checked)} size="small" />}
              label="Hide Managed Fields"
            />
            <Button
              size="small"
              startIcon={<CopyIcon />}
              onClick={() => {
                void navigator.clipboard?.writeText(yamlText);
                setCopied(true);
                setTimeout(() => setCopied(false), 1800);
              }}
            >
              {copied ? 'Copied' : 'Copy YAML'}
            </Button>
          </Stack>
          <Box component="pre" sx={preStyle}>
            {yamlText}
          </Box>
        </Stack>
      )}

      {tab === 'conditions' && (
        <TableContainer component={Paper} variant="outlined">
          <Table size="small">
            <TableHead>
              <TableRow sx={{ bgcolor: '#f8fafc' }}>
                <TableCell>Type</TableCell>
                <TableCell>Status</TableCell>
                <TableCell>Message</TableCell>
                <TableCell>Last Transition</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {nd.conditions.map((c, idx) => (
                <TableRow key={idx}>
                  <TableCell sx={{ fontWeight: 700 }}>{c.type}</TableCell>
                  <TableCell>
                    <Chip
                      size="small"
                      label={c.status}
                      color={
                        (c.type === 'Ready' && c.status === 'True') ||
                        (c.type !== 'Ready' && c.status === 'False')
                          ? 'success'
                          : 'warning'
                      }
                    />
                  </TableCell>
                  <TableCell>{c.message || c.reason || '—'}</TableCell>
                  <TableCell>{formatClusterDateTime(c.lastTransitionTime)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      )}

      {tab === 'events' && nd.overview.uid && (
        <ObjectEvents url={withQuery(`${base}/events`, { uid: nd.overview.uid })} />
      )}

      <ConfirmDeleteDialog
        open={confirmDelete}
        loading={busy}
        title={`Delete Node ${nodeName}?`}
        description="Deleting a Kubernetes node removes it from the control plane immediately. Workloads may become unschedulable until replaced."
        confirmLabel="Delete Node"
        onCancel={() => setConfirmDelete(false)}
        onConfirm={deleteNode}
      />
    </Stack>
  );
}

export default function ResourceExplorer({
  cluster,
  search,
  onChange,
  revision,
}: {
  cluster: ClusterTarget;
  search: URLSearchParams;
  onChange: Navigation;
  revision: number;
}) {
  const base = clusterApi(cluster);
  const ns = search.get('ns') || '';
  const kind = search.get('kind') || 'nodes';
  const group = search.get('group') || 'core';
  const version = search.get('version') || 'v1';
  const object = search.get('object') || '';
  const objectNs = search.get('objectNs') || '';
  const uid = search.get('uid') || '';
  const cursor = search.get('cursor') || '';
  const q = search.get('q') || '';
  const tab = search.get('view') || 'summary';

  const [kindSearch, setKindSearch] = useState('');
  const [nsInput, setNsInput] = useState(ns);
  const [eventSeverityFilter, setEventSeverityFilter] = useState<'all' | 'Warning' | 'Normal'>('all');
  const [hideManaged, setHideManaged] = useState(true);
  const [pinnedTabs, setPinnedTabs] = useState<PinnedTab[]>([]);
  const [menuAnchor, setMenuAnchor] = useState<null | HTMLElement>(null);
  const [menuRow, setMenuRow] = useState<ResourceRow | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<ResourceRow | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [deleteError, setDeleteError] = useState('');
  const [localRev, setLocalRev] = useState(0);

  useEffect(() => setNsInput(ns), [ns]);

  function change(values: Record<string, string>, replace = false) {
    const next = new URLSearchParams(search);
    Object.entries(values).forEach(([k, v]) => (v ? next.set(k, v) : next.delete(k)));
    onChange(next, replace);
  }

  const resetDetail = { object: '', objectNs: '', uid: '', view: '' };
  const effectiveRev = revision + localRev;
  const kinds = useClusterRead<{ items: ApiKind[]; partial: boolean; namespace: string | null }>(
    withQuery(`${base}/kinds`, { namespace: ns }),
    effectiveRev
  );
  const catalog = kinds.data?.items;
  const selection = catalog?.find(
    (k) => (k.group || 'core') === group && k.version === version && k.resource === kind
  );
  const path = selection && `${base}/resources/${gvr(selection)}`;

  // Fetch namespaces quickly for quick selector dropdown when viewing namespaced kinds
  const nsRead = useClusterRead<ResourcePage>(
    catalog?.some((k) => k.resource === 'namespaces' && k.can_list) ? `${base}/resources/core/v1/namespaces?limit=200` : null,
    effectiveRev
  );
  const namespaceOptions = useMemo(
    () => (nsRead.data?.items || []).map((i) => i.name).filter(Boolean).sort(),
    [nsRead.data]
  );

  const list = useClusterRead<ResourcePage>(
    path && selection?.can_list && !object
      ? withQuery(path, { namespace: selection.namespaced ? ns : '', limit: '50', continue_token: cursor })
      : null,
    effectiveRev
  );

  const detail = useClusterRead<ResourceDetail>(
    path && selection?.can_get && object && kind !== 'nodes'
      ? withQuery(`${path}/${encodeURIComponent(object)}`, {
          namespace: objectNs || (selection?.namespaced ? ns : ''),
          uid,
        })
      : null,
    effectiveRev
  );

  // Track pinned open resource tabs dynamically
  useEffect(() => {
    if (!object) return;
    const key = `${group}/${version}/${kind}/${objectNs}/${object}`;
    const label = `${kind.replace(/s$/, '')}/${object}`;
    setPinnedTabs((prev) => {
      if (prev.some((t) => t.key === key)) return prev;
      return [...prev.slice(-5), { key, label, group, version, kind, object, objectNs, uid }];
    });
  }, [group, version, kind, object, objectNs, uid]);

  const item = detail.data;
  const changedUid = !!(uid && item && item.summary.uid !== uid);

  const rows = useMemo(() => {
    return (list.data?.items || [])
      .filter((r) => {
        if (kind === 'events' && eventSeverityFilter !== 'all' && r.type !== eventSeverityFilter) {
          return false;
        }
        if (!q) return true;
        return [r.name, r.namespace, r.status, r.message, r.reason, ...Object.values(cells(r))].some((v) =>
          String(v ?? '')
            .toLowerCase()
            .includes(q.toLowerCase())
        );
      })
      .sort((a, b) =>
        search.get('sort') === 'newest'
          ? (b.created_at || '').localeCompare(a.created_at || '')
          : a.name.localeCompare(b.name)
      );
  }, [list.data, q, search, kind, eventSeverityFilter]);

  const cellKeys = Array.from(new Set(rows.flatMap((r) => Object.keys(cells(r))))).slice(0, 6);

  const openKind = (k: ApiKind) =>
    change({ kind: k.resource, group: k.group || 'core', version: k.version, cursor: '', q: '', ...resetDetail });

  const pickRow = (r: ResourceRow) =>
    change({ object: r.name, objectNs: r.namespace || '', uid: r.uid || '', view: 'summary' });

  const linked = item?.summary.involved_object;
  const linkedKind =
    linked &&
    catalog?.find(
      (k) =>
        k.can_get &&
        k.kind === linked.kind &&
        (k.group && k.group !== 'core' ? `${k.group}/${k.version}` : k.version) === linked.api_version
    );

  const handleConfirmDeleteResource = async () => {
    if (!deleteTarget || !path) return;
    setDeleting(true);
    setDeleteError('');
    try {
      const targetUrl = withQuery(`${path}/${encodeURIComponent(deleteTarget.name)}`, {
        namespace: selection?.namespaced ? deleteTarget.namespace || ns : undefined,
      });
      await request(targetUrl, { method: 'DELETE' });
      setDeleteTarget(null);
      setLocalRev((r) => r + 1);
    } catch (e) {
      setDeleteError(e instanceof Error ? e.message : 'Unable to delete Kubernetes resource.');
      setDeleteTarget(null);
    } finally {
      setDeleting(false);
    }
  };

  return (
    <Box sx={{ display: 'grid', gridTemplateColumns: { xs: 'minmax(0,1fr)', md: '250px minmax(0,1fr)' }, gap: 2 }}>
      {/* Left Kind Navigation Tree */}
      <Paper component="aside" variant="outlined" sx={{ p: 1.5, borderRadius: 2 }}>
        <TextField
          fullWidth
          size="small"
          label="Find a resource kind"
          placeholder="Jump to Kind..."
          value={kindSearch}
          onChange={(e) => setKindSearch(e.target.value)}
        />
        <Box sx={{ maxHeight: { xs: 200, md: '68vh' }, overflow: 'auto', mt: 1.25 }}>
          {[
            'Cluster',
            'Workloads',
            'Networking',
            'Config & Storage',
            'Access',
            'Other kinds',
            'Custom Resource',
          ].map((section) => {
            const matches = (catalog || []).filter(
              (k) =>
                category(k) === section &&
                `${k.kind} ${k.group}`.toLowerCase().includes(kindSearch.toLowerCase())
            );
            if (!matches.length) return null;
            return (
              <Box key={section} sx={{ mb: 1 }}>
                <Typography variant="overline" sx={{ color: '#64748b', fontWeight: 700, px: 0.75 }}>
                  {section}
                </Typography>
                {matches.map((k) => (
                  <Button
                    key={gvr(k)}
                    fullWidth
                    size="small"
                    aria-pressed={k === selection}
                    onClick={() => openKind(k)}
                    sx={{
                      justifyContent: 'flex-start',
                      textTransform: 'none',
                      fontWeight: k === selection ? 700 : 500,
                      color: k === selection ? '#2563eb' : '#09090b',
                      bgcolor: k === selection ? 'rgba(37, 99, 235, 0.1)' : undefined,
                      borderRadius: 1,
                    }}
                  >
                    {k.kind}
                  </Button>
                ))}
              </Box>
            );
          })}
        </Box>
      </Paper>

      {/* Main Resource Explorer Pane */}
      <Paper variant="outlined" sx={{ p: 2, minWidth: 0, borderRadius: 2 }}>
        <Stack spacing={1.75}>
          {/* Dynamic Pinned Object Tabs */}
          {pinnedTabs.length > 0 && (
            <Stack direction="row" spacing={0.75} flexWrap="wrap" alignItems="center">
              <Chip
                size="small"
                label={`${selection?.kind || kind} list`}
                variant={!object ? 'filled' : 'outlined'}
                color={!object ? 'primary' : 'default'}
                onClick={() => change(resetDetail)}
              />
              {pinnedTabs.map((pt) => {
                const active = object === pt.object && kind === pt.kind && objectNs === pt.objectNs;
                return (
                  <Chip
                    key={pt.key}
                    size="small"
                    label={pt.label}
                    variant={active ? 'filled' : 'outlined'}
                    color={active ? 'primary' : 'default'}
                    onClick={() =>
                      change({
                        group: pt.group,
                        version: pt.version,
                        kind: pt.kind,
                        object: pt.object,
                        objectNs: pt.objectNs,
                        uid: pt.uid,
                        view: 'summary',
                      })
                    }
                    onDelete={() => {
                      setPinnedTabs((prev) => prev.filter((x) => x.key !== pt.key));
                      if (active) change(resetDetail);
                    }}
                    deleteIcon={<CloseIcon fontSize="small" />}
                  />
                );
              })}
            </Stack>
          )}

          {/* Scope Bar */}
          <Box
            component="form"
            onSubmit={(e) => {
              e.preventDefault();
              change({ ns: nsInput.trim(), cursor: '', ...resetDetail });
            }}
          >
            <Stack direction="row" spacing={1} flexWrap="wrap" alignItems="center">
              <TextField
                size="small"
                label="Namespace scope"
                placeholder="All authorized namespaces"
                value={nsInput}
                onChange={(e) => setNsInput(e.target.value)}
                sx={{ minWidth: 200 }}
              />
              <Button type="submit" variant="outlined" size="small">
                Apply scope
              </Button>
              {namespaceOptions.length > 0 && (
                <TextField
                  select
                  size="small"
                  label="Quick namespace"
                  value={namespaceOptions.includes(ns) ? ns : ''}
                  onChange={(e) => change({ ns: e.target.value, cursor: '', ...resetDetail })}
                  sx={{ minWidth: 180 }}
                >
                  <MenuItem value="">All namespaces</MenuItem>
                  {namespaceOptions.map((nOpt) => (
                    <MenuItem key={nOpt} value={nOpt}>
                      {nOpt}
                    </MenuItem>
                  ))}
                </TextField>
              )}
            </Stack>
          </Box>

          {(kinds.loading || list.loading || detail.loading) && (
            <LinearProgress aria-label="Loading cluster resources" />
          )}
          {(kinds.error || list.error || detail.error || deleteError) && (
            <Alert severity="warning">{kinds.error || list.error || detail.error || deleteError}</Alert>
          )}
          {kinds.data?.partial && <Alert severity="info">Some kinds could not be discovered in this scope.</Alert>}
          {kinds.data?.namespace && !ns && (
            <Typography variant="caption">Effective namespace: {kinds.data.namespace}</Typography>
          )}
          {selection && !(object ? selection.can_get : selection.can_list) && (
            <Alert severity="warning">Access to this {object ? 'object' : 'list'} is not granted.</Alert>
          )}
          {catalog && !selection && (
            <Alert severity="info">This resource kind is not available in the selected scope. Choose another kind.</Alert>
          )}

          {/* Inventory List */}
          {!object && selection && (
            <>
              <Stack direction="row" justifyContent="space-between" alignItems="center" flexWrap="wrap" gap={1}>
                <Typography variant="h6" sx={{ fontWeight: 700 }}>
                  {selection.kind} inventory
                </Typography>
                {kind === 'events' && (
                  <ToggleButtonGroup
                    size="small"
                    exclusive
                    value={eventSeverityFilter}
                    onChange={(_, v) => v && setEventSeverityFilter(v)}
                  >
                    <ToggleButton value="all">All</ToggleButton>
                    <ToggleButton value="Warning">
                      <WarningIcon fontSize="small" sx={{ mr: 0.5, color: '#d97706' }} /> Warning events
                    </ToggleButton>
                    <ToggleButton value="Normal">Normal events</ToggleButton>
                  </ToggleButtonGroup>
                )}
              </Stack>

              <Stack direction="row" gap={1} flexWrap="wrap">
                <TextField
                  size="small"
                  label="Search this page"
                  value={q}
                  onChange={(e) => change({ q: e.target.value }, true)}
                  sx={{ minWidth: 230 }}
                />
                <TextField
                  select
                  size="small"
                  label="Sort page"
                  value={search.get('sort') || 'name'}
                  onChange={(e) => change({ sort: e.target.value })}
                >
                  <MenuItem value="name">Name</MenuItem>
                  <MenuItem value="newest">Newest</MenuItem>
                </TextField>
              </Stack>

              {!!rows.length && (
                <TableContainer sx={{ maxHeight: '58vh' }}>
                  <Table size="small" stickyHeader aria-label={`${selection.kind} inventory`}>
                    <TableHead>
                      <TableRow sx={{ '& th': { bgcolor: '#f8fafc', fontWeight: 700 } }}>
                        <TableCell>Name</TableCell>
                        {selection.namespaced && <TableCell>Namespace</TableCell>}
                        <TableCell>Status</TableCell>
                        {kind === 'events' && <TableCell>Involved Object</TableCell>}
                        {cellKeys.map((c) => (
                          <TableCell key={c} sx={{ textTransform: 'capitalize' }}>
                            {c}
                          </TableCell>
                        ))}
                        <TableCell>Created</TableCell>
                        <TableCell align="right">Actions</TableCell>
                      </TableRow>
                    </TableHead>
                    <TableBody>
                      {rows.map((r) => (
                        <TableRow key={r.uid || `${r.namespace}/${r.name}`} hover>
                          <TableCell>
                            <Button
                              size="small"
                              disabled={!selection.can_get}
                              onClick={() => pickRow(r)}
                              sx={{ p: 0, minWidth: 0, textTransform: 'none', fontWeight: 700 }}
                            >
                              {r.name}
                            </Button>
                          </TableCell>
                          {selection.namespaced && <TableCell>{r.namespace}</TableCell>}
                          <TableCell>
                            {r.status ? (
                              <Chip size="small" label={r.status} color={getPodStatusChipColor(r.status)} />
                            ) : (
                              '—'
                            )}
                          </TableCell>
                          {kind === 'events' && (
                            <TableCell>
                              {r.involved_object?.name ? (
                                <Button
                                  size="small"
                                  onClick={() => {
                                    const kMatch = catalog?.find((c) => c.kind === r.involved_object?.kind);
                                    if (kMatch) {
                                      change({
                                        group: kMatch.group || 'core',
                                        version: kMatch.version,
                                        kind: kMatch.resource,
                                        object: r.involved_object!.name!,
                                        objectNs: r.involved_object?.namespace || '',
                                        uid: r.involved_object?.uid || '',
                                        view: 'summary',
                                      });
                                    }
                                  }}
                                  sx={{ p: 0, textTransform: 'none', fontSize: '0.8rem' }}
                                >
                                  {r.involved_object.kind}/{r.involved_object.name}
                                </Button>
                              ) : (
                                '—'
                              )}
                            </TableCell>
                          )}
                          {cellKeys.map((c) => (
                            <TableCell key={c} sx={{ maxWidth: 340, overflow: 'hidden', textOverflow: 'ellipsis' }}>
                              {cells(r)[c] ?? '—'}
                            </TableCell>
                          ))}
                          <TableCell sx={{ whiteSpace: 'nowrap' }}>{formatClusterDateTime(r.created_at)}</TableCell>
                          <TableCell align="right">
                            <IconButton
                              size="small"
                              aria-label={`Actions for ${r.name}`}
                              onClick={(e) => {
                                setMenuAnchor(e.currentTarget);
                                setMenuRow(r);
                              }}
                            >
                              <MoreVertIcon fontSize="small" />
                            </IconButton>
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </TableContainer>
              )}

              {list.data && !rows.length && (
                <Typography>{q ? 'No matches on this page.' : 'No resources found in this scope.'}</Typography>
              )}

              <Stack direction="row" gap={1}>
                {cursor && <Button onClick={() => change({ cursor: '' })}>First page</Button>}
                {list.data?.continue_token && (
                  <Button onClick={() => change({ cursor: list.data!.continue_token! })}>Next page</Button>
                )}
              </Stack>
            </>
          )}

          {/* Object Drill-down */}
          {object && (
            <Button sx={{ alignSelf: 'flex-start' }} onClick={() => change(resetDetail)}>
              Back to resource list
            </Button>
          )}

          {object && kind === 'nodes' && (
            <NodeInspector
              cluster={cluster}
              base={base}
              nodeName={object}
              fallbackDetail={item}
              revision={effectiveRev}
              tab={tab}
              onTabChange={(v) => change({ view: v })}
              onPickPod={(podNs, podName, podUid) =>
                change({
                  group: 'core',
                  version: 'v1',
                  kind: 'pods',
                  object: podName,
                  objectNs: podNs,
                  uid: podUid || '',
                  view: 'summary',
                })
              }
              onRefresh={() => setLocalRev((r) => r + 1)}
              onDeleted={() => {
                change(resetDetail);
                setLocalRev((r) => r + 1);
              }}
            />
          )}

          {changedUid && (
            <Alert severity="warning">
              This object was replaced. Return to the list to inspect its new identity.
            </Alert>
          )}

          {item && !changedUid && kind !== 'nodes' && (
            <>
              <Stack direction="row" justifyContent="space-between" alignItems="center" flexWrap="wrap" gap={1}>
                <Typography variant="h6" component="h2" sx={{ fontWeight: 800 }}>
                  {selection?.kind} · {object}
                </Typography>
                {!item.metadata_only && (
                  <Button
                    size="small"
                    variant="outlined"
                    color="error"
                    startIcon={<DeleteIcon />}
                    onClick={() => setDeleteTarget(item.summary)}
                  >
                    Delete {selection?.kind}
                  </Button>
                )}
              </Stack>

              <Stack direction="row" flexWrap="wrap" gap={1}>
                {['summary', 'manifest', 'events', ...(kind === 'pods' ? ['logs', 'terminal'] : [])].map((view) => (
                  <Button
                    key={view}
                    variant={view === tab ? 'contained' : 'outlined'}
                    size="small"
                    onClick={() => change({ view })}
                  >
                    {view}
                  </Button>
                ))}
              </Stack>

              {tab === 'summary' && (
                <>
                  <Typography>
                    {item.summary.namespace || 'Cluster-scoped'} · {item.summary.status || 'Status not reported'} · Created{' '}
                    {formatClusterDateTime(item.summary.created_at)}
                  </Typography>
                  {Object.entries(cells(item.summary)).map(([k, v]) => (
                    <Typography variant="body2" key={k}>
                      <strong>{k}:</strong> {v}
                    </Typography>
                  ))}
                  {linked?.name && linkedKind && (
                    <Button
                      onClick={() =>
                        change({
                          group: linkedKind.group || 'core',
                          version: linkedKind.version,
                          kind: linkedKind.resource,
                          object: linked.name!,
                          objectNs: linked.namespace || '',
                          uid: linked.uid || '',
                          cursor: '',
                          q: '',
                          view: 'summary',
                        })
                      }
                    >
                      Inspect {linked.kind} {linked.name}
                    </Button>
                  )}
                </>
              )}

              {tab === 'manifest' && (
                <Stack spacing={1}>
                  <Stack direction="row" justifyContent="space-between" alignItems="center" flexWrap="wrap">
                    <Typography variant="caption">
                      {item.metadata_only ? 'Secret values redacted' : 'Live Kubernetes YAML'}
                    </Typography>
                    <FormControlLabel
                      control={
                        <Switch checked={hideManaged} onChange={(e) => setHideManaged(e.target.checked)} size="small" />
                      }
                      label="Hide Managed Fields"
                    />
                  </Stack>
                  <Box component="pre" sx={preStyle}>
                    {stringify(stripManagedFields(item.manifest, hideManaged))}
                  </Box>
                </Stack>
              )}

              {tab === 'events' &&
                (item.summary.uid ? (
                  <ObjectEvents
                    url={withQuery(`${base}/events`, {
                      uid: item.summary.uid,
                      namespace: item.summary.namespace || undefined,
                    })}
                  />
                ) : (
                  <Alert severity="info">This object does not expose a UID for event lookup.</Alert>
                ))}

              {kind === 'pods' && tab === 'logs' && <PodLogs key={item.summary.uid} base={base} item={item} />}

              {kind === 'pods' && tab === 'terminal' && item.summary.namespace && (
                <PodTerminalTab
                  key={item.summary.uid || item.summary.name}
                  base={base}
                  namespace={item.summary.namespace}
                  podName={item.summary.name}
                  containers={item.containers || []}
                />
              )}
            </>
          )}
        </Stack>
      </Paper>

      {/* Row Context Action Menu */}
      <Menu
        anchorEl={menuAnchor}
        open={Boolean(menuAnchor)}
        onClose={() => {
          setMenuAnchor(null);
          setMenuRow(null);
        }}
      >
        <MenuItem
          onClick={() => {
            if (menuRow) change({ object: menuRow.name, objectNs: menuRow.namespace || '', uid: menuRow.uid || '', view: 'manifest' });
            setMenuAnchor(null);
          }}
        >
          Manifest (YAML)
        </MenuItem>
        <MenuItem
          onClick={() => {
            if (menuRow) change({ object: menuRow.name, objectNs: menuRow.namespace || '', uid: menuRow.uid || '', view: 'events' });
            setMenuAnchor(null);
          }}
        >
          Events
        </MenuItem>
        {kind === 'pods' && (
          <MenuItem
            onClick={() => {
              if (menuRow) change({ object: menuRow.name, objectNs: menuRow.namespace || '', uid: menuRow.uid || '', view: 'logs' });
              setMenuAnchor(null);
            }}
          >
            Logs
          </MenuItem>
        )}
        <MenuItem
          sx={{ color: 'error.main' }}
          onClick={() => {
            setDeleteTarget(menuRow);
            setMenuAnchor(null);
          }}
        >
          Delete
        </MenuItem>
      </Menu>

      <ConfirmDeleteDialog
        open={Boolean(deleteTarget)}
        loading={deleting}
        title={`Delete ${deleteTarget?.kind || 'Resource'} ${deleteTarget?.name || ''}?`}
        description="This permanently deletes the selected Kubernetes object from your cluster."
        confirmLabel="Delete"
        onCancel={() => setDeleteTarget(null)}
        onConfirm={handleConfirmDeleteResource}
      />
    </Box>
  );
}
