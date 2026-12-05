import React, { lazy, Suspense, useMemo, useState } from 'react';
import {
  Alert,
  Box,
  Button,
  Chip,
  IconButton,
  LinearProgress,
  MenuItem,
  Paper,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from '@mui/material';
import {
  Close as CloseIcon,
  KeyboardArrowDown as MinimizeIcon,
  KeyboardArrowUp as ExpandIcon,
  OpenInFull as TallIcon,
  CloseFullscreen as CompactIcon,
  OpenInNew as OpenTabIcon,
  PlayArrow as RelaunchIcon,
  Refresh as ReconnectIcon,
  Stop as StopIcon,
  Terminal as TerminalIcon,
  Tune as ConfigIcon,
} from '@mui/icons-material';
import { ConfirmDeleteDialog } from '../ConfirmDeleteDialog';
import {
  TERMINAL_QUICK_COMMANDS,
  buildTerminalBanner,
  IdleCountdownChip,
  isTerminalSessionEnded,
  useTerminalDockOptional,
} from './TerminalDockContext';

const TerminalSurface = lazy(() => import('./TerminalSurface'));

export default function GlobalTerminalDrawer({
  currentPathname = '',
  onNavigate,
  sidebarWidthPx = 0,
  miniWidthPx = 0,
}: {
  currentPathname?: string;
  onNavigate?: (path: string) => void;
  sidebarWidthPx?: number;
  miniWidthPx?: number;
}) {
  const dock = useTerminalDockOptional();
  const [showQuickConfig, setShowQuickConfig] = useState(false);

  const session = dock?.session;
  const cluster = dock?.cluster;
  const settings = dock?.settings;
  const config = dock?.config;
  const path = session && dock?.root ? `${dock.root}/sessions/${encodeURIComponent(session.id)}` : '';
  const isConnector = settings?.mode === 'connector';

  const bannerLines = useMemo(
    () => buildTerminalBanner(session, config?.shell || 'bash'),
    [session, config?.shell]
  );

  if (!dock || !session || dock.dockState === 'hidden') {
    return null;
  }

  const expanded = dock.dockState === 'expanded';
  const sessionEnded = isTerminalSessionEnded(session.status);
  const onTerminalRoute = Boolean(dock.workspaceUrl && currentPathname === dock.workspaceUrl);
  const defaultPreset = settings?.presets.find((i) => i.available)?.id || '';
  const selectedPreset = config?.pickedImage || defaultPreset;

  return (
    <Box
      component="section"
      aria-label="Persistent cluster terminal dock"
      sx={{
        position: 'fixed',
        bottom: 0,
        right: 0,
        left: { xs: miniWidthPx ? `${miniWidthPx}px` : 0, md: sidebarWidthPx ? `${sidebarWidthPx}px` : 0 },
        zIndex: (theme) => theme.zIndex.drawer + 1,
        bgcolor: '#09090b',
        color: '#f8fafc',
        borderTop: '2px solid #2563eb',
        boxShadow: '0 -12px 32px rgba(9, 9, 11, 0.36)',
        transition: 'left 225ms cubic-bezier(0.4, 0, 0.6, 1)',
      }}
    >
      {/* Persistent VS Code / IDE-style Status & Control Bar */}
      <Box
        sx={{
          px: 2,
          py: 0.75,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 1,
          flexWrap: 'wrap',
          borderBottom: expanded ? '1px solid rgba(255,255,255,0.12)' : 'none',
        }}
      >
        <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap" sx={{ minWidth: 0 }}>
          <TerminalIcon sx={{ fontSize: 18, color: '#60a5fa' }} />
          <Typography variant="subtitle2" sx={{ fontWeight: 700, color: '#ffffff' }}>
            {cluster?.name || 'Cluster'} Terminal
          </Typography>
          <Chip
            size="small"
            label={session.status}
            color={
              session.status === 'ready'
                ? 'success'
                : session.status === 'starting'
                ? 'warning'
                : sessionEnded
                ? 'default'
                : 'primary'
            }
            sx={{ height: 22, fontWeight: 700 }}
          />
          {session.podName && (
            <Typography variant="caption" sx={{ color: '#94a3b8', display: { xs: 'none', sm: 'inline' } }}>
              {session.podName} ({session.namespace})
            </Typography>
          )}
          <Typography variant="caption" sx={{ color: '#64748b', display: { xs: 'none', md: 'inline' } }}>
            {session.image}
          </Typography>
          {dock.active && (
            <IdleCountdownChip status={session.status} idleDeadline={session.idleDeadline} compact />
          )}
        </Stack>

        <Stack direction="row" spacing={0.5} alignItems="center" flexWrap="wrap">
          {expanded && isConnector && settings?.enabled && (
            <Tooltip title="Toggle quick pod/shell switchers">
              <Button
                size="small"
                variant={showQuickConfig ? 'contained' : 'text'}
                startIcon={<ConfigIcon />}
                onClick={() => setShowQuickConfig((v) => !v)}
                sx={{ color: showQuickConfig ? '#ffffff' : '#93c5fd', minWidth: 'auto', px: 1 }}
              >
                Switch Config
              </Button>
            </Tooltip>
          )}
          {!onTerminalRoute && dock.workspaceUrl && onNavigate && (
            <Button
              size="small"
              variant="text"
              startIcon={<OpenTabIcon />}
              onClick={() => onNavigate(dock.workspaceUrl!)}
              sx={{ color: '#93c5fd', px: 1 }}
            >
              Open Tab
            </Button>
          )}
          {dock.active ? (
            <>
              {expanded && (
                <Tooltip title="Reconnect stream">
                  <IconButton size="small" onClick={dock.reconnect} disabled={dock.busy} sx={{ color: '#cbd5e1' }}>
                    <ReconnectIcon fontSize="small" />
                  </IconButton>
                </Tooltip>
              )}
              <Button
                size="small"
                variant="outlined"
                color="error"
                startIcon={<StopIcon />}
                disabled={dock.busy}
                onClick={() => dock.setConfirmEnd(true)}
                sx={{ py: 0.2, px: 1, fontSize: '0.75rem' }}
              >
                End
              </Button>
            </>
          ) : (
            <Button
              size="small"
              variant="contained"
              startIcon={<RelaunchIcon />}
              disabled={dock.busy || !settings?.enabled}
              onClick={() => void dock.start(true)}
              sx={{ py: 0.25, px: 1.25, fontSize: '0.75rem' }}
            >
              Launch new pod
            </Button>
          )}
          {expanded && (
            <Tooltip title={dock.dockTall ? 'Compact height' : 'Taller panel'}>
              <IconButton
                size="small"
                aria-label={dock.dockTall ? 'Compact terminal panel' : 'Maximize terminal panel height'}
                onClick={() => dock.setDockTall((v) => !v)}
                sx={{ color: '#cbd5e1' }}
              >
                {dock.dockTall ? <CompactIcon fontSize="small" /> : <TallIcon fontSize="small" />}
              </IconButton>
            </Tooltip>
          )}
          <Tooltip title={expanded ? 'Minimize terminal panel (stays active)' : 'Expand terminal panel'}>
            <IconButton
              size="small"
              aria-label={expanded ? 'Minimize terminal drawer' : 'Expand terminal drawer'}
              onClick={() => dock.setDockState(expanded ? 'minimized' : 'expanded')}
              sx={{ color: '#ffffff' }}
            >
              {expanded ? <MinimizeIcon fontSize="small" /> : <ExpandIcon fontSize="small" />}
            </IconButton>
          </Tooltip>
          {sessionEnded && (
            <Tooltip title="Dismiss terminal bar">
              <IconButton
                size="small"
                aria-label="Close terminal dock"
                onClick={dock.dismissDock}
                sx={{ color: '#94a3b8' }}
              >
                <CloseIcon fontSize="small" />
              </IconButton>
            </Tooltip>
          )}
        </Stack>
      </Box>

      {/* Expandable On-the-Go Quick Switcher inside Bottom Drawer */}
      {expanded && showQuickConfig && isConnector && settings?.enabled && config && (
        <Box sx={{ px: 2, py: 1, bgcolor: '#111827', borderBottom: '1px solid rgba(255,255,255,0.1)' }}>
          <Stack direction={{ xs: 'column', sm: 'row' }} spacing={1} alignItems="center" flexWrap="wrap">
            <TextField
              select
              size="small"
              label="Node"
              disabled={dock.busy}
              value={config.node}
              onChange={(e) => dock.updateConfig({ node: e.target.value })}
              InputLabelProps={{ shrink: true }}
              SelectProps={{
                displayEmpty: true,
                renderValue: (v) => (v ? String(v) : 'Auto select'),
              }}
              sx={{
                minWidth: 165,
                '& .MuiInputBase-root': { color: '#f8fafc', bgcolor: '#09090b' },
                '& .MuiInputLabel-root': { color: '#94a3b8' },
              }}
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
              size="small"
              label="Namespace"
              disabled={dock.busy}
              value={config.namespace}
              onChange={(e) => dock.updateConfig({ namespace: e.target.value })}
              sx={{
                minWidth: 140,
                '& .MuiInputBase-root': { color: '#f8fafc', bgcolor: '#09090b' },
                '& .MuiInputLabel-root': { color: '#94a3b8' },
              }}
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
              disabled={dock.busy}
              value={selectedPreset}
              onChange={(e) =>
                dock.updateConfig(
                  { pickedImage: e.target.value },
                  { autoApply: e.target.value !== 'custom' }
                )
              }
              sx={{
                minWidth: 210,
                '& .MuiInputBase-root': { color: '#f8fafc', bgcolor: '#09090b' },
                '& .MuiInputLabel-root': { color: '#94a3b8' },
              }}
            >
              <MenuItem value="custom">Custom public image...</MenuItem>
              {settings.presets.map((p) => (
                <MenuItem key={p.id} value={p.id} disabled={!p.available}>
                  {p.label}
                </MenuItem>
              ))}
            </TextField>
            {config.pickedImage === 'custom' && (
              <>
                <TextField
                  size="small"
                  label="Public image"
                  placeholder="nicolaka/netshoot:latest"
                  value={config.customImage}
                  onChange={(e) => dock.updateConfig({ customImage: e.target.value }, { autoApply: false })}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' && config.customImage.trim()) {
                      void dock.start(true);
                    }
                  }}
                  sx={{
                    minWidth: 210,
                    '& .MuiInputBase-root': { color: '#f8fafc', bgcolor: '#09090b' },
                    '& .MuiInputLabel-root': { color: '#94a3b8' },
                  }}
                />
                <Button
                  size="small"
                  variant="contained"
                  disabled={dock.busy || !config.customImage.trim()}
                  onClick={() => void dock.start(true)}
                >
                  Apply image
                </Button>
              </>
            )}
            <TextField
              select
              size="small"
              label="Shell"
              disabled={dock.busy}
              value={config.shell}
              onChange={(e) => dock.updateConfig({ shell: e.target.value as 'bash' | 'sh' })}
              sx={{
                minWidth: 95,
                '& .MuiInputBase-root': { color: '#f8fafc', bgcolor: '#09090b' },
                '& .MuiInputLabel-root': { color: '#94a3b8' },
              }}
            >
              <MenuItem value="bash">bash</MenuItem>
              <MenuItem value="sh">sh</MenuItem>
            </TextField>
          </Stack>
        </Box>
      )}

      {expanded && dock.busy && <LinearProgress aria-label="Updating terminal pod" />}
      {expanded && dock.error && (
        <Alert severity="error" onClose={dock.clearError} sx={{ borderRadius: 0 }}>
          {dock.error}
        </Alert>
      )}

      {/* Quick Run Chips while active & ready */}
      {expanded && session.status === 'ready' && dock.connected && isConnector && (
        <Box sx={{ px: 2, py: 0.75, borderBottom: '1px solid rgba(255,255,255,0.08)', bgcolor: '#0f172a' }}>
          <Stack direction="row" spacing={0.75} flexWrap="wrap" alignItems="center">
            <Typography variant="caption" sx={{ color: '#94a3b8', fontWeight: 700 }}>
              Quick run:
            </Typography>
            {TERMINAL_QUICK_COMMANDS.map((qc) => (
              <Chip
                key={qc.label}
                size="small"
                clickable
                variant="outlined"
                label={qc.label}
                onClick={() => dock.queueCommand(qc.cmd)}
                sx={{ color: '#e2e8f0', borderColor: 'rgba(96,165,250,0.4)', height: 24 }}
              />
            ))}
          </Stack>
        </Box>
      )}

      {/* Persistent Terminal Surface: kept mounted in DOM so navigating across routes never drops WebSocket/scrollback */}
      {path && ['ready', 'disconnected'].includes(session.status) && dock.connected && (
        <Box
          aria-hidden={!expanded}
          sx={{
            height: expanded ? (dock.dockTall ? 'calc(48vh + 16px)' : '316px') : 0,
            overflow: 'hidden',
            visibility: expanded ? 'visible' : 'hidden',
            p: expanded ? 1 : 0,
            transition: 'height 160ms ease',
          }}
        >
          <Suspense fallback={<LinearProgress aria-label="Loading terminal emulator" />}>
            <TerminalSurface
              key={`${session.id}-${config?.shell || 'bash'}-${dock.reconnectSeq}`}
              path={path}
              shell={isConnector ? config?.shell : undefined}
              bannerLines={isConnector ? bannerLines : undefined}
              commandQueue={dock.commandQueue}
              visible={expanded}
              height={dock.dockTall ? '48vh' : '300px'}
              onStatus={dock.handleWsStatus}
              onDisconnect={dock.handleWsDisconnect}
            />
          </Suspense>
        </Box>
      )}

      {expanded && session.status === 'starting' && (
        <Box sx={{ p: 2, fontFamily: 'monospace', fontSize: '0.84rem', color: '#e2e8f0' }}>
          <div>Selecting a node &gt; {session.node || 'Auto select'}</div>
          <div>Creating pod ({session.podName || 'pending'})...</div>
          <div>
            {session.reason ||
              'Waiting for container image pull and pod readiness. You can still change Node, Namespace, or Image above.'}
          </div>
        </Box>
      )}

      {expanded && !dock.connected && !sessionEnded && session.status !== 'starting' && (
        <Box sx={{ p: 2 }}>
          <Typography variant="body2" sx={{ color: '#cbd5e1' }}>
            Disconnected. Click Reconnect before expiry to reuse this pod.
          </Typography>
        </Box>
      )}

      {expanded && sessionEnded && (
        <Box sx={{ p: 1.5 }}>
          <Paper variant="outlined" sx={{ p: 1.5, bgcolor: '#18181b', borderColor: 'rgba(255,255,255,0.14)', color: '#e2e8f0' }}>
            <Typography variant="body2">
              {session.reason || 'This terminal session has ended or expired after 5 minutes of inactivity.'}
            </Typography>
          </Paper>
        </Box>
      )}

      <ConfirmDeleteDialog
        open={dock.confirmEnd}
        loading={dock.busy}
        title="End toolbox session?"
        confirmLabel="End session"
        description="This stops the terminal and deletes the temporary pod and RBAC bindings from your cluster."
        onCancel={() => dock.setConfirmEnd(false)}
        onConfirm={() => void dock.endSession()}
      />
    </Box>
  );
}
