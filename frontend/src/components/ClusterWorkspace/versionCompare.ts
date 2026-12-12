/**
 * Version comparison for the Fleet table's upgrade button.
 *
 * Kept out of Capacity.tsx so it can be tested without pulling in MUI, recharts
 * and the router — and because the two inputs are genuinely different shapes,
 * which is the whole reason this file exists.
 */

/** Reduce a version to its comparable numeric prefix.
 *
 *  Two shapes reach the comparator and they are not the same shape. The EKS
 *  catalog returns "1.34"; the collector returns the kubelet's gitVersion,
 *  "v1.33.13-eks-9ff89a9" (backend/cluster_explorer.py:1471). The row reads
 *  `s?.version || cluster.version`, so the gitVersion form is the common case.
 *
 *  Without stripping the leading "v", parseInt("v1") is NaN, which the || 0
 *  fallback turns into 0 — so every gitVersion parsed as major 0 and looked
 *  older than every catalog version, offering an upgrade on rows that were
 *  already current. The "-eks-..." suffix has to go too, or "13-eks-9ff89a9"
 *  parses as 13 and the patch segment lies.
 */
export function normalizeVersion(value: string): string {
  return String(value || '')
    .trim()
    .replace(/^v/i, '')
    .split('-')[0];
}

/** Compare two Kubernetes versions numerically, segment by segment.
 *
 *  A lexicographic compare is wrong here in a way that silently hides work:
 *  "1.9" > "1.35" as strings, so a fleet on 1.9 would never be offered an
 *  upgrade to 1.35. Non-numeric segments parse to 0 rather than throwing, so a
 *  malformed version degrades to "no button" instead of breaking the row.
 */
export function compareVersions(a: string, b: string): number {
  const pa = normalizeVersion(a).split('.').map((n) => parseInt(n, 10) || 0);
  const pb = normalizeVersion(b).split('.').map((n) => parseInt(n, 10) || 0);
  for (let i = 0; i < Math.max(pa.length, pb.length); i += 1) {
    const diff = (pa[i] || 0) - (pb[i] || 0);
    if (diff !== 0) return diff;
  }
  return 0;
}

/** True when `candidate` is strictly newer than `current`. */
export function isNewer(candidate: string, current: string): boolean {
  return compareVersions(candidate, current) > 0;
}