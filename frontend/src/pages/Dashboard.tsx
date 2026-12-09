import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  Chip,
  CircularProgress,
  Divider,
  Grid,
  Typography,
} from '@mui/material';
import {
  AccountTree as PipelineIcon,
  Add as AddIcon,
  ArrowForward as ArrowForwardIcon,
  Cable as CableIcon,
  CheckCircle as CheckCircleIcon,
  CloudQueue as CloudQueueIcon,
  ErrorOutline as ErrorOutlineIcon,
  GppGood as GuardrailIcon,
  InfoOutlined as InfoOutlinedIcon,
  NotificationsActive as AlertIcon,
  PlayArrow as PlayArrowIcon,
  Refresh as RefreshIcon,
  RocketLaunch as RocketLaunchIcon,
  Storage as StorageIcon,
  Terminal as TerminalIcon,
  WarningAmber as WarningAmberIcon,
} from '@mui/icons-material';
import { useNavigate } from 'react-router-dom';
import { useTesserakAuth } from '../auth/AuthContext';
import ClusterHealth from '../components/ClusterHealth';
import ClusterListManager from '../components/ClusterListManager';
import type { ClusterListHelpers } from '../components/ClusterListManager';
import { Perspective3DCard } from '../components/Perspective3DCard';
import type {
  PlatformAlert,
  PlatformAlertSeverity,
  PlatformOverview,
  RecentDeploymentItem,
} from '../types/platform';
import type { Cluster } from '../types/cluster';
import { formatRelativeTime } from '../utils/dateUtils';
import { apiUrl } from '../config/api';
import { fetchWithSwr, invalidateSwrCache, readSwrCache } from '../utils/swrCache';

// Cobalt system tokens (frontend/src/styles/tokens.css is the source of truth)
const cobalt = {
  paper: '#f8fbfe',
  paper2: '#eff3f8',
  paper3: '#e3e8ef',
  ink: '#111825',
  ink2: '#363e49',
  muted: '#5d646e',
  rule: '#dadee4',
  rule2: '#c2c8cf',
  graphite: '#121823',
  graphite2: '#1e2532',
  graphiteInk: '#e3e8ee',
  graphiteMuted: '#939ca9',
  accent: '#0462d3',
  accent2: '#75b4ff',
  accentWash: '#e3f0ff',
  accentDeep: '#0040bb',
  error: '#be2323',
  success: '#21763c',
  warning: '#c47d04',
  display: '"Familjen Grotesk", system-ui, sans-serif',
  mono: '"JetBrains Mono", ui-monospace, monospace',
};

type AlertFilter = 'all' | PlatformAlertSeverity;

const SEVERITY_STYLES: Record<
  PlatformAlertSeverity,
  { label: string; bg: string; color: string; border: string; icon: React.ReactNode }
> = {
  error: {
    label: 'CRITICAL',
    bg: 'rgba(190, 35, 35, 0.08)',
    color: '#8f1a1a',
    border: 'rgba(190, 35, 35, 0.3)',
    icon: <ErrorOutlineIcon sx={{ fontSize: 17, color: cobalt.error }} />,
  },
  warning: {
    label: 'WARNING',
    bg: 'rgba(196, 125, 4, 0.1)',
    color: '#8a5a03',
    border: 'rgba(196, 125, 4, 0.32)',
    icon: <WarningAmberIcon sx={{ fontSize: 17, color: cobalt.warning }} />,
  },
  info: {
    label: 'INFO',
    bg: cobalt.accentWash,
    color: cobalt.accentDeep,
    border: 'rgba(4, 98, 211, 0.3)',
    icon: <InfoOutlinedIcon sx={{ fontSize: 17, color: cobalt.accent }} />,
  },
};

const isClusterSynced = (c: Cluster) =>
  c.stateStatus === 'synced' || c.stateStatus === 'in_sync';

const Dashboard: React.FC = () => {
  const navigate = useNavigate();
  const { userEmail: authEmail } = useTesserakAuth();
  const userEmail = authEmail || localStorage.getItem('currentUser') || 'demo@tesserak.dev';

  const cachedOverview = readSwrCache<PlatformOverview>(userEmail, 'overview');
  const [overview, setOverview] = useState<PlatformOverview | null>(
    () => cachedOverview ?? null
  );
  const [loadingOverview, setLoadingOverview] = useState<boolean>(
    () => cachedOverview === undefined
  );
  const [alertFilter, setAlertFilter] = useState<AlertFilter>('all');
  const [actionMsg, setActionMsg] = useState('');
  const [actionSeverity, setActionSeverity] = useState<'info' | 'error'>('info');
  const [triggeringId, setTriggeringId] = useState<string | null>(null);

  const loadOverview = useCallback(
    async (force: boolean = false) => {
      const existing = readSwrCache<PlatformOverview>(userEmail, 'overview');
      if (existing) {
        setOverview(existing);
        setLoadingOverview(false);
      }

      try {
        const data = await fetchWithSwr<PlatformOverview>(
          userEmail,
          'overview',
          async () => {
            const url = force
              ? apiUrl('/api/overview?refresh=true')
              : apiUrl('/api/overview');
            const res = await fetch(url, {
              headers: { 'x-user-email': userEmail },
            });
            if (!res.ok) {
              throw new Error(`Overview request failed (${res.status})`);
            }
            return (await res.json()) as PlatformOverview;
          },
          { force, dedupeWindowMs: 4000 }
        );
        setOverview(data);
      } catch {
        // Non-fatal: keep existing cached view if backend temporarily unavailable
      } finally {
        setLoadingOverview(false);
      }
    },
    [userEmail]
  );

  useEffect(() => {
    loadOverview(false);
  }, [loadOverview]);

  // Poll automatically while any pipeline deployment is actively running
  useEffect(() => {
    if (!overview?.activeRunningPipelines) return;
    const timer = setInterval(() => loadOverview(true), 2000);
    return () => clearInterval(timer);
  }, [overview?.activeRunningPipelines, loadOverview]);

  const handleTriggerDeployment = async (dep: RecentDeploymentItem) => {
    setTriggeringId(dep.pipelineId);
    setActionMsg('');
    try {
      const res = await fetch(
        apiUrl(`/api/pipelines/${encodeURIComponent(dep.pipelineId)}/trigger`),
        {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'x-user-email': userEmail,
          },
          body: JSON.stringify({ branch: dep.branch }),
        }
      );
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setActionSeverity('error');
        setActionMsg(data.detail || `Failed to trigger "${dep.pipelineName}".`);
        return;
      }
      setActionSeverity('info');
      setActionMsg(`Triggered "${dep.pipelineName}" (${dep.branch}) on backend runner.`);
      invalidateSwrCache(userEmail, 'overview');
      invalidateSwrCache(userEmail, 'pipelines');
      await loadOverview(true);
    } catch {
      setActionSeverity('error');
      setActionMsg(`Unable to reach backend CI/CD runner for "${dep.pipelineName}".`);
    } finally {
      setTriggeringId(null);
    }
  };

  const kpiCards = [
    {
      title: 'Verified Integrations',
      value: overview ? `${overview.connectedIntegrations}/${overview.integrationsCount}` : '—',
      subtitle: 'Live AWS STS, Git, ECR & DNS',
      path: '/integrations',
      icon: <CableIcon sx={{ color: cobalt.muted }} />,
    },
    {
      title: 'Live AWS Resources',
      value: overview ? `${overview.resourcesCount}` : '—',
      subtitle: overview
        ? overview.awsConnected
          ? `${overview.driftedResources} drifted · Boto3 synced`
          : 'Connect AWS IAM to sync'
        : 'RDS · Redis · S3 · SQS',
      path: '/resources',
      icon: <CloudQueueIcon sx={{ color: cobalt.muted }} />,
    },
    {
      title: 'CI/CD Pipelines',
      value: overview ? `${overview.pipelinesCount}` : '—',
      subtitle: overview
        ? overview.activeRunningPipelines
          ? `${overview.activeRunningPipelines} running · ${overview.healthyPipelines} succeeded`
          : `${overview.healthyPipelines} succeeded · Git & kubectl`
        : 'Verified GitOps workflows',
      path: '/pipelines',
      icon: <PipelineIcon sx={{ color: cobalt.muted }} />,
    },
    {
      title: 'Policy Guardrails',
      value: overview ? `${overview.enabledGuardrails}/${overview.totalGuardrails}` : '—',
      subtitle: overview ? `${overview.pendingApprovals} pending approvals` : 'Policy engine & approvals',
      path: '/guardrails',
      icon: <GuardrailIcon sx={{ color: cobalt.muted }} />,
    },
  ];

  const recentDeployments = overview?.recentDeployments || [];
  const runningCount = recentDeployments.filter((d) => d.status === 'Running').length;
  const succeededCount = recentDeployments.filter((d) => d.status === 'Succeeded').length;
  const failedCount = recentDeployments.filter((d) => d.status === 'Failed').length;

  return (
    <ClusterListManager>
      {(clusters: Cluster[], helpers: ClusterListHelpers) => (
        <OverviewContent
          overview={overview}
          loadingOverview={loadingOverview}
          clusters={clusters}
          clusterHelpers={helpers}
          kpiCards={kpiCards}
          alertFilter={alertFilter}
          setAlertFilter={setAlertFilter}
          actionMsg={actionMsg}
          actionSeverity={actionSeverity}
          clearActionMsg={() => setActionMsg('')}
          recentDeployments={recentDeployments}
          runningCount={runningCount}
          succeededCount={succeededCount}
          failedCount={failedCount}
          triggeringId={triggeringId}
          onTriggerDeployment={handleTriggerDeployment}
          onRefreshAll={async () => {
            setLoadingOverview(true);
            await Promise.all([loadOverview(true), helpers.refreshClusters(true)]);
          }}
          onNavigate={navigate}
        />
      )}
    </ClusterListManager>
  );
};

interface OverviewContentProps {
  overview: PlatformOverview | null;
  loadingOverview: boolean;
  clusters: Cluster[];
  clusterHelpers: ClusterListHelpers;
  kpiCards: Array<{
    title: string;
    value: string;
    subtitle: string;
    path: string;
    icon: React.ReactNode;
    dark?: boolean;
  }>;
  alertFilter: AlertFilter;
  setAlertFilter: (f: AlertFilter) => void;
  actionMsg: string;
  actionSeverity: 'info' | 'error';
  clearActionMsg: () => void;
  recentDeployments: RecentDeploymentItem[];
  runningCount: number;
  succeededCount: number;
  failedCount: number;
  triggeringId: string | null;
  onTriggerDeployment: (dep: RecentDeploymentItem) => void;
  onRefreshAll: () => void;
  onNavigate: (path: string) => void;
}

const OverviewContent: React.FC<OverviewContentProps> = ({
  overview,
  loadingOverview,
  clusters,
  clusterHelpers,
  kpiCards,
  alertFilter,
  setAlertFilter,
  actionMsg,
  actionSeverity,
  clearActionMsg,
  recentDeployments,
  runningCount,
  succeededCount,
  failedCount,
  triggeringId,
  onTriggerDeployment,
  onRefreshAll,
  onNavigate,
}) => {
  const syncedCount = useMemo(() => clusters.filter(isClusterSynced).length, [clusters]);
  const diffCount = useMemo(
    () => clusters.filter((c) => c.stateStatus === 'differences_found').length,
    [clusters]
  );
  const missingCount = useMemo(
    () =>
      clusters.filter(
        (c) => c.stateStatus === 'missing_local' || c.stateStatus === 'deleted'
      ).length,
    [clusters]
  );

  const healthData = [
    { name: 'Synced', value: syncedCount },
    { name: 'Needs Sync', value: diffCount },
    { name: 'Missing / Deleted', value: missingCount },
  ];

  // Merge backend platform alerts with live EKS cluster state alerts
  const allAlerts = useMemo<PlatformAlert[]>(() => {
    const clusterAlerts: PlatformAlert[] = [];
    for (const c of clusters) {
      if (c.status === 'FAILED' || c.stateStatus === 'deleted') {
        clusterAlerts.push({
          id: `alert-eks-del-${c.name}`,
          severity: 'error',
          category: 'EKS Cluster',
          title:
            c.status === 'FAILED'
              ? `Cluster Failed: ${c.name}`
              : `Cluster Deleted: ${c.name}`,
          detail: c.deletedAt
            ? `Cluster removed (${c.deletedBy || 'aws'}) in ${c.region}.`
            : `Cluster reports FAILED state in ${c.region}.`,
          timestamp: c.deletedAt || c.createdAt,
          actionPath: '/clusters',
          actionLabel: 'Inspect Clusters',
        });
      } else if (c.stateStatus === 'differences_found') {
        clusterAlerts.push({
          id: `alert-eks-diff-${c.name}`,
          severity: 'warning',
          category: 'EKS State Drift',
          title: `EKS Drift Detected: ${c.name}`,
          detail: `Local control-plane state differs from live AWS EKS in ${c.region}.`,
          timestamp: c.createdAt,
          actionPath: '/clusters',
          actionLabel: 'Sync Cluster',
        });
      } else if (c.stateStatus === 'missing_local') {
        clusterAlerts.push({
          id: `alert-eks-missing-${c.name}`,
          severity: 'info',
          category: 'EKS Discovery',
          title: `Unsynced AWS EKS Cluster: ${c.name}`,
          detail: `Discovered live in AWS (${c.region}) without local baseline state.`,
          timestamp: c.createdAt,
          actionPath: '/clusters',
          actionLabel: 'Sync Cluster',
        });
      }
    }

    const combined = [...(overview?.alerts || []), ...clusterAlerts];
    const rank: Record<PlatformAlertSeverity, number> = { error: 0, warning: 1, info: 2 };
    return combined.sort((a, b) => rank[a.severity] - rank[b.severity]);
  }, [overview?.alerts, clusters]);

  const filteredAlerts = useMemo(
    () =>
      alertFilter === 'all'
        ? allAlerts
        : allAlerts.filter((a) => a.severity === alertFilter),
    [allAlerts, alertFilter]
  );

  const criticalAlertCount = allAlerts.filter((a) => a.severity === 'error').length;
  const warningAlertCount = allAlerts.filter((a) => a.severity === 'warning').length;
  const infoAlertCount = allAlerts.filter((a) => a.severity === 'info').length;

  const renderDeploymentStatusChip = (dep: RecentDeploymentItem) => {
    const isOk = dep.status === 'Succeeded';
    const isRun = dep.status === 'Running';
    const isFail = dep.status === 'Failed';
    return (
      <Chip
        size="small"
        icon={
          isRun ? (
            <CircularProgress size={13} />
          ) : isOk ? (
            <CheckCircleIcon sx={{ color: `${cobalt.success} !important`, fontSize: 15 }} />
          ) : isFail ? (
            <ErrorOutlineIcon sx={{ color: `${cobalt.error} !important`, fontSize: 15 }} />
          ) : undefined
        }
        label={dep.runNumber > 0 ? `#${dep.runNumber} · ${dep.status}` : dep.status}
        sx={{
          fontWeight: 500,
          fontSize: '0.73rem',
          bgcolor: isFail
            ? 'rgba(190, 35, 35, 0.08)'
            : isOk || isRun
            ? cobalt.accentWash
            : cobalt.paper2,
          color: isFail ? '#8f1a1a' : isOk || isRun ? cobalt.accentDeep : cobalt.ink2,
          border: 'none',
        }}
      />
    );
  };

  return (
    <Box sx={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
      {/* Executive header: the page's one graphite band, on the 8x16 field ground */}
      <Box
        className="field-ground field-ground--graphite cut-panel"
        sx={{
          p: { xs: 2.5, sm: 3.5 },
          bgcolor: cobalt.graphite2,
          color: cobalt.graphiteInk,
          border: `1px solid ${cobalt.graphite}`,
          boxShadow: 'var(--shadow-card)',
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: { xs: 'flex-start', md: 'center' },
          flexDirection: { xs: 'column', md: 'row' },
          gap: 2,
        }}
      >
        <Box sx={{ minWidth: 0, position: 'relative', zIndex: 1 }}>
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.25, flexWrap: 'wrap', mb: 0.5 }}>
            <Typography
              variant="h4"
              component="h1"
              sx={{ fontWeight: 500, color: cobalt.graphiteInk, letterSpacing: '-0.028em' }}
            >
              Platform Overview
            </Typography>
            <Chip
              label="Tesserak | EKS & Cloud IDP"
              size="small"
              sx={{
                bgcolor: 'rgba(117, 180, 255, 0.14)',
                color: cobalt.accent2,
                border: '1px solid rgba(117, 180, 255, 0.35)',
                fontWeight: 500,
              }}
            />
          </Box>
          <Typography variant="body2" sx={{ color: cobalt.graphiteMuted, maxWidth: '68ch' }}>
            Real-time control plane visibility across active platform alerts, recent GitOps pipeline deployments, AWS resources, and EKS fleet health.
          </Typography>
        </Box>

        <Box sx={{ display: 'flex', gap: 1.25, flexWrap: 'wrap', flexShrink: 0, position: 'relative', zIndex: 1 }}>
          <Button
            variant="outlined"
            startIcon={
              loadingOverview || clusterHelpers.loading ? (
                <CircularProgress size={15} color="inherit" />
              ) : (
                <RefreshIcon />
              )
            }
            onClick={onRefreshAll}
            sx={{
              color: cobalt.graphiteInk,
              borderColor: 'rgba(227, 232, 238, 0.35)',
              '&:hover': { borderColor: cobalt.accent2, color: cobalt.accent2, backgroundColor: 'rgba(117, 180, 255, 0.1)' },
            }}
          >
            Refresh
          </Button>
          <Button
            variant="contained"
            color="primary"
            startIcon={<AddIcon />}
            onClick={() => onNavigate('/create-cluster')}
            sx={{ px: 2.5, py: 1.1 }}
          >
            Launch EKS Cluster
          </Button>
        </Box>
      </Box>

      {actionMsg && (
        <Alert severity={actionSeverity} onClose={clearActionMsg} sx={{ borderRadius: 2 }}>
          {actionMsg}
        </Alert>
      )}

      {/* Top KPI Cards (keyboard-accessible via ButtonBase) */}
      <Grid container spacing={2.5}>
        {kpiCards.map((card) => (
          <Grid item xs={12} sm={6} lg={3} key={card.title}>
            <Perspective3DCard
              sx={{
                height: '100%',
                overflow: 'hidden',
              }}
            >
              <ButtonBase
                onClick={() => onNavigate(card.path)}
                aria-label={`${card.title}: ${card.value}. Open ${card.title}`}
                sx={{
                  width: '100%',
                  height: '100%',
                  p: 2.5,
                  display: 'flex',
                  flexDirection: 'column',
                  alignItems: 'stretch',
                  textAlign: 'left',
                  borderRadius: 'calc(var(--radius-card) - 2px)',
                  '&:focus-visible': {
                    outline: '2px solid var(--color-focus)',
                    outlineOffset: '-2px',
                  },
                }}
              >
                <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', mb: 0.5 }}>
                  <Typography
                    variant="caption"
                    sx={{
                      fontWeight: 500,
                      color: cobalt.muted,
                    }}
                  >
                    {card.title}
                  </Typography>
                  {card.icon}
                </Box>
                <Typography
                  variant="h4"
                  sx={{
                    fontWeight: 500,
                    fontFamily: cobalt.display,
                    fontVariantNumeric: 'tabular-nums',
                    letterSpacing: '-0.028em',
                    color: cobalt.ink,
                    mb: 0.5,
                  }}
                >
                  {card.value}
                </Typography>
                <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 1 }}>
                  <Typography variant="caption" sx={{ color: cobalt.muted }}>
                    {card.subtitle}
                  </Typography>
                  <ArrowForwardIcon sx={{ fontSize: 16, color: cobalt.accent, flexShrink: 0 }} />
                </Box>
              </ButtonBase>
            </Perspective3DCard>
          </Grid>
        ))}
      </Grid>

      {/* High-Visibility Operational Row: Alerts + Recent Deployments */}
      <Grid container spacing={3} alignItems="stretch">
        {/* Left: Platform Alerts & Attention Required */}
        <Grid item xs={12} lg={5}>
          <Perspective3DCard
            sx={{
              p: 2.5,
              height: '100%',
              display: 'flex',
              flexDirection: 'column',
              gap: 2,
            }}
          >
            <Box
              sx={{
                display: 'flex',
                justifyContent: 'space-between',
                alignItems: 'flex-start',
                flexWrap: 'wrap',
                gap: 1.25,
              }}
            >
              <Box sx={{ minWidth: 0 }}>
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                  <AlertIcon sx={{ color: criticalAlertCount > 0 ? cobalt.error : cobalt.accent }} />
                  <Typography variant="h6" component="h2" sx={{ fontWeight: 500, color: cobalt.ink }}>
                    Alerts &amp; Attention
                  </Typography>
                  <Chip
                    size="small"
                    label={allAlerts.length === 0 ? 'All Clear' : `${allAlerts.length} Active`}
                    sx={{
                      fontWeight: 500,
                      bgcolor:
                        criticalAlertCount > 0
                          ? 'rgba(190, 35, 35, 0.08)'
                          : warningAlertCount > 0
                          ? 'rgba(196, 125, 4, 0.1)'
                          : cobalt.accentWash,
                      color:
                        criticalAlertCount > 0
                          ? '#8f1a1a'
                          : warningAlertCount > 0
                          ? '#8a5a03'
                          : cobalt.accentDeep,
                    }}
                  />
                </Box>
                <Typography variant="caption" sx={{ color: cobalt.muted }}>
                  Live drift, guardrail approvals, pipeline failures, and cluster state checks
                </Typography>
              </Box>

              <Button
                size="small"
                variant="outlined"
                onClick={() => onNavigate('/guardrails')}
                sx={{ borderColor: cobalt.rule2, color: cobalt.ink, fontWeight: 500 }}
              >
                Guardrails
              </Button>
            </Box>

            <Box sx={{ display: 'flex', gap: 0.75, flexWrap: 'wrap' }}>
              {[
                { id: 'all' as const, label: `All (${allAlerts.length})` },
                { id: 'error' as const, label: `Critical (${criticalAlertCount})` },
                { id: 'warning' as const, label: `Warnings (${warningAlertCount})` },
                { id: 'info' as const, label: `Info (${infoAlertCount})` },
              ].map((pill) => {
                const selected = alertFilter === pill.id;
                return (
                  <Chip
                    key={pill.id}
                    size="small"
                    clickable
                    label={pill.label}
                    onClick={() => setAlertFilter(pill.id)}
                    sx={{
                      fontWeight: 500,
                      fontSize: '0.73rem',
                      bgcolor: selected ? cobalt.graphite : cobalt.paper2,
                      color: selected ? cobalt.graphiteInk : cobalt.ink2,
                    }}
                  />
                );
              })}
            </Box>

            <Divider />

            {filteredAlerts.length === 0 ? (
              <Box
                sx={{
                  py: 4,
                  px: 2,
                  textAlign: 'center',
                  bgcolor: cobalt.paper,
                  borderRadius: 2.5,
                  border: '1px dashed rgba(4, 98, 211, 0.3)',
                  my: 'auto',
                }}
              >
                <CheckCircleIcon sx={{ fontSize: 34, color: cobalt.accent, mb: 0.75 }} />
                <Typography variant="subtitle2" sx={{ fontWeight: 500, color: cobalt.ink }}>
                  {allAlerts.length === 0
                    ? 'No Active Platform Alerts'
                    : `No ${alertFilter} alerts right now`}
                </Typography>
                <Typography variant="caption" sx={{ color: cobalt.muted, display: 'block', mt: 0.5 }}>
                  {allAlerts.length === 0
                    ? 'Connected AWS accounts, guardrails, and CI/CD pipelines report no unresolved incidents.'
                    : 'Switch filter above to view other platform notices.'}
                </Typography>
              </Box>
            ) : (
              <Box
                component="ul"
                aria-label="Platform alerts"
                sx={{
                  listStyle: 'none',
                  p: 0,
                  m: 0,
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 1.25,
                  maxBlockSize: 390,
                  overflowY: 'auto',
                  scrollbarGutter: 'stable',
                  overscrollBehavior: 'contain',
                }}
              >
                {filteredAlerts.map((alert) => {
                  const meta = SEVERITY_STYLES[alert.severity] || SEVERITY_STYLES.info;
                  return (
                    <Box
                      component="li"
                      key={alert.id}
                      sx={{
                        p: 1.5,
                        borderRadius: 2.5,
                        border: `1px solid ${meta.border}`,
                        bgcolor: meta.bg,
                        display: 'flex',
                        flexDirection: 'column',
                        gap: 0.8,
                      }}
                    >
                      <Box
                        sx={{
                          display: 'flex',
                          justifyContent: 'space-between',
                          alignItems: 'center',
                          gap: 1,
                          flexWrap: 'wrap',
                        }}
                      >
                        <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.75, minWidth: 0 }}>
                          {meta.icon}
                          <Chip
                            size="small"
                            label={meta.label}
                            sx={{
                              height: 20,
                              fontSize: '0.66rem',
                              fontWeight: 500,
                              bgcolor: meta.bg,
                              color: meta.color,
                            }}
                          />
                          <Chip
                            size="small"
                            label={alert.category}
                            variant="outlined"
                            sx={{
                              height: 20,
                              fontSize: '0.68rem',
                              fontWeight: 500,
                              borderColor: cobalt.rule2,
                              color: cobalt.ink2,
                            }}
                          />
                        </Box>
                        <Typography
                          variant="caption"
                          title={alert.timestamp}
                          sx={{ color: cobalt.muted, fontSize: '0.72rem' }}
                        >
                          {formatRelativeTime(alert.timestamp)}
                        </Typography>
                      </Box>

                      <Box sx={{ minWidth: 0 }}>
                        <Typography variant="body2" sx={{ fontWeight: 500, color: cobalt.ink }}>
                          {alert.title}
                        </Typography>
                        <Typography
                          variant="caption"
                          sx={{ color: cobalt.ink2, display: 'block', mt: 0.25, wordBreak: 'break-word' }}
                        >
                          {alert.detail}
                        </Typography>
                      </Box>

                      <Box sx={{ display: 'flex', justifyContent: 'flex-end' }}>
                        <Button
                          size="small"
                          endIcon={<ArrowForwardIcon sx={{ fontSize: 14 }} />}
                          onClick={() => onNavigate(alert.actionPath)}
                          sx={{ fontSize: '0.76rem', py: 0.25, color: cobalt.accent }}
                        >
                          {alert.actionLabel}
                        </Button>
                      </Box>
                    </Box>
                  );
                })}
              </Box>
            )}
          </Perspective3DCard>
        </Grid>

        {/* Right: Recent Deployments / Recent Pipelines */}
        <Grid item xs={12} lg={7}>
          <Perspective3DCard
            sx={{
              p: 2.5,
              height: '100%',
              display: 'flex',
              flexDirection: 'column',
              gap: 2,
            }}
          >
            <Box
              sx={{
                display: 'flex',
                justifyContent: 'space-between',
                alignItems: 'flex-start',
                flexWrap: 'wrap',
                gap: 1.5,
              }}
            >
              <Box sx={{ minWidth: 0 }}>
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}>
                  <RocketLaunchIcon sx={{ color: cobalt.accent }} />
                  <Typography variant="h6" component="h2" sx={{ fontWeight: 500, color: cobalt.ink }}>
                    Recent Deployments
                  </Typography>
                  <Chip
                    size="small"
                    label={`${overview?.pipelinesCount ?? 0} Pipelines`}
                    sx={{ bgcolor: cobalt.accentWash, color: cobalt.accentDeep, fontWeight: 500 }}
                  />
                </Box>
                <Typography variant="caption" sx={{ color: cobalt.muted }}>
                  Latest CI/CD pipeline runs across Git repositories, Guardrail scans, and kubectl / EKS deploys
                </Typography>
              </Box>

              <Box sx={{ display: 'flex', gap: 1, flexWrap: 'wrap' }}>
                <Button
                  size="small"
                  variant="outlined"
                  endIcon={<ArrowForwardIcon />}
                  onClick={() => onNavigate('/pipelines')}
                  sx={{ borderColor: cobalt.ink, color: cobalt.ink, fontWeight: 500 }}
                >
                  All Pipelines
                </Button>
              </Box>
            </Box>

            <Box sx={{ display: 'flex', gap: 1, flexWrap: 'wrap' }}>
              <Chip
                size="small"
                label={`Running: ${runningCount}`}
                sx={{ bgcolor: cobalt.accentWash, color: cobalt.accentDeep, fontWeight: 500, fontSize: '0.73rem' }}
              />
              <Chip
                size="small"
                label={`Succeeded: ${succeededCount}`}
                sx={{ bgcolor: 'rgba(33, 118, 60, 0.1)', color: cobalt.success, fontWeight: 500, fontSize: '0.73rem' }}
              />
              <Chip
                size="small"
                label={`Failed: ${failedCount}`}
                sx={{
                  bgcolor: failedCount > 0 ? 'rgba(190, 35, 35, 0.08)' : cobalt.paper2,
                  color: failedCount > 0 ? '#8f1a1a' : cobalt.ink2,
                  fontWeight: 500,
                  fontSize: '0.73rem',
                }}
              />
            </Box>

            <Divider />

            {recentDeployments.length === 0 ? (
              <Box
                sx={{
                  py: 4.5,
                  px: 2.5,
                  textAlign: 'center',
                  bgcolor: cobalt.paper,
                  borderRadius: 2.5,
                  border: '1px dashed rgba(17, 24, 37, 0.2)',
                  my: 'auto',
                }}
              >
                <PipelineIcon sx={{ fontSize: 38, color: cobalt.accent, mb: 1 }} />
                <Typography variant="subtitle1" sx={{ fontWeight: 500, color: cobalt.ink }}>
                  No Recent Pipeline Deployments Yet
                </Typography>
                <Typography
                  variant="body2"
                  sx={{ color: cobalt.ink2, maxWidth: 460, mx: 'auto', mt: 0.5, mb: 2 }}
                >
                  Configure a verified GitOps pipeline (`git ls-remote`, Guardrail manifest scan, and `kubectl apply`) to track every rollout here.
                </Typography>
                <Button
                  variant="contained"
                  size="small"
                  startIcon={<AddIcon />}
                  onClick={() => onNavigate('/pipelines')}
                >
                  Configure Pipeline
                </Button>
              </Box>
            ) : (
              <Box
                component="ul"
                aria-label="Recent pipeline deployments"
                sx={{
                  listStyle: 'none',
                  p: 0,
                  m: 0,
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 1.25,
                  maxBlockSize: 390,
                  overflowY: 'auto',
                  scrollbarGutter: 'stable',
                  overscrollBehavior: 'contain',
                }}
              >
                {recentDeployments.slice(0, 6).map((dep) => {
                  const isRunning = dep.status === 'Running';
                  const isTriggering = triggeringId === dep.pipelineId;
                  return (
                    <Box
                      component="li"
                      key={dep.id}
                      sx={{
                        p: 1.75,
                        borderRadius: 2.5,
                        border: '1px solid rgba(17, 24, 37, 0.12)',
                        bgcolor: '#ffffff',
                        display: 'flex',
                        flexDirection: 'column',
                        gap: 1,
                        '&:hover': {
                          borderColor: 'rgba(4, 98, 211, 0.4)',
                          bgcolor: cobalt.paper2,
                        },
                      }}
                    >
                      <Box
                        sx={{
                          display: 'flex',
                          justifyContent: 'space-between',
                          alignItems: { xs: 'flex-start', sm: 'center' },
                          flexDirection: { xs: 'column', sm: 'row' },
                          gap: 1,
                        }}
                      >
                        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, flexWrap: 'wrap', minWidth: 0 }}>
                          <Typography variant="subtitle2" sx={{ fontWeight: 500, color: cobalt.ink }}>
                            {dep.pipelineName}
                          </Typography>
                          {renderDeploymentStatusChip(dep)}
                          <Chip
                            size="small"
                            label={`${dep.targetCluster} (${dep.namespace})`}
                            sx={{
                              bgcolor: cobalt.graphite,
                              color: cobalt.graphiteInk,
                              fontWeight: 500,
                              fontSize: '0.71rem',
                              maxWidth: 230,
                            }}
                          />
                        </Box>

                        <Box sx={{ display: 'flex', gap: 0.75, flexShrink: 0 }}>
                          <Button
                            size="small"
                            variant="outlined"
                            startIcon={<TerminalIcon sx={{ fontSize: 15 }} />}
                            onClick={() =>
                              onNavigate(`/pipelines?pipelineId=${encodeURIComponent(dep.pipelineId)}`)
                            }
                            sx={{
                              borderColor: cobalt.rule2,
                              color: cobalt.ink,
                              fontSize: '0.74rem',
                              py: 0.3,
                            }}
                          >
                            Logs
                          </Button>
                          <Button
                            size="small"
                            variant="contained"
                            disabled={isRunning || isTriggering}
                            startIcon={
                              isRunning || isTriggering ? (
                                <CircularProgress size={13} color="inherit" />
                              ) : (
                                <PlayArrowIcon sx={{ fontSize: 15 }} />
                              )
                            }
                            onClick={() => onTriggerDeployment(dep)}
                            sx={{ fontSize: '0.74rem', py: 0.3 }}
                          >
                            {isRunning ? 'Running' : 'Run'}
                          </Button>
                        </Box>
                      </Box>

                      <Box
                        sx={{
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'space-between',
                          flexWrap: 'wrap',
                          gap: 1,
                          minWidth: 0,
                        }}
                      >
                        <Typography
                          variant="caption"
                          sx={{
                            color: cobalt.ink2,
                            minWidth: 0,
                            overflow: 'hidden',
                            textOverflow: 'ellipsis',
                            whiteSpace: 'nowrap',
                          }}
                          title={`${dep.repositoryUrl}@${dep.branch}`}
                        >
                          Branch: <strong>{dep.branch}</strong> · SHA: <code>{dep.commitSha}</code>
                          {dep.durationSec > 0 ? ` · ${dep.durationSec}s` : ''}
                        </Typography>
                        <Typography
                          variant="caption"
                          title={dep.triggeredAt}
                          sx={{ color: cobalt.muted, flexShrink: 0 }}
                        >
                          {formatRelativeTime(dep.triggeredAt)}
                        </Typography>
                      </Box>

                      {dep.stagesSummary.length > 0 && (
                        <Box sx={{ display: 'flex', gap: 0.75, flexWrap: 'wrap' }}>
                          {dep.stagesSummary.map((st, idx) => (
                            <Chip
                              key={`${dep.id}-${st.name}-${idx}`}
                              size="small"
                              label={`${st.name}: ${st.status}`}
                              sx={{
                                height: 21,
                                fontSize: '0.68rem',
                                fontWeight: 500,
                                bgcolor:
                                  st.status === 'Failed'
                                    ? '#fef2f2'
                                    : st.status === 'Succeeded'
                                    ? cobalt.accentWash
                                    : cobalt.paper2,
                                color:
                                  st.status === 'Failed'
                                    ? '#8f1a1a'
                                    : st.status === 'Succeeded'
                                    ? cobalt.accentDeep
                                    : cobalt.ink2,
                              }}
                            />
                          ))}
                        </Box>
                      )}
                    </Box>
                  );
                })}
              </Box>
            )}
          </Perspective3DCard>
        </Grid>
      </Grid>

      {/* Fleet & Compliance Snapshot Row (distinct from dedicated /clusters inventory table) */}
      <Grid container spacing={3}>
        <Grid item xs={12} md={6}>
          <Perspective3DCard
            sx={{
              p: 2.5,
              height: '100%',
              display: 'flex',
              flexDirection: 'column',
              justifyContent: 'space-between',
              gap: 2,
            }}
          >
            <Box>
              <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', mb: 1.5, flexWrap: 'wrap', gap: 1 }}>
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                  <StorageIcon sx={{ color: cobalt.accent }} />
                  <Typography variant="h6" component="h2" sx={{ fontWeight: 500, color: cobalt.ink }}>
                    EKS Fleet Health
                  </Typography>
                </Box>
                <Button
                  size="small"
                  endIcon={<ArrowForwardIcon />}
                  onClick={() => onNavigate('/clusters')}
                  sx={{ color: cobalt.accent, fontWeight: 500 }}
                >
                  Open Clusters
                </Button>
              </Box>

              <ClusterHealth data={healthData} />

              {clusters.length > 0 && (
                <Box sx={{ display: 'flex', gap: 0.75, flexWrap: 'wrap', mt: 2 }}>
                  {clusters.slice(0, 4).map((c) => (
                    <Chip
                      key={c.name}
                      size="small"
                      label={`${c.name} · ${c.status}`}
                      onClick={() => onNavigate('/clusters')}
                      clickable
                      sx={{
                        fontWeight: 500,
                        bgcolor: c.status === 'ACTIVE' ? cobalt.accentWash : 'rgba(196, 125, 4, 0.1)',
                        color: c.status === 'ACTIVE' ? cobalt.accentDeep : '#8a5a03',
                      }}
                    />
                  ))}
                </Box>
              )}
            </Box>

            <Box sx={{ display: 'flex', gap: 1.25, flexWrap: 'wrap' }}>
              <Chip
                label={`Total Clusters: ${clusters.length}`}
                sx={{ bgcolor: cobalt.accentWash, color: cobalt.accentDeep, fontWeight: 500 }}
              />
              <Button
                size="small"
                variant="outlined"
                onClick={() => onNavigate('/clusters')}
                sx={{ borderColor: cobalt.ink, color: cobalt.ink, fontWeight: 500 }}
              >
                Manage All EKS Clusters
              </Button>
            </Box>
          </Perspective3DCard>
        </Grid>

        <Grid item xs={12} md={6}>
          <Perspective3DCard
            sx={{
              p: 2.5,
              height: '100%',
              display: 'flex',
              flexDirection: 'column',
              justifyContent: 'space-between',
              gap: 2,
            }}
          >
            <Box>
              <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', mb: 1.5, flexWrap: 'wrap', gap: 1 }}>
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                  <GuardrailIcon sx={{ color: cobalt.accent }} />
                  <Typography variant="h6" component="h2" sx={{ fontWeight: 500, color: cobalt.ink }}>
                    Cloud &amp; Guardrail Posture
                  </Typography>
                </Box>
                <Chip
                  size="small"
                  label={overview?.awsConnected ? 'AWS IAM Connected' : 'AWS Not Connected'}
                  sx={{
                    fontWeight: 500,
                    bgcolor: overview?.awsConnected ? cobalt.accentWash : 'rgba(190, 35, 35, 0.08)',
                    color: overview?.awsConnected ? cobalt.accentDeep : '#8f1a1a',
                  }}
                />
              </Box>

              <Typography variant="body2" sx={{ color: cobalt.ink2, mb: 2 }}>
                {overview?.awsConnected
                  ? `Monitoring ${overview.resourcesCount} live AWS resource(s) (${overview.driftedResources} drifted) against ${overview.enabledGuardrails} active policy rule(s).`
                  : 'Connect an AWS IAM account in Integrations to discover live RDS, ElastiCache, S3, SQS, and EKS resources.'}
              </Typography>

              <Grid container spacing={1.5}>
                <Grid item xs={6}>
                  <Box sx={{ p: 1.5, borderRadius: 2, bgcolor: cobalt.paper, border: '1px solid rgba(17, 24, 37, 0.1)' }}>
                    <Typography variant="caption" sx={{ color: cobalt.muted, fontWeight: 500 }}>
                      DRIFTED RESOURCES
                    </Typography>
                    <Typography
                      variant="h5"
                      sx={{
                        fontWeight: 500,
                        color: (overview?.driftedResources ?? 0) > 0 ? cobalt.warning : cobalt.ink,
                      }}
                    >
                      {overview ? overview.driftedResources : '—'}
                    </Typography>
                  </Box>
                </Grid>
                <Grid item xs={6}>
                  <Box sx={{ p: 1.5, borderRadius: 2, bgcolor: cobalt.paper, border: '1px solid rgba(17, 24, 37, 0.1)' }}>
                    <Typography variant="caption" sx={{ color: cobalt.muted, fontWeight: 500 }}>
                      PENDING APPROVALS
                    </Typography>
                    <Typography
                      variant="h5"
                      sx={{
                        fontWeight: 500,
                        color: (overview?.pendingApprovals ?? 0) > 0 ? cobalt.accent : cobalt.ink,
                      }}
                    >
                      {overview ? overview.pendingApprovals : '—'}
                    </Typography>
                  </Box>
                </Grid>
              </Grid>
            </Box>

            <Box sx={{ display: 'flex', gap: 1.25, flexWrap: 'wrap' }}>
              <Button
                size="small"
                variant="outlined"
                onClick={() => onNavigate('/resources')}
                sx={{ borderColor: cobalt.ink, color: cobalt.ink, fontWeight: 500 }}
              >
                Cloud Resources
              </Button>
              <Button
                size="small"
                variant="outlined"
                onClick={() => onNavigate('/guardrails')}
                sx={{ borderColor: cobalt.rule2, color: cobalt.ink, fontWeight: 500 }}
              >
                Audit &amp; Approvals
              </Button>
              <Button
                size="small"
                variant="outlined"
                onClick={() => onNavigate('/integrations')}
                sx={{ borderColor: cobalt.rule2, color: cobalt.ink, fontWeight: 500 }}
              >
                Connectors
              </Button>
            </Box>
          </Perspective3DCard>
        </Grid>
      </Grid>
    </Box>
  );
};

export default Dashboard;
