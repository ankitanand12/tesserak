import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { Chip } from '@mui/material';
import { ClusterTarget, errorMessage, request, workspacePath } from './api';
import { QueuedCommand, TerminalStatusFrame } from './TerminalSurface';

export interface ToolboxImage {
  id: string;
  label: string;
  description?: string;
  image: string;
  defaultShell?: 'bash' | 'sh';
  available: boolean;
  reason?: string;
}

export interface TerminalOptions {
  enabled: boolean;
  mode?: 'connector' | 'enrolled';
  reason?: string;
  presets: ToolboxImage[];
  namespaces: string[];
  nodes: string[];
  shells?: string[];
  accessLevel: string;
  idleSeconds?: number;
  hostingNamespace: string;
  manifestTemplateYaml?: string;
  activeSession: TerminalSession | null;
}

export interface TerminalSession {
  id: string;
  mode?: 'connector' | 'enrolled';
  status: string;
  image: string;
  namespace: string;
  node?: string | null;
  selectedNode?: string;
  podName?: string;
  shell?: 'bash' | 'sh';
  accessLevel?: string;
  debugMode?: boolean;
  idleSeconds?: number;
  idleDeadline?: string;
  idleDeadlineTs?: number;
  remainingSeconds?: number;
  reason?: string;
  podUid?: string;
  cleanupPending: boolean;
  events: Array<{ type?: string; reason: string; message: string; count?: number; lastSeen?: string }>;
  manifest?: Record<string, unknown>;
}

export interface TerminalLaunchConfig {
  pickedImage: string;
  customImage: string;
  namespace: string;
  node: string;
  shell: 'bash' | 'sh';
  accessLevel: 'admin' | 'read';
  debugMode: boolean;
}

export const TERMINAL_QUICK_COMMANDS = [
  { label: 'kubectl get po -A', cmd: 'kubectl get po -A' },
  { label: 'kubectl get nodes -o wide', cmd: 'kubectl get nodes -o wide' },
  { label: 'kubectl top nodes', cmd: 'kubectl top nodes' },
  { label: 'Recent warning events', cmd: 'kubectl get events -A --field-selector type=Warning --sort-by=.lastTimestamp' },
  { label: 'k9s', cmd: 'k9s' },
];

export type DockState = 'hidden' | 'minimized' | 'expanded';

export const isTerminalSessionEnded = (status: string) =>
  ['expired', 'ended', 'failed', 'closed'].includes(status);

export function formatIdleCountdown(seconds: number): string {
  const m = Math.floor(seconds / 60);
  const s = seconds % 60;
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

export interface IdleCountdownChipProps {
  status?: string;
  idleDeadline?: string;
  compact?: boolean;
  isConnector?: boolean;
  size?: 'small' | 'medium';
}

/** Leaf 1Hz countdown chip so idle timer ticks never re-render the app shell or xterm canvas. */
export const IdleCountdownChip: React.FC<IdleCountdownChipProps> = ({
  status,
  idleDeadline,
  compact = false,
  isConnector = true,
  size = 'small',
}) => {
  const [now, setNow] = useState(Date.now);
  const counting = status === 'ready' && Boolean(idleDeadline);

  useEffect(() => {
    if (!counting) return;
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [counting, idleDeadline]);

  if (status === 'starting') {
    return (
      <Chip
        size={size}
        color="warning"
        variant={compact ? 'filled' : 'outlined'}
        label={compact ? 'Starting pod · idle paused' : 'Provisioning pod · idle timer starts once ready'}
        sx={compact ? { height: 22, fontWeight: 700 } : undefined}
      />
    );
  }

  if (!counting || !idleDeadline) return null;

  const remain = Math.max(0, Math.ceil((Date.parse(idleDeadline) - now) / 1000));
  const countdown = formatIdleCountdown(remain);
  const label = compact
    ? `Idle ${countdown}`
    : isConnector
    ? `Idle timeout: ${countdown} (Idle time left: ${remain}s)`
    : `Idle time left: ${remain}s`;

  return (
    <Chip
      size={size}
      color={remain <= 45 ? 'warning' : 'default'}
      label={label}
      sx={
        compact
          ? {
              height: 22,
              bgcolor: remain <= 45 ? undefined : 'rgba(255,255,255,0.1)',
              color: '#e2e8f0',
              fontWeight: 700,
            }
          : undefined
      }
    />
  );
};

export function buildTerminalBanner(session: TerminalSession | undefined, shell: 'bash' | 'sh'): string[] {
  if (!session) return [];
  return [
    `\x1b[36mSelecting a node > ${session.node || session.selectedNode || 'Auto select'}\x1b[0m`,
    `\x1b[32mCreating pod (${session.podName || session.id}) > Succeeded\x1b[0m`,
    `\x1b[34mImage: ${session.image} · Namespace: ${session.namespace}\x1b[0m`,
    `\x1b[90mConnecting to pod terminal (${shell})... Session auto-expires after 5 minutes of inactivity.\x1b[0m`,
    '',
  ];
}

interface TerminalDockContextValue {
  cluster: ClusterTarget | null;
  base: string;
  root: string;
  settings: TerminalOptions | null;
  optionsLoading: boolean;
  optionsError: string;
  config: TerminalLaunchConfig;
  session: TerminalSession | undefined;
  active: boolean;
  connected: boolean;
  busy: boolean;
  error: string;
  confirmEnd: boolean;
  dockState: DockState;
  dockTall: boolean;
  reconnectSeq: number;
  commandQueue: QueuedCommand | null;
  workspaceUrl: string | null;
  bindWorkspace: (params: {
    cluster: ClusterTarget;
    base: string;
    namespace: string;
    initialNode: string;
    launchIntent: number;
    consumeIntent: () => void;
  }) => void;
  refreshOptions: (force?: boolean) => Promise<TerminalOptions | null>;
  updateConfig: (patch: Partial<TerminalLaunchConfig>, options?: { autoApply?: boolean }) => void;
  start: (forceNew?: boolean, overrideConfig?: TerminalLaunchConfig) => Promise<void>;
  reconnect: () => void;
  setConfirmEnd: (open: boolean) => void;
  endSession: () => Promise<void>;
  setDockState: (next: DockState) => void;
  dismissDock: () => void;
  setDockTall: React.Dispatch<React.SetStateAction<boolean>>;
  queueCommand: (cmd: string) => void;
  handleWsStatus: (frame: TerminalStatusFrame) => void;
  handleWsDisconnect: (reason?: string) => void;
  clearError: () => void;
}

const DEFAULT_CONFIG: TerminalLaunchConfig = {
  pickedImage: '',
  customImage: '',
  namespace: 'default',
  node: '',
  shell: 'bash',
  accessLevel: 'admin',
  debugMode: false,
};

const TerminalDockContext = createContext<TerminalDockContextValue | null>(null);

export const useTerminalDockOptional = () => useContext(TerminalDockContext);

export const TerminalDockProvider: React.FC<{
  userEmail: string;
  currentPathname?: string;
  children: React.ReactNode;
}> = ({ userEmail, currentPathname = '', children }) => {
  const [cluster, setCluster] = useState<ClusterTarget | null>(null);
  const [base, setBase] = useState('');
  const [settings, setSettings] = useState<TerminalOptions | null>(null);
  const [optionsLoading, setOptionsLoading] = useState(false);
  const [optionsError, setOptionsError] = useState('');
  const [config, setConfig] = useState<TerminalLaunchConfig>(DEFAULT_CONFIG);
  const [session, setSession] = useState<TerminalSession | undefined>(undefined);
  const [connected, setConnected] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [confirmEnd, setConfirmEnd] = useState(false);
  const [dockState, setDockState] = useState<DockState>('hidden');
  const [dockTall, setDockTall] = useState(false);
  const [reconnectSeq, setReconnectSeq] = useState(0);
  const [commandQueue, setCommandQueue] = useState<QueuedCommand | null>(null);

  const root = base ? `${base}/terminal` : '';
  const rootRef = useRef(root);
  const settingsRef = useRef<TerminalOptions | null>(settings);
  const configRef = useRef<TerminalLaunchConfig>(config);
  const sessionRef = useRef<TerminalSession | undefined>(session);
  const busyRef = useRef(false);
  const aliveRef = useRef(true);
  const prevPathRef = useRef(currentPathname);
  const prevUserRef = useRef(userEmail);
  const loadedBaseRef = useRef('');
  const lastIntentRef = useRef('');
  const pathnameRef = useRef(currentPathname);
  pathnameRef.current = currentPathname;

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);

  // Reset dock cleanly ONLY when the signed-in user actually changes (never on initial mount)
  useEffect(() => {
    if (prevUserRef.current === userEmail) return;
    prevUserRef.current = userEmail;
    loadedBaseRef.current = '';
    lastIntentRef.current = '';
    rootRef.current = '';
    settingsRef.current = null;
    sessionRef.current = undefined;
    configRef.current = DEFAULT_CONFIG;
    setCluster(null);
    setBase('');
    setSettings(null);
    setSession(undefined);
    setConfig(DEFAULT_CONFIG);
    setConnected(false);
    setDockState('hidden');
    setConfirmEnd(false);
    setError('');
  }, [userEmail]);

  const active = Boolean(session && !isTerminalSessionEnded(session.status));
  const polling = active || Boolean(session?.cleanupPending);
  const path = session && root ? `${root}/sessions/${encodeURIComponent(session.id)}` : '';

  // Auto-minimize when leaving a /terminal route while keeping the live session & WS open;
  // auto-expand when navigating back into that cluster's /terminal route.
  useEffect(() => {
    const prev = prevPathRef.current;
    const curr = currentPathname;
    prevPathRef.current = curr;
    if (!curr || prev === curr) return;

    const wasTerminal = prev.endsWith('/terminal');
    const isTerminal = curr.endsWith('/terminal');
    if (wasTerminal && !isTerminal && sessionRef.current) {
      if (isTerminalSessionEnded(sessionRef.current.status)) {
        setDockState('hidden');
      } else {
        setDockState((d) => (d === 'expanded' ? 'minimized' : d));
      }
    } else if (isTerminal && sessionRef.current && !isTerminalSessionEnded(sessionRef.current.status)) {
      if (cluster && curr === workspacePath(cluster, 'terminal')) {
        setDockState('expanded');
      }
    }
  }, [currentPathname, cluster]);

  const refreshOptions = useCallback(async (force = false): Promise<TerminalOptions | null> => {
    const currentRoot = rootRef.current;
    if (!currentRoot) return null;
    setOptionsLoading(true);
    setOptionsError('');
    try {
      const url = `${currentRoot}/options${force ? '?refresh=true' : ''}`;
      let opts: TerminalOptions;
      try {
        opts = await request<TerminalOptions>(url);
      } catch (firstErr) {
        const msg = errorMessage(firstErr);
        const transient =
          firstErr instanceof TypeError ||
          /failed to fetch|networkerror|load failed|502|503|504|gateway|timed out/i.test(msg);
        if (!transient) throw firstErr;
        await new Promise((r) => setTimeout(r, 450));
        if (!aliveRef.current || rootRef.current !== currentRoot) return null;
        opts = await request<TerminalOptions>(url);
      }
      if (!aliveRef.current || rootRef.current !== currentRoot) return null;
      settingsRef.current = opts;
      setSettings(opts);
      if (opts.activeSession && !isTerminalSessionEnded(opts.activeSession.status)) {
        const nextSess =
          sessionRef.current && sessionRef.current.id === opts.activeSession.id
            ? sessionRef.current
            : opts.activeSession;
        sessionRef.current = nextSess;
        setSession(nextSess);
        setConnected(true);
        setDockState((prev) => (prev === 'hidden' ? 'minimized' : prev));
        if (opts.activeSession.shell) {
          configRef.current = { ...configRef.current, shell: opts.activeSession.shell };
          setConfig(configRef.current);
        }
      }
      return opts;
    } catch (e) {
      if (aliveRef.current && rootRef.current === currentRoot) {
        setOptionsError(errorMessage(e));
      }
      return null;
    } finally {
      if (aliveRef.current) setOptionsLoading(false);
    }
  }, []);

  const resolveLaunchParams = useCallback(
    (opts: TerminalOptions, cfg: TerminalLaunchConfig) => {
      const defaultPreset = opts.presets.find((i) => i.available)?.id || '';
      const effectivePreset = cfg.pickedImage === 'custom' ? 'custom' : cfg.pickedImage || defaultPreset;
      const targetNs = opts.namespaces.includes(cfg.namespace)
        ? cfg.namespace
        : opts.namespaces.includes('default')
        ? 'default'
        : opts.namespaces[0] || '';
      const imageVal = cfg.pickedImage === 'custom' ? cfg.customImage.trim() : effectivePreset;
      const presetMeta = opts.presets.find((p) => p.id === effectivePreset);
      const effectiveShell = cfg.shell || presetMeta?.defaultShell || 'bash';
      return { effectivePreset, targetNs, imageVal, effectiveShell };
    },
    []
  );

  const start = useCallback(
    async (forceNew = false, overrideConfig?: TerminalLaunchConfig) => {
      const opts = settingsRef.current;
      const currentRoot = rootRef.current;
      const currentSession = sessionRef.current;
      const cfg = overrideConfig || configRef.current;
      if (!opts?.enabled || !currentRoot || busyRef.current) return;
      if (!forceNew && currentSession?.cleanupPending) return;

      if (!forceNew && !currentSession && opts.activeSession && !isTerminalSessionEnded(opts.activeSession.status)) {
        setSession(opts.activeSession);
        if (opts.activeSession.shell) {
          setConfig((prev) => ({ ...prev, shell: opts.activeSession?.shell || prev.shell }));
        }
        setConnected(true);
        setDockState('expanded');
        return;
      }

      const { targetNs, imageVal, effectiveShell } = resolveLaunchParams(opts, cfg);
      if (!imageVal || !targetNs) return;

      busyRef.current = true;
      setBusy(true);
      setError('');
      try {
        const isConn = opts.mode === 'connector';
        const body: Record<string, unknown> = {
          ...(cfg.pickedImage === 'custom' ? { image: imageVal } : { preset: imageVal }),
          namespace: targetNs,
          ...(cfg.node ? { node: cfg.node } : {}),
        };
        if (isConn) {
          body.shell = effectiveShell;
          body.accessLevel = cfg.accessLevel;
          if (cfg.debugMode) body.debugMode = true;
          if (forceNew) body.forceNew = true;
        }
        const next = await request<TerminalSession>(`${currentRoot}/sessions`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        if (!aliveRef.current || rootRef.current !== currentRoot) return;
        sessionRef.current = next;
        setSession(next);
        setConnected(true);
        setDockState('expanded');
        setReconnectSeq((n) => n + 1);
      } catch (e) {
        if (aliveRef.current) setError(errorMessage(e));
      } finally {
        busyRef.current = false;
        if (aliveRef.current) setBusy(false);
      }
    },
    [resolveLaunchParams]
  );

  const updateConfig = useCallback(
    (patch: Partial<TerminalLaunchConfig>, options?: { autoApply?: boolean }) => {
      const prevCfg = configRef.current;
      const opts = settingsRef.current;
      let nextCfg: TerminalLaunchConfig = { ...prevCfg, ...patch };
      if (patch.pickedImage !== undefined && patch.pickedImage !== 'custom' && patch.shell === undefined && opts) {
        const meta = opts.presets.find((p) => p.id === patch.pickedImage);
        if (meta?.defaultShell) {
          nextCfg = { ...nextCfg, shell: meta.defaultShell };
        }
      }
      configRef.current = nextCfg;
      setConfig(nextCfg);

      const isConn = opts?.mode === 'connector';
      const isLive = Boolean(sessionRef.current && !isTerminalSessionEnded(sessionRef.current.status));
      if (!isConn || !isLive) return;

      const shellOnlyChange =
        patch.shell !== undefined &&
        patch.pickedImage === undefined &&
        patch.customImage === undefined &&
        patch.namespace === undefined &&
        patch.node === undefined &&
        patch.accessLevel === undefined &&
        patch.debugMode === undefined;

      if (shellOnlyChange) {
        setConnected(true);
        setReconnectSeq((n) => n + 1);
        return;
      }

      if (options?.autoApply !== false) {
        const { imageVal } = resolveLaunchParams(opts, nextCfg);
        if (imageVal) {
          void start(true, nextCfg);
        }
      }
    },
    [resolveLaunchParams, start]
  );

  const bindWorkspace = useCallback(
    ({
      cluster: nextCluster,
      base: nextBase,
      namespace: nsHint,
      initialNode,
      launchIntent,
      consumeIntent,
    }: {
      cluster: ClusterTarget;
      base: string;
      namespace: string;
      initialNode: string;
      launchIntent: number;
      consumeIntent: () => void;
    }) => {
      const nextRoot = `${nextBase}/terminal`;
      const baseChanged = loadedBaseRef.current !== nextBase;
      if (baseChanged) {
        loadedBaseRef.current = nextBase;
        rootRef.current = nextRoot;
        settingsRef.current = null;
        sessionRef.current = undefined;
        const initCfg = {
          ...configRef.current,
          namespace: nsHint || configRef.current.namespace || 'default',
          node: initialNode || '',
        };
        configRef.current = initCfg;
        setCluster(nextCluster);
        setBase(nextBase);
        setSettings(null);
        setSession(undefined);
        setConnected(false);
        setError('');
        setConfig(initCfg);
        void refreshOptions(false).then((opts) => {
          if (!opts || !aliveRef.current || rootRef.current !== nextRoot) return;
          if (opts.enabled && launchIntent > 0) {
            const intentSig = `${nextBase}:${launchIntent}`;
            if (lastIntentRef.current !== intentSig) {
              lastIntentRef.current = intentSig;
              consumeIntent();
              if (!sessionRef.current || isTerminalSessionEnded(sessionRef.current.status)) {
                void start(Boolean(sessionRef.current && isTerminalSessionEnded(sessionRef.current.status)));
              } else {
                setConnected(true);
                setDockState('expanded');
              }
            }
          }
        });
        return;
      }

      if (initialNode && initialNode !== configRef.current.node) {
        configRef.current = { ...configRef.current, node: initialNode };
        setConfig(configRef.current);
      }
      if (nsHint && nsHint !== configRef.current.namespace && !sessionRef.current) {
        configRef.current = { ...configRef.current, namespace: nsHint };
        setConfig(configRef.current);
      }

      if (launchIntent > 0) {
        const intentSig = `${nextBase}:${launchIntent}`;
        if (lastIntentRef.current !== intentSig && settingsRef.current) {
          lastIntentRef.current = intentSig;
          consumeIntent();
          if (settingsRef.current.enabled) {
            const cur = sessionRef.current;
            if (!cur || isTerminalSessionEnded(cur.status)) {
              void start(Boolean(cur && isTerminalSessionEnded(cur.status)));
            } else {
              setConnected(true);
              setDockState('expanded');
            }
          }
        }
      }
    },
    [refreshOptions, start]
  );

  // Poll session status while starting/ready so idle expiry & container events sync everywhere
  useEffect(() => {
    if (!path || !polling) return;
    const abort = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let pollFailures = 0;
    const update = async () => {
      try {
        const next = await request<TerminalSession>(path, { signal: abort.signal });
        if (!abort.signal.aborted) {
          pollFailures = 0;
          setError((prev) => (prev.startsWith('Terminal status sync') ? '' : prev));
          sessionRef.current = next;
          setSession(next);
          if (isTerminalSessionEnded(next.status)) {
            setConnected(false);
          }
        }
      } catch (e) {
        if (!abort.signal.aborted) {
          const msg = errorMessage(e);
          if (/^(?:404|410)\b|(?:not found|gone)/i.test(msg)) {
            setSession((prev) => {
              const ended = prev ? { ...prev, status: 'ended', reason: msg } : prev;
              sessionRef.current = ended;
              return ended;
            });
            setConnected(false);
            return;
          }
          pollFailures += 1;
          if (pollFailures >= 3) {
            setError(`Terminal status sync interrupted (${msg}). Retrying automatically...`);
          }
        }
      }
      if (!abort.signal.aborted) timer = setTimeout(update, 2500);
    };
    timer = setTimeout(update, 1200);
    return () => {
      abort.abort();
      clearTimeout(timer);
    };
  }, [path, polling]);

  const endSession = useCallback(async () => {
    if (!path || busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
    setError('');
    try {
      const last = await request<TerminalSession>(path, { method: 'DELETE' });
      if (aliveRef.current) {
        sessionRef.current = last;
        setSession(last);
        setConnected(false);
        setConfirmEnd(false);
        setDockState('hidden');
      }
    } catch (e) {
      if (aliveRef.current) {
        setError(errorMessage(e));
        setConfirmEnd(false);
      }
    } finally {
      busyRef.current = false;
      if (aliveRef.current) setBusy(false);
    }
  }, [path]);

  const reconnect = useCallback(() => {
    setConnected(true);
    setReconnectSeq((n) => n + 1);
    setDockState('expanded');
  }, []);

  const handleWsStatus = useCallback((frame: TerminalStatusFrame) => {
    if (frame.code === 'SHELL_EXITED' || frame.status === 'exited') {
      setError('');
      setSession((prev) => {
        const next = prev
          ? { ...prev, status: 'ended', reason: frame.message || 'Shell exited cleanly.' }
          : prev;
        sessionRef.current = next;
        return next;
      });
      setConnected(false);
      return;
    }
    if (frame.code === 'IDLE_EXPIRED' || frame.code === 'SESSION_GONE') {
      setSession((prev) => {
        const next = prev ? { ...prev, status: 'expired', reason: frame.message || prev.reason } : prev;
        sessionRef.current = next;
        return next;
      });
      setConnected(false);
      return;
    }
    if (frame.idleDeadline) {
      setSession((prev) => {
        const next = prev
          ? {
              ...prev,
              status: frame.status || prev.status,
              idleDeadline: frame.idleDeadline,
              idleDeadlineTs: frame.idleDeadlineTs,
            }
          : prev;
        sessionRef.current = next;
        return next;
      });
    }
  }, []);

  const handleWsDisconnect = useCallback((reason?: string) => {
    setConnected(false);
    if (reason) setError(reason);
  }, []);

  const queueCommand = useCallback((command: string) => {
    setCommandQueue((prev) => ({ seq: (prev?.seq || 0) + 1, command }));
  }, []);

  const dismissDock = useCallback(() => setDockState('hidden'), []);
  const clearError = useCallback(() => setError(''), []);

  const workspaceUrl = useMemo(
    () => (cluster ? workspacePath(cluster, 'terminal') : null),
    [cluster]
  );

  const value = useMemo<TerminalDockContextValue>(
    () => ({
      cluster,
      base,
      root,
      settings,
      optionsLoading,
      optionsError,
      config,
      session,
      active,
      connected,
      busy,
      error,
      confirmEnd,
      dockState,
      dockTall,
      reconnectSeq,
      commandQueue,
      workspaceUrl,
      bindWorkspace,
      refreshOptions,
      updateConfig,
      start,
      reconnect,
      setConfirmEnd,
      endSession,
      setDockState,
      dismissDock,
      setDockTall,
      queueCommand,
      handleWsStatus,
      handleWsDisconnect,
      clearError,
    }),
    [
      cluster,
      base,
      root,
      settings,
      optionsLoading,
      optionsError,
      config,
      session,
      active,
      connected,
      busy,
      error,
      confirmEnd,
      dockState,
      dockTall,
      reconnectSeq,
      commandQueue,
      workspaceUrl,
      bindWorkspace,
      refreshOptions,
      updateConfig,
      start,
      reconnect,
      endSession,
      dismissDock,
      queueCommand,
      handleWsStatus,
      handleWsDisconnect,
      clearError,
    ]
  );

  return <TerminalDockContext.Provider value={value}>{children}</TerminalDockContext.Provider>;
};
