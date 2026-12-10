import {
  applyEditToNodegroup,
  buildNodegroupEditDraft,
  buildNodegroupUpdatePayload,
  isNodegroupEditDirty,
  isReservedTagKey,
  validateNodegroupEditDraft,
} from './nodegroupEditUtils';
import { ClusterNodegroup } from './NodeGroupDetailsDialog';

const NG: ClusterNodegroup = {
  nodegroupName: 'tesserak-ng',
  scalingConfig: { minSize: 1, desiredSize: 2, maxSize: 4 },
  labels: { workload: 'general', dropped: 'old' },
  taints: [{ key: 'dedicated', value: 'gpu', effect: 'NO_SCHEDULE' }],
  tags: { ManagedBy: 'Tesserak' },
  updateConfig: { maxUnavailable: 1, updateStrategy: 'DEFAULT' },
  nodeRepairConfig: { enabled: false },
};

describe('nodegroupEditUtils', () => {
  it('seeds a draft from the live node group, keeping the percentage form when present', () => {
    const draft = buildNodegroupEditDraft(NG);
    expect(draft.minSize).toBe(1);
    expect(draft.desiredSize).toBe(2);
    expect(draft.labels).toEqual([
      { key: 'workload', value: 'general' },
      { key: 'dropped', value: 'old' },
    ]);
    expect(draft.unavailableMode).toBe('count');
    expect(draft.nodeRepairEnabled).toBe(false);
  });

  it('detects the percentage form instead of defaulting to a count', () => {
    const draft = buildNodegroupEditDraft({
      ...NG,
      updateConfig: { maxUnavailablePercentage: 30, updateStrategy: 'MINIMAL' },
    });
    expect(draft.unavailableMode).toBe('percentage');
    expect(draft.maxUnavailablePercentage).toBe(30);
  });

  it('normalises an unrecognised taint effect to NO_SCHEDULE', () => {
    const draft = buildNodegroupEditDraft({
      ...NG,
      taints: [{ key: 'odd', value: 'v', effect: 'SOMETHING_ELSE' as any }],
    });
    expect(draft.taints[0].effect).toBe('NO_SCHEDULE');
  });

  it('reports a clean draft as not dirty and sends an empty payload', () => {
    const original = buildNodegroupEditDraft(NG);
    const draft = buildNodegroupEditDraft(NG);
    expect(isNodegroupEditDirty(draft, original)).toBe(false);
    expect(buildNodegroupUpdatePayload(draft, original)).toEqual({});
  });

  it('sends only the changed section when a single label changes', () => {
    const original = buildNodegroupEditDraft(NG);
    const draft = { ...original, labels: [...original.labels, { key: 'added', value: 'y' }] };
    expect(buildNodegroupUpdatePayload(draft, original)).toEqual({
      labels: { workload: 'general', dropped: 'old', added: 'y' },
    });
  });

  it('reorders-safe: label order alone is not a change', () => {
    const original = buildNodegroupEditDraft(NG);
    const draft = { ...original, labels: [...original.labels].reverse() };
    expect(isNodegroupEditDirty(draft, original)).toBe(false);
  });

  it('removing a label row is a change, not a blank value', () => {
    const original = buildNodegroupEditDraft(NG);
    const draft = { ...original, labels: original.labels.filter((r) => r.key !== 'dropped') };
    expect(isNodegroupEditDirty(draft, original)).toBe(true);
    expect(buildNodegroupUpdatePayload(draft, original)).toEqual({
      labels: { workload: 'general' },
    });
  });

  it('sends scaling only when sizes move', () => {
    const original = buildNodegroupEditDraft(NG);
    expect(buildNodegroupUpdatePayload({ ...original, desiredSize: 5 }, original)).toEqual({
      minSize: 1,
      desiredSize: 5,
      maxSize: 4,
    });
  });

  it('keeps the count/percentage pair consistent with the selected mode', () => {
    const original = buildNodegroupEditDraft(NG);
    const payload = buildNodegroupUpdatePayload(
      { ...original, unavailableMode: 'percentage', maxUnavailablePercentage: 25, updateStrategy: 'MINIMAL' },
      original
    );
    expect(payload.updateStrategy).toBe('MINIMAL');
    expect(payload.maxUnavailablePercentage).toBe(25);
    expect(payload.maxUnavailable).toBeUndefined();
  });

  it('flags a taint toggle as dirty', () => {
    const original = buildNodegroupEditDraft(NG);
    expect(isNodegroupEditDirty({ ...original, nodeRepairEnabled: true }, original)).toBe(true);
    expect(buildNodegroupUpdatePayload({ ...original, nodeRepairEnabled: true }, original)).toEqual({
      nodeRepairEnabled: true,
    });
  });

  it('rejects an out-of-order scaling config', () => {
    const draft = { ...buildNodegroupEditDraft(NG), minSize: 5, desiredSize: 2, maxSize: 4 };
    expect(validateNodegroupEditDraft(draft).scaling).toBeTruthy();
  });

  it('rejects duplicate and malformed label keys', () => {
    const base = buildNodegroupEditDraft(NG);
    expect(validateNodegroupEditDraft({ ...base, labels: [{ key: 'a', value: '1' }, { key: 'a', value: '2' }] }).labels)
      .toBeTruthy();
    expect(validateNodegroupEditDraft({ ...base, labels: [{ key: '!!bad', value: '1' }] }).labels).toBeTruthy();
  });

  it('allows an empty taint value but rejects a duplicate triple', () => {
    const base = buildNodegroupEditDraft(NG);
    expect(validateNodegroupEditDraft({ ...base, taints: [{ key: 'k', value: '', effect: 'NO_SCHEDULE' }] }).taints)
      .toBeUndefined();
    const dup = { key: 'k', value: 'v', effect: 'NO_SCHEDULE' as const };
    expect(validateNodegroupEditDraft({ ...base, taints: [dup, dup] }).taints).toBeTruthy();
  });

  it('treats eks: tag keys as reserved', () => {
    expect(isReservedTagKey('eks:cluster-name')).toBe(true);
    expect(isReservedTagKey('ManagedBy')).toBe(false);
  });

  it('drops removed tags from the optimistic update instead of merging them back', () => {
    const ng = { ...NG, tags: { ManagedBy: 'Tesserak', Team: 'core' } };
    const updated = applyEditToNodegroup(ng, { tags: { ManagedBy: 'Tesserak' } });
    expect(updated.tags).toEqual({ ManagedBy: 'Tesserak' });
    expect(updated.tags).not.toHaveProperty('Team');
  });

  it('never sends an untouched odd-effect taint, even when a label changes', () => {
    const odd = {
      ...NG,
      taints: [{ key: 'odd', value: 'v', effect: 'WeirdEffect' as any }],
    };
    const original = buildNodegroupEditDraft(odd);
    const draft = { ...original, labels: [{ key: 'workload', value: 'changed' }] };
    expect(buildNodegroupUpdatePayload(draft, original)).toEqual({
      labels: { workload: 'changed' },
    });
  });

  it('folds a successful update back into the displayed node group', () => {
    const updated = applyEditToNodegroup(NG, {
      labels: { workload: 'gpu' },
      nodeRepairEnabled: true,
      updateStrategy: 'MINIMAL',
      maxUnavailable: 2,
    });
    expect(updated.labels).toEqual({ workload: 'gpu' });
    expect(updated.nodeRepairConfig?.enabled).toBe(true);
    expect(updated.updateConfig).toEqual({ maxUnavailable: 2, updateStrategy: 'MINIMAL' });
    // Untouched sections survive the patch rather than being cleared.
    expect(updated.taints).toEqual(NG.taints);
    expect(updated.scalingConfig).toEqual(NG.scalingConfig);
  });
});