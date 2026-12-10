import { ClusterNodegroup } from './NodeGroupDetailsDialog';

export interface TaintDraft {
  key: string;
  value: string;
  effect: 'NO_SCHEDULE' | 'PREFER_NO_SCHEDULE' | 'NO_EXECUTE';
}

export interface LabelRow {
  key: string;
  value: string;
}

export interface NodeGroupEditDraft {
  minSize: number;
  desiredSize: number;
  maxSize: number;
  labels: LabelRow[];
  taints: TaintDraft[];
  tags: LabelRow[];
  maxUnavailable: number;
  maxUnavailablePercentage: number;
  /** Which of the two above the group currently uses; the other is sent as-is. */
  unavailableMode: 'count' | 'percentage';
  updateStrategy: 'DEFAULT' | 'MINIMAL';
  nodeRepairEnabled: boolean;
}

export const TAINT_EFFECTS: TaintDraft['effect'][] = ['NO_SCHEDULE', 'PREFER_NO_SCHEDULE', 'NO_EXECUTE'];

/** Tags whose keys belong to EKS; the backend refuses to remove these. */
export const isReservedTagKey = (key: string): boolean => key.startsWith('eks:');

const toRows = (record?: Record<string, string>): LabelRow[] =>
  Object.entries(record || {}).map(([key, value]) => ({ key, value }));

export function buildNodegroupEditDraft(ng: ClusterNodegroup): NodeGroupEditDraft {
  const percentage = ng.updateConfig?.maxUnavailablePercentage;
  return {
    minSize: ng.scalingConfig?.minSize ?? 1,
    desiredSize: ng.scalingConfig?.desiredSize ?? 2,
    maxSize: ng.scalingConfig?.maxSize ?? 4,
    labels: toRows(ng.labels),
    taints: (ng.taints || []).map((t) => ({
      key: t.key || '',
      value: t.value || '',
      effect: (TAINT_EFFECTS.includes((t.effect || 'NO_SCHEDULE') as TaintDraft['effect'])
        ? t.effect
        : 'NO_SCHEDULE') as TaintDraft['effect'],
    })),
    tags: toRows(ng.tags),
    maxUnavailable: ng.updateConfig?.maxUnavailable ?? 1,
    maxUnavailablePercentage: percentage ?? 20,
    unavailableMode: percentage !== undefined ? 'percentage' : 'count',
    updateStrategy: (ng.updateConfig?.updateStrategy as 'DEFAULT' | 'MINIMAL') || 'DEFAULT',
    nodeRepairEnabled: Boolean(ng.nodeRepairConfig?.enabled),
  };
}

export interface DraftErrors {
  scaling?: string;
  labels?: string;
  taints?: string;
  tags?: string;
}

// Single characters are valid keys ("k"), and a DNS-style prefix may precede the name
// ("example.com/name"); both must end on an alphanumeric.
const LABEL_KEY_RE = /^[A-Za-z0-9](?:[-A-Za-z0-9_.\/]*[A-Za-z0-9])?$/;

export function validateNodegroupEditDraft(draft: NodeGroupEditDraft): DraftErrors {
  const errors: DraftErrors = {};

  if (draft.minSize > draft.desiredSize || draft.desiredSize > draft.maxSize) {
    errors.scaling = 'Scaling must satisfy min ≤ desired ≤ max.';
  }
  if (draft.maxSize < 1) {
    errors.scaling = 'Max size must be at least 1.';
  }

  const seenLabels = new Set<string>();
  for (const row of draft.labels) {
    if (!row.key.trim()) {
      errors.labels = 'Label keys cannot be empty.';
      break;
    }
    if (!LABEL_KEY_RE.test(row.key.trim())) {
      errors.labels = `Invalid label key "${row.key}". Use alphanumerics with - _ . / separators.`;
      break;
    }
    if (seenLabels.has(row.key.trim())) {
      errors.labels = `Duplicate label key "${row.key}".`;
      break;
    }
    seenLabels.add(row.key.trim());
  }

  const seenTaints = new Set<string>();
  for (const taint of draft.taints) {
    if (!taint.key.trim()) {
      errors.taints = 'Taint keys cannot be empty.';
      break;
    }
    if (!LABEL_KEY_RE.test(taint.key.trim())) {
      errors.taints = `Invalid taint key "${taint.key}".`;
      break;
    }
    // Empty value is legal in Kubernetes; the triple (key, value, effect) must be unique.
    const triple = `${taint.key.trim()}|${taint.value}|${taint.effect}`;
    if (seenTaints.has(triple)) {
      errors.taints = `Duplicate taint "${taint.key}=${taint.value}:${taint.effect}".`;
      break;
    }
    seenTaints.add(triple);
  }

  const seenTags = new Set<string>();
  for (const row of draft.tags) {
    if (!row.key.trim()) {
      errors.tags = 'Tag keys cannot be empty.';
      break;
    }
    if (seenTags.has(row.key.trim())) {
      errors.tags = `Duplicate tag key "${row.key}".`;
      break;
    }
    seenTags.add(row.key.trim());
  }

  return errors;
}

/** Rows the user added, changed, or removed relative to the original node group. */
export function isNodegroupEditDirty(draft: NodeGroupEditDraft, original: NodeGroupEditDraft): boolean {
  const rowsDiffer = (a: LabelRow[], b: LabelRow[]): boolean => {
    if (a.length !== b.length) return true;
    const am = new Map(a.map((r) => [r.key, r.value]));
    const bm = new Map(b.map((r) => [r.key, r.value]));
    return a.some((r) => bm.get(r.key) !== r.value);
  };

  return (
    draft.minSize !== original.minSize ||
    draft.desiredSize !== original.desiredSize ||
    draft.maxSize !== original.maxSize ||
    rowsDiffer(draft.labels, original.labels) ||
    draft.taints.length !== original.taints.length ||
    draft.taints.some(
      (t, i) =>
        t.key !== original.taints[i]?.key ||
        t.value !== original.taints[i]?.value ||
        t.effect !== original.taints[i]?.effect
    ) ||
    rowsDiffer(draft.tags, original.tags) ||
    draft.maxUnavailable !== original.maxUnavailable ||
    draft.maxUnavailablePercentage !== original.maxUnavailablePercentage ||
    draft.unavailableMode !== original.unavailableMode ||
    draft.updateStrategy !== original.updateStrategy ||
    draft.nodeRepairEnabled !== original.nodeRepairEnabled
  );
}

export interface NodeGroupUpdatePayload {
  labels?: Record<string, string>;
  taints?: Array<{ key: string; value: string; effect: string }>;
  tags?: Record<string, string>;
  maxUnavailable?: number;
  maxUnavailablePercentage?: number;
  updateStrategy?: string;
  nodeRepairEnabled?: boolean;
  minSize?: number;
  desiredSize?: number;
  maxSize?: number;
}

/**
 * Build the PATCH body. Only sections that actually changed are sent — the backend
 * diffs again, but not resending untouched sections keeps the request honest and the
 * update history readable.
 */
export function buildNodegroupUpdatePayload(
  draft: NodeGroupEditDraft,
  original: NodeGroupEditDraft
): NodeGroupUpdatePayload {
  const payload: NodeGroupUpdatePayload = {};

  if (
    draft.minSize !== original.minSize ||
    draft.desiredSize !== original.desiredSize ||
    draft.maxSize !== original.maxSize
  ) {
    payload.minSize = draft.minSize;
    payload.desiredSize = draft.desiredSize;
    payload.maxSize = draft.maxSize;
  }

  const rowsToRecord = (rows: LabelRow[]): Record<string, string> =>
    Object.fromEntries(rows.map((r) => [r.key.trim(), r.value]));

  if (JSON.stringify(rowsToRecord(draft.labels)) !== JSON.stringify(rowsToRecord(original.labels))) {
    payload.labels = rowsToRecord(draft.labels);
  }

  if (JSON.stringify(draft.taints) !== JSON.stringify(original.taints)) {
    payload.taints = draft.taints;
  }

  if (JSON.stringify(rowsToRecord(draft.tags)) !== JSON.stringify(rowsToRecord(original.tags))) {
    payload.tags = rowsToRecord(draft.tags);
  }

  if (
    draft.updateStrategy !== original.updateStrategy ||
    draft.unavailableMode !== original.unavailableMode ||
    (draft.unavailableMode === 'count' && draft.maxUnavailable !== original.maxUnavailable) ||
    (draft.unavailableMode === 'percentage' && draft.maxUnavailablePercentage !== original.maxUnavailablePercentage)
  ) {
    payload.updateStrategy = draft.updateStrategy;
    if (draft.unavailableMode === 'count') {
      payload.maxUnavailable = draft.maxUnavailable;
    } else {
      payload.maxUnavailablePercentage = draft.maxUnavailablePercentage;
    }
  }

  if (draft.nodeRepairEnabled !== original.nodeRepairEnabled) {
    payload.nodeRepairEnabled = draft.nodeRepairEnabled;
  }

  return payload;
}

/** Fold a successful update back into the displayed node group so the popup reflects it. */
export function applyEditToNodegroup(ng: ClusterNodegroup, payload: NodeGroupUpdatePayload): ClusterNodegroup {
  return {
    ...ng,
    labels: payload.labels ?? ng.labels,
    taints: payload.taints ? payload.taints.map((t) => ({ ...t })) : ng.taints,
    // Rebuild rather than merge: spreading over the old map would keep showing tags the
    // user just deleted until a refetch replaced the object.
    tags: payload.tags ? { ...payload.tags } : ng.tags,
    updateConfig: {
      ...(ng.updateConfig || {}),
      ...(payload.maxUnavailable !== undefined
        ? { maxUnavailable: payload.maxUnavailable }
        : payload.maxUnavailablePercentage !== undefined
        ? { maxUnavailablePercentage: payload.maxUnavailablePercentage }
        : {}),
      ...(payload.updateStrategy ? { updateStrategy: payload.updateStrategy } : {}),
    },
    nodeRepairConfig: {
      ...(ng.nodeRepairConfig || {}),
      ...(payload.nodeRepairEnabled !== undefined ? { enabled: payload.nodeRepairEnabled } : {}),
    },
    scalingConfig:
      payload.minSize !== undefined
        ? { minSize: payload.minSize, desiredSize: payload.desiredSize, maxSize: payload.maxSize }
        : ng.scalingConfig,
  };
}