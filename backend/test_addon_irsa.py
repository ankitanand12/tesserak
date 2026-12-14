"""Tests for add-on IRSA provisioning.

EKS add-ons whose controller calls AWS APIs from inside the cluster need an
IAM role bound to their Kubernetes ServiceAccount. Without it the controller
falls back to EC2 instance metadata, which a pod cannot always reach, and the
controller crash-loops. On cluster "tesserak" that left aws-ebs-csi-driver
DEGRADED and, because the add-on's own PodDisruptionBudget then reported zero
healthy pods, blocked node group drains with PodEvictionFailure twice.

These tests pin the pieces that are easy to get wrong and hard to notice:
the trust-policy condition keys, idempotency, and the fact that an IRSA
failure must not abort the add-on install.
"""

import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

# main builds boto3 clients at import time, and boto3 resolves credentials
# eagerly. A developer's AWS CLI login session puts a credential provider in
# that chain which needs an optional dependency (botocore[crt]); without it the
# import fails for a reason that has nothing to do with this module. Static
# test credentials keep the import hermetic and the tests runnable anywhere.
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_REGION", "us-east-1")

from botocore.exceptions import ClientError

import main as backend_main


CLUSTER_ARN = "arn:aws:eks:us-east-1:162655485574:cluster/tesserak"
OIDC_ISSUER = "https://oidc.eks.us-east-1.amazonaws.com/id/07C74464AD1DB23CEE507E6EDDDCDC5C"
OIDC_HOST = "oidc.eks.us-east-1.amazonaws.com/id/07C74464AD1DB23CEE507E6EDDDCDC5C"


def _client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, "TestOperation")


class FakeIam:
    """Records calls and behaves like IAM for the four operations we use."""

    def __init__(self, *, provider_exists=False, role_exists=False, fail=None):
        self.provider_exists = provider_exists
        self.role_exists = role_exists
        self.fail = fail or {}
        self.calls = []
        self.created_provider = None
        self.created_role = None
        self.attached = []

    def get_open_id_connect_provider(self, OpenIDConnectProviderArn):
        self.calls.append(("get_provider", OpenIDConnectProviderArn))
        if self.fail.get("get_provider"):
            raise self.fail["get_provider"]
        if not self.provider_exists:
            raise _client_error("NoSuchEntity")
        return {"OpenIDConnectProviderArn": OpenIDConnectProviderArn}

    def create_open_id_connect_provider(self, **kwargs):
        self.calls.append(("create_provider", kwargs.get("Url")))
        self.created_provider = kwargs
        self.provider_exists = True
        return {"OpenIDConnectProviderArn": kwargs["Url"]}

    def get_role(self, RoleName):
        self.calls.append(("get_role", RoleName))
        if self.fail.get("get_role"):
            raise self.fail["get_role"]
        if not self.role_exists:
            raise _client_error("NoSuchEntity")
        return {"Role": {"Arn": f"arn:aws:iam::162655485574:role/{RoleName}"}}

    def create_role(self, **kwargs):
        self.calls.append(("create_role", kwargs.get("RoleName")))
        self.created_role = kwargs
        self.role_exists = True
        return {"Role": {"Arn": f"arn:aws:iam::162655485574:role/{kwargs['RoleName']}"}}

    def attach_role_policy(self, RoleName, PolicyArn):
        self.calls.append(("attach", RoleName, PolicyArn))
        if self.fail.get("attach"):
            raise self.fail["attach"]
        self.attached.append(PolicyArn)


class TestAddonIrsaRoleName(unittest.TestCase):
    def test_builds_prefixed_name_from_cluster(self):
        self.assertEqual(
            backend_main._addon_irsa_role_name("tesserak", "ebs-csi-driver"),
            "TesserakEksAddon-ebs-csi-driver-tesserak",
        )

    def test_sanitises_characters_iam_rejects(self):
        name = backend_main._addon_irsa_role_name("my_cluster.prod", "ebs-csi-driver")
        self.assertNotIn("_", name)
        self.assertNotIn(".", name)
        self.assertTrue(name.startswith("TesserakEksAddon-"))

    def test_respects_iam_64_character_limit(self):
        name = backend_main._addon_irsa_role_name("a" * 200, "ebs-csi-driver")
        self.assertLessEqual(len(name), 64)

    def test_different_clusters_do_not_collide(self):
        # Role names are account-global, so two clusters must not share one.
        a = backend_main._addon_irsa_role_name("alpha", "ebs-csi-driver")
        b = backend_main._addon_irsa_role_name("beta", "ebs-csi-driver")
        self.assertNotEqual(a, b)

    def test_blank_cluster_still_yields_a_valid_name(self):
        self.assertTrue(backend_main._addon_irsa_role_name("", "ebs-csi-driver"))


class TestOidcThumbprintList(unittest.TestCase):
    def test_defaults_to_the_verified_root_ca(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TESSERAK_OIDC_THUMBPRINTS", None)
            self.assertEqual(
                backend_main._oidc_thumbprint_list(),
                ["06b25927c42a721631c1efd9431e648fa62e1e39"],
            )

    def test_env_override_is_used_and_lowercased(self):
        with patch.dict(os.environ, {"TESSERAK_OIDC_THUMBPRINTS": "ABC123, def456"}):
            self.assertEqual(backend_main._oidc_thumbprint_list(), ["abc123", "def456"])

    def test_blank_env_falls_back_to_default(self):
        with patch.dict(os.environ, {"TESSERAK_OIDC_THUMBPRINTS": "  , "}):
            self.assertEqual(len(backend_main._oidc_thumbprint_list()), 1)


class TestArnPartitionAndAccount(unittest.TestCase):
    def test_parses_a_standard_arn(self):
        self.assertEqual(
            backend_main._arn_partition_and_account(CLUSTER_ARN), ("aws", "162655485574")
        )

    def test_handles_china_partition(self):
        arn = "arn:aws-cn:eks:cn-north-1:111122223333:cluster/x"
        self.assertEqual(backend_main._arn_partition_and_account(arn), ("aws-cn", "111122223333"))

    def test_malformed_arn_does_not_raise(self):
        self.assertEqual(backend_main._arn_partition_and_account(""), ("aws", ""))
        self.assertEqual(backend_main._arn_partition_and_account("nonsense"), ("aws", ""))


class TestEnsureOidcProvider(unittest.TestCase):
    def test_creates_when_absent(self):
        iam = FakeIam(provider_exists=False)
        arn = backend_main._ensure_oidc_provider_sync(iam, OIDC_ISSUER, "aws", "162655485574")
        self.assertEqual(arn, f"arn:aws:iam::162655485574:oidc-provider/{OIDC_HOST}")
        self.assertEqual(iam.created_provider["ClientIDList"], ["sts.amazonaws.com"])
        self.assertTrue(iam.created_provider["ThumbprintList"])

    def test_reuses_existing_without_creating(self):
        iam = FakeIam(provider_exists=True)
        arn = backend_main._ensure_oidc_provider_sync(iam, OIDC_ISSUER, "aws", "162655485574")
        self.assertTrue(arn)
        self.assertIsNone(iam.created_provider)

    def test_strips_trailing_slash_from_issuer(self):
        iam = FakeIam(provider_exists=False)
        backend_main._ensure_oidc_provider_sync(iam, OIDC_ISSUER + "/", "aws", "162655485574")
        self.assertEqual(iam.created_provider["Url"], OIDC_ISSUER)

    def test_blank_issuer_returns_none(self):
        iam = FakeIam()
        self.assertIsNone(backend_main._ensure_oidc_provider_sync(iam, "", "aws", "123"))

    def test_unexpected_error_propagates(self):
        iam = FakeIam(fail={"get_provider": _client_error("Throttling")})
        with self.assertRaises(ClientError):
            backend_main._ensure_oidc_provider_sync(iam, OIDC_ISSUER, "aws", "123")


class TestEnsureAddonIrsaRole(unittest.TestCase):
    def _run(self, iam, addon_id="aws-ebs-csi-driver"):
        return backend_main._ensure_addon_irsa_role_sync(
            iam, OIDC_ISSUER, CLUSTER_ARN, "tesserak", addon_id
        )

    def test_unknown_addon_is_left_alone(self):
        iam = FakeIam()
        self.assertIsNone(self._run(iam, "vpc-cni"))
        self.assertEqual(iam.calls, [])

    def test_creates_role_and_attaches_the_documented_policy(self):
        iam = FakeIam()
        arn = self._run(iam)
        self.assertTrue(arn and arn.endswith("/" + backend_main._addon_irsa_role_name("tesserak", "ebs-csi-driver")))
        self.assertEqual(
            iam.attached, ["arn:aws:iam::aws:policy/service-role/AmazonEBSCSIDriverPolicy"]
        )

    def test_trust_policy_carries_both_oidc_condition_keys(self):
        # A role trusting the provider without :aud and :sub would let any
        # service account in any namespace assume it.
        iam = FakeIam()
        self._run(iam)
        trust = json.loads(iam.created_role["AssumeRolePolicyDocument"])
        stmt = trust["Statement"][0]
        self.assertEqual(stmt["Action"], "sts:AssumeRoleWithWebIdentity")
        conds = stmt["Condition"]["StringEquals"]
        self.assertEqual(conds[f"{OIDC_HOST}:aud"], "sts.amazonaws.com")
        self.assertEqual(
            conds[f"{OIDC_HOST}:sub"],
            "system:serviceaccount:kube-system:ebs-csi-controller-sa",
        )

    def test_is_idempotent_when_role_already_exists(self):
        iam = FakeIam(role_exists=True)
        arn = self._run(iam)
        self.assertIsNone(iam.created_role)
        self.assertTrue(arn)

    def test_missing_account_does_not_raise(self):
        iam = FakeIam()
        self.assertIsNone(
            backend_main._ensure_addon_irsa_role_sync(iam, OIDC_ISSUER, "", "tesserak", "aws-ebs-csi-driver")
        )


class _FakeEks:
    def __init__(self):
        self.calls = []

    def create_addon(self, **kwargs):
        self.calls.append(kwargs)
        return {"addon": {"addonName": kwargs["addonName"], "status": "CREATE_IN_PROGRESS"}}


class TestInstallAwsAddonIrsa(unittest.IsolatedAsyncioTestCase):
    async def _install(self, addon_id="aws-ebs-csi-driver", iam=None):
        eks = _FakeEks()
        addon = backend_main.AddonModel(id=addon_id, name=addon_id, type="aws")
        with patch.object(
            backend_main,
            "get_compatible_aws_addon_version",
            new=lambda *a, **k: asyncio.sleep(0, result="v1.69.0-eksbuild.1"),
        ):
            result = await backend_main.install_aws_addon(
                eks, "tesserak", addon, "1.37",
                iam_client=iam, oidc_issuer=OIDC_ISSUER, cluster_arn=CLUSTER_ARN,
            )
        return eks, result

    async def test_passes_service_account_role_arn_for_ebs(self):
        eks, result = await self._install(iam=FakeIam())
        self.assertEqual(result["status"], "success")
        self.assertIn("serviceAccountRoleArn", eks.calls[0])
        self.assertIn("ebs-csi-driver", eks.calls[0]["serviceAccountRoleArn"])

    async def test_omits_it_for_addons_without_a_profile(self):
        eks, result = await self._install("vpc-cni", iam=FakeIam())
        self.assertEqual(result["status"], "success")
        self.assertNotIn("serviceAccountRoleArn", eks.calls[0])

    async def test_omits_it_when_no_iam_client(self):
        eks, result = await self._install(iam=None)
        self.assertEqual(result["status"], "success")
        self.assertNotIn("serviceAccountRoleArn", eks.calls[0])

    async def test_irsa_failure_does_not_abort_the_install(self):
        # The install must still happen; the operator finds out from the log.
        boom = FakeIam(fail={"get_provider": _client_error("AccessDenied")})
        eks, result = await self._install(iam=boom)
        self.assertEqual(result["status"], "success")
        self.assertNotIn("serviceAccountRoleArn", eks.calls[0])


if __name__ == "__main__":
    unittest.main()