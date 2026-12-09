import base64
import asyncio
import hashlib
import json
import os
import ssl
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from fastapi_plugin import Auth0FastAPI

import cluster_access as ca


ISSUER = "https://issuer.example/"
AUDIENCE = "https://api.example/"
ACCOUNT = "111111111111"
REGION = "us-west-2"
NAME = "sample"
ARN = f"arn:aws:eks:{REGION}:{ACCOUNT}:cluster/{NAME}"
ENDPOINT = f"https://example.gr1.{REGION}.eks.amazonaws.com"
BINDING = {
    "issuer": ISSUER, "subject": "idp|operator", "clusterArn": ARN,
    "roleArn": f"arn:aws:iam::{ACCOUNT}:role/dedicated-reader",
    "endpoint": ENDPOINT, "caSha256": "a" * 64, "namespace": "workspace",
}


def b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def request(token=None, extra=()):
    headers = [] if token is None else [(b"authorization", ("Bearer " + token).encode())]
    return Request({"type": "http", "scheme": "https", "app": FastAPI(), "http_version": "1.1", "method": "GET",
                    "path": "/api/kubernetes/clusters", "query_string": b"", "server": ("app.example", 443),
                    "headers": headers + list(extra)})


def binding_config(*bindings):
    return patch.object(ca, "_admin_file", return_value=json.dumps({"bindings": bindings}).encode())


class VerifiedIdentityTests(unittest.IsolatedAsyncioTestCase):
    """Exercise installed SDK signature/audience/issuer checks with local-only JWKS."""

    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        numbers = cls.key.public_key().public_numbers()

        def encoded_int(i):
            return b64(i.to_bytes((i.bit_length() + 7) // 8, "big"))

        cls.jwks = {"keys": [{"kty": "RSA", "kid": "fixture", "use": "sig", "alg": "RS256",
                              "n": encoded_int(numbers.n), "e": encoded_int(numbers.e)}]}

    def setUp(self):
        verifier = Auth0FastAPI(domain="issuer.example", audience=AUDIENCE, dpop_enabled=False)
        self.enter(patch.object(verifier.api_client, "_discover", AsyncMock(return_value={
            "issuer": ISSUER, "jwks_uri": ISSUER + "jwks"
        })))
        self.enter(patch.object(verifier.api_client, "_fetch_jwks", AsyncMock(return_value=self.jwks)))
        self.enter(patch.object(ca.auth, "auth0_verifier", verifier))
        self.enter(patch.object(ca.auth, "_require_auth_dependency", verifier.require_auth()))
        self.enter(patch.object(ca.auth, "AUTH0_DOMAIN", "issuer.example"))
        self.enter(patch.dict(os.environ, {"TESSERAK_CLUSTER_ACCESS_FILE": "/enrolled/example.json"}))
        self.exp = int(time.time()) + 600

    def enter(self, context):
        result = context.start()
        self.addCleanup(context.stop)
        return result

    def jwt(self, **overrides):
        attrs = {"iss": ISSUER, "sub": BINDING["subject"], "exp": self.exp, "iat": int(time.time()),
                 "aud": AUDIENCE, "email": "mutable@example.test"}
        attrs.update(overrides)
        segments = [b64(json.dumps(headers).encode()) for headers in
                    ({"alg": "RS256", "kid": "fixture"}, attrs)]
        signed = ".".join(segments).encode()
        return signed.decode() + "." + b64(self.key.sign(signed, padding.PKCS1v15(), hashes.SHA256()))

    async def test_sdk_verified_subject_not_email_nickname_or_headers(self):
        with binding_config(BINDING):
            first = await ca.get_cluster_access(request(self.jwt()), ACCOUNT, REGION, NAME)
            changed = await ca.get_cluster_access(request(self.jwt(email="new@example.test", nickname="new"),
                                                  [(b"x-user-email", b"unrelated@example.test")]), ACCOUNT, REGION, NAME)
            self.assertEqual((first.subject, first.issuer, first.principal_id),
                             (changed.subject, ISSUER, BINDING["subject"]))
            self.assertNotEqual(first.subject, ca._owner("https://other.example/", BINDING["subject"], None))
            self.assertEqual((first.expires_at, first.cluster_arn, first.namespace), (self.exp, ARN, "workspace"))
            with self.assertRaises(HTTPException) as ctx:
                await ca.get_cluster_access(request(self.jwt(sub="idp|another")), ACCOUNT, REGION, NAME)
            self.assertEqual(ctx.exception.status_code, 403)

    async def test_invalid_claims_and_signature_are_never_accepted(self):
        jwt = self.jwt()
        tampered = jwt.rsplit(".", 1)[0] + "." + b64(b"bad signature")
        for token in [tampered, self.jwt(iss="https://other.example/"), self.jwt(aud="wrong"), self.jwt(exp=0),
                      self.jwt(sub=""), self.jwt(sub="service@clients"), self.jwt(act={"sub": "other"}),
                      self.jwt(cnf={"jkt": "fixture"}), self.jwt(gty="client-credentials")]:
            with self.subTest(token_case=token[:10]), self.assertRaises(HTTPException) as ctx:
                await ca._verified_principal(request(token))
            self.assertIn(ctx.exception.status_code, {400, 401})

    async def test_dev_header_and_duplicate_credentials_do_not_resolve(self):
        with patch.object(ca.auth, "auth0_verifier", None), patch.object(ca, "_bindings") as bindings:
            for req in [request(extra=[(b"x-user-email", b"approved@example.test")]), request(self.jwt()),
                        request(self.jwt(), [(b"authorization", b"Bearer another")])]:
                with self.assertRaises(HTTPException) as ctx:
                    await ca.get_cluster_access(req, ACCOUNT, REGION, NAME)
                self.assertEqual(ctx.exception.status_code, 401)
            bindings.assert_not_called()

    async def test_email_session_requires_signature_production_delivery_and_pinned_user(self):
        email = "operator@example.test"
        created = int(time.time()) - 100
        enrollment = {**BINDING, "issuer": ca.EMAIL_ISSUER, "subject": email, "emailUserCreatedAt": created}
        with binding_config(enrollment), patch.object(ca.auth, "_get_session_secret", return_value=b"fixture"):
            token = ca.auth.issue_email_session_token({"email": email})
            with patch.dict(os.environ, {"SMTP_HOST": ""}), self.assertRaises(HTTPException) as ctx:
                await ca.get_cluster_access(request(token), ACCOUNT, REGION, NAME)
            self.assertEqual(ctx.exception.status_code, 401)
            with patch.dict(os.environ, {"SMTP_HOST": "smtp.example"}), \
                    patch.object(ca, "_email_record_created_at", return_value=created):
                access = await ca.get_cluster_access(request(token), ACCOUNT, REGION, NAME)
                self.assertEqual(access.issuer, ca.EMAIL_ISSUER)
                with self.assertRaises(HTTPException) as ctx:
                    await ca.get_cluster_access(request(token + "bad"), ACCOUNT, REGION, NAME)
                self.assertEqual(ctx.exception.status_code, 401)
                with patch.object(ca, "_email_record_created_at", return_value=created + 1):
                    with self.assertRaises(HTTPException) as ctx:
                        await ca.get_cluster_access(request(token), ACCOUNT, REGION, NAME)
                    self.assertEqual(ctx.exception.status_code, 403)
                    with self.assertRaises(HTTPException) as ctx:
                        await ca.resume_cluster_access(access.subject, ACCOUNT, REGION, NAME, self.exp)
                    self.assertEqual(ctx.exception.status_code, 403)

    async def test_same_name_other_account_region_and_another_cluster_are_not_authorized(self):
        with binding_config(BINDING), patch.object(ca, "_connect") as aws:
            req = request(self.jwt())
            for target in [("222222222222", REGION, NAME), (ACCOUNT, "us-east-1", NAME), (ACCOUNT, REGION, "other")]:
                with self.assertRaises(HTTPException) as ctx:
                    await ca.get_cluster_access(req, *target)
                self.assertEqual(ctx.exception.status_code, 403)
            with self.assertRaises(HTTPException) as ctx:
                await ca.get_cluster_access(req, "default", REGION, NAME)
            self.assertEqual(ctx.exception.status_code, 400)
            aws.assert_not_called()

    async def test_fleet_lists_only_enrolled_targets_and_never_touches_aws(self):
        app = FastAPI()
        app.include_router(ca.router)
        other = {**BINDING, "clusterArn": ARN.replace(NAME, "other"), "subject": "idp|other",
                 "roleArn": BINDING["roleArn"] + "-other"}
        with TestClient(app) as client, binding_config(BINDING, other), patch.object(ca.boto3, "Session") as aws:
            res = client.get("/api/kubernetes/clusters", headers={"Authorization": "Bearer " + self.jwt()})
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json(), {"clusters": [{"name": NAME, "region": REGION, "accountId": ACCOUNT,
                                                        "namespace": "workspace", "accessMode": "read"}]})
            self.assertIn("no-store", res.headers["cache-control"])
            unenrolled = client.get("/api/kubernetes/clusters", headers={"Authorization": "Bearer " + self.jwt(sub="other")})
            self.assertEqual(unenrolled.json(), {"clusters": []})
            self.assertEqual(client.get("/api/kubernetes/clusters", headers={"X-User-Email": "other"}).status_code, 401)
            aws.assert_not_called()


class ReadPolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.binding = ca._binding(BINDING)
        self.access = ca.ClusterAccess(self.binding, int(time.time()) + 60)
        self.config = patch.dict(os.environ, {"TESSERAK_CLUSTER_ACCESS_FILE": "/enrolled/example.json"})
        self.config.start()
        self.addCleanup(self.config.stop)

    async def test_unsafe_paths_queries_methods_and_namespace_fail_before_aws(self):
        with patch.object(ca, "_connect") as connect:
            for method, path, params in [
                ("GET", "https://other.example/api", {}), ("GET", "/api/v1/nodes", {}),
                ("GET", "/api/v1/pods", {}), ("GET", "/api/v1/namespaces/other/pods", {}),
                ("GET", "/api/v1/namespaces/workspace/../nodes", {}),
                ("GET", "/api/v1/namespaces/workspace%2fother/pods", {}),
                ("GET", "/api/v1/namespaces/workspace/pods/p/exec", {}),
                ("GET", "/api/v1/namespaces/workspace/pods/p/proxy", {}),
                ("GET", "/api/v1/namespaces/workspace/secrets", {}),
                ("GET", "/api/v1/namespaces/workspace/status", {}),
                ("PATCH", "/api/v1/namespaces/workspace/pods/p", {}),
                ("GET", "/api/v1/namespaces/workspace/pods", {"watch": True}),
                ("GET", "/api/v1/namespaces/workspace/pods/p/log", {"follow": True}),
                ("GET", "/api/v1/namespaces/workspace/pods/p/log", {"tailLines": -1}),
            ]:
                with self.subTest(path=path, params=params), self.assertRaises(HTTPException) as ctx:
                    await self.access.api_request(method, path, params=params)
                self.assertEqual(ctx.exception.status_code, 403)
            connect.assert_not_called()

    async def test_revocation_and_expiry_apply_to_existing_handles_and_resume(self):
        with binding_config(), patch.object(ca, "_connect") as connect:
            with self.assertRaises(HTTPException) as ctx:
                await self.access.api_request("GET", "/version")
            self.assertEqual(ctx.exception.status_code, 403)
            with self.assertRaises(HTTPException) as ctx:
                await ca.resume_cluster_access(self.access.subject, ACCOUNT, REGION, NAME, self.access.expires_at)
            self.assertEqual(ctx.exception.status_code, 403)
            connect.assert_not_called()
        with binding_config({**BINDING, "namespace": "changed"}), self.assertRaises(HTTPException):
            await self.access.api_request("GET", "/api")
        with patch.object(ca.time, "time", return_value=self.access.expires_at), patch.object(ca, "_bindings") as lookup:
            for attempt in [self.access.api_request("GET", "/api"),
                            ca.resume_cluster_access(self.access.subject, ACCOUNT, REGION, NAME, self.access.expires_at)]:
                with self.assertRaises(HTTPException) as ctx:
                    await attempt
                self.assertEqual(ctx.exception.status_code, 401)
            lookup.assert_not_called()

    async def test_revocation_during_exchange_or_read_discards_authorization(self):
        bound = json.dumps({"bindings": [BINDING]}).encode()
        revoked = b'{"bindings":[]}'
        conn = ca._Connection(None, "fixture", time.time() + 30)
        for before, sends in [([bound, revoked], 0), ([bound, bound, revoked], 1)]:
            with patch.object(ca, "_admin_file", side_effect=before), \
                    patch.object(ca, "_connect", return_value=conn), patch.object(ca, "_call") as call:
                with self.assertRaises(HTTPException) as ctx:
                    await self.access.api_request("GET", "/version")
                self.assertEqual(ctx.exception.status_code, 403)
                self.assertEqual(call.call_count, sends)

    async def test_discovery_self_review_and_scoped_pagination_share_per_request_identity(self):
        conn = ca._Connection(None, "fixture", time.time() + 30)
        with binding_config(BINDING), patch.object(ca, "_connect", return_value=conn) as connect, \
                patch.object(ca, "_call", return_value={"allowed": True}) as call:
            await self.access.api_request("GET", "/apis/apps/v1")
            await self.access.api_request("GET", "/api/v1/namespaces/workspace/pods", params={"limit": 1})
            self.assertEqual(call.call_args.args[4], "limit=1")
            await self.access.api_request("GET", "/api/v1/namespaces/workspace/secrets", metadata_only=True)
            self.assertTrue(call.call_args.args[-1])
            review = {"apiVersion": "authorization.k8s.io/v1", "kind": "SelfSubjectAccessReview",
                      "spec": {"resourceAttributes": {"resource": "pods", "verb": "list", "namespace": "workspace"}}}
            await self.access.api_request("POST", ca._SSAR, json=review)
            self.assertEqual(call.call_args.args[5], review)
            review["spec"]["resourceAttributes"]["namespace"] = "elsewhere"
            with self.assertRaises(HTTPException) as ctx:
                await self.access.api_request("POST", ca._SSAR, json=review)
            self.assertEqual(ctx.exception.status_code, 403)
            connect.assert_called_once()

    def test_bad_or_ambiguous_enrollment_fails_closed(self):
        for records in [
            [BINDING, BINDING], [BINDING, {**BINDING, "subject": "idp|other"}],
            [BINDING, {**BINDING, "subject": "idp|other", "roleArn": BINDING["roleArn"] + "2", "caSha256": "f" * 64}],
            [{**BINDING, "endpoint": "https://metadata.invalid"}], [{**BINDING, "endpoint": ENDPOINT + "/api"}],
            [{**BINDING, "caSha256": ""}], [{**BINDING, "roleArn": BINDING["roleArn"].replace(ACCOUNT, "222222222222")}],
            [{**BINDING, "namespace": ""}], [{**BINDING, "accessMode": "write"}],
            [{**BINDING, "issuer": ca.EMAIL_ISSUER}],
        ]:
            with self.subTest(records=len(records)), binding_config(*records), self.assertRaises(HTTPException) as ctx:
                ca._bindings()
            self.assertEqual(ctx.exception.status_code, 503)


class TransportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "offline-test-only")])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(1).not_valid_before(now).not_valid_after(now + timedelta(days=1))
                .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                .sign(key, hashes.SHA256()))
        cls.ca_data = base64.b64encode(cert.public_bytes(serialization.Encoding.PEM)).decode()
        cls.binding = ca._binding({**BINDING, "caSha256": hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()})

    def connect(self, *, update=None, sts_identity=None, missing_session_key=False):
        self.session = MagicMock()
        sts, self.eks = MagicMock(), MagicMock()
        self.session.client.side_effect = [sts, self.eks]
        self.eks.describe_cluster.return_value = {"cluster": {"arn": ARN, "name": NAME, "endpoint": ENDPOINT,
            "certificateAuthority": {"data": self.ca_data}, **(update or {})}}

        def exchange(**kwargs):
            self.assertEqual(kwargs["WebIdentityToken"], "synthetic-broker-assertion")
            self.assertEqual(kwargs["RoleArn"], BINDING["roleArn"])
            self.assertEqual(kwargs["DurationSeconds"], 900)
            self.role_session = kwargs["RoleSessionName"]
            return {"AssumedRoleUser": {"Arn": sts_identity or
                f"arn:aws:sts::{ACCOUNT}:assumed-role/dedicated-reader/{self.role_session}"},
                "Credentials": {"AccessKeyId": "fixture-key-id", "SecretAccessKey": "fixture-key",
                                "SessionToken": "" if missing_session_key else "fixture-token",
                                "Expiration": datetime.now(timezone.utc) + timedelta(minutes=15)}}

        sts.assume_role_with_web_identity.side_effect = exchange
        with patch.object(ca.boto3, "Session", return_value=self.session), \
                patch.object(ca, "_admin_file", return_value=b"synthetic-broker-assertion"):
            return ca._connect(self.binding)

    def test_unsigned_exchange_and_eks_signer_use_only_delegated_temporary_keys(self):
        conn = self.connect(update={"endpoint": ENDPOINT.replace("example.gr1", "EXAMPLE.gr1")})
        sts, eks = self.session.client.call_args_list
        self.assertIs(sts.kwargs["config"].signature_version, ca.UNSIGNED)
        self.assertEqual(sts.kwargs["endpoint_url"], f"https://sts.{REGION}.amazonaws.com")
        self.assertEqual(eks.kwargs["aws_access_key_id"], "fixture-key-id")
        self.assertEqual(eks.kwargs["aws_session_token"], "fixture-token")
        self.eks.describe_cluster.assert_called_once_with(name=NAME)
        self.assertTrue(conn.tls.check_hostname)
        self.assertEqual(conn.tls.verify_mode, ssl.CERT_REQUIRED)
        raw = conn.token.split(".", 1)[1]
        signed = urlsplit(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode())
        query = parse_qs(signed.query)
        self.assertEqual(signed.hostname, f"sts.{REGION}.amazonaws.com")
        self.assertEqual(query["Action"], ["GetCallerIdentity"])
        self.assertEqual(query["X-Amz-Expires"], ["60"])
        self.assertEqual(query["X-Amz-SignedHeaders"], ["host;x-k8s-aws-id"])
        self.assertIn("fixture-key-id/", query["X-Amz-Credential"][0])
        self.assertNotIn(conn.token, repr(conn))

    def test_wrong_role_partial_credentials_and_recreated_cluster_are_rejected(self):
        for update in [{"arn": ARN.replace(ACCOUNT, "222222222222")}, {"name": "other"},
                       {"endpoint": ENDPOINT.replace("example", "other")}, {"certificateAuthority": {"data": "bogus"}}]:
            with self.subTest(update=update), self.assertRaises(HTTPException) as ctx:
                self.connect(update=update)
            self.assertEqual(ctx.exception.status_code, 502)
        with self.assertRaises(HTTPException) as ctx:
            self.connect(sts_identity="arn:aws:sts::222222222222:assumed-role/unrelated/fixture")
        self.assertEqual(ctx.exception.status_code, 403)
        self.eks.describe_cluster.assert_not_called()
        with self.assertRaises(HTTPException) as ctx:
            self.connect(missing_session_key=True)
        self.assertEqual(ctx.exception.status_code, 503)
        self.eks.describe_cluster.assert_not_called()
        with patch.object(self, "binding", ca._binding(BINDING)), self.assertRaises(HTTPException) as ctx:
            self.connect()
        self.assertEqual(ctx.exception.status_code, 502)

    def test_bounded_text_status_redaction_no_redirect_or_metadata_fallback(self):
        conn = ca._Connection(ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT), "fixture", time.time() + 30)
        http = MagicMock()
        res = http.getresponse.return_value
        with patch.object(ca.http.client, "HTTPSConnection", return_value=http):
            def read(status=200, data=b"{}", kind="list", metadata_only=False):
                res.status, res.read.return_value = status, data
                return ca._call(ENDPOINT, conn, "GET", "/api/v1/pods", "", None, kind, metadata_only)

            self.assertEqual(read(data=b"log line", kind="log"), "log line")
            self.assertEqual(res.read.call_args.args[0], ca._LOG_BYTES + 1)
            for status, expected in [(302, 502), (401, 401), (403, 403), (404, 404), (410, 410), (503, 503)]:
                with self.assertRaises(HTTPException) as ctx:
                    read(status, b"private cluster response")
                self.assertEqual(ctx.exception.status_code, expected)
                self.assertNotIn("private", str(ctx.exception.detail))
            with self.assertRaises(HTTPException) as ctx:
                read(data=b"x" * (ca._LOG_BYTES + 1), kind="log")
            self.assertEqual(ctx.exception.status_code, 413)
            with self.assertRaises(HTTPException):
                read(data=b'{"apiVersion":"v1","kind":"SecretList","items":[]}', metadata_only=True)
            obj = {"apiVersion": "meta.k8s.io/v1", "kind": "PartialObjectMetadataList", "metadata": {"continue": "abc"},
                   "items": [{"metadata": {"uid": "123", "name": "example", "annotations": {"last-applied": "private"}}}]}
            out = read(data=json.dumps(obj).encode(), metadata_only=True)
            self.assertEqual(out["metadata"], {"continue": "abc"})
            self.assertNotIn("private", json.dumps(out))
            self.assertEqual(out["items"][0]["metadata"], {"uid": "123", "name": "example"})
            self.assertIn("as=PartialObjectMetadataList", http.request.call_args.kwargs["headers"]["Accept"])






ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/TesserakRole-deloitte"
ORG_ID = "org-deloitte"


def client_error(code, message="nope"):
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": message}}, "Operation")


class K8sUnauthorizedDiagnosticsTests(unittest.TestCase):
    """A bare Kubernetes 401 must never look like an expired Tesserak session."""

    def test_upstream_401_is_rewritten_with_access_guidance(self):
        detail = ca._k8s_error_detail(401, b'{"kind":"Status","message":"Unauthorized"}')
        self.assertIn("rejected the workspace AWS IAM identity", detail)
        self.assertIn("EKS Access Entries", detail)
        self.assertIn("aws-auth", detail)
        self.assertNotIn("Unauthorized. ", detail)

    def test_upstream_401_keeps_unhelpful_message_as_context(self):
        detail = ca._k8s_error_detail(401, b'{"message":"token expired"}')
        self.assertIn("Upstream message: token expired", detail)

    def test_other_statuses_keep_the_upstream_message(self):
        self.assertEqual(ca._k8s_error_detail(403, b'{"message":"forbidden node"}'), "forbidden node")
        self.assertEqual(ca._k8s_error_detail(500, b"not json"), "Kubernetes API returned HTTP 500.")




class GrantAccessTests(unittest.IsolatedAsyncioTestCase):
    """EKS access entry provisioning for clusters created outside Tesserak."""

    def setUp(self):
        self.eks = MagicMock(name="eks")
        self.conn = MagicMock(name="connection")
        self.conn.role_arn = ROLE_ARN
        self.conn.auth_method = "oidc_role"
        self.conn.region = REGION
        self.eks.describe_cluster.return_value = {
            "cluster": {"accessConfig": {"authenticationMode": "API_AND_CONFIG_MAP"}}
        }
        self.enter(patch.dict(os.environ, {}, clear=False))
        os.environ.pop("TESSERAK_CLUSTER_ACCESS_FILE", None)
        self.enter(patch.object(ca, "_CONNECTOR_MANAGER", MagicMock(
            get_connection_for_account=AsyncMock(return_value=self.conn))))
        self.enter(patch.object(ca, "_describe_eks_cluster_cached", return_value={
            "accessConfig": {"authenticationMode": "API_AND_CONFIG_MAP"}}))
        self.enter(patch.object(ca, "_eks_client_for", return_value=self.eks))
        self.enter(patch.object(ca, "_invalidate_cluster_access_caches"))
        self.audit = []
        self.enter(patch.object(
            ca, "_record_cluster_access_audit",
            side_effect=lambda **kwargs: self.audit.append(kwargs)))

    def enter(self, context):
        result = context.start()
        self.addCleanup(context.stop)
        return result

    async def grant(self, level="view"):
        return await ca.grant_connector_eks_access(
            "owner@example.com", ACCOUNT, REGION, NAME, level, org_id=ORG_ID
        )

    async def test_view_is_the_least_privilege_default(self):
        result = await self.grant()
        self.assertTrue(result["granted"])
        self.assertEqual(result["policyLevel"], "view")
        self.assertEqual(result["policyArn"], ca.EKS_ACCESS_POLICY_LEVELS["view"])
        self.assertEqual(result["scopeType"], "cluster")
        self.eks.create_access_entry.assert_called_once_with(
            clusterName=NAME, principalArn=ROLE_ARN, type="STANDARD"
        )
        self.eks.associate_access_policy.assert_called_once_with(
            clusterName=NAME, principalArn=ROLE_ARN,
            policyArn=ca.EKS_ACCESS_POLICY_LEVELS["view"], accessScope={"type": "cluster"},
        )
        self.assertEqual(self.audit[-1]["status"], "succeeded")
        self.assertEqual(self.audit[-1]["action"], "grant")

    async def test_existing_entry_is_reused_not_recreated(self):
        self.eks.create_access_entry.side_effect = client_error("ResourceInUseException")
        result = await self.grant("admin")
        self.assertFalse(result["entryCreated"])
        self.assertEqual(result["policyLevel"], "admin")

    async def test_narrowing_replaces_a_previously_associated_higher_policy(self):
        self.eks.list_associated_access_policies.return_value = {
            "accessPolicies": [{"policyArn": ca.EKS_ACCESS_POLICY_LEVELS["cluster_admin"]}]
        }
        result = await self.grant("view")
        self.assertEqual(result["replacedPolicyArns"], [ca.EKS_ACCESS_POLICY_LEVELS["cluster_admin"]])
        self.eks.disassociate_access_policy.assert_called_once_with(
            clusterName=NAME, principalArn=ROLE_ARN,
            policyArn=ca.EKS_ACCESS_POLICY_LEVELS["cluster_admin"],
        )

    async def test_failed_association_rolls_back_a_newly_created_entry(self):
        self.eks.associate_access_policy.side_effect = client_error("AccessDeniedException")
        with self.assertRaises(HTTPException) as ctx:
            await self.grant()
        self.assertEqual(ctx.exception.status_code, 502)
        self.eks.delete_access_entry.assert_called_once_with(clusterName=NAME, principalArn=ROLE_ARN)
        self.assertEqual(self.audit[-1]["status"], "failed")

    async def test_reused_entry_is_never_deleted_on_failure(self):
        self.eks.create_access_entry.side_effect = client_error("ResourceInUseException")
        self.eks.associate_access_policy.side_effect = client_error("AccessDeniedException")
        with self.assertRaises(HTTPException):
            await self.grant()
        self.eks.delete_access_entry.assert_not_called()

    async def test_unknown_policy_level_is_rejected(self):
        with self.assertRaises(HTTPException) as ctx:
            await self.grant("god_mode")
        self.assertEqual(ctx.exception.status_code, 422)

    async def test_config_map_and_missing_auth_mode_return_eksctl_guidance(self):
        for mode in ("CONFIG_MAP", None):
            self.audit.clear()
            ctx_value = {"accessConfig": {"authenticationMode": mode}} if mode else {}
            with patch.object(ca, "_describe_eks_cluster_cached", return_value=ctx_value):
                with self.assertRaises(HTTPException) as ctx:
                    await self.grant()
            self.assertEqual(ctx.exception.status_code, 409)
            body = ctx.exception.detail
            self.assertFalse(body["granted"])
            self.assertEqual(body["mode"], "CONFIG_MAP")
            self.assertIn("eksctl create iamidentitymapping", body["eksctlCommand"])
            self.assertIn(ROLE_ARN, body["awsAuthSnippet"])
            self.eks.create_access_entry.assert_not_called()
            self.assertEqual(self.audit[-1]["status"], "failed")

    async def test_iam_user_principal_is_rejected_with_map_users_guidance(self):
        self.conn.role_arn = f"arn:aws:iam::{ACCOUNT}:user/tesserak-user"
        with self.assertRaises(HTTPException) as ctx:
            await self.grant()
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn("mapUsers", str(ctx.exception.detail))

    async def test_missing_connector_is_denied(self):
        with patch.object(ca, "_CONNECTOR_MANAGER", MagicMock(
                get_connection_for_account=AsyncMock(return_value=None))):
            with self.assertRaises(HTTPException) as ctx:
                await self.grant()
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_delegated_read_only_mode_cannot_provision(self):
        with patch.dict(os.environ, {"TESSERAK_CLUSTER_ACCESS_FILE": "/enrolled/x.json"}):
            with self.assertRaises(HTTPException) as ctx:
                await self.grant()
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_revoke_disassociates_policies_then_deletes_the_entry(self):
        self.eks.list_associated_access_policies.return_value = {
            "accessPolicies": [{"policyArn": ca.EKS_ACCESS_POLICY_LEVELS["view"]}]
        }
        result = await ca.revoke_connector_eks_access(
            "owner@example.com", ACCOUNT, REGION, NAME, org_id=ORG_ID
        )
        self.assertTrue(result["revoked"])
        self.assertEqual(result["removedPolicyArns"], [ca.EKS_ACCESS_POLICY_LEVELS["view"]])
        self.eks.delete_access_entry.assert_called_once_with(clusterName=NAME, principalArn=ROLE_ARN)
        self.assertEqual(self.audit[-1]["action"], "revoke")
        self.assertEqual(self.audit[-1]["status"], "succeeded")

    async def test_revoke_of_absent_entry_is_idempotent(self):
        self.eks.list_associated_access_policies.side_effect = client_error("ResourceNotFoundException")
        result = await ca.revoke_connector_eks_access(
            "owner@example.com", ACCOUNT, REGION, NAME, org_id=ORG_ID
        )
        self.assertTrue(result["revoked"])
        self.eks.delete_access_entry.assert_not_called()

    async def test_camelcase_connection_model_attributes_resolve_principal_arn(self):
        from types import SimpleNamespace
        camel_conn = SimpleNamespace(
            id="conn-oidc-1",
            authMethod="oidc_role",
            roleArn=ROLE_ARN,
            region=REGION,
            accountId=ACCOUNT,
        )
        with patch.object(ca, "_CONNECTOR_MANAGER", MagicMock(
                get_connection_for_account=AsyncMock(return_value=camel_conn))):
            result = await self.grant("cluster_admin")
        self.assertTrue(result["granted"])
        self.assertEqual(result["principalArn"], ROLE_ARN)
        self.assertEqual(result["policyLevel"], "cluster_admin")


class GrantContextCacheBypassTests(unittest.TestCase):
    """Grant/revoke must judge the authentication mode from live AWS, never a 45s cache."""

    def setUp(self):
        ca._DESCRIBE_CACHE.clear()
        self.addCleanup(ca._DESCRIBE_CACHE.clear)

    def test_cached_describe_is_reused_for_reads(self):
        creds = MagicMock(access_key="AK", secret_key="SK", session_token=None, region=REGION)
        eks = MagicMock()
        eks.describe_cluster.return_value = {"cluster": {"name": NAME}}
        conn = MagicMock(name="conn")
        conn.role_arn = ROLE_ARN
        conn.access_key = "AKIA_CACHE"
        conn.auth_method = "access_key"
        with patch.object(ca, "_resolve_connector_credentials", return_value=creds), \
             patch.object(ca, "get_boto_client", return_value=eks):
            ca._describe_eks_cluster_cached(conn, ACCOUNT, REGION, NAME)
            ca._describe_eks_cluster_cached(conn, ACCOUNT, REGION, NAME)
        self.assertEqual(eks.describe_cluster.call_count, 1)

    def test_refresh_bypasses_the_warm_cache(self):
        creds = MagicMock(access_key="AK", secret_key="SK", session_token=None, region=REGION)
        eks = MagicMock()
        eks.describe_cluster.return_value = {"cluster": {"name": NAME}}
        conn = MagicMock(name="conn")
        conn.role_arn = ROLE_ARN
        conn.access_key = "AKIA_CACHE"
        conn.auth_method = "access_key"
        with patch.object(ca, "_resolve_connector_credentials", return_value=creds), \
             patch.object(ca, "get_boto_client", return_value=eks):
            ca._describe_eks_cluster_cached(conn, ACCOUNT, REGION, NAME)
            ca._describe_eks_cluster_cached(conn, ACCOUNT, REGION, NAME, True)
            ca._describe_eks_cluster_cached(conn, ACCOUNT, REGION, NAME)
        self.assertEqual(eks.describe_cluster.call_count, 2)
        self.assertEqual(len(ca._DESCRIBE_CACHE), 1)

    def test_resolve_grant_context_asks_for_a_fresh_describe(self):
        conn = MagicMock(role_arn=ROLE_ARN, auth_method="oidc_role", region=REGION)
        with patch.object(ca, "_CONNECTOR_MANAGER", MagicMock(
                get_connection_for_account=AsyncMock(return_value=conn))), \
             patch.object(
                 ca, "_describe_eks_cluster_cached", return_value={"accessConfig": {}}
             ) as describe:
            asyncio.run(ca._resolve_grant_context("owner@example.com", ACCOUNT, REGION, NAME, ORG_ID))
        self.assertTrue(describe.call_args.args[4])


class OwnerOnlyGrantRouteTests(unittest.TestCase):
    """Grant/revoke mutate the shared workspace connector role: workspace owner only."""

    def _tenant(self, base_role):
        import org_context

        return org_context.TenantContext(
            user_email="member@example.com",
            org_id=ORG_ID,
            org_slug="deloitte",
            org_name="Deloitte",
            account_type="organization",
            base_role=base_role,
            is_personal=False,
        )

    def _call(self, base_role, method):
        import cluster_explorer as explorer
        import org_context

        app = FastAPI()
        app.include_router(explorer.router)
        client = TestClient(app)
        grant_mock = AsyncMock(return_value={"granted": True})
        revoke_mock = AsyncMock(return_value={"revoked": True})
        with patch.object(org_context, "resolve_tenant_context", AsyncMock(return_value=self._tenant(base_role))), \
             patch.object(explorer, "resolve_effective_permissions", MagicMock(return_value={"clusters:write"})), \
             patch.object(explorer, "require_platform_permission", MagicMock(return_value=None)), \
             patch.object(ca, "grant_connector_eks_access", grant_mock), \
             patch.object(ca, "revoke_connector_eks_access", revoke_mock), \
             patch.object(explorer, "_invalidate_explorer_caches", AsyncMock(return_value=None)), \
             patch.object(explorer, "get_db", MagicMock()):
            response = client.request(
                method,
                f"/api/kubernetes/{ACCOUNT}/{REGION}/{NAME}/grant-access",
                json={"policyLevel": "view"} if method == "POST" else None,
            )
        return response, {"grant": grant_mock, "revoke": revoke_mock}

    def test_owner_can_grant_and_revoke(self):
        grant_res, mocks = self._call("owner", "POST")
        self.assertEqual(grant_res.status_code, 200, grant_res.text)
        mocks["grant"].assert_awaited_once()

        revoke_res, mocks = self._call("owner", "DELETE")
        self.assertEqual(revoke_res.status_code, 200, revoke_res.text)
        mocks["revoke"].assert_awaited_once()

    def test_admin_is_denied_on_post_and_delete(self):
        for method in ("POST", "DELETE"):
            with self.subTest(method=method):
                response, mocks = self._call("admin", method)
                self.assertEqual(response.status_code, 403, response.text)
                self.assertIn("workspace owner role", response.json()["detail"])
                mocks["grant"].assert_not_awaited()
                mocks["revoke"].assert_not_awaited()

    def test_operator_and_viewer_are_denied(self):
        for base_role in ("operator", "viewer"):
            with self.subTest(base_role=base_role):
                response, _ = self._call(base_role, "POST")
                self.assertEqual(response.status_code, 403, response.text)


class AccessStatusTests(unittest.IsolatedAsyncioTestCase):
    """`GET .../access-status` backs the owner-only Cluster Details panel.

    It runs on every open *while access already works*, so unlike grant/revoke it must
    never raise for a cluster that simply cannot hold an access entry.
    """

    def setUp(self):
        self.eks = MagicMock(name="eks")
        self.conn = MagicMock(name="connection")
        self.conn.role_arn = ROLE_ARN
        self.conn.auth_method = "oidc_role"
        self.conn.region = REGION
        self.enter(patch.dict(os.environ, {}, clear=False))
        os.environ.pop("TESSERAK_CLUSTER_ACCESS_FILE", None)
        self.enter(patch.object(ca, "_CONNECTOR_MANAGER", MagicMock(
            get_connection_for_account=AsyncMock(return_value=self.conn))))
        self.enter(patch.object(ca, "_describe_eks_cluster_cached", return_value={
            "accessConfig": {"authenticationMode": "API_AND_CONFIG_MAP"}}))
        self.enter(patch.object(ca, "_eks_client_for", return_value=self.eks))
        self.audit = []
        self.enter(patch.object(
            ca, "_record_cluster_access_audit",
            side_effect=lambda **kwargs: self.audit.append(kwargs)))

    def enter(self, context):
        result = context.start()
        self.addCleanup(context.stop)
        return result

    async def status(self):
        return await ca.get_connector_eks_access_status(
            "owner@example.com", ACCOUNT, REGION, NAME, org_id=ORG_ID
        )

    async def test_reports_the_tier_actually_associated_with_the_entry(self):
        self.eks.list_associated_access_policies.return_value = {
            "accessPolicies": [{"policyArn": ca.EKS_ACCESS_POLICY_LEVELS["cluster_admin"]}]
        }
        result = await self.status()
        self.assertTrue(result["available"])
        self.assertTrue(result["supported"])
        self.assertEqual(result["authMode"], "API_AND_CONFIG_MAP")
        self.assertEqual(result["entryExists"], True)
        self.assertEqual(result["currentLevel"], "cluster_admin")
        self.assertEqual(result["associatedPolicyArns"], [ca.EKS_ACCESS_POLICY_LEVELS["cluster_admin"]])
        self.assertEqual(result["principalArn"], ROLE_ARN)

    async def test_a_third_party_policy_alone_leaves_the_tier_unnamed(self):
        self.eks.list_associated_access_policies.return_value = {
            "accessPolicies": [{"policyArn": "arn:aws:eks::aws:cluster-access-policy/SomeVendorPolicy"}]
        }
        result = await self.status()
        self.assertEqual(result["entryExists"], True)
        self.assertIsNone(result["currentLevel"])

    async def test_absent_entry_is_reported_as_not_granted(self):
        self.eks.list_associated_access_policies.side_effect = client_error("ResourceNotFoundException")
        result = await self.status()
        self.assertEqual(result["entryExists"], False)
        self.assertIsNone(result["currentLevel"])
        self.assertEqual(result["associatedPolicyArns"], [])

    async def test_an_unreadable_policy_list_reports_unknown_rather_than_failing(self):
        # A least-privilege connector may be denied `eks:ListAssociatedAccessPolicies`;
        # that is "tier unknown", not "no entry", and must not break the whole panel.
        self.eks.list_associated_access_policies.side_effect = client_error("AccessDeniedException")
        result = await self.status()
        self.assertIsNone(result["entryExists"])
        self.assertIn("cannot read its own EKS access policies", result["reason"])

    async def test_status_is_a_pure_read_that_never_mutates_or_audits(self):
        self.eks.list_associated_access_policies.return_value = {"accessPolicies": []}
        result = await self.status()
        self.assertEqual(result["entryExists"], True)
        self.eks.create_access_entry.assert_not_called()
        self.eks.associate_access_policy.assert_not_called()
        self.eks.disassociate_access_policy.assert_not_called()
        self.eks.delete_access_entry.assert_not_called()
        self.assertEqual(self.audit, [])

    async def test_config_map_clusters_come_back_unsupported_with_remediation(self):
        # The owner should see what to run without first triggering a failed grant.
        with patch.object(ca, "_describe_eks_cluster_cached", return_value={
                "accessConfig": {"authenticationMode": "CONFIG_MAP"}}):
            result = await self.status()
        self.assertTrue(result["available"])
        self.assertFalse(result["supported"])
        self.assertEqual(result["authMode"], "CONFIG_MAP")
        self.assertIn("eksctl create iamidentitymapping", result["eksctlCommand"])
        self.assertIn("kube-system/aws-auth", result["reason"])
        self.eks.list_associated_access_policies.assert_not_called()

    async def test_iam_user_principal_is_available_but_cannot_use_access_entries(self):
        self.conn.role_arn = f"arn:aws:iam::{ACCOUNT}:user/tesserak-user"
        result = await self.status()
        self.assertTrue(result["available"])
        self.assertFalse(result["supported"])
        self.assertIn("mapUsers", result["reason"])
        self.eks.list_associated_access_policies.assert_not_called()

    async def test_delegated_read_only_mode_reports_unavailable_instead_of_raising(self):
        with patch.dict(os.environ, {"TESSERAK_CLUSTER_ACCESS_FILE": "/enrolled/x.json"}):
            result = await self.status()
        self.assertFalse(result["available"])
        self.assertFalse(result["supported"])

    async def test_missing_connector_reports_unavailable_instead_of_raising(self):
        with patch.object(ca, "_CONNECTOR_MANAGER", MagicMock(
                get_connection_for_account=AsyncMock(return_value=None))):
            result = await self.status()
        self.assertFalse(result["available"])

    async def test_invalid_cluster_target_is_still_rejected(self):
        with self.assertRaises(HTTPException) as ctx:
            await ca.get_connector_eks_access_status(
                "owner@example.com", "not-an-account", REGION, NAME, org_id=ORG_ID
            )
        self.assertEqual(ctx.exception.status_code, 400)


class AccessStatusRouteTests(unittest.TestCase):
    """The status read exposes the connector's principal and tier, so it fails closed too."""

    def _tenant(self, base_role):
        import org_context

        return org_context.TenantContext(
            user_email="member@example.com",
            org_id=ORG_ID,
            org_slug="deloitte",
            org_name="Deloitte",
            account_type="organization",
            base_role=base_role,
            is_personal=False,
        )

    def _call(self, base_role):
        import cluster_explorer as explorer
        import org_context

        app = FastAPI()
        app.include_router(explorer.router)
        client = TestClient(app)
        status_mock = AsyncMock(return_value={"available": True, "supported": True})
        with patch.object(org_context, "resolve_tenant_context", AsyncMock(return_value=self._tenant(base_role))), \
             patch.object(explorer, "resolve_effective_permissions", MagicMock(return_value={"clusters:write"})), \
             patch.object(explorer, "require_platform_permission", MagicMock(return_value=None)), \
             patch.object(ca, "get_connector_eks_access_status", status_mock), \
             patch.object(explorer, "get_db", MagicMock()):
            response = client.get(f"/api/kubernetes/{ACCOUNT}/{REGION}/{NAME}/access-status")
        return response, status_mock

    def test_owner_reads_the_live_access_status(self):
        response, status_mock = self._call("owner")
        self.assertEqual(response.status_code, 200, response.text)
        status_mock.assert_awaited_once()

    def test_non_owners_cannot_read_the_access_status(self):
        for base_role in ("admin", "operator", "viewer"):
            with self.subTest(base_role=base_role):
                response, status_mock = self._call(base_role)
                self.assertEqual(response.status_code, 403, response.text)
                status_mock.assert_not_awaited()




def _ca_cert_data_b64():
    """A parseable EKS-style CA payload; base64 of PEM, as describe_cluster returns it."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "tesserak-test")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(1)
            .not_valid_before(datetime.now(timezone.utc) - timedelta(minutes=1))
            .not_valid_after(datetime.now(timezone.utc) + timedelta(days=1))
            .sign(key, hashes.SHA256()))
    return base64.b64encode(cert.public_bytes(serialization.Encoding.PEM)).decode()


class FailClosedRbacTests(unittest.IsolatedAsyncioTestCase):
    """Connector access must never resolve without a workspace-scoped policy set."""

    INFO = {"endpoint": "https://example.gr1.us-west-2.eks.amazonaws.com",
            "certificateAuthority": {"data": _ca_cert_data_b64()}}

    async def _access(self, org_id, user_email):
        with patch.object(ca, "_CONNECTOR_MANAGER", MagicMock(
                get_connection_for_account=AsyncMock(return_value=MagicMock()))), \
             patch.object(ca, "_describe_eks_cluster_cached", return_value=dict(self.INFO)), \
             patch.object(ca, "_build_connector_connection", return_value=MagicMock()), \
             patch.object(ca, "resolve_effective_permissions", MagicMock(return_value=MagicMock())) as resolve:
            await ca.build_connector_cluster_access(
                user_email, "iss", ACCOUNT, REGION, NAME, org_id=org_id
            )
        return resolve

    async def test_unscoped_identity_never_reaches_the_connector(self):
        for org_id, user_email in [("", "owner@example.com"), (ORG_ID, ""), (None, None)]:
            with self.subTest(org_id=org_id, user_email=user_email):
                with self.assertRaises(HTTPException) as ctx:
                    await ca.build_connector_cluster_access(
                        user_email, "iss", ACCOUNT, REGION, NAME, org_id=org_id
                    )
                self.assertEqual(ctx.exception.status_code, 403)

    async def test_resolved_workspace_yields_enforced_permissions(self):
        resolve = await self._access(ORG_ID, "owner@example.com")
        resolve.assert_called_once()
        self.assertEqual(resolve.call_args.args[0], ORG_ID)

    async def test_unresolvable_policy_set_fails_as_unavailable(self):
        with patch.object(ca, "_CONNECTOR_MANAGER", MagicMock(
                get_connection_for_account=AsyncMock(return_value=MagicMock()))), \
             patch.object(ca, "_describe_eks_cluster_cached", return_value=dict(self.INFO)), \
             patch.object(ca, "_build_connector_connection", return_value=MagicMock()), \
             patch.object(ca, "resolve_effective_permissions", MagicMock(side_effect=RuntimeError("db down"))):
            with self.assertRaises(HTTPException) as ctx:
                await ca.build_connector_cluster_access(
                    "owner@example.com", "iss", ACCOUNT, REGION, NAME, org_id=ORG_ID
                )
        self.assertEqual(ctx.exception.status_code, 503)


if __name__ == "__main__":
    unittest.main()
