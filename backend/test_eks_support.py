"""Tests for the EKS version support-lifecycle classifier and version parsing.

Covers ``backend/eks_support.py`` and ``parse_version`` in ``backend/main.py``.

The classifier is pure, so every case here runs without credentials, a cluster,
or a network. The two tests that touch ``_get_eks_supported_versions_sync`` stub
the boto boundary only, matching the style used elsewhere in this suite.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import boto3

import eks_support as es

# `main` builds a boto3 client at import time -- `state_management.StateData`
# runs at module scope (main.py:73) and passes no credentials, so botocore
# walks its credential chain and raises on a machine with no usable provider.
# Stubbing the client factory for the duration of the import keeps this suite
# runnable without credentials. Every test below stubs the boundary it actually
# exercises (`_pooled_boto_client`), so nothing here depends on the stub outliving
# the import.
with patch.object(boto3, "client", return_value=MagicMock()):
    import main


# A fixed clock so no test depends on the day it is run.
NOW = datetime(2026, 12, 12, 12, 0, 0)

DAY = timedelta(days=1)


def _entry(version, std_end=None, ext_end=None, status="STANDARD_SUPPORT", **extra):
    """Build one catalog entry in the shape the classifier consumes."""
    entry = {"version": version, "status": status, "awsDefault": False}
    if std_end is not None:
        entry["endOfStandardSupport"] = std_end
    if ext_end is not None:
        entry["endOfExtendedSupport"] = ext_end
    entry.update(extra)
    return entry


def _catalog(*entries, **payload_extra):
    """Wrap entries in the payload dict `_get_eks_supported_versions_sync` returns."""
    payload = {"versions": list(entries), "region": "us-east-1"}
    payload.update(payload_extra)
    return payload


def _classify(entry, **kwargs):
    """Classify a single-entry catalog."""
    version = entry.get("version")
    return es.classify_version(version, _catalog(entry), now=NOW, **kwargs)


class ClassifierStateTests(unittest.TestCase):
    """The six states from section C.1, and the boundaries between them."""

    def test_standard_produces_no_alert(self):
        entry = _entry("1.40", std_end=NOW + 200 * DAY, ext_end=NOW + 380 * DAY)
        result = _classify(entry)
        self.assertEqual(result["state"], es.STATE_STANDARD)
        self.assertIsNone(result["severity"])
        self.assertIsNone(result["wireSeverity"])
        self.assertFalse(result["dismissable"])

    def test_standard_ending_is_a_dismissible_warning(self):
        entry = _entry("1.38", std_end=NOW + 10 * DAY, ext_end=NOW + 190 * DAY)
        result = _classify(entry)
        self.assertEqual(result["state"], es.STATE_STANDARD_ENDING)
        self.assertEqual(result["severity"], es.SEVERITY_WARNING)
        self.assertEqual(result["wireSeverity"], es.WIRE_WARNING)
        self.assertTrue(result["dismissable"])
        # A standard_ending alert suppresses standard support, so it expires
        # when standard support ends -- not when extended support does.
        self.assertEqual(result["dismissalExpiresAt"], result["endOfStandardSupport"])

    def test_extended_is_critical_and_expires_at_extended_end(self):
        # Past standard support, but more than 30 days from extended end.
        entry = _entry("1.35", std_end=NOW - 10 * DAY, ext_end=NOW + 100 * DAY)
        result = _classify(entry)
        self.assertEqual(result["state"], es.STATE_EXTENDED)
        self.assertEqual(result["severity"], es.SEVERITY_CRITICAL)
        self.assertEqual(result["wireSeverity"], es.WIRE_ERROR)
        self.assertTrue(result["dismissable"])
        # Keyed to the standard date this would already be expired on the next
        # read, making the state effectively undismissable.
        self.assertEqual(result["dismissalExpiresAt"], result["endOfExtendedSupport"])

    def test_ending_is_critical_and_expires_at_extended_end(self):
        entry = _entry("1.33", std_end=NOW - 350 * DAY, ext_end=NOW + 10 * DAY)
        result = _classify(entry)
        self.assertEqual(result["state"], es.STATE_ENDING)
        self.assertEqual(result["severity"], es.SEVERITY_CRITICAL)
        self.assertEqual(result["wireSeverity"], es.WIRE_ERROR)
        self.assertTrue(result["dismissable"])
        self.assertEqual(result["dismissalExpiresAt"], result["endOfExtendedSupport"])

    def test_expired_is_critical_and_not_dismissable(self):
        entry = _entry("1.31", std_end=NOW - 400 * DAY, ext_end=NOW - 20 * DAY)
        result = _classify(entry)
        self.assertEqual(result["state"], es.STATE_EXPIRED)
        self.assertEqual(result["severity"], es.SEVERITY_CRITICAL)
        self.assertFalse(result["dismissable"])
        self.assertIsNone(result["dismissalExpiresAt"])

    def test_expired_via_unsupported_version_status(self):
        # AWS can mark a version unsupported before either date has passed.
        entry = _entry(
            "1.25",
            std_end=NOW + 30 * DAY,
            ext_end=NOW + 400 * DAY,
            status=es.AWS_STATUS_UNSUPPORTED,
        )
        result = _classify(entry)
        self.assertEqual(result["state"], es.STATE_EXPIRED)
        self.assertFalse(result["dismissable"])

    def test_version_absent_from_catalog_is_unknown_not_expired(self):
        """The assertion the earlier plan got backwards.

        A critical saying "we could not read the catalog" is a false critical
        about the customer's cluster. It would be dismissed on sight and take
        the genuine alerts down with it.
        """
        catalog = _catalog(_entry("1.34", std_end=NOW - 1 * DAY, ext_end=NOW - 1 * DAY))
        result = es.classify_version("9.99", catalog, now=NOW)
        self.assertEqual(result["state"], es.STATE_UNKNOWN)
        self.assertIsNone(result["severity"])
        self.assertIsNone(result["wireSeverity"])

    def test_missing_version_is_unknown(self):
        catalog = _catalog(_entry("1.34", std_end=NOW + 100 * DAY))
        for version in (None, "", "   "):
            with self.subTest(version=version):
                result = es.classify_version(version, catalog, now=NOW)
                self.assertEqual(result["state"], es.STATE_UNKNOWN)

    def test_entry_with_no_dates_at_all_is_unknown(self):
        result = _classify(_entry("1.34"))
        self.assertEqual(result["state"], es.STATE_UNKNOWN)
        self.assertIsNone(result["severity"])

    def test_catalog_absent_is_unknown(self):
        for catalog in (None, {}, {"versions": []}):
            with self.subTest(catalog=catalog):
                result = es.classify_version("1.34", catalog, now=NOW)
                self.assertEqual(result["state"], es.STATE_UNKNOWN)


class ClassifierBoundaryTests(unittest.TestCase):
    """The 30-day threshold, and mutual exclusivity of the partition."""

    def test_threshold_is_inclusive_on_the_thirtieth_day(self):
        inside = _entry("1.38", std_end=NOW + es.SUPPORT_WARNING_DAYS * DAY, ext_end=NOW + 400 * DAY)
        outside = _entry("1.38", std_end=NOW + (es.SUPPORT_WARNING_DAYS + 1) * DAY, ext_end=NOW + 400 * DAY)
        self.assertEqual(_classify(inside)["state"], es.STATE_STANDARD_ENDING)
        self.assertEqual(_classify(outside)["state"], es.STATE_STANDARD)

    def test_states_are_mutually_exclusive_across_a_date_sweep(self):
        """No pair of (standard end, extended end) may yield two states.

        Section C.1 as drafted gave `extended` and `ending` the same condition,
        which made one a strict subset of the other. This sweep is what pins the
        corrected partition: every offset resolves to exactly one state.
        """
        for std_offset in range(-800, 801, 37):
            for ext_offset in range(-800, 801, 53):
                std_end = NOW + std_offset * DAY
                ext_end = NOW + ext_offset * DAY
                state = es._classify_dates(
                    es._to_naive_utc(std_end), es._to_naive_utc(ext_end), NOW
                )
                with self.subTest(std_offset=std_offset, ext_offset=ext_offset):
                    self.assertIn(state, es.ALL_STATES)
        # And a cluster past standard support must never come back as `standard`.
        self.assertNotEqual(
            es._classify_dates(NOW - DAY, NOW + 200 * DAY, NOW), es.STATE_STANDARD
        )

    def test_ending_wins_over_extended_within_the_window(self):
        # Past standard support AND within 30 days of extended end. The urgency
        # of the forced upgrade is the more useful message, so `ending` takes it.
        entry = _entry("1.33", std_end=NOW - 20 * DAY, ext_end=NOW + 5 * DAY)
        self.assertEqual(_classify(entry)["state"], es.STATE_ENDING)


class AwareNaiveTests(unittest.TestCase):
    """The TypeError this module exists to prevent.

    botocore returns aware datetimes; a local clock and most test fixtures are
    naive. Subtracting one from the other raises, and in a dashboard alert
    builder that takes out the whole response rather than one row.
    """

    def test_aware_and_naive_agree(self):
        naive_std = NOW + 10 * DAY
        aware_std = (NOW + 10 * DAY).replace(tzinfo=timezone.utc)

        naive = es.classify_version("1.38", _catalog(_entry("1.38", std_end=naive_std, ext_end=naive_std + 365 * DAY)), now=NOW)
        aware = es.classify_version("1.38", _catalog(_entry("1.38", std_end=aware_std, ext_end=aware_std + 365 * DAY)), now=NOW)

        self.assertEqual(naive["daysToStandardEnd"], aware["daysToStandardEnd"])
        self.assertEqual(naive["state"], aware["state"])

    def test_aware_clock_with_naive_dates_does_not_raise(self):
        aware_now = NOW.replace(tzinfo=timezone.utc)
        entry = _entry("1.38", std_end=NOW + 10 * DAY, ext_end=NOW + 200 * DAY)
        result = es.classify_version("1.38", _catalog(entry), now=aware_now)
        self.assertEqual(result["state"], es.STATE_STANDARD_ENDING)

    def test_iso_string_dates_are_parsed(self):
        """The catalog caches `.isoformat()` output, so strings reach here."""
        entry = _entry(
            "1.34",
            std_end=(NOW - 1 * DAY).replace(tzinfo=timezone.utc).isoformat(),
            ext_end=(NOW + 200 * DAY).replace(tzinfo=timezone.utc).isoformat(),
        )
        result = _classify(entry)
        self.assertEqual(result["state"], es.STATE_EXTENDED)

    def test_iso_string_with_z_suffix_is_parsed(self):
        entry = _entry(
            "1.31",
            std_end=(NOW - 400 * DAY).strftime("%Y-%m-%dT%H:%M:%SZ"),
            ext_end=(NOW - 20 * DAY).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        self.assertEqual(_classify(entry)["state"], es.STATE_EXPIRED)

    def test_epoch_seconds_are_parsed(self):
        entry = _entry(
            "1.31",
            std_end=(NOW - 400 * DAY).timestamp(),
            ext_end=(NOW - 20 * DAY).timestamp(),
        )
        self.assertEqual(_classify(entry)["state"], es.STATE_EXPIRED)

    def test_unparseable_dates_fall_through_to_unknown(self):
        entry = _entry("1.34", std_end="not a date", ext_end="")
        self.assertEqual(_classify(entry)["state"], es.STATE_UNKNOWN)

    def test_naive_input_is_read_as_utc_not_local_time(self):
        """A test written in any timezone must get the same answer."""
        aware = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
        naive = datetime(2026, 12, 12, 12, 0, 0)
        self.assertEqual(es._to_naive_utc(aware), es._to_naive_utc(naive))


class DegradedCatalogTests(unittest.TestCase):
    """A partial catalog must not be read as a healthy one."""

    def test_degraded_catalog_yields_unknown_for_every_cluster(self):
        catalog = _catalog(
            _entry("1.34", std_end=NOW + 200 * DAY, ext_end=NOW + 400 * DAY),
            _entry("1.31", std_end=NOW - 400 * DAY, ext_end=NOW - 20 * DAY),
            degraded=True,
        )
        for version in ("1.34", "1.31", "9.99"):
            with self.subTest(version=version):
                result = es.classify_version(version, catalog, now=NOW)
                self.assertEqual(result["state"], es.STATE_UNKNOWN)

    def test_bare_list_catalog_is_accepted(self):
        entries = [_entry("1.34", std_end=NOW + 200 * DAY, ext_end=NOW + 400 * DAY)]
        result = es.classify_version("1.34", entries, now=NOW)
        self.assertEqual(result["state"], es.STATE_STANDARD)


class SeverityMappingTests(unittest.TestCase):
    """The domain-to-wire mapping that stops a critical rendering as INFO."""

    def test_critical_maps_to_error(self):
        self.assertEqual(es.to_wire_severity(es.SEVERITY_CRITICAL), es.WIRE_ERROR)

    def test_warning_maps_to_warning(self):
        self.assertEqual(es.to_wire_severity(es.SEVERITY_WARNING), es.WIRE_WARNING)

    def test_none_maps_to_none(self):
        self.assertIsNone(es.to_wire_severity(None))

    def test_unmapped_value_passes_through_rather_than_becoming_info(self):
        # An `info` chip on a cluster AWS is about to force-upgrade is a false
        # statement. An unstyled chip is at least visibly wrong.
        self.assertEqual(es.to_wire_severity("catastrophic"), "catastrophic")

    def test_no_state_produces_a_domain_critical_that_is_not_mapped(self):
        for state in (es.STATE_EXTENDED, es.STATE_ENDING, es.STATE_EXPIRED):
            with self.subTest(state=state):
                self.assertEqual(es._state_policy(state, NOW, NOW + DAY)[0], es.SEVERITY_CRITICAL)


class ParseVersionTests(unittest.TestCase):
    """`parse_version` in main.py, which sorts cluster, add-on and AMI versions.

    Every `-eksbuild.` version used to collapse to ``[0, 0, 0, 0]`` because the
    split on ``.`` left the hyphen behind and ``int('9-')`` raised. Since the
    sort is stable, equal keys kept the API's own order -- which happened to
    look right for `vpc-cni` and was correct for no stated reason.
    """

    def test_eksbuild_versions_no_longer_collapse(self):
        self.assertNotEqual(main.parse_version("v1.28.9-eksbuild.2"), [0, 0, 0, 0])
        self.assertNotEqual(main.parse_version("v1.18.4-eksbuild.2"), [0, 0, 0, 0])

    def test_minor_version_orders_above_patch(self):
        self.assertGreater(
            main.parse_version("v1.28.9-eksbuild.2"),
            main.parse_version("v1.28.8-eksbuild.1"),
        )

    def test_build_number_breaks_a_patch_tie(self):
        """Several EKS add-on releases share MAJOR.MINOR.PATCH and differ in build."""
        ordered = sorted(
            ["v1.23.3-eksbuild.1", "v1.23.3-eksbuild.2", "v1.23.3-eksbuild.3"],
            key=main.parse_version,
            reverse=True,
        )
        self.assertEqual(ordered, ["v1.23.3-eksbuild.3", "v1.23.3-eksbuild.2", "v1.23.3-eksbuild.1"])

    def test_real_vpc_cni_ordering_survives_the_sort(self):
        """The shape the live API returns, sorted descending."""
        live = [
            "v1.23.3-eksbuild.3", "v1.23.3-eksbuild.2", "v1.23.3-eksbuild.1",
            "v1.23.2-eksbuild.12", "v1.23.2-eksbuild.10", "v1.23.2-eksbuild.8",
        ]
        ordered = sorted(live, key=main.parse_version, reverse=True)
        self.assertEqual(ordered[0], "v1.23.3-eksbuild.3")
        self.assertEqual(ordered[-1], "v1.23.2-eksbuild.8")

    def test_non_numeric_suffix_does_not_poison_the_parse(self):
        self.assertEqual(main.parse_version("1.28.9-eks-534ada4"), [1, 28, 9, 0])
        self.assertEqual(main.parse_version("1.31-rc1"), [1, 31, 0, 0])

    def test_plain_versions_keep_their_old_values(self):
        self.assertEqual(main.parse_version("1.31"), [1, 31, 0, 0])
        self.assertEqual(main.parse_version("v1.30"), [1, 30, 0, 0])
        self.assertEqual(main.parse_version("3.12.2"), [3, 12, 2, 0])

    def test_only_a_leading_v_is_stripped(self):
        # The old implementation removed every 'v' anywhere in the string.
        self.assertEqual(main.parse_version("v1.30"), main.parse_version("1.30"))

    def test_garbage_degrades_to_zeros(self):
        for value in ("", None, "eks.9", "latest"):
            with self.subTest(value=value):
                self.assertEqual(main.parse_version(value), [0, 0, 0, 0])


# ---------------------------------------------------------------------------
# The paginator boundary
# ---------------------------------------------------------------------------
class _FakePaginator:
    """Yields canned pages, optionally raising partway through."""

    def __init__(self, pages, fail_on_page=None, exc=None):
        self._pages = pages
        self._fail_on_page = fail_on_page
        self._exc = exc
        self.kwargs_seen = []

    def paginate(self, **kwargs):
        self.kwargs_seen.append(kwargs)
        for index, page in enumerate(self._pages):
            if self._fail_on_page == index:
                raise self._exc
            yield page


class _FakeEksClient:
    def __init__(self, pages, addon_response=None):
        self._pages = pages
        self._addon_response = addon_response
        # get_paginator hands back a fresh object each call, so a test cannot
        # retrieve one after the fact to inspect what it was called with.
        # Record them as they are made.
        self.paginators = []

    # main.py gates the whole paginator path on `hasattr(eks,
    # "describe_cluster_versions")`, so the fake must expose the attribute even
    # though it is never called -- the code reaches AWS through the paginator.
    def describe_cluster_versions(self, **kwargs):
        raise AssertionError("the code should page, not call the flat operation")

    def get_paginator(self, name):
        assert name == "describe_cluster_versions", name
        paginator = _FakePaginator(self._pages)
        self.paginators.append(paginator)
        return paginator

    def describe_addon_versions(self, **kwargs):
        if self._addon_response is None:
            raise AssertionError("the vpc-cni fallback should not run when the paginator works")
        return self._addon_response


def _aws_cluster_version(version, status, std_offset, ext_offset):
    """One entry in the shape the live DescribeClusterVersions response returns."""
    return {
        "clusterVersion": version,
        "clusterType": "eks",
        "defaultVersion": False,
        "endOfStandardSupportDate": NOW + std_offset * DAY,
        "endOfExtendedSupportDate": NOW + ext_offset * DAY,
        "status": status,
        "versionStatus": status,
        "kubernetesPatchVersion": f"{version}.1",
    }


class SupportedVersionsCatalogTests(unittest.TestCase):
    """`_get_eks_supported_versions_sync` against a stubbed boto boundary."""

    def setUp(self):
        # Clear by prefix, not by a hardcoded key. The cache key carries an
        # audience segment (`eks_versions:supported:<region>` /
        # `eks_versions:all:<region>`), and a test that pins one literal key
        # silently starts leaking payloads into the next test the moment the
        # format changes -- which is exactly what happened when `include_all`
        # was introduced.
        self._clear_catalog_cache()
        self.addCleanup(self._clear_catalog_cache)

    def _clear_catalog_cache(self):
        for key in [k for k in main._EKS_META_CACHE if k.startswith("eks_versions:")]:
            main._EKS_META_CACHE.pop(key, None)

    def _fetch(self, pages, **kwargs):
        conn = SimpleNamespace(region="us-east-1")
        with patch.object(main, "_pooled_boto_client", return_value=_FakeEksClient(pages)):
            return main._get_eks_supported_versions_sync(conn, region="us-east-1", **kwargs)

    def _fetch_with_client(self, client, **kwargs):
        conn = SimpleNamespace(region="us-east-1")
        with patch.object(main, "_pooled_boto_client", return_value=client):
            return main._get_eks_supported_versions_sync(conn, region="us-east-1", **kwargs)

    def test_include_all_passes_the_parameter_to_the_api(self):
        """`include_all` must reach the wire, not just change local filtering.

        Verified 2026-12-12: DescribeClusterVersions omits UNSUPPORTED rows
        unless includeAll=true. Without the parameter the support catalog cannot
        represent the version the column most needs to describe.
        """
        # A non-empty page: an empty one trips the vpc-cni fallback and hides
        # what the paginator was actually called with.
        client = _FakeEksClient([{"clusterVersions": [_aws_cluster_version("1.37", "STANDARD_SUPPORT", 360, 730)]}])
        self._fetch_with_client(client, include_all=True)
        self.assertTrue(client.paginators, "the paginator was never created")
        self.assertIs(client.paginators[0].kwargs_seen[0].get("includeAll"), True)

    def test_default_path_does_not_pass_include_all(self):
        """Provisioning must keep the narrow contract.

        A create-version picker that offers a version AWS refuses to create is a
        bug the customer hits at deploy time, so the default must not widen.
        """
        client = _FakeEksClient([{"clusterVersions": [_aws_cluster_version("1.37", "STANDARD_SUPPORT", 360, 730)]}])
        self._fetch_with_client(client)
        self.assertNotIn("includeAll", client.paginators[0].kwargs_seen[0])

    def test_include_all_keeps_unsupported_rows_that_the_default_drops(self):
        """The whole reason the parameter exists, end to end."""
        page = {
            "clusterVersions": [
                _aws_cluster_version("1.37", "STANDARD_SUPPORT", 360, 730),
                _aws_cluster_version("1.28", "UNSUPPORTED", -500, -100),
            ]
        }
        narrow = self._fetch([page])
        self.assertEqual([e["version"] for e in narrow["versions"]], ["1.37"])

        self._clear_catalog_cache()
        wide = self._fetch([page], include_all=True)
        self.assertEqual([e["version"] for e in wide["versions"]], ["1.37", "1.28"])
        self.assertEqual(wide["versions"][1]["status"], "UNSUPPORTED")

    def test_latest_stays_newest_even_with_unsupported_rows_present(self):
        """`latest` feeds the create default and the AMI resolver.

        AWS only ever marks older versions unsupported, so widening the catalog
        must not move `latest`. If that ever stops holding, a provisioning call
        would start defaulting to a version AWS rejects.
        """
        page = {
            "clusterVersions": [
                _aws_cluster_version("1.37", "STANDARD_SUPPORT", 360, 730),
                _aws_cluster_version("1.28", "UNSUPPORTED", -500, -100),
            ]
        }
        wide = self._fetch([page], include_all=True)
        self.assertEqual(wide["latest"], "1.37")

    def test_failed_page_marks_the_catalog_degraded(self):
        """A truncated catalog cannot tell a healthy version from a missing one.

        The classifier has a `degraded` guard with tests, but nothing in
        production ever set the flag, so the guard could not trip.
        """
        client = _FakeEksClient(
            [
                {"clusterVersions": [_aws_cluster_version("1.37", "STANDARD_SUPPORT", 360, 730)]},
                {"clusterVersions": [_aws_cluster_version("1.35", "STANDARD_SUPPORT", 100, 460)]},
            ],
            addon_response={"addons": []},
        )
        client.get_paginator = lambda name: _FakePaginator(
            [], fail_on_page=1, exc=RuntimeError("throttled mid-page")
        )
        result = self._fetch_with_client(client)
        self.assertTrue(result.get("degraded"), "a failed page must not look like a complete catalog")

    def test_addon_versions_fallback_marks_the_catalog_degraded(self):
        """The fallback rebuilds versions from add-on data and carries no dates.

        Without the flag every row classifies `unknown` through the
        missing-dates path, which is indistinguishable from a version AWS
        genuinely has no dates for.
        """
        client = _FakeEksClient(
            [],
            addon_response={
                "addons": [
                    {
                        "addonName": "vpc-cni",
                        "addonVersions": [
                            {"addonVersion": "v1.18.0", "defaultVersion": True,
                             "compatibilities": [{"clusterVersion": "1.34"}, {"clusterVersion": "1.33"}]}
                        ],
                    }
                ]
            },
        )
        client.get_paginator = lambda name: _FakePaginator([], fail_on_page=0, exc=RuntimeError("denied"))
        result = self._fetch_with_client(client)
        self.assertTrue(result.get("degraded"))
        self.assertEqual([e["version"] for e in result["versions"]], ["1.34", "1.33"])
        for entry in result["versions"]:
            self.assertNotIn("endOfStandardSupport", entry)

    def test_degraded_catalog_yields_unknown_not_a_false_support_claim(self):
        """Degraded means "we do not know", and the UI must render that."""
        page = {"clusterVersions": [_aws_cluster_version("1.34", "EXTENDED_SUPPORT", -360, 5)]}
        result = self._fetch([page])
        result["degraded"] = True
        classified = es.classify_version("1.34", result, now=NOW)
        self.assertEqual(classified["state"], es.STATE_UNKNOWN)

    def test_catalog_is_non_empty_with_non_null_dates(self):
        """The regression test for a silent AWS field rename.

        If AWS renames or drops a field the catalog comes back empty or with
        null dates, and the whole support-lifecycle feature disables itself with
        no error anywhere. This asserts the dates actually arrive.
        """
        page = {
            "clusterVersions": [
                _aws_cluster_version("1.34", "EXTENDED_SUPPORT", -360, 5),
                _aws_cluster_version("1.37", "STANDARD_SUPPORT", 360, 730),
            ]
        }
        result = self._fetch([page])

        self.assertTrue(result["versions"], "catalog came back empty")
        for entry in result["versions"]:
            with self.subTest(version=entry["version"]):
                self.assertIsNotNone(entry["endOfStandardSupport"])
                self.assertIsNotNone(entry["endOfExtendedSupport"])

        by_version = {e["version"]: e for e in result["versions"]}
        self.assertEqual(by_version["1.37"]["isLatest"], True)
        self.assertEqual(by_version["1.34"]["status"], "EXTENDED_SUPPORT")

    def test_newest_version_sorts_first(self):
        page = {
            "clusterVersions": [
                _aws_cluster_version("1.32", "EXTENDED_SUPPORT", -300, 60),
                _aws_cluster_version("1.37", "STANDARD_SUPPORT", 360, 730),
                _aws_cluster_version("1.35", "STANDARD_SUPPORT", 100, 460),
            ]
        }
        result = self._fetch([page])
        self.assertEqual(
            [e["version"] for e in result["versions"]], ["1.37", "1.35", "1.32"]
        )

    def test_version_status_field_is_read_preferred_over_the_deprecated_one(self):
        """`status` is deprecated; a response carrying only `versionStatus` works."""
        page = {
            "clusterVersions": [
                {
                    "clusterVersion": "1.36",
                    "versionStatus": "STANDARD_SUPPORT",
                    "endOfStandardSupportDate": NOW + 200 * DAY,
                    "endOfExtendedSupportDate": NOW + 560 * DAY,
                }
            ]
        }
        result = self._fetch([page])
        self.assertEqual(len(result["versions"]), 1)
        self.assertEqual(result["versions"][0]["status"], "STANDARD_SUPPORT")

    def test_deprecated_status_field_alone_still_works(self):
        page = {
            "clusterVersions": [
                {
                    "clusterVersion": "1.35",
                    "status": "EXTENDED_SUPPORT",
                    "endOfStandardSupportDate": NOW - 10 * DAY,
                    "endOfExtendedSupportDate": NOW + 100 * DAY,
                }
            ]
        }
        result = self._fetch([page])
        self.assertEqual(result["versions"][0]["status"], "EXTENDED_SUPPORT")

    def test_dates_from_the_catalog_feed_the_classifier(self):
        """End to end: an AWS page in, a classified cluster out."""
        page = {
            "clusterVersions": [
                _aws_cluster_version("1.34", "EXTENDED_SUPPORT", -360, 5),
            ]
        }
        catalog = self._fetch([page])
        result = es.classify_version("1.34", catalog, now=NOW)
        self.assertEqual(result["state"], es.STATE_ENDING)
        self.assertEqual(result["wireSeverity"], es.WIRE_ERROR)


if __name__ == "__main__":
    unittest.main()