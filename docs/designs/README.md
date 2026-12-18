# Design Index

Design documents for Tesserak. Each entry records where the document lives, who wrote it, when,
which parts of the system it touches, and what it is for.

| Design | Date | Author | Components | Description |
| --- | --- | --- | --- | --- |
| [EKS Version Support, In-App Upgrade, and Rollback](eks-version-support-and-upgrade.md) | 2026-12-12 (updated 2026-12-18) | Ankit Anand | `backend/main.py`, `backend/eks_support.py`, `backend/test_eks_support.py`, `backend/test_cluster_upgrade.py`, `backend/test_addon_irsa.py`, `frontend/src/components/ClusterTable.tsx`, `frontend/src/components/SupportChip.tsx`, `frontend/src/components/ClusterWorkspace/ClusterUpgradeDialog.tsx`, `frontend/src/types/cluster.ts` | Shows each cluster's position in its AWS Kubernetes support window on the Clusters list and workspace, and drives the in-app upgrade and rollback of a cluster's control plane, node groups and add-ons. Replaces the alert-based predecessor below. Status: Approved. Implemented: yes (all three sections). Verified: yes for all mutations end-to-end against live EKS cluster `tesserak` (`1.36 → 1.37 → 1.36`, 2026-12-17 rollback-panel add-on move & polling, and 2026-12-18 live-version add-on plan alignment + `Back`/single-`Cancel` dialog check); behavioural details still open are listed in Section 6. |
| ~~EKS Version-Support Alerts, Alert Triage, and In-App Cluster Upgrade~~ | 2026-12-11 | Ankit Anand | `backend/main.py`, `backend/rbac_policy.py`, `backend/db.py`, `backend/org_context.py`, `backend/tesserak_router.py`, `backend/eks_support.py`, `backend/templates/tesserak-aws-role.yml`, `frontend/src/pages/Dashboard.tsx`, `frontend/src/pages/ClusterDetails.tsx`, `frontend/src/pages/ClusterUpgrade.tsx`, `frontend/src/components/Alerts/`, `frontend/src/components/ClusterUpgrade/`, `frontend/src/pages/Settings.tsx`, `frontend/src/auth/AuthContext.tsx` | **Superseded — do not implement from this.** Built on a false premise: EKS publishes no support-lifecycle signal to subscribe to. The dashboard alerts, triage tab and stored dispositions are out of scope. Retained as a research record; its AWS findings are still cited. Status: Superseded. |

## Conventions

*   Statuses follow `Draft | Proposed | In Review | Approved`. This describes the **design's**
    lifecycle, nothing else — an `Approved` design may be entirely unbuilt.
*   Implementation and verification are recorded as separate fields, because they move
    independently of the status and collapsing them into it is what makes an approved-but-
    unbuilt design look shipped:
    *   **Implemented:** No | Partial | Yes — which sections exist in code.
    *   **Verified:** No | Partial | Yes — and "Yes" means exercised against the real system,
        not against stubs. A design whose tests all run against a mocked boundary is
        **not** verified, however many tests pass.
*   A design is written in `design_draft.md` at the repository root while it is being worked on,
    and copied here when it is finalised. The copy in this directory is the one that is reviewed.
*   Reconciliation against the predecessor brief happens before a document lands here. Divergences
    are reported to the author rather than silently resolved.