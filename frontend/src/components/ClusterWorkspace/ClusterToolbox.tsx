import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Alert,
  Box,
  Button,
  Chip,
  FormControlLabel,
  LinearProgress,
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
  Tooltip,
  Typography,
} from '@mui/material';
import {
  ContentCopy as CopyIcon,
  KeyboardArrowDown as MinimizeIcon,
  KeyboardArrowUp as ExpandIcon,
  PlayArrow as StartIcon,
  Refresh as ReconnectIcon,
  Stop as StopIcon,
  Terminal as TerminalIcon,
} from '@mui/icons-material';
import { stringify } from 'yaml';
import { ConfirmDeleteDialog } from '../ConfirmDeleteDialog';
import { ClusterTarget, errorMessage, request, useClusterRead } from './api';
import TerminalSurface, { QueuedCommand, TerminalStatusFrame } from './TerminalSurface';
import {
  TERMINAL_QUICK_COMMANDS,
  buildTerminalBanner,
  formatIdleCountdown,
  isTerminalSessionEnded,
  TerminalLaunchConfig,
  TerminalOptions,
  TerminalSession,
  useTerminalDockOptional,
} from './TerminalDockContext';

type SessionTab = 'Console' | 'Pod events' | 'Pod manifest';

function stripManagedFields(manifest: Record<string, unknown>, hide: boolean): Record<string, unknown> {
  if (!hide) return manifest;
  const meta = manifest.metadata as Record<string, unknown> | undefined;
  if (!meta || !('managedFields' in meta)) return manifest;
  const { managedFields: _omitted, ...cleanMeta } = meta;
  return { ...manifest, metadata: cleanMeta };
}

function parseClusterFromBase(base: string): ClusterTarget {
  const parts = base.split('/').filter(Boolean);
  const len = parts.length;
  if (len >= 3) {
    return {
      accountId: decodeURIComponent(parts[len - 3]),
      region: decodeURIComponent(parts[len - 2]),
      name: decodeURIComponent(parts[len - 1]),
    };
  }
  return { accountId: '', region: '', name: 'cluster' };
}

export default function ClusterToolbox({
  cluster,
  base,
  namespace,
  initialNode = '',
  launchIntent,
  consumeIntent,
}: {
  cluster?: ClusterTarget;
  base: string;
  namespace: string;
  initialNode?: string;
  launchIntent: number;
  consumeIntent: () => void;
}) {
  const dock = useTerminalDockOptional();
  const resolvedCluster = useMemo(() => cluster || parseClusterFromBase(base), [cluster, base]);
  const root = `${base}/terminal`;

  const bindWorkspace = dock?.bindWorkspace;
  // Bind workspace into the persistent app-level terminal dock when available.
  useEffect(() => {
    if (!bindWorkspace) return;
    bindWorkspace({
      cluster: resolvedCluster,
      base,
      namespace,
      initialNode,
      launchIntent,
      consumeIntent,
    });
  }, [bindWorkspace, resolvedCluster, base, namespace, initialNode, launchIntent, consumeIntent]);

  // --- Standalone fallback state (used only in isolated component unit tests without TerminalDockProvider) ---
  const localOptions = useClusterRead<TerminalOptions>(dock ? null : `${root}/options`);
  const [localPickedImage, setLocalPickedImage] = useState('');
  const [localCustomImage, setLocalCustomImage] = useState('');
  const [localNamespace, setLocalNamespace] = useState(namespace);
  const [localNode, setLocalNode] = useState(initialNode);
  const [localShell, setLocalShell] = useState<'bash' | 'sh'>('bash');
  const [localAccessLevel, setLocalAccessLevel] = useState<'admin' | 'read'>('admin');
  const [localDebugMode, setLocalDebugMode] = useState(false);
  const [localSession, setLocalSession] = useState<TerminalSession>();
  const [localError, setLocalError] = useState('');
  const [localBusy, setLocalBusy] = useState(false);
  const [localConfirm, setLocalConfirm] = useState(false);
  const [localConnected, setLocalConnected] = useState(false);
  const [localClock, setLocalClock] = useState(Date.now);
  const [localCommandQueue, setLocalCommandQueue] = useState<QueuedCommand | null>(null);
  const [localReconnectSeq, setLocalReconnectSeq] = useState(0);

  const busyRef = useRef(false);
  const alive = useRef(true);
  const handledIntentRef = useRef(0);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  useEffect(() => {
    if (!dock && initialNode) setLocalNode(initialNode);
  }, [dock, initialNode]);

  const localSettings = localOptions.data;
  const localDefaultPreset = localSettings?.presets.find((i) => i.available)?.id || '';
  const localSelectedPresetMeta = useMemo(
    () => localSettings?.presets.find((p) => p.id === (localPickedImage === 'custom' ? 'custom' : localPickedImage || localDefaultPreset)),
    [localSettings?.presets, localPickedImage, localDefaultPreset]
  );
  const localActive = Boolean(localSession && !isTerminalSessionEnded(localSession.status));

  useEffect(() => {
    if (!dock && !localActive && localSelectedPresetMeta?.defaultShell) {
      setLocalShell(localSelectedPresetMeta.defaultShell);
    }
  }, [dock, localActive, localSelectedPresetMeta]);

  const localConfig: TerminalLaunchConfig = useMemo(
    () => ({
      pickedImage: localPickedImage,
      customImage: localCustomImage,
      namespace: localNamespace,
      node: localNode,
      shell: localShell,
      accessLevel: localAccessLevel,
      debugMode: localDebugMode,
    }),
    [localPickedImage, localCustomImage, localNamespace, localNode, localShell, localAccessLevel, localDebugMode]
  );

  const startLocal = useCallback(
    async (forceNew = false, overrideCfg?: TerminalLaunchConfig) => {
      if (dock || busyRef.current || !localSettings?.enabled) return;
      if (!forceNew && localSession?.cleanupPending) return;
      if (!forceNew && !localSession && localSettings.activeSession && !isTerminalSessionEnded(localSettings.activeSession.status)) {
        setLocalSession(localSettings.activeSession);
        if (localSettings.activeSession.shell) setLocalShell(localSettings.activeSession.shell);
        setLocalConnected(true);
        return;
      }
      const cfg = overrideCfg || localConfig;
      const effPreset = cfg.pickedImage === 'custom' ? 'custom' : cfg.pickedImage || localDefaultPreset;
      const effNs = localSettings.namespaces.includes(cfg.namespace)
        ? cfg.namespace
        : localSettings.namespaces.includes('default')
        ? 'default'
        : localSettings.namespaces[0] || '';
      const img = cfg.pickedImage === 'custom' ? cfg.customImage.trim() : effPreset;
      if (!img || !effNs) return;
      busyRef.current = true;
      setLocalBusy(true);
      setLocalError('');
      try {
        const isConn = localSettings.mode === 'connector';
        const body: Record<string, unknown> = {
          ...(cfg.pickedImage === 'custom' ? { image: img } : { preset: img }),
          namespace: effNs,
          ...(cfg.node ? { node: cfg.node } : {}),
        };
        if (isConn) {
          body.shell = cfg.shell;
          body.accessLevel = cfg.accessLevel;
          if (cfg.debugMode) body.debugMode = true;
          if (forceNew) body.forceNew = true;
        }
        const next = await request<TerminalSession>(`${root}/sessions`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        if (alive.current) {
          setLocalSession(next);
          setLocalConnected(true);
          setLocalReconnectSeq((n) => n + 1);
        }
      } catch (e) {
        if (alive.current) setLocalError(errorMessage(e));
      } finally {
        busyRef.current = false;
        if (alive.current) setLocalBusy(false);
      }
    },
    [dock, localSettings, localSession, localConfig, localDefaultPreset, root]
  );

  useEffect(() => {
    if (dock || !launchIntent || launchIntent === handledIntentRef.current || localOptions.loading || !localSettings) return;
    handledIntentRef.current = launchIntent;
    consumeIntent();
    if (localSettings.enabled && !localActive) {
      void startLocal(Boolean(localSession && isTerminalSessionEnded(localSession.status)));
    } else if (localActive) {
      setLocalConnected(true);
    }
  }, [dock, launchIntent, consumeIntent, localOptions.loading, localSettings, localActive, localSession, startLocal]);

  const localPath = !dock && localSession ? `${root}/sessions/${encodeURIComponent(localSession.id)}` : '';
  const localPolling = !dock && (localActive || Boolean(localSession?.cleanupPending));

  useEffect(() => {
    if (!localPath || !localPolling) return;
    const abort = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const update = async () => {
      try {
        const next = await request<TerminalSession>(localPath, { signal: abort.signal });
        if (!abort.signal.aborted) {
          setLocalSession(next);
          if (isTerminalSessionEnded(next.status)) setLocalConnected(false);
        }
      } catch (e) {
        if (!abort.signal.aborted) {
          setLocalError(errorMessage(e));
          setLocalConnected(false);
        }
      }
      if (!abort.signal.aborted) timer = setTimeout(update, 2000);
    };
    timer = setTimeout(update, 1000);
    return () => {
      abort.abort();
      clearTimeout(timer);
    };
  }, [localPath, localPolling]);

  useEffect(() => {
    if (!localActive || dock) return;
    const timer = setInterval(() => setLocalClock(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [localActive, dock]);

  const updateLocalConfig = (patch: Partial<TerminalLaunchConfig>, options?: { autoApply?: boolean }) => {
    let nextCfg = { ...localConfig, ...patch };
    if (patch.pickedImage !== undefined) setLocalPickedImage(patch.pickedImage);
    if (patch.customImage !== undefined) setLocalCustomImage(patch.customImage);
    if (patch.namespace !== undefined) setLocalNamespace(patch.namespace);
    if (patch.node !== undefined) setLocalNode(patch.node);
    if (patch.shell !== undefined) setLocalShell(patch.shell);
    if (patch.accessLevel !== undefined) setLocalAccessLevel(patch.accessLevel);
    if (patch.debugMode !== undefined) setLocalDebugMode(patch.debugMode);

    if (patch.pickedImage && patch.pickedImage !== 'custom' && patch.shell === undefined && localSettings) {
      const meta = localSettings.presets.find((p) => p.id === patch.pickedImage);
      if (meta?.defaultShell) {
        setLocalShell(meta.defaultShell);
        nextCfg = { ...nextCfg, shell: meta.defaultShell };
      }
    }

    const isConn = localSettings?.mode === 'connector';
    if (!isConn || !localActive) return;

    const shellOnly =
      patch.shell !== undefined &&
      patch.pickedImage === undefined &&
      patch.customImage === undefined &&
      patch.namespace === undefined &&
      patch.node === undefined &&
      patch.accessLevel === undefined &&
      patch.debugMode === undefined;

    if (shellOnly) {
      setLocalConnected(true);
      setLocalReconnectSeq((n) => n + 1);
      return;
    }

    if (options?.autoApply !== false) {
      const effPreset = nextCfg.pickedImage === 'custom' ? 'custom' : nextCfg.pickedImage || localDefaultPreset;
      const img = nextCfg.pickedImage === 'custom' ? nextCfg.customImage.trim() : effPreset;
      if (img) void startLocal(true, nextCfg);
    }
  };

  async function endLocal() {
    if (!localPath || busyRef.current) return;
    busyRef.current = true;
    setLocalBusy(true);
    setLocalError('');
    try {
      const last = await request<TerminalSession>(localPath, { method: 'DELETE' });
      if (alive.current) {
        setLocalSession(last);
        setLocalConnected(false);
        setLocalConfirm(false);
      }
    } catch (e) {
      if (alive.current) {
        setLocalError(errorMessage(e));
        setLocalConfirm(false);
      }
    } finally {
      busyRef.current = false;
      if (alive.current) setLocalBusy(false);
    }
  }

  const handleLocalWsStatus = useCallback((frame: TerminalStatusFrame) => {
    if (frame.code === 'IDLE_EXPIRED' || frame.code === 'SESSION_GONE') {
      setLocalSession((prev) => (prev ? { ...prev, status: 'expired', reason: frame.message || prev.reason } : prev));
      setLocalConnected(false);
      return;
    }
    if (frame.idleDeadline) {
      setLocalSession((prev) =>
        prev
          ? {
              ...prev,
              status: frame.status || prev.status,
              idleDeadline: frame.idleDeadline,
              idleDeadlineTs: frame.idleDeadlineTs,
            }
          : prev
      );
    }
  }, []);

  // --- Shared view state ---
  const [tab, setTab] = useState<SessionTab>('Console');
  const [hideManaged, setHideManaged] = useState(true);
  const [showTemplate, setShowTemplate] = useState(false);
  const [copiedManifest, setCopiedManifest] = useState(false);

  const settings = dock ? dock.settings : localSettings;
  const optionsLoading = dock ? dock.optionsLoading : localOptions.loading;
  const optionsError = dock ? dock.optionsError : localOptions.error;
  const config = dock ? dock.config : localConfig;
  const session = dock ? dock.session : localSession;
  const active = dock ? dock.active : localActive;
  const connected = dock ? dock.connected : localConnected;
  const busy = dock ? dock.busy : localBusy;
  const error = dock ? dock.error : localError;
  const confirm = dock ? dock.confirmEnd : localConfirm;
  const setConfirm = dock ? dock.setConfirmEnd : setLocalConfirm;
  const isConnector = settings?.mode === 'connector';

  const defaultPreset = settings?.presets.find((i) => i.available)?.id || '';
  const effectivePresetId = config.pickedImage === 'custom' ? 'custom' : config.pickedImage || defaultPreset;
  const targetNs = settings?.namespaces.includes(config.namespace)
    ? config.namespace
    : settings?.namespaces.includes('default')
    ? 'default'
    : settings?.namespaces[0] || '';
  const image = config.pickedImage === 'custom' ? config.customImage.trim() : effectivePresetId;
  const selectedPresetMeta = useMemo(
    () => settings?.presets.find((p) => p.id === effectivePresetId),
    [settings?.presets, effectivePresetId]
  );

  const remain = dock
    ? dock.remainSeconds
    : localSession?.idleDeadline
    ? Math.max(0, Math.ceil((Date.parse(localSession.idleDeadline) - localClock) / 1000))
    : null;

  const updateCfg = dock ? dock.updateConfig : updateLocalConfig;
  const launchPod = (forceNew = false) => (dock ? dock.start(forceNew) : startLocal(forceNew));
  const reconnectStream = () => {
    if (dock) dock.reconnect();
    else {
      setLocalConnected(true);
      setLocalReconnectSeq((n) => n + 1);
    }
  };

  const bannerLines = useMemo(() => buildTerminalBanner(session, config.shell), [session, config.shell]);
  const manifestYaml = useMemo(
    () => (session?.manifest ? stringify(stripManagedFields(session.manifest, hideManaged)) : ''),
    [session?.manifest, hideManaged]
  );

  // In connector mode users can change Node, Namespace, Image, RBAC, and Debug Mode on the go
  // even while a pod is starting or ready. Enrolled read-only mode keeps locks while active.
  const lockPodFields = busy || (!isConnector && active);

  return (
    <Stack spacing={2}>
      <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 1 }}>
        <Box>
          <Typography variant="h6" sx={{ fontWeight: 800, display: 'flex', alignItems: 'center', gap: 1 }}>
            <TerminalIcon sx={{ color: '#2563eb' }} /> Cluster Terminal
          </Typography>
          <Typography variant="body2" color="text.secondary">
            Launches an isolated pod inside the cluster for live <code>kubectl</code>, <code>helm</code>, and{' '}
            <code>k9s</code> diagnostics. Auto-expires after 5 minutes of inactivity and persists in the bottom dock across pages.
          </Typography>
        </Box>
        {settings?.manifestTemplateYaml && (
          <Button size="small" variant="text" onClick={() => setShowTemplate((v) => !v)}>
            {showTemplate ? 'Hide base manifest template' : 'View backend pod manifest template'}
          </Button>
        )}
      </Box>

      {showTemplate && settings?.manifestTemplateYaml && (
        <Box
          component="pre"
          sx={{
            m: 0,
            p: 2,
            borderRadius: 1.5,
            bgcolor: '#09090b',
            color: '#f1f5f9',
            fontSize: '0.78rem',
            maxHeight: '36vh',
            overflow: 'auto',
          }}
        >
          {settings.manifestTemplateYaml}
        </Box>
      )}

      {(busy || optionsLoading) && <LinearProgress aria-label="Preparing toolbox" />}
      {(error || optionsError) && <Alert severity="error">{error || optionsError}</Alert>}
      {settings && !settings.enabled && (
        <Alert severity="warning">
          {settings.reason || 'The cluster administrator has not enabled the toolbox.'}
        </Alert>
      )}

      {settings?.enabled && (
        <Paper variant="outlined" sx={{ p: 2, borderRadius: 2 }}>
          <Stack spacing={2}>
            <Stack direction="row" gap={1} flexWrap="wrap" alignItems="center">
              <Chip
                size="small"
                label={`Access: ${session?.accessLevel || (isConnector ? config.accessLevel : settings.accessLevel)}`}
                color={(session?.accessLevel || config.accessLevel) === 'admin' ? 'primary' : 'default'}
              />
              <Typography variant="caption">
                Namespace scope: {session?.namespace || targetNs || settings.hostingNamespace}
              </Typography>
              {session && (
                <Chip
                  size="small"
                  label={`Session: ${session.status}`}
                  color={
                    session.status === 'ready'
                      ? 'success'
                      : session.status === 'starting'
                      ? 'warning'
                      : isTerminalSessionEnded(session.status)
                      ? 'default'
                      : 'primary'
                  }
                />
              )}
              {active && remain != null && (
                <Chip
                  size="small"
                  label={
                    isConnector
                      ? `Idle timeout: ${formatIdleCountdown(remain)} (Idle time left: ${remain}s)`
                      : `Idle time left: ${remain}s`
                  }
                  color={remain <= 45 ? 'warning' : 'default'}
                />
              )}
              {isConnector && active && (
                <Typography variant="caption" color="text.secondary">
                  Change Node, Namespace, Image, RBAC, or Shell below at any time — updates apply immediately.
                </Typography>
              )}
            </Stack>

            <Stack direction={{ xs: 'column', sm: 'row' }} gap={1.5} flexWrap="wrap" alignItems="flex-start">
              <TextField
                select
                label="Node"
                size="small"
                sx={{ minWidth: 190 }}
                disabled={lockPodFields}
                value={config.node}
                onChange={(e) => updateCfg({ node: e.target.value })}
              >
                <MenuItem value="">Auto select</MenuItem>
                {settings.nodes.map((n) => (
                  <MenuItem key={n} value={n}>
                    {n}
                  </MenuItem>
                ))}
              </TextField>

              <TextField
                select
                label="Namespace"
                size="small"
                sx={{ minWidth: 155 }}
                disabled={lockPodFields}
                value={targetNs}
                onChange={(e) => updateCfg({ namespace: e.target.value })}
              >
                {settings.namespaces.map((n) => (
                  <MenuItem key={n} value={n}>
                    {n}
                  </MenuItem>
                ))}
              </TextField>

              <TextField
                select
                size="small"
                label="Image"
                sx={{ minWidth: 270 }}
                disabled={lockPodFields}
                value={config.pickedImage || defaultPreset}
                onChange={(e) =>
                  updateCfg(
                    { pickedImage: e.target.value },
                    { autoApply: e.target.value !== 'custom' }
                  )
                }
                helperText={selectedPresetMeta?.description}
              >
                <MenuItem value="custom">
                  Use custom image: Enter path for publicly available image
                </MenuItem>
                {settings.presets.map((i) => (
                  <MenuItem key={i.id} value={i.id} disabled={!i.available}>
                    <Box>
                      <Typography variant="body2" sx={{ fontWeight: 600 }}>
                        {i.label}
                        {!i.available ? ` (${i.reason || 'unavailable'})` : ''}
                      </Typography>
                      {i.description && (
                        <Typography variant="caption" color="text.secondary" sx={{ display: 'block' }}>
                          {i.description}
                        </Typography>
                      )}
                    </Box>
                  </MenuItem>
                ))}
              </TextField>

              {config.pickedImage === 'custom' && (
                <Stack direction="row" spacing={1} alignItems="flex-start">
                  <TextField
                    label="Public image path"
                    size="small"
                    sx={{ minWidth: 240 }}
                    disabled={lockPodFields}
                    placeholder="e.g. nicolaka/netshoot:latest"
                    value={config.customImage}
                    onChange={(e) => updateCfg({ customImage: e.target.value }, { autoApply: false })}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' && isConnector && active && config.customImage.trim()) {
                        void launchPod(true);
                      }
                    }}
                    helperText="Enter any publicly pullable Docker/OCI image"
                  />
                  {isConnector && active && (
                    <Button
                      variant="contained"
                      size="small"
                      disabled={busy || !config.customImage.trim()}
                      onClick={() => void launchPod(true)}
                      sx={{ mt: 0.5 }}
                    >
                      Apply image
                    </Button>
                  )}
                </Stack>
              )}

              {isConnector && (
                <>
                  <TextField
                    select
                    label="Shell"
                    size="small"
                    sx={{ minWidth: 100 }}
                    disabled={busy}
                    value={config.shell}
                    onChange={(e) => updateCfg({ shell: e.target.value as 'bash' | 'sh' })}
                  >
                    <MenuItem value="bash">bash</MenuItem>
                    <MenuItem value="sh">sh</MenuItem>
                  </TextField>

                  <TextField
                    select
                    label="Pod RBAC"
                    size="small"
                    sx={{ minWidth: 145 }}
                    disabled={lockPodFields}
                    value={config.accessLevel}
                    onChange={(e) => updateCfg({ accessLevel: e.target.value as 'admin' | 'read' })}
                  >
                    <MenuItem value="admin">Cluster Admin</MenuItem>
                    <MenuItem value="read">Read-Only (view)</MenuItem>
                  </TextField>

                  <FormControlLabel
                    control={
                      <Switch
                        checked={config.debugMode}
                        onChange={(e) => updateCfg({ debugMode: e.target.checked })}
                        disabled={lockPodFields}
                        size="small"
                      />
                    }
                    label="Debug Mode"
                    sx={{ pt: 0.5 }}
                  />
                </>
              )}
            </Stack>

            <Stack direction="row" gap={1} flexWrap="wrap" alignItems="center">
              {!active ? (
                <Button
                  variant="contained"
                  startIcon={<StartIcon />}
                  disabled={busy || !!session?.cleanupPending || ((!image || !targetNs) && !settings.activeSession)}
                  onClick={() => void launchPod(Boolean(session && isTerminalSessionEnded(session.status)))}
                >
                  {session ? 'Start a fresh session' : 'Start or reconnect'}
                </Button>
              ) : (
                <>
                  <Button
                    variant="outlined"
                    color="error"
                    startIcon={<StopIcon />}
                    disabled={busy}
                    onClick={() => setConfirm(true)}
                  >
                    End session
                  </Button>
                  <Button
                    variant="outlined"
                    startIcon={<ReconnectIcon />}
                    disabled={busy}
                    onClick={reconnectStream}
                  >
                    Reconnect
                  </Button>
                  {isConnector && (
                    <Button variant="text" disabled={busy} onClick={() => void launchPod(true)}>
                      Launch fresh pod
                    </Button>
                  )}
                  {dock && (
                    <Button
                      variant="text"
                      startIcon={dock.dockState === 'expanded' ? <MinimizeIcon /> : <ExpandIcon />}
                      onClick={() => dock.setDockState(dock.dockState === 'expanded' ? 'minimized' : 'expanded')}
                    >
                      {dock.dockState === 'expanded' ? 'Minimize drawer' : 'Expand bottom terminal'}
                    </Button>
                  )}
                </>
              )}
            </Stack>
          </Stack>
        </Paper>
      )}

      {session && (
        <Stack spacing={1.25}>
          <Typography variant="body2" color="text.secondary">
            {session.image} · namespace <strong>{session.namespace}</strong>
            {session.podName ? ` · pod ${session.podName}` : ''}
            {session.podUid ? ` · Pod UID ${session.podUid}` : ''}
          </Typography>

          {session.reason && (
            <Alert
              severity={
                session.status === 'failed' ? 'error' : session.status === 'expired' ? 'warning' : 'info'
              }
            >
              {session.reason}
            </Alert>
          )}

          {session.cleanupPending && (
            <Alert severity="warning">Access has ended. Pod cleanup is pending.</Alert>
          )}

          {isTerminalSessionEnded(session.status) ? (
            <Alert
              severity="info"
              action={
                <Button size="small" variant="outlined" onClick={() => void launchPod(true)} disabled={busy}>
                  Launch new pod
                </Button>
              }
            >
              This session is no longer active. Click Terminal or Launch new pod to start a fresh pod.
            </Alert>
          ) : (
            <>
              <Tabs value={tab} onChange={(_, v: SessionTab) => setTab(v)} aria-label="Toolbox diagnostics">
                {(['Console', 'Pod events', 'Pod manifest'] as const).map((t) => (
                  <Tab key={t} value={t} label={t} />
                ))}
              </Tabs>

              {/* When running inside App's TerminalDockProvider, the live TerminalSurface stays pinned inside GlobalTerminalDrawer */}
              {dock && tab === 'Console' && (
                <Alert
                  severity="info"
                  action={
                    <Button
                      size="small"
                      variant="outlined"
                      onClick={() =>
                        dock.setDockState(dock.dockState === 'expanded' ? 'minimized' : 'expanded')
                      }
                    >
                      {dock.dockState === 'expanded' ? 'Minimize dock' : 'Open terminal drawer'}
                    </Button>
                  }
                >
                  Interactive terminal is running in the persistent bottom workbench drawer — it stays active across
                  all pages until you end the session or the 5-minute idle timer expires.
                </Alert>
              )}

              {/* Standalone inline surface fallback for isolated tests without TerminalDockProvider */}
              {!dock && tab === 'Console' && localSession?.status === 'ready' && connected && isConnector && (
                <Stack direction="row" spacing={0.75} flexWrap="wrap" alignItems="center">
                  <Typography variant="caption" color="text.secondary" sx={{ fontWeight: 700 }}>
                    Quick run:
                  </Typography>
                  {TERMINAL_QUICK_COMMANDS.map((qc) => (
                    <Tooltip key={qc.label} title={`Run "${qc.cmd}" in terminal`}>
                      <Chip
                        size="small"
                        clickable
                        variant="outlined"
                        label={qc.label}
                        onClick={() =>
                          setLocalCommandQueue((prev) => ({ seq: (prev?.seq || 0) + 1, command: qc.cmd }))
                        }
                      />
                    </Tooltip>
                  ))}
                </Stack>
              )}

              {!dock && localPath && ['ready', 'disconnected'].includes(session.status) && connected && (
                <Box sx={{ display: tab === 'Console' ? 'block' : 'none' }}>
                  <TerminalSurface
                    key={`${session.id}-${config.shell}-${localReconnectSeq}`}
                    path={localPath}
                    shell={isConnector ? config.shell : undefined}
                    bannerLines={isConnector ? bannerLines : undefined}
                    commandQueue={localCommandQueue}
                    visible={tab === 'Console'}
                    onStatus={handleLocalWsStatus}
                    onDisconnect={(reason) => {
                      setLocalConnected(false);
                      if (reason) setLocalError(reason);
                    }}
                  />
                </Box>
              )}

              {!dock && tab === 'Console' && !connected && session.status !== 'starting' && (
                <Typography>Disconnected. Reconnect before expiry to reuse this pod.</Typography>
              )}

              {!dock && tab === 'Console' && session.status === 'starting' && (
                <Paper
                  variant="outlined"
                  sx={{ p: 2, bgcolor: '#09090b', color: '#f1f5f9', borderRadius: 1.5, fontFamily: 'monospace', fontSize: '0.85rem' }}
                >
                  <div>Selecting a node &gt; {session.node || 'Auto select'}</div>
                  <div>Creating pod ({session.podName || 'pending'})...</div>
                  <div>{session.reason || 'Waiting for container image pull and pod readiness. Check Pod events for live progress.'}</div>
                </Paper>
              )}

              {tab === 'Pod events' &&
                (session.events.length ? (
                  <TableContainer component={Paper} variant="outlined">
                    <Table size="small">
                      <TableHead>
                        <TableRow sx={{ bgcolor: '#f8fafc' }}>
                          <TableCell>Reason</TableCell>
                          <TableCell>Message</TableCell>
                          {session.events.some((e) => e.count != null) && <TableCell>Count</TableCell>}
                          {session.events.some((e) => e.lastSeen) && <TableCell>Last Seen</TableCell>}
                        </TableRow>
                      </TableHead>
                      <TableBody>
                        {session.events.map((e, i) => (
                          <TableRow key={i}>
                            <TableCell sx={{ fontWeight: 700 }}>{e.reason}</TableCell>
                            <TableCell>{e.message}</TableCell>
                            {session.events.some((ev) => ev.count != null) && <TableCell>{e.count ?? 1}</TableCell>}
                            {session.events.some((ev) => ev.lastSeen) && (
                              <TableCell>{e.lastSeen ? new Date(e.lastSeen).toLocaleString() : '—'}</TableCell>
                            )}
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                  </TableContainer>
                ) : (
                  <Typography>No pod events recorded yet.</Typography>
                ))}

              {tab === 'Pod manifest' &&
                (session.manifest ? (
                  <Stack spacing={1}>
                    <Stack direction="row" justifyContent="space-between" alignItems="center">
                      <FormControlLabel
                        control={
                          <Switch
                            checked={hideManaged}
                            onChange={(e) => setHideManaged(e.target.checked)}
                            size="small"
                          />
                        }
                        label="Hide Managed Fields"
                      />
                      <Button
                        size="small"
                        startIcon={<CopyIcon />}
                        onClick={() => {
                          void navigator.clipboard?.writeText(manifestYaml);
                          setCopiedManifest(true);
                          setTimeout(() => setCopiedManifest(false), 1800);
                        }}
                      >
                        {copiedManifest ? 'Copied' : 'Copy YAML'}
                      </Button>
                    </Stack>
                    <Box
                      component="pre"
                      sx={{
                        m: 0,
                        p: 2,
                        maxHeight: '52vh',
                        overflow: 'auto',
                        bgcolor: '#09090b',
                        color: '#f1f5f9',
                        borderRadius: 1.5,
                        fontSize: '0.82rem',
                      }}
                    >
                      {manifestYaml}
                    </Box>
                  </Stack>
                ) : (
                  <Typography>Manifest not available yet.</Typography>
                ))}
            </>
          )}
        </Stack>
      )}

      {!dock && (
        <ConfirmDeleteDialog
          open={confirm}
          loading={busy}
          title="End toolbox session?"
          confirmLabel="End session"
          description="This stops the terminal and deletes the temporary pod and RBAC bindings from your cluster."
          onCancel={() => setConfirm(false)}
          onConfirm={() => void endLocal()}
        />
      )}
    </Stack>
  );
}
