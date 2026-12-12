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

import { compareVersions, isNewer, normalizeVersion } from './versionCompare';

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