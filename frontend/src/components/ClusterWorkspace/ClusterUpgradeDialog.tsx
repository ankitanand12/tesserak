import React, { useCallback, useEffect, useState } from 'react';
import {
  Alert,
  Box,
  Button,
  Checkbox,
  FormControlLabel,
  Chip,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Divider,
  LinearProgress,
  Stack,
  Typography,
} from '@mui/material';
import { errorMessage, request } from './api';

interface UpgradeStep {
  kind: string;
  name: string;
  currentVersion: string;
  targetVersion: string;
  status: string;
  reason: string;
  nodegroupName: string;
}

interface UpgradePlan {
  clusterName: string;
  region: string;
  accountId: string;
  clusterStatus: string;
  currentVersion: string;
  latestVersion: string;
  upgradeAvailable: boolean;
  steps: UpgradeStep[];
  unavailableReason: string;
  /** Reads that failed. Optional because a plan from an older backend has no such
   *  field, and treating its absence as "nothing failed" is the safer reading. */
  warnings?: string[];
}

interface UpgradeResult {
  clusterName: string;
  fromVersion: string;
  toVersion: string;
  updateId: string;
  status: string;
  forced: boolean;
}

interface Props {
  clusterName: string;
  region: string;
  accountId: string;
  open: boolean;
  onClose: () => void;
  /** Called after a successful start so the page can revalidate its caches. */
  onStarted?: (result: UpgradeResult) => void;
}

const STEP_LABEL: Record<string, string> = {
  control_plane: 'Control plane',
  nodegroup: 'Node group',
  addon: 'Add-on',
};

/** What to tell an operator when the plan has no upgradeable step.
 *
 *  The backend's `unavailableReason` covers the failures it knows about — a
 *  cluster that is not ACTIVE, a catalog it could not read. It does not cover a
 *  plan that simply came back empty, because that is not a failure, and saying
 *  "this cluster cannot be upgraded" about a cluster that is perfectly current
 *  reads as a fault. The fallback names the ordinary case instead. */
export function noWorkReason(plan: UpgradePlan): string {
  return plan.unavailableReason || 'No upgrades are available for this cluster right now.';
}

/** Reads that failed, shown where they change what the list means.
 *
 *  A plan step is missing for one of two reasons — there was nothing to list, or the
 *  read was refused — and the step list looks identical either way. Without these the
 *  operator reads an empty list as a clean bill of health. */
export function PlanWarnings({ warnings }: { warnings?: string[] }) {
  if (!warnings || warnings.length === 0) return null;
  return (
    <Stack spacing={0.75}>
      {warnings.map((warning) => (
        <Alert key={warning} severity="warning">{warning}</Alert>
      ))}
    </Stack>
  );
}

/** AWS update statuses that end the poll. `CANCELLED` is terminal too — the
 *  Auto Mode rollback docs describe cancelling and retrying as distinct actions,
 *  so a cancelled update does not resume on its own. */
const TERMINAL_UPDATE_STATUSES = ['SUCCESSFUL', 'FAILED', 'CANCELLED'];

const POLL_INTERVAL_MS = 5000;

interface UpdateState {
  status?: string;
  errors?: { errorCode?: string; errorMessage?: string }[];
}

const statusChip = (status: string) => {
  switch (status) {
    case 'available':
      return { label: 'Ready', bg: '#dcfce7', fg: '#15803d' };
    case 'in_progress':
      return { label: 'In progress', bg: '#dbeafe', fg: '#1d4ed8' };
    case 'failed':
      return { label: 'Failed', bg: '#fee2e2', fg: '#b91c1c' };
    default:
      return { label: 'Not applicable', bg: '#f1f5f9', fg: '#475569' };
  }
};

/**
 * Confirm and start one control-plane upgrade hop.
 *
 * The target is fetched here rather than passed in, so the dialog shows the same
 * plan the backend will act on. A button rendered from a stale list cannot start
 * an upgrade the server would reject.
 *
 * Every outcome is shown, including "this cluster cannot be upgraded" — the
 * owner's decision is that an unusable control says why rather than disappearing.
 */
/** An add-on the rollback would strand: its installed build has no counterpart for
 *  the target version, so AWS blocks the rollback until it is moved.
 *
 *  An empty `targetVersion` is the deadlock case — no build is compatible with both
 *  the target and the version the cluster is on now, so the add-on cannot be moved
 *  first. The panel names it rather than rendering a button that would fail. */
interface AddonDowngrade {
  name: string;
  currentVersion: string;
  targetVersion?: string;
  /** True while AWS reports the add-on update is still running. */
  inProgress?: boolean;
}

interface RollbackPlan {
  clusterName: string;
  region: string;
  clusterStatus: string;
  currentVersion: string;
  rollbackTarget: string;
  eligible: boolean;
  reason: string;
  nodeGroupsToReplace: string[];
  /** Subset of `nodeGroupsToReplace` currently updating in AWS. */
  nodeGroupsInProgress?: string[];
  /** Optional: an older backend omits it, and an absent list must read as "nothing
   *  to move" rather than as a render error. */
  addonsToDowngrade?: AddonDowngrade[];
  needsExtendedPolicy: boolean;
  currentPolicy: string;
  /** Where the 7-day window was anchored. AWS publishes no upgrade completion
   *  timestamp, so when there is no Tesserak-side record the window is estimated
   *  from the update's creation time and is an upper bound — the real window may be
   *  shorter. The backend says so; this is where it reaches the operator. */
  windowNote?: string;
}

/** Rollback view. Eligibility is fetched fresh rather than assumed, because the
 *  seven-day window can close between opening the dialog and pressing the button.
 *  An ineligible cluster is shown the reason rather than a hidden control — that
 *  is the owner's explicit decision. */
const RollbackPanel: React.FC<{
  clusterName: string;
  query: string;
  onClose: () => void;
  onDone?: (r: UpgradeResult) => void;
}> = ({ clusterName, query, onClose, onDone }) => {
  const [plan, setPlan] = useState<RollbackPlan | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  /** Which node group's roll-back POST is currently awaiting a response. */
  const [ngBusy, setNgBusy] = useState<string | null>(null);
  /** Which add-on's move POST is currently awaiting a response. */
  const [addonBusy, setAddonBusy] = useState<string | null>(null);
  /** Node groups and add-ons whose async AWS update was accepted from this panel
   *  and has not settled yet. Keeping them tracked here prevents the stale-plan
   *  race where an immediate refetch still shows the pre-action state and leaves
   *  a live button that would fire a redundant call. */
  const [ngStarted, setNgStarted] = useState<string[]>([]);
  const [addonStarted, setAddonStarted] = useState<string[]>([]);
  const [confirmed, setConfirmed] = useState(false);
  const [error, setError] = useState('');
  const [done, setDone] = useState<UpgradeResult | null>(null);

  const load = React.useCallback(async (silent = false) => {
    if (!silent) {
      setLoading(true);
      setError('');
    }
    try {
      const data = await request<RollbackPlan>(
        `/clusters/${encodeURIComponent(clusterName)}/rollback-plan${query}`,
      );
      setPlan(data);
      const remainingNgs = new Set(data.nodeGroupsToReplace || []);
      setNgStarted((prev) => prev.filter((n) => remainingNgs.has(n)));
      const remainingAddons = new Set((data.addonsToDowngrade || []).map((a) => a.name));
      setAddonStarted((prev) => prev.filter((a) => remainingAddons.has(a)));
    } catch (err) {
      if (!silent) {
        setError(errorMessage(err) || 'Could not check rollback eligibility.');
        setPlan(null);
      }
    } finally {
      if (!silent) {
        setLoading(false);
      }
    }
  }, [clusterName, query]);

  React.useEffect(() => {
    load(false);
  }, [load]);

  const isNgInProgress = (ngName: string) =>
    ngStarted.includes(ngName) || (plan?.nodeGroupsInProgress || []).includes(ngName);

  const isAddonInProgress = (addon: AddonDowngrade) =>
    addonStarted.includes(addon.name) || Boolean(addon.inProgress);

  const hasNgInProgress = Boolean(
    plan && (ngStarted.length > 0 || (plan.nodeGroupsInProgress?.length ?? 0) > 0),
  );
  const hasAddonInProgress = Boolean(
    plan && (addonStarted.length > 0 || (plan.addonsToDowngrade || []).some((a) => a.inProgress)),
  );
  const hasPendingMoves = Boolean(!done && (hasNgInProgress || hasAddonInProgress));

  // Poll the rollback plan while any node group or add-on move is in flight so
  // the panel clears each blocker automatically once AWS settles, without an
  // immediate stale refetch right after POST acceptance.
  React.useEffect(() => {
    if (!hasPendingMoves) return;
    let cancelled = false;
    const id = window.setInterval(() => {
      if (!cancelled) {
        void load(true);
      }
    }, 5000);
    return () => {
      cancelled = true;
      window.clearInterval(id);
    };
  }, [hasPendingMoves, load]);

  /** Roll one node group down to the rollback target.
   *
   *  This is the step AWS's rollback guide requires before the control plane moves,
   *  and it is destructive — it drains and replaces the group's nodes — so it is a
   *  separate action the operator starts, not something the rollback button does on
   *  their behalf. It goes through the same node-group upgrade endpoint as an
   *  upgrade; the backend sends the target version either way.
   *
   *  The confirmation checkbox is deliberately not cleared or auto-checked here.
   *  Rolling a group back starts an async rollout, and the operator still has to
   *  confirm once it has settled. */
  const rollBackNodeGroup = async (ngName: string) => {
    if (!plan) return;
    setNgBusy(ngName);
    setError('');
    try {
      await request(
        `/clusters/${encodeURIComponent(clusterName)}/nodegroups/${encodeURIComponent(ngName)}/upgrade${query}`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ targetVersion: plan.rollbackTarget }),
        },
      );
      setNgStarted((prev) => (prev.includes(ngName) ? prev : [...prev, ngName]));
    } catch (err) {
      setError(errorMessage(err) || `Could not roll node group ${ngName} back.`);
    } finally {
      setNgBusy(null);
    }
  };

  /** Move one add-on down to a build the rollback target supports.
   *
   *  This goes to the add-on *upgrade* endpoint, which already accepts an explicit
   *  `addonVersion` and validates it against the cluster's current Kubernetes
   *  version — not against the rollback target. That is correct here: the control
   *  plane has not moved yet, so the version being named has to be one the current
   *  version accepts. The backend only lists add-ons whose only target-compatible
   *  builds also satisfy the current version.
   *
   *  The endpoint is named for the upgrade direction and this is a downgrade. It is
   *  the same operation — "update this add-on to this version" — and a second
   *  endpoint would duplicate the compatibility check, the mutation guard and the
   *  audit record for nothing. */
  const downgradeAddon = async (addon: AddonDowngrade) => {
    if (!addon.targetVersion) return;
    setAddonBusy(addon.name);
    setError('');
    try {
      await request(
        `/clusters/${encodeURIComponent(clusterName)}/addons/upgrade${query}`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            addonName: addon.name,
            addonVersion: addon.targetVersion,
          }),
        },
      );
      setAddonStarted((prev) => (prev.includes(addon.name) ? prev : [...prev, addon.name]));
    } catch (err) {
      setError(errorMessage(err) || `Could not move add-on ${addon.name}.`);
    } finally {
      setAddonBusy(null);
    }
  };

  const go = async () => {
    if (!plan) return;
    setBusy(true);
    setError('');
    try {
      const data = await request<UpgradeResult>(
        `/clusters/${encodeURIComponent(clusterName)}/rollback${query}`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ confirmNodeGroupsReplaced: confirmed }),
        },
      );
      setDone(data);
      onDone?.(data);
    } catch (err) {
      setError(errorMessage(err) || 'The rollback could not be started.');
    } finally {
      setBusy(false);
    }
  };

  if (done) {
    return (
      <Stack spacing={2}>
        <Alert severity="info">
          AWS has accepted the rollback to <strong>{done.toVersion}</strong>.
        </Alert>
        <Button size="small" onClick={onClose}>Close</Button>
      </Stack>
    );
  }

  return (
    <Stack spacing={2}>
      {loading ? (
        <Box>
          <LinearProgress />
          <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
            Checking rollback eligibility…
          </Typography>
        </Box>
      ) : error && !plan ? (
        <Alert severity="error" action={<Button size="small" onClick={() => load(false)}>Retry</Button>}>{error}</Alert>
      ) : !plan ? null : !plan.eligible ? (
        <>
          <Alert severity="info">{plan.reason || 'This cluster cannot be rolled back.'}</Alert>
          {/* Add-ons are the one reason a rollback is refused where the fix is
              actionable from here, so the refusal and the way out are shown together.
              Rendering only the reason left the operator with a dead end and no
              indication of which add-on to move. */}
          {(plan.addonsToDowngrade || []).length > 0 && (
            <Alert severity="warning">
              <Stack spacing={1}>
                <Typography variant="body2">
                  Add-on {plan.addonsToDowngrade!.length === 1 ? '' : 's'}{' '}
                  {plan.addonsToDowngrade!.map((a) => `“${a.name}”`).join(', ')}{' '}
                  {plan.addonsToDowngrade!.length === 1 ? 'has' : 'have'} no build compatible
                  with <strong>{plan.rollbackTarget}</strong>. AWS blocks the rollback until
                  each one is moved.
                </Typography>
                <Typography variant="caption">
                  Add-ons are never rolled back with the control plane, so they stay on the
                  version the upgrade put them at. Moving one replaces its pods.
                </Typography>
                <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap">
                  {plan.addonsToDowngrade!.map((a) => {
                    const inFlight = isAddonInProgress(a);
                    return a.targetVersion ? (
                      <Button
                        key={a.name}
                        size="small"
                        variant="outlined"
                        disabled={addonBusy !== null || inFlight}
                        onClick={() => downgradeAddon(a)}
                      >
                        {addonBusy === a.name
                          ? 'Moving…'
                          : inFlight
                            ? `Moving “${a.name}” (in progress)…`
                            : `Move “${a.name}” ${a.currentVersion} → ${a.targetVersion}`}
                      </Button>
                    ) : (
                      <Typography key={a.name} variant="body2" color="text.secondary">
                        {a.name} {a.currentVersion}: no build is compatible with both{' '}
                        {plan.rollbackTarget} and the cluster's current{' '}
                        {plan.currentVersion}, so it cannot be moved first.
                      </Typography>
                    );
                  })}
                </Stack>
                {hasAddonInProgress && (
                  <Typography variant="caption" color="text.secondary">
                    Waiting for AWS to finish moving add-on(s) — checking rollback eligibility every 5 seconds.
                  </Typography>
                )}
              </Stack>
            </Alert>
          )}
          {/* The eligible branch renders its own Cancel beside the rollback button.
              This branch renders no button at all, and the dialog's footer Cancel is
              disabled while the panel is open (DialogActions disables it on rollbackOpen),
              so without one here the panel offers no visible way out — the only Cancel on
              screen is switched off, next to actions that are live.

              It is escapable, though: <Dialog> sets no disableEscapeKeyDown, so Escape and
              a backdrop click both reach onClose. Verified 2026-12-16 against the deployed
              build, which predates this button — Escape closed the dialog. So this is not
              the dead end an earlier version of this comment claimed; the defect is that
              dismissal is invisible and unreachable by pointer, not that it is impossible.
              It still needs the button, because Escape is not offered on touch and a
              disabled Cancel beside enabled buttons reads as "this cannot be closed". */}
          <Stack direction="row" spacing={1} justifyContent="flex-end">
            <Button size="small" onClick={onClose}>Cancel</Button>
          </Stack>
        </>
      ) : (
        <>
          <Typography variant="body2">
            Roll the control plane back from <strong>{plan.currentVersion}</strong> to{' '}
            <strong>{plan.rollbackTarget}</strong>.
          </Typography>

          {plan.windowNote && (
            <Typography variant="caption" color="text.secondary">
              {/* Trim and supply the space here rather than trusting the backend's.
                  Both notes it sends already begin with one, so stripping leading
                  whitespace glued the note to the label — the live panel read
                  "Window measured(from the upgrade Tesserak performed)". Normalising
                  on this side keeps the spacing right whichever side changes. */}
              Window measured {plan.windowNote.trim()}
            </Typography>
          )}

          {plan.needsExtendedPolicy && (
            <Alert severity="warning">
              <Stack spacing={1}>
                <Typography variant="body2">
                  <strong>{plan.rollbackTarget}</strong> is in extended support and this
                  cluster's upgrade policy is <strong>{plan.currentPolicy || 'unknown'}</strong>.
                  AWS requires the policy to be set to EXTENDED before the rollback; change it in
                  the cluster settings first, or AWS will reject the request.
                </Typography>
                {/* This is a cost disclosure, not a formality. AWS charges per
                    cluster-hour while a cluster runs in extended support, and the
                    rollback is what puts it there. Saying "the policy must be EXTENDED"
                    without saying what EXTENDED costs would be the disclosure the
                    product owes the customer and withholds. */}
                <Typography variant="body2">
                  <strong>This costs money.</strong> Extended support is billed per cluster-hour
                  for as long as the cluster stays on {plan.rollbackTarget}, and AWS does not
                  switch it off automatically. Rolling back to a version under standard support,
                  or upgrading forward again, stops the charge.
                </Typography>
              </Stack>
            </Alert>
          )}

          {plan.nodeGroupsToReplace.length > 0 && (
            <Alert severity="warning">
              <Stack spacing={1}>
                <Typography variant="body2">
                  Node group {plan.nodeGroupsToReplace.length === 1 ? '' : 's'}{' '}
                  {plan.nodeGroupsToReplace.map((n) => `“${n}”`).join(', ')} {plan.nodeGroupsToReplace.length === 1 ? 'is' : 'are'} on
                  a newer version than {plan.rollbackTarget}. Roll {plan.nodeGroupsToReplace.length === 1 ? 'it' : 'them'} back and
                  wait for each to settle before rolling the control plane.
                </Typography>
                <Typography variant="caption">
                  Rolling the control plane back first would leave kubelet newer than the API
                  server, which Kubernetes does not support. Rolling a node group back drains
                  and replaces its nodes.
                </Typography>
                <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap">
                  {plan.nodeGroupsToReplace.map((n) => {
                    const inFlight = isNgInProgress(n);
                    return (
                      <Button
                        key={n}
                        size="small"
                        variant="outlined"
                        disabled={busy || ngBusy !== null || inFlight}
                        onClick={() => rollBackNodeGroup(n)}
                      >
                        {ngBusy === n
                          ? 'Rolling back…'
                          : inFlight
                            ? `Rolling “${n}” back (in progress)…`
                            : `Roll “${n}” back to ${plan.rollbackTarget}`}
                      </Button>
                    );
                  })}
                </Stack>
                {hasNgInProgress && (
                  <Typography variant="caption" color="text.secondary">
                    Waiting for AWS to finish rolling node group(s) back — checking rollback plan every 5 seconds.
                  </Typography>
                )}
                <FormControlLabel
                  control={
                    <Checkbox
                      size="small"
                      checked={confirmed}
                      onChange={(e) => setConfirmed(e.target.checked)}
                    />
                  }
                  label="These node groups have settled on the target version"
                />
              </Stack>
            </Alert>
          )}

          <Alert severity="info">
            Add-ons are <strong>not</strong> rolled back. Their versions stay where the upgrade
            put them and are managed separately.
          </Alert>

          {error && <Alert severity="error">{error}</Alert>}

          <Stack direction="row" spacing={1} justifyContent="flex-end">
            <Button size="small" onClick={onClose}>Cancel</Button>
            <Button
              size="small"
              variant="contained"
              color="warning"
              onClick={go}
              disabled={busy || (plan.nodeGroupsToReplace.length > 0 && !confirmed)}
            >
              {busy ? 'Starting…' : `Roll back to ${plan.rollbackTarget}`}
            </Button>
          </Stack>
        </>
      )}
    </Stack>
  );
};

const ClusterUpgradeDialog: React.FC<Props> = ({
  clusterName,
  region,
  accountId,
  open,
  onClose,
  onStarted,
}) => {
  const [plan, setPlan] = useState<UpgradePlan | null>(null);
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [loadError, setLoadError] = useState('');
  const [submitError, setSubmitError] = useState('');
  const [ngBusy, setNgBusy] = useState<string | null>(null);
  const [rollbackOpen, setRollbackOpen] = useState(false);
  const [result, setResult] = useState<UpgradeResult | null>(null);
  /* Which direction produced `result`. The progress view and its polling are shared
     between the two, but "The upgrade to 1.36 completed" is the wrong sentence for a
     rollback, and the trailing note tells the operator to bring node groups *up* to
     the target — advice that inverts when the target is a lower version. */
  const [startedKind, setStartedKind] = useState<'upgrade' | 'rollback'>('upgrade');
  const [update, setUpdate] = useState<UpdateState | null>(null);

  const loadPlan = useCallback(async () => {
    setLoading(true);
    setLoadError('');
    setSubmitError('');
    try {
      const query = new URLSearchParams();
      if (region) query.set('region', region);
      if (accountId) query.set('account_id', accountId);
      const suffix = query.toString() ? `?${query.toString()}` : '';
      const data = await request<UpgradePlan>(
        `/clusters/${encodeURIComponent(clusterName)}/upgrade-plan${suffix}`,
      );
      if (!data || typeof data !== 'object' || !('clusterName' in data)) {
        throw new Error('The upgrade plan came back in an unexpected shape.');
      }
      setPlan(data);
    } catch (err) {
      setLoadError(errorMessage(err) || 'Could not load the upgrade plan.');
      setPlan(null);
    } finally {
      setLoading(false);
    }
  }, [clusterName, region, accountId]);

  useEffect(() => {
    if (open) {
      setResult(null);
      setSubmitError('');
      loadPlan();
    }
  }, [open, loadPlan]);

  // Declared before `start` uses it. It works either way because `start` only runs
  // after render, but a reference above its own declaration is a trap for the next
  // edit.
  const controlPlane = plan?.steps.find((s) => s.kind === 'control_plane');
  const nodeGroups = plan?.steps.filter((s) => s.kind === 'nodegroup') ?? [];
  /** Groups listed as behind that the upgrade path will refuse — a launch template,
   *  or a group still settling. The advisory below counts them separately, because
   *  "2 node groups are behind, upgrade each one" is wrong when one has no button. */
  const blockedNodeGroups = nodeGroups.filter((s) => s.status !== 'available').length;
  // A plan can be available with no control-plane step at all — that is the state
  // immediately after a successful control plane upgrade, when the node groups and
  // add-ons are what is left. Everything below that names a control plane target has
  // to branch on this, or the dialog offers to move the control plane to the version
  // it is already on and the backend rejects the call.
  const hasControlPlaneWork = Boolean(controlPlane);

  /** Update one EKS add-on. `resolveConflicts` is not sent: the backend defaults
   *  to PRESERVE, and overwriting a customer's add-on configuration is a change
   *  they did not ask for and may not be able to undo. */
  const upgradeAddon = async (step: UpgradeStep) => {
    setNgBusy(step.name);
    setSubmitError('');
    try {
      await request(
        `/clusters/${encodeURIComponent(clusterName)}/addons/upgrade${accountQuery()}`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ addonName: step.name }),
        },
      );
      loadPlan();
    } catch (err) {
      setSubmitError(errorMessage(err) || `Could not update add-on ${step.name}.`);
    } finally {
      setNgBusy(null);
    }
  };

  const accountQuery = (extra?: Record<string, string>) => {
    const query = new URLSearchParams();
    if (region) query.set('region', region);
    if (accountId) query.set('account_id', accountId);
    Object.entries(extra || {}).forEach(([k, v]) => query.set(k, v));
    const s = query.toString();
    return s ? `?${s}` : '';
  };

  /** Upgrade one node group. Node groups do not follow the control plane, so
   *  without this the plan lists work the user has no way to start. */
  const upgradeNodeGroup = async (step: UpgradeStep) => {
    setNgBusy(step.nodegroupName);
    setSubmitError('');
    try {
      await request(
        `/clusters/${encodeURIComponent(clusterName)}/nodegroups/${encodeURIComponent(
          step.nodegroupName,
        )}/upgrade${accountQuery()}`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ targetVersion: step.targetVersion }),
        },
      );
      // Reload so the step's status comes from AWS rather than being assumed.
      loadPlan();
    } catch (err) {
      setSubmitError(errorMessage(err) || `Could not upgrade node group ${step.nodegroupName}.`);
    } finally {
      setNgBusy(null);
    }
  };

  const start = async () => {
    if (!plan) return;
    setSubmitting(true);
    setSubmitError('');
    try {
      const query = new URLSearchParams();
      if (region) query.set('region', region);
      if (accountId) query.set('account_id', accountId);
      const suffix = query.toString() ? `?${query.toString()}` : '';
      const data = await request<UpgradeResult>(
        `/clusters/${encodeURIComponent(clusterName)}/upgrade${suffix}`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          // Post the plan's own control-plane target, not `latestVersion`. The
          // backend computes the next version above the cluster; sending `latest`
          // here would quietly undo that and offer a multi-minor jump.
          body: JSON.stringify({ targetVersion: controlPlane?.targetVersion || plan.latestVersion }),
        },
      );
      setStartedKind('upgrade');
      setResult(data);
      onStarted?.(data);
    } catch (err) {
      setSubmitError(errorMessage(err) || 'The upgrade could not be started.');
    } finally {
      setSubmitting(false);
    }
  };

  // Poll the one AWS update the dialog started. Without this the user could begin
  // an irreversible control-plane upgrade and then have no way to see how it went,
  // which is worse than not offering it.
  useEffect(() => {
    if (!open || !result?.updateId) return;
    if (TERMINAL_UPDATE_STATUSES.includes((update?.status || '').toUpperCase())) return;

    const abort = new AbortController();
    let timer: ReturnType<typeof setTimeout>;

    const poll = async () => {
      try {
        const data = await request<{ update?: { status?: string; errors?: { errorCode?: string; errorMessage?: string }[] } }>(
          `/clusters/${encodeURIComponent(clusterName)}/upgrade-status${accountQuery({ update_id: result.updateId })}`,
          { signal: abort.signal },
        );
        if (abort.signal.aborted) return;
        setUpdate(data?.update || null);
      } catch {
        // A transient poll failure must not stop the polling or alarm the user;
        // the next tick retries, and the terminal-state check above ends it.
      }
    };

    poll();
    timer = setInterval(poll, POLL_INTERVAL_MS);
    return () => {
      abort.abort();
      clearInterval(timer);
    };
  }, [open, result, clusterName, accountId, region, update?.status]);

  const isTerminal = TERMINAL_UPDATE_STATUSES.includes((update?.status || '').toUpperCase());
  const updateErrors = update?.errors || [];
  const rolling = startedKind === 'rollback';
  // Capitalised for the title, lower case inside a sentence.
  const noun = rolling ? 'Rollback' : 'Upgrade';
  const gerund = rolling ? 'rolling back' : 'upgrading';

  return (
    <Dialog open={open} onClose={onClose} maxWidth="sm" fullWidth>
      <DialogTitle>
        {result
          ? isTerminal
            ? (update?.status || '').toUpperCase() === 'FAILED'
              ? `${noun} failed`
              : `${noun} complete`
            : `${noun} in progress`
          : controlPlane
          ? `Upgrade ${clusterName} to ${controlPlane.targetVersion}`
          : `Upgrade ${clusterName}`}
      </DialogTitle>

      <DialogContent dividers>
        {result ? (
          <Stack spacing={2}>
            <Alert severity={isTerminal ? ((update?.status || '').toUpperCase() === 'FAILED' ? 'error' : 'success') : 'info'}>
              {isTerminal
                ? (update?.status || '').toUpperCase() === 'FAILED'
                  ? `The ${gerund} to ${result.toVersion} failed.`
                  : `The ${gerund} to ${result.toVersion} completed.`
                : `AWS is ${gerund} to ${result.toVersion}. The cluster stays usable while it runs.`}
            </Alert>

            {!isTerminal && <LinearProgress />}

            {updateErrors.length > 0 && (
              <Stack spacing={0.5}>
                {updateErrors.map((e, i) => (
                  <Typography key={i} variant="caption" color="error">
                    {e.errorCode}: {e.errorMessage}
                  </Typography>
                ))}
              </Stack>
            )}

            <Stack direction="row" spacing={1} flexWrap="wrap">
              <Chip size="small" label={`${result.fromVersion} → ${result.toVersion}`} />
              {result.updateId && (
                <Chip size="small" variant="outlined" label={`Update ${result.updateId}`} />
              )}
              <Chip
                size="small"
                variant="outlined"
                label={update?.status || result.status || 'InProgress'}
              />
            </Stack>

            {isTerminal && (update?.status || '').toUpperCase() !== 'FAILED' && (
              <>
                <Typography variant="body2" color="text.secondary">
                  {rolling ? (
                    <>
                      Add-ons are never rolled back, so they stay on the version the upgrade left
                      them at — check each one still suits {result.toVersion}. Node groups had to be
                      brought down first; rolling the control plane back ahead of them would leave
                      kubelet newer than the API server.
                    </>
                  ) : (
                    <>
                      Node groups do not upgrade with the control plane. Bring each node group up to{' '}
                      {result.toVersion} separately from the plan.
                    </>
                  )}
                </Typography>
                {/* The drift comparison includes `version`, so the stored state is
                    now behind AWS and the Clusters list will say "Needs Sync" until
                    the user runs State Sync. Writing the target into local state
                    now would claim a version the cluster does not have yet, so the
                    flag is left to do its job and the cause is named instead. */}
                <Typography variant="caption" color="text.secondary">
                  The State Sync column will show “Needs Sync” until you run State Sync —
                  expected, since the stored version is now behind AWS.
                </Typography>
              </>
            )}
          </Stack>
        ) : loading ? (
          <Box>
            <LinearProgress />
            <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
              Reading the cluster and the supported versions…
            </Typography>
          </Box>
        ) : loadError ? (
          <Alert severity="error" action={<Button size="small" onClick={loadPlan}>Retry</Button>}>
            {loadError}
          </Alert>
        ) : rollbackOpen ? (
          <RollbackPanel
            clusterName={clusterName}
            query={accountQuery()}
            onClose={() => setRollbackOpen(false)}
            onDone={(data) => {
              /* Lift the rollback into the same progress view the upgrade uses, rather
                 than handing it straight to the page. It used to go only to the page,
                 which closes the dialog on `onStarted` — so the operator pressed a
                 button that starts a multi-minute recovery operation and the dialog
                 simply vanished, leaving no way to see whether it ran. The comment on
                 the polling effect below makes exactly that argument for the upgrade
                 path; it applies at least as strongly to a rollback, which someone
                 starts during an incident. */
              setStartedKind('rollback');
              setResult(data);
              onStarted?.(data);
            }}
          />
        ) : !plan ? null : (!plan.upgradeAvailable && plan.steps.length === 0) ? (
          <Stack spacing={2}>
            <Alert severity="info">{noWorkReason(plan)}</Alert>
            <PlanWarnings warnings={plan.warnings} />
            {/* An un-upgradable cluster is exactly where someone looks for an undo,
                so the rollback control stays reachable here rather than vanishing
                with the upgrade path. */}
            <Button size="small" variant="outlined" onClick={() => setRollbackOpen(true)}>
              Check rollback eligibility
            </Button>
          </Stack>
        ) : (
          <Stack spacing={2}>
            {!plan.upgradeAvailable && <Alert severity="info">{noWorkReason(plan)}</Alert>}
            <PlanWarnings warnings={plan.warnings} />
            <Typography variant="body2">
              {hasControlPlaneWork ? (
                <>
                  This moves the control plane from{' '}
                  <strong>{plan.currentVersion || 'an unknown version'}</strong> to{' '}
                  <strong>{controlPlane?.targetVersion || plan.latestVersion}</strong>. One hop per
                  upgrade — a cluster several versions behind moves one minor version at a time.
                </>
              ) : (
                <>
                  The control plane is already on{' '}
                  <strong>{plan.currentVersion || 'an unknown version'}</strong>. These are the{' '}
                  node groups and add-ons still behind it. Upgrade the control plane first if it
                  is behind, then work down this list.
                </>
              )}
            </Typography>

            <Divider />

            <Stack spacing={1}>
              <Typography variant="subtitle2">What this covers</Typography>
              {plan.steps.map((step, idx) => {
                const chip = statusChip(step.status);
                return (
                  <Stack
                    key={`${step.kind}-${step.name}-${idx}`}
                    direction="row"
                    spacing={1}
                    alignItems="center"
                    justifyContent="space-between"
                  >
                    <Typography variant="body2">
                      {STEP_LABEL[step.kind] || step.kind}
                      {step.kind === 'nodegroup' && step.nodegroupName ? ` — ${step.nodegroupName}` : ''}
                      {/* The add-on's own name lives in `name`, not `nodegroupName`.
                          Rendering only the label showed every add-on step as
                          "Add-on" with nothing identifying which one. */}
                      {step.kind === 'addon' && step.name ? ` — ${step.name}` : ''}
                      {step.currentVersion && step.targetVersion ? (
                        <Typography component="span" variant="body2" color="text.secondary">
                          {' '}
                          ({step.currentVersion} → {step.targetVersion})
                        </Typography>
                      ) : null}
                      {step.reason && (
                        <Typography component="span" variant="caption" color="text.secondary">
                          {' '}
                          — {step.reason}
                        </Typography>
                      )}
                    </Typography>
                    <Stack direction="row" spacing={0.5} alignItems="center">
                      {step.kind === 'nodegroup' && step.status === 'available' && !result && (
                        <Button
                          size="small"
                          variant="outlined"
                          disabled={ngBusy === step.nodegroupName || submitting}
                          onClick={() => upgradeNodeGroup(step)}
                        >
                          {ngBusy === step.nodegroupName ? 'Starting…' : 'Upgrade'}
                        </Button>
                      )}
                      {step.kind === 'addon' && step.status === 'available' && !result && (
                        <Button
                          size="small"
                          variant="outlined"
                          disabled={ngBusy === step.name || submitting}
                          onClick={() => upgradeAddon(step)}
                        >
                          {ngBusy === step.name ? 'Starting…' : 'Update'}
                        </Button>
                      )}
                      <Chip
                        size="small"
                        label={chip.label}
                        sx={{ bgcolor: chip.bg, color: chip.fg, fontWeight: 600, height: 20 }}
                      />
                    </Stack>
                  </Stack>
                );
              })}
              {nodeGroups.length > 0 && (
                <Alert severity="info">
                  {nodeGroups.length} node {nodeGroups.length === 1 ? 'group is' : 'groups are'} behind
                  {blockedNodeGroups > 0
                    ? `, and ${blockedNodeGroups} of them cannot be moved from here — read its reason on the row below`
                    : ''}
                  {hasControlPlaneWork
                    ? '. Upgrades apply to the control plane only — upgrade each node group separately once the control plane is back to ACTIVE.'
                    : '. Use Upgrade on each row to take it across.'}
                </Alert>
              )}
            </Stack>

            <Divider />

            <Stack direction="row" alignItems="center" justifyContent="space-between">
              <Typography variant="caption" color="text.secondary">
                Need to undo an upgrade? Rollback is only available within 7 days of an
                in-place upgrade completing.
              </Typography>
              <Button size="small" variant="outlined" onClick={() => setRollbackOpen(true)}>
                Roll back…
              </Button>
            </Stack>

            {submitError && <Alert severity="error">{submitError}</Alert>}
          </Stack>
        )}
      </DialogContent>

      <DialogActions>
        {/* Suppressed only while the panel is actually on screen. `rollbackOpen` stays
            true after a rollback starts, because the panel is what started it — gating
            on it alone left the footer button disabled in the result view, so an
            operator who had just rolled the control plane back had no enabled way to
            close the dialog. `!result` is what says the panel has given way to the
            progress view. */}
        <Button onClick={onClose} disabled={submitting || (rollbackOpen && !result)}>
          {result ? 'Close' : 'Cancel'}
        </Button>
        {!result && !rollbackOpen && plan?.upgradeAvailable && hasControlPlaneWork && (
          <Button
            variant="contained"
            onClick={start}
            disabled={submitting || loading}
            startIcon={submitting ? <LinearProgress sx={{ width: 14 }} /> : undefined}
          >
            {submitting ? 'Starting…' : `Upgrade to ${controlPlane?.targetVersion || plan.latestVersion}`}
          </Button>
        )}
      </DialogActions>
    </Dialog>
  );
};

export default ClusterUpgradeDialog;