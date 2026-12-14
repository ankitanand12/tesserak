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

export interface UpgradeButtonCopy {
  label: string;
  title: string;
}

/**
 * What the cluster-page upgrade button says, or `null` for "do not show it".
 *
 * The button used to be gated on the control plane alone:
 * `controlPlaneVersion !== '' && isNewer(latest, controlPlaneVersion)`. That
 * asked "is the control plane behind?" when the question the operator is
 * asking is "is there anything left to upgrade here?". The two stop matching
 * the moment a control plane upgrade succeeds, because node groups legitimately
 * lag it — kubelet may sit a minor version behind on 1.28+ — and add-ons are
 * never touched by the control plane call at all. A cluster 1.36 -> 1.37 on the
 * control plane with its node group still on 1.36 and a stale add-on lost its
 * upgrade entry point entirely, which is the one moment in the sequence where
 * the remaining steps matter most.
 *
 * So the control plane being current no longer hides the control. It changes
 * what the button is called: naming a control plane target that does not exist
 * would be a lie, so a current control plane gets the generic label and the
 * dialog — which reads the real plan from AWS — says what is actually available.
 *
 * The two `!` guards are kept. A cluster with no version must not be offered an
 * upgrade: `compareVersions` parses "" as [0] and reports it older than
 * anything, which is how a CREATE_PENDING cluster and an `awsMissing` one both
 * came to render "Upgrade to 1.37" over a tooltip reading "from  to 1.37".
 */
export function upgradeButtonCopy(
  latest: string,
  controlPlaneVersion: string,
): UpgradeButtonCopy | null {
  if (!controlPlaneVersion || !latest) return null;
  // A version is not the same thing as a non-empty string. A deleted cluster's row
  // carries the literal placeholder "unknown" (`main.py:2193`), and
  // `compareVersions` parses that as [0] — older than every catalog version — so
  // without this a deleted cluster was offered "Upgrade to 1.37". Any real version
  // has a digit in it, so the test costs nothing and catches the placeholder and
  // anything else that is not a version.
  if (!/\d/.test(controlPlaneVersion)) return null;
  if (isNewer(latest, controlPlaneVersion)) {
    return {
      label: `Upgrade to ${latest}`,
      title: `Upgrade the control plane from ${controlPlaneVersion} to ${latest}`,
    };
  }
  return {
    label: 'Check upgrades',
    title: `The control plane is already on ${controlPlaneVersion}. Check this cluster for node group and add-on updates.`,
  };
}