# EKS Version-Support Alerts, Alert Triage, and In-App Cluster Upgrade

*   **Author:** Ankit Anand
*   **Status:** Superseded — do not implement from this document
*   **Date:** 2026-12-11
*   **Superseded by:** [eks-version-support-and-upgrade.md](eks-version-support-and-upgrade.md) (2026-12-12)

> **Retired.** This design was built on a premise that turned out to be false — that EKS
> publishes a support-lifecycle signal to subscribe to and turn into dashboard alerts. It does
> not. The dashboard alerts, the alert triage tab and the stored human dispositions described
> here are out of scope; the owner excluded them explicitly. The upgrade half survives,
> substantially unchanged, in the successor document.
>
> This is kept for its AWS research, much of which was verified and is still cited. Read it as a
> research record, not as a specification.

--------------------------------------------------------------------------------

## Overview

Tesserak shows an "Alerts & Attention" card on the dashboard, and that card is the
only place a cluster's health is ever reported. It has four filters — All,
Critical, Warnings, Info — and no way to act on what it lists. Separately, there is
no path anywhere in the product to move an EKS cluster to a newer Kubernetes
version; the app can create a cluster, sync it, browse it, and delete it, but not
upgrade it.

This design closes that gap as one loop with three parts:

1.  **Detect** — raise an alert when a cluster's Kubernetes version is running out
    of support, and keep raising it at the right severity as the support window
    closes.
2.  **Triage** — let an authorised person record what they decided about that
    alert, so it stops nagging people who have already dealt with it, without
    deleting the record of the decision.
3.  **Remediate** — give the person a way to act on the alert from inside the app,
    starting from the cluster's detail page, with a plan they can review before
    anything irreversible happens.

Each part is useful alone, but the loop is the point. An alert nobody can dismiss
is noise. A dismissal with no way to fix the underlying thing is bureaucracy. An
upgrade button with no alert pointing at it means nobody finds it until they are
already past the deadline.

Nothing here is blocked on a defect. An earlier draft of this Overview said two of the
three parts were, on the grounds that the version-support data was fetched and then
thrown away by a status-filter bug. That was checked against the live API and is false:
the catalog comes back populated, both support dates arrive, and the create wizard
already renders them. All three parts are net-new capability. See *The Problem* below
for what is actually missing.

## The Problem

**A cluster can run out of support and Tesserak will not say anything.**

The data is not missing. It is fetched, and it is correct. What is missing is
anyone asking the question.

`_get_eks_supported_versions_sync` (`backend/main.py:535`) calls
`describe_cluster_versions` and reads `endOfStandardSupportDate` and
`endOfExtendedSupportDate` for every version. Checked against the live API, the
catalog arrives populated: `status` and `versionStatus` both return
`STANDARD_SUPPORT` or `EXTENDED_SUPPORT`, the two fields agree on every row, and
both dates are present for all six versions the service returns.

Those dates already reach one surface. The create wizard renders them —
`frontend/src/components/CreateCluster/ClusterEnvironment.tsx:490-505` prints
"Standard until …" and "Extended until …" — because it calls the helper directly.

The helper has four call sites: the version-picker route
(`GET /api/aws/eks-versions`), cluster creation (`_create_eks_cluster_sync`), and
AMI resolution (`_get_eks_ami_sync`, twice). **None of the four is the cluster
list or the cluster detail page.** So no cluster's version is ever read against
the catalog, no cluster is ever classified, and nothing is ever raised. A cluster
two weeks from a forced AWS upgrade is indistinguishable from a healthy one.

Two faults sit behind that gap, and both fail toward silence rather than toward an
error.

**The fallback cannot be told from success.** One `try` wraps the whole paginator
(`:596-628`), so a failure on page 2 leaves page 1 populated, slips past the
`if not items:` guard, and caches a truncated catalog for 300 seconds as though it
were complete. When the paginator fails outright instead, the `vpc-cni` fallback
fabricates a version list carrying no dates at all — cached on the same
five-minute term as a good response. A comparison against a missing date yields no
alert, and a user reading an empty alert list concludes nothing is at risk. That is
the one direction an alerting system must never fail.

**The dates arrive timezone-aware, and the repo's clock is naive.** AWS returns
`timestamp`-typed datetimes, so botocore hands back aware values, while
`_utcnow_naive()` (`backend/main.py:91-93`) returns naive UTC. Subtracting one from
the other raises `TypeError`. The classifier in `backend/eks_support.py` normalises
both sides to naive UTC at its boundary so this cannot recur, and a test asserts an
aware AWS date and a naive clock produce the same `daysToStandardEnd`.

**Even with an alert, there is nowhere to record a decision.**

Alerts are rebuilt from scratch on every dashboard request
(`backend/tesserak_router.py:607`) and are never stored. `PlatformAlert`
(`frontend/src/types/platform.ts:160`) has no status, no actor, and no timestamp
beyond the request time. There is no alerts table and no endpoint that mutates one.
So "acknowledge this" has nothing to attach to.

There is also a design trap in the obvious version of this feature. Every alert
Tesserak emits is derived from live AWS state. If a person marks one "done" while
the condition is still true, the app now disagrees with AWS permanently, and six
months later nobody can tell whether the cluster was upgraded or merely dismissed.
A stored close-state is a second source of truth that will contradict the first.

**Even with a decision, there is no way to act.**

There is no upgrade code in the repository at all — no `UpdateClusterVersion`, no
`UpdateNodegroupVersion`, no `UpdateAddon`. Upgrading means leaving the product and
running CLI commands. The pieces that would make an in-app upgrade possible partly
exist: compatible add-on versions per target version are already resolvable, and the
recommended AMI for a given Kubernetes version and AMI type is already lookable from
SSM. What does not exist is any way to run the operation, watch it, or recover from
it going wrong partway.

The owner's framing — that upgrading is "just the control plane" and the rest is
follow-on collection — is right about what has to be collected and wrong about the
shape. AWS only allows one minor version at a time, so a cluster two versions behind
needs three separate operations with node-group and add-on work in between. There is
no version of this that is a single safe button.

**Rollback exists, and it is time-limited, which changes the design.** EKS supports
rolling a cluster back to the previous minor version, but only within **7 days** of
the upgrade completing, and only one minor version at a time. After that window the
only option is to build a new cluster and migrate.

That window is the whole reason "what was the previous version" belongs in the
product. It is not a historical detail — it is the difference between an undo button
and a rebuild. Tesserak today shows update history with a type, a status and a time,
which is not enough to tell anyone whether they are still inside the window or
whether rollback would even be permitted.

Rollback is conditional, and the conditions are checkable:

*   The cluster must be `ACTIVE` and no other update may be in progress.
*   Only clusters upgraded in place are eligible — a cluster created at its current
    version has nothing to roll back to.
*   Rolling back to a version now in extended support requires the cluster's upgrade
    policy to be `EXTENDED` first.
*   A cluster that AWS force-upgraded at the *end of extended support* cannot be
    rolled back at all. One force-upgraded at the end of *standard* support can be,
    but only after switching the policy to `EXTENDED`.
*   If an EKS feature enabled on the cluster is not supported on the previous
    version, the rollback fails, and this cannot be forced past.

The order also inverts from the upgrade. For an upgrade it is control plane, then
node groups, then add-ons. For a rollback the node groups must go back **first**,
because a worker may not run a newer version than its control plane. Tesserak has to
know which direction it is going before it can sequence anything.

Node group rollback is a separate action, not a side effect: managed node groups are
rolled back with `UpdateNodegroupVersion` at the previous version, and the customer
is responsible for it. Fargate node groups have no rollback at all. So "show the
previous version" has to be per-component, not one number for the cluster.

**What is at stake that has not been surfaced yet.**

Standard support for an EKS Kubernetes version lasts 14 months from release, not the
12 assumed when this was requested. Extended support adds 12 more, for 26 total.
Extended support costs extra money per cluster. And at the end of the 26 months AWS
upgrades the control plane itself, without asking, leaving node groups and add-ons
behind on the old version.

The default cluster upgrade policy is `EXTENDED`. So an unmaintained fleet drifts
into paid extended support on its own, and then into forced upgrades on its own.
That is a stronger reason to build this alert than the deadline alone, and the alert
copy should say so.

## Goals

*   A cluster on a Kubernetes version approaching or past end of standard support
    raises an alert, per cluster, at a severity that reflects how much time is left
    and what AWS will do if nothing happens.
*   Every state of the support lifecycle maps to a stated severity, including the
    forced-auto-upgrade state. There are four, and section C's classifier table is
    the single authority on which one maps to which: standard support active (no
    alert), standard support winding down (warning), extended support active
    (critical), and extended support ended or ending (critical, with AWS's forced
    control-plane upgrade imminent).
*   The alert states what it costs and what happens if nobody acts, not only the
    date.
*   "No support data available" is never rendered as "no risk". A degraded or
    empty version catalog raises its own alert rather than producing silence.
*   Alerts have a stable identity that survives renames, version bumps and the daily
    tick of days-remaining, so a decision can be attached to them.
*   A decision about an alert is stored, attributed to a person, and expires, so it
    cannot outlive the reason for it.
*   A decision is re-opened automatically if the situation gets worse, so
    acknowledging a warning does not hide the critical that follows.
*   A viewer cannot change an alert's status. This is enforced on the server, not
    only by hiding a button.
*   What an operator may and may not do is a written decision, not an accident of
    which existing scope happened to be convenient.
*   A cluster detail page can show a reviewed upgrade plan: the target version, the
    per-node-group version and AMI, the per-add-on target version, and anything that
    should block the upgrade.
*   The plan states the order the work happens in, and states it in the direction
    that applies: control plane then node groups then add-ons going up, node groups
    before the control plane coming back down.
*   After an upgrade, the user can see the version the cluster was on before, and
    whether the 7-day rollback window is still open.
*   Where rollback is available, the product says so and says why when it is not — **Tesserak
    has not performed an upgrade on this cluster** (the case that applies to every cluster a
    customer onboarded before this shipped, and the first thing the UI checks), window
    expired, cluster created at this version, force-upgraded at end of extended support, or a
    feature incompatible with the target version.
*   Upgrade works on every cluster Tesserak can reach, regardless of whether Tesserak created
    it. Only rollback is gated on Tesserak's own record, because only rollback needs
    information AWS does not keep.
*   Rollback eligibility is shown per component, because managed node groups are
    rolled back separately and Fargate cannot be rolled back at all.
*   The support alert links to that plan, so the loop is closed in the product
    rather than across a documentation link.

## Non-Goals

*   **No notification delivery.** There is no Slack, email or webhook path in this
    repository; the only outbound messaging is a registration-OTP SMTP sender. This
    ships dashboard-only, recorded as a deliberate deferral. A 30-day warning that
    only appears when someone opens a dashboard has an effective lead time of zero
    for a team that does not open dashboards, and the design should not imply
    otherwise.
*   **No `/alerts` route in this increment.** Alerts stay in the dashboard card
    until the volume proves the card is too small.
*   **No one-click orchestration** of control plane, node groups and add-ons as a
    single operation.
*   **No fleet-wide "upgrade all clusters" action.** One cluster per request.
*   **No automatic substitution** of an unresolved add-on version or an unreadable
    AMI. Anything the planner cannot verify is a blocker, never a guess.
*   **No substitution of a pinned custom AMI** with an AWS-recommended one. Replacing
    it re-images the node's root volume.
*   **No new job or task framework.** Progress rides the update records EKS already
    produces and the app already reads.
*   **No automatic rollback.** The user can be told that rollback is available and
    whether they are still inside the window, but Tesserak will not trigger it on its
    own or sequence it as part of the upgrade. Rollback is a separate, deliberate
    action with its own preconditions. The one thing rollback *does* do automatically
    once the user has confirmed it is set the cluster's upgrade policy to `EXTENDED`
    when AWS requires it — that is a precondition of the rollback the user asked for,
    not a separate action, and section F states it on the confirmation screen first
    because it carries a billing consequence.
*   **No cancellation** of an in-flight upgrade. Watch and report is the honest
    affordance. (EKS Auto Mode exposes a cancel API; this product does not manage
    Auto Mode clusters.)
*   **No change to the create wizard's version filtering**, beyond separating it from
    the fleet-health lookup so the two stop sharing one function.
*   **No bundling of *incidental* code fixes.** This document does bundle four
    *features* — support alerts, alert triage, in-app upgrade and rollback — because
    they form one loop and each is inert without the next; that is scope, not
    incidental bundling. What stays out is the unrelated cleanup that surfaced during
    review: the dashboard poll loop, the metadata cache migration, and the
    `parse_version` rewrite. The one exception is `parse_version`, which gets its own
    small change because it has a clear test and the classifier depends on it.

## Design Decisions

Recorded so a later session does not re-open them. Each was chosen by the author
from the options presented; the reasoning column is the trade-off that was accepted,
not a justification for the choice being obvious.

| # | Question | Decision | What it costs / why it holds |
| --- | --- | --- | --- |
| 1 | Where is the version-support alert computed? | **Extend `GET /clusters`** to carry per-cluster support state; derive the alert in `Dashboard.tsx` alongside the cluster alerts already derived there. | Avoids the 2-second overview poll path and inherits `clusters:read`. Cost: `ClusterResponse` is a closed model and must be extended, and the list is double-cached, so support state can be minutes stale — acceptable against a 30-day window. |
| 2 | Is there a human close-state? | **Acknowledge + Dismiss, both expiring.** "Resolved" is set only by the system when the condition clears. | No permanent human claim about a support date, which would go stale. Cost: an extra table and a re-open rule that has to be exactly right. |
| 3 | How are dismissed items shown? | **Keep the four severity pills; add a separate `Active \| Dismissed` toggle.** Counts computed over the active set. A dedicated `/alerts` route is deferred. | Severity and disposition are orthogonal axes; folding one into the other breaks the filter predicate and makes a dismissed critical invisible as critical. |
| 4 | What may an operator do? | **Two scopes.** `alerts:ack` for owner, admin and operator. `alerts:disposition` for owner and admin only. | Closes the gap where an operator could delete a node group but not record that no action was needed on an alert about it. Acknowledgement is cheap and reversible; disposition is the auditable judgement. |
| 5 | Where does triage state live? | **An org-scoped table in PostgreSQL.** Not `localStorage`, not `metadata_cache`. | An admin-or-owner rule implies a shared, attributed record. Per-user storage can enforce neither. |
| 6 | Do dispositions expire? | **Yes.** Acknowledgement expires after 14 days. Dismissal expires with the thing it suppresses — **per state, not one date for all**: `endOfStandardSupport` for `standard_ending`, `endOfExtendedSupport` for `extended` and `ending`, and `expired` is not dismissable. The table is in C.1. | A dismissal that outlives its reason is the graveyard case. Tying expiry to the suppressed subject means the alert returns if the cluster is still behind. **The expiry must be per state, not one date for all**: the three critical states fire only *after* `endOfStandardSupport` has passed, so a single date would make a dismissal already expired at the moment it was written. |
| 7 | How much of the upgrade ships? | **Guided sequence.** The upgrade action performs the control-plane step, then the same screen offers the node-group and add-on steps with their resolved targets pre-filled, in the order AWS requires. | Per-step failure isolation without making the user discover the remaining steps. Full one-click orchestration is not buildable on the current substrate. |
| 8 | Which versions does the picker offer? | **Current version plus one minor**, with further-ahead versions shown as unavailable and the reason stated. | One minor at a time is a platform constraint, not a console convenience. |
| 9 | Which scope gates the upgrade? | **A new `clusters:upgrade` scope.** Granted to owner via the `*` preset and to admin explicitly; deliberately absent from the operator preset so it is opt-in. | Blast radius is an explicit act rather than a side effect of a base role. Attachable to an operator later through a policy binding with no code change, because no scope allowlist exists. |
| 10 | Warning thresholds? | **One 30-day warning**, as a single named constant, with the number printed in the alert body. | Tiering is probably right eventually, but configurability is speculative until an org asks. |
| 11 | Retention of resolved and dismissed rows? | **Keep them.** Render a dismissed row as "subject no longer exists" when the cluster disappears, and **prune `resolved` rows after 90 days** — the window is stated in section C.6, not left open. Live rows are never pruned; the re-open rule clears them. | The existing `cluster_access_audit_logs` table has no pruning anywhere in the repository; do not inherit that. The prune runs on read, not on a schedule — **there is no cache-expiry sweep in this repository to ride**. See C.6. |
| 12 | Who may read the upgrade plan? | **`clusters:read`.** A viewer can see what an upgrade would do; the Upgrade action stays gated on `clusters:upgrade`. | The plan is derived from data a viewer can already see. Cost: a viewer can trigger the describe fan-out that computes it, so the plan is cached. |
| 13 | Does rollback ship? | **Yes, as an action** — not read-only. | Means modelling a second operation that runs in the opposite order: node groups back before the control plane. Fargate is a hard blocker. |
| 14 | Does rollback get its own scope? | **No — it reuses `clusters:upgrade`.** | One scope for both directions keeps the grant simple. Cost: an org cannot allow upgrades while forbidding rollbacks, or the reverse. |
| 15 | Is the Helm `kubeVersion` check built now? | **Deferred.** The planner must not read `compatibleWithCurrentK8s`; community add-ons carry `compatibilityVerified: false` and `requiresExplicitConfirmation: true`, and the user confirms them explicitly. There is no `compatibility` field — a field that can hold one value is schema that says nothing. | `kubeVersion` is often absent or vacuously loose, so a full check would mostly return "unverified" anyway. The deferral is only safe because the hardcoded `True` is kept out of the planner — deferring the check does not license reporting a false "compatible". |

Settled by evidence rather than by choice, so not listed above: the support dates are
real members of the `describe_cluster_versions` response, and both `status` and
`versionStatus` return UPPER_SNAKE and agree on every row — an earlier draft claimed
they carried different spellings and that the filter matched neither, which is false
and was checked against the live API; the AWS dates arrive timezone-aware against a
naive repo clock; one-minor
versions are the only legal step; the step order is control plane, then node
groups, then add-ons going up, and node groups first coming down; and **the previous
version is unrecoverable from AWS after the fact**, which is what makes rollback
depend on a Tesserak record rather than on a lookup.

### AWS facts relied on, and where they come from

Every AWS behavioural claim this document makes is listed here with its source, because
several of them are load-bearing and would otherwise read as asserted.

| Claim | Source |
| --- | --- |
| Standard support runs 14 months from an EKS release; extended support adds 12, for 26 total. | [kubernetes-versions.html](https://docs.aws.amazon.com/eks/latest/userguide/kubernetes-versions.html) |
| The upgrade policy defaults to `EXTENDED` for new and existing clusters, so a cluster on standard-support's last day is billed at extended rates only after it ends. | [view-upgrade-policy.html](https://docs.aws.amazon.com/eks/latest/userguide/view-upgrade-policy.html) |
| A cluster past the end of extended support is auto-upgraded, control plane only. | [kubernetes-versions.html](https://docs.aws.amazon.com/eks/latest/userguide/kubernetes-versions.html) |
| Extended support is billed per cluster hour. | [eks-extended-support pricing](https://aws.amazon.com/blogs/containers/amazon-eks-extended-support-for-kubernetes-versions-pricing/) |
| Rollback must be initiated within 7 days of the upgrade completing; it moves one minor version (N to N-1) and not further, so 1.33 → 1.32 → 1.31 leaves only 1.32 reachable. | [rollback-cluster.html](https://docs.aws.amazon.com/eks/latest/userguide/rollback-cluster.html) |
| A cluster *created* at its current version cannot be rolled back; only one that arrived by in-place upgrade can. | [rollback-cluster.html](https://docs.aws.amazon.com/eks/latest/userguide/rollback-cluster.html) |
| A cluster AWS auto-upgraded at the end of *extended* support cannot be rolled back at all. | [rollback-cluster.html](https://docs.aws.amazon.com/eks/latest/userguide/rollback-cluster.html) |
| Rolling back to a version that is now in extended support requires first setting the cluster's upgrade policy to `EXTENDED`. | [rollback-cluster.html](https://docs.aws.amazon.com/eks/latest/userguide/rollback-cluster.html) |
| Managed node groups roll back via `UpdateNodegroupVersion`; Fargate rollback is unsupported. | [EKS rollback announcement](https://aws.amazon.com/blogs/containers/announcing-amazon-eks-rollback-for-safe-and-reliable-management-of-cluster-upgrades/) |
| A kubelet may not be newer than its `kube-apiserver`, and on 1.28 and later may be at most **three** minor versions older (1.33 accepts kubelets 1.33, 1.32, 1.31, 1.30). | [EKS upgrade FAQ](https://repost.aws/knowledge-center/eks-upgrade-cluster-add-custom-controllers) |
| Both `status` and `versionStatus` return UPPER_SNAKE (`STANDARD_SUPPORT` / `EXTENDED_SUPPORT`) and agree on every row; `status` is deprecated in favour of `versionStatus`. | Verified against a live `DescribeClusterVersions` response rather than from documentation. The *request* filter `status` does take a different vocabulary (`unsupported`, `standard-support`, `extended-support`, per the API reference), which is easy to mistake for the response field's. An earlier draft of this document made exactly that mistake and built a defect claim on the difference. |

## Open Questions

Fifteen architectural decisions were taken above. Exactly one is still open, and it is
listed last; everything before it needs a live AWS call or a deployed environment rather
than a choice.

*   **RESOLVED 2026-12-14 — `eks:ListUpdates` and `eks:DescribeUpdate` are permitted, and the
    proposal to add them is withdrawn.** They appear nowhere in
    `backend/templates/tesserak-aws-role.yml` as inline actions, but the role attaches
    `job-function/ViewOnlyAccess` and `SecurityAudit` as `ManagedPolicyArns` at `:266-268`,
    unconditionally and in every `PermissionTier`. AWS publishes the full JSON of both
    managed policies, so the earlier claim in this document that they "cannot be inspected"
    was **wrong**, and it is load-bearing: it is the stated reason for supplementing the
    actions, and the same reasoning had already been used to add `eks:DescribeClusterVersions`.
    Verified against <https://docs.aws.amazon.com/aws-managed-policy/latest/reference/ViewOnlyAccess.html>,
    `ViewOnlyAccess` v50, statement `GeneralViewOnlyAccessStatement`, `Resource: "*"`, no
    `Condition` anywhere in the policy and no `Deny` or `NotAction` in the template. It
    enumerates — not wildcards — `eks:DescribeCluster`, `eks:DescribeUpdate`, `eks:ListUpdates`,
    `eks:ListAddons`, `eks:DescribeAddon`, `eks:DescribeAddonVersions`, `eks:DescribeNodegroup`,
    `eks:ListNodegroups`, `eks:ListClusters` and the rest of the EKS read surface this feature
    touches. **Adding them anyway would be a no-op that misleads**: it would tell the next
    reader the managed policies do not cover these actions, which is false, and invite the
    same false-positive audit again. The genuine residual risk runs the other way — the
    template depends on the *contents* of two AWS-managed policies AWS can revise without
    notice — and the honest response to that is a drift check, not a duplicated grant.

    What *is* worth doing is the half of the original concern that was never about grants.
    An `AccessDenied` on any of these reads must not read as "there is nothing here", and
    until 2026-12-14 it did not: every category read in `_upgrade_plan_sync` and
    `_rollback_plan_sync` was wrapped in a bare `except Exception` that fell through to an
    empty list. That mattered most in the rollback plan, where an empty `nodeGroupsToReplace`
    is also what `_rollback_cluster_sync` tests before demanding `confirmNodeGroupsReplaced`
    — a denied `list_nodegroups` therefore skipped the confirmation and let the control plane
    move down past node groups nobody had read. The rollback plan now refuses rather than
    assuming the worst case is absent, and the upgrade plan carries a `warnings` list so a
    read that failed is distinguishable from a read that found nothing.
*   **Verify — does the deployed connector role carry the write actions at all?**
    `UpdateClusterVersion`, `UpdateNodegroupVersion` and `UpdateAddon` sit behind
    `!If CreateWorkloadRoles`, so a read-only connector has none of them. The Upgrade and
    Rollback buttons must probe and report, not fail with a 500.
*   **Known gap — community add-on compatibility is not checked.** Deferred by decision 15.
    The planner reports these as unverified. Revisit when a real upgrade breaks a community
    add-on, at which point the chart index at the `helm_repo_url` already in
    `_COMMUNITY_ADDON_REPOS` is the source to read.
*   **Verify — how far back do the SSM recommended-AMI parameters persist?** Decides how often
    the rollback preview can render a resulting AMI at all. One `ssm:GetParameter` call against
    an older version answers it.
*   **Decide — warn on connector age, or not?** This is the one open question, and it is three
    questions bundled together, which is why it has stayed open:
    1.  **Execution-time action naming** — caught on `AccessDenied`, names the missing IAM
        action. **Not open.** In scope, described in section G, no decision needed.
    2.  **A template content version** — makes "is my stack current?" answerable by a human.
        **Not open.** In scope, item 3.
    3.  **A connector-age heuristic** — comparing a connector's connect-time against a
        feature-to-minimum-template-version map, to prompt "this connector predates the upgrade
        feature". **This is the open part.** It is a heuristic Tesserak cannot verify, so an
        administrator who already re-deployed from a newer template gets a false warning, and
        Tesserak has no way to read the deployed stack to check. Ship it, or defer until a
        customer hits it?

    Only (3) needs an answer. (1) and (2) are in the plan regardless.

--------------------------------------------------------------------------------

## Critical User Journeys (CUJs)

### CUJ 1: A cluster is about to run out of support

*   **Given**: a cluster on Kubernetes 1.31 in `us-east-1`, whose standard support ends in 24
    days, and an administrator with `clusters:read` viewing the dashboard.
*   **When**: the dashboard loads and `GET /clusters` returns the cluster with its support state.
*   **Then**: a warning alert names the cluster, the version, the end date, and the fact that
    extended support is billed per cluster hour. It deep-links to that cluster's upgrade plan.
    The alert appears *alongside* any other alert the same cluster raises, not instead of it.

### CUJ 2: An alert is escalated and a disposition does not hide it

*   **Given**: the same cluster, and an administrator who acknowledged the warning two days ago,
    with the acknowledgement inside its 14-day window.
*   **When**: the catalog is next read and the classifier moves the cluster from
    `standard_ending` to `extended` — which happens here because AWS advanced the support
    boundary, not because eleven months passed.
*   **Then**: the fingerprint stored on the row no longer matches the recomputed one, so the
    server clears the disposition before responding, the alert re-surfaces as critical, and the
    row states that it re-opened after escalation. The acknowledgement does not silently
    swallow the critical. Separately, a *second* administrator looking at the same cluster sees
    the same re-opening, because the disposition is org-scoped and not per-user.

### CUJ 3: A viewer cannot change alert status

*   **Given**: a user whose base role is `viewer`, and an open alert.
*   **When**: they view the alert, and separately attempt `POST /api/alerts/{key}/decision`.
*   **Then**: no triage control renders, and the direct request returns 403. The second half is
    the one that matters, because the frontend helper is not authoritative.

### CUJ 4: An administrator upgrades a cluster

*   **Given**: an `ACTIVE` cluster on 1.31, an administrator holding `clusters:upgrade`, and a
    plan hash from the read-only plan endpoint.
*   **When**: they review the plan, confirm, and proceed.
*   **Then**: the pre-upgrade versions and AMI ids are written **before** the first mutating
    call, the control plane upgrades, and the same screen offers the node-group and add-on steps
    with their resolved targets pre-filled, in AWS's order. Progress reads from the existing
    update history rather than a new job store.

### CUJ 5: The connector's role lacks the permission

*   **Given**: a connector whose stack was deployed from an older template without
    `eks:UpdateClusterVersion`.
*   **When**: the administrator attempts the upgrade.
*   **Then**: the action fails with a message naming `eks:UpdateClusterVersion`, stating that the
    role needs it, and linking to the current template. Not a generic 500, and not a silent
    no-op.

### CUJ 6: A rollback inside the window

*   **Given**: a cluster Tesserak upgraded six days ago, so a `succeeded` row exists in
    `cluster_upgrade_records` with `previous_version` = 1.31 and a `completed_at` inside the
    7-day window, and an administrator holding `clusters:upgrade`.
*   **When**: they initiate a rollback.
*   **Then**: the eligibility checks run and report per component, node groups roll back first,
    then the control plane, because a worker may not run newer than its API server. The screen
    offers 1.31 as the only target, because AWS reverses one hop and no further. Had the
    upgrade been eight days ago, the same screen would say the window closed rather than
    attempting it.

### CUJ 6b: A cluster Tesserak has never upgraded

*   **Given**: a customer who onboarded today with twelve clusters, all created outside
    Tesserak, one of them on 1.35 with standard support ending in 20 days.
*   **When**: they read the support alert, follow the link, and look for a way back.
*   **Then**: the upgrade works — every one of the twelve is upgradeable, because
    `UpdateClusterVersion` does not care how the cluster was created. Rollback does not, and
    the screen says so in those words: Tesserak has not performed an upgrade here, so the
    previous version is not recorded. After they run the first Tesserak upgrade on that
    cluster, rollback becomes available for *that* hop, seven days from its completion. The
    pre-existing state is not a defect and the message must not imply it is one.

### CUJ 7: A custom-AMI node group blocks the plan

*   **Given**: a cluster with one managed node group whose `amiType` is `CUSTOM`.
*   **When**: the plan is computed.
*   **Then**: `blockingIssues` carries a hard blocker with a manual-action message explaining
    that a new launch template version is required. No SSM AMI is substituted, because that
    would re-image the node root volume and the API would reject the call anyway.

### CUJ 8: Community add-ons are reported honestly

*   **Given**: a cluster with ingress-nginx installed via Helm.
*   **When**: the plan is computed.
*   **Then**: the add-on appears with its current and target versions,
    `compatibilityVerified: false`, and `requiresExplicitConfirmation: true`, and the upgrade
    step will not proceed until the user confirms it explicitly. It never appears as compatible,
    because the field the backend would read for that (`compatibleWithCurrentK8s`) is a
    hardcoded `True` at `backend/main.py:527` rather than a check, and the planner is forbidden
    from reading it.

--------------------------------------------------------------------------------

## Technical Plan (Architecture)

Two facts discovered while verifying the integration points change this plan more than any
design decision did. Both are stated first because the rest of the plan follows from them.

**The EKS update record carries no version — so far as this repository can tell.** The `Update`
shape returned by `describe_update` — which the app already reads in two places
(`backend/main.py:2450-2453` per node group, `:2476-2483` cluster level) — contains no version,
no previous-version and no target-version field. The only place a version value could live is
`params`, a list of `{type, value}` pairs that **this repository has never read**, and whether
it carries a version is an open question in that section below.

**Until that question is answered the plan assumes the previous version cannot be recovered from
AWS after the fact.** That is the conservative direction, and it is the right one to plan
against: if the answer turns out to be "yes, `params` carries it", the design gets better —
rollback becomes derivable for clusters upgraded before this feature shipped, and the "Tesserak
has not performed an upgrade here" message stops being the day-one default. If the answer is
"no", nothing above changes. Either way Tesserak writing the record at upgrade time is correct,
because a value you have is more reliable than one you have to reverse-engineer.

The assumption and the test that would settle it are both stated here, so the document does not
assert as settled what its own Verification Plan lists as unverified.

**The dashboard alert chain allows only one alert per cluster.** The merge in
`frontend/src/pages/Dashboard.tsx:321-369` is a strict `if / else if / else if` over
`c.status` and `c.stateStatus`. A cluster in `differences_found` can never also raise a
version-support alert, because the chain stops at the first match. Adding the new alert as a
fourth `else if` would make it the *least* likely to fire — it would be shadowed by drift,
by deletion, and by unsynced state. The chain has to become independent pushes, or the
feature will appear to work in testing and silently do nothing in production.

### A — Make the support data exist

Everything else depends on this, and it is **not** inert — see the consumer table in
*Rollout & rollback* below. Four live call sites read this function's output today, and
the create wizard already renders the dates it currently never receives.

`_get_eks_supported_versions_sync` (`backend/main.py:585-657`) is the only source of
per-version support dates, and it does return them today — verified against the live
API. The defects below are about what happens when the fetch cannot complete, not
about a filter that drops rows.

1.  **The deprecated field is read first.** `backend/main.py:611` read
    `cv.get("status") or cv.get("versionStatus")`. Both fields return UPPER_SNAKE and
    agree, so this was not a live bug — but `status` is deprecated and AWS can drop
    it, and when it does the date-less `vpc-cni` fallback takes over silently. Fixed
    by reading `versionStatus` first: a one-line reorder that costs nothing and
    removes a rename that could disable the feature without an error.
2.  **One `try` wraps the whole paginator** (`:596-628`), so a failure on page 2 leaves
    page 1 populated, bypasses the `if not items:` guard at `:630`, and caches a
    truncated catalog for 300 seconds. Nothing marks the result partial, so a caller
    cannot tell it from a complete one.

Behind both sits a fault only the classifier can hit: `endOfStandardSupportDate` and
`endOfExtendedSupportDate` are `timestamp`-typed in the service model, so botocore
returns timezone-aware datetimes, while `_utcnow_naive()` (`backend/main.py:91-93`)
returns naive UTC. The subtraction the classifier needs raises `TypeError`. The
classifier normalises both sides to naive UTC inside its own boundary rather than at
the call sites, so no caller has to remember to.

**Where the boundary is, stated because "handle timezones" is not an instruction.** Aware AWS
datetimes cross into Tesserak code at exactly one place: the row-mapping loop in
`_get_eks_supported_versions_sync`. That loop converts each date with
`dt.astimezone(timezone.utc).replace(tzinfo=None)` before putting it in the catalog, so
everything downstream — the classifier, the API response, the frontend — sees naive UTC and
never has to ask. The alternative, keeping them aware end to end, would mean every comparison
site having to know which convention it was given, and the frontend's `Date` parsing would
inherit the ambiguity. Naive UTC at the boundary is the repo's existing convention and the
cheaper of the two to keep consistent. Item 8 asserts both an aware and a naive input produce
the same `daysToStandardEnd`.

The function then splits into two consumers rather than one. **They are separate functions with
separate cache keys, not one function with a flag** — see the collision note below.

*   **Create targets** — `_get_eks_supported_versions_sync`, kept as-is apart from the two
    fixes. Keep the status filter and the `vpc-cni` fallback. The create wizard legitimately
    wants only versions a user may create onto, and its `Select` does no client-side filtering
    (`frontend/src/components/CreateCluster/ClusterEnvironment.tsx:489`). Cache key unchanged.
*   **Fleet version health** — a **new** function, `_get_eks_version_health_sync`, in
    `backend/main.py` (not in `eks_support.py`, which makes no AWS calls — item 1). Keep every
    status, record `unknown` rather than defaulting a blank to `STANDARD_SUPPORT` (`:560` does
    that today), never fall back to the add-on-derived list, and set `degraded: true` when the
    AWS call raised. **Cache key `eks_version_health:{region}`, distinct from the create
    path's.**

**Why two cache keys, and what happens without them.** The two consumers want different
contents: create targets drop `UNSUPPORTED` versions and may substitute a fallback; fleet health
keeps everything and never substitutes. If both wrote and read the same key, whichever ran last
would define what the other saw. That is not a performance issue, it silently defeats the
feature: **if the classifier reads the status-filtered catalog, `UNSUPPORTED` versions are
dropped and classify `unknown`, which is precisely the state that produces no alert.** The
cluster most in need of a warning is the one the cache collision hides.

**Who calls the fleet-health fetch, and what it costs.** Nothing calls it today — the four
existing callers of `_get_eks_supported_versions_sync` are `:638` (the `/api/eks/versions`
endpoint), `:1469` (cluster-create default), `:4592` and `:4604` (inside `_get_eks_ami_sync`),
and **none is on the `GET /clusters` path**. This design adds a fifth caller, in the list path
that builds `ClusterResponse` (`backend/main.py:1863-1875`), using the same connection the
surrounding code already resolved. Cost: one paginated `describe_cluster_versions` per region
per 300 seconds, shared by every cluster and every org in that region — **not** per cluster.
The region-only cache key does mean one org's fetch warms another's view. That is acceptable
because version support dates are public AWS data with no customer content in them; it is
stated because it is a cross-org read and a reader should not have to infer it.

So the claim that classification "adds no AWS call" is true **per request after the first**, and
false on a cold cache. It should be written that way rather than as an absolute.

**The `vpc-cni` fallback: the fleet-health consumer never uses it, and the create path keeps
it.** Today `if not items:` (`:569`) substitutes a list derived from the VPC CNI add-on's
version table, which carries no dates at all.

Two separate facts are easy to conflate here:

*   **The fallback stops firing on the create path** — not because the code is removed, but
    because the status-filter fix populates `items`, so the `if not items:` guard no longer
    triggers. It stays in the file as a last resort for the case where AWS genuinely returns
    nothing.
*   **The fleet-health consumer never has the fallback**, because a date-less entry is
    indistinguishable from a version whose support is unknown, and the classifier would score
    it `expired` and raise a false critical against a healthy cluster. Fleet health returns
    `degraded: true` with an empty catalog instead, and section C raises one
    `catalog_unavailable` alert in place of the per-cluster ones.

The `/api/eks/versions` endpoint is the **create-targets** consumer, so "stops falling back"
is true of it only in the sense of the first bullet above — the guard stops firing, the code
stays.

A single classifier turns a cluster version and the catalog into
`{state, endOfStandardSupport, endOfExtendedSupport, daysToStandardEnd, severity}`, where
`state` is one of `standard` / `standard_ending` / `extended` / `ending` / `expired` /
`unknown`. Section C's classifier table is the authority on the state-to-severity mapping.

**A version absent from the catalog is `unknown`, not `expired`.** It produces no critical. Only a cluster whose catalog
entry exists and whose `endOfExtendedSupport` is in the past, or whose `versionStatus` is
`UNSUPPORTED`, is `expired`. Conflating the two means a degraded AWS call or a version AWS
has just added marks the whole fleet critical, which is the opposite of the "never render
no-data as no-risk" goal — it renders no-data as maximum risk.

### B — The alert

Per decision 1, support state rides on `GET /clusters`. This is cheap: the list path already
calls `describe_cluster` per cluster at `backend/main.py:1827`, and `upgradePolicy`,
`platformVersion` and `health` are already on that dict. No new AWS call.

`ClusterResponse` (`backend/main.py:1201-1212`) is a closed Pydantic v2 model with eleven
fields and no `model_config`, so it must be edited rather than extended. Add the support
state as a nested object with a default, so old cached rows deserialize into the default
instead of erroring. Two construction sites need the field: the success branch at
`:1863-1875` and the deleted branch at `:1899-1910`, which has no live AWS data and can only
emit `unknown`.

Three things about this path are worth writing down as accepted rather than discovered later:

*   **The list is polled with `refresh=true` every 60 seconds**
    (`frontend/src/components/ClusterListManager.tsx:88-92`), which bypasses both the 60s
    in-process cache and the 300s `metadata_cache`. Any per-cluster work added here runs on
    that cadence. Support-state classification is pure arithmetic over an already-cached
    catalog, so it adds no AWS calls — but it must stay that way.
*   **`list_clusters()` is un-paginated** (`backend/main.py:1787`; `nextToken` is never read),
    so accounts above 100 clusters silently truncate and their clusters raise no alert. This
    is a pre-existing gap that the feature inherits. Out of scope, but recorded.
*   **`stateStatus` can reach the wire as `aws_state_missing`, `invalid_local_state` or
    `error`** (`backend/state_manager.py:161,174,199`), none of which are in the frontend
    union at `frontend/src/types/cluster.ts:8`. The classifier must treat those as `unknown`
    and still evaluate the version, or they fall through and produce nothing.

On the frontend, the chain at `Dashboard.tsx:325-363` becomes independent pushes. Each cluster
can then raise more than one alert, which is correct: a cluster that is both drifted and
end-of-life has two problems. The version-support alert deep-links to the cluster's upgrade
plan, which is what closes the loop.

Severity comes from the classifier, not from the version's AWS `status`, which is shown as
adjacent context. The alert body carries the cost and the consequence — extended support is
billed per cluster hour, and at the end of the 26-month lifecycle AWS upgrades the control
plane on its own, leaving node groups and add-ons behind.

### C — Alert dispositions

Per decision 5, a new org-scoped table. `ApprovalRecord` (`backend/db.py:295-313`) is the
shape to copy, though note the repo holds two timestamp conventions — `ApprovalRecord` uses
`String(64)` ISO strings while the newer `ClusterAccessAuditRecord` (`:360-377`) uses
`DateTime`. Use `DateTime` with `_utcnow_naive`, matching the newer table.

**Neither new table goes in `_TENANT_TABLES`.** That list (`backend/db.py:405-414`) drives a
legacy-discovery pass that issues `SELECT DISTINCT user_email FROM "<tbl>"` unguarded
(`:676-682`, `:725`) with no `except` — a table registered without a column of *exactly that
name* crashes application startup, because the call runs at import time via
`backend/main.py:71`. `alert_dispositions` has `decided_by` and `cluster_upgrade_records` has
`requested_by`. Having an actor is not the same as having a column named `user_email`, and
neither table is legacy-discovery material: `cluster_access_audit_logs` is not in the list
either, and that is the precedent. Both tables instead need explicit registration in the
org-delete sweep and in the portability enumerations, which is where their tenant behaviour
actually comes from.

`Base.metadata.create_all` runs on every `init_schema`, so a brand-new table needs no manual
migration. But it uses `checkfirst=True`, so a database where the table already exists with a
different column set gets neither the column nor the `ix_<tbl>_org_id` index — relevant only
if a partial deploy happened first.

Register the model in the org-delete sweep at `backend/org_context.py:1430-1438`. There is no
generic tenant sweep, and `cluster_access_audit_logs` is missing from both the sweep and the
export list, so "wherever the others are" is not a reliable rule — this has to be explicit.

Every read and write carries `org_id` as a non-negotiable predicate on both sides. The pattern
to copy is `POST /api/approvals/{approval_id}/decision` (`backend/tesserak_router.py:1164-1246`).
Do not copy `list_cluster_access_audit` (`backend/cluster_access.py:1786-1793`), whose org
filter is conditional and would widen across tenants on a blank org.

#### C.1 — The classifier, and the state-to-severity mapping

Section A's classifier is the only place a support state becomes a severity **or a
dismissal expiry**. Stated once, here, so no caller re-derives either:

| State | Condition | Severity | Dismissal expires at | Alert body says |
| --- | --- | --- | --- | --- |
| `standard` | `endOfStandardSupport` more than 30 days out | *none — no alert* | n/a | — |
| `standard_ending` | `endOfStandardSupport` within 30 days and not past | `warning` | `endOfStandardSupport` | Standard support ends on `<date>` (N days). Upgrading is one minor version at a time. |
| `extended` | Past `endOfStandardSupport`, and **more than** 30 days from `endOfExtendedSupport` | `critical` | `endOfExtendedSupport` | Running on extended support, billed per cluster hour. Standard support ended `<date>`. |
| `ending` | Past `endOfStandardSupport`, and within 30 days of `endOfExtendedSupport` | `critical` | `endOfExtendedSupport` | AWS will upgrade the control plane on `<date>` if nothing changes. Node groups and add-ons will be left behind. |
| `expired` | Past `endOfExtendedSupport`, or `versionStatus` is `UNSUPPORTED` | `critical` | **not dismissable** — acknowledge only | Past the 26-month lifecycle. AWS's forced auto-upgrade is imminent or has happened. |
| `unknown` | Version absent from the catalog, or the catalog call failed, or `stateStatus` is `aws_state_missing` / `invalid_local_state` / `error` | *none — no per-cluster alert* | n/a | The fleet-level `catalog_unavailable` alert covers this instead. |

**The six conditions partition the timeline; they do not overlap.** An earlier
draft gave `extended` the condition "within 30 days of `endOfExtendedSupport`" —
identical to `ending`'s — which made one a strict subset of the other: two states
a cluster could never be distinguished between, sharing a severity and an expiry
but carrying different message text. The implementation evaluates most-severe
first and returns on the first match, and `backend/test_eks_support.py` sweeps a
grid of standard/extended offsets asserting every pair resolves to exactly one
state, so reintroducing the overlap fails the build rather than shipping quietly.

**Why the expiry column is per state.** The rule is decision 6's principle — a dismissal expires with the thing it suppresses — applied
correctly. The thing a `standard_ending` alert suppresses is standard support, so it expires at
`endOfStandardSupport`. The thing an `extended` or `ending` alert suppresses is *extended*
support, which does not end until `endOfExtendedSupport`. A single rule keyed to
`endOfStandardSupport` makes those three critical states **undismissable**: the alert fires only
after that date has passed, so a dismissal written against it is already expired and C.4's
expiry handling removes it on the next read. Triage would have no-oped on exactly the alerts
the feature exists for.

**`expired` is undismissable on purpose.** Past the 26-month lifecycle AWS force-upgrades the
control plane, so there is no such thing as "no fix required" — the fix is mandatory, and a
dismissal there would be a false statement the product makes on the customer's behalf. The
14-day acknowledgement covers the legitimate case ("we know, we're handling it") without
recording a judgement the product cannot support. `expired` is also a transient state: once
AWS acts, the cluster moves to a new version and the alert clears itself.

`unknown` deliberately produces **no** per-cluster alert. A critical on "we could not read
the catalog" is a false critical about the customer's cluster, and would be dismissed on
sight, taking the real ones with it.

**The classifier's `critical` is a domain word, not a wire value, and it must be mapped before
it crosses the boundary.** `PlatformAlertSeverity` is `'error' | 'warning' | 'info'`
(`frontend/src/types/platform.ts:158`) and item 18 forbids adding a fourth value. The mapping is:

| Classifier severity (domain) | Wire severity | Renders as |
| --- | --- | --- |
| `critical` | `error` | the **CRITICAL** chip — `SEVERITY_STYLES.error.label` is literally `'CRITICAL'` (`Dashboard.tsx:55`) |
| `warning` | `warning` | the WARNING chip |
| *no alert* | — | — |

**This matters more than a compile error.** `Dashboard.tsx:691` reads
`SEVERITY_STYLES[alert.severity] || SEVERITY_STYLES.info`. So a `critical` that reaches the
browser — from an API payload typed as a string, or a cached row written before the mapping
existed — does not fail the build. **It renders as a blue INFO chip.** A cluster about to be
force-upgraded by AWS would look informational. The mapping therefore has to be applied on the
backend before serialization, not in the component.

`severity_at_disposition` stores the **wire** vocabulary (`error` / `warning` / `info`), so the
document holds one severity vocabulary end to end rather than two. C.3's fingerprint hashes the
wire value, because that is what `severity_at_disposition` holds and what the re-open rule
compares against.

#### C.2 — Rule codes, enumerated

The disposition key needs a stable `rule_code`. The enumeration below lists the families
**verified against the two actual producers**, and any future code added here must name a
family that exists in one of them, or say explicitly that it is new. Five plausible-sounding
families — cluster health degradation, node-group health, add-on age, stalled deployments,
quota pressure — do not exist in this repository and are deliberately not listed.

**Producer 1 — `_build_overview_alerts` (`backend/tesserak_router.py:607-727`), seven families:**

| `rule_code` | Existing alert id | Scope |
| --- | --- | --- |
| `aws_disconnected` | `alert-aws-disconnected` | account |
| `integration_unhealthy` | `alert-int-{integrationId}` | resource |
| `pipeline_failed` | `alert-pip-{pipelineId}` | resource |
| `approval_pending` | `alert-apr-{approvalId}` | resource |
| `cloud_drift` | `alert-drift-{resourceId}` | resource |
| `scan_warning` | `alert-scan-warn-{idx}` — positional id, **not triageable** | cluster |
| `guardrail_blocks` | `alert-guardrail-blocks` | account |

**Producer 2 — the `Dashboard.tsx` memo (`:322-369`), three families:**

| `rule_code` | Existing alert id | Scope |
| --- | --- | --- |
| `cluster_deleted` | `alert-eks-del-{clusterName}` | cluster |
| `cluster_state_difference` | `alert-eks-diff-{clusterName}` | cluster |
| `cluster_state_unsynced` | `alert-eks-missing-{clusterName}` | cluster |

**Two new codes this design adds:**

| `rule_code` | Produced by | Scope |
| --- | --- | --- |
| `version_support_ending` | `Dashboard.tsx` memo, from the support state on `ClusterResponse` | cluster |
| `catalog_unavailable` | `Dashboard.tsx` memo, when the fleet catalog arrives `degraded` | fleet — **not triageable** |

**Ten existing plus two new = twelve.** Five plausible-sounding families are **not** listed
because they do not exist in this repository: cluster health degradation, node-group health,
add-on age, stalled deployments, quota pressure. If a later increment adds one, it gets a row
here and a producer named in a file that exists.

**`alert-scan-warn-{idx}` cannot be dispositioned as written, and this document decides to
exclude it.** The `{idx}` comes from `enumerate()` over the warnings array, so the id re-mints
whenever an earlier warning is added or removed. Keying on it would produce a disposition that
attaches to a different warning the next time the array shifts — which is the exact failure the
stable-key requirement exists to prevent.

The alternatives are to key on something stable inside the warning payload, or to exclude
scan warnings from triage. **Excluded.** Scan warnings are a pre-existing family with no
triage requirement, the payload's stability is unverified, and adding a keying scheme for a
family nobody has asked to dismiss is scope. `scan_warning` keeps its rule code so the family
is named, and is marked **not triageable** in the table above. If a customer later asks to
dismiss scan warnings, the keying work is additive.

**Key identity on the client is a one-sentence gap, not a wire change.** `PlatformAlert`
(`frontend/src/types/platform.ts:160-169`) carries eight fields and none of
`org_id` / `account_id` / `region` / `cluster_name`, so the client cannot build a conforming
key for a *server*-side alert. But the two codes Phase 3 actually raises are both built in the
memo from a `Cluster` object, which already carries `name`, `accountId` and `region`
(`frontend/src/types/cluster.ts:1-13`). Only `org_id` is missing, and the server has it on
every request via `resolve_tenant_context`. So: **the server stamps `org_id` into each alert it
emits; the client supplies the rest.** Server-side families are not triageable in this
increment, and that is stated rather than discovered.

Two key shapes follow, because a cluster-scoped alert and a resource-scoped one do not have
the same natural key:

```text
cluster-scoped:  rule_code | org_id | account_id | region | cluster_name
resource-scoped: rule_code | org_id | account_id | region | cluster_name | resource_kind | resource_name
fleet-scoped:    rule_code | org_id
```

`resource_kind` is one of `nodegroup` / `addon` / `deployment`. Version, date and severity are
deliberately excluded from all three: excluding the date stops the key re-minting as
days-remaining ticks, and excluding the version means an upgrade does not silently re-raise a
dismissed alert.

#### C.3 — Fingerprint, and when a disposition re-opens

`alert_key` is the string form of the applicable key shape above — it is stored, not
recomputed, so a stored row can be joined back to a live alert.

`observed_fingerprint` is the thing the re-open rule actually compares. It is a SHA-256 over
the canonical JSON of `{version, endOfStandardSupport, endOfExtendedSupport, severity}` for a
`version_support_ending` alert, and over `{status, stateStatus}` for the state-family codes.
It is stored as a 64-character hex string. If the recomputed fingerprint differs from the
stored one, the observation has materially changed and the disposition re-opens regardless of
whether severity rose — a cluster that moved from 1.31 to 1.30 *downward* is also a change
worth re-surfacing.

#### C.4 — Where dispositions merge into the rendered list

The merge point is named because it is the one place two sources of truth meet.

*   **Merge point:** `Dashboard.tsx`, inside the `allAlerts` memo, *after* the alert list is
    built and *before* `filteredAlerts` is computed. Dispositions never reach the alert
    builders; they are applied on the frontend to a fully-formed alert list.
*   **Server's job:** `GET /api/alerts/states` returns each stored disposition with its
    effective status. It computes; it does not persist.
*   **Frontend's job:** join each alert's `alertKey` against the state map; attach
    `{status, decidedBy, decidedAt, expiresAt, reOpened}` to the alert object; then compute
    `filteredAlerts`.
*   **Who computes `expiresAt`:** the **server**, at write time. `acknowledged_at` and
    `expires_at` are stored as `DateTime`; the client never derives an expiry. The client clock
    is not trusted and the 14-day acknowledgement window is an enforcement property, not a
    display one.
*   **Who applies expiry and re-open:** the **server**, computed **in the response, not written
    to the table**. On `GET /api/alerts/states` the server compares each stored row's
    `expires_at` against now and its `observed_fingerprint` against the current observation, and
    returns the row with an effective status of `expired` or `reopened` accordingly. **It does
    not write those transitions.** Persisting them happens only on a gated write path — the
    decision endpoint (`alerts:ack` / `alerts:disposition`) and the upgrade-status
    reconciliation in section E.
*   **Fetch cadence:** once per dashboard mount, plus once after any successful
    `POST /api/alerts/{key}/decision`. Not on the 60-second cluster poll.
*   **`swrCache` interaction:** dispositions are **not** written to the `localStorage`
    overview cache. A stale "dismissed" after another admin re-opens an alert is worse than one
    extra request per mount.

`GET /api/alerts/states` request and response:

```text
GET /api/alerts/states?observations=<url-encoded JSON array>

  observations: [
    { "alertKey": "version_support_ending|org|123|us-east-1|prod",
      "fingerprint": "<64-hex>", "severity": "error" }
  ]

200 OK
{
  "states": [
    { "alertKey": "...", "storedStatus": "no_fix_required",
      "effectiveStatus": "expired",          // storedStatus corrected on read
      "decidedBy": "a@b.c", "decidedAt": "2026-12-01T09:00:00Z",
      "expiresAt": "2026-12-15T09:00:00Z",
      "severityAtDisposition": "warning" }
  ]
}
```

`POST /api/alerts/{alert_key}/decision` request and response, specified because an earlier
draft named the endpoint without it:

```text
POST /api/alerts/{alert_key}/decision

  alert_key: path parameter, one of the three key shapes in C.2
  Body:
    { "status":  "acknowledged" | "no_fix_required",   // required
      "note":    "<optional free text, max 2000>" }    // stored on no_fix_required

201 Created
{
  "alertKey": "...", "status": "acknowledged",
  "decidedBy": "a@b.c", "decidedAt": "2026-12-11T09:00:00Z",
  "expiresAt": "2026-12-25T09:00:00Z"        // 14 days for ack; per C.1 for a dismissal
}

400  status is not one of the two accepted values
403  caller lacks alerts:ack (acknowledged) or alerts:disposition (no_fix_required)
404  alert_key is not recognised as one of the three key shapes
409  a live disposition already exists for this key — the caller must supersede it
     explicitly rather than racing the partial unique index
422  status is no_fix_required and the alert's state is `expired` (C.1: not dismissable)
```

**Every NOT NULL column is server-derived from `alert_key`; the client sends only `status` and
`note`.** The server parses the key by its shape: `rule_code` is the first segment, and
`org_id` / `account_id` / `region` / `cluster_name` follow per the cluster-scoped or
resource-scoped shape in C.2. `org_id` is then re-checked against the resolved tenant context,
so a key naming another org is rejected rather than trusted. `observed_fingerprint` comes from
the alert's current severity and version, which the server recomputes — **not** from anything
the client asserts, because a client-supplied fingerprint would let a caller pin a disposition
against a stale observation. `severity_at_disposition` is the wire severity of the alert at the
moment of the decision. `account_id`, `region` and `cluster_name` are parsed from the key and
`resource_kind` / `resource_name` are null for cluster-scoped keys.

**Why this is a `GET` and performs no writes.** Clearing expired and re-opened rows on read,
and inferring `resolved` from an alert's absence in the client-supplied `observations` array,
are both wrong:

*   A `clusters:read`-scoped endpoint that writes is a hole, not a convenience. A viewer could
    clear or resolve every disposition in their org by posting an empty array, because
    absence-of-observation was the trigger. The document's own goal — "a viewer cannot change
    an alert's status, enforced on the server, not only by hiding a button" — was violated by
    the endpoint that implements it.
*   It was not only a malicious-use problem. The document itself says a degraded catalog read
    legitimately produces no alert for the affected clusters, and `list_clusters()` truncates
    above 100. So a partial `observations` array is a *routine* outcome, and C.4's clear-on-read
    would have resolved real dispositions org-wide on an ordinary day.
*   The absence rule was **redundant**, which is why deleting it costs nothing. The fingerprint
    includes `version` (C.3), so an upgrade changes it and fires the re-open rule on its own. A
    deleted cluster raises no alert at all, and the row already renders as "subject no longer
    exists" per decision 11. Both cases the absence rule existed to catch are handled elsewhere.

So the server computes the corrected view on every read and the client always sees the right
answer, while the table only changes when something gated writes to it. A stale row is
invisible until then, and the 90-day prune clears the leftovers.

The scope stays `clusters:read`. Reading someone's dispositions is not a privileged act, and
gating it would hide the triage state from viewers who need to see that something is already
known about. That is only safe because the endpoint no longer writes.

#### C.5 — Expiry and the `Resolved` state

Per decision 6 and the per-state column in C.1, acknowledgement expires after 14 days and
dismissal expires with the thing it suppresses: `endOfStandardSupport` for `standard_ending`,
`endOfExtendedSupport` for `extended` and `ending`. **`expired` is not dismissable** — see C.1
for why.

**A changed fingerprint means "recompute, then branch"** — it does not by itself mean either
re-open or resolve:

*   The new observation still produces an alert (e.g. the cluster moved from `standard_ending`
    to `extended` as time passed) → **re-open**. The disposition is void, the alert re-surfaces
    with a note, `reopened_at` is stamped.
*   The new observation produces no alert (the cluster was upgraded and is now `standard`) → the
    condition has cleared. Nothing needs to be *done* to the row for correctness, because with
    no alert there is nothing to join the disposition to — but the row is marked `resolved` so
    the history reads correctly and the 90-day prune can see it.

**How the server knows the second case, given there is no absence rule.** It doesn't infer it
from absence. The client sends observations only for alerts it currently sees, so a cleared
alert's key simply is not in the array — and the server, having no reason to touch that row,
leaves it alone. **The disposition is then inert rather than resolved**, which is harmless: no
alert means nothing to join it to. `resolved` is reached on the *next* write to that key, or not
at all, and the 90-day prune is the backstop.

**Open point worth a decision, flagged rather than resolved here.** Given the above, `resolved`
may be redundant for `alert_dispositions`: fingerprints cover every case where a condition
changes, and a vanished alert needs nothing done to it. Removing the state would leave
`active` / `acknowledged` / `no_fix_required` and simplify the partial unique index. But
decision 2 names `resolved` explicitly, so this is recorded as a question, not acted on.

**No absence-in-client-array rule is used for clearing or resolving, and there must not be
one** — see C.4 for the hole it opened. **No human can set `resolved`.** There is no endpoint
for it, and item 12 does not add one. `acknowledged` and `no_fix_required` are the only human
states; `pending` and `in_progress` exist for upgrades (item 24), not alerts.

Store `severity_at_disposition`, and on each recompute clear the disposition and re-surface
with a note when the new severity exceeds the dispositioned one **or** the fingerprint
changed. Store `first_seen_at` and `last_seen_at` server-side, because the payloads currently
stamp `timestamp: now` fresh on every request (`backend/tesserak_router.py:616`), so age
cannot be derived client-side.

#### C.6 — The two tables, in full

Both tables are written out column by column, because "a new org-scoped table" is not
implementable — column names without types are not enough to write the model.

**The column types here are fatal rather than cosmetic, so they are stated against source.**
`org_id` is **not** an integer, and neither is the primary key of the model being mirrored:
`organizations.id` is
`Column(String(64), primary_key=True)` (`backend/db.py:54`), and **all thirteen `org_id`
columns in `db.py` are `String(64)`** — six of them with `ForeignKey("organizations.id",
ondelete="CASCADE")`. `ClusterAccessAuditRecord`'s id is `String(64)` (`:365`), not an integer.
An `Integer` foreign key to a `String(64)` primary key does not create, and `Base.metadata.create_all`
would fail at startup rather than at first use.

`ClusterAccessAuditRecord` (`:360-377`) remains the shape to mirror, on these terms:
an inheritance-free `Base` subclass, a **`String(64)`** primary key populated by the app (not
autoincrement), `org_id` as **`String(64)`** with an index, and `DateTime` columns filled by
`_utcnow_naive()`. Column widths below match that model, not a guess.

**`alert_dispositions`** — `backend/db.py`, new model `AlertDispositionRecord`,
`__tablename__ = "alert_dispositions"`.

| Column | Type | Null | Default | Notes |
| --- | --- | --- | --- | --- |
| `id` | `String(64)` | no | app-generated | primary key — **not** autoincrement; matches `ClusterAccessAuditRecord.id` |
| `org_id` | `String(64)` | no | — | `ForeignKey("organizations.id", ondelete="CASCADE")`, indexed. `organizations.id` is `String(64)` |
| `alert_key` | `String(512)` | no | — | the key from C.2; `String(512)` because the resource-scoped shape runs long |
| `rule_code` | `String(64)` | no | — | denormalised from the key so a query can filter by rule without parsing |
| `account_id` | `String(32)` | no | — | matches `ClusterAccessAuditRecord.account_id` |
| `region` | `String(64)` | no | — | matches `ClusterAccessAuditRecord.region` |
| `cluster_name` | `String(128)` | no | — | matches `ClusterAccessAuditRecord.cluster_name` |
| `resource_kind` | `String(32)` | yes | `null` | `nodegroup` / `addon`; null for cluster-scoped |
| `resource_name` | `String(128)` | yes | `null` | null for cluster-scoped |
| `status` | `String(32)` | no | `"active"` | one of `active` / `acknowledged` / `no_fix_required` / `resolved` / `superseded` — width matches the model's other status columns. The partial unique index covers the first three only |
| `severity_at_disposition` | `String(16)` | yes | `null` | **wire** vocabulary only: `error` / `warning` / `info`. The classifier's domain word `critical` is mapped to `error` before it is stored — see C.1 |
| `observed_fingerprint` | `String(64)` | no | — | SHA-256 hex, per C.3 |
| `decided_by` | `String(255)` | yes | `null` | user email of whoever decided; satisfies the audit requirement. Named `decided_by`, **not** `user_email`, so the table must not go in `_TENANT_TABLES` |
| `decided_at` | `DateTime` | yes | `null` | |
| `expires_at` | `DateTime` | yes | `null` | null for `active`; server-computed per C.4 |
| `reopened_at` | `DateTime` | yes | `null` | set when the re-open rule fires |
| `note` | `Text` | yes | `null` | optional operator note on `no_fix_required` |
| `first_seen_at` | `DateTime` | no | `_utcnow_naive` | |
| `last_seen_at` | `DateTime` | no | `_utcnow_naive` | |
| `created_at` | `DateTime` | no | `_utcnow_naive` | |
| `updated_at` | `DateTime` | no | `_utcnow_naive`, onupdate | |

Twenty-one columns. One consequence follows from the nullability and is decided here rather
than left to an implementer: `account_id`, `region` and `cluster_name` are all `NOT NULL`, so
the **fleet-scoped** `catalog_unavailable` alert — whose key is `rule_code | org_id` and nothing
else — cannot be stored in this table without either nullable columns or sentinel values.

**It is kept out of the table, and `catalog_unavailable` is not triageable.** Adding nullable
columns and sentinels to accommodate one alert nobody has asked to dismiss is worse than the
limitation it removes. A fleet-wide "the version catalog could not be read" is not a decision
anyone records; it clears itself when the AWS call succeeds. Marked as such in C.2, so the
limitation is visible rather than discovered when someone tries to build it.

Indexes: `ix_alert_dispositions_org_id` (required by the tenant convention), and a **partial
unique index** `uq_alert_dispositions_active` on `(org_id, alert_key) WHERE status IN
('active', 'acknowledged', 'no_fix_required')`, so at most one live disposition exists per
alert per org and `resolved` rows accumulate as history. Postgres supports partial indexes and
SQLAlchemy expresses this with
`Index("uq_...", "org_id", "alert_key", unique=True, postgresql_where=text("status IN (...)"))`.

Retention (M30, and decision 11's "prune after a stated window", now stated): rows where
`status = 'resolved' AND updated_at < now() - interval '90 days'` are deleted. Rows in
`active` / `acknowledged` / `no_fix_required` are never swept; they are cleared by the re-open
rule instead. This is the first pruning anywhere in the repository, and it is deliberately
narrow: one table, one predicate, no configuration.

**Where the sweep runs.** **There is no cache-expiry path in this repository for the prune to
ride.**

`metadata_cache` is **read and written** in several places —
`backend/cluster_access.py:921` and `:1036-1041`, `backend/cluster_explorer.py:304-329` — and
**deleted in four production places**, all keyed invalidation, none of them by age:

| Site | Key pattern | Triggered by |
| --- | --- | --- |
| `backend/main.py:302-312` | `eks_clusters::{org}::%` | cluster list invalidation |
| `backend/cluster_explorer.py:274-277` | `k8s_summary::{short_arn}::%` | connector change |
| `backend/cluster_explorer.py:1850-1853` | `k8s_summary::{short_arn}::%` | connector change |
| `backend/cluster_access.py:722-725` | `k8s_fleet::{scope}` | fleet cache invalidation |

A fifth delete exists at `backend/benchmark_workspace.py:347`, which is a benchmark script and
not production code. `backend/connections.py:1607` deletes an access-key row, not a cache row,
and is not counted.

**Age is compared against a TTL on read in several places**, so stale rows are ignored rather
than swept — but no code ever deletes one for being old. There is therefore no scheduler to
attach a prune to, and the prune has to run on read. (Two reviewers independently challenged
this enumeration and each got a different count — three and five. Four is the number; the
conclusion neither was disputing.)

So the prune uses the same **read-time reconciliation** mechanism section E uses for the
upgrade status transition: any path that already touches `alert_dispositions` for an org runs
the 90-day delete for that org as part of the same transaction. One mechanism, and it needs no
scheduler, no job table and no new framework — which is what Non-Goals requires. The cost is
that pruning is lazy and stops when nobody looks, which for a 90-day retention of already-
resolved rows is an acceptable trade.

**`cluster_upgrade_records`** — `backend/db.py`, new model `ClusterUpgradeRecord`,
`__tablename__ = "cluster_upgrade_records"`. See item 24 for the column list; section F reads
it, and the rollback path depends on `previous_version` being written *before* the first
mutating call.

Per decision 3, the UI keeps the four severity pills and adds a separate `Active | Dismissed`
toggle. This is not a cosmetic choice: `AlertFilter` is a closed union of severity values
(`Dashboard.tsx:48`), the predicate compares `a.severity === alertFilter` (`:371-377`), and
the counts read `allAlerts` rather than `filteredAlerts` (`:379-381`). Widening the union
with a disposition value would make the predicate compare severity against
`"no_fix_required"`, which is never true — the tab would render empty with no error, and the
empty-state text interpolates the filter value directly (`:665`), reading "No
no_fix_required alerts right now". Threading the toggle touches four places: the memo
dependency at `:369`, the predicate, the three counts, and the pill labels at `:621-645`.

The two axes are orthogonal and the mapping between them is stated here, because the earlier
draft named the toggle without saying which stored statuses land on which side of it:

| Stored `status` | `Active` toggle | `Dismissed` toggle |
| --- | --- | --- |
| *(no disposition row)* | yes | no |
| `active` | yes | no |
| `acknowledged` | yes — acknowledged is not hidden | no |
| `no_fix_required` | no | yes |
| `resolved` | no | no — filtered out entirely; reachable only from the cluster's own history |

So `Active` means "still demanding attention", which includes acknowledged-but-unresolved,
and `Dismissed` means "a human has said no action is required". Acknowledging an alert is not
the same as putting it away, and the toggle is named so that reading is forced. The counts
shown on the pills are computed over the `Active` set only, per decision 3; the `Dismissed`
toggle shows its own count next to the toggle rather than on the pills.

Two constraints on where this goes. `Dashboard.tsx` is already 1232 lines and owns KPI cards,
recent deployments and cluster-list wiring, so extract `frontend/src/components/Alerts/`
first — following the `components/Clusters/` convention of one dialog per file, a private
props interface, and a colocated camelCase util module. And the overview payload is cached in
`localStorage` under a single key with a 260,000-byte cap
(`frontend/src/utils/swrCache.ts:15`); per-cluster support state plus per-cluster alerts may
push a large fleet past it, at which point caching silently stops and every reload refetches.

### Scope registration: what is default, what is grantable

Three new scopes: `alerts:ack`, `alerts:disposition` and `clusters:upgrade`. They share one
mechanism, and the distinction that matters is between what a role receives *by default* and
what it *can be granted*. Those are separate axes and only the first is code.

| Scope | owner | admin | operator | viewer |
| --- | --- | --- | --- | --- |
| `alerts:ack` | yes, via `*` | add to admin list | add to operator list | no |
| `alerts:disposition` | yes, via `*` | add to admin list | no | no |
| `clusters:upgrade` | yes, via `*` | add to admin list | no | no |

**The defaults are hardcoded, and that is fine.** `_ADMIN_PLATFORM_SCOPES`
(`backend/rbac_policy.py:36-63`) and `_OPERATOR_PLATFORM_SCOPES` (`:65-82`) are literal Python
lists, so changing who holds a scope out of the box is a code change. Owner needs no edit —
it holds `["*"]` at `:86`. Admin's preset expands `list(_ADMIN_PLATFORM_SCOPES)` in two places,
`:99` and `:107`, covering both the top-level scopes and the embedded allow-rule, so a single
insertion covers both. Viewer holds only the `*:read` wildcard (`:125`, `:133`), so any scope
not ending in `:read` is denied automatically on both backend and frontend — no viewer edit is
needed, and one should not be made.

**Granting beyond the defaults needs no code at all.** No server-side allowlist of scope
strings exists. `allow_scopes` is assembled from the preset plus whatever `platformScopes`
appear in bound policy rules (`:565-583`), and `_scope_matches` (`:430-441`) is
case-insensitive with three wildcard forms. So an administrator can grant `clusters:upgrade`
to an operator, a group, or a custom role through an org access policy binding, and it takes
effect immediately. This is the "attach later" behaviour, and it is a property of the existing
design rather than something to build.

**A grant works today, and one frontend defect makes it hard to discover.**

**`PLATFORM_SCOPE_PRESETS` does not gate what can be granted, and the truncation at it is
not a blocker.** `frontend/src/pages/Settings.tsx:2398` is `helperText` on a free-text
`TextField`, not a picker:

```jsx
helperText={`Examples: ${PLATFORM_SCOPE_PRESETS.slice(0, 8).join(', ')}`}
```

The value actually saved comes from `rule.platformScopesText`, parsed by
`parseCsvList(draft.platformScopesText, [])` at `Settings.tsx:154`. An administrator types
`clusters:upgrade` into that field and it is stored verbatim. The `slice(0, 8)` truncates
only the example list shown beneath the input. The grantable axis is therefore usable today,
with no code change, and item 14 is a documentation-quality change rather than a blocker.

What *is* real, and what item 14 fixes:

1.  `PLATFORM_SCOPE_PRESETS` (`frontend/src/pages/Settings.tsx:94-110`) holds 15 entries and
    is missing twelve admin scopes plus `*:read`, so the example text under the field
    under-represents what can be typed. It is a hint, not a constraint. Item 14 completes the
    array and raises or removes the `slice(0, 8)` so the hint is honest. Until then an
    administrator has to know the scope string exists to type it — a discoverability problem,
    not a permission problem.
2.  The role fallback inside `canPlatform` (`frontend/src/auth/AuthContext.tsx:802-824`) runs
    whenever `effectivePermissions` is null, which includes every org switch because a
    `useLayoutEffect` resets it at `:737-739`. Its operator denylist at `:813-819` is five
    hardcoded entries and includes neither `clusters:upgrade` nor `alerts:disposition`, so
    during that window the UI shows both actions to an operator and the backend then rejects
    both with 403. Item 15 adds **both** to the denylist. The same fallback already
    mis-grants `clusters:write` to operator, a pre-existing divergence asserted at
    `backend/test_rbac_policies.py:574`, and this change should not widen it further.

**One asymmetry to record rather than fix silently.** `can_platform_permission` is deny-first
with no owner bypass (`backend/rbac_policy.py:632-642`), while the frontend returns true for
owner before consulting any deny list (`AuthContext.tsx:780`) — an owner explicitly denied a
scope by a bound policy would see the action enabled and receive a 403.

**A case asymmetry that is latent, not a live defect.** The two isolated observations are true: `_scope_matches`
lowercases both sides (`backend/rbac_policy.py:431-432`) and `matchesPlatformScope` does not
(`frontend/src/auth/AuthContext.tsx:714`). But **a mixed-case scope never reaches the frontend
matcher**, because the backend normalises on the way in *and* on the way out:

*   **Write path:** `_validate_policy_rules` (`backend/rbac_policy.py:1131-1153`) routes every
    inbound rule through `normalize_policy_rule`, which lowercases platform scopes via
    `_clean_str_list(..., normalizer=lambda s: s.lower())` (`:318`, applied at `:299-301`). Both
    writers persist the normalised list — `rules_json=normalized_rules` at `:1935` and
    `pol.rules_json = normalized_rules` at `:1991`.
*   **Read path:** `resolve_effective_permissions` lowercases the preset scopes at `:565` and
    re-normalises every stored rule at `:572`, and `serialize_effective_permissions` (`:615-629`)
    emits exactly those values. `GET /api/orgs/{org_id}/access/me` (`:1301-1312`) is the only
    source `canPlatform` reads.

So a grant typed as `Clusters:Upgrade` is stored as `clusters:upgrade` and works today, with no
code change. **One writer bypasses normalisation** — the org-bundle import at
`backend/org_portability.py:948` writes `rules_json` unnormalised — but imported rows are
lowercased on read by the path above, so even that is not reachable by a user.

**Therefore: recorded, not fixed.** No item adds normalisation to `parseCsvList` or
`matchesPlatformScope`, and no test asserts mixed-case behaviour, because there is no
behaviour to assert. Such a change would be harmless defensive alignment at best. Note in
particular that normalising inside `parseCsvList` would be actively wrong: that helper is shared
by four fields at `Settings.tsx:150-154` — `clusters`, `namespaces`, `k8sResources` and
`platformScopes` — and Kubernetes resource kinds are case-sensitive.

**Where the guard lives.** Use `_require_platform_scope` from `backend/main.py:620-623`, not
the duplicate `_require_scope` at `backend/tesserak_router.py:887-890`. The two are
byte-for-byte equivalent but live in different modules, and the upgrade and rollback routes
belong with the cluster routes in `main.py`.

**Tests.** The role-to-scope matrix is asserted in exactly one place,
`backend/test_rbac_policies.py:281-292`, with fixtures for all five roles already present, so
new assertions cost nothing. HTTP-level coverage goes in
`test_explorer_and_platform_route_enforcement` (`:497-643`) — the viewer 403 loop at `:549-564`
accepts new `(method, path, body)` tuples directly, and the operator block at `:571-575` is
where the `clusters:upgrade` denial belongs. Prefer the stub-the-boundary-only style at
`:1911-1931`; `backend/test_fixes.py:1801` and `:1932` patch `_require_platform_scope`
wholesale, which bypasses the real engine and would let a broken gate pass.

### D — Upgrade plan (read-only)

`GET /clusters/{name}/upgrade-plan?targetVersion=X.Y`, gated on `clusters:read` per decision
12, and cached — a viewer can trigger it, and the computation is not free.

The response is a plan, not a mutation:

```text
{
  currentVersion, targetVersion,
  supportedTargets: [{ version, selectable, reasonIfNot }],
  hopCount,                       // >1 means sequential upgrades are required
  nodeGroups: [{
    nodegroupName, currentVersion, targetVersion,
    amiType, currentAmiId, recommendedAmiId,
    isCustomAmi, launchTemplateId, resolvable, blockerReason
  }],
  eksAddons: [{ addonName, currentVersion, targetVersion, source: "eks" }],
  communityAddons: [{ name, currentVersion, targetVersion,
                      compatibilityVerified: false,
                      requiresExplicitConfirmation: true }],
  blockingIssues: [{ code, message, severity }],
  connectorAccountId, connectorRegion,
  planHash
}
```

**`planHash` is defined here**, saying explicitly what it covers. It is a SHA-256 hex digest over the canonical JSON — sorted keys, no
whitespace — of exactly these fields, and nothing else:

```text
currentVersion, targetVersion, connectorAccountId, connectorRegion,
nodeGroups[].{nodegroupName, currentVersion, targetVersion, recommendedAmiId, isCustomAmi},
eksAddons[].{addonName, currentVersion, targetVersion}
```

Deliberately **excluded**: `blockingIssues` (its `message` text is human-readable and may
change without the plan changing, which would produce spurious 409s), `communityAddons`
(always `not_verified`, so it carries no information to detect drift in), `supportedTargets`
(a fixed derivation from the catalog), and `planHash` itself. The execution routes at section
E compare the supplied `planHash` against a recomputed one and return 409 when they differ,
naming the fields that changed.

**`connectorAccountId` and `connectorRegion` are in the response and in the hash** because
section E resolves the connector at execution time and the plan must be bound to the account
it was computed for. Without them a plan computed against one connector could be replayed
against another, and the pre-upgrade versions written to the record would describe a different
cluster than the one being upgraded.

Four things have to be true for this to be worth building.

**The AMI helper cannot be reused.** `_get_eks_ami_sync` (`backend/main.py:4577`) validates
`ami_type` against `_ALLOWED_EKS_AMI_TYPES`, which has five entries, all SSM path keys. Node
groups store the EKS enum (`AL2023_x86_64_STANDARD`) or `CUSTOM`. `_SSM_AMI_TO_EKS_ENUM`
(`:271-277`) has no reverse map anywhere in the repo, and its single consumer silently coerces
unknown values to a default. Feeding a live node group's `amiType` into the helper raises
HTTP 400 at `:4584` — the happy path fails. Build a new helper that inverts the enum map,
branches on `CUSTOM` to reuse the launch template id instead of resolving an image, fails
loudly on an unrecognised type, and returns a per-node-group result rather than raising. Note
the helper raises `HTTPException` from a `*_sync` function, so a broad `except Exception` in a
planner loop would swallow the bad-input 400 too.

**Add-on inventory must come from what is installed, not from a catalog.**
`_fetch_all_addon_versions_sync` (`:646-722`) has a fixed catalog of eight names and both
fallback paths return a hardcoded default flagged compatible. The planner instead reads
`_fetch_addons` (`ListAddons` then `DescribeAddon`, capped at 25), matches
`compatibilities[].clusterVersion` on exact equality, prefers the API's own `defaultVersion`
flag, and marks anything unresolved rather than substituting a string.

**The `compatibility` field is dropped from community add-ons, not carried as a constant.**
**Community add-ons carry two fields, not a `compatibility` one.** A field that can only ever
hold `"not_verified"` is a schema that says nothing. What they carry is: `compatibilityVerified: false` (always, until the Helm check ships) and
`requiresExplicitConfirmation: true`, which is what the UI actually acts on. A future
implementation that verifies compatibility flips the first and the second follows; a constant
`"not_verified"` string never would.

**Community add-ons come from `_fetch_helm_releases`, and that has a cost the plan endpoint
now inherits.** `_fetch_helm_releases` shells out to `helm list -A -o json` against the
cluster. Two consequences, both accepted rather than discovered later:

*   `_fetch_helm_releases` and `_fetch_addons` are both **nested closures inside
    `_get_cluster_details_sync`** (`backend/main.py:2378`), not module-level helpers. The
    planner cannot call them; they have to be lifted to module scope first, with the closure
    variables they read passed as arguments. This is a prerequisite for item 19, not a
    refactor that can be deferred.
*   Because the endpoint is gated on `clusters:read` (decision 12), **a viewer can cause a
    subprocess to spawn on the backend.** That is acceptable because the subprocess runs on
    the Tesserak host against a kubeconfig Tesserak already holds, is bounded by the 300-second
    cache in *Performance & cost*, and does no more than `helm list`. It is recorded here so
    that nobody later reads it as an oversight. If the cache is ever shortened below 60
    seconds, revisit: at that cadence a viewer could hold a pool of concurrent `helm`
    processes.

**Node-group fetching is serial and unguarded.** `_fetch_nodegroups`
(`backend/main.py:2440-2460`) makes up to 12 AWS calls per node group in a strict loop — 241
worst case — and a single failing `describe_nodegroup` fails the entire cluster-details
request with a 500, because there is no outer `try`. The planner uses the bounded pool pattern
already in the file (`backend/main.py:1913`, 6 workers) and returns per-node-group failures
instead of aborting.

**Blocking issues are the point of the plan.** An alert telling someone to upgrade, next to a
plan that then fails, is a self-contradicting product. The distinction that matters is between
**cannot upgrade** and **cannot roll back**. An earlier version put both in `blockingIssues`,
which contradicted the Goals; only the first belongs there.

*Hard blockers* — the upgrade cannot proceed:

*   Cluster status not `ACTIVE`
*   Target more than one minor ahead (with `hopCount` stating how many sequential upgrades)
*   Any node group with `amiType == "CUSTOM"` — `UpdateNodegroupVersion` rejects a version when
    a custom AMI is in use, and the fix (a new launch template version) is outside this product
*   Launch-template-managed node groups, same reason
*   A node group already outside the kubelet skew range

*Soft warnings* — the upgrade proceeds, with a stated consequence:

*   **A cluster with no managed node groups (Fargate).** This is a **warning, not a blocker**.
    Blocking here would make every Fargate-only cluster permanently un-upgradeable in Tesserak,
    contradicting the Goals bullet stating upgrade works on every cluster Tesserak can reach. The honest message is: *"This cluster has
    no managed node groups. The upgrade will proceed, but rollback is not available — Fargate
    does not support version rollback."* Inability to roll back is not inability to upgrade.

`blockingIssues` carries only the hard list; the soft list goes in a separate `warnings` array
on the plan response, rendered in the same place but without the confirm-to-proceed gate.

### E — Upgrade execution

Per decision 7, a guided sequence rather than one button or three disconnected ones.

`POST /clusters/{name}/upgrade` gated on `clusters:upgrade`, accepting the confirmed plan plus
`planHash`, returning 409 on drift. It performs the control-plane step only and returns
immediately; the response screen then offers the node-group and add-on steps with their
resolved targets pre-filled, in AWS's order.

#### E.1 — The three routes the guided sequence needs

Decision 7 says the screen *offers* the node-group and add-on steps. That is only true if the
routes behind those offers exist. All three, specified:

**Route prefix convention, stated once because the two routers disagree.** Cluster routes live in
`backend/main.py` and are registered **without** an `/api` prefix — `@app.get("/clusters")` at
`:1920`, `@app.get("/clusters/{cluster_name}")` at `:2772`, `@app.post("/clusters/{cluster_name}/sync")`
at `:3452`. Alert routes live in `backend/tesserak_router.py` and write the prefix into each path
— `@router.post("/api/approvals/{approval_id}/decision")` at `:1164`. Neither router sets a
`prefix=` on the `APIRouter` itself, so the decorator string is the whole URL.

**Therefore: cluster routes are `/clusters/...`; alert routes are `/api/alerts/...`.** An earlier
draft of the blocks below wrote `/api/clusters/...`, and item 23 declared this section
authoritative for "full paths", so an implementer following it would have registered URLs that
match nothing the frontend calls.

**Control plane**

```text
POST /clusters/{name}/upgrade
Scope: clusters:upgrade
Body:  { targetVersion, planHash, confirmCommunityAddons: bool }
Calls: eks.update_cluster_version(Name, Version, ClientRequestId)
IAM:   eks:UpdateClusterVersion
202:   { upgradeRecordId, updateId, status: "in_progress" }
409:   planHash mismatch, cluster not ACTIVE, or update already in progress
```

**Managed node group** — one route, covering **one node group per call**. Not all of them:
a single `update_nodegroup_version` call targets one node group, and batching would mean one
failed group failing the batch with no way to retry just that one. The UI issues one request
per group and reports per-group results, which is the partial-failure reporting decision 7
asks for.

**`CUSTOM` node groups are a hard blocker, not a route capability.** The AWS API does accept `releaseVersion`+`launchTemplate` as an alternative to
`version`, but using it means the customer has already built a new launch template version for
the target Kubernetes version — which is work outside this product. So the route rejects a
`CUSTOM` group with the same manual-action message section D gives, and the request body carries
`version` only.

```text
POST /clusters/{name}/nodegroups/{nodegroupName}/upgrade
Scope: clusters:upgrade
Body:  { version, planHash }
Calls: eks.update_nodegroup_version(ClusterName, NodegroupName, Version | LaunchTemplate)
IAM:   eks:UpdateNodegroupVersion
202:   { updateId, status: "in_progress" }
409:   node group not found, AMI type unresolvable, or another update in progress on it
```

**EKS add-on** — one route, one add-on per call, for the same reason.

```text
POST /clusters/{name}/addons/{addonName}/upgrade
Scope: clusters:upgrade
Body:  { version, resolveConflict: "none" | "preserve" }
Calls: eks.update_addon(ClusterName, AddonName, ResolveConflicts, Version)
IAM:   eks:UpdateAddon
202:   { updateId, status: "in_progress" }
409:   version not in the plan, or the add-on is not managed by EKS
```

`resolveConflict` is passed through, not chosen by Tesserak: `"preserve"` is the safe default
for a version-support upgrade because it does not silently delete a ConfigMap the customer
edited, and the plan screen states which one is being used before the call.

The three routes share the `planHash` check, the `_resolve_account_connection` resolution
described in section D, the upgrade-record write, and the `AccessDenied`-to-named-action
mapping from section G. A rollback reuses all three in reverse — see section F.

**`planHash` invalidates itself between the steps of a guided sequence, and a naive
implementation 409s on its own second click.** `planHash` covers cluster-level
`currentVersion` — section D lists it first among the hashed fields. The control-plane step
changes `currentVersion`. So the plan the screen holds is stale the instant step 1 returns, and
a step 2 that replays the hash it arrived with fails the drift check against a change Tesserak
itself just made.

The rule, therefore:

*   The **node-group and add-on routes** check the supplied hash against the plan
    **re-fetched after the control-plane step**, not against the plan the user confirmed.
*   The **response screen re-requests the plan** after step 1 rather than carrying its hash
    forward.
*   The **rollback route** re-fetches for the same reason — the cluster's version is not the
    version the plan was built from.

A stale hash that survives those rules is real drift, which is what the check exists to catch.
A stale hash caused by Tesserak's own preceding step is a bug, and it should fail loudly rather
than be silently tolerated.

This is worth stating explicitly because the alternative — dropping `currentVersion` from the
hash so the steps stop conflicting — would defeat the check. `currentVersion` moving
unexpectedly between plan and execution is exactly the case the 409 is for.

**A note on reusing an existing route.** `NodeGroupUpdateRequest` exists at
`backend/main.py:1173-1192` for the node-group *scaling* path (`PATCH`). It is not reused
here: its fields are `scalingConfig`-shaped, it is a `PATCH` on a resource whose identity is
the node group, and overloading it with a version change would make one request able to
resize and re-version a node group at once. A separate `POST .../upgrade` is more surface and
less ambiguity.

#### E.2 — The incomplete-upgrade indicator

The guided sequence can be abandoned after any step. The support alert does not cover this: it
reads the **control plane** version, which is the thing that determines support, so it clears
correctly while node groups and add-ons sit two versions behind. That is right for a support
alert and useless as a progress signal, which is why the gap needs its own surface.

**Placement is the whole design, and the dashboard is not it.** A dashboard alert would need
node group and add-on versions, which `ClusterResponse` does not carry — it has eleven fields
and none of them are node-group or add-on data (`backend/main.py:1201-1212`). Getting them
there means `_fetch_nodegroups` on the list path, which is 1 × `list_nodegroups` plus up to 12
calls per node group (`describe_nodegroup`, `list_updates`, up to 10 × `describe_update`) —
roughly 61 AWS calls for a five-node-group cluster and about 1,200 for a twenty-cluster fleet,
on a poll that fires **every 60 seconds**. `_build_overview_alerts` is no help either; it takes
`(integrations, res_data, rules, approvals, pipelines)` and sits on the 2-second poll.

So it is a **cluster detail page status**, not an alert:

| Placement | Data cost | Who sees it |
| --- | --- | --- |
| Dashboard Alerts card | ~1,200 AWS calls/min. Rejected. | everyone |
| **Cluster detail page** | **zero — the page already fetches both** | the person who did it |
| Upgrade flow page | zero — already lists remaining steps | the person who did it, immediately after |

The second and third cover the same human. Someone who upgraded a control plane and walked away
comes back to that cluster.

**What it says.** Compare the control-plane version on the record against the live node group
and add-on versions the detail page has already fetched, and show: *"Control plane on 1.33.
5 node groups still on 1.32, 2 add-ons not updated."* With a link to resume the sequence.

**Reconciling the record.** Tesserak's upgrade record says what it *intended*. If the customer
finishes node groups through the AWS console, the record still says they are pending, and the
banner would nag forever. The fix is a **write on a read**, done **server-side inside the
existing detail GET**: `GET /clusters/{name}` already fetches node group and add-on versions to
build its payload, so at that point it compares them against the record's `completed_steps`,
writes the difference, and returns the corrected summary in an `upgradeStatus` object.

**The client does not POST anything.** Moving the comparison server-side gives **one writer** for
`completed_steps` instead of two, and no cross-origin write from a page that currently makes
none.

The write-on-read is still unusual and is called out rather than buried, because it surprises
the next person who reads this code. The alternatives were a background job — forbidden by
Non-Goals, and it would poll AWS on a schedule for data only humans look at — or an
eternally-nagging banner, which is worse. The downside accepted is that the banner clears only
when someone opens the cluster. For a status aimed at the person who caused it, that is the
right failure mode.

**Dependency.** This indicator is only correct once the record reaches a terminal state, which
is the read-time reconciliation described earlier in this section. Without it the record sits
in `in_progress` forever and the banner has nothing to compare against. Both reconciliations
run in the same place — the detail GET — which is why they are one mechanism rather than two.

**Tesserak must record the plan itself, before the first mutating call.** This is not
preferable, it is required — the EKS `Update` record has no version field, so anything not
written down at this moment is unrecoverable. The row carries: the actor, the target version,
the pre-upgrade cluster version, the per-node-group pre-upgrade versions and AMI ids, the
resolved add-on targets, the `planHash`, and the AWS update id returned by the call. Write it
before, not after — the pipeline subsystem writes its record once at the end of a run
(`backend/pipelines_service.py:743-786`), and copying that timing would leave an in-flight
upgrade invisible.

**The row needs two timestamps, not one.** `started_at`
is written before the first mutating call, when `previous_version` is captured; `completed_at`
is written when the control-plane update reaches `Completed`. The rollback window is measured
from **`completed_at`**, because AWS's 7-day clock runs from when the upgrade finished, not
from when the user clicked. Computing it from `started_at` shortens the window by the length
of the upgrade, which for a large cluster is not negligible. `completed_at` is nullable: a
record with `started_at` and no `completed_at` is an upgrade still in flight, and rollback
against it is refused rather than estimated.

**Nothing writes those transitions unless this section says who does.** "Progress rides the
update records" is not sufficient — without a named writer this is a blocker, not a gap. Section F gates
rollback on `status = 'succeeded'`, and `uq_cluster_upgrade_records_inflight` covers
`('pending', 'in_progress')`. With no writer:

*   **rollback is unreachable**, because no row ever reaches `succeeded`; and
*   **a stuck row 409s every future upgrade on that cluster**, because the row never leaves
    `in_progress` and the unique index rejects each new attempt forever.

Alternative 13 rejected a job table and Non-Goals forbids a task framework, so the transition
is made **on read**, using the update records the design already reads:

> Any path that already fetches `updateHistory` for a cluster — the plan endpoint, cluster
> detail, and the rollback gate — checks in-flight rows for that cluster against the records AWS
> returns. On seeing `Completed` for the row's `update_id`, it writes `status = 'succeeded'`
> and stamps `completed_at` **from the AWS record's own completion timestamp, not from wall-clock
> at reconciliation time**. A row whose update is still running is left alone. A row older
> than 24 hours whose update has vanished from the list is marked `failed` with an explanatory
> `error`, because leaving it `in_progress` is the wedge described above.

**Why the timestamp comes from AWS and not from the clock.** `completed_at` is the sole basis
for the 7-day rollback window. If it were stamped at reconciliation time, it would record *when
Tesserak next happened to read the update record* — which could be hours or days after AWS
finished. That would **overstate** the window the product advertises, offering a rollback AWS
will refuse, and it would contradict this section's own stated rationale that AWS's clock runs
from completion rather than from the click. The `Update` shape carries `createdAt`; the
reconciler reads it off the record it is looking at and stores that. If the record carries no
usable completion time, store `completed_at` as null and **refuse rollback** rather than
guessing — a null is an honest "we do not know", and guessing opens the door to offering a hop
that fails.

This is riding the update records EKS already produces, not a new framework, and it is the same
mechanism the disposition re-open rule uses in C.4 and the prune uses in C.6. **One read-time
reconciliation mechanism, three jobs.** The cost is that the transition is lazy: a cluster
nobody opens still shows `in_progress`. That is acceptable because the only readers are the ones
that need it, and the 24-hour guard bounds the wedge.

Progress comes from the existing `updateHistory` path rather than a new job table. One fix is
worth making while in the file: `_fetch_updates` (`backend/main.py:2476-2483`) has no
`try/except`, unlike the per-node-group block at `:2449-2457`, so a permissions gap on
`ListUpdates` fails the whole cluster-detail request. Adding the guard removes the current
accidental signal that `updateHistory` being present proves the permissions exist — so the
guarded version must distinguish "no updates" from "could not read updates".

The cluster-level update read is capped at 15 records with no pagination (`:2481`). That is
fine for display and wrong for arithmetic, so the rollback window is computed from
Tesserak's own recorded timestamp, not from the EKS list.

### F — Rollback

Per decision 13, an action; per decision 14, reusing `clusters:upgrade`.

`POST /clusters/{name}/rollback`, same scope, same `planHash` discipline. It reads the
previous version from Tesserak's own upgrade record, because AWS will not tell it.

**Rollback is gated on a Tesserak record, and upgrade is not.** This is the resolution the
it is the single most important line in this section. Upgrade
works on **every** cluster Tesserak can see, including ones it did not create — `UpdateClusterVersion`
has no dependency on how the cluster came to exist, and restricting upgrade to Tesserak-created
clusters would make the support alert contradict the product, since the alert fires on a
cluster the alert cannot then act on. Rollback is different: it needs the previous version,
and the previous version exists only if Tesserak wrote it down.

So the UI must distinguish three cases, and they are not the same message:

| Situation | What the UI says |
| --- | --- |
| No upgrade record for this cluster | "Tesserak has not performed an upgrade on this cluster, so the previous version is not recorded. Rollback becomes available after the first upgrade Tesserak runs here." |
| A record exists, but its `completed_at` is more than 7 days ago | "The 7-day rollback window closed on `<date>`." |
| A record exists, inside the window | Rollback offered, with per-component eligibility below. |

Conflating the first with the second tells a user their window closed when in fact Tesserak
never had the information — a different problem with a different fix. Only the most recent hop
is reversible: after 1.31 → 1.32 → 1.33, AWS will go back to 1.32 only, not to 1.31, so the
record's `previous_version` is the only target and the UI must not offer a version picker.

Eligibility is checkable and must be reported per component, since the answer differs by
component. The first row is the precondition, and everything below it is only evaluated once
it passes:

| Check | Source |
| --- | --- |
| **A succeeded Tesserak upgrade record exists for this cluster** — the precondition for all of the below | `cluster_upgrade_records`, latest row with `status = 'succeeded'` |
| **The cluster's live version equals that record's `to_version`** | `describe_cluster` compared against the record. **If they disagree, Tesserak's record no longer describes this cluster** — the cluster was upgraded elsewhere, or a rollback already happened. Refuse with that message rather than offering a hop. Without this check the product offers a rollback the cluster has already had, or one AWS will refuse. |
| Inside the 7-day window | That record's `completed_at`, measured against **AWS's own completion timestamp**, not wall-clock at reconciliation time — see section E |
| Cluster upgraded in place, not created at this version | Implied by the row above: a record existing *is* the evidence of an in-place upgrade |
| Cluster `ACTIVE`, no update in progress | `describe_cluster` |
| Not force-upgraded at end of extended support | Upgrade policy plus support dates |
| Rolling back into extended support requires policy `EXTENDED` | See below — this one is a *fixable* precondition, not a blocker |
| Node groups can be rolled back | `amiType` is not `CUSTOM`, not Fargate |

**The consumed `succeeded` row is superseded when a rollback completes.** It moves to
`rolled_back_consumed`, which joins the partial unique index's in-flight predicate, so a second
rollback cannot read the same row and offer the version the cluster is already running on. An
Without it the eligibility query returns the same record forever.

**The `EXTENDED` policy check has an implementation path.** AWS requires the cluster's upgrade policy to be `EXTENDED` before rolling back to a
version now in extended support. `upgradePolicy.supportType` is read today at
`backend/main.py:2749` but never written. The rollback flow therefore does three things in
order: read `supportType`; if it is `STANDARD` and the target version is in extended support,
call `update_cluster_config(updateType='UpgradePolicy', params=[{Type:'SupportType',
Value:'EXTENDED'}])` (`eks:UpdateClusterConfig`, already in the role template); re-read to
confirm; then proceed. If the config update fails, the rollback is refused with a message
naming the policy change that did not happen, rather than attempting the rollback and failing
opaque. The plan screen states the policy change it is about to make, because it has a billing
consequence the user should see before confirming.

The ordering inverts, and the UI must say so: node groups go back first, then the control
plane, because a worker may not run newer than its API server. An upgrade that leaves a
cluster mid-sequence is a state the rollback flow has to handle explicitly rather than assume
away.

**The AMI helper predicts in both directions; EKS decides in both directions.** This is the
framing that keeps the feature honest, and it is the same for upgrade and rollback.
`UpdateNodegroupVersion` takes a `kubernetesVersion` and lands on the latest recommended AMI
for that version — Tesserak never names an AMI in the call. So the helper's job is to show the
user what they are about to get *before* they commit, not to drive the operation.

For an upgrade that prediction is straightforward: resolve the recommended AMI for the target
version and display it. For a rollback the prediction is less reliable and must degrade
gracefully. The SSM parameter `/aws/service/eks/optimized-ami/{ver}/{ami_type}/recommended/image_id`
for an older version may have been retired even though the rollback itself still succeeds. When
the lookup fails the plan must say *cannot preview the resulting AMI* rather than treating it
as a blocker — a failed prediction is not a failed rollback, and conflating the two would stop
people using a working escape hatch.

**Custom-AMI node groups are blocked in both directions, for the same reason.**
`UpdateNodegroupVersion` rejects the request outright with "You cannot specify the field
kubernetesVersion when using custom AMIs." The supported path is a new launch template version,
and the launch template id or name must match what was used when the node group was created.
Rollback is the more workable of the two, because the old custom AMI was already built and may
still exist; an upgrade needs a fresh AMI built for the new version, which is outside this
product. Either way the plan reports a hard blocker with a manual-action message and never
substitutes an SSM AMI for a deliberate custom image, because re-imaging replaces the node
root volume.

One item here is unverified and should be settled before the rollback preview ships: how far
back the SSM recommended-AMI parameters actually persist. It decides how often the rollback
preview can render an AMI at all, and it is a single `ssm:GetParameter` call against an older
version to answer.

Two data hazards specific to this feature. The `createdAt` values reaching the browser are
serialised with `json.dumps(default=str)` (`backend/main.py:2769`), producing
`"2026-11-25 13:15:00+00:00"`, which is not ISO-8601; `ClusterDetails.tsx:1795` parses it with
a bare `new Date(...)` while `NodeGroupDetailsDialog.tsx` uses a NaN-guarded formatter. Any
window arithmetic should use the server-side timestamp, not the rendered one. And an empty
`updateHistory` is indistinguishable from a permissions failure at that call site
(`:2456-2457` swallows everything), so it must never be read as "no prior version exists".

### G — Permission drift on already-connected roles

Every write this feature needs already exists in the role template at
`backend/templates/tesserak-aws-role.yml`: `eks:UpdateClusterConfig` at `:303` (the policy
change rollback performs), `eks:UpdateClusterVersion` at `:304`, `eks:UpdateNodegroupVersion` at
`:308`, and `eks:UpdateAddon` at `:313`. That does not help an existing connector, and the
reason is structural rather than incidental. What is genuinely missing from the template is the
two *read* actions — `eks:ListUpdates` and `eks:DescribeUpdate` — which item 3 adds.

**Tesserak never deploys the role.** It serves the template as a *download* at
`GET /api/connections/cloudformation-template` (`backend/main.py:4252`, gated on
`connectors:read`, returned with `Content-Disposition: attachment`). The customer deploys it
into their own account. There is no CloudFormation client anywhere in the backend — no
`create_stack`, no `update_stack`. Editing the template therefore only affects people who
deploy it afterwards.

**Nothing can detect the gap in advance, and the reasons compound:**

*   Connection verification checks credentials, not permissions. `test_connection`
    (`backend/connections.py:1014`) validates fields, assumes the role, reads an account id,
    and returns "Connection successful". An existing OIDC connector reports healthy while
    lacking `eks:UpdateClusterVersion`.
*   The template carries no content version. `AWSTemplateFormatVersion: '2010-09-09'` and the
    IAM policy `Version: '2012-10-17'` are format markers, not revisions, so there is no way to
    tell which revision a deployed stack came from.
*   The role cannot simulate its own policy. The template grants no
    `iam:SimulatePrincipalPolicy`, and it deliberately avoids IAM writes — the comment at line
    13 scopes `iam:PassRole` strictly, and line 141 explains the cluster role is pre-created so
    "TesserakRole never needs `iam:CreateRole` or wildcard PassRole". Tesserak cannot ask AWS
    whether the role may perform an action.
*   `permissionTier` is a label stored at connect time
    (`backend/connections.py:882`), free text, not a live probe.

Worse, the write statements sit behind `!If CreateWorkloadRoles` (`:292-293`), so a connector
provisioned as read-only audit has none of them at all. That is a legitimate configuration,
not a defect, and the feature has to survive it.

**What the design does about it.**

*Probe at execution and name the action.* This is the required part, because it is the only
signal that works for every connector including ones deployed years ago. Catch
`AccessDenied` and `UnauthorizedOperation` on the write and return a message that names the
missing action — `eks:UpdateClusterVersion`, not "operation failed" — states that the role
needs it, and links to the template download. It costs nothing, needs no new permission, and
converts an opaque 403 into a two-minute fix.

*Probe reads ahead of time, and say so when it cannot.* The plan endpoint's reads
(`DescribeCluster`, `ListNodegroups`, `DescribeNodegroup`, `ListAddons`, `DescribeAddon`,
`DescribeAddonVersions`, `ssm:GetParameter`) are all probeable by attempting them, so a
connector missing read permissions can be told before the user commits to anything. Write
actions cannot be probed at all, and the plan should state that plainly rather than imply the
upgrade is verified ready.

*Version the template.* Add a content version to the template and surface the current version
next to the download. This does not detect drift — Tesserak still cannot read the deployed
stack — but it makes "is my stack current?" answerable by a human, which is the only mechanism
available without cooperation from the AWS side.

**Deliberately not done:** having Tesserak update customer stacks. That requires IAM write
permissions in the customer's account, which the template avoids by design, and it is a large
trust expansion for a convenience.

**The general consequence, stated once:** there is no automatic path for a future feature that
needs a new IAM action. Every such addition is a manual stack re-deploy by the customer. That
should be written into `docs/FEATURES.md` as a standing note rather than rediscovered per
feature. "No automatic path" is acceptable; "no signal at all" is not, and the two together
above are what keep it from being the latter.

One open item sits here: whether to also compare connector age against a feature-to-minimum-
template-version map and warn "this connector predates the upgrade feature". It would convert
silence into a prompt, but it is a heuristic — an administrator who already re-deployed gets a
false warning — and Tesserak has no way to check. Recorded as an open question rather than
assumed.

### Data flow

```text
                    AWS EKS                         Tesserak backend
                    --------                         ---------------
 describe_cluster_versions ──► _get_eks_supported_versions_sync
   (support dates)                  │  [fix: versionStatus spelling,
                                    │        naive/aware datetimes,
                                    │        split into create-targets
                                    │        vs fleet-health]
                                    ▼
                              fleet version health
                                    │
 describe_cluster ─────────────► GET /clusters ──────────────┐
   (version, already            + support state              │
    called per cluster)         (ClusterResponse, closed)    │
                                    │                        │
 list_nodegroups /                 │                        │
 describe_nodegroup                │                        │
 list_addons / describe_addon      │                        │
 helm list -A -o json              │                        │
                                    ▼                        ▼
                              GET /clusters/{n}/upgrade-plan   Dashboard
                                [clusters:read, cached]         derives alert
                                    │                          client-side
                                    │                          (independent pushes,
                                    ▼                           not else-if chain)
                          POST /clusters/{n}/upgrade                 │
                          POST .../nodegroups/{ng}/upgrade           │
                          POST .../addons/{addon}/upgrade            │
                                [clusters:upgrade]                    │
                                    │                                │
                          ┌─────────┴─────────┐                      │
                          ▼                   ▼                      │
                   EKS UpdateClusterVersion   UPGRADE RECORD         │
                   UpdateNodegroupVersion     (written BEFORE        │
                   UpdateAddon                 the first mutation)   │
                                              started_at,            │
                     deep link ─────────────►  completed_at,         │
                                              previous version,      │
                                              per-nodegroup AMIs,    │
                                              actor, planHash        │
                                              └──────────► rollback eligibility
                                                   (latest status='succeeded' row)

                    Alert triage runs beside this, on a separate cadence:

 Dashboard ──GET /api/alerts/states───► alert_dispositions
   [observations: {alertKey,            READ-ONLY: returns each row with
    fingerprint, severity}]              effectiveStatus (expiry + fingerprint
              │                           mismatch corrected on read,
              │                           nothing persisted)
              └──────────────── join happens here, after allAlerts
                                is built and before filteredAlerts
 Dashboard ──POST /api/alerts/{key}/decision──► same table
             [alerts:ack → acknowledged,      THE ONLY WRITER,
              alerts:disposition → no_fix_required   apart from the
                                                     decision endpoint]
```

### What this plan deliberately does not do

*   It does not paginate `list_clusters`. Accounts above 100 clusters will still be under-
    alerted, and the fix belongs to the list path, not to this feature.
*   It does not build a job framework. Progress rides EKS update records; Tesserak stores
    intent, not execution state.
*   It does not check community add-on compatibility, per decision 15, and reports them as
    unverified rather than compatible.
*   It does not touch the dashboard's 2-second pipeline poll or the `_EKS_META_CACHE` migration.
    It *does* touch `PLATFORM_SCOPE_PRESETS` at `Settings.tsx:94-110`, but as a hint-text
    completeness fix rather than a blocker: the `.slice(0, 8)` at `:2398` is `helperText` on a
    free-text field, so grants work today without touching it.
*   It does not give an operator rollback, nor let an org allow upgrades while forbidding
    rollbacks or the reverse — both follow from decision 14's single scope.
*   It does not roll back a cluster Tesserak has never upgraded. That is a data limitation, not
    a product choice: the previous version does not exist anywhere Tesserak can read, and section
    F says so in those words rather than reporting a closed window.

--------------------------------------------------------------------------------

## Alternatives Considered

Each entry records what was considered, what it would have bought, and why it was not built.
Rejections marked *Rejected by author* were decisions the author made from the options
presented. Rejections marked *Rejected* follow from the code as it stands and are not
attributed to any maintainer.

### Where the support alert is computed

#### Alternative 1: Compute it server-side in `_build_overview_alerts` / `GET /api/overview`

*   **Pros**: one place that owns every alert; no new field on the cluster response; the
    backend already emits alerts in the exact shape the dashboard renders.
*   **Cons**: `GET /api/overview` has no platform-scope check (`backend/tesserak_router.py:840-845`,
    using `allow_default_email=True`) while the endpoint serving the same underlying data
    requires `clusters:read` (`backend/main.py:633`). The function receives no cluster
    inventory at all (`:607-613`). And the dashboard force-polls the endpoint with
    `refresh=true` every 2 seconds while a pipeline runs (`frontend/src/pages/Dashboard.tsx:138-142`),
    which bypasses the 30-second server discovery cache.
*   **Reason for Rejection**: Rejected by author — extend `GET /clusters` instead, which
    already inherits `clusters:read` and stays off the 2-second poll path.

#### Alternative 2: A dedicated `GET /api/clusters/version-health` endpoint

*   **Pros**: keeps `ClusterResponse` untouched; can read the persisted fleet snapshot instead
    of the live list; a natural home for richer fleet-wide reporting later.
*   **Cons**: a second place the dashboard fetches cluster health from, with its own caching,
    its own staleness, and its own scope decision. The data it would return is the same data
    `GET /clusters` already returns per cluster.
*   **Reason for Rejection**: Rejected by author in favour of extending the existing list.
    Worth revisiting if fleets grow past one account and region.

#### Alternative 3: Compute end-of-life in the browser with no server support

*   **Pros**: no backend change at all; ships fastest.
*   **Cons**: the frontend `Cluster` type carries only `version: string`
    (`frontend/src/types/cluster.ts:6`). There is no support-state field and no end-of-life
    table anywhere in `frontend/src`. The browser would have to hardcode release dates, which
    go stale silently and differ per region.
*   **Reason for Rejection**: Rejected — there is no client-side data to compute from, and a
    hardcoded date table is a worse failure mode than the one being fixed.

#### Alternative 4: Ingest AWS Health or EventBridge end-of-support events

*   **Pros**: push instead of pull; covers clusters Tesserak does not manage; AWS owns the
    accuracy of the dates.
*   **Cons**: the AWS Health API is gated on a paid support plan, not on IAM. An account
    without Business Support+, Enterprise or Unified Operations receives
    `SubscriptionRequiredException`, so this silently returns nothing for part of the
    customer base and cannot be the sole signal.
*   **Reason for Rejection**: Rejected on the support-plan constraint alone — **not** on the
    permission ground an earlier draft gave. That draft said this "adds a `health:`
    permission surface to customer connectors" and that existing connectors would need a
    stack re-deploy first. **That is false, and was checked live.** `SecurityAudit` v96
    already grants eleven `health:Describe*` actions including `DescribeEvents`,
    `DescribeEventDetails` and `DescribeAffectedEntities`; `ViewOnlyAccess` grants the
    `eks:` read actions; and `backend/templates/tesserak-aws-role.yml:267-268` attaches both
    policies under `ManagedPolicyArns:` with no `!If` and no tier gate. No re-deploy would
    be needed.

    The signal itself is real and was confirmed against this account:
    `health:DescribeEvents` returns two `AWS_EKS_PLANNED_LIFECYCLE_EVENT` entries, both
    `ACTION_REQUIRED` and `ACCOUNT_SPECIFIC`, with `startTime` values matching 1.33's and
    1.34's end-of-standard-support dates exactly. `DescribeEventDetails` on the open one
    names the version, both dates, the automatic upgrade target (*"all Amazon EKS clusters
    running on 1.33 will be automatically updated to Kubernetes version 1.34"*) and points
    at the affected resources. Revisit only if push notification or unmanaged-cluster
    coverage becomes a requirement.

### How an alert is disposed of

#### Alternative 5: No human close-state at all

*   **Pros**: no new table, no migration, no new scopes, no re-open rules. The alert list stays
    purely derived and can never disagree with AWS.
*   **Cons**: a team that decides "we accept this risk" has no way to express it, so the
    critical tab stays red for months and people stop reading it.
*   **Reason for Rejection**: Rejected by author — acknowledge plus dismiss, both expiring,
    with "resolved" set only by the system.

#### Alternative 6: A permanent "no fix required" state

*   **Pros**: closest to the original request; matches how change-management tickets usually
    work; simplest mental model.
*   **Cons**: "no fix required" recorded today is a claim about a support date, and that date
    moves. Nothing brings the alert back when the claim expires, so the tab becomes a
    graveyard of stale paper promises.
*   **Reason for Rejection**: Rejected by author in favour of expiring dispositions tied to the
    thing they suppress.

#### Alternative 7: A fourth severity chip for dismissed items

*   **Pros**: one filter row instead of two; no new UI concept.
*   **Cons**: `PlatformAlertSeverity` is a closed three-value union
    (`frontend/src/types/platform.ts:158`) and the counts, filter predicate and chips all derive
    from it (`frontend/src/pages/Dashboard.tsx:371-381`, `:621-645`). Severity and disposition
    are orthogonal — a critical alert can be dismissed and an info alert can be active — so a
    fifth chip would make "Critical" and "No fix required" mutually exclusive, and a dismissed
    critical would either vanish from the count or keep counting and make the chip lie.
*   **Reason for Rejection**: Rejected by author — keep the four severity pills and add a
    separate `Active | Dismissed` toggle.

#### Alternative 8: Store dispositions per user in `localStorage`

*   **Pros**: no schema change, no migration, no backend endpoint, matches existing frontend
    practice.
*   **Cons**: cannot enforce an admin-or-owner rule, cannot attribute a decision to a person,
    and does not silence the alert for anyone else.
*   **Reason for Rejection**: Rejected — the author's constraint implies a shared, attributed
    record.

#### Alternative 9: Store dispositions in `metadata_cache`

*   **Pros**: the table exists; no new model; no registration work.
*   **Cons**: `MetadataCacheRecord` (`backend/db.py:352-357`) is a global key-value row with no
    `org_id` column — org isolation there is by convention inside the key string, and the key
    is capped at `String(128)`. A disposition is a user-generated record with an actor and a
    timestamp, and a key that omits or truncates the org prefix is a cross-tenant leak.
*   **Reason for Rejection**: Rejected — wrong shape for attributed, tenant-scoped data.

### How the upgrade executes

#### Alternative 10: Full one-click orchestration

*   **Pros**: matches the user's mental model exactly; one action does the whole upgrade.
*   **Cons**: needs job persistence, a status surface, and a partial-failure model. None exist.
    Verified rather than assumed: `_BACKGROUND_TASKS` is declared at `backend/main.py:81` and
    `backend/tesserak_router.py:65`, populated at `:86` and `:70`, and its only other use is a
    `discard` done-callback — **no code anywhere in the repository awaits or cancels it**, so a
    task in flight when the process exits is simply lost. The only long-running precedent blocks
    the HTTP request on boto3 waiters: `Delay: 30, MaxAttempts: 40` is 20 minutes for
    `cluster_active` (`backend/main.py:1574-1579`) and `Delay: 20, MaxAttempts: 30` is 10
    minutes for `nodegroup_active` (`:1598-1603`), per phase, per node group.
*   **Reason for Rejection**: Rejected by author — not buildable on the current substrate. The
    substrate would have to grow graceful shutdown, a durable job table and a status surface,
    which is Alternative 13's cost with a different frontend.

#### Alternative 11: Separate explicit actions with no guided sequence

*   **Pros**: maximum control; each step is independently retryable; smallest surface.
*   **Cons**: leaves clusters half-upgraded in the gap between clicks, and nothing reminds the
    user the second and third steps exist. A control plane on 1.33 with node groups on 1.30 is
    legal only briefly.
*   **Reason for Rejection**: Rejected by author in favour of a guided sequence — the app
    offers the remaining steps with resolved targets pre-filled, in AWS's order.

#### Alternative 12: Block the request and wait, as cluster create does

*   **Pros**: no new state, no polling, simplest possible implementation, and it would reuse
    the exact waiter pattern already in `_create_cluster_background`.
*   **Cons**: a control-plane upgrade is 20 minutes on the existing waiter budget, and each
    node group adds its own 10-minute `nodegroup_active` wait on top. A five-node-group cluster
    is therefore north of an hour inside a single HTTP request, past every proxy and browser
    timeout in the deployment path, with no way to see progress while it blocks.
*   **Reason for Rejection**: Rejected. The arithmetic above is the reason, not a general
    preference against blocking — cluster *create* blocks because it is one cluster wait, and
    this is N of them.

#### Alternative 13: Build a new job table and poller for progress

*   **Pros**: full control over progress state; survives an AWS permissions gap on
    `ListUpdates`.
*   **Cons**: EKS already produces the progress records and the repo already reads and renders
    them (`backend/main.py:2476-2483`, `frontend/src/pages/ClusterDetails.tsx:1767-1780`). A
    second store would disagree with the AWS console, which is the first place an operator
    looks during an incident.
*   **Reason for Rejection**: Rejected — persist intent, not execution state.

### Scopes and permissions

#### Alternative 14: Reuse `clusters:nodegroups` for the upgrade

*   **Pros**: operator already holds it, so operators could upgrade with no change at all.
*   **Cons**: hands operators the ability to version-bump every node group in the fleet as an
    invisible side effect of an existing scope. The blast radius becomes accidental.
*   **Reason for Rejection**: Rejected by author.

#### Alternative 15: Reuse `clusters:write`

*   **Pros**: no new scope to register anywhere.
*   **Cons**: excludes operators entirely, and conflates "may change cluster configuration"
    with "may change the Kubernetes version", which are different risks.
*   **Reason for Rejection**: Rejected by author in favour of a distinct `clusters:upgrade`.

#### Alternative 16: A single `alerts:triage` scope for admin and owner only

*   **Pros**: matches the original constraint literally; one scope to register and test.
*   **Cons**: operator holds `clusters:sync`, `clusters:nodegroups` and `clusters:addons` but not
    `clusters:write`, so an operator could delete a node group across the fleet but could not
    record that no action was needed on an alert about it. The repository has already documented
    this shape as a bug that was fixed (`backend/test_fixes.py:1636-1641`).
*   **Reason for Rejection**: Rejected by author in favour of splitting acknowledgement
    (`alerts:ack`, which operator holds) from disposition (`alerts:disposition`, admin and
    owner only).

#### Alternative 17: A bare `base_role in ("owner", "admin")` check

*   **Pros**: two lines; no scope registration; unambiguous.
*   **Cons**: bypasses deny rules and custom roles, which is the entire purpose of
    `resolve_effective_permissions`. The existing precedent at `backend/rbac_policy.py:1425-1429`
    pairs the base-role check with a scope check; copying the bare form would break custom roles
    and group policies.
*   **Reason for Rejection**: Rejected.

### Add-on and AMI resolution

#### Alternative 18: Reuse `_fetch_all_addon_versions_sync` as the plan source

*   **Pros**: already wired up, already returns per-version compatibility, zero new code.
*   **Cons**: it has a fixed catalog of eight names rather than "what is installed"
    (`backend/main.py:653-662`), its compatibility match accepts any same-major version
    (`:682`), and both fallback paths return a hardcoded default flagged `compatibleWithCurrentK8s:
    True` with only a server-side log (`:691-697`, `:703-710`).
*   **Reason for Rejection**: Rejected — tolerable for an interactive installer that re-validates,
    wrong for a plan that drives execution.

#### Alternative 19: Reuse `get_compatible_aws_addon_version` for planning

*   **Pros**: one function, already handles the version-matching question.
*   **Cons**: it collapses AccessDenied, throttling and a genuinely absent version into `None`
    (`backend/main.py:464-465`), and its existing callers depend on that contract
    (`:748-750`). A planner needs the candidate list and the reason for failure, not a null.
*   **Reason for Rejection**: Rejected — leave the lenient contract for the installer.

#### Alternative 20: Auto-substitute an SSM AMI for a `CUSTOM` node group

*   **Pros**: the plan resolves for every node group instead of reporting a blocker; fewer
    manual steps.
*   **Cons**: it replaces a deliberate operator choice and re-images the node root volume.
    `backend/main.py:2905-2918` shows `CUSTOM` is set exactly when an explicit AMI id was
    supplied. Separately, `UpdateNodegroupVersion` rejects `kubernetesVersion` outright for
    custom AMIs, so the substitution would not even be accepted by the API.
*   **Reason for Rejection**: Rejected — a hard blocker with a manual-action message.

#### Alternative 21: Build the Helm `kubeVersion` check now

*   **Pros**: turns the add-on section from all-unverified into real signal wherever the chart
    declares a constraint; the `helm_repo_url` is already in `_COMMUNITY_ADDON_REPOS`.
*   **Cons**: `kubeVersion` is frequently absent or vacuously loose, so the check would mostly
    return "unverified" anyway. The fiddly part is semver range matching with pre-release
    suffixes. And a passing `kubeVersion` does not cover cross-major behavioural breaks, which
    are what actually cause damage.
*   **Reason for Rejection**: Deferred by author — with the rule that the planner must not read
    the hardcoded `compatibleWithCurrentK8s` field. Revisit on the first real breakage.

### Rollback

#### Alternative 22: Show rollback read-only

*   **Pros**: captures most of the value cheaply, because the expensive part is knowing whether
    the 7-day window is open, not performing the reversal. Avoids modelling a second operation
    that runs in the opposite order. It also sidesteps the problem section F resolves: if
    Tesserak only ever *reports* rollback eligibility, it never has to explain why eligibility
    is absent for most clusters.
*   **Cons**: leaves the user reading a status and then switching to the CLI to act on it, which
    is what this feature exists to avoid.
*   **Reason for Rejection**: Rejected by author — rollback ships as an action. This alternative
    was re-opened during review on the strength of the section F resolution, and re-rejected:
    gating rollback on a Tesserak upgrade record makes the "why is this unavailable" case far
    more common than the design assumed, and a read-only display of an unavailable thing is
    pure cost. If the record-gating turns out to make rollback too narrow to be worth the
    surface, read-only is the fallback, and the eligibility table in section F is the part that
    would survive either way.

#### Alternative 23: Give rollback its own scope

*   **Pros**: an organisation could allow upgrades while forbidding rollbacks, or the reverse.
    Different risk levels stay separable.
*   **Cons**: two scopes to register, grant and test for one feature, and the common case is an
    organisation that wants both or neither.
*   **Reason for Rejection**: Rejected by author — rollback reuses `clusters:upgrade`.

### Deferred rather than rejected

These are not wrong; they are out of scope for this delivery and should not be read as
settled.

*   **A dedicated `/alerts` route.** The right end state, but it implies a second place alerts
    live and therefore shared components, filters and disposition storage across two pages.
    Earn it when the alert count outgrows the 390-pixel scroller.
*   **A notification integration.** A 30-day warning that only appears when someone opens a
    dashboard has an effective lead time of zero. Building it is a separate product with its own
    delivery, retry and deduplication design, and the only outbound path today is OTP-only SMTP
    (`backend/auth.py:361-421`).
*   **Tiered warning thresholds.** Probably right eventually, since a two-hop upgrade plus
    add-on updates plus node rotation does not fit in 30 days. Configurability is speculative
    until an organisation asks.
*   **Migrating `_EKS_META_CACHE` to `cache_backend`.** The singleflight API is async-only while
    the loaders are synchronous and run inside `asyncio.to_thread` threads with no running loop.
    The narrow real defect — unbounded key cardinality on `addons:{region}:{eks_version}` — is
    worth fixing on its own.
*   **Tesserak updating customer CloudFormation stacks.** Requires IAM write permissions in the
    customer's account, which the role template avoids by design. See section G.
*   **The connector-age heuristic for permission drift.** Would prompt "this connector predates
    the upgrade feature", but it is a heuristic Tesserak cannot verify, so an administrator who
    already re-deployed gets a false warning.

--------------------------------------------------------------------------------

## Non-Functional Requirements

### Security & multi-tenancy

**Two new tables hold persisted data, not one.** `alert_dispositions` holds
a user email and an operator note; `cluster_upgrade_records` holds the actor's email, the
account id, the cluster name, and every pre-upgrade version and AMI id in the org. The second
is the more sensitive of the two, because an AMI id and a launch-template id are a map of a
customer's node fleet, and it is the more sensitive of the two.

Both are cross-tenant leak candidates and both take the same treatment. Every read and write
carries `org_id` as a non-negotiable predicate on **both** sides. The pattern to copy is
`POST /api/approvals/{approval_id}/decision` (`backend/tesserak_router.py:1164-1246`). Do not
copy `list_cluster_access_audit` (`backend/cluster_access.py:1786-1793`), whose org filter is
conditional and widens across tenants on a blank org.

Both tables are added to `org_portability.py`'s explicit table enumeration
(`export_org_bundle` at `:85`, `import_org_bundle` at `:424`) — that list is independent of
`_TENANT_TABLES`, so a table missing from it exports silently and an imported org loses its
triage history and its upgrade record. Losing the upgrade record is worse than losing a
disposition: it permanently removes rollback eligibility for that cluster.

Neither model goes in `_TENANT_TABLES`; the reason and the precedent are in section C's opening.
Both must instead be added explicitly to the org-delete sweep at
`backend/org_context.py:1430-1438` and to the portability enumeration above.

The upgrade route must resolve its connector with `_resolve_account_connection`
(`backend/main.py:599`) and never `get_catalog_connection`, which returns the platform's own
read-only key when `TESSERAK_CATALOG_AWS_ACCESS_KEY_ID` is set and would ignore both org and
account. `account_id` is a required parameter, and the resolved account is confirmed against
`describe_cluster` before any write.

### Performance & cost

`GET /clusters` is polled with `refresh=true` every 60 seconds
(`frontend/src/components/ClusterListManager.tsx:88-92`), which bypasses both the 60-second
in-process cache and the 300-second `metadata_cache`. Support-state classification is pure
arithmetic over an already-cached catalog and adds no AWS call — but it must stay that way, and
any future change that introduces a call here runs on that cadence.

The upgrade-plan endpoint is gated on `clusters:read`, so a viewer can trigger its describe
fan-out. It is therefore cached, and the cache is specified rather than implied:

*   **Key:** `(org_id, account_id, region, cluster_name)` — the same tuple the cluster detail
    route already scopes on, so two orgs and two accounts cannot see each other's plan.
*   **TTL:** 300 seconds. **This does not match an existing precedent.** `_get_cluster_details_sync`
    uses no cache at all — not `metadata_cache`, not `_EKS_META_CACHE` — and its route calls it
    uncached. 300 seconds is chosen to match the cluster-list cache TTL. **This endpoint is the
    first cache on the detail path.**
*   **Store and concurrency — one decision, not two.** The repository already ships
    `CacheBackend.singleflight(key, ttl_seconds, loader)` (`backend/cache_backend.py:44`), which
    does coalescing, and it is used in three production places
    (`backend/cluster_explorer.py:447`, `:1062`, `:1717`). Specify which, explicitly:

    *   **If `REDIS_URL` is set**, `get_cache()` returns `RedisCacheBackend`
        (`backend/cache_backend.py:290-299`), which implements `singleflight` and is shared
        across workers and survives restart. Use
        `await get_cache().singleflight(plan_key, 300.0, loader)` and drop the hand-rolled rule.
    *   **If it is not set**, `get_cache()` returns `InMemoryCacheBackend` — per-process, so two
        uvicorn workers each pay the fan-out and a restart loses the cache. That is acceptable
        for a preview endpoint but should be a stated consequence, not a surprise.
    *   **Do not use the `metadata_cache` table for this.** It is the right store for payloads
        that must outlive the process, and this is not one of them: a cold plan costs a fan-out,
        not data loss.

*   **Invalidation:** explicit, on a successful upgrade or rollback of that cluster, because a
    stale plan after an upgrade would offer a target the cluster has already reached.

`_fetch_nodegroups` currently makes up to twelve AWS calls per node group serially, 241 worst
case; the plan uses the bounded pool at `backend/main.py:1913`.

The overview payload is cached in `localStorage` under a single key with a 260,000-byte cap
(`frontend/src/utils/swrCache.ts:15`). Adding per-cluster support state plus per-cluster alerts
may push a large fleet past it, at which point caching silently stops and every reload refetches.
Measure the serialized payload on a real fleet before shipping, and if it is within 20% of the
cap, drop `endpoint` and `createdAt` from the cached copy rather than raising the cap.

### Rollout & rollback

There is no feature-flag mechanism in this repository, so the phases are the rollout.

**Phase 1 changes no user-visible behaviour.** An earlier draft of this table claimed the
opposite on all four rows. Those claims were built on the false premise that the version
catalog comes back empty; it does not, and the dates have been reaching the create wizard
the whole time.

| Call site | What changes for the user |
| --- | --- |
| `backend/main.py:699` — `GET /api/aws/eks-versions` | Nothing. The payload already carries `endOfStandardSupport` and `endOfExtendedSupport`, and the date-less `vpc-cni` fallback does not fire because the catalog is populated. The only change is reading `versionStatus` before the deprecated `status`, which is a no-op today. |
| `backend/main.py:1530` — the cluster-create version default | Nothing. `supported.get("latest")` returns `1.37` both before and after. Verified by running the old and new `parse_version` over the real version list and comparing: plain `1.37`-style versions parse identically under both implementations, so the order does not move. |
| `backend/main.py:4653` and `:4665` — inside `_get_eks_ami_sync` | Nothing today. These short-circuit only on an empty version list, which is not empty. |
| `frontend/src/components/CreateCluster/ClusterEnvironment.tsx:490-505` | Nothing. It already reads `item.endOfStandardSupport` and `item.endOfExtendedSupport`, renders "Standard until …" / "Extended until …", and tests `item.status === 'EXTENDED_SUPPORT'`. That code is live now. |

**What Phase 1 actually adds** is the classifier module and its 40 tests, plus the removal
of two latent hazards that are invisible today and would not announce themselves:

1.  The catalog read now prefers the non-deprecated field. `status` is deprecated and AWS
    can drop it; reading it first turns that into a silent outage rather than a no-op.
2.  `parse_version` no longer collapses every `-eksbuild.` version to `[0,0,0,0]`. All 132
    `vpc-cni` add-on versions are in that shape. Today the collapse is masked because
    `DescribeAddonVersions` returns them newest-first and a stable sort preserves the input
    order — verified, the ordering is identical before and after the fix. The defect is that
    nothing compares the versions, so correctness is borrowed from AWS's ordering.

Neither is user-visible now. Both are worth removing, and neither needs a release note.
The test is still required, because the hazard it guards against is precisely a change
that ships silently.

Two things are not reversible by a deploy. Roles already deployed from the old CloudFormation
template will not pick up the new IAM actions until the customer re-deploys, which is what
section G addresses. And a cluster's Kubernetes version cannot be returned by reverting code —
the mitigation is that Tesserak records the pre-upgrade version, which is also what makes the
7-day EKS rollback window computable at all.

--------------------------------------------------------------------------------

## Detailed Implementation Plan

One unified list. Every file the design touches appears here, with what changes and why. No
implementation code — schemas and signatures only.

Work is ordered so each phase is shippable and each unblocks the next. Phases 1 and 2 are a
prerequisite for everything else: until the support dates actually arrive, there is no alert to
build.

### Phase 1 — Make the support data trustworthy

#### 1. `backend/eks_support.py` (Create)

*   **Type / Scope**: Python module, pure logic, no AWS calls. **Shipped.**
*   **Proposed Changes**: The version classifier. Takes a cluster version string and the fleet
    version-health catalog, returns `{version, state, severity, wireSeverity,
    endOfStandardSupport, endOfExtendedSupport, daysToStandardEnd, daysToExtendedEnd,
    versionStatus, dismissable, dismissalExpiresAt}` where `state` is one of `standard |
    standard_ending | extended | ending | expired | unknown` — six, matching the table in
    section C.1 exactly. Pure and side-effect-free so it can be tested without AWS. Holds the
    single 30-day threshold as one named constant (`SUPPORT_WARNING_DAYS`). Converts both the
    AWS dates and the caller's clock to naive UTC at the module boundary, so nothing
    downstream has to know about the aware/naive split — and accepts ISO-8601 strings and
    epoch seconds as well as datetimes, which matters because the catalog caches
    `.isoformat()` output and strings are therefore what actually reach the classifier.
*   **Rationale**: `backend/main.py` is already 4600+ lines. Putting the classifier in its own
    module makes it independently testable and keeps the AWS-fetching code separate from the
    date arithmetic that is currently the source of the naive/aware bug.

**A Phase 1 test is required, and the earlier plan had none.** Because Phase 1 changes behaviour
at four call sites (see *Rollout & rollback*), it needs the test that proves the dates now
arrive: a fake `describe_cluster_versions` paginator returning realistic `versionStatus` and
`endOfStandardSupportDate` values, asserted to produce a non-empty catalog with non-null dates,
plus a case where the paginator raises on page 2 asserting the result is marked `degraded` and
is not written to `_EKS_META_CACHE`. Without it, a future AWS field rename disables the feature
exactly as quietly as the current bug does.

#### 2. `backend/main.py` (Modify) — six separate changes

*   **Type / Scope**: Python service.
*   **Proposed Changes**:
    1.  `_get_eks_supported_versions_sync` (`:585-657`) — **part 1 shipped, the rest open.**

        *Shipped:* read `versionStatus` before `status` (`:611`). This is hygiene, not a bug
        fix. Both fields return UPPER_SNAKE and agree on every row — verified against the
        live API — so the reorder changes nothing today. Its value is that `status` is
        deprecated, and reading it first turns a future AWS rename into a silent outage
        rather than a no-op.

        *Still open:* split the single `try` around the paginator so a mid-pagination failure
        is not cached as a complete list; record `unknown` rather than defaulting a blank
        status to `STANDARD_SUPPORT` (`:621`); never fall back to the `vpc-cni`-derived list
        on the fleet-health path, which carries no dates; set `degraded: true` when the AWS
        call raised and do not write a degraded payload to `_EKS_META_CACHE`; and split the
        result into two consumers — create targets (keep the status filter, used by the
        create wizard) and fleet version health (keep every status). The classifier already
        reads a `degraded` flag off the catalog payload and returns `unknown` for every
        cluster when it is set, so the consumer side is ready for it.

        **This change alters a wire contract, so the consumers are listed, not assumed.**
        The endpoint at `:699` gains two fields and stops returning the date-less fallback
        list. Four call sites read the result and all four change behaviour: `:699`
        (`GET /api/aws/eks-versions`), `:1530` (cluster-create version default — the
        selected version can shift), and `:4653` and `:4665` (inside `_get_eks_ami_sync`,
        which stop short-circuiting on an empty list). On the frontend,
        `frontend/src/components/CreateCluster/ClusterEnvironment.tsx:490-505` already reads
        `endOfStandardSupport` / `endOfExtendedSupport` and renders "Standard until …" /
        "Extended until …", and tests `item.status === 'EXTENDED_SUPPORT'` at `:497`. An
        earlier draft said that code "has never rendered"; it is live today, because the
        dates do arrive. Item 6's shared formatting module must be reconciled with that
        existing inline wording rather than replacing it blind, because the create wizard's
        wording is the one users have seen.
    2.  `parse_version` (`:478-533`) — **shipped.** Was: split on `'.'` without removing the
        hyphen that precedes `eksbuild.`, so `int('9-')` raised and *every* `-eksbuild.`
        version collapsed to `[0,0,0,0]`. Now: take the leading numeric components, keep the
        build number as a fourth component (several EKS add-on releases share one
        `MAJOR.MINOR.PATCH` and differ only in build, so dropping it would tie them again),
        and discard a non-numeric suffix such as `-eks-534ada4`.

        The visible effect is narrower than "the sort was wrong". `DescribeAddonVersions`
        returns add-on versions newest-first already — all 132 `vpc-cni` entries carry
        `-eksbuild.`, and they arrive ordered — so a collapsed comparison left the list in
        the API's own order and the first entry got marked `isLatest`. That looked correct.
        It was correct by accident, and the moment AWS stopped pre-sorting the add-on picker
        would offer a stale "latest" with no error anywhere.
    3.  `_fetch_nodegroups` (`:2440-2460`) — replace the serial loop with the bounded pool
        already used at `:1913`, and add an outer `try` so one failing `describe_nodegroup`
        degrades that node group instead of failing the whole request with a 500.
    4.  `_fetch_updates` (`:2476-2483`) — add the `try/except` the per-node-group block at
        `:2449-2457` already has. Distinguish "no updates" from "could not read updates",
        because today the presence of `updateHistory` in a 200 response is the only evidence
        that `ListUpdates` was permitted.
    5.  `addons:{region}:{eks_version}` cache key (`:648`, written unconditionally at `:721`) —
        validate the path parameter and bound the dict. Any caller with `clusters:read` can
        currently mint unbounded keys and force paginated AWS calls each.
    6.  New AMI resolution helper — inverts `_SSM_AMI_TO_EKS_ENUM`, branches on `CUSTOM` to
        return the launch template id instead of resolving an image, fails loudly on an
        unrecognised `amiType` instead of defaulting to AL2023, and returns a per-node-group
        result rather than raising `HTTPException`.
*   **Rationale**: Items 1 and 4 are correctness fixes to code this feature depends on. Items 2,
        3 and 5 are defects found while verifying the integration points; each is small and has
        a clear test, and leaving them means building on a broken foundation.

#### 3. `backend/templates/tesserak-aws-role.yml` (Modify)

*   **Type / Scope**: CloudFormation template.
*   **Proposed Changes**: Add `eks:ListUpdates` and `eks:DescribeUpdate` to the
    `EksK8sAndCatalogReads` statement (`:274-281`). Add a content version marker so an
    administrator can tell which revision a deployed stack came from.

    **No new write actions are needed.** Verified in the template: `eks:UpdateClusterConfig` is
    already present at `:303`, `eks:UpdateClusterVersion` at `:304`, `eks:UpdateNodegroupVersion`
    at `:308`, and `eks:UpdateAddon` at `:313`. The four write actions this feature needs — the
    three upgrades plus the upgrade-policy change rollback performs — are all already declared.
    What is missing is the two *read* actions the rollback window depends on.
*   **Rationale**: The two read actions are named nowhere in the template and are relied on for
    the rollback window. The role cannot simulate its own policy, so depending on the
    `ViewOnlyAccess` and `SecurityAudit` managed policies means depending on something that
    cannot be inspected — and `eks:DescribeClusterVersions` was already supplemented for exactly
    this reason.

### Phase 2 — Ship the alert

#### 4. `backend/main.py` (Modify) — `ClusterResponse` and the list path

*   **Type / Scope**: Python service, Pydantic model.
*   **Proposed Changes**:

    1.  Extend `ClusterResponse` (`:1201-1212`) with a nested support-state object carrying a
        default, so cached rows deserialize into the default rather than erroring. The object is
        `{state, endOfStandardSupport, endOfExtendedSupport, daysToStandardEnd, severity,
        degraded}`.
    2.  **`degraded` is the transport for the `catalog_unavailable` alert, and this is the only
        place it can live.** Three reviewers independently noted that the alert was promised in
        four places while nothing carried the flag to the browser. `GET /clusters` returns a bare
        JSON array of `ClusterResponse`, so there is no envelope to hang a fleet-level field on,
        and adding one is a breaking change to a widely-consumed endpoint. So `degraded` is a
        **per-cluster boolean** on the support-state object, set from the fleet-health fetch's
        own failure state, and identical across every cluster in a degraded region.
    3.  Populate it in both construction sites — the success branch (`:1863-1875`) and the
        deleted branch (`:1899-1910`), which has no live AWS data and emits `unknown`.
    4.  The list path calls the new `_get_eks_version_health_sync` (section A) **once per
        request**, before the per-cluster loop, and passes its result into each classification.
        Not once per cluster.

    Classification runs on the `describe_cluster` result already fetched at `:1827`. The catalog
    fetch is one paginated `describe_cluster_versions` per region per 300 seconds, shared by
    every cluster — see section A for the cost and the cold-cache case.

*   **Rationale**: Decision 1. The model is closed Pydantic v2 with no `model_config`, so it
    must be edited rather than extended, and `GET /clusters` already inherits `clusters:read`
    and stays off the 2-second overview poll path. `degraded` rides the per-cluster object
    because that is the only non-breaking transport available; item 7 raises the fleet alert
    once when *any* cluster reports it, not once per cluster.

#### 5. `frontend/src/types/cluster.ts` (Modify)

*   **Type / Scope**: TypeScript interface.
*   **Proposed Changes**: Add the support-state fields to `Cluster` (`:1-13`) as optional
    members, **including `degraded?: boolean`** — that field is the transport for the
    `catalog_unavailable` alert (item 4), so omitting it here breaks the alert's path to the
    memo. Leave the unused `ClusterState` interface (`:15-19`) alone or delete it — it has
    zero references and matches no backend shape.
*   **Rationale**: Single type all five consumers read through. Optional members are
    non-breaking for them.

#### 6. `frontend/src/utils/eksSupport.ts` (Create)

*   **Type / Scope**: TypeScript module, pure functions.
*   **Proposed Changes**: Shared support-state labelling and date formatting, including the
    "Standard until <date>" wording reused from the create wizard.
*   **Rationale**: That wording already exists inline at
    `frontend/src/components/CreateCluster/ClusterEnvironment.tsx:489-509`. Reusing one module
    means the alert and the create wizard say the same thing.

#### 7. `frontend/src/pages/Dashboard.tsx` (Modify)

*   **Type / Scope**: React page.
*   **Proposed Changes**: Restructure the `allAlerts` memo (`:321-369`) from a strict
    `if / else if / else if` chain into independent pushes, so a cluster can raise more than one
    alert. Add the version-support branch deep-linking to that cluster's upgrade plan. Treat
    `aws_state_missing`, `invalid_local_state` and `error` — values `stateStatus` can emit that
    are absent from the frontend union — as `unknown` while still evaluating the version.

    **Add the `catalog_unavailable` alert, which the Goals promise and no earlier item built.**
    Trigger: **any cluster in the response whose `support.degraded` is true** — the per-cluster
    field item 4 adds, which is set identically across a degraded region. The memo raises
    **one** alert for the whole response, not one per cluster (`rule_code:
    catalog_unavailable`, key shape `rule_code | org_id`), saying that version-support state
    could not be determined. Severity is `warning`, not `critical`: the customer's clusters are
    not known to be broken, and a critical here would be dismissed on sight and take the real
    ones with it.

    The trigger is named explicitly because three reviewers independently found this alert
    promised in four places while nothing carried the `degraded` flag to the browser. There is
    no "fleet version-health payload" — `GET /clusters` returns a bare array. `degraded` rides
    the per-cluster support-state object, and the memo dedupes it to a single alert.

    This is the implementation of the Goals bullet that says "no support data available is never
    rendered as no risk" — without it, that bullet is a claim about a code path that does not
    exist.
*   **Rationale**: This is the change that makes the alert actually fire. As written, a cluster
    in `differences_found` can never reach a fourth branch, so the new alert would be shadowed
    by drift, deletion and unsynced state — present in testing, silent in production.

#### 8. `backend/test_eks_support.py` (Create) — **shipped, 40 tests passing**

*   **Type / Scope**: Unit test.
*   **Proposed Changes**: Classifier cases across all six states from section C.1, including
    a cluster whose catalog entry exists and whose `endOfExtendedSupport` is in the past,
    which must produce `expired`. **A version absent from the catalog produces `unknown` and
    no severity — not `expired`** — and the test asserts that explicitly, because an earlier
    plan asserted the opposite and would have locked in a false-critical bug. Aware and naive
    datetime inputs both handled, with the assertion that an aware AWS date and a naive repo
    clock produce the same `daysToStandardEnd` rather than raising `TypeError`. A degraded
    catalog produces `unknown` for every cluster. A grid sweep asserts that no pair of
    standard/extended offsets resolves to two states, pinning the corrected C.1 partition.
    `parse_version` asserting
    `parse_version('v1.28.9-eksbuild.2') > parse_version('v1.28.8-eksbuild.1')`.
*   **One case from the original plan is deliberately absent**: a paginator that raises on
    page 2, asserted to mark the result `degraded`. That behaviour does not exist yet — it is
    the open half of item 2.1 — so no test was written for code that is not there. The
    classifier half *is* covered: it already returns `unknown` for every cluster when a
    catalog carries `degraded: true`.
*   **Rationale**: The failure this guards against is a silent one. Without a test asserting
    non-null dates from a fake paginator, a future AWS rename disables the feature the same
    quiet way.
*   **Note for whoever runs this**: the module stubs `boto3.client` around its `import main`,
    because `state_management.StateData` builds a client at import time and needs a
    resolvable credential provider. Under `unittest discover` that also lets `test_fixes`,
    `test_multitenant_orgs` and `test_rbac_policies` import — they import `main` too and run
    alphabetically after this file. One pre-existing test,
    `test_fixes.RegressionFixesTest.test_cluster_sync_includes_nodegroups_and_helm_addon_installs_cleanly`,
    constructs `StateData()` directly inside the test body and so still needs real AWS
    credentials; it was invisible before only because its module could not import.

### Phase 3 — Alert dispositions

#### 9. `backend/db.py` (Modify)

*   **Type / Scope**: SQLAlchemy model, table registration, index, retention sweep.
*   **Proposed Changes**: Add `AlertDispositionRecord` after `ClusterAccessAuditRecord` (`:377`),
    `__tablename__ = "alert_dispositions"`, mirroring `ClusterAccessAuditRecord`'s shape —
    `DateTime` with `_utcnow_naive`, not `ApprovalRecord`'s `String(64)` ISO strings.
    **The full column list, types, nullability and indexes are in section C.6; do not restate a
    shorter version here.** In summary: twenty-one columns, a **`String(64)`** app-generated
    primary key, `org_id` as **`String(64)`** with a foreign key to `organizations.id` and
    `ix_alert_dispositions_org_id`, a **partial unique index** `uq_alert_dispositions_active`
    on `(org_id, alert_key) WHERE status IN ('active', 'acknowledged', 'no_fix_required')`, and a
    `status` column constrained in application code to
    `active | acknowledged | no_fix_required | resolved`. **Copy the types from C.6 exactly** —
    `organizations.id` is `String(64)`, so an `Integer` `org_id` will not create.

    The table is **append-only with a status column**, not update-in-place: a new disposition
    inserts a row and the previous live one transitions to **`superseded`**, so the history of
    who decided what survives. The partial unique index is what makes that safe — it permits
    many terminal rows per alert but at most one live row, so a race between two admins cannot
    produce two competing dispositions.

    **A superseded row is `superseded`, not `resolved`.** `resolved` means "the underlying
    condition cleared", and no human produces it — a human displacing another human's decision
    is neither. `superseded` keeps the two meanings apart and lets the prune treat them alike. The status
    enumeration is therefore `active` / `acknowledged` / `no_fix_required` / `resolved` /
    `superseded`, and the partial unique index predicate covers only the first three.

    Add the prune for terminal rows — `resolved` and `superseded` — older than 90 days, **on
    read** — as part of the same transaction as the disposition lookup, for that org. Do not
    build a scheduler: Non-Goals forbids a job framework, and there is no existing cache-expiry
    sweep to attach to anyway (see C.6).
*   **Rationale**: Decision 5. **Do not register either table in `_TENANT_TABLES`.** That list
    drives `SELECT DISTINCT user_email FROM "<tbl>"` at `:676-682` and `:725` with no column
    guard and no `except`, and the call runs at import time via `backend/main.py:71`, so a table
    registered without a column of that exact name crashes application startup. `alert_dispositions`
    has `decided_by` and `cluster_upgrade_records` has `requested_by`; neither is named
    `user_email`, and neither is legacy-discovery material. `cluster_access_audit_logs` is not in
    the list either, which is the precedent to follow. **An actor column is not a `user_email`
    column.** Actor columns satisfy the *audit* requirement; they do not satisfy the *naming*
    requirement the discovery pass has, and registering one anyway takes the application down on
    boot.

#### 10. `backend/org_context.py` (Modify)

*   **Type / Scope**: Python service.
*   **Proposed Changes**: Add **both** models to the tuple in `delete_org` (`:1430-1438`).
*   **Rationale**: There is no generic tenant-table sweep. `cluster_access_audit_logs` is absent
    from both the sweep and the export list, so "wherever the others are registered" is not a
    reliable rule — this has to be explicit or the table leaks across org deletion. Deleting an
    org without these two leaves orphaned rows that a later org with a reused id would inherit.

#### 11. `backend/org_portability.py` (Modify)

*   **Type / Scope**: Python service.
*   **Proposed Changes**: Add **both** new models — `AlertDispositionRecord` and
    `ClusterUpgradeRecord` — to the explicit table enumerations inside `export_org_bundle`
    (`backend/org_portability.py:85`) and `import_org_bundle` (`:424`).
*   **Rationale**: That enumeration is independent of `_TENANT_TABLES`, so a new org-scoped
    table is silently omitted from org export and import unless added by hand in two places.
    Omitting `ClusterUpgradeRecord` is the more damaging of the two: an imported org would lose
    its upgrade history and therefore its rollback eligibility, permanently, with no error at
    export time. Both are owner-gated and both may be Fernet-encrypted; no additional crypto
    work is needed for these tables.

#### 12. `backend/tesserak_router.py` (Modify)

*   **Type / Scope**: FastAPI router.
*   **Proposed Changes**: Import both new models in the `from db import (...)` block (`:25-33`).
    Add a row-to-JSON serializer beside `_approval_to_dict` (`:213-232`), camelCase keys,
    optional fields omitted rather than nulled. Add **two** endpoints, following the shape of
    `POST /api/approvals/{approval_id}/decision` (`:1164-1246`) — `_require_scope` then
    `resolve_tenant_context` then `asyncio.to_thread`, with `org_id` on both sides:

    *   **`GET /api/alerts/states`**, scope `clusters:read`. Takes observations as a query
        parameter (an array of `{alertKey, fingerprint, severity}`) and returns each stored
        disposition with an **`effectiveStatus`** — `storedStatus` corrected on read for expiry
        (`expires_at` passed) or fingerprint mismatch. **It performs no writes.** It computes
        nothing about severity and filters nothing; that is the client's job at the merge point.

        This endpoint must not clear expired and re-opened rows on read, and must not infer `resolved`
        from an alert's absence in the array. A `clusters:read`-scoped endpoint that writes lets a
        viewer clear every disposition in the org by posting an empty array, and absence-in-array
        is a *routine* outcome of a degraded catalog read. See C.4 and C.5.
    *   **`POST /api/alerts/{alert_key}/decision`**, scope `alerts:ack` for
        `status: "acknowledged"` and `alerts:disposition` for `status: "no_fix_required"`.
        Server-computed `expires_at` on write, from the per-state column in C.1. **`expired`
        state alerts reject `no_fix_required` with 422** — C.1 makes them undismissable, and the
        rejection has to be at the API, not only in the UI. **There is no endpoint that sets
        `resolved`.**

    The scope check is per-status, not per-endpoint: one route serves both actions, and
    `alerts:ack` alone must not be able to write `no_fix_required`. Enforce it by reading
    `status` from the body and selecting the required scope before touching the database.

    **This is the only place dispositions are written, other than the row insert.** Expiry and
    re-open are computed on read and left in the table; the 90-day prune in C.6 clears the
    leftovers.
*   **Rationale**: That approvals endpoint is the only existing pattern that scopes both sides.
    Do not copy `list_cluster_access_audit` (`backend/cluster_access.py:1786-1793`), whose org
    filter is conditional and widens across tenants on a blank org. The server-computes-on-read
    design is deliberate: if the client computed expiry, a client with a wrong clock would hide
    an alert that should be visible, and the re-open rule — the whole point of the feature —
    would be unenforceable. Computing without persisting keeps that guarantee without letting a
    read-scoped caller mutate an attributed record.

#### 13. `backend/rbac_policy.py` (Modify)

*   **Type / Scope**: Python RBAC policy.
*   **Proposed Changes**: Add `alerts:ack`, `alerts:disposition` and `clusters:upgrade` to
    `_ADMIN_PLATFORM_SCOPES` (`:36-63`). Add `alerts:ack` only to `_OPERATOR_PLATFORM_SCOPES`
    (`:65-82`).
*   **Rationale**: Decision 4 and decision 9. One insertion into the admin list covers both the
    preset's top-level scopes and its embedded rule, because `BASE_ROLE_PRESETS` expands
    `list(_ADMIN_PLATFORM_SCOPES)` at `:99` and `:107`. Owner needs no edit. Viewer needs no
    edit and must not get one — the `*:read` wildcard already denies everything else.

#### 14. `frontend/src/pages/Settings.tsx` (Modify)

*   **Type / Scope**: React page.
*   **Proposed Changes**: Complete `PLATFORM_SCOPE_PRESETS` (`:94-110`) — add the twelve admin
    scopes and `*:read` currently missing — and remove or raise the `.slice(0, 8)` at `:2398`
    so the hint text stops truncating. **Nothing else.**
*   **Rationale**: A discoverability fix and nothing more. Line 2398 is `helperText` on a
    free-text field; the saved value comes from `rule.platformScopesText`. Granting
    `clusters:upgrade` works today with no code change — see the scope-registration section.

    **Do not normalise scope strings in `parseCsvList`.** It would be harmful. The backend
    normalises on write (`rbac_policy.py:1131-1153` via `normalize_policy_rule`, lowercasing at `:318`) and
    re-normalises on read (`:572`), so mixed case never reaches the frontend. And `parseCsvList`
    is shared by four fields — `clusters`, `namespaces`, `k8sResources`, `platformScopes` at
    `:150-154` — so lowercasing inside it would have destroyed the case of Kubernetes resource
    kinds, which are case-sensitive.

#### 15. `frontend/src/auth/AuthContext.tsx` (Modify)

*   **Type / Scope**: React auth context.
*   **Proposed Changes**: Add **both** `clusters:upgrade` and `alerts:disposition` to the
    operator denylist in the role fallback (`:813-819`), which today holds five entries and
    includes neither. Nothing else in this file.
*   **Rationale**: The fallback runs whenever `effectivePermissions` is null, which includes
    every org switch because a `useLayoutEffect` resets it at `:737-739`. Without the entries,
    `canPlatform('clusters:upgrade')` and `canPlatform('alerts:disposition')` both return true
    for an operator during that window and the UI shows actions the backend then rejects with
    403. This stands on its own — it is not part of the retracted case-normalisation work.

    **Do not lowercase in `matchesPlatformScope` either.** The backend never delivers mixed case
    to the matcher, so the change would fix nothing; the latent asymmetry is recorded in the
    scope-registration section.

#### 16. `frontend/src/components/Alerts/` (Create — four files)

*   **Type / Scope**: React components and a util module.
*   **Proposed Changes**: `AlertList.tsx`, `AlertRow.tsx`, `AlertTriageDialog.tsx` and
    `alertState.ts`, following the `components/Clusters/` convention — one component per file,
    a private props interface, and a colocated camelCase util module.

    **Every triage control is scope-gated at render, not merely hidden by the backend.**
    `AlertTriageDialog` renders its Acknowledge action only when `canPlatform('alerts:ack')`
    and its "No fix required" action only when `canPlatform('alerts:disposition')`; with
    neither, `AlertRow` renders no action buttons at all rather than a disabled pair. The
    `Active | Dismissed` toggle renders for everyone, because reading dispositions is
    `clusters:read` and a viewer must be able to see that something is already known about.
    The gating is the same `canPlatform` the rest of the app uses, so it inherits the fallback
    behaviour item 15 fixes — which is why item 15 is a prerequisite, not a parallel task.
*   **Rationale**: `Dashboard.tsx` is already 1232 lines and owns KPI cards, recent deployments
    and cluster-list wiring. Adding triage controls and an `Active | Dismissed` toggle inline
    would push it past the point where it is maintainable. The render gating matters because
    CUJ 3 is specifically about a viewer not being able to change status, and a disabled button
    that a user can inspect and re-enable in devtools is not a weaker claim than an absent one —
    the server enforces it either way, but the honest UI shows nothing.

#### 17. `frontend/src/pages/Dashboard.tsx` (Modify) — triage UI

*   **Type / Scope**: React page.
*   **Proposed Changes**: Replace the inline alert rows with `AlertList`. Add the
    `Active | Dismissed` toggle beside the severity pills (`:621-645`), threaded through four
    places: the memo dependency (`:369`), the filter predicate (`:371-377`), the three counts
    (`:379-381`, which currently read `allAlerts` rather than `filteredAlerts`), and the pill
    labels. Add per-row controls in the action row (`:762-771`), which today holds exactly one
    navigate button, gated as item 16 specifies.

    **The merge is implemented exactly as section C.4 specifies, and nothing else.** The
    disposition fetch happens once per mount plus once after a successful decision; the join
    happens after `allAlerts` is built and before `filteredAlerts`; the client applies no expiry
    or re-open logic; and dispositions are **not** written to the `swrCache` overview entry. The
    status-to-toggle mapping is the table in section C.5, in particular that `acknowledged`
    stays on the `Active` side. Invalidate the overview cache in the background after a
    mutation, following `:167-169` — the overview cache, not a disposition cache, because
    dispositions are never cached client-side.
*   **Rationale**: Decision 3. `AlertFilter` is a closed union of severity values, so widening
    it with a disposition value would make the predicate compare severity against a string that
    is never equal, rendering an empty tab with no error. Naming the merge point here rather
    than leaving it to the reader is the point: it is the one place two sources of truth meet,
    and "the frontend merges the dispositions" is not an implementation instruction.

#### 18. `frontend/src/types/platform.ts` (Modify)

*   **Type / Scope**: TypeScript interface.
*   **Proposed Changes**: Add optional disposition fields to `PlatformAlert` (`:160-169`). Do
    not add a fourth `PlatformAlertSeverity` value.
*   **Rationale**: All eight existing fields are required, so any new field must be optional or
    every producer must change — including `backend/tesserak_router.py:607-728`, which builds
    plain dicts. `SEVERITY_STYLES` and the rank record are both typed as
    `Record<PlatformAlertSeverity, ...>`, so a new severity value fails the build until each has
    an entry.

### Phase 4 — Upgrade plan, read-only

#### 19. `backend/main.py` (Modify) — plan endpoint

*   **Type / Scope**: FastAPI route, plus a prerequisite refactor.
*   **Proposed Changes**:

    1.  **Lift two nested closures to module scope first.** `_fetch_addons` (`:2462`) and
        `_fetch_helm_releases` (`:2578`) are both indented inside `_get_cluster_details_sync`
        (`:2378`) — they are closures, not helpers, and cannot be called from a new route. Move
        both to module level and pass the closure variables they read (connection, region,
        cluster name) as explicit arguments. This is a **prerequisite**, not a refactor that can
        be deferred to a later cleanup: without it the plan endpoint cannot be written at all.
        `_get_cluster_details_sync` becomes a caller of the lifted functions.
    2.  `GET /clusters/{name}/upgrade-plan?targetVersion=X.Y`, gated on `clusters:read` via
        `_require_platform_scope` (`:620-623`, not the duplicate at
        `backend/tesserak_router.py:887`). Returns the plan schema from section D, including
        `connectorAccountId`, `connectorRegion` and a `planHash` computed over exactly the fields
        section D lists.
    3.  `communityAddons` carries `compatibilityVerified: false` and
        `requiresExplicitConfirmation: true`. **Do not add a `compatibility` field** — a field
        that can only ever hold `"not_verified"` is schema that says nothing.
    4.  Caching exactly as *Performance & cost* specifies: `metadata_cache` under
        `(org_id, account_id, region, cluster_name)`, 300-second TTL, explicit invalidation on
        a successful upgrade or rollback, one in-flight computation per key.
    5.  Add-on inventory from the lifted `_fetch_addons` (`ListAddons` then `DescribeAddon`),
        matched on exact `compatibilities[].clusterVersion`, preferring the API's own
        `defaultVersion`. Community add-ons from the lifted `_fetch_helm_releases`, with an
        empty result reported as "could not read" rather than "none installed".
*   **Rationale**: Decision 12. Reads are probeable, so a connector missing them can be told
    before the user commits. Writes are not probeable, and the plan must say so rather than
    imply the upgrade is verified ready. The closure lift is listed first because the earlier
    draft described `_fetch_addons` as a callable helper, which it is not — an implementer
    following that description would discover it mid-route.

#### 20. `frontend/src/pages/ClusterUpgrade.tsx` and `frontend/src/components/ClusterUpgrade/` (Create)

*   **Type / Scope**: React page and component folder.
*   **Proposed Changes**: A guided-sequence page mirroring `pages/CreateCluster.tsx` and
    `components/CreateCluster/` — the same `{ config, onChange }` prop pair per step, and the
    same hand-rolled pill track rather than an MUI `Stepper`, since that is the only precedent
    in the repo. Steps: review plan, upgrade control plane, upgrade node groups, upgrade add-ons.

    **Files created, enumerated the way item 16 enumerates its own:**

    ```text
    frontend/src/pages/ClusterUpgrade.tsx
    frontend/src/components/ClusterUpgrade/UpgradeStepTrack.tsx      // the pill track
    frontend/src/components/ClusterUpgrade/ReviewPlanStep.tsx        // step 1, the only
                                                                     // functional one in Phase 4
    frontend/src/components/ClusterUpgrade/ControlPlaneStep.tsx      // step 2
    frontend/src/components/ClusterUpgrade/NodeGroupStep.tsx         // step 3, one row per group
    frontend/src/components/ClusterUpgrade/AddonStep.tsx             // step 4
    frontend/src/components/ClusterUpgrade/upgradeFlow.ts            // colocated camelCase util:
                                                                     // plan-hash handling, step
                                                                     // ordering, blocker rendering
    ```

    Item 34 tests concrete filenames rather than a glob, so both this list and the test list can
    be checked for completeness.

    **Phase ordering caveat, and it is a real one.** This page is built in Phase 4, but three of
    its four steps call routes that do not exist until Phase 5. Ship Phase 4 with the review-plan
    step functional and the three execution steps rendered as a **read-only preview** — showing
    the resolved targets and the order, with the action buttons disabled and labelled "execution
    ships with the upgrade action". Do not ship enabled buttons that 404, and do not omit the
    steps, because the value of Phase 4 is showing someone exactly what an upgrade would do
    before they commit to it. Alternatively, merge Phases 4 and 5 into one delivery; the split
    exists to keep a read-only, `clusters:read`-gated surface separately shippable, and that
    separation is worth less than a half-built flow if the two land close together anyway.
*   **Rationale**: Decision 7. `ClusterDetails.tsx` is already 2313 lines; the flow does not
    belong inside it.

#### 21. `frontend/src/App.tsx` (Modify)

*   **Type / Scope**: React router.
*   **Proposed Changes**: Register the upgrade route in the table at `:1179-1202`, add the title
    to `ROUTE_TITLES` (`:160-178`), and extend the `isActive` mapping (`:350-363`). Keep the API
    paths distinct — the page at `/clusters/:clusterName/upgrade`, the endpoints at
    `POST /clusters/{name}/upgrade` and `GET /clusters/{name}/upgrade-plan`, and never a bare
    `GET /clusters/{name}/upgrade`, because `/clusters/*` is a shared SPA-and-API namespace and
    an API GET there would be answered with `index.html`.
*   **Rationale**: Four coordinated edits are required for a new route; missing any one leaves
    it unreachable, untitled, or never highlighted.

#### 22. `frontend/src/pages/ClusterDetails.tsx` (Modify)

*   **Type / Scope**: React page.
*   **Proposed Changes**: Add Upgrade and Rollback buttons in the header action row
    (`:779-842`), inside the existing `detail?.accountId && detail.region && !detail.awsMissing`
    guard at `:780`, not beside Refresh and Sync AWS State which render for `awsMissing` clusters
    where both are meaningless. Gate on `canPlatform('clusters:upgrade')`. Add a second entry
    point beside the "Upgrade Support Policy" row (`:976-978`) so the alert and the action sit
    together. Reuse `ConfirmDeleteDialog` for confirmation.

    **Add the incomplete-upgrade banner (section E.2).** When the cluster has an upgrade record
    whose `completed_steps` does not match the node group and add-on versions this page has
    already fetched, render a status above the detail tabs: *"Control plane on 1.33. 5 node
    groups still on 1.32, 2 add-ons not updated."* with a link into the upgrade flow to resume.

    **The data comes from the existing detail GET, not from a new endpoint, and this page makes
    no writes.** The comparison belongs server-side, where E.2 already puts the reconciliation: `GET /clusters/{name}` returns its existing payload plus an
    `upgradeStatus` object — the latest record's `completed_steps`, the computed
    incomplete-steps summary, and rollback eligibility. The page renders what it is given.

    This is one writer for `completed_steps` (the detail GET's read-time reconciliation), not
    two, and it removes a cross-origin write from a page that currently makes none.

    Render nothing when there is no record, when every step is complete, or when
    `detail.awsMissing` — the banner must not claim a cluster is half-upgraded when Tesserak
    simply cannot read it.
*   **Rationale**: This file has zero `canPlatform` calls today, so introducing scope gating is
    a new pattern for it and the test mock has to widen with it. The banner is on this page
    rather than in the dashboard because the page already has the node group and add-on data
    and the dashboard does not — see E.2 for the cost of the alternative.

### Phase 5 — Upgrade execution and rollback

#### 23. `backend/main.py` (Modify) — execution routes

*   **Type / Scope**: FastAPI routes.
*   **Proposed Changes**: **Four** routes. All four are gated on `clusters:upgrade`, accept the confirmed plan plus `planHash`,
    and return 409 on drift. Full paths, request bodies, boto calls, IAM actions and 409 bodies
    are in section E.1; in summary:

    | Route | boto call | IAM action |
    | --- | --- | --- |
    | `POST /clusters/{name}/upgrade` | `update_cluster_version` | `eks:UpdateClusterVersion` |
    | `POST /clusters/{name}/nodegroups/{ng}/upgrade` | `update_nodegroup_version` | `eks:UpdateNodegroupVersion` |
    | `POST /clusters/{name}/addons/{addon}/upgrade` | `update_addon` | `eks:UpdateAddon` |
    | `POST /clusters/{name}/rollback` | the three above, in reverse order, **plus** `update_cluster_config` | the three above, **plus `eks:UpdateClusterConfig`** |

    `account_id` required on every one, connector resolved with `_resolve_account_connection`
    (`:599`) and never `get_catalog_connection`, which returns the platform's own read-only key
    when `TESSERAK_CATALOG_AWS_ACCESS_KEY_ID` is set and would ignore org and account. Persist
    the upgrade record **before** the first mutating call, carrying the actor, target version,
    pre-upgrade cluster version, per-node-group pre-upgrade versions and AMI ids, resolved add-on
    targets, `planHash`, and the AWS update id. The node-group and add-on routes update the
    existing record's per-component progress rather than inserting new rows — the record
    describes one upgrade operation, and its steps update it in place.

    The rollback route additionally performs the upgrade-policy change section F describes:
    read `upgradePolicy.supportType`, call `update_cluster_config` with
    `updateType='UpgradePolicy'` when the target is in extended support and the policy is
    `STANDARD`, re-read to confirm, then proceed. **`eks:UpdateClusterConfig` is already declared
    at `backend/templates/tesserak-aws-role.yml:303`** — verified, and item 3 says the same. An
    Item 3 and section G both record it as present; this item agrees.

    Enforce at most one in-flight upgrade per cluster with a unique index returning 409.
*   **Rationale**: Decision 13 and 14. The record must be written first because the EKS `Update`
    record carries no version field, so anything not written at this moment is unrecoverable and
    rollback would have nothing to roll back to. The four-route split is section E.1's
    partial-failure model: one failing node group does not fail the batch, and the screen
    reports per-component results.

#### 24. `backend/db.py` (Modify) — upgrade record

*   **Type / Scope**: SQLAlchemy model, index.
*   **Proposed Changes**: `ClusterUpgradeRecord`, `__tablename__ = "cluster_upgrade_records"`,
    appended after `AlertDispositionRecord`. Columns:

    | Column | Type | Null | Notes |
    | --- | --- | --- | --- |
    | `id` | `String(64)` | no | app-generated primary key — **not** autoincrement, matching `ClusterAccessAuditRecord` |
    | `org_id` | `String(64)` | no | `ForeignKey("organizations.id", ondelete="CASCADE")`, indexed |
    | `account_id` | `String(32)` | no | |
    | `region` | `String(64)` | no | |
    | `cluster_name` | `String(128)` | no | |
    | `requested_by` | `String(255)` | no | actor email |
    | `from_version` | `String(16)` | no | the pre-upgrade control-plane version — **the field rollback reads** |
    | `to_version` | `String(16)` | no | |
    | `previous_nodegroup_versions` | `JSON` | no | `{nodegroupName: version}` |
    | `previous_ami_ids` | `JSON` | no | `{nodegroupName: amiId}` |
    | `previous_addon_versions` | `JSON` | no | `{addonName: version}` |
    | `plan_hash` | `String(64)` | no | SHA-256 hex |
    | `update_id` | `String(64)` | yes | AWS update id, written after the call returns |
    | `status` | `String(32)` | no | `pending \| in_progress \| succeeded \| failed \| rolled_back` |
    | `started_at` | `DateTime` | no | `_utcnow_naive` — written **before** the first mutating call |
    | `completed_at` | `DateTime` | yes | null while in flight; **the rollback window is measured from this** |
    | `completed_steps` | `JSON` | no, default `{}` | `{"controlPlane": bool, "nodeGroups": {name: bool}, "addons": {name: bool}}` — which steps have finished. Read by the E.2 indicator; reconciled on detail-page load |
    | `error` | `Text` | yes | populated on `failed` |

    Indexes: `ix_cluster_upgrade_records_org_id`, plus the **partial unique index**
    `uq_cluster_upgrade_records_inflight` on `(org_id, cluster_name) WHERE status IN
    ('pending', 'in_progress')`, which is the at-most-one-in-flight constraint and returns 409
    on violation.

    **Append-only, with the latest succeeded row being what rollback reads.** A rollback inserts
    a new row with `status = 'rolled_back'` and `to_version` set to the version being returned
    to, rather than mutating the upgrade row — so the history shows the full sequence, and
    `previous_nodegroup_versions` on each row stays a true record of what that operation
    changed. Rollback reads `SELECT ... WHERE status = 'succeeded' ORDER BY completed_at DESC
    LIMIT 1`, not the latest row of any status: reading the latest row would find a `failed` or
    `rolled_back` row and offer a version that operation never reached.

    Same treatment as item 9 for registration: **not** in `_TENANT_TABLES` (`requested_by`, not
    `user_email`), and explicitly in `delete_org` and both `org_portability` enumerations.
*   **Rationale**: This is the only durable record of the pre-upgrade version. EKS will not
    provide it. The two-timestamp split is required because AWS's 7-day clock starts when the
    upgrade *completed*, and computing the window from the click would silently shorten it.

#### 25. `backend/rbac_policy.py` (Modify) — no change

*   **Rationale**: `clusters:upgrade` was registered in Phase 3. Rollback reuses it per
    decision 14, so there is nothing further to add. Listed to make the absence deliberate.

### Documentation

Per the repository documentation policy, in the same change as the code.

#### 26. `docs/FEATURES.md` (Modify)

*   **Proposed Changes**: Index rows and sections for the version-support alert, the alert
    lifecycle and triage, and the upgrade and rollback flow. A dated update note on the existing
    Platform Overview Dashboard section and the EKS Cluster Inventory section. An "Alert
    lifecycle" definitions block listing Open / Acknowledged / Dismissed / Resolved, who can set
    each, what re-opens it, and the retention rule. A standing note that new IAM requirements
    need a customer stack re-deploy.
*   **Rationale**: The alert card and `ClusterDetails.tsx` are already documented there; leaving
    them stale is worse than the churn.

#### 27. `CHANGELOG.md` (Modify)

*   **Proposed Changes**: Under `## [Unreleased]` (`:7`), entries for the new endpoints, tables,
    scopes and pages under Added; and for the behaviour changes under Changed — the
    version-catalog status filter, the `ClusterResponse` extension, the dashboard alert-card
    restructure, and the `parse_version` fix. Preserve the versioned sections starting at `:192`.
*   **Rationale**: Repository policy.

#### 28. `PROJECT_CONTEXT.md` (Modify)

*   **Proposed Changes**: The two new tables in the Database Models table (`:25-49`), the new
    scopes, the new routes, and the test-count line at `:119` and `:121`.
*   **Rationale**: That line already undercounts — it records 10 frontend suites and 99 tests
    while the repository holds 11 suites and 11 test files. Correcting it while updating avoids
    compounding the drift.

#### 29. `README.md` (Modify)

*   **Proposed Changes**: Only if environment variables or documented commands change. The
    test commands at `:240` and `:248` are unchanged.
*   **Rationale**: Listed so the omission is a decision rather than an oversight.

### Tests

#### 30. `backend/test_rbac_policies.py` (Modify)

*   **Proposed Changes**: Extend the role-to-scope matrix at `:281-292` — fixtures for all five
    roles already exist, so new assertions cost nothing. Assert viewer denied all three, operator
    granted `alerts:ack` and denied `alerts:disposition` and `clusters:upgrade`, admin granted
    all three. Add HTTP-level coverage in `test_explorer_and_platform_route_enforcement`
    (`:497-643`): new tuples in the viewer 403 loop (`:549-564`) and an operator/admin block
    entry (`:571-580`). Add a case where a custom role is granted `clusters:upgrade` through a
    policy binding and the route accepts it.

    **No case-normalisation case is needed.** There is no frontend normalisation to test — the
    backend lowercases on write and on read, so the case never arises. See the scope-registration
    section. The per-status case below is the one that matters.

    **Add a per-status scope case** for item 12: a principal holding `alerts:ack` but not
    `alerts:disposition` must get 403 when posting `{"status": "no_fix_required"}` to
    `/api/alerts/{key}/decision`, and 200 for `{"status": "acknowledged"}`. Without this, the
    two-scope split in decision 4 is untested and a future refactor could collapse it to one.
*   **Rationale**: That policy-binding case is what decision 9 depends on, and no existing test
    covers granting a scope that no preset holds.

#### 31. `backend/test_multitenant_orgs.py` (Modify)

*   **Proposed Changes**: Add both new tables to the hand-written legacy SQLite DDL (`:73-213`)
    so the migration-constraint test covers them. Add the isolation assertions.
*   **Rationale**: Tests build legacy schemas by hand, so a new table is invisible to the
    existing migration tests unless added. No test asserts the contents of `_TENANT_TABLES` or
    the org-delete tuple, so a missed registration would not be caught by CI.

#### 32. `frontend/src/pages/ClusterDetails.test.tsx` (Modify)

*   **Proposed Changes**: Widen the `react-router-dom` mock (`:12-19`), which currently provides
    only `useNavigate` and `useParams` — any new router hook throws across all eleven tests in
    the file. Widen the auth mock (`:31-43`), which returns only `userEmail`, `canPlatform` and
    `activeOrg`. Extend the fetch allow-list (`:389-392`), which rejects any URL not listed and
    would fail the tab-rendering test at `:329` once the plan endpoint is called.
*   **Rationale**: Three separate mocks break independently, and all three must be widened
    before the page changes land.

#### 33. `frontend/src/pages/OverviewAndClusters.test.tsx` (Modify)

*   **Proposed Changes**: Extend the alert fixtures (`:84-100` overview alerts, `:130-151`
    clusters) with a support-state case, and assert that a cluster which is both drifted and
    end-of-life raises two alerts. Add cases for the `Active | Dismissed` toggle: an
    `acknowledged` alert still counts on the `Active` side, a `no_fix_required` alert counts on
    `Dismissed` and not on `Active`, and the per-severity counts read the active set.
*   **Rationale**: **This file already renders `Dashboard.tsx`** — it imports `App` and renders
    it, so the dashboard does have a regression net. It imports `App` and calls `render(<App />)` at lines 205, 228 and
    260, and the dashboard is what `App` routes to. So the restructure in item 7 and the triage
    UI in item 17 *do* have a regression net, and extending this file is the cheapest way to
    cover them. What is genuinely missing is coverage of the filter chips and the per-severity
    counts: the existing assertions only check three alert titles (`:215-217`).

#### 34. New frontend tests (Create)

*   **`frontend/src/components/Alerts/alertState.test.ts`** — the three key shapes from section
    C.2 (cluster-scoped, resource-scoped, fleet-scoped) and the assertion that version, date and
    severity are excluded from all three; the fingerprint computation from C.3, asserted stable
    across key ordering and changing when severity or version changes. Expiry and re-open are
    **server**-computed per C.4, so this file asserts the client's *join* and *toggle mapping*
    from section C.5's table, not expiry arithmetic.
*   **`frontend/src/components/ClusterUpgrade/upgradeFlow.test.ts`** — the colocated util:
    plan-hash handling across the guided sequence, step ordering, and blocker rendering.
*   **`frontend/src/components/ClusterUpgrade/ReviewPlanStep.test.tsx`** — rendered individually,
    following `CreateClusterWizard.test.tsx`, which does not render the wizard page. The other
    three step components are covered by the same pattern in later items as execution lands;
    listing every test filename up front would commit to a count before the code exists.
*   **Rationale**: No test in the repository renders `pages/CreateCluster.tsx`, so a flow that
    merely "follows the wizard convention" gets no regression net from existing tests.
    `pages/Dashboard.tsx` is the exception and is covered by item 33.

### Verification Plan

*   **Backend build**: no separate build step; the app is `uvicorn main:app` (`backend/Dockerfile:68`).
*   **Backend unit tests**: `backend/.venv/bin/python -m unittest discover -s backend -p "test_*.py"`
    — currently 218 tests across 11 files. Must stay green, with the new cases above passing.
*   **Frontend build**: `cd frontend && npm run build` — TypeScript 4.9.5 via `react-scripts` 5.
*   **Frontend unit tests**: `cd frontend && CI=true npm test -- --watchAll=false` — currently 11
    suites and 11 test files.
*   **Static analysis**: the frontend lints through the CRA `eslintConfig` in
    `frontend/package.json`, which extends `react-app`; there is no separate lint script. The
    backend has no ruff, flake8 or mypy configuration, so no lint gate exists to satisfy.
*   **Manual verification that matters more than the automated suite**:
    1.  A cluster on a version past end of extended support raises a critical alert. This is the
        case the current code cannot produce at all.
    2.  A cluster that is both drifted and end-of-life raises two alerts, not one.
    3.  Acknowledging a warning and then escalating to critical re-opens the alert.
    4.  A viewer sees the upgrade plan and gets 403 on the upgrade action.
    5.  An operator sees no upgrade action at all, including during the pre-`/access/me` window.
    6.  **Grant and verify, directly.** An administrator types `clusters:upgrade` into the
        platform-scopes field of a custom-role rule in Settings and saves; reload the page and
        confirm the rule renders it; sign in as a member of that role and confirm the Upgrade
        button appears on a cluster; confirm `POST /clusters/{name}/upgrade` returns something
        other than 403. **No `slice(0, 8)` change is required for this to work** — that line is
        helper text on a free-text field, and an earlier verification step wrongly made it a
        prerequisite.

        An earlier version of this step also asked you to repeat with `Clusters:Upgrade` in mixed
        case and confirm it "fails silently before the fix". **That expectation cannot be
        reproduced** — the backend lowercases on write and on read, so mixed case works today and
        always did. The step now stops at the lowercase grant.
    7.  A connector whose role lacks `eks:UpdateClusterVersion` fails the upgrade with a message
        naming that action, not a generic error.
    8.  A cluster Tesserak has never upgraded shows the rollback screen saying Tesserak has not
        performed an upgrade here — not "window closed". This is the message most customers see
        on day one, so it is worth eyeballing rather than only unit-testing.
    9.  The create wizard's "Standard until …" / "Extended until …" line renders after Phase 1
        lands, with a real date, and the pre-selected default version has not shifted in a way
        that surprises anyone. Phase 1 is not inert; check it.
*   **Not verifiable without a live AWS account**: whether `eks:ListUpdates` and
    `eks:DescribeUpdate` are permitted in a deployed role; how far back the SSM
    recommended-AMI parameters persist; and what EKS actually places in an `Update` record's
    `params` field. All three are recorded as open questions rather than assumed.
    **The `params` question must be run before Phase 5**, because section F and decision 13 rest
    on its answer: one `describe_update` against any cluster with update history settles it.
    Plan against the pessimistic case — that `params` carries no usable version — and treat a
    positive result as a widening of rollback eligibility, not as a reason to remove the record.