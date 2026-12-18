# EKS Version Support, In-App Upgrade, and Rollback

*   **Author:** Ankit Anand
*   **Status:** Approved
*   **Implemented:** Yes — all three sections, 7 backend routes, full frontend wiring
*   **Verified:** Yes for every mutation the feature performs. Each has now executed against the
    live `tesserak` cluster through the deployed product, in both directions where one exists:
    control plane up and back down, node group up and back down, add-ons up and back down.
    Full live cycles ran 2026-12-16 and again 2026-12-17 (when the live `kube-proxy` rollback
    move and 5-second `rollback-plan` polling were also verified). What remains open is
    behavioural detail — live `PRESERVE` confirmation on customized `configurationValues`, and
    branches no single cluster could exercise — not whether a call works.
    See [what a live test must settle](#what-a-live-test-must-settle).
*   **Date:** 2026-12-12, updated 2026-12-18
*   **Supersedes:** [eks-version-support-alerts-and-upgrade.md](eks-version-support-alerts-and-upgrade.md) (2026-12-11)

> **Owner decisions taken 2026-12-12:**
>
> *   **EKS Auto Mode is rejected**, not deferred. It is out of scope entirely — no
>     node-phase handling, no `CancelUpdate`, no separate Auto Mode design in this work.
> *   **`upgradePolicy` is `EXTENDED`, and rollback into extended support is expected to
>     work.** Tesserak must ensure the cluster is on `EXTENDED` before a rollback whose
>     target sits in extended support, and must not flip it silently.
> *   **When eligibility cannot be determined, the UI says so plainly** rather than hiding
>     the control.
> *   **Rollback replaces a node group rather than downgrading it.** — **Void 2026-12-15.** The
>     contradiction was settled the other way round: `UpdateNodegroupVersion` does accept a
>     downgrade, and `CreateNodegroup` will not create the replacement at all. The header carried
>     this decision as taken for three days after the CORRECTED block voided it in section 3. See
>     that block.
>
> **Built:** the support-period column, the Fleet upgrade button, the control plane upgrade,
> the node group upgrade, upgrade progress polling, and the audit trail.
>
> **Built since approval:** add-on upgrade, rollback plan and execution, concurrency guards,
> and progress polling.
>
> **Open defects** are listed under the scope table; they are known and unfixed, not
> oversights.

---

## Why this replaces the previous design

The previous design was built on a premise that turned out to be false: that EKS publishes a
support-lifecycle signal Tesserak could subscribe to and turn into dashboard alerts. It does
not. What AWS publishes is a version catalog with support dates, an upgrade readiness check, and
a set of constraints on rollback.

The product decision that replaced it comes from the owner: **after connecting an AWS account, a
customer should not need to go to AWS for anything Kubernetes-related.** An upgrade is not
something that should require a trip to the console. That is the whole justification for this
feature, and it does not depend on the customer noticing a problem first.

Three things from the previous design are carried forward and five are not.

**Carried forward:** classify a cluster's version against AWS's support window; drive an upgrade
in-app; resolve node group AMIs and add-on versions before anything irreversible.

**Dropped:** dashboard alerts, an alert triage tab, stored human dispositions (acknowledge /
no-fix-required), an `alert_dispositions` table, and grouping the fleet by support tier. The
owner excluded all five explicitly.

---

## Scope

**In scope**

| Piece | Where | Status |
| --- | --- | --- |
| Support-period column | Clusters list (`/clusters`) | **Built**, 47 tests |
| Upgrade control | Fleet page (`/clusters/workspaces/fleet`) | **Built** |
| Upgrade — control plane | `POST /clusters/{n}/upgrade` | **Built**, tested |
| Upgrade — node groups | `POST /clusters/{n}/nodegroups/{ng}/upgrade` | **Built**, tested |
| Upgrade — add-ons | `POST /clusters/{n}/addons/upgrade` | **Built**, tested |
| Upgrade progress | `GET /clusters/{n}/upgrade-status` | **Built** — dialog polls every 5s to a terminal state |
| Rollback plan | `GET /clusters/{n}/rollback-plan` | **Built**, tested |
| Rollback execute | `POST /clusters/{n}/rollback` | **Built**, tested |
| Concurrency guard | `_claim_mutation` + `_inflight_update_message` | **Built**, tested |
| Audit trail | `cluster_mutation_logs` | **Built**, one row per mutation |

**"Built" above means implemented and covered by tests that run against a stubbed AWS boundary.**
As of 2026-12-16 every row has additionally been exercised against a live cluster; the live runs
are recorded in section 6. The stub boundary is still where regressions get caught — it is no
longer the only evidence that exists, and on 2026-12-16 it stopped being sufficient: four defects
found by clicking through the product were invisible to the whole suite.

Coverage: 216 backend tests (`test_eks_support.py` 47, `test_cluster_upgrade.py` 144,
`test_addon_irsa.py` 25) and 61 frontend component tests (`ClusterUpgradeDialog.test.tsx` 55,
`ClusterEnvironmentBilling.test.tsx` 6), plus `CapacityVersion.test.ts` (10), `SupportChip.test.tsx`
(9), and `ClusterSupportPanel.test.tsx` (9).

Section 6 records the gaps that are known and open, with their reason.

---

## 1. Support-period column — built

### Contract

`ClusterResponse` carries an optional `support` field:

```python
class ClusterSupportResponse(BaseModel):
    state: str = "unknown"          # standard | standard_ending | extended | ending | expired | unknown
    version: Optional[str] = None
    endOfStandardSupport: Optional[str] = None
    endOfExtendedSupport: Optional[str] = None
    daysToStandardEnd: Optional[int] = None
    daysToExtendedEnd: Optional[int] = None
```

Optional-with-default is a hard requirement, not a convenience. `GET /clusters` serves a
300-second DB-cached payload and a 60-second in-memory cache; a payload written before the field
existed must still deserialise rather than fail the entire list.

### Classification

`eks_support.classify_version(cluster_version, catalog)` is the single classifier. It takes the
cluster's **EKS-reported Kubernetes minor version** — `describe_cluster()["version"]`, e.g.
`"1.33"` — and never `platformVersion`, which is the separate `eks.53` platform string, nor a
Kubernetes `gitVersion`.

`unknown` is a real answer with a specific meaning: the version could not be placed against
AWS's catalog. It renders as an em dash or a neutral chip, never as a claim that the cluster is
fine. A version AWS has stopped supporting is the case the column most needs to describe, and
`unknown` must not be able to stand in for it silently.

### Presentation

`ClusterTable.tsx` renders a chip beside *K8s Version*. All presentation derives from the
backend's `state` and dates; nothing is computed client-side. The server stays the single source
of truth for what AWS supports and until when.

| State | Chip | Tooltip |
| --- | --- | --- |
| `standard` | Supported | Standard support until `<date>` |
| `standard_ending` | Ending soon | Standard support ends `<date>` (N days) |
| `extended` | Extended | Extended support until `<date>` |
| `ending` | Ending soon | Support ends `<date>` (N days) |
| `expired` | Unsupported | AWS support ended `<date>` |
| `unknown` | Unknown / — | Version not in the AWS catalog |

Deleted-cluster rows send `support: None`. Their `version` can be the literal `"unknown"`
placeholder, and a support period for a cluster that no longer exists is noise.

### The catalog and `include_all`

`_get_eks_supported_versions_sync` serves two audiences with different contracts and uses
separate cache keys (`eks_versions:supported:<region>` and `eks_versions:all:<region>`).

Verified live 2026-12-12 in us-east-1:

```
includeAll unset  ->  6 versions (1.32–1.37)   STANDARD:3  EXTENDED:3  UNSUPPORTED:0
includeAll=True   -> 15 versions (1.23–1.37)   STANDARD:3  EXTENDED:3  UNSUPPORTED:9
```

*   **Provisioning** (`include_all=False`) needs "supported versions, newest first". A
    create-version picker offering a version AWS will reject is a bug the customer hits at
    deploy time. This feeds the create default and the AMI resolver.
*   **The support column** (`include_all=True`) needs every version AWS knows about, because the
    cluster most in need of a warning is the one on a version AWS no longer supports, and those
    rows are absent from the default response.

The consequence worth recording: the fetcher's existing status filter was **a no-op**. AWS
already omits `UNSUPPORTED` rows before the filter sees them, so removing the filter would have
changed nothing, and "keep `UNSUPPORTED` rows in the catalog" would have fixed nothing. The
parameter that actually widens the catalog is `includeAll`.

`latest` is stable across both modes — it is the maximum version, and AWS only ever marks
*older* versions unsupported. A test asserts this, because `latest` feeds the create default and
the AMI resolver, and a silent change there would point provisioning at a version AWS rejects.

### Failure handling

`degraded: True` on a catalog payload makes the classifier answer `unknown` for every cluster.
Both failure paths set it:

*   a paginator exception — a partially-paged result cannot tell a healthy version from one
    missing off the end of a truncated page;
*   the `describe_addon_versions` fallback — it rebuilds a version list from add-on
    compatibility data and carries no support dates at all.

Without the flag every row classifies `unknown` through the missing-dates path, which is
indistinguishable from a version AWS genuinely has no dates for.

`_list_clusters_sync` fetches the catalog **once per list call**, not once per cluster. The row
fan-out runs in a `ThreadPoolExecutor` of up to six workers, and six threads racing a cold cache
would each pay for a full paginated `DescribeClusterVersions`. Classification is caught per row;
a support lookup problem must not take the cluster list down.

---

## 2. Upgrade — built

One hop per click, labelled with its target: **"Upgrade to 1.34"**, not "Upgrade now". The
remaining ladder renders as text and the next round stays disabled until the current round's
node groups finish. No queue.

The sequence is control plane → node groups → add-ons, and the step list is derived per cluster
from live state rather than from a fixed order. This ordering matters: during and after a
control-plane upgrade with node groups still behind, the version cell and the support state
disagree with what is on screen, so the design must say which the cell describes.

Readiness comes from AWS's own `UPGRADE_READINESS` insights rather than recomputing kubelet skew,
add-on compatibility and cluster health locally. The connector already holds the grants —
`ViewOnlyAccess` v50 and `SecurityAudit` v96 both include `ListInsights`, `DescribeInsight`,
`ListUpdates` and `DescribeUpdate`, attached unconditionally, so this needs **no IAM change and
no customer stack re-deploy**. (Confirmed 2026-12-14 against the published policy JSON —
`ViewOnlyAccess` v50 enumerates the whole EKS read surface this feature touches, `Resource: "*"`,
no conditions. A later proposal in
[eks-version-support-alerts-and-upgrade.md](eks-version-support-alerts-and-upgrade.md) to add
`eks:ListUpdates` and `eks:DescribeUpdate` explicitly was withdrawn on the same evidence; it
rested on the false premise that a managed policy cannot be inspected, which AWS's own
documentation page for its contents disproves.)

Every step reports four outcomes: done, in progress, failed, not applicable — with a reason on
the last. CUSTOM-AMI node groups, Fargate profiles and community Helm add-ons are the cases that
need it.

Hazards identified before implementation, with their current state:

*   **In-flight state.** Without an in-progress indicator the button double-fires.
    **Closed** — the dialog polls `upgrade-status` every 5 seconds to a terminal state, and the
    concurrency guard refuses a second start.
*   **Cache staleness.** Local state still holds the old version after an upgrade, and the drift
    comparison includes `version` (`state_manager.py`, `fields_to_compare`), so the State Sync
    column flips to "Needs Sync" until the user presses Sync.
    **Explained, not fixed** — writing the target into `cluster_states` during the upgrade would
    claim a version the cluster does not have yet. The dialog names the cause instead.
*   **No notification.** Removing the alerting half removed the delivery channel with it.
    **Still open** — the dialog reports progress while it is open, but nothing tells anyone when
    they close it and the upgrade later finishes or fails.
*   **Concurrency.** Two people clicking Upgrade on one cluster, or a customer changing the
    version in the console mid-sequence.
    **Partly closed** — `_claim_mutation` and `_inflight_update_message` refuse a second start,
    and both fail open on a read error so a legitimate update is never blocked by a failed check.
    The guard is per-process, so two workers can still claim the same slot.
*   **Fabricated fallback versions.** **Still open.** Verified present at `main.py:1675`
    (`supported.get("latest") or "1.33"`), `:1937` (`aws_cluster.get("version", "1.37")`),
    `:1949` (`version=aws_cluster.get("version", "1.33")`) and `:6059` (`or "1.35"`). `"1.33"`
    is plausible enough that nobody notices a support period computed for a version the cluster
    is not running. The support column reads the real `describe_cluster` version and is not
    affected, but the create default and the AMI resolver still invent one.

---

## 3. Rollback — built

The owner confirmed rollback ships in this increment. It is implemented; what remains is
verification against a live cluster, which no amount of reading can supply.

### A design pass ran, and 29 of 32 proposals were refuted

A 41-agent pass — four investigators, four designers, two adversarial lenses per proposal, then
a critic — ran on 2026-12-12. Twenty-nine of thirty-two design decisions were refuted, mostly
for resting on AWS capabilities that do not exist or code that does not. The refutations are
recorded below because the surviving design is a subset of what was proposed, not because the
section is unfinished — it is built.

### The eligibility rule as previously stated is inverted

The owner's rule was "created from Tesserak, or upgraded from Tesserak at least once." The first
half is not merely unimplementable, it points the wrong way.

AWS's prerequisites table, quoted verbatim: *"The cluster must have been upgraded to its current
version through in-place upgrade. **Clusters created at their current version can't be rolled
back.**"* And `--force` cannot bypass it: *"certain conditions make rollback impossible even with
the `--force` flag. These conditions include… the cluster was created at the current version."*

Tesserak creates clusters **at** a version — `main.py:1656` passes `"version": k8s_version` into
`create_kwargs`. So every cluster Tesserak creates is, by AWS's definition, created at its current
version, and is permanently rollback-ineligible until it is upgraded. "Created from Tesserak" is
the disqualifying condition, not a qualification.

Nothing in the documentation distinguishes console from CLI from API from a third-party tool. The
rollback announcement lists them as interchangeable.

**The rule that matches AWS:**

> Rollback is available for any cluster that reached its current version by an in-place upgrade
> completed within the last 7 days, by any means — Tesserak, console, CLI or Terraform — provided
> the N-1 target is still supported and no other prerequisite blocks it.

The owner's second clause survives unchanged: a pre-existing cluster becomes rollback-able once
upgraded through Tesserak, and needs no special case.

Provenance may appear in the UI as a hint ("Tesserak did not perform the last upgrade"), never as
a gate. `ManagedBy: Tesserak` (`main.py:1630`) is caller-supplied and user-writable, so it is a
hint at best.

### The node group problem, and how it is resolved

| Source | Says |
| --- | --- |
| `UpdateNodegroupVersion` API reference | *"**You cannot roll back a node group to an earlier Kubernetes version or AMI version.**"* |
| Rollback user guide, EKS FAQ, best practices, version-lifecycle page | Node groups **must** be rolled back, and roll back **before** the control plane |

The contradiction is real and both sources are AWS. Rather than settle it empirically, the owner
resolved it around: **do not downgrade the node group. Replace it.**

> **CORRECTED 2026-12-15 — this resolution is void, and the workaround it chose was never
> executable.**
>
> 1. **The contradiction was settled.** On the live `tesserak` cluster a node group at 1.37 on a
>    1.37 control plane was rolled back to 1.36 with `UpdateNodegroupVersion`. Update `306618d3`
>    reached a terminal state in about seven minutes and the group returned ACTIVE on
>    `1.36.7-20261210` with empty health. The rollback user guide is the source that holds; the
>    API reference's sentence is wrong. Still unverified: whether this works outside the 7-day
>    window, or further back than one minor version.
> 2. **"Replace it" was never possible.** `CreateNodegroup` accepts only the cluster's own
>    Kubernetes version — *"the Kubernetes version of the cluster is used, and this is the only
>    accepted specified value"*. Step 1 below ("create the replacement node group at the target
>    version") describes an operation AWS refuses. Everything in this section that depends on it
>    is void, including the three-step sequence.
>
> The ordering constraint survives and is still correct: kubelet may not be newer than the API
> server, so node groups move before the control plane. What changed is *how* — roll each group
> back through `UpdateNodegroupVersion`, which is the call this section declined to use.
>
> See the 2026-12-15 entries in `CHANGELOG.md` and `docs/FEATURES.md`.

For a rollback from 1.35 to 1.34, Tesserak instructs the operator to create a **new** node group
at 1.34 before the control plane is rolled back. Tesserak already resolves the AMI for a node
group from its Kubernetes version — `_get_eks_ami_sync` reads
`/aws/service/eks/optimized-ami/{version}/{amiType}/recommended/image_id` from SSM — so the new
group needs no AMI hunting by the customer. This uses `CreateNodegroup`, which is an existing,
granted, well-understood operation, instead of a downgrade whose support is in doubt.

**The ordering constraint is what makes this a sequence rather than a hint.** A control plane at
1.34 with node groups still at 1.35 violates the kubelet skew rule — kubelet may not be newer
than the API server. So the old groups must be out of the way before the control plane moves:

1. Create the replacement node group at the target version, AMI resolved automatically.
2. Cordon and drain, then delete, each old node group.
3. Roll back the control plane.

Deleting node groups is destructive and removes capacity, so this cannot be a silent background
step. The design must state it plainly and get explicit confirmation.

This resolves the blocker for the **node group** case. It does not resolve whether a node group
version downgrade is possible, which stays unverified — but the design no longer depends on the
answer.

### Other facts the pass established

*   **The 7-day clock starts when the upgrade *completes*,** and no EKS read API publishes a
    completion timestamp. `Update` carries exactly one timestamp, `createdAt`, defined as "at
    object creation". A visible countdown is therefore impossible for clusters Tesserak did not
    upgrade; Tesserak can only state the rule and offer the control when it can prove the window
    is open.
*   **`ListUpdates` retention is undocumented.** "Never upgraded" and "upgraded outside
    retention" cannot be separated with available data.
*   **No cluster in this account is eligible**, and producing an eligible cluster requires a
    mutating call. Nothing can be tested read-only.
*   **Add-ons never roll back.** Fargate worker nodes never roll back.
*   **Auto Mode is out of scope** — see below.

### Decisions taken

*   **EKS Auto Mode is rejected.** Not deferred — out of scope entirely. Auto Mode rolls nodes
    itself, has no node-group step, supports `CancelUpdate`, and its node phase can run up to
    7 days, which would be a second design rather than a branch of this one. If it is ever
    wanted it needs its own brief and its own test fixtures, neither of which exist today.
*   **When eligibility cannot be determined, say so plainly.** The owner decided this explicitly.
    The UI states that it could not evaluate eligibility and why, rather than hiding the control.
    Hiding it would make the capability invisible at the moment someone most needs it.

### Design questions this section settled, and what they cost

The node group blocker is resolved by the replace-don't-downgrade approach above. What follows
are the constraints the implementation now carries, none of which need a throwaway cluster to
understand:

*   **The 7-day clock is visible for Tesserak-performed upgrades, and invisible for others.**
    An earlier version of this section said the clock had no visible source at all. That was
    wrong. It is true only that *AWS* does not publish a completion timestamp — the `Update`
    object carries `createdAt`, defined as object creation, and nothing marking when it reached
    `Successful`. Tesserak can supply the missing half itself: it polls `DescribeUpdate`, records
    the transition to `Successful` in `cluster_mutation_logs`, and the window is then computable
    as `completed_at + 7 days`.

    So the honest split is:

    | Upgrade performed by | Can Tesserak show the window? |
    | --- | --- |
    | Tesserak | **Yes** — it recorded the completion time |
    | AWS console, CLI, Terraform | No record; CloudTrail Event History is granted but retention and cost are unverified |

    What Tesserak must *not* do is print a deadline it cannot support. For an upgrade it did not
    perform, it offers the control and states the rule, rather than inventing a date.
*   **`ListUpdates` retention is undocumented**, so "never upgraded" and "upgraded outside
    retention" cannot be separated. The owner's decision to *say so plainly* when eligibility is
    unknown covers this, and is the reason that decision matters.
*   **Whether `UNKNOWN` insight status blocks a rollback.** The user guide says ERROR and UNKNOWN
    block; the AWS launch blog says PASSING, WARNING and UNKNOWN do not. Assume it blocks and give
    the UI a distinct "could not evaluate" state.
*   **No eligible cluster exists to test against** — producing one requires a mutating call, so
    the rollback path cannot be verified read-only before the first real upgrade.

---

## 4. Audit trail

Access-entry mutations are recorded in `cluster_access_audit_logs` with actor, cluster, action
and outcome. The change most likely to take a workload down has no record.

One append-only row per mutation, written **before** the AWS call, carrying actor, cluster,
region, from version, to version and the AWS update id. For attribution and audit — **not** as
the rollback gate. AWS holds the version and publishes the eligibility.

---

## 5. Verification status

Verified against the live API and AWS documentation on 2026-12-12: the `includeAll` counts
above; that `ListUpdates` returns `updateIds: []` for both clusters in the development account;
that `ListInsights` returns seven `UPGRADE_READINESS` entries, all PASSING, including add-on
compatibility with the next version; the connector policy grants listed above; and the shape of
`UpdateClusterVersionRequest`, which carries `clientRequestToken`, `force`, `name`,
`rollbackConfig` and `version`.

**Not verified, and recorded as open:** ~~node group rollback behaviour end to end~~ — verified
2026-12-15 and again through the product on 2026-12-16; whether the Health API is reachable
without Business support (out of scope, noted only so nobody re-derives it).

This section is about what was verified **while designing**. What is verified about the
**implementation** is in section 6, and the two are not the same question — a design fact
confirmed against the live API says nothing about whether the code that implements it works.

The bundled botocore EKS model is stale in at least two places — `ClusterVersionStatus` casing
and the type of `Update.params`. Do not treat it as a source of truth for values.

---

## 6. Implementation and verification state

All three sections are implemented. What remains is verification, and it cannot be done by
reading.

| Section | Implementation | Verification |
| --- | --- | --- |
| 1 — Support-period column | Built | Stubbed tests; the `/support` route answered live |
| 2 — Upgrade (control plane, node groups, add-ons) | Built | **Live, both directions** |
| 3 — Rollback (plan and execution) | Built | **Live, both directions** |

**Every test in the suite runs against a stubbed AWS boundary.** The live runs recorded below sit
alongside the suite, not inside it — which is why four defects found by clicking through the
product on 2026-12-16 were invisible to 200+ green tests. The stub boundary is still the place
regressions get caught; it is simply not the place truth gets established.

The sentence that used to stand here — *"Nothing in this feature has executed a mutation against a
real cluster"* — was true when written and stopped being true on 2026-12-12. It was left in place
for four days after the first live upgrade and three more after the rollback, because each edit
that closed one claim left the next one standing.

### Settled by the first live upgrade, 2026-12-12

One real upgrade was run: **`tesserak`, control plane 1.36 → 1.37**, in us-east-1, started
18:30:23 UTC and `Successful` by 18:36:59 — about six and a half minutes, zero errors, cluster
back to `ACTIVE`. `replit-migration-eks` was deliberately left untouched. This section records
what that proved, because none of it could have been learned from a stub.

*   **`UpgradeClusterVersion` with a plain version is accepted and works.** The upgrade is not
    hypothetical any more.
*   **`Update.type` is `"VersionUpdate"`.** Confirmed from the live update object. There is no
    `"VersionUpgrade"` member, which is what the code matched and what the fixture asserted.
*   **`Update.params` is `[{"type":"Version","value":"1.37"},{"type":"PlatformVersion","value":"eks.9"}]`.**
    The shape claimed by the rollback guide is real, which is what Alternative 9 was decided on.
*   **`Update.createdAt` is a datetime**, serialised as `"2026-12-12T18:30:23.832000+00:00"`. This
    is the fact that exposed the swallowed-`TypeError` bug recorded in the changelog — the code was
    calling `float()` on it.
*   **Node groups do not follow the control plane.** `tesserak-ng` stayed on 1.36 while the control
    plane moved to 1.37, and the plan correctly reported `nodeGroupsToReplace: []` because 1.36 was
    already the rollback target.
*   **`upgradeAvailable` goes false at the region's latest**, and the plan returns no steps.

Still unsettled by this run, and still requiring a case this one did not cover: whether a rollback
is actually accepted (the plan now reports eligible, but no rollback was executed), whether
`UpdateNodegroupVersion` accepts a downgrade, the launch-template detection false-positive risk,
and the `UNKNOWN`-insight tiebreak.

### What the node group upgrade proved, on the same cluster

`tesserak-ng` 1.36 → 1.37 was then started directly against the endpoint, because the plan would
not offer it — see the gating bug below. It ran about fifty minutes and **failed**:

```
PodEvictionFailure — Reached max retries while trying to evict pods
from nodes in node group tesserak-ng   (ip-10-42-1-49.ec2.internal)
```

The node group reverted to `ACTIVE` on 1.36. The cluster was left with the control plane on 1.37
and the node group on 1.36, which AWS treats as healthy — kubelet may lag the API server — while
`aws-ebs-csi-driver` stayed `DEGRADED` with `InsufficientNumberOfReplicas` for the whole rollout.

Four things follow, and none were reachable from a stub:

*   **`UpdateNodegroupVersion` can fail, and fails cleanly.** The group returns to `ACTIVE` on the
    old version rather than half-migrating. Since AWS forbids downgrading a node group, a failed
    update is recoverable only by retrying or replacing.
*   **The cluster is left in a mixed-version state the product does not mention.** The plan reports
    "already on the latest supported version" with no steps, so nothing tells the operator a node
    group is behind or that its upgrade failed.
*   **A failed update was invisible.** Both update-history tables rendered status, type and time
    and dropped the `errors` AWS returns. Fixed — see the changelog. This is the clearest case in
    the whole feature of a defect that only a real failure could expose.
*   **The upgrade plan's early return is a real blocker, not a cosmetic one.** Once the control
    plane reaches the newest version, `main.py:3418` returns before deriving node group and
    add-on steps, and both Fleet and cluster-page buttons are gated on the control plane being
    behind. The result is that after any successful control-plane upgrade there is no UI path to
    upgrade node groups or add-ons — the normal end state of this feature's own happy path. The
    plan's reason is true of the control plane and false of the cluster. **Fixed 2026-12-14** —
    and the fix was confirmed against this same cluster, which is the case that motivated it:
    `GET /clusters/tesserak/upgrade-plan` now returns `currentVersion` 1.37, `latestVersion` 1.37,
    **no control-plane step**, and `upgradeAvailable: true` with `tesserak-ng` 1.36 → 1.37 plus
    `coredns` and `kube-proxy` add-on steps. It returned zero steps before.

### Settled by the full cycle through the product, 2026-12-16

The first complete run: **`tesserak`, 1.36 → 1.37 → 1.36**, driven entirely through the deployed
UI at `app.technophilesworld.com` rather than against the endpoints directly. Every step went via
a button an operator would press.

| Step | From → To | Outcome |
| --- | --- | --- |
| Control plane | 1.36 → 1.37 | update `8e526c90`, `VersionUpdate`, Successful, ~6 min |
| `tesserak-ng` | 1.36 → 1.37 | release `1.37.3-20261210`, ACTIVE, ~8 min, empty health |
| `kube-proxy` | `v1.36.0-eksbuild.74` → `v1.37.0-eksbuild.48` | ACTIVE, ~11 s |
| `vpc-cni` | `v1.23.3-eksbuild.3` → `v1.23.4-eksbuild.1` | ACTIVE, ~23 s |
| `kube-proxy` | `v1.37.0-eksbuild.48` → `v1.36.0-eksbuild.74` | ACTIVE — the add-on move the refusal asks for |
| `tesserak-ng` | 1.37 → 1.36 | release `1.36.7-20261210`, ACTIVE, ~5 min 45 s |
| Control plane | 1.37 → 1.36 | update `c2ad74e8`, `VersionRollback`, Successful |

All seven are `Successful` in CloudTrail under the connector role
`tesserak-us-con-aws-npd-0003113`, with no unaccounted update records on the cluster.

**What this closed:**

*   **`UpdateClusterVersion` accepts a lower version.** `c2ad74e8` carries `UpdateType:
    VersionRollback`. The rollback had never been executed before; it now has, twice — 2026-12-15
    and again here.
*   **An empty `rollbackConfig` is accepted.** CloudTrail records the rollback's request
    parameters as `{"clientRequestToken": …, "name": "tesserak", "rollbackConfig": {}, "version":
    "1.36"}` and the call succeeded. That was listed under *Known gaps* as a semantic check the
    stale bundled model could not rule out. It is ruled out: AWS took the empty object and
    completed the rollback, so AWS's own timeout default applies.
*   **The node group success path.** The only prior live node group run failed with
    `PodEvictionFailure`. Two have now succeeded, in both directions, with no eviction failure —
    consistent with the IRSA fix having removed the CSI/PDB drain deadlock rather than merely
    coinciding with it.
*   **`UpdateAddon` works, in both directions.** Three calls today, all through the connector
    role, all `Successful`.
*   **The catalog reads work through a real connector role.** `DescribeClusterVersions` (12 calls
    today) and `DescribeCluster` (21) were made by the connector role, not by personal
    credentials. The plan's targets were correct in both directions as a result.
*   **An all-clear rollback-readiness window is a set, not an empty list.** Five
    `ROLLBACK_READINESS` insights — kubelet, kube-proxy, add-on version, API usage and cluster
    health — all at the rollback target and all `PASSING`. The debt entry asking whether
    "no rollback problems" could be told apart from "no rollback data" is answered: it can.

**What it exposed.** Four defects, none reachable from a stub, all recorded in `CHANGELOG.md`
under 2026-12-16. The one worth carrying forward is structural: **the test suite never renders
the configuration the product uses.** `ClusterUpgradeDialog.test.tsx` hardcodes `open: true` and
never passes `onStarted`, so every progress-and-polling test ran against a dialog that nothing
ever closed — while the real `ClusterDetails.tsx` closed it from the same handler that recorded
the result, making the progress view and its poll unreachable. The suite was green against a
wiring that does not exist. That is the same stub-versus-reality divergence recorded for 2026-12-12,
recurred three days later in the same feature.

**One observation, not yet interpreted.** After the rollback, AWS's `UPGRADE_READINESS` insights
evaluate **1.38**, two of them `WARNING` (kubelet skew, kube-proxy skew) — yet the region catalog
tops out at **1.37** and does not list 1.38 at all. Whether that changes what the plan offers next
has not been checked, and the two facts should not be reconciled by assumption.

### What a live test must settle

These cannot be resolved from documentation, because for each one the sources either contradict
each other or are silent. As of 2026-12-16 **six of the eight are closed.** The two that remain
are marked, and neither is a question about whether a call works.

*   ~~**Does `UpdateClusterVersion` accept a lower version with `rollbackConfig`?**~~ **Closed
    2026-12-16.** Update `c2ad74e8`, `UpdateType: VersionRollback`, Successful. An earlier one,
    `0756f8e6`, did the same on 2026-12-15. CloudTrail carries the request with
    `rollbackConfig: {}`, which also settles the empty-`rollbackConfig` gap below.
*   ~~**Does `UpdateNodegroupVersion` accept a version downgrade?**~~ **Closed 2026-12-15.** The
    API reference is wrong; the user guides are right. Confirmed twice, the second time through
    the product. Still open: whether it works outside the 7-day window, or further back than one
    minor version — only the N-1, inside-window case has been run.
*   ~~**Does the `include_all` catalog read behave the same through a real connector role?**~~
    **Closed 2026-12-16, for the reads the product actually makes.** CloudTrail shows
    `DescribeClusterVersions` (12 calls) and `DescribeCluster` (21) made by
    `tesserak-us-con-aws-npd-0003113` today, and the plan's targets were right in both directions.
    **`ListInsights` was never called by the connector role at all — zero of six events.** That is
    not a failure: the code derives readiness locally and the known gap below still stands. The
    grant exists and goes unused.
*   **Does `_inflight_update_message` read real `list_updates` output as expected?** Still open.
    The command was confirmed to return real update IDs, but the guard was never exercised against
    a genuinely concurrent mutation, which is the only case it exists for.
*   **Does launch-template detection match what a real node group reports?** Still open, and
    **not testable on this cluster**: `tesserak-ng` reports `launchTemplate: null` and
    `AL2023_x86_64_STANDARD`. It needs a group built from a launch template. A false positive
    here silently disables working nodes, so this is the one open item with real blast radius.
*   ~~**Do the polling interval and terminal-state handling match real update statuses?**~~
    **Closed for the statuses observed.** `Successful` (mixed case — the code upper-cases before
    comparing) on both `VersionUpdate` and `VersionRollback`; `UPDATING` → `ACTIVE` on the node
    group and the add-ons. `FAILED` and `CANCELLED` were not produced by this run; the only
    failure this feature has ever produced is the 2026-12-12 `PodEvictionFailure`.
*   ~~**Does `UpdateAddon` succeed on a real cluster?**~~ **Closed 2026-12-16** — three calls, all
    through the connector role, in both directions. It had **no live run at all** until then, and
    was absent from this list until 2026-12-14, which was the more serious finding: the doc tracked
    two of the three steps it ships and never listed the third. **Two things about it are still
    unverified**, and the first is the one that matters. Whether `PRESERVE` keeps a customer's
    edited `configurationValues` or silently resets them to AWS defaults is *the difference between
    an update and an overwrite*, and no run has inspected an add-on's configuration across an
    update. Whether an add-on can be moved while its control plane hop is still in flight was not
    tested either — every step here was sequenced. The third, what `resolveConflicts` does when no
    compatible target exists, is now refused client-side and still only checked against a fake.
*   ~~**Does the node group upgrade succeed?**~~ **Closed 2026-12-16**, including what a successful
    one looks like in the update history. 1.36 → 1.37 in about eight minutes, release
    `1.37.3-20261210`, ACTIVE with empty health, and back down to `1.36.7-20261210` in about five
    minutes forty-five. **No `PodEvictionFailure`**, where the 2026-12-12 run had one for its
    whole fifty minutes — the difference being the IRSA fix, which took
    `aws-ebs-csi-driver` out of `DEGRADED` and its PodDisruptionBudget back to
    `disruptionsAllowed: 1`. Two successes since, zero failures, is consistent with that having
    been the cause rather than a coincidence.

### Verification debt carried out of the design pass

Sixteen items were flagged during the pass; the load-bearing ones beyond those above:

*   Does `UNKNOWN` insight status block a rollback? The user guide says ERROR and UNKNOWN block;
    the AWS launch blog says PASSING, WARNING and UNKNOWN do not. No tiebreak exists. The code
    assumes it blocks.
*   What is the `rollbackConfig.timeoutMinutes` default — 720 minutes or 7 days? The sources
    differ by a factor of 14. No longer asked: the implementation sends no value at all, so AWS's
    own default applies. See the known gaps below.
*   Is `ListUpdates` retention longer than the 7-day window? Undocumented, so "never upgraded"
    and "upgraded outside retention" cannot be separated.
*   ~~Is `UpdateClusterVersion` captured in CloudTrail Event History?~~ **Closed 2026-12-16: yes.**
    Five events, including both of today's, each carrying `clientRequestToken`, `name` and `version`
    — and for the rollback, `rollbackConfig: {}`. The zero-event reading in 2026-12-12 was correct
    at the time and was only ever evidence that no upgrade had run.
*   ~~Does an all-clear rollback-readiness window return an empty list or a set of PASSING items?~~
    **Closed 2026-12-16: a set.** Five `ROLLBACK_READINESS` insights at the rollback target, all
    `PASSING`. Tesserak can distinguish "no rollback problems" from "no rollback data".
*   Does `UNKNOWN` insight status block a rollback — still open. Nothing observed has produced
    `UNKNOWN`; what 2026-12-16 produced instead was **`WARNING`**, on two `UPGRADE_READINESS`
    insights after the rollback. The contradiction between the user guide and the launch blog is
    therefore still unresolved, and the code still assumes the guide.

### Known gaps, deliberately open

*   **What AWS's rollback timeout default actually is.** This was `{"timeoutMinutes": 30}` until
    2026-12-12 and is now `rollbackConfig={}`. The 30 was indefensible: this same section recorded
    the sources disagreeing between 720 minutes and 7 days, and 30 matched neither. It survived
    this long because "unverified, so leave it" was treated as the cautious option — but the field
    is **optional**, `RollbackConfig` has no required members, so the real choice was never
    30-versus-120. It was a number with no source behind it versus no number at all, and AWS's own
    default cannot violate AWS's own minimum.
    **The residual unknown closed 2026-12-16.** An *empty* `rollbackConfig` is structurally valid
    per the model, but the bundled EKS model is already known to be stale in two other places, so
    a semantic check the model does not describe could not be ruled out from documentation. The
    live test settled it the first way: CloudTrail records the rollback sent `rollbackConfig: {}`
    and AWS completed it. The default is AWS's, it was accepted, and nothing in Tesserak needs to
    supply a number.
*   **No `UPGRADE_READINESS` insight reading.** The plan derives readiness locally instead of
    reading AWS's own check, which the connector is already permitted to make. **Corroborated
    2026-12-16**: of six `ListInsights` events in CloudTrail that day, **none** was made by the
    connector role. The grant is present and unused, so this is a decision still standing rather
    than a permission that turned out to be missing.
*   **The concurrency guard is per-process.** A multi-worker deployment needs a shared lock;
    two workers can each claim the same slot.
*   **The `cluster_states` "Needs Sync" drift is explained, not fixed.** Writing the target
    version into local state during an upgrade would claim a version the cluster does not have
    yet, so the UI names the cause instead.
*   **Extended-support billing is disclosed at rollback and at creation, but not surfaced as a
    fleet-wide cost view.** A customer with ten clusters in extended support has ten separate
    disclosures and no aggregate.

### Surfaces added after the first commit

Two requests arrived after this design was implemented and committed, and both are
recorded here so the document stays a record of what ships rather than only of what
was planned.

**The cluster workspace carries the support chip and the upgrade button.** The design
placed the column on `/clusters` and the button on the Fleet page only. The cluster's
own page — `/clusters/{name}` — now shows both, in the *Cluster Health & Version* card.

That needed a read the workspace did not have. `GET /clusters/{name}/support` returns
one cluster's support window, taking `account_id` and `region` like its sibling routes.
It is a separate route rather than a field on the Kubernetes summary because the summary
lives in `cluster_explorer.py`, which cannot import the catalog fetcher in `main.py`
without an import cycle — the same constraint that rejected the fleet-summary payload in
the alternatives above. Re-deriving the six-state partition in the browser was rejected
for the same reason it was rejected there.

Two things the design did not anticipate, both worth recording:

*   `_classify_support` had to be lifted out of `_list_clusters_sync`'s closure to module
    level so the list and the endpoint share one implementation. Had the endpoint grown
    its own mapping, the chip would have read differently on two pages for one cluster.
*   The upgrade comparison must use the **control plane** version from AWS, not the
    summary's `version`. That field is the collector's kubelet gitVersion, which lags the
    control plane for a while after every upgrade. Comparing against it offers an upgrade
    to a version the cluster is already running. The Fleet table still compares against
    `s?.version || cluster.version`, so it carries the same weakness — open, not fixed
    here, and the reason the new surface reads from AWS instead.

**The standard tier is labelled "Standard", not "Supported".** The chip beside it reads
"Extended", so the pair did not name two tiers of one thing: a reader could not tell from
the chip which tier a cluster was in, only from hovering, where the tooltip already said
"Standard support until …". This is a presentation fix to section 1, not a change to the
classification — the backend state was always `standard`.

### What is left before this is closed out

The header now reads `Verified: Yes` for every mutation the feature performs, because each has
run against a live cluster and been recorded above. That is a narrower claim than "nothing here is
unverified", and the difference is these four:

1.  **What `resolveConflicts: PRESERVE` preserves.** `_upgrade_addon_sync` now explicitly carries
    forward any non-empty `addon["configurationValues"]` returned by `describe_addon` when
    `resolveConflicts=PRESERVE` (omitted when absent or on `OVERWRITE`), closing the omitted-field
    reset risk at the API level (2026-12-17, unit-tested in `test_cluster_upgrade.py`). A live
    `describe-addon` before/after check on a cluster with edited `configurationValues` is still
    worth running once to confirm end-to-end against AWS.
2.  **Launch-template node groups.** Untestable on `tesserak` — `launchTemplate: null`. Needs a
    group built from a template, and a false positive here disables working nodes.
3.  **The concurrency guard against a real second caller.** Never exercised; both mutations in
    every run were sequenced.
4.  **The `UNKNOWN` insight tiebreak.** Unresolved between two AWS sources, and no run has
    produced an `UNKNOWN`.

None of the four is a question about whether a call works. All four are reachable without another
full upgrade — item 1 needs one add-on update on a cluster with edited configuration, item 3 needs
two overlapping requests, and items 2 and 4 need a launch-template group and patience respectively.

The rollback panel's **stale plan** defect was **fixed 2026-12-17**: `_rollback_plan_sync` now
exposes `nodeGroupsInProgress` and `AddonDowngrade.inProgress` from AWS status fields, and
`RollbackPanel` tracks started moves, disables their buttons as `(in progress)` instead of doing
an immediate stale refetch, and silently polls `GET .../rollback-plan` every 5 seconds until AWS
settles. Verified live on `app.technophilesworld.com` against `tesserak` (`Move “kube-proxy”
v1.36.0-eksbuild.74 → v1.35.3-eksbuild.78`, `200 OK`, ~20s automatic settle to `eligible: true`),
alongside a control-plane round-trip (`77a5d7e9` `1.36 → 1.37`, `d8def8a8` `1.37 → 1.36`). Clicking
through that run also exposed a duplicate-`Cancel` collision in `RollbackPanel` (the inner `Cancel`
returned to the upgrade screen while the outer footer `Cancel` sat disabled beneath it); fixed
the same day by relabelling the inner button `Back` and keeping the single outer footer `Cancel`
enabled. Deployed and verified live on `app.technophilesworld.com` against `tesserak` on 2026-12-18
alongside the live-version add-on plan alignment (`GET .../upgrade-plan` offered only
`1.36`-compatible add-on updates with no premature `1.37` `kube-proxy` step, rendered the post-hop
caption `"Add-on updates for 1.37 will appear after the control plane upgrade finishes."`, and
showed 1 enabled `Back` + 1 enabled `Cancel` in the rollback panel).

---

## 7. Test coverage

`backend/test_eks_support.py` — 47 tests covering all six states, the 30-day boundary,
aware/naive/ISO-string/epoch clock inputs, the degraded and absent catalog paths, the
domain-to-wire severity mapping, `parse_version`, and the catalog fetcher through a stubbed
paginator: that `include_all` reaches the wire, that the default path does not pass it, that
`UNSUPPORTED` rows survive only in the wide mode, that `latest` is stable across both, and that
both failure paths set `degraded`.

`backend/test_cluster_upgrade.py` — 144 tests covering the upgrade plan, the one-hop target,
live control-plane add-on evaluation and post-hop omission, the write guards, the node group and
add-on endpoints, `PRESERVE` `configurationValues` forwarding, in-progress rollback detection, the
concurrency guards, the rollback plan and execution, and the wire contract that keeps fields the UI
depends on from being silently dropped.

Frontend — `ClusterUpgradeDialog.test.tsx` (55) covers the plan target, the posted body,
post-hop add-on notice visibility, polling to a terminal state, rollback-plan `(in progress)`
polling, `Back` vs single-`Cancel` navigation, eligibility refusals, the extended-support cost
warning and the node-group confirmation gate. `ClusterEnvironmentBilling.test.tsx` (6) covers the
create-flow disclosure. `CapacityVersion.test.ts` (10) covers the version comparator against both
input shapes. `SupportChip.test.tsx` (9) covers every backend state's label and pins the standard
tier to "Standard". `ClusterSupportPanel.test.tsx` (9) covers the workspace chip and upgrade
button, including that a failed support lookup leaves the panel usable and that the comparison
reads the control plane rather than the kubelet. `OverviewAndClusters.test.tsx` covers the list
render. Full frontend suite: 17 suites, 232 tests.

**A count is not coverage, and this feature has now proved that twice.** The second instance is
the one to remember: `ClusterUpgradeDialog.test.tsx` had a passing test for the progress view and
a passing test for the poll, and both ran against a component whose `open` prop was hardcoded
`true` and whose `onStarted` was never supplied. The real caller passes an `onStarted` that sets
`open` to false, which made the progress view and its poll unreachable in the product. Every test
was green against a wiring that does not exist. Four defects went unfound because of it, and they
were found by clicking through the deployed UI instead.

The rule that follows: **a component test must be able to fail for the reason the product fails.**
Where a test fixes a prop to a convenient value, it should say so, and the value should be the one
the real caller passes.

One test-quality note worth keeping. The first version of the control-plane-versus-kubelet
test used a summary version of `v1.36.2-eks-…` against a catalog newest of `1.36`. Both
sources return "no button" for that input, so the test passed whichever source the code
read and proved nothing. It now uses a kubelet at `v1.35.4-eks-…` with the control plane at
`1.36`, the shape that actually distinguishes them — verified by reverting the fix and
watching it fail. The same trap applies to any assertion of the form "the button is absent":
it has to wait for the catalog lookup to settle first, or it passes because the fetch had
not resolved.

`npx tsc --noEmit` is clean across the frontend.

### What a pre-live-test review found, and why it matters more than the counts

A review run before the first commit hunted one thing: **places where the code and its fakes
agree on something AWS does not do.** It found five. None of them were visible to a test suite
that runs entirely against stubs, and four of the five would have failed in ways that looked
like something else:

| Defect | Why no test caught it | What it broke |
| --- | --- | --- |
| `describe_update(clusterName=…)` — the real member is `name` | Every fake takes `**kwargs`, so it cannot fail on an invented parameter name | The in-flight guard always returned `None`; the status poll 400'd forever, and the dialog's empty `catch {}` hid it |
| `UpdateType` matched on `"VersionUpgrade"`; the enum says `"VersionUpdate"` | The **fixture used the same wrong string**, so code and test were wrong together | The 7-day rollback window was never enforced from AWS data |
| Add-on guard read `compatibleAt`, which `Compatibility` does not have; `defaultVersion` is a Boolean | The fake returned a shape the test authored | Accepted incompatible add-on versions, and could reject valid ones |
| `compareVersions` parsed `v1.33.13-eks-…`, where `parseInt("v1")` is `NaN → 0` | No test fed it a gitVersion | Every cluster looked older than every catalog version, so the button offered a **downgrade** as an upgrade |
| Rollback audit lookup filtered on `cluster_name` only | Single-tenant test data | Cross-tenant read: one org's plan could anchor on another's upgrade |

Two lessons are recorded rather than fixed. First, **a fake that takes `**kwargs` cannot check a
parameter contract**, so `WireContractTests` now includes a `_ModelStrictEks` fake that reads
accepted member names out of the bundled botocore service model and raises on anything outside
them — the check the other fakes structurally cannot make. Each regression test was verified by
reverting its fix and confirming the test fails. Second, **a fixture encodes a belief about the
API just as the code does**; the `VersionUpgrade` fixture is why 78 tests passed against a string
AWS never returns.

The review raised a sixth item about `rollbackConfig.timeoutMinutes` being sent as `30` against a
reported minimum of `120`. It was initially left unfixed on the grounds that the value could not be
verified, which was the wrong call and is recorded here as a mistake rather than smoothed over:
`RollbackConfig` has **no required members**, so the choice was never between two numbers. Sending
nothing lets AWS apply its default, which cannot violate AWS's own minimum. The call now sends
`rollbackConfig={}` — the object still has to be present, because it is what marks the request as a
rollback rather than a plain version change. `test_the_rollback_sends_no_timeout_of_its_own` pins
this, and a second test fails if `RollbackConfig` ever gains a required member, which is the
condition that would make the empty config invalid.

---

## [Unreleased]

### 2026-12-18 — Live-version add-on upgrade plan alignment

*   **Backend (`backend/main.py`, `_upgrade_plan_sync`):** Changed `addon_cluster_version = current if control_plane_current else target` to `addon_cluster_version = current` so add-on steps are always evaluated against the cluster's live control-plane version (`current`), matching `_upgrade_addon_sync`. Previously, when a control-plane hop was pending, `_upgrade_plan_sync` previewed add-on builds compatible with `target` while clicking **Update** (`ClusterUpgradeDialog.upgradeAddon` posting `{ addonName: step.name }`) resolved against `current`, which could advertise builds that cannot yet be installed or trigger a `409`. Add-ons already at the newest build compatible with `current` are now omitted until the control plane reaches `target`.
*   **Frontend (`frontend/src/components/ClusterWorkspace/ClusterUpgradeDialog.tsx`):** When `hasControlPlaneWork` is true, renders a `<Typography variant="caption" color="text.secondary">` notice beneath the step list: `Add-on updates for {controlPlane?.targetVersion || plan.latestVersion} will appear after the control plane upgrade finishes.` (hidden once the control plane is current).
*   **Tests:**
    *   `backend/test_cluster_upgrade.py` (`PostControlPlaneUpgradeTests`, 144 tests total): updated/renamed `test_the_addon_is_evaluated_against_the_live_control_plane_version` and added `test_an_addon_already_newest_for_live_version_is_omitted_until_control_plane_hops`.
    *   `frontend/src/components/ClusterWorkspace/ClusterUpgradeDialog.test.tsx` (55 tests total): added `shows post-hop add-on notice only when control plane work is present`.

---

## Appendix: alternatives considered

Twenty-three alternatives were weighed during ideation. The eleven below are the ones a future
reader is likely to ask about; the rest were scaffolding for decisions recorded above and are
not reproduced here.

**The AWS Health API, or EventBridge, as the source of the support-period dates.** Rejected. It
is gated on a paid support plan rather than on IAM, so an account without Business Support+
receives `SubscriptionRequiredException` and the column goes blank for exactly the customers who
need it. `DescribeClusterVersions` already returns both dates through a fetcher running in
production at four call sites, and the create wizard already renders them; a second source means
two answers to reconcile. *Caveat carried forward: the `SubscriptionRequiredException` behaviour
is task-supplied. Nothing in this work verified it against a live account.*

**A job table plus a poller that drives the sequence server-side.** Rejected. There is no queue,
no worker and no scheduler in this codebase, and the app runs as a single uvicorn worker. A job
table needs a reconciler with a named owner to move rows out of `in_progress`, and building one
here is a distributed-systems problem this feature does not have.

**A fire-and-forget `asyncio` task, the way `_finalize_cluster_addons` does it.** Rejected. That
pattern's waiters are bounded, every exception is swallowed into a log line, and the task dies on
redeploy while AWS keeps mutating the cluster. A control-plane update plus N node-group rolls runs
for tens of minutes to hours, which is an order of magnitude past what the pattern was built for.

**Blocking the HTTP request and waiting, the way cluster create does.** Rejected. That is an HTTP
request no proxy or browser will hold open.

**One atomic endpoint that performs all three steps and returns one result.** Rejected. It cannot
honour the kubelet skew constraint, which requires the control plane to move before the node
groups: an atomic call either commits to all three or leaves a partially mutated cluster with no
record of which part landed.

**A read-only plan endpoint with a plan hash and 409-on-drift.** Rejected. It buys drift
protection between a plan read and a click, on a flow where the operator is standing on the page,
and AWS already rejects a target it will not honour. The machinery is more code than the risk.

**Computing the support state in the browser against the existing `GET /api/aws/eks-versions`.**
Rejected for the state, adopted for the label. Computing it client-side reaches both pages with
no backend work, but a fleet spanning accounts and regions means one connector resolution per
region per page load on a page that refreshes every 60 seconds, and it duplicates the six-state
partition and the aware/naive datetime normalisation in TypeScript. What shipped splits the
difference: the *state* arrives on `ClusterResponse` from the server, and `Capacity.tsx` does one
catalog lookup per distinct region purely to label the upgrade button.

**Relying on AWS update records alone for rollback eligibility and target.** Adopted — this one
went the other way, and is recorded because it was contested. The rollback guide's example
response shows `Update.params` carrying `{"type": "Version", "value": "1.30"}` and
`{"type": "PlatformVersion", "value": "eks.16"}`, with `type: "VersionRollback"` marking the
operation. AWS holds both the target and the eligibility, publishes readiness through
`ROLLBACK_READINESS` insights, and rejects requests it will not honour, so a version Tesserak
stores but cannot verify would only invite offering a hop AWS refuses. The Tesserak-side intent
record survives for attribution, not as the gate.

**Treating the `managedBy: Tesserak` tag as the record of Tesserak-created clusters.** Rejected as
an authority. It is applied only on the Tesserak create path, and the customer can delete it in
the AWS console — a flow this product exists to replace. Usable as a hint, never as the rollback
gate. See section 3: the eligibility rule was initially written on this assumption and was wrong,
because AWS keys rollback on whether a cluster reached its version by in-place upgrade, whatever
created it.

**Introducing a `clusters:upgrade` scope.** Excluded by the owner. Recorded because the trade-off
is genuinely arguable and could be reopened: nothing in the code forces the exclusion — no scope
allowlist exists and a typed scope string works today — while reusing `clusters:write` locks an
operator out of the single most destructive step the role can take. If the exclusion is revisited,
this is the alternative to reopen it with.

**Bulk upgrade across selected clusters.** Rejected for this increment. Neither page has a
selection surface: `ClusterTable.tsx` imports no `Checkbox` and its Actions cell holds four inline
buttons, while the Fleet table's Actions cell offers "Inspect cluster" and "Browse". *(Superseded
2026-12-13: the owner removed both Fleet buttons — the cluster name already opens the same two
pages — leaving the upgrade action alone in that cell. The argument below is unaffected: neither
cell has any selection surface.)* The Clusters
list is also single-region — `_list_clusters_sync` binds its client to `connection.region` at
`main.py:1986` — so it cannot display a cluster in a second region, let alone select one. There is
no orchestration state to fan out over. Bulk belongs with a queue, not here.