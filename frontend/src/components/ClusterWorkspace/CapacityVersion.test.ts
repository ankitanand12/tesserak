/**
 * The version comparator decides whether a Fleet row gets an Upgrade button, so
 * a wrong answer here is user-visible: a button on a cluster that is already
 * current, or no button on one that is behind.
 *
 * Two shapes reach it and they are not the same shape. The EKS catalog returns
 * "1.34"; the collector returns the kubelet's gitVersion, "v1.33.13-eks-9ff89a9"
 * (backend/cluster_explorer.py:1471). The row reads `s?.version || cluster.version`,
 * so in practice the gitVersion form is the common case.
 */

import { compareVersions, isNewer, normalizeVersion, upgradeButtonCopy } from './versionCompare';

describe('normalizeVersion', () => {
  it('strips the leading v from a kubelet gitVersion', () => {
    expect(normalizeVersion('v1.33.13-eks-9ff89a9')).toBe('1.33.13');
  });

  it('leaves a bare catalog version alone', () => {
    expect(normalizeVersion('1.34')).toBe('1.34');
  });

  it('returns empty for missing input rather than throwing', () => {
    expect(normalizeVersion('')).toBe('');
    expect(normalizeVersion(null as unknown as string)).toBe('');
    expect(normalizeVersion(undefined as unknown as string)).toBe('');
  });
});

describe('compareVersions', () => {
  it('does not let a v-prefixed gitVersion parse as major 0', () => {
    // Regression. parseInt('v1') is NaN, and the || 0 fallback turned it into 0,
    // so every gitVersion looked older than every catalog version and the row
    // offered an upgrade it did not need.
    expect(compareVersions('1.33', 'v1.33.13-eks-9ff89a9')).toBeLessThan(0);
    expect(compareVersions('1.34', 'v1.33.13-eks-9ff89a9')).toBeGreaterThan(0);
  });

  it('treats a cluster already on the target version as not upgradable', () => {
    expect(isNewer('1.34', 'v1.34.1-eks-abc123')).toBe(false);
    expect(isNewer('1.34', '1.34')).toBe(false);
  });

  it('refuses to offer a downgrade as an upgrade', () => {
    // A cluster ahead of the catalog's newest must not be told to upgrade.
    expect(isNewer('1.34', 'v1.35.1-eks-abc')).toBe(false);
  });

  it('compares numerically, not lexicographically', () => {
    // "1.9" > "1.35" as strings, which would hide the upgrade entirely.
    expect(isNewer('1.35', '1.9')).toBe(true);
  });

  it('compares the patch segment when minors match', () => {
    expect(compareVersions('1.33.2', '1.33.13')).toBeLessThan(0);
  });

  it('degrades to equal rather than throwing on malformed input', () => {
    expect(compareVersions('', '')).toBe(0);
    expect(compareVersions('garbage', 'nonsense')).toBe(0);
  });
});

describe('isNewer as the button gate', () => {
  it('shows the button only when the catalog is genuinely ahead', () => {
    const cases: Array<[string, string, string, boolean]> = [
      ['1.34', '1.33', 'bare behind bare', true],
      ['1.34', 'v1.33.13-eks-9ff89a9', 'bare ahead of gitVersion', true],
      ['1.34', 'v1.34.9-eks-9ff89a9', 'same minor, gitVersion', false],
      ['1.34', 'v1.35.0-eks-9ff89a9', 'gitVersion ahead of catalog', false],
    ];
    for (const [latest, current, note, expected] of cases) {
      expect(isNewer(latest, current)).toBe(expected);
    }
  });
});

describe('upgradeButtonCopy', () => {
  it('names the control plane target when the control plane is behind', () => {
    const copy = upgradeButtonCopy('1.37', '1.36')!;
    expect(copy.label).toBe('Upgrade to 1.37');
    expect(copy.title).toContain('from 1.36 to 1.37');
  });

  it('keeps showing the button once the control plane is current', () => {
    /** The regression this exists for. Gating on `isNewer(latest, current)` hid
     *  the only entry point to node group and add-on upgrades for the whole
     *  window between a control plane upgrade succeeding and the node groups
     *  catching up -- which is exactly when they are the remaining work. */
    const copy = upgradeButtonCopy('1.37', '1.37');
    expect(copy).not.toBeNull();
    expect(copy!.label).toBe('Check upgrades');
    expect(copy!.title).toMatch(/node group and add-on/i);
  });

  it('never names a control plane target it does not have', () => {
    const copy = upgradeButtonCopy('1.37', '1.37')!;
    expect(copy.label).not.toMatch(/Upgrade to/);
    expect(copy.title).not.toMatch(/to 1\.37/);
  });

  it('withholds the button when there is no version to compare', () => {
    /** Both states that have no version must render nothing: `compareVersions`
     *  parses "" as [0], so every guard below would otherwise read as "behind"
     *  and render "Upgrade to 1.37" over a tooltip reading "from  to 1.37". */
    expect(upgradeButtonCopy('1.37', '')).toBeNull();
    expect(upgradeButtonCopy('', '1.37')).toBeNull();
    expect(upgradeButtonCopy('', '')).toBeNull();
  });

  it('handles a cluster newer than the catalog it was read against', () => {
    /** A version dropping out of standard support leaves the cluster above the
     *  catalog's newest. That is not an upgrade, and must not be offered one. */
    expect(upgradeButtonCopy('1.35', '1.37')!.label).toBe('Check upgrades');
  });
});