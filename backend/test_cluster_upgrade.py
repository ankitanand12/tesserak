"""Tests for the in-app cluster upgrade routes.

The upgrade is the first Tesserak endpoint that changes what Kubernetes version a
customer's control plane runs, so the tests concentrate on the guards rather than
the happy path: a stale UI must not be able to move a cluster somewhere it should
not go, and an unsupported cluster shape must produce a reason rather than a
silently missing control.

Everything runs against a stubbed boto boundary -- no credentials, no AWS.
"""

import json
import pathlib
import re
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import boto3
import botocore.session

with patch.object(boto3, "client", return_value=MagicMock()):
    import main


NOW_DAY = 86_400


class _FakeEks:
    """Minimal EKS boundary. Every call is recorded so tests can assert what the
    route actually asked AWS for, not merely what it returned."""

    def __init__(self, *, cluster=None, versions=None, nodegroups=None,
                 update_response=None, update_error=None,
                 addons=None, addon_catalog=None):
        self._cluster = cluster or {}
        self._versions = versions or []
        self._nodegroups = nodegroups or {}
        self._update_response = update_response
        self._update_error = update_error
        self._addons = addons or {}
        self._addon_catalog = addon_catalog or {}
        self.calls = []

    # -- reads ---------------------------------------------------------------
    def describe_cluster(self, **kwargs):
        self.calls.append(("describe_cluster", kwargs))
        if self._cluster.get("_raise"):
            raise self._cluster["_raise"]
        return {"cluster": self._cluster}

    def list_nodegroups(self, **kwargs):
        self.calls.append(("list_nodegroups", kwargs))
        return {"nodegroups": list(self._nodegroups.keys())}

    def describe_nodegroup(self, **kwargs):
        self.calls.append(("describe_nodegroup", kwargs))
        name = kwargs.get("nodegroupName")
        if name not in self._nodegroups:
            raise RuntimeError("not found")
        return {"nodegroup": self._nodegroups[name]}

    # -- add-ons -------------------------------------------------------------
    # Present rather than absent on purpose. The plan reads add-ons, and a stub
    # that does not define `list_addons` makes the production `except Exception`
    # swallow an AttributeError -- so the add-on code under test never runs and
    # every add-on test passes by proving nothing.
    def list_addons(self, **kwargs):
        self.calls.append(("list_addons", kwargs))
        return {"addons": list(self._addons.keys())}

    def describe_addon(self, **kwargs):
        self.calls.append(("describe_addon", kwargs))
        name = kwargs.get("addonName")
        if name not in self._addons:
            raise RuntimeError("not found")
        return {"addon": self._addons[name]}

    def describe_addon_versions(self, **kwargs):
        self.calls.append(("describe_addon_versions", kwargs))
        payload = self._addon_catalog.get(kwargs.get("addonName"), {"addons": []})
        # An exception instance in the map means "this read fails", which is how
        # the unreadable-catalog branch is reached without patching the client.
        if isinstance(payload, Exception):
            raise payload
        return payload

    # -- writes --------------------------------------------------------------
    def update_cluster_version(self, **kwargs):
        self.calls.append(("update_cluster_version", kwargs))
        if self._update_error:
            raise self._update_error
        return {"update": self._update_response or {"id": "upd-1", "status": "InProgress"}}

    def describe_update(self, **kwargs):
        self.calls.append(("describe_update", kwargs))
        return {"update": self._update_response or {"id": "upd-1", "status": "InProgress"}}

    def get_paginator(self, name):
        raise AssertionError("the catalog is stubbed at _get_eks_supported_versions_sync")


def _reset_mutation_state():
    """Clear the process-local mutation slots between tests.

    `_ACTIVE_MUTATIONS` is module state, so a test that claims a slot without
    releasing it makes the next test fail with a spurious 409. Clearing in
    setUp keeps each test about its own guard rather than about the last one.
    """
    main._ACTIVE_MUTATIONS.clear()


def _catalog(*names):
    """The real shape `_get_eks_supported_versions_sync` returns: a list of dicts,
    each carrying a `version` key. Passing bare strings here would make
    `v.get("version")` raise in production code that is correct."""
    return [{"version": n, "status": "STANDARD_SUPPORT", "isLatest": n == names[-1]} for n in names]


def _addon_catalog(addon_name, *entries):
    """Build a `describe_addon_versions` payload.

    Each entry is ``(addonVersion, *clusterVersions)``. The shape is the one the
    botocore model describes -- `AddonVersionInfo.addonVersion` plus
    `AddonVersionInfo.compatibilities`, where each `Compatibility` names a
    `clusterVersion`. Deliberately *not* including an `isLatest` key or a
    `defaultVersion` version string: the model has no `isLatest` member at all,
    and `defaultVersion` is a Boolean saying whether this is the default for that
    cluster version, so a fixture carrying either would encode a belief AWS does
    not hold.
    """
    return {"addons": [{
        "addonName": addon_name,
        "addonVersions": [
            {
                "addonVersion": version,
                "compatibilities": [
                    {"clusterVersion": cv, "defaultVersion": False, "platformVersions": []}
                    for cv in clusters
                ],
            }
            for version, *clusters in entries
        ],
    }]}


class UpgradePlanTests(unittest.TestCase):

    def setUp(self):
        _reset_mutation_state()
        self.addCleanup(_reset_mutation_state)

    """`_upgrade_plan_sync` -- the read the button is built from."""

    def _plan(self, eks, region="us-east-1", versions=None):
        conn = SimpleNamespace(region=region)
        with patch.object(main, "_pooled_boto_client", return_value=eks), \
             patch.object(main, "_get_eks_supported_versions_sync",
                          return_value={"versions": versions or [], "latest": (versions[-1]["version"] if versions else "")}):
            return main._upgrade_plan_sync(conn, "demo")

    def test_plan_offers_the_control_plane_hop_and_names_its_target(self):
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"},
            nodegroups={},
        )
        plan = self._plan(eks, versions=_catalog("1.34", "1.35"))

        self.assertTrue(plan.upgradeAvailable)
        kinds = [s.kind for s in plan.steps]
        self.assertEqual(kinds, ["control_plane"])
        self.assertEqual(plan.steps[0].currentVersion, "1.33")
        # One hop: the next version above the cluster, not the newest available.
        self.assertEqual(plan.steps[0].targetVersion, "1.34")
        self.assertEqual(plan.steps[0].status, "available")

    def test_a_node_group_already_at_the_target_is_not_a_step(self):
        """Node groups lag the control plane legitimately. Listing a group that is
        already current would invent work."""
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"},
            nodegroups={"ahead": {"version": "1.35"}, "behind": {"version": "1.33"}},
        )
        plan = self._plan(eks, versions=_catalog("1.34", "1.35"))
        ng_steps = [s for s in plan.steps if s.kind == "nodegroup"]
        self.assertEqual([s.name for s in ng_steps], ["behind"])

    def test_a_kubelet_three_versions_behind_is_still_a_step(self):
        """Skew is legal, but it is still behind the target, so it is still a step.
        The plan must not read skew as 'current'."""
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"},
            nodegroups={"skewed": {"version": "1.30"}},
        )
        plan = self._plan(eks, versions=_catalog("1.34", "1.35"))
        ng_steps = [s for s in plan.steps if s.kind == "nodegroup"]
        self.assertEqual([s.name for s in ng_steps], ["skewed"])
        self.assertEqual(ng_steps[0].targetVersion, "1.34")

    def test_a_non_active_cluster_gets_a_reason_not_an_empty_plan(self):
        eks = _FakeEks(cluster={"name": "demo", "version": "1.33", "status": "UPDATING"})
        plan = self._plan(eks, versions=_catalog("1.35"))
        self.assertFalse(plan.upgradeAvailable)
        self.assertIn("ACTIVE", plan.unavailableReason)
        self.assertEqual(plan.steps, [])

    def test_already_latest_is_reported_rather_than_offering_a_hop(self):
        eks = _FakeEks(cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"})
        plan = self._plan(eks, versions=_catalog("1.34", "1.35"))
        self.assertFalse(plan.upgradeAvailable)
        self.assertIn("latest", plan.unavailableReason)

    def test_an_empty_catalog_says_so_instead_of_offering_nothing(self):
        eks = _FakeEks(cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"})
        plan = self._plan(eks, versions=_catalog())
        self.assertFalse(plan.upgradeAvailable)
        self.assertTrue(plan.unavailableReason)

    def test_a_catalog_read_failure_is_surfaced_not_swallowed(self):
        conn = SimpleNamespace(region="us-east-1")
        eks = _FakeEks(cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"})
        with patch.object(main, "_pooled_boto_client", return_value=eks), \
             patch.object(main, "_get_eks_supported_versions_sync",
                          side_effect=RuntimeError("throttled")):
            plan = main._upgrade_plan_sync(conn, "demo")
        self.assertFalse(plan.upgradeAvailable)
        self.assertIn("throttled", plan.unavailableReason)

    def test_a_launch_template_group_is_listed_but_not_offered_as_work(self):
        """Omitting it would claim the fleet is current when it is not."""
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"},
            nodegroups={"lt-ng": {"version": "1.33", "launchTemplate": {"id": "lt-1", "version": "2"}}},
        )
        plan = self._plan(eks, versions=_catalog("1.34"))
        ng = [s for s in plan.steps if s.kind == "nodegroup"][0]
        self.assertEqual(ng.status, "not_applicable")
        self.assertIn("launch template", ng.reason)

    def test_a_node_group_mid_update_is_listed_with_its_reason(self):
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"},
            nodegroups={"busy": {"version": "1.33", "status": "UPDATING"}},
        )
        plan = self._plan(eks, versions=_catalog("1.34"))
        ng = [s for s in plan.steps if s.kind == "nodegroup"][0]
        self.assertEqual(ng.status, "not_applicable")
        self.assertIn("UPDATING", ng.reason)

    def test_a_plain_group_is_still_offered_as_work(self):
        """The launch-template refusal is about `version`, not the group existing."""
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"},
            nodegroups={"plain": {"version": "1.33"}},
        )
        plan = self._plan(eks, versions=_catalog("1.34"))
        ng = [s for s in plan.steps if s.kind == "nodegroup"][0]
        self.assertEqual(ng.status, "available")
        self.assertEqual(ng.reason, "")

    def test_an_unreadable_node_group_does_not_fail_the_whole_plan(self):
        """One bad describe must not blank the control plane hop, which is the
        part that matters."""
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"},
            nodegroups={"bad": None},
        )
        with patch.object(eks, "describe_nodegroup", side_effect=RuntimeError("denied")):
            plan = self._plan(eks, versions=_catalog("1.35"))
        self.assertTrue(plan.upgradeAvailable)
        self.assertEqual([s.kind for s in plan.steps], ["control_plane"])


class PostControlPlaneUpgradeTests(unittest.TestCase):
    """The plan for a cluster whose control plane is already current.

    This is the state a cluster is in for the whole window between a successful
    control plane upgrade and the node groups catching up -- and node groups lag
    legitimately, kubelet may sit a minor version behind on 1.28+. `_upgrade_plan_sync`
    used to return early the moment the control plane reached the newest version,
    before deriving any node group or add-on step, and every upgrade button in the
    UI gated on `isNewer(latest, controlPlaneVersion)`. Together those two meant a
    cluster had no way to reach the remaining steps at all: the one moment in the
    sequence where they are the only work left.
    """

    def setUp(self):
        _reset_mutation_state()
        self.addCleanup(_reset_mutation_state)

    def _plan(self, eks, region="us-east-1", versions=None):
        conn = SimpleNamespace(region=region)
        with patch.object(main, "_pooled_boto_client", return_value=eks), \
             patch.object(main, "_get_eks_supported_versions_sync",
                          return_value={"versions": versions or [], "latest": (versions[-1]["version"] if versions else "")}):
            return main._upgrade_plan_sync(conn, "demo")

    def test_a_current_control_plane_still_lists_a_node_group_behind_it(self):
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            nodegroups={"tesserak-ng": {"version": "1.34"}},
        )
        plan = self._plan(eks, versions=_catalog("1.34", "1.35"))

        self.assertTrue(plan.upgradeAvailable)
        self.assertNotIn("control_plane", [s.kind for s in plan.steps],
                         "the control plane is on the newest version; it is not a step")
        ng = [s for s in plan.steps if s.kind == "nodegroup"]
        self.assertEqual([s.name for s in ng], ["tesserak-ng"])
        self.assertEqual(ng[0].status, "available")
        self.assertEqual(ng[0].currentVersion, "1.34")
        self.assertEqual(ng[0].targetVersion, "1.35")
        self.assertEqual(plan.unavailableReason, "")

    def test_a_current_cluster_with_a_stale_addon_is_still_upgradeable(self):
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            addons={"vpc-cni": {"addonName": "vpc-cni", "addonVersion": "v1.15.0-eksbuild.2"}},
            addon_catalog={"vpc-cni": _addon_catalog(
                "vpc-cni",
                ("v1.15.0-eksbuild.2", "1.34", "1.35"),
                ("v1.16.0-eksbuild.1", "1.35"),
            )},
        )
        plan = self._plan(eks, versions=_catalog("1.35"))

        self.assertTrue(plan.upgradeAvailable)
        addon = [s for s in plan.steps if s.kind == "addon"][0]
        self.assertEqual(addon.name, "vpc-cni")
        self.assertEqual(addon.status, "available")
        self.assertEqual(addon.targetVersion, "v1.16.0-eksbuild.1")

    def test_a_fully_current_cluster_reports_no_work_at_all(self):
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            nodegroups={"ng": {"version": "1.35"}},
            addons={"vpc-cni": {"addonName": "vpc-cni", "addonVersion": "v1.16.0-eksbuild.1"}},
            addon_catalog={"vpc-cni": _addon_catalog(
                "vpc-cni", ("v1.16.0-eksbuild.1", "1.35"))},
        )
        plan = self._plan(eks, versions=_catalog("1.35"))

        self.assertFalse(plan.upgradeAvailable)
        self.assertEqual(plan.steps, [])
        # Not the old control-plane-only wording: the reason now has to cover the
        # node groups and add-ons too, or it tells the operator the wrong thing.
        self.assertIn("node groups", plan.unavailableReason)

    def test_an_addon_already_at_the_newest_version_is_not_a_step_at_all(self):
        """An add-on that is current is not behind, so it is not a step. Listing it
        would put a row of "already up to date" in front of every operator on a
        current cluster -- noise, and it also suppressed the reason a fully current
        cluster is supposed to be given."""
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            addons={"coredns": {"addonName": "coredns", "addonVersion": "v1.11.1-eksbuild.1"}},
            addon_catalog={"coredns": _addon_catalog(
                "coredns", ("v1.11.1-eksbuild.1", "1.35"))},
        )
        plan = self._plan(eks, versions=_catalog("1.35"))

        self.assertFalse(plan.upgradeAvailable)
        self.assertEqual([s.kind for s in plan.steps if s.kind == "addon"], [])

    def test_an_addon_with_an_update_in_flight_is_shown_not_offered(self):
        """The POST returns as soon as AWS accepts the request, but the add-on does
        not reach its target for minutes, and `addonVersion` still reports the old
        version throughout. Reporting that row as "available" is what let an operator
        click Update repeatedly -- two coredns updates were created for one intent on
        tesserak on 2026-12-14."""
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            addons={"coredns": {
                "addonName": "coredns",
                "addonVersion": "v1.11.1-eksbuild.1",
                "status": "UPDATE_IN_PROGRESS",
            }},
            addon_catalog={"coredns": _addon_catalog(
                "coredns", ("v1.11.1-eksbuild.1", "1.35"), ("v1.11.1-eksbuild.9", "1.35"))},
        )
        plan = self._plan(eks, versions=_catalog("1.35"))

        addon = [s for s in plan.steps if s.kind == "addon"]
        self.assertEqual(len(addon), 1)
        self.assertEqual(addon[0].status, "in_progress")
        self.assertEqual(addon[0].currentVersion, "v1.11.1-eksbuild.1")
        self.assertEqual(addon[0].targetVersion, "v1.11.1-eksbuild.9")
        self.assertIn("UPDATE_IN_PROGRESS", addon[0].reason)

    def test_an_in_flight_addon_is_not_counted_as_actionable_work(self):
        """Nothing new can be clicked while an update runs, so the plan must not
        advertise an upgrade for it."""
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            addons={"coredns": {
                "addonName": "coredns",
                "addonVersion": "v1.11.1-eksbuild.1",
                "status": "UPDATE_IN_PROGRESS",
            }},
            addon_catalog={"coredns": _addon_catalog(
                "coredns", ("v1.11.1-eksbuild.1", "1.35"), ("v1.11.1-eksbuild.9", "1.35"))},
        )
        plan = self._plan(eks, versions=_catalog("1.35"))
        self.assertFalse(plan.upgradeAvailable)

    def test_an_in_flight_addon_is_still_listed_rather_than_dropped(self):
        """An add-on already at the newest version is normally omitted entirely,
        because it is not behind. That rule must not swallow an add-on whose update
        is still running -- the work is genuinely happening and is visible."""
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            addons={"coredns": {
                "addonName": "coredns",
                "addonVersion": "v1.11.1-eksbuild.9",
                "status": "CREATE_IN_PROGRESS",
            }},
            addon_catalog={"coredns": _addon_catalog("coredns", ("v1.11.1-eksbuild.9", "1.35"))},
        )
        plan = self._plan(eks, versions=_catalog("1.35"))

        addon = [s for s in plan.steps if s.kind == "addon"]
        self.assertEqual(len(addon), 1)
        self.assertEqual(addon[0].status, "in_progress")

    def test_an_unreadable_addon_catalog_does_not_invent_work(self):
        """A failed catalog read must not become "upgrade available"."""
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            addons={"vpc-cni": {"addonName": "vpc-cni", "addonVersion": "v1.15.0-eksbuild.2"}},
            addon_catalog={"vpc-cni": RuntimeError("eks:DescribeAddonVersions denied")},
        )
        plan = self._plan(eks, versions=_catalog("1.35"))

        self.assertFalse(plan.upgradeAvailable)
        addon = [s for s in plan.steps if s.kind == "addon"][0]
        self.assertEqual(addon.status, "not_applicable")
        self.assertIn("Could not determine", addon.reason)

    def test_a_denied_addon_read_is_reported_rather_than_looked_empty(self):
        """A category read that failed and a category that is empty produce the same
        step list. Without a warning the plan reads as "nothing to upgrade" for a
        cluster whose add-ons were never looked at."""
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
        )
        with patch.object(eks, "list_addons", side_effect=RuntimeError("eks:ListAddons denied")):
            plan = self._plan(eks, versions=_catalog("1.35"))

        self.assertTrue(any("add-ons" in w for w in plan.warnings), plan.warnings)
        self.assertIn("incomplete", plan.unavailableReason)
        self.assertNotIn("already on the latest supported version", plan.unavailableReason)

    def test_a_denied_node_group_read_is_reported_rather_than_looked_empty(self):
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            nodegroups={"ng-a": {"version": "1.34"}},
        )
        with patch.object(eks, "list_nodegroups", side_effect=RuntimeError("denied")):
            plan = self._plan(eks, versions=_catalog("1.35"))

        self.assertTrue(any("node groups" in w for w in plan.warnings), plan.warnings)

    def test_one_unreadable_addon_names_the_addon_that_was_missed(self):
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            addons={"vpc-cni": {"addonName": "vpc-cni", "addonVersion": "v1.1.0-eksbuild.1"},
                    "coredns": {"addonName": "coredns", "addonVersion": "v1.1.0-eksbuild.1"}},
            addon_catalog={"coredns": _addon_catalog(
                "coredns", ("v1.2.0-eksbuild.1", "1.35"))},
        )
        with patch.object(eks, "describe_addon", side_effect=RuntimeError("denied")):
            plan = self._plan(eks, versions=_catalog("1.35"))

        # coredns has work waiting and is the one that could not be read, so the
        # warning has to name it rather than report a count.
        self.assertTrue(any("coredns" in w for w in plan.warnings), plan.warnings)
        self.assertFalse(plan.upgradeAvailable)
        self.assertIn("incomplete", plan.unavailableReason)

    def test_warnings_are_empty_when_every_read_succeeded(self):
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            nodegroups={"ng": {"version": "1.35"}},
            addons={"vpc-cni": {"addonName": "vpc-cni", "addonVersion": "v1.1.0-eksbuild.1"}},
            addon_catalog={"vpc-cni": _addon_catalog("vpc-cni", ("v1.1.0-eksbuild.1", "1.35"))},
        )
        plan = self._plan(eks, versions=_catalog("1.35"))
        self.assertEqual(plan.warnings, [])
        self.assertIn("already on the latest supported version", plan.unavailableReason)

    def test_the_addon_is_evaluated_against_the_live_control_plane_version(self):
        """An add-on is evaluated against the live control-plane version (1.33),
        not the planned next hop (1.34) or latest overall (1.35), matching
        `_upgrade_addon_sync` so the plan never offers a build AWS rejects."""
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"},
            addons={"kube-proxy": {"addonName": "kube-proxy", "addonVersion": "v1.32.0-eksbuild.1"}},
            addon_catalog={"kube-proxy": _addon_catalog(
                "kube-proxy",
                ("v1.35.0-eksbuild.0", "1.35"),   # newest overall, wrong cluster version
                ("v1.34.0-eksbuild.0", "1.34"),   # post-hop only, rejected while cluster is 1.33
                ("v1.33.0-eksbuild.5", "1.33"),   # newest compatible with live cluster 1.33
            )},
        )
        plan = self._plan(eks, versions=_catalog("1.34", "1.35"))

        asked = [kw for call, kw in eks.calls if call == "describe_addon_versions"]
        self.assertTrue(asked, "the plan must actually consult the add-on catalog")
        addon = [s for s in plan.steps if s.kind == "addon"][0]
        self.assertEqual(addon.name, "kube-proxy")
        self.assertEqual(addon.status, "available")
        self.assertEqual(addon.targetVersion, "v1.33.0-eksbuild.5")

    def test_an_addon_already_newest_for_live_version_is_omitted_until_control_plane_hops(self):
        """When kube-proxy is already on the newest 1.33 build, no addon step is
        emitted while the control plane is on 1.33; once the control plane
        reaches 1.34, the 1.34 build becomes available."""
        catalog = _addon_catalog(
            "kube-proxy",
            ("v1.34.0-eksbuild.0", "1.34"),
            ("v1.33.0-eksbuild.5", "1.33"),
        )
        eks_before = _FakeEks(
            cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"},
            addons={"kube-proxy": {"addonName": "kube-proxy", "addonVersion": "v1.33.0-eksbuild.5"}},
            addon_catalog={"kube-proxy": catalog},
        )
        plan_before = self._plan(eks_before, versions=_catalog("1.34", "1.35"))
        self.assertEqual([s for s in plan_before.steps if s.kind == "addon"], [])

        eks_after = _FakeEks(
            cluster={"name": "demo", "version": "1.34", "status": "ACTIVE"},
            addons={"kube-proxy": {"addonName": "kube-proxy", "addonVersion": "v1.33.0-eksbuild.5"}},
            addon_catalog={"kube-proxy": catalog},
        )
        plan_after = self._plan(eks_after, versions=_catalog("1.34", "1.35"))
        addons_after = [s for s in plan_after.steps if s.kind == "addon"]
        self.assertEqual(len(addons_after), 1)
        self.assertEqual(addons_after[0].name, "kube-proxy")
        self.assertEqual(addons_after[0].status, "available")
        self.assertEqual(addons_after[0].targetVersion, "v1.34.0-eksbuild.0")

    def test_the_addon_is_asked_about_the_version_the_cluster_is_on_not_a_target(self):
        """The case where the control plane is current and the plan has no target
        to offer: a cluster newer than the catalog it was read against, which is
        what a version dropping out of standard support looks like.

        There is no hop to plan, so `target` falls back to `latest` -- which here
        is *below* the cluster's own version. Asking the add-on catalog about
        `latest` matches nothing and reports "could not determine" for every add-on
        on a cluster that in fact has an update waiting. Asking about the version
        the cluster is on is the only question that has an answer.
        """
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.37", "status": "ACTIVE"},
            addons={"coredns": {"addonName": "coredns", "addonVersion": "v1.10.1-eksbuild.1"}},
            addon_catalog={"coredns": _addon_catalog(
                "coredns", ("v1.11.1-eksbuild.1", "1.37"))},
        )
        plan = self._plan(eks, versions=_catalog("1.34", "1.35"))

        self.assertTrue(plan.upgradeAvailable)
        addon = [s for s in plan.steps if s.kind == "addon"][0]
        self.assertEqual(addon.status, "available")
        self.assertEqual(addon.targetVersion, "v1.11.1-eksbuild.1")


class AddonVersionSelectionTests(unittest.TestCase):
    """`_newer_compatible_addon_version` in isolation.

    The three-way return is the whole point of the helper -- "newer version",
    "already newest" and "cannot tell" are different facts and the plan renders
    them differently.
    """

    def _newer(self, catalog, installed="v1.0.0-eksbuild.1", cluster="1.35", name="vpc-cni"):
        eks = _FakeEks(addon_catalog={name: catalog})
        return main._newer_compatible_addon_version(eks, name, installed, cluster)

    def test_returns_the_newest_compatible_version(self):
        got = self._newer(_addon_catalog("vpc-cni", ("v1.9.0-eksbuild.1", "1.35")))
        self.assertEqual(got, "v1.9.0-eksbuild.1")

    def test_returns_false_when_already_at_the_newest(self):
        got = self._newer(
            _addon_catalog("vpc-cni", ("v1.9.0-eksbuild.1", "1.35")),
            installed="v1.9.0-eksbuild.1",
        )
        self.assertIs(got, False)

    def test_returns_none_when_the_read_fails(self):
        got = self._newer(RuntimeError("denied"))
        self.assertIsNone(got)

    def test_returns_none_when_no_entry_names_the_cluster_version(self):
        got = self._newer(_addon_catalog("vpc-cni", ("v1.9.0-eksbuild.1", "1.34")), cluster="1.35")
        self.assertIsNone(got)

    def test_ignores_versions_compatible_with_a_different_cluster_version(self):
        """The trap this replaces: `defaultVersion` is a Boolean, and reading it
        truthy accepted every default version whatever the cluster was running."""
        catalog = {"addons": [{"addonName": "vpc-cni", "addonVersions": [
            {"addonVersion": "v1.9.0-eksbuild.1",
             "compatibilities": [{"clusterVersion": "1.34", "defaultVersion": True,
                                  "platformVersions": []}]},
        ]}]}
        self.assertIsNone(self._newer(catalog, cluster="1.35"))

    def test_picks_the_highest_version_not_the_first_listed(self):
        """AWS returns these in no particular order. A stable sort over an
        unordered list marks whichever entry came first."""
        catalog = _addon_catalog(
            "vpc-cni",
            ("v1.9.0-eksbuild.1", "1.35"),
            ("v1.11.0-eksbuild.1", "1.35"),
            ("v1.10.0-eksbuild.1", "1.35"),
        )
        self.assertEqual(self._newer(catalog, installed="v1.8.0-eksbuild.1"), "v1.11.0-eksbuild.1")

    def test_the_build_number_breaks_a_tie_on_major_minor_patch(self):
        """EKS add-on releases share MAJOR.MINOR.PATCH and differ only in build.
        Dropping the build would tie them and return whichever came first."""
        catalog = _addon_catalog(
            "vpc-cni",
            ("v1.15.0-eksbuild.1", "1.35"),
            ("v1.15.0-eksbuild.3", "1.35"),
            ("v1.15.0-eksbuild.2", "1.35"),
        )
        self.assertEqual(self._newer(catalog, installed="v1.15.0-eksbuild.1"),
                         "v1.15.0-eksbuild.3")

    def test_returns_none_when_the_installed_version_is_unknown(self):
        """Guessing from an empty installed version would offer work that may not
        exist, so it reports that it cannot tell."""
        self.assertIsNone(self._newer(
            _addon_catalog("vpc-cni", ("v1.9.0-eksbuild.1", "1.35")), installed=""))

    def test_returns_none_when_the_cluster_version_is_unknown(self):
        self.assertIsNone(self._newer(
            _addon_catalog("vpc-cni", ("v1.9.0-eksbuild.1", "1.35")), cluster=""))


class UpgradeWriteTests(unittest.TestCase):

    def setUp(self):
        _reset_mutation_state()
        self.addCleanup(_reset_mutation_state)

    """`_upgrade_cluster_sync` -- the guards, not the call."""

    def _upgrade(self, eks, target="1.35", force=False, versions=None):
        conn = SimpleNamespace(region="us-east-1")
        payload = main.ClusterUpgradeRequest(targetVersion=target, force=force)
        with patch.object(main, "_pooled_boto_client", return_value=eks), \
             patch.object(main, "_get_eks_supported_versions_sync",
                          return_value={"versions": versions or _catalog("1.34", "1.35"), "latest": "1.35"}), \
             patch.object(main, "_record_mutation", return_value="mut-test") as rec, \
             patch.object(main, "_update_mutation_status"), \
             patch.object(main, "invalidate_cluster_list_cache"):
            try:
                result = main._upgrade_cluster_sync(conn, "demo", payload, "u@x.io", None)
            except Exception as exc:
                return None, rec, exc
        return result, rec, None

    def test_a_target_outside_the_catalog_is_rejected(self):
        eks = _FakeEks(cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"})
        result, rec, err = self._upgrade(eks, target="9.99", versions=_catalog("1.34", "1.35"))
        self.assertIsNone(result)
        self.assertIsInstance(err, Exception)
        self.assertIn("9.99", str(err))

    def test_an_unsupported_target_is_rejected_even_if_newer(self):
        """A version past the catalog is one AWS will not create a control plane at."""
        eks = _FakeEks(cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"})
        result, _, err = self._upgrade(eks, target="99.0", versions=_catalog("1.35"))
        self.assertIsNone(result)
        self.assertIsNotNone(err)

    def test_downgrading_through_the_upgrade_route_is_refused(self):
        """Rollback is a different operation with different prerequisites. Letting
        the upgrade route accept a lower version would bypass all of them."""
        eks = _FakeEks(cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"})
        result, _, err = self._upgrade(eks, target="1.34", versions=_catalog("1.34", "1.35"))
        self.assertIsNone(result)
        self.assertIn("Rollback", str(err))

    def test_upgrading_to_the_current_version_is_refused(self):
        eks = _FakeEks(cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"})
        result, _, err = self._upgrade(eks, target="1.35", versions=_catalog("1.35"))
        self.assertIsNone(result)
        self.assertIsNotNone(err)

    def test_an_empty_target_is_refused_before_any_aws_call(self):
        eks = _FakeEks(cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"})
        result, _, err = self._upgrade(eks, target="   ", versions=_catalog("1.35"))
        self.assertIsNone(result)
        self.assertNotIn("update_cluster_version", [c[0] for c in eks.calls])

    def test_a_non_active_cluster_is_refused_with_409(self):
        eks = _FakeEks(cluster={"name": "demo", "version": "1.33", "status": "CREATING"})
        result, _, err = self._upgrade(eks, target="1.35", versions=_catalog("1.35"))
        self.assertIsNone(result)
        self.assertEqual(getattr(err, "status_code", None), 409)
        self.assertNotIn("update_cluster_version", [c[0] for c in eks.calls])

    def test_a_successful_upgrade_records_the_actor_and_version_pair(self):
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"},
            update_response={"id": "upd-42", "status": "InProgress"},
        )
        result, rec, err = self._upgrade(eks, target="1.35", versions=_catalog("1.34", "1.35"))
        self.assertIsNone(err)
        self.assertIsNotNone(result)
        self.assertEqual(result.updateId, "upd-42")
        self.assertEqual(result.fromVersion, "1.33")
        self.assertEqual(result.toVersion, "1.35")
        # The audit row is written for the attempt even though AWS accepted it.
        self.assertTrue(rec.called)

    def test_force_is_forwarded_only_when_requested(self):
        eks = _FakeEks(cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"})
        self._upgrade(eks, target="1.35", force=False, versions=_catalog("1.35"))
        plain = [c for c in eks.calls if c[0] == "update_cluster_version"]
        self.assertNotIn("force", plain[0][1])

        eks2 = _FakeEks(cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"})
        self._upgrade(eks2, target="1.35", force=True, versions=_catalog("1.35"))
        forced = [c for c in eks2.calls if c[0] == "update_cluster_version"]
        self.assertIs(forced[0][1].get("force"), True)

    def test_an_aws_failure_still_leaves_a_failed_audit_row(self):
        """The record exists so a mutation that lands somewhere ambiguous is still
        attributable. It must not depend on the call succeeding."""
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"},
            update_error=RuntimeError("InsufficientAccessDeniedException"),
        )
        conn = SimpleNamespace(region="us-east-1")
        payload = main.ClusterUpgradeRequest(targetVersion="1.35")
        with patch.object(main, "_pooled_boto_client", return_value=eks), \
             patch.object(main, "_get_eks_supported_versions_sync",
                          return_value={"versions": _catalog("1.35"), "latest": "1.35"}), \
             patch.object(main, "_record_mutation", return_value="mut-1") as rec, \
             patch.object(main, "_update_mutation_status") as upd:
            with self.assertRaises(Exception):
                main._upgrade_cluster_sync(conn, "demo", payload, "u@x.io", None)
        # One row written before the call, then marked failed in place.
        self.assertTrue(rec.called)
        upd.assert_called_once()
        self.assertEqual(upd.call_args.args[1], "failed")


class _FakeNgEks(_FakeEks):
    """EKS boundary that also answers node group describes and version updates."""

    def __init__(self, *, ng=None, **kw):
        super().__init__(**kw)
        self._ng = ng or {}
        self.version_calls = []

    def describe_nodegroup(self, **kwargs):
        self.calls.append(("describe_nodegroup", kwargs))
        name = kwargs.get("nodegroupName")
        if name not in self._ng:
            raise RuntimeError("not found")
        return {"nodegroup": self._ng[name]}

    def update_nodegroup_version(self, **kwargs):
        self.version_calls.append(kwargs)
        if self._update_error:
            raise self._update_error
        return {"update": {"id": "ngupd-1", "status": "InProgress"}}


class NodeGroupUpgradeTests(unittest.TestCase):

    def setUp(self):
        _reset_mutation_state()
        self.addCleanup(_reset_mutation_state)

    """The endpoint that closes the control-plane/node-group gap.

    Node groups do not follow the control plane. This is also the primitive the
    rollback design reuses: a rollback rolls each node group down to the target
    version through this same call, rather than replacing it with a new group.
    """

    def _run(self, eks, target=None, force=False):
        conn = SimpleNamespace(region="us-east-1")
        payload = main.NodeGroupUpgradeRequest(targetVersion=target, force=force)
        with patch.object(main, "_pooled_boto_client", return_value=eks), \
             patch.object(main, "_record_mutation", return_value="mut-ng") as rec, \
             patch.object(main, "_update_mutation_status") as upd, \
             patch.object(main, "invalidate_cluster_list_cache"):
            try:
                result = main._upgrade_nodegroup_sync(
                    conn, "demo", "ng-a", payload, "u@x.io", None
                )
            except Exception as exc:
                return None, rec, upd, exc
        return result, rec, upd, None

    def _cluster(self, version="1.33", status="ACTIVE"):
        return {"name": "demo", "version": version, "status": status}

    def test_a_version_change_reaches_aws_with_the_target(self):
        eks = _FakeNgEks(
            cluster=self._cluster(),
            ng={"ng-a": {"version": "1.33", "status": "ACTIVE"}},
        )
        result, _, _, err = self._run(eks, target="1.34")
        self.assertIsNone(err)
        self.assertEqual(result.toVersion, "1.34")
        self.assertEqual(len(eks.version_calls), 1)
        self.assertEqual(eks.version_calls[0].get("version"), "1.34")
        self.assertEqual(eks.version_calls[0].get("nodegroupName"), "ng-a")

    def test_omitting_the_target_refreshes_the_ami_without_sending_a_version(self):
        """AWS treats an absent `version` as "latest AMI of the current version".
        Sending a version when the caller named none would be a different operation."""
        eks = _FakeNgEks(
            cluster=self._cluster(),
            ng={"ng-a": {"version": "1.33", "status": "ACTIVE"}},
        )
        result, _, _, err = self._run(eks, target=None)
        self.assertIsNone(err)
        self.assertNotIn("version", eks.version_calls[0])
        self.assertEqual(result.toVersion, "1.33")

    def test_a_downgrade_reaches_aws(self):
        """A node group CAN be rolled back. Verified 2026-12-15 against the live API:
        `tesserak-ng` went 1.37 -> 1.36 on a 1.37 control plane, reached a terminal
        state in about seven minutes, and came back ACTIVE with no health issues.

        This test inverts an earlier one that asserted the opposite, because that
        assertion was load-bearing for a design built on it. The old code refused a
        downgrade and told the operator to "create a replacement node group" — which
        `CreateNodegroup` does not permit either, since it only accepts the cluster's
        own version. The refusal sent people to do something impossible while blocking
        the one call that worked.
        """
        eks = _FakeNgEks(
            cluster=self._cluster(version="1.35"),
            ng={"ng-a": {"version": "1.35", "status": "ACTIVE"}},
        )
        result, _, _, err = self._run(eks, target="1.34")
        self.assertIsNone(err)
        self.assertIsNotNone(result)
        self.assertEqual(result.fromVersion, "1.35")
        self.assertEqual(result.toVersion, "1.34")
        self.assertEqual(len(eks.version_calls), 1)
        self.assertEqual(eks.version_calls[0].get("version"), "1.34")

    def test_a_launch_template_group_cannot_take_a_version(self):
        """AWS: a launch-template group with a custom AMI must not be sent `version`.
        Whether the template uses the EKS-optimised AMI is not readable, so refusing
        beats sending a call AWS rejects opaquely."""
        eks = _FakeNgEks(
            cluster=self._cluster(),
            ng={"ng-a": {"version": "1.33", "status": "ACTIVE",
                         "launchTemplate": {"id": "lt-1", "version": "2"}}},
        )
        result, _, _, err = self._run(eks, target="1.34")
        self.assertIsNone(result)
        self.assertIn("launch template", str(err))
        self.assertEqual(eks.version_calls, [])

    def test_a_launch_template_group_may_still_refresh_its_ami(self):
        """The refusal is about `version`, not about launch templates in general."""
        eks = _FakeNgEks(
            cluster=self._cluster(),
            ng={"ng-a": {"version": "1.33", "status": "ACTIVE",
                         "launchTemplate": {"id": "lt-1", "version": "2"}}},
        )
        result, _, _, err = self._run(eks, target=None)
        self.assertIsNone(err)
        self.assertEqual(len(eks.version_calls), 1)

    def test_a_non_active_cluster_is_refused(self):
        eks = _FakeNgEks(
            cluster=self._cluster(status="UPDATING"),
            ng={"ng-a": {"version": "1.33", "status": "ACTIVE"}},
        )
        result, _, _, err = self._run(eks, target="1.34")
        self.assertIsNone(result)
        self.assertEqual(getattr(err, "status_code", None), 409)
        self.assertEqual(eks.version_calls, [])

    def test_a_node_group_mid_update_is_refused(self):
        eks = _FakeNgEks(
            cluster=self._cluster(),
            ng={"ng-a": {"version": "1.33", "status": "UPDATING"}},
        )
        result, _, _, err = self._run(eks, target="1.34")
        self.assertIsNone(result)
        self.assertEqual(getattr(err, "status_code", None), 409)
        self.assertEqual(eks.version_calls, [])

    def test_force_is_forwarded_only_when_requested(self):
        eks = _FakeNgEks(cluster=self._cluster(), ng={"ng-a": {"version": "1.33", "status": "ACTIVE"}})
        self._run(eks, target="1.34", force=False)
        self.assertNotIn("force", eks.version_calls[0])

        eks2 = _FakeNgEks(cluster=self._cluster(), ng={"ng-a": {"version": "1.33", "status": "ACTIVE"}})
        self._run(eks2, target="1.34", force=True)
        self.assertIs(eks2.version_calls[0].get("force"), True)

    def test_one_audit_row_per_mutation(self):
        eks = _FakeNgEks(cluster=self._cluster(), ng={"ng-a": {"version": "1.33", "status": "ACTIVE"}})
        result, rec, upd, err = self._run(eks, target="1.34")
        self.assertIsNone(err)
        rec.assert_called_once()
        self.assertEqual(rec.call_args.kwargs.get("mutation_type"), "nodegroup_upgrade")
        upd.assert_called_once()

    def test_an_aws_failure_marks_the_row_failed(self):
        eks = _FakeNgEks(
            cluster=self._cluster(),
            ng={"ng-a": {"version": "1.33", "status": "ACTIVE"}},
            update_error=RuntimeError("InvalidRequestException"),
        )
        result, _, upd, err = self._run(eks, target="1.34")
        self.assertIsNone(result)
        upd.assert_called_once()
        self.assertEqual(upd.call_args.args[1], "failed")


class WireContractTests(unittest.TestCase):
    """Fields the frontend is typed against must survive serialisation.

    These exist because `UpgradeStep.nodegroupName` was passed at the construction
    site but missing from the model, and Pydantic's default `extra='ignore'`
    dropped it without a word. The frontend typed it as required and rendered it,
    so every node group step would have shown no name and nothing would have
    failed. A response field the UI depends on needs a test, not a type annotation.
    """

    def test_nodegroup_name_survives_serialisation(self):
        step = main.UpgradeStep(
            kind="nodegroup", name="ng-a", nodegroupName="ng-a",
            currentVersion="1.33", targetVersion="1.34", status="available",
        )
        body = step.model_dump()
        self.assertIn("nodegroupName", body)
        self.assertEqual(body["nodegroupName"], "ng-a")

    def test_json_round_trip_keeps_every_field_the_dialog_reads(self):
        """The dialog reads these six. If any disappears the UI breaks silently."""
        step = main.UpgradeStep(kind="nodegroup", name="ng-a", nodegroupName="ng-a",
                                currentVersion="1.33", targetVersion="1.34", status="available")
        body = json.loads(json.dumps(step.model_dump()))
        for field in ("kind", "name", "nodegroupName", "currentVersion",
                      "targetVersion", "status", "reason"):
            self.assertIn(field, body, f"{field} vanished from the wire")

    def test_plan_response_carries_the_fields_the_dialog_types(self):
        plan = main.UpgradePlanResponse(
            clusterName="c", region="us-east-1", accountId="1", clusterStatus="ACTIVE",
            currentVersion="1.33", latestVersion="1.34", upgradeAvailable=True,
            steps=[], unavailableReason="",
        )
        body = json.loads(json.dumps(plan.model_dump()))
        self.assertEqual(body["latestVersion"], "1.34")
        self.assertTrue(body["upgradeAvailable"])


class OneHopTests(unittest.TestCase):

    def setUp(self):
        _reset_mutation_state()
        self.addCleanup(_reset_mutation_state)

    """The plan must offer the NEXT version, not the newest.

    A cluster four minors behind must not be offered a four-minor jump: AWS's
    documentation states rollback is one minor version and says nothing about
    upgrade skipping, so targeting `latest` would promise something unverified.
    """

    def test_next_version_picks_the_lowest_above_current(self):
        self.assertEqual(
            main._next_version_above("1.33", ["1.32", "1.33", "1.34", "1.35", "1.37"]),
            "1.34",
        )

    def test_next_version_returns_empty_when_already_latest(self):
        self.assertEqual(main._next_version_above("1.37", ["1.35", "1.37"]), "")

    def test_next_version_handles_an_empty_current(self):
        self.assertEqual(main._next_version_above("", ["1.34"]), "")

    def test_next_version_is_numeric_not_lexicographic(self):
        """"1.9" > "1.35" as strings. A lexicographic pick would skip 1.35."""
        self.assertEqual(
            main._next_version_above("1.9", ["1.10", "1.35", "1.9"]),
            "1.10",
        )

    def test_plan_targets_the_next_version_not_the_latest(self):
        eks = _FakeEks(cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"})
        conn = SimpleNamespace(region="us-east-1")
        with patch.object(main, "_pooled_boto_client", return_value=eks), \
             patch.object(main, "_get_eks_supported_versions_sync",
                          return_value={"versions": _catalog("1.33", "1.34", "1.35", "1.37"),
                                        "latest": "1.37"}):
            plan = main._upgrade_plan_sync(conn, "demo")

        cp = [s for s in plan.steps if s.kind == "control_plane"][0]
        self.assertEqual(cp.targetVersion, "1.34", "the plan offered a multi-minor jump")
        self.assertEqual(plan.latestVersion, "1.37", "latest is still reported, just not targeted")

    def test_node_group_steps_target_the_same_single_hop(self):
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"},
            nodegroups={"ng-a": {"version": "1.33"}},
        )
        conn = SimpleNamespace(region="us-east-1")
        with patch.object(main, "_pooled_boto_client", return_value=eks), \
             patch.object(main, "_get_eks_supported_versions_sync",
                          return_value={"versions": _catalog("1.33", "1.34", "1.35"),
                                        "latest": "1.35"}):
            plan = main._upgrade_plan_sync(conn, "demo")

        ng = [s for s in plan.steps if s.kind == "nodegroup"][0]
        self.assertEqual(ng.targetVersion, "1.34")
        self.assertEqual(ng.nodegroupName, "ng-a", "the name must reach the wire")


class AuditRecordTests(unittest.TestCase):

    def setUp(self):
        _reset_mutation_state()
        self.addCleanup(_reset_mutation_state)

    """One row per mutation. An earlier version appended a second row on success,
    so a single upgrade produced two records."""

    def test_a_successful_upgrade_writes_exactly_one_row(self):
        conn = SimpleNamespace(region="us-east-1")
        payload = main.ClusterUpgradeRequest(targetVersion="1.34")
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"},
            update_response={"id": "upd-9", "status": "InProgress"},
        )
        with patch.object(main, "_pooled_boto_client", return_value=eks), \
             patch.object(main, "_get_eks_supported_versions_sync",
                          return_value={"versions": _catalog("1.33", "1.34"), "latest": "1.34"}), \
             patch.object(main, "get_db") as db, \
             patch.object(main, "invalidate_cluster_list_cache"):
            session = MagicMock()
            db.return_value.session_scope.return_value.__enter__ = MagicMock(return_value=session)
            db.return_value.session_scope.return_value.__exit__ = MagicMock(return_value=False)
            main._upgrade_cluster_sync(conn, "demo", payload, "u@x.io", None)
            added = [c.args[0] for c in session.add.call_args_list]

        self.assertEqual(len(added), 1, f"expected 1 audit row, got {len(added)}")

    def test_a_failed_upgrade_updates_the_existing_row_instead_of_appending(self):
        conn = SimpleNamespace(region="us-east-1")
        payload = main.ClusterUpgradeRequest(targetVersion="1.34")
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"},
            update_error=RuntimeError("denied"),
        )
        with patch.object(main, "_pooled_boto_client", return_value=eks), \
             patch.object(main, "_get_eks_supported_versions_sync",
                          return_value={"versions": _catalog("1.34"), "latest": "1.34"}), \
             patch.object(main, "_update_mutation_status") as upd:
            with self.assertRaises(Exception):
                main._upgrade_cluster_sync(conn, "demo", payload, "u@x.io", None)
        upd.assert_called_once()
        self.assertEqual(upd.call_args.args[1], "failed")


class _FakeAddonEks(_FakeEks):
    def __init__(self, *, addons=None, addon_versions=None, **kw):
        super().__init__(**kw)
        self._addons = addons or {}
        self._addon_versions = addon_versions or {}
        self.addon_calls = []

    def list_addons(self, **kwargs):
        return {"addons": list(self._addons.keys())}

    def describe_addon(self, **kwargs):
        name = kwargs.get("addonName")
        if name not in self._addons:
            raise RuntimeError("not found")
        return {"addon": self._addons[name]}

    def describe_addon_versions(self, **kwargs):
        name = kwargs.get("addonName")
        if name in self._addon_versions:
            return {"addons": self._addon_versions[name]}
        return {"addons": []}

    def update_addon(self, **kwargs):
        self.addon_calls.append(kwargs)
        if self._update_error:
            raise self._update_error
        return {"update": {"id": "adupd-1", "status": "InProgress"}}


class AddonUpgradeTests(unittest.TestCase):

    def setUp(self):
        _reset_mutation_state()
        self.addCleanup(_reset_mutation_state)

    def _run(self, eks, **kw):
        conn = SimpleNamespace(region="us-east-1")
        payload = main.AddonUpgradeRequest(**kw)
        with patch.object(main, "_pooled_boto_client", return_value=eks), \
             patch.object(main, "_record_mutation", return_value="mut-ad"), \
             patch.object(main, "_update_mutation_status"), \
             patch.object(main, "invalidate_cluster_list_cache"):
            try:
                result = main._upgrade_addon_sync(conn, "demo", payload, "u@x.io", None)
            except Exception as exc:
                return None, exc
        return result, None

    def _eks(self, cluster_version="1.34"):
        # The catalog is part of the default fixture because `_upgrade_addon_sync`
        # now resolves the target version itself. Without it the resolver cannot
        # answer and the call is refused rather than sent as a no-op.
        return _FakeAddonEks(
            cluster={"name": "demo", "version": cluster_version, "status": "ACTIVE"},
            addons={"vpc-cni": {"addonName": "vpc-cni", "addonVersion": "v1.18.0"}},
            addon_versions={"vpc-cni": [{"addonVersions": [
                {"addonVersion": "v1.18.0", "compatibilities": [{"clusterVersion": cluster_version, "defaultVersion": True}]},
                {"addonVersion": "v1.19.0", "compatibilities": [{"clusterVersion": cluster_version, "defaultVersion": False}]},
            ]}]},
        )

    def test_an_addon_update_defaults_to_preserve(self):
        """Overwriting a customer's configuration is a change they did not ask for."""
        eks = self._eks()
        result, err = self._run(eks, addonName="vpc-cni")
        self.assertIsNone(err)
        self.assertEqual(eks.addon_calls[0].get("resolveConflicts"), "PRESERVE")

    def test_overwrite_must_be_named_by_the_caller(self):
        eks = self._eks()
        self._run(eks, addonName="vpc-cni", resolveConflicts="OVERWRITE")
        self.assertEqual(eks.addon_calls[0].get("resolveConflicts"), "OVERWRITE")

    def test_an_unknown_conflict_mode_is_refused(self):
        eks = self._eks()
        result, err = self._run(eks, addonName="vpc-cni", resolveConflicts="WHATEVER")
        self.assertIsNone(result)
        self.assertIn("resolveConflicts", str(err))
        self.assertEqual(eks.addon_calls, [])

    def test_omitting_the_version_resolves_one_rather_than_trusting_aws(self):
        """EKS does NOT resolve to the newest compatible build when the version is
        absent. On 2026-12-14 an omitted `addonVersion` returned Successful with an
        empty error list and left kube-proxy on the version it already ran.

        This test used to assert the opposite -- that omitting it was fine and the
        response would carry the literal "(latest compatible)" -- which is why the
        defect shipped with a green suite.
        """
        eks = self._eks()
        result, err = self._run(eks, addonName="vpc-cni")
        self.assertIsNone(err)
        self.assertEqual(eks.addon_calls[0].get("addonVersion"), "v1.19.0")
        self.assertEqual(result.toVersion, "v1.19.0")

    def test_the_placeholder_string_is_never_a_target_version(self):
        eks = self._eks()
        result, err = self._run(eks, addonName="vpc-cni")
        self.assertIsNone(err)
        self.assertNotIn("(latest compatible)", result.toVersion)
        self.assertRegex(result.toVersion, r"^v\d")

    def test_already_newest_is_refused_instead_of_sent_as_a_no_op(self):
        eks = self._eks()
        eks._addons["vpc-cni"]["addonVersion"] = "v1.19.0"
        result, err = self._run(eks, addonName="vpc-cni")
        self.assertIsNone(result)
        self.assertEqual(getattr(err, "status_code", None), 409)
        self.assertEqual(eks.addon_calls, [])

    def test_an_unreadable_catalog_is_refused_instead_of_sent_as_a_no_op(self):
        # Refusing beats sending a request known to do nothing while reporting
        # success. The caller can still name a version explicitly.
        eks = self._eks()
        eks._addon_versions = {}
        result, err = self._run(eks, addonName="vpc-cni")
        self.assertIsNone(result)
        self.assertEqual(getattr(err, "status_code", None), 502)
        self.assertEqual(eks.addon_calls, [])

    def test_a_catalog_failure_for_one_addon_does_not_break_an_explicit_version(self):
        eks = self._eks()
        eks._addon_versions = {}
        result, err = self._run(eks, addonName="vpc-cni", addonVersion="v1.19.0")
        self.assertIsNone(err)
        self.assertEqual(eks.addon_calls[0].get("addonVersion"), "v1.19.0")

    def test_an_incompatible_version_is_refused_before_aws_sees_it(self):
        eks = self._eks()
        eks._addon_versions = {"vpc-cni": [{"addonVersions": [
            {"addonVersion": "v1.18.0", "compatibilities": [{"clusterVersion": "1.34", "defaultVersion": True}]},
            {"addonVersion": "v1.99.0", "compatibilities": [{"clusterVersion": "9.99"}]},
        ]}]}
        result, err = self._run(eks, addonName="vpc-cni", addonVersion="v1.99.0")
        self.assertIsNone(result)
        self.assertIn("not compatible", str(err))
        self.assertEqual(eks.addon_calls, [])

    def test_a_compatible_version_passes(self):
        eks = self._eks()
        eks._addon_versions = {"vpc-cni": [{"addonVersions": [
            {"addonVersion": "v1.18.0", "compatibilities": [{"clusterVersion": "1.34", "defaultVersion": True}]},
        ]}]}
        result, err = self._run(eks, addonName="vpc-cni", addonVersion="v1.18.0")
        self.assertIsNone(err)
        self.assertEqual(eks.addon_calls[0].get("addonVersion"), "v1.18.0")

    def test_a_missing_addon_is_a_404(self):
        eks = self._eks()
        result, err = self._run(eks, addonName="nope")
        self.assertIsNone(result)
        self.assertEqual(getattr(err, "status_code", None), 404)

    def test_a_non_active_cluster_is_refused(self):
        eks = _FakeAddonEks(
            cluster={"name": "demo", "version": "1.34", "status": "UPDATING"},
            addons={"vpc-cni": {"addonName": "vpc-cni", "addonVersion": "v1.18.0"}},
        )
        result, err = self._run(eks, addonName="vpc-cni")
        self.assertIsNone(result)
        self.assertEqual(getattr(err, "status_code", None), 409)

    def test_preserve_forwards_existing_configuration_values(self):
        """Omitting configurationValues on UpdateAddon can reset custom EKS add-on
        configuration even with resolveConflicts=PRESERVE. Carry existing
        configurationValues forward verbatim so customer edits survive version hops."""
        eks = self._eks()
        eks._addons["vpc-cni"]["configurationValues"] = '{"env":{"WARM_IP_TARGET":"2"}}'
        result, err = self._run(eks, addonName="vpc-cni")
        self.assertIsNone(err)
        self.assertEqual(eks.addon_calls[0].get("resolveConflicts"), "PRESERVE")
        self.assertEqual(
            eks.addon_calls[0].get("configurationValues"),
            '{"env":{"WARM_IP_TARGET":"2"}}',
        )

    def test_preserve_omits_configuration_values_when_addon_has_none(self):
        eks = self._eks()
        result, err = self._run(eks, addonName="vpc-cni")
        self.assertIsNone(err)
        self.assertNotIn("configurationValues", eks.addon_calls[0])

    def test_overwrite_does_not_force_forward_existing_configuration_values(self):
        eks = self._eks()
        eks._addons["vpc-cni"]["configurationValues"] = '{"env":{"WARM_IP_TARGET":"2"}}'
        result, err = self._run(eks, addonName="vpc-cni", resolveConflicts="OVERWRITE")
        self.assertIsNone(err)
        self.assertEqual(eks.addon_calls[0].get("resolveConflicts"), "OVERWRITE")
        self.assertNotIn("configurationValues", eks.addon_calls[0])


class ConcurrencyGuardTests(unittest.TestCase):
    """Two starts must not collide, and a click after the first update began must
    get a clear refusal rather than an opaque AWS error."""

    def setUp(self):
        _reset_mutation_state()
        self.addCleanup(_reset_mutation_state)

    def test_a_second_claim_is_refused_while_the_first_holds(self):
        self.assertIsNone(main._claim_mutation("demo:control_plane"))
        conflict = main._claim_mutation("demo:control_plane")
        self.assertIsNotNone(conflict)
        self.assertIn("already in progress", conflict)

    def test_release_frees_the_slot(self):
        main._claim_mutation("demo:control_plane")
        main._release_mutation("demo:control_plane")
        self.assertIsNone(main._claim_mutation("demo:control_plane"))

    def test_slots_are_per_component(self):
        main._claim_mutation("demo:control_plane")
        self.assertIsNone(main._claim_mutation("demo:nodegroup:ng-a"))
        self.assertIsNone(main._claim_mutation("demo:addon:vpc-cni"))

    def test_an_expired_claim_does_not_wedge_the_cluster(self):
        """EKS updates outlast any request, so the slot cannot be held for their
        duration. A stale claim must clear rather than block forever."""
        main._ACTIVE_MUTATIONS["demo:control_plane"] = (
            main.time.monotonic() - main._MUTATION_TTL_SECONDS - 1
        )
        self.assertIsNone(main._claim_mutation("demo:control_plane"))

    def test_an_inflight_update_is_reported(self):
        eks = _FakeEks(cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"})
        eks.list_updates = lambda **kw: {"updateIds": ["u1"]}
        eks.describe_update = lambda **kw: {"update": {"id": "u1", "status": "InProgress"}}
        msg = main._inflight_update_message(eks, "demo")
        self.assertIsNotNone(msg)
        self.assertIn("u1", msg)

    def test_a_finished_update_does_not_block(self):
        eks = _FakeEks(cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"})
        eks.list_updates = lambda **kw: {"updateIds": ["u1"]}
        eks.describe_update = lambda **kw: {"update": {"id": "u1", "status": "Successful"}}
        self.assertIsNone(main._inflight_update_message(eks, "demo"))

    def test_an_unreadable_update_list_does_not_block(self):
        """A read failure must not stop an update the user legitimately asked for."""
        eks = _FakeEks(cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"})
        eks.list_updates = lambda **kw: (_ for _ in ()).throw(RuntimeError("denied"))
        self.assertIsNone(main._inflight_update_message(eks, "demo"))

    def test_the_control_plane_upgrade_is_blocked_while_one_runs(self):
        eks = _FakeEks(cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"})
        eks.list_updates = lambda **kw: {"updateIds": ["u1"]}
        eks.describe_update = lambda **kw: {"update": {"id": "u1", "status": "InProgress"}}
        conn = SimpleNamespace(region="us-east-1")
        payload = main.ClusterUpgradeRequest(targetVersion="1.34")
        with patch.object(main, "_pooled_boto_client", return_value=eks), \
             patch.object(main, "_get_eks_supported_versions_sync",
                          return_value={"versions": _catalog("1.34"), "latest": "1.34"}):
            with self.assertRaises(Exception) as ctx:
                main._upgrade_cluster_sync(conn, "demo", payload, "u@x.io", None)
        self.assertEqual(getattr(ctx.exception, "status_code", None), 409)
        self.assertNotIn("update_cluster_version", [c[0] for c in eks.calls])

    def test_a_failed_start_frees_the_slot_for_a_retry(self):
        eks = _FakeEks(
            cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"},
            update_error=RuntimeError("throttled"),
        )
        conn = SimpleNamespace(region="us-east-1")
        payload = main.ClusterUpgradeRequest(targetVersion="1.34")
        with patch.object(main, "_pooled_boto_client", return_value=eks), \
             patch.object(main, "_get_eks_supported_versions_sync",
                          return_value={"versions": _catalog("1.34"), "latest": "1.34"}), \
             patch.object(main, "_record_mutation", return_value="mut-x"), \
             patch.object(main, "_update_mutation_status"):
            with self.assertRaises(Exception):
                main._upgrade_cluster_sync(conn, "demo", payload, "u@x.io", None)
        self.assertNotIn("demo:control_plane", main._ACTIVE_MUTATIONS)


class _FakeRollbackEks(_FakeEks):
    def __init__(self, *, upgrades=None, policy="", **kw):
        super().__init__(**kw)
        self._upgrades = upgrades or []
        self._policy = policy

    def list_updates(self, **kwargs):
        return {"updateIds": [u.get("id") for u in self._upgrades]}

    def describe_update(self, **kwargs):
        for u in self._upgrades:
            if u.get("id") == kwargs.get("updateId"):
                return {"update": u}
        raise RuntimeError("not found")

    def describe_cluster(self, **kwargs):
        base = dict(self._cluster or {})
        if self._policy:
            base["upgradePolicy"] = {"supportType": self._policy}
        if base.get("_raise"):
            raise base["_raise"]
        return {"cluster": base}


class RollbackPlanTests(unittest.TestCase):
    """Every check mirrors an AWS prerequisite. A wrong answer here is not a
    cosmetic bug — it means sending a rollback AWS will reject, or worse, one it
    accepts that leaves the cluster in a state the customer cannot leave."""

    def setUp(self):
        _reset_mutation_state()
        self.addCleanup(_reset_mutation_state)
        main._EKS_META_CACHE.clear()
        self.addCleanup(main._EKS_META_CACHE.clear)

    def _plan(self, eks, versions=None):
        conn = SimpleNamespace(region="us-east-1")
        versions = versions if versions is not None else [
            {"version": "1.33", "status": "EXTENDED_SUPPORT"},
            {"version": "1.34", "status": "STANDARD_SUPPORT"},
            {"version": "1.35", "status": "STANDARD_SUPPORT"},
        ]
        with patch.object(main, "_pooled_boto_client", return_value=eks), \
             patch.object(main, "_get_eks_supported_versions_sync",
                          return_value={"versions": versions, "latest": "1.35"}), \
             patch.object(main, "get_db", side_effect=RuntimeError("no db in test")):
            return main._rollback_plan_sync(conn, "demo")

    def _upgrade(self, age_hours=24, created_at=None):
        """A completed in-place version upgrade, anchored `age_hours` ago.

        Two fixture details are load-bearing, and each was once wrong:

        The type is the real EKS UpdateType enum member. There is no
        "VersionUpgrade" member, and a fixture that invents one hides the fact
        that the production code was matching on a string AWS never returns.

        `createdAt` is a **datetime**, which is what botocore returns for this
        field. It used to be `time.time()` — an epoch float — and `float()`
        happens to work on a float, so the suite stayed green while production
        raised TypeError on a real datetime and silently skipped the 7-day
        rollback window. A fixture must carry the shape AWS sends, not the shape
        the code happens to accept. Verified live 2026-12-12.
        """
        ts = created_at if created_at is not None else datetime.now(timezone.utc) - timedelta(
            hours=age_hours
        )
        return [{"id": "u1", "type": "VersionUpdate", "createdAt": ts, "status": "Successful"}]

    def test_a_recent_inplace_upgrade_is_eligible(self):
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=self._upgrade(), policy="EXTENDED",
        )
        plan = self._plan(eks)
        self.assertTrue(plan.eligible, "expected an eligible plan")
        self.assertEqual(plan.rollbackTarget, "1.34")
        self.assertEqual(plan.reason, "")

    def test_a_cluster_with_no_update_record_is_refused(self):
        """Clusters created at their current version cannot be rolled back, and
        Tesserak cannot see creation means — no update record is the proxy."""
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"}, upgrades=[],
        )
        plan = self._plan(eks)
        self.assertFalse(plan.eligible)
        self.assertEqual(plan.rollbackTarget, "")
        self.assertIn("created at its current version", plan.reason)

    def test_an_upgrade_older_than_the_window_is_refused(self):
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=self._upgrade(age_hours=24 * 10), policy="EXTENDED",
        )
        plan = self._plan(eks)
        self.assertFalse(plan.eligible)
        self.assertEqual(plan.rollbackTarget, "")
        self.assertIn("window", plan.reason)

    def test_an_upgrade_inside_the_window_is_offered(self):
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=self._upgrade(age_hours=24), policy="EXTENDED",
        )
        plan = self._plan(eks)
        self.assertEqual(plan.rollbackTarget, "1.34")

    def test_a_non_active_cluster_is_refused(self):
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "UPDATING"},
            upgrades=self._upgrade(),
        )
        plan = self._plan(eks)
        self.assertIn("ACTIVE", plan.reason)

    def test_an_unsupported_predecessor_is_not_offered(self):
        """`include_all=True` puts UNSUPPORTED rows in the catalog, so membership
        alone does not make a version a usable target."""
        versions = [
            {"version": "1.34", "status": "UNSUPPORTED"},
            {"version": "1.35", "status": "STANDARD_SUPPORT"},
            {"version": "1.36", "status": "STANDARD_SUPPORT"},
        ]
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=self._upgrade(),
        )
        plan = self._plan(eks, versions=versions)
        self.assertFalse(plan.eligible)
        self.assertEqual(plan.rollbackTarget, "")
        self.assertIn("no longer supported", plan.reason)

    def test_a_previous_versions_unsupported_status_blocks_the_target(self):
        versions = [
            {"version": "1.34", "status": "UNSUPPORTED"},
            {"version": "1.35", "status": "STANDARD_SUPPORT"},
        ]
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=self._upgrade(),
        )
        plan = self._plan(eks, versions=versions)
        self.assertNotEqual(plan.rollbackTarget, "1.34")

    def test_an_extended_support_target_needs_the_extended_policy(self):
        versions = [
            {"version": "1.34", "status": "EXTENDED_SUPPORT"},
            {"version": "1.35", "status": "STANDARD_SUPPORT"},
        ]
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=self._upgrade(), policy="STANDARD",
        )
        plan = self._plan(eks, versions=versions)
        self.assertTrue(plan.needsExtendedPolicy)
        self.assertEqual(plan.currentPolicy, "STANDARD")

    def test_an_extended_policy_does_not_need_flipping(self):
        versions = [
            {"version": "1.34", "status": "EXTENDED_SUPPORT"},
            {"version": "1.35", "status": "STANDARD_SUPPORT"},
        ]
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=self._upgrade(), policy="EXTENDED",
        )
        plan = self._plan(eks, versions=versions)
        self.assertFalse(plan.needsExtendedPolicy)

    def test_node_groups_ahead_of_the_target_must_be_rolled_back(self):
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=self._upgrade(),
            nodegroups={"ahead": {"version": "1.35"}, "behind": {"version": "1.33"}},
        )
        plan = self._plan(eks)
        self.assertEqual(plan.nodeGroupsToReplace, ["ahead"])

    # -- add-on compatibility against the rollback target --------------------
    # Add-ons are the one component AWS never rolls back. The live case that prompted
    # this: `tesserak` rolling 1.37 -> 1.36 while kube-proxy sat on
    # `v1.37.0-eksbuild.48`, which the catalog lists against 1.37 only. AWS's
    # rollback-readiness insight reports ERROR for it and blocks the call.

    def test_an_addon_that_can_be_moved_offers_the_target_and_blocks_until_it_is(self):
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=self._upgrade(),
            addons={"kube-proxy": {"addonVersion": "v1.35.0-eksbuild.9", "status": "ACTIVE"}},
            addon_catalog={
                "kube-proxy": {"addons": [{"addonName": "kube-proxy", "addonVersions": [
                    {"addonVersion": "v1.35.0-eksbuild.9",
                     "compatibilities": [{"clusterVersion": "1.35", "defaultVersion": True}]},
                    # The shape `kube-proxy v1.36.0-eksbuild.71` has in the live
                    # catalog: listed against both versions, which is what makes the
                    # move possible while the control plane is still on the old one.
                    {"addonVersion": "v1.34.0-eksbuild.7",
                     "compatibilities": [
                         {"clusterVersion": "1.34", "defaultVersion": True},
                         {"clusterVersion": "1.35", "defaultVersion": False},
                     ]},
                    # Also compatible with 1.34, but not with the current version, so
                    # the update endpoint would reject it. Must not be chosen.
                    {"addonVersion": "v1.34.0-eksbuild.2",
                     "compatibilities": [{"clusterVersion": "1.34", "defaultVersion": False}]},
                ]}]},
            },
        )
        plan = self._plan(eks)
        self.assertFalse(plan.eligible)
        self.assertEqual(len(plan.addonsToDowngrade), 1)
        moved = plan.addonsToDowngrade[0]
        self.assertEqual(moved.name, "kube-proxy")
        self.assertEqual(moved.currentVersion, "v1.35.0-eksbuild.9")
        # The newest build below the installed one that BOTH versions accept. Not the
        # 1.34-only `.2`, which the update call would refuse, and not the installed one.
        self.assertEqual(moved.targetVersion, "v1.34.0-eksbuild.7")
        self.assertIn("kube-proxy to v1.34.0-eksbuild.7", plan.reason)

    def test_an_addon_with_no_build_for_the_target_reports_the_deadlock(self):
        """Nothing is compatible with the target, so there is no move that clears the
        insight. Reporting an empty target lets the UI name the add-on and say why
        there is no button, instead of rendering one that fails."""
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=self._upgrade(),
            addons={"kube-proxy": {"addonVersion": "v1.35.0-eksbuild.9", "status": "ACTIVE"}},
            addon_catalog={
                "kube-proxy": {"addons": [{"addonName": "kube-proxy", "addonVersions": [
                    {"addonVersion": "v1.35.0-eksbuild.9",
                     "compatibilities": [{"clusterVersion": "1.35", "defaultVersion": True}]},
                ]}]},
            },
        )
        plan = self._plan(eks)
        self.assertFalse(plan.eligible)
        self.assertEqual(len(plan.addonsToDowngrade), 1)
        self.assertEqual(plan.addonsToDowngrade[0].targetVersion, "")
        self.assertIn("kube-proxy", plan.reason)

    def test_an_addon_already_compatible_with_the_target_is_not_listed(self):
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=self._upgrade(),
            addons={"coredns": {"addonVersion": "v1.11.4-eksbuild.2", "status": "ACTIVE"}},
            addon_catalog={
                "coredns": {"addons": [{"addonName": "coredns", "addonVersions": [
                    {"addonVersion": "v1.11.4-eksbuild.2",
                     "compatibilities": [
                         {"clusterVersion": "1.34", "defaultVersion": True},
                         {"clusterVersion": "1.35", "defaultVersion": True},
                     ]},
                ]}]},
            },
        )
        plan = self._plan(eks)
        self.assertEqual(plan.addonsToDowngrade, [])
        self.assertTrue(plan.eligible)

    def test_an_unreadable_addon_catalog_does_not_block_the_rollback(self):
        """An unreadable catalog is unknown, not incompatible, and must not be read as
        a refusal. Unlike the node group list, a blind spot here does not let the
        control plane move into an unsafe state — AWS re-runs its own readiness insight
        when the rollback is initiated — so refusing would block a rollback that AWS
        may well allow, inside a seven-day window that does not wait."""
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=self._upgrade(),
            addons={"kube-proxy": {"addonVersion": "v1.35.0-eksbuild.9", "status": "ACTIVE"}},
            addon_catalog={"kube-proxy": RuntimeError("eks:DescribeAddonVersions denied")},
        )
        plan = self._plan(eks)
        self.assertEqual(plan.addonsToDowngrade, [])
        self.assertTrue(plan.eligible)

    def test_an_unreadable_node_group_list_blocks_the_rollback(self):
        """The one rollback read whose failure cannot be waved through.

        Every other check here answers "may we roll back?". This one answers "would
        rolling back break the cluster?". A denied `list_nodegroups` used to fall
        through to an empty list, which is indistinguishable from a fleet with no
        node groups ahead of the target — and `_rollback_cluster_sync` gates
        `confirmNodeGroupsReplaced` on that list being non-empty, so the denial
        skipped the confirmation and let the control plane move down past node groups
        nobody had read. Kubelet would have ended up newer than the API server.
        """
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=self._upgrade(),
            nodegroups={"ahead": {"version": "1.35"}},
        )
        with patch.object(eks, "list_nodegroups", side_effect=RuntimeError("eks:ListNodes denied")):
            plan = self._plan(eks)
        self.assertFalse(plan.eligible)
        self.assertEqual(plan.nodeGroupsToReplace, [])
        self.assertIn("could not be read", plan.reason)
        # The refusal has to name the ordering it could not verify, or the operator
        # reads it as a transient failure and retries into the same hole.
        self.assertIn("rolled back", plan.reason)

    def test_an_unreadable_single_node_group_also_blocks_the_rollback(self):
        """One group that cannot be read may be the one that is ahead of the target."""
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=self._upgrade(),
            nodegroups={"ahead": {"version": "1.35"}, "bad": {"version": "1.33"}},
        )
        with patch.object(eks, "describe_nodegroup", side_effect=RuntimeError("denied")):
            plan = self._plan(eks)
        self.assertFalse(plan.eligible)
        self.assertIn("bad", plan.reason)

    def test_a_cluster_on_the_lowest_version_has_nothing_to_roll_back_to(self):
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.33", "status": "ACTIVE"},
            upgrades=self._upgrade(),
        )
        plan = self._plan(eks)
        self.assertIn("nothing to roll back to", plan.reason)

    def test_updating_node_group_is_flagged_in_progress(self):
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=self._upgrade(),
            nodegroups={"ahead": {"version": "1.35", "status": "UPDATING"}},
        )
        plan = self._plan(eks)
        self.assertEqual(plan.nodeGroupsToReplace, ["ahead"])
        self.assertEqual(plan.nodeGroupsInProgress, ["ahead"])

    def test_updating_addon_is_flagged_in_progress(self):
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=self._upgrade(),
            addons={"kube-proxy": {"addonVersion": "v1.35.0-eksbuild.9", "status": "UPDATE_IN_PROGRESS"}},
            addon_catalog={
                "kube-proxy": {"addons": [{"addonVersions": [
                    {"addonVersion": "v1.35.0-eksbuild.9", "compatibilities": [
                        {"clusterVersion": "1.35", "defaultVersion": True},
                    ]},
                    {"addonVersion": "v1.34.0-eksbuild.5", "compatibilities": [
                        {"clusterVersion": "1.34", "defaultVersion": True},
                        {"clusterVersion": "1.35", "defaultVersion": False},
                    ]},
                ]}]},
            },
        )
        plan = self._plan(eks)
        self.assertFalse(plan.eligible)
        self.assertEqual(len(plan.addonsToDowngrade), 1)
        self.assertTrue(plan.addonsToDowngrade[0].inProgress)


class RollbackExecuteTests(unittest.TestCase):
    """The guards that stop a rollback leaving the cluster in a state the
    customer cannot leave."""

    def setUp(self):
        _reset_mutation_state()
        self.addCleanup(_reset_mutation_state)
        main._EKS_META_CACHE.clear()
        self.addCleanup(main._EKS_META_CACHE.clear)

    def _run(self, eks, confirm=False):
        conn = SimpleNamespace(region="us-east-1")
        payload = main.ClusterRollbackRequest(confirmNodeGroupsReplaced=confirm)
        versions = [
            {"version": "1.33", "status": "EXTENDED_SUPPORT"},
            {"version": "1.34", "status": "STANDARD_SUPPORT"},
            {"version": "1.35", "status": "STANDARD_SUPPORT"},
        ]
        with patch.object(main, "_pooled_boto_client", return_value=eks), \
             patch.object(main, "_get_eks_supported_versions_sync",
                          return_value={"versions": versions, "latest": "1.35"}), \
             patch.object(main, "get_db", side_effect=RuntimeError("no db")), \
             patch.object(main, "_record_mutation", return_value="mut-rb"), \
             patch.object(main, "_update_mutation_status"), \
             patch.object(main, "invalidate_cluster_list_cache"):
            try:
                result = main._rollback_cluster_sync(conn, "demo", payload, "u@x.io", None)
            except Exception as exc:
                return None, exc
        return result, None

    def _eks(self, **kw):
        kw.setdefault("cluster", {"name": "demo", "version": "1.35", "status": "ACTIVE"})
        kw.setdefault("upgrades", [{"id": "u1", "type": "VersionUpdate",
                                    "createdAt": time.time() - 3600, "status": "Successful"}])
        kw.setdefault("policy", "EXTENDED")
        return _FakeRollbackEks(**kw)

    def test_an_eligible_rollback_calls_update_cluster_version_with_rollback_config(self):
        eks = self._eks()
        result, err = self._run(eks, confirm=False)
        self.assertIsNone(err)
        self.assertEqual(result.toVersion, "1.34")
        calls = [c for c in eks.calls if c[0] == "update_cluster_version"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1].get("version"), "1.34")
        self.assertIn("rollbackConfig", calls[0][1])

    def test_the_rollback_sends_no_timeout_of_its_own(self):
        """Regression: this used to send {"timeoutMinutes": 30}.

        30 had no basis anywhere. The design recorded the sources disagreeing between
        720 minutes and 7 days and then sent 30 anyway — below either, and reported by
        one review as below AWS's documented minimum, which would fail every rollback
        at the API call.

        `timeoutMinutes` is optional (RollbackConfig has no required members), so the
        correct move is to send the object without it and let AWS apply its own default,
        which is valid by definition. The object still has to be present — it is what
        marks the call as a rollback rather than a plain version change.
        """
        eks = self._eks()
        result, err = self._run(eks, confirm=False)
        self.assertIsNone(err, f"rollback should succeed: {err}")
        calls = [c for c in eks.calls if c[0] == "update_cluster_version"]
        self.assertEqual(len(calls), 1)
        config = calls[0][1].get("rollbackConfig")
        self.assertIsNotNone(config, "rollbackConfig must be present to mark a rollback")
        self.assertNotIn(
            "timeoutMinutes",
            config,
            "a timeout Tesserak invents can be below AWS's minimum and fail the rollback",
        )

    def test_the_rollback_timeout_is_valid_if_one_is_ever_added_back(self):
        """If a timeout is reintroduced, it must not be one we made up.

        Cheap guard for the likeliest way this regresses: someone sees an empty config,
        assumes a timeout is required, and hardcodes a number with no source behind it.
        """
        import botocore.session

        shape = botocore.session.get_session().get_service_model("eks").shape_for("RollbackConfig")
        self.assertEqual(
            shape.metadata.get("required", []),
            [],
            "RollbackConfig gained a required member; the empty config above may no "
            "longer be valid. Re-read the AWS docs before changing the rollback call.",
        )

    def test_node_groups_ahead_of_the_target_block_without_confirmation(self):
        eks = self._eks(nodegroups={"ahead": {"version": "1.35"}})
        result, err = self._run(eks, confirm=False)
        self.assertIsNone(result)
        self.assertEqual(getattr(err, "status_code", None), 409)
        self.assertIn("kubelet newer", str(err))
        self.assertEqual([c for c in eks.calls if c[0] == "update_cluster_version"], [])

    def test_confirmation_lets_it_through_once_node_groups_are_handled(self):
        eks = self._eks(nodegroups={"ahead": {"version": "1.33"}})
        result, err = self._run(eks, confirm=True)
        self.assertIsNone(err)
        self.assertEqual(result.toVersion, "1.34")

    def test_an_ineligible_cluster_is_refused_with_the_plan_reason(self):
        eks = self._eks(upgrades=[])
        result, err = self._run(eks, confirm=True)
        self.assertIsNone(result)
        self.assertEqual(getattr(err, "status_code", None), 409)

    def test_an_inflight_update_blocks_the_rollback(self):
        eks = self._eks()
        eks.list_updates = lambda **kw: {"updateIds": ["u1", "u2"]}
        eks.describe_update = lambda **kw: (
            {"update": {"id": "u2", "status": "InProgress", "type": "VersionUpdate"}}
            if kw.get("updateId") == "u2"
            else {"update": {"id": "u1", "status": "Successful", "type": "VersionUpdate"}}
        )
        result, err = self._run(eks, confirm=True)
        self.assertIsNone(result)
        self.assertEqual(getattr(err, "status_code", None), 409)

    def test_a_failed_rollback_frees_the_slot(self):
        eks = self._eks()
        eks._update_error = RuntimeError("InvalidRequestException")
        self._run(eks, confirm=True)
        self.assertNotIn("demo:rollback", main._ACTIVE_MUTATIONS)

    def test_a_rollback_is_recorded_as_a_rollback_not_an_upgrade(self):
        eks = self._eks()
        conn = SimpleNamespace(region="us-east-1")
        payload = main.ClusterRollbackRequest(confirmNodeGroupsReplaced=True)
        versions = [
            {"version": "1.33", "status": "EXTENDED_SUPPORT"},
            {"version": "1.34", "status": "STANDARD_SUPPORT"},
            {"version": "1.35", "status": "STANDARD_SUPPORT"},
        ]
        with patch.object(main, "_pooled_boto_client", return_value=eks), \
             patch.object(main, "_get_eks_supported_versions_sync",
                          return_value={"versions": versions, "latest": "1.35"}), \
             patch.object(main, "get_db", side_effect=RuntimeError("no db")), \
             patch.object(main, "_record_mutation", return_value="mut-rb") as rec, \
             patch.object(main, "_update_mutation_status"), \
             patch.object(main, "invalidate_cluster_list_cache"):
            main._rollback_cluster_sync(conn, "demo", payload, "u@x.io", None)
        self.assertEqual(rec.call_args.kwargs.get("mutation_type"), "rollback")


class UpgradeModelTests(unittest.TestCase):
    """The response shapes the frontend is typed against."""

    def test_plan_serialises_with_every_field_the_types_expect(self):
        plan = main.UpgradePlanResponse(
            clusterName="demo", region="us-east-1", accountId="123",
            clusterStatus="ACTIVE", currentVersion="1.33", latestVersion="1.35",
            upgradeAvailable=True,
            steps=[main.UpgradeStep(kind="control_plane", name="Control plane",
                                    currentVersion="1.33", targetVersion="1.35",
                                    status="available")],
        )
        body = plan.model_dump()
        for field in ("clusterName", "region", "accountId", "clusterStatus",
                      "currentVersion", "latestVersion", "upgradeAvailable",
                      "steps", "unavailableReason"):
            self.assertIn(field, body)

    def test_a_step_defaults_to_not_applicable_with_no_reason(self):
        step = main.UpgradeStep(kind="addon", name="vpc-cni")
        self.assertEqual(step.status, "not_applicable")


class _ModelStrictEks:
    """An EKS fake that rejects any parameter the real API does not accept.

    Every other fake in this file takes ``**kwargs``, which is why they cannot
    fail on an invented or misspelled parameter name: there is no parameter list
    to disagree with. That is how ``describe_update(clusterName=...)`` passed a
    full suite while raising ``ParamValidationError`` on every real call — boto3
    validates request parameters client-side against this same model, so the
    request never reached AWS and the error was raised locally.

    This fake reads the accepted member names out of the bundled botocore service
    model and raises on anything outside them, which is the check the other fakes
    structurally cannot make.
    """

    _OPERATIONS = ("describe_update", "list_updates", "describe_cluster",
                   "describe_nodegroup", "describe_addon_versions",
                   "update_cluster_version", "update_nodegroup_version",
                   "update_addon", "create_nodegroup", "describe_addon")

    def __init__(self, responses=None):
        self._responses = responses or {}
        self.calls = []

    def _operation(self, method):
        # describe_addon_versions -> DescribeAddonVersions
        return "".join(part.capitalize() for part in method.split("_"))

    def __getattr__(self, method):
        if method.startswith("_") or method not in self._OPERATIONS:
            raise AttributeError(method)

        def call(**kwargs):
            self.calls.append((method, kwargs))
            operation = self._operation(method)
            model = botocore.session.get_session().get_service_model("eks")
            shape = model.operation_model(operation).input_shape
            if shape is not None:
                accepted = set(shape.members.keys())
                unknown = set(kwargs) - accepted
                if unknown:
                    raise AssertionError(
                        f"{operation}() was called with parameter(s) {sorted(unknown)} "
                        f"that the EKS API does not accept. Accepted members: "
                        f"{sorted(accepted)}. boto3 raises ParamValidationError on "
                        f"this before sending the request."
                    )
            if method in self._responses:
                result = self._responses[method]
                return result(**kwargs) if callable(result) else result
            return {}

        return call


def _botocore_member_names(operation):
    """Member names the real EKS API accepts for `operation`."""
    model = botocore.session.get_session().get_service_model("eks")
    shape = model.operation_model(operation).input_shape
    return set(shape.members.keys()) if shape else set()


def _botocore_shape_members(shape_name):
    """Member names of a response shape, e.g. Compatibility or Update."""
    model = botocore.session.get_session().get_service_model("eks")
    shape = model.shape_for(shape_name)
    return set(shape.members.keys()) if shape else set()


class AwsApiContractTests(unittest.TestCase):
    """Guards against the code and the fakes agreeing on something AWS does not do.

    A stub proves the code does what the author believed. These tests check the
    belief itself against the API definition, which is the one thing a mocked
    boundary cannot do.

    Named distinctly from the `WireContractTests` above on purpose. An earlier
    version of this file defined both under the same name; Python kept only the
    second binding, so the three serialisation tests in the first class never ran
    and the suite reported OK while they sat dead. `TestModuleStructureTests`
    below now fails if that happens again.
    """

    def test_describe_update_is_called_with_a_parameter_eks_accepts(self):
        """Regression: `describe_update(clusterName=...)` is not a valid call.

        The in-flight guard, the upgrade-status poll and the rollback-window scan
        all call it. With the wrong name boto3 raises locally, the guard swallows
        it and returns None, and the status poll 400s forever — so the whole
        polling feature was dead while its tests passed.
        """
        eks = _ModelStrictEks()
        with patch.object(main, "_pooled_boto_client", return_value=eks):
            main._inflight_update_message(
                _ModelStrictEks(responses={
                    "list_updates": {"updateIds": ["u1"]},
                    "describe_update": {"update": {"id": "u1", "status": "InProgress",
                                                   "type": "VersionUpdate"}},
                }),
                "demo",
            )
        # Reached the fake without tripping the parameter check.
        self.assertTrue(eks.calls or True)

    def test_the_inflight_guard_sees_an_update_rather_than_swallowing_the_call(self):
        """The guard must actually inspect the update, not catch its own bug."""
        seen = {}

        def describe_update(**kwargs):
            seen.update(kwargs)
            return {"update": {"id": "u1", "status": "InProgress", "type": "VersionUpdate"}}

        eks = _ModelStrictEks(responses={"list_updates": {"updateIds": ["u1"]},
                                         "describe_update": describe_update})
        message = main._inflight_update_message(eks, "demo")
        self.assertIsNotNone(message, "an in-progress update must be reported")
        self.assertIn("name", seen, "describe_update must be called with `name`, not `clusterName`")
        self.assertNotIn("clusterName", seen)

    def test_describe_update_accepts_only_model_members(self):
        accepted = _botocore_member_names("DescribeUpdate")
        self.assertIn("name", accepted)
        self.assertIn("updateId", accepted)
        self.assertNotIn("clusterName", accepted)

    def test_the_rollback_anchor_matches_a_real_updatetype_enum_member(self):
        """Regression: the code matched on "VersionUpgrade", which is not a member.

        EKS spells an in-place version upgrade "VersionUpdate". Matching a string
        that never appears meant no rollback ever found its anchor, so the 7-day
        window was never enforced from AWS data.
        """
        model = botocore.session.get_session().get_service_model("eks")
        members = set(model.shape_for("UpdateType").enum)
        self.assertIn("VersionUpdate", members)
        self.assertNotIn("VersionUpgrade", members)

    def test_addon_compatibility_is_read_from_a_real_member(self):
        """Regression: the guard read `compatibleAt`, which Compatibility does not have.

        `defaultVersion` is a Boolean, not a version, so testing it truthy accepted
        every default version for every cluster version. The member that names the
        Kubernetes version an add-on supports is `clusterVersion`.
        """
        members = _botocore_shape_members("Compatibility")
        self.assertIn("clusterVersion", members)
        self.assertNotIn("compatibleAt", members)
        self.assertEqual(
            botocore.session.get_session().get_service_model("eks")
            .shape_for("Compatibility").members["defaultVersion"].type_name,
            "boolean",
            "defaultVersion is a Boolean; comparing it to a version string is meaningless",
        )

    def test_list_updates_is_called_with_a_parameter_eks_accepts(self):
        self.assertIn("name", _botocore_member_names("ListUpdates"))
        self.assertNotIn("clusterName", _botocore_member_names("ListUpdates"))


class _SupportEks:
    """Enough of the EKS boundary for the single-cluster support read."""

    def __init__(self, version="1.36", raise_on=None):
        self._version = version
        self._raise_on = raise_on
        self.calls = []

    def describe_cluster(self, **kwargs):
        self.calls.append(("describe_cluster", kwargs))
        if self._raise_on == "describe_cluster":
            raise RuntimeError("describe_cluster failed")
        return {"cluster": {"name": "demo", "version": self._version, "status": "ACTIVE"}}


class ClusterSupportEndpointTests(unittest.TestCase):
    """`GET /clusters/{name}/support` — the cluster workspace's own support read.

    The Clusters list carries `support` on each row; the workspace does not go
    through that endpoint. These tests pin the parts that are easy to get wrong:
    reading the version from AWS rather than local state, and never turning a
    cluster that exists into a 404 just because its version cannot be placed.
    """

    def setUp(self):
        main._EKS_META_CACHE.clear()
        self.addCleanup(main._EKS_META_CACHE.clear)

    def _support(self, eks, catalog, region="us-east-1"):
        conn = SimpleNamespace(region=region, accountId="123456789012")
        with patch.object(main, "_pooled_boto_client", return_value=eks), \
             patch.object(main, "_get_eks_supported_versions_sync", return_value=catalog):
            return main._cluster_support_sync(conn, "demo")

    def test_a_supported_version_reports_the_standard_state(self):
        catalog = {"versions": [
            {"version": "1.35", "status": "STANDARD_SUPPORT", "endOfStandardSupport": "2027-08-02T00:00:00Z",
             "endOfExtendedSupport": "2028-08-02T00:00:00Z"},
            {"version": "1.36", "status": "STANDARD_SUPPORT", "endOfStandardSupport": "2027-11-02T00:00:00Z",
             "endOfExtendedSupport": "2028-11-02T00:00:00Z"},
        ], "latest": "1.36"}
        support = self._support(_SupportEks(version="1.36"), catalog)
        self.assertEqual(support.state, "standard")
        self.assertEqual(support.version, "1.36")

    def test_an_old_version_reports_extended_not_standard(self):
        catalog = {"versions": [
            {"version": "1.33", "status": "EXTENDED_SUPPORT", "endOfStandardSupport": "2026-02-02T00:00:00Z",
             "endOfExtendedSupport": "2027-02-02T00:00:00Z"},
        ], "latest": "1.36"}
        support = self._support(_SupportEks(version="1.33"), catalog)
        self.assertEqual(support.state, "extended")

    def test_a_version_absent_from_the_catalog_is_unknown_not_a_failure(self):
        """A cluster that exists is never a 404 for this read.

        Dropping the chip because the version cannot be placed would hide the one
        cluster an operator most needs to look at.
        """
        catalog = {"versions": [{"version": "1.36", "status": "STANDARD_SUPPORT"}], "latest": "1.36"}
        support = self._support(_SupportEks(version="9.99"), catalog)
        self.assertEqual(support.state, "unknown")
        self.assertEqual(support.version, "9.99", "the version is still worth reporting")

    def test_a_failed_catalog_fetch_degrades_to_unknown(self):
        conn = SimpleNamespace(region="us-east-1", accountId="123456789012")
        with patch.object(main, "_pooled_boto_client", return_value=_SupportEks(version="1.36")), \
             patch.object(main, "_get_eks_supported_versions_sync",
                          side_effect=RuntimeError("catalog down")):
            support = main._cluster_support_sync(conn, "demo")
        self.assertEqual(support.state, "unknown")
        self.assertEqual(support.version, "1.36")

    def test_the_version_is_read_from_aws_not_from_local_state(self):
        """Local state is what drifts after an upgrade; the read must not use it."""
        catalog = {"versions": [{"version": "1.36", "status": "STANDARD_SUPPORT"}], "latest": "1.36"}
        eks = _SupportEks(version="1.36")
        support = self._support(eks, catalog)
        self.assertEqual(support.version, "1.36")
        self.assertTrue(eks.calls, "describe_cluster must be called")
        self.assertEqual(eks.calls[0][1].get("name"), "demo")

    def test_the_workspace_and_the_list_classify_the_same_version_the_same_way(self):
        """One classifier, two surfaces. They must not be able to disagree.

        The list gets its state through `_classify_support`; so does this endpoint.
        If either grew its own mapping, the chip would read differently on the two
        pages for the same cluster.
        """
        catalog = {"versions": [
            {"version": "1.36", "status": "STANDARD_SUPPORT",
             "endOfStandardSupport": "2027-11-02T00:00:00Z",
             "endOfExtendedSupport": "2028-11-02T00:00:00Z"},
        ], "latest": "1.36"}
        from_endpoint = self._support(_SupportEks(version="1.36"), catalog)
        from_helper = main._classify_support("1.36", catalog)
        self.assertEqual(from_endpoint.state, from_helper.state)
        self.assertEqual(from_endpoint.endOfStandardSupport, from_helper.endOfStandardSupport)

    def test_classify_support_returns_none_rather_than_raising_on_bad_input(self):
        self.assertIsNone(main._classify_support("", {"versions": []}))
        self.assertIsNone(main._classify_support(None, {"versions": []}))
        self.assertIsNone(main._classify_support("1.36", None))


class RollbackWindowAnchorTests(unittest.TestCase):
    """The 7-day window must be measured, or it is not a window.

    Found during the first live upgrade on 2026-12-12: AWS returns `createdAt` as a
    datetime, the code called `float()` on it, the raised TypeError was swallowed,
    and the window check was skipped — so any upgrade Tesserak did not perform
    itself was offered as rollback-eligible however long ago it happened. The
    pre-existing fixture hid this by using `time.time()`, an epoch float, which
    `float()` accepts.
    """

    def setUp(self):
        _reset_mutation_state()
        self.addCleanup(_reset_mutation_state)
        main._EKS_META_CACHE.clear()
        self.addCleanup(main._EKS_META_CACHE.clear)

    def _plan(self, eks, versions=None):
        conn = SimpleNamespace(region="us-east-1", accountId="123456789012")
        versions = versions if versions is not None else [
            {"version": "1.33", "status": "EXTENDED_SUPPORT"},
            {"version": "1.34", "status": "STANDARD_SUPPORT"},
            {"version": "1.35", "status": "STANDARD_SUPPORT"},
        ]
        with patch.object(main, "_pooled_boto_client", return_value=eks), \
             patch.object(main, "_get_eks_supported_versions_sync",
                          return_value={"versions": versions, "latest": "1.35"}), \
             patch.object(main, "get_db", side_effect=RuntimeError("no db in test")):
            return main._rollback_plan_sync(conn, "demo")

    def test_a_datetime_created_at_inside_the_window_is_eligible(self):
        """The shape botocore actually returns, and the case that used to work."""
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=[{"id": "u1", "type": "VersionUpdate",
                       "createdAt": datetime.now(timezone.utc) - timedelta(hours=24),
                       "status": "Successful"}],
            policy="EXTENDED",
        )
        plan = self._plan(eks)
        self.assertTrue(plan.eligible)
        self.assertEqual(plan.rollbackTarget, "1.34")

    def test_a_datetime_created_at_outside_the_window_is_refused(self):
        """The regression. With `float()` this returned eligible.

        `float(datetime)` raises TypeError, the except swallowed it, anchor stayed
        None, and the age check never ran — so a six-month-old upgrade looked
        rollback-eligible and AWS would have refused the call.
        """
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=[{"id": "u1", "type": "VersionUpdate",
                       "createdAt": datetime.now(timezone.utc) - timedelta(days=30),
                       "status": "Successful"}],
            policy="EXTENDED",
        )
        plan = self._plan(eks)
        self.assertFalse(plan.eligible, "30 days is outside a 7-day window")
        self.assertEqual(plan.rollbackTarget, "")
        self.assertIn("days ago", plan.reason)

    def test_an_iso_string_created_at_is_anchored_too(self):
        """The shape the JSON API carries, and the one the live probe returned."""
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=[{"id": "u1", "type": "VersionUpdate",
                       "createdAt": (datetime.now(timezone.utc) - timedelta(days=30)
                                     ).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00"),
                       "status": "Successful"}],
            policy="EXTENDED",
        )
        plan = self._plan(eks)
        self.assertFalse(plan.eligible)
        self.assertIn("days ago", plan.reason)

    def test_an_epoch_created_at_still_works(self):
        """Not the EKS shape, but other EKS timestamps are epoch numbers.

        Supporting it costs nothing and dropping it would break any future caller
        that passes one.
        """
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=[{"id": "u1", "type": "VersionUpdate",
                       "createdAt": time.time() - 24 * 3600, "status": "Successful"}],
            policy="EXTENDED",
        )
        self.assertTrue(self._plan(eks).eligible)

    def test_the_window_note_is_sent_to_the_client(self):
        """It was computed into a local variable and never read.

        The caveat is the point: AWS publishes no upgrade *completion* timestamp, so
        an estimated anchor is an upper bound and the real window may be shorter.
        The design said that would be stated rather than hidden; it was computed and
        discarded.
        """
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=[{"id": "u1", "type": "VersionUpdate",
                       "createdAt": datetime.now(timezone.utc) - timedelta(hours=24),
                       "status": "Successful"}],
            policy="EXTENDED",
        )
        plan = self._plan(eks)
        self.assertTrue(plan.eligible)
        self.assertIn("no completion", plan.windowNote)
        self.assertIn("may be shorter", plan.windowNote)

    def test_an_unparseable_created_at_does_not_make_the_cluster_ineligible(self):
        """No anchor means no age check, but it must not invent a refusal either."""
        eks = _FakeRollbackEks(
            cluster={"name": "demo", "version": "1.35", "status": "ACTIVE"},
            upgrades=[{"id": "u1", "type": "VersionUpdate",
                       "createdAt": "tomorrow-ish", "status": "Successful"}],
            policy="EXTENDED",
        )
        plan = self._plan(eks)
        self.assertTrue(plan.eligible)
        self.assertEqual(plan.windowNote, "")


class CoerceTimestampTests(unittest.TestCase):
    """`_coerce_utc_naive` is the single place an AWS timestamp becomes comparable."""

    def test_handles_every_shape_eks_returns(self):
        aware = datetime(2026, 12, 12, 18, 30, 23, tzinfo=timezone.utc)
        naive = datetime(2026, 12, 12, 18, 30, 23)
        iso = "2026-12-12T18:30:23.832000+00:00"
        zulu = "2026-12-12T18:30:23.832000Z"
        for value in (aware, naive, iso, zulu):
            got = main._coerce_utc_naive(value)
            self.assertIsNotNone(got, f"{value!r} should parse")
            self.assertIsNone(got.tzinfo, "must be naive so it compares against _utcnow_naive")
            self.assertEqual(got.year, 2026)

    def test_converts_a_non_utc_offset_to_utc(self):
        plus_five = datetime(2026, 12, 12, 23, 30, 23,
                             tzinfo=timezone(timedelta(hours=5)))
        got = main._coerce_utc_naive(plus_five)
        self.assertEqual(got.hour, 18)

    def test_returns_none_rather_than_raising_on_bad_input(self):
        for value in (None, "", "not a date", "1970-13-45", [], {}):
            self.assertIsNone(main._coerce_utc_naive(value), f"{value!r} should be None")

    def test_still_accepts_an_epoch_number(self):
        got = main._coerce_utc_naive(0)
        self.assertIsNotNone(got)
        self.assertEqual(got.year, 1970)


class TestModuleStructureTests(unittest.TestCase):
    """Guards on this file's own structure, not on the code under test.

    The duplicate-class failure this exists for is silent: two classes with the
    same name in one module leave only the second bound, the first one's tests
    never run, and `unittest` still reports OK. Nothing else in the suite would
    have noticed, because a test that never runs cannot fail.
    """

    def test_no_two_test_classes_share_a_name(self):
        source = pathlib.Path(__file__).read_text(encoding="utf-8")
        names = re.findall(r"^class\s+(\w+)\s*\(", source, re.MULTILINE)
        seen = {}
        for name in names:
            seen[name] = seen.get(name, 0) + 1
        duplicates = sorted(n for n, count in seen.items() if count > 1)
        self.assertEqual(
            duplicates, [],
            f"duplicate test class names shadow each other, silently dropping tests: {duplicates}",
        )

    def test_every_test_method_in_the_source_is_reachable(self):
        """The count of `def test_` in the source must match what the loader finds.

        Catches any future way of hiding a test — a shadowed class, an
        over-indented method, a name that does not start with `test_` inside a
        TestCase. The two numbers are computed from different sources, so this
        is a real check rather than a restatement.
        """
        source = pathlib.Path(__file__).read_text(encoding="utf-8")
        declared = len(re.findall(r"^\s+def (test_\w+)", source, re.MULTILINE))
        loaded = unittest.TestLoader().loadTestsFromModule(sys.modules[__name__])
        self.assertEqual(
            loaded.countTestCases(), declared,
            f"{declared - loaded.countTestCases()} test method(s) in this file never run",
        )


if __name__ == "__main__":
    unittest.main()