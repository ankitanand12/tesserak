"""One connector per AWS account, enforced globally in the application layer.

`TesserakRole-*` grants account-wide EKS permissions, so a second Tesserak workspace
pointing at the same AWS account could otherwise reach the first workspace's clusters
and their access entries. These tests pin the 409 contract for create/update and the
early `alreadyConnected` warning returned by the connection-test endpoint.
"""
import asyncio
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

from cryptography.fernet import Fernet

from fastapi import HTTPException

import connections
from db import AwsConnectionRecord, DatabaseManager, OrgMembershipRecord, OrganizationRecord

ACCOUNT_A = "111111111111"
ACCOUNT_B = "222222222222"
ACCOUNT_FREE = "333333333333"
ORG_ONE = "org-uniq-one"
ORG_TWO = "org-uniq-two"

# Distinct fake STS account per bound access key, keyed the way `get_boto_client` passes it.
ACCOUNT_BY_ACCESS_KEY = {
    "AKIA_UNIQ_A": ACCOUNT_A,
    "AKIA_UNIQ_DUP": ACCOUNT_A,
    "AKIA_UNIQ_OTHER": ACCOUNT_A,
    "AKIA_UNIQ_B": ACCOUNT_B,
    "AKIA_UNIQ_FREE": ACCOUNT_FREE,
}


def fake_boto_client(service, **kwargs):
    client = MagicMock()
    # `TesserakRole-*` connectors resolve through an assume-role base client, which the
    # pooled client cache reuses for the later GetCallerIdentity call.
    client.assume_role.return_value = {
        "Credentials": {
            "AccessKeyId": "ASIA-UNIQ",
            "SecretAccessKey": "SEC-UNIQ",
            "SessionToken": "TOK-UNIQ",
            "Expiration": "2027-01-01T00:00:00Z",
        },
        "AssumedRoleUser": {"Arn": "arn:aws:sts::111111111111:assumed-role/TesserakRole/sess"},
    }
    client.get_caller_identity.return_value = {
        "Account": ACCOUNT_BY_ACCESS_KEY.get(kwargs.get("aws_access_key_id"), ACCOUNT_A)
    }
    return client


def new_db(name):
    tmp_root = tempfile.mkdtemp(prefix="tesserak-uniq-")
    db = DatabaseManager(f"sqlite:///{os.path.join(tmp_root, name)}")
    db.init_schema()
    return db


def seed_connection_record(db, connection_id, account_id, org_id, user_email="owner@uniq.io"):
    """Insert a connector row directly, bypassing `ConnectionManager` validation."""
    with db.session_scope() as session:
        session.add(
            AwsConnectionRecord(
                id=connection_id,
                org_id=org_id,
                user_email=connections.normalize_email(user_email),
                account_name=f"Seeded {connection_id}",
                access_key=f"key:{connection_id}",
                secret_key_enc="",
                region="us-east-1",
                type="aws",
                status="connected",
                created_at="2026-12-09T00:00:00",
                last_updated="2026-12-09T00:00:00",
                auth_method="access_key",
                role_arn=None,
                account_id=account_id,
            )
        )


def seed_org(db, org_id, name, user_email="owner@uniq.io"):
    """Register a workspace so org-scoped secret encryption has a wrapped DEK."""
    with db.session_scope() as session:
        session.add(
            OrganizationRecord(
                id=org_id,
                slug=org_id,
                name=name,
                account_type="organization",
                dek_enc=db.encrypt_str(Fernet.generate_key().decode("ascii")),
                created_by=connections.normalize_email(user_email),
            )
        )
        session.add(
            OrgMembershipRecord(
                org_id=org_id,
                user_email=connections.normalize_email(user_email),
                base_role="owner",
            )
        )


class ConnectionManagerUniquenessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = new_db("uniq.db")
        seed_org(self.db, ORG_ONE, "Uniq Org One", "ops@tesserak.io")
        seed_org(self.db, ORG_TWO, "Uniq Org Two", "admin@other.io")
        self.manager = connections.ConnectionManager(storage_path=tempfile.gettempdir(), db=self.db)

    def credentials(self, access_key, **overrides):
        payload = {
            "authMethod": "access_key",
            "accessKey": access_key,
            "secretKey": "SEC-UNIQ",
            "region": "us-east-1",
            "accountName": f"Uniq {access_key}",
        }
        payload.update(overrides)
        return connections.ConnectionBase(**payload)

    async def create(self, access_key, org_id=ORG_ONE, user_email="ops@tesserak.io"):
        with patch("boto3.client", side_effect=fake_boto_client):
            return await self.manager.create_connection(
                self.credentials(access_key), user_email, org_id=org_id
            )

    async def test_first_connector_for_an_account_is_allowed(self):
        created = await self.create("AKIA_UNIQ_A")
        self.assertEqual(created.accountId, ACCOUNT_A)
        self.assertEqual(created.status, "connected")

    async def test_same_account_in_same_workspace_is_rejected(self):
        await self.create("AKIA_UNIQ_A")
        with self.assertRaises(HTTPException) as ctx:
            await self.create("AKIA_UNIQ_DUP")
        self.assertEqual(ctx.exception.status_code, 409)
        detail = ctx.exception.detail
        self.assertEqual(
            detail,
            f"AWS account {ACCOUNT_A} is already connected in this workspace. "
            "Edit or remove the existing connector first.",
        )
        # Non-leaking: never names the workspace or the member that holds the account.
        self.assertNotIn(ORG_ONE, detail)
        self.assertNotIn("ops@tesserak.io", detail)

    async def test_same_account_in_another_workspace_is_rejected(self):
        await self.create("AKIA_UNIQ_A", org_id=ORG_ONE)
        with self.assertRaises(HTTPException) as ctx:
            await self.create("AKIA_UNIQ_OTHER", org_id=ORG_TWO, user_email="admin@other.io")
        self.assertEqual(ctx.exception.status_code, 409)
        detail = ctx.exception.detail
        self.assertEqual(
            detail,
            f"AWS account {ACCOUNT_A} is already connected to another Tesserak workspace. "
            "Disconnect it there first before connecting it here.",
        )
        self.assertNotIn(ORG_ONE, detail)
        self.assertNotIn(ORG_TWO, detail)
        self.assertNotIn("admin@other.io", detail)

    async def test_distinct_accounts_coexist_in_one_workspace(self):
        first = await self.create("AKIA_UNIQ_A")
        second = await self.create("AKIA_UNIQ_B")
        self.assertEqual(first.accountId, ACCOUNT_A)
        self.assertEqual(second.accountId, ACCOUNT_B)
        self.assertNotEqual(first.id, second.id)

    async def test_concurrent_creates_for_one_account_yield_one_connector_and_one_409(self):
        # Two near-simultaneous creates for the same account. The create lock serializes the
        # conflict check together with the upsert, so exactly one wins and the other is
        # rejected with 409. (STS verify runs via asyncio.to_thread, so gather interleaves the
        # two coroutines up to the lock; the check+commit inside the lock makes the outcome
        # deterministic — one connector row, one 409.)
        with patch("boto3.client", side_effect=fake_boto_client):
            results = await asyncio.gather(
                self.manager.create_connection(
                    self.credentials("AKIA_UNIQ_A"), "ops@tesserak.io", org_id=ORG_ONE
                ),
                self.manager.create_connection(
                    self.credentials("AKIA_UNIQ_DUP"), "ops@tesserak.io", org_id=ORG_ONE
                ),
                return_exceptions=True,
            )
        created = [r for r in results if not isinstance(r, BaseException)]
        conflicts = [r for r in results if isinstance(r, HTTPException)]
        self.assertEqual(len(created), 1)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0].status_code, 409)
        with self.db.session_scope() as session:
            rows = session.query(AwsConnectionRecord).filter_by(account_id=ACCOUNT_A).all()
        self.assertEqual(len(rows), 1)

    async def test_repeating_the_same_credentials_updates_in_place(self):
        first = await self.create("AKIA_UNIQ_A")
        again = await self.create("AKIA_UNIQ_A")
        self.assertEqual(first.id, again.id)

    async def test_editing_a_connector_exempts_itself_from_the_account_check(self):
        existing = await self.create("AKIA_UNIQ_A")
        with patch("boto3.client", side_effect=fake_boto_client):
            updated = await self.manager.update_connection(
                existing.id,
                connections.ConnectionUpdate(accountId=ACCOUNT_A, accountName="Renamed"),
                org_id=ORG_ONE,
                validate=False,
            )
        self.assertIsNotNone(updated)
        self.assertEqual(updated.accountName, "Renamed")
        self.assertEqual(updated.accountId, ACCOUNT_A)

    async def test_editing_a_connector_onto_a_taken_account_is_rejected(self):
        held = await self.create("AKIA_UNIQ_A")
        target = await self.create("AKIA_UNIQ_B")
        with self.assertRaises(HTTPException) as ctx:
            await self.manager.update_connection(
                target.id,
                connections.ConnectionUpdate(accountId=ACCOUNT_A),
                org_id=ORG_ONE,
                validate=False,
            )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn(ACCOUNT_A, ctx.exception.detail)
        # Connector ids are internal identifiers and never surface in the response.
        self.assertNotIn(held.id, ctx.exception.detail)
        self.assertNotIn(target.id, ctx.exception.detail)

    async def test_legacy_duplicate_rows_do_not_block_startup_or_reads(self):
        seed_connection_record(self.db, "conn-legacy-1", ACCOUNT_A, ORG_ONE)
        seed_connection_record(self.db, "conn-legacy-2", ACCOUNT_A, ORG_TWO)
        with self.db.session_scope() as session:
            session.add(
                AwsConnectionRecord(  # pre-org (global) connector already bound to the account
                    id="conn-legacy-global",
                    org_id=None,
                    user_email=connections.normalize_email("legacy@tesserak.io"),
                    account_name="Legacy global",
                    access_key="key:legacy-global",
                    secret_key_enc="",
                    region="us-east-1",
                    type="aws",
                    status="connected",
                    created_at="2026-12-09T00:00:00",
                    last_updated="2026-12-09T00:00:00",
                    auth_method="access_key",
                    account_id=ACCOUNT_A,
                )
            )
        # Re-running the schema migration with duplicates present must still succeed.
        self.db.init_schema()
        listed = await self.manager.list_connections("ops@tesserak.io", org_id=ORG_ONE)
        self.assertEqual(len(listed), 1)

        same = self.manager._find_account_conflict_sync(ACCOUNT_A, ORG_ONE)
        other = self.manager._find_account_conflict_sync(ACCOUNT_A, ORG_TWO)
        self.assertEqual(same["scope"], "same_workspace")
        self.assertEqual(other["scope"], "other_workspace")

    async def test_conflict_lookup_ignores_free_and_unverified_accounts(self):
        seed_connection_record(self.db, "conn-legacy-1", ACCOUNT_A, ORG_ONE)
        self.assertIsNone(self.manager._find_account_conflict_sync("", ORG_ONE))
        self.assertIsNone(self.manager._find_account_conflict_sync(None, ORG_TWO))
        self.assertIsNone(self.manager._find_account_conflict_sync(ACCOUNT_B, ORG_ONE))

    async def test_conflict_lookup_skips_only_the_named_connector_row(self):
        solo_db = new_db("solo.db")
        seed_org(solo_db, ORG_ONE, "Uniq Org One", "ops@tesserak.io")
        seed_connection_record(solo_db, "conn-self", ACCOUNT_A, ORG_ONE)
        manager = connections.ConnectionManager(storage_path=tempfile.gettempdir(), db=solo_db)

        # Exempting the connector being edited suppresses its own row...
        self.assertIsNone(
            manager._find_account_conflict_sync(ACCOUNT_A, ORG_ONE, exclude_connection_id="conn-self")
        )
        # ...but the same account is still claimed for every other workspace.
        conflict = manager._find_account_conflict_sync(ACCOUNT_A, ORG_TWO)
        self.assertIsNotNone(conflict)
        self.assertEqual(conflict["scope"], "other_workspace")
        self.assertEqual(conflict["connectionId"], "conn-self")

    async def test_conflict_lookup_treats_identical_same_scope_credentials_as_one_identity(self):
        seed_connection_record(self.db, "conn-self", ACCOUNT_A, ORG_ONE)
        # Identical credentials in the same workspace are a re-save, not a second connector.
        self.assertIsNone(
            self.manager._find_account_conflict_sync(
                ACCOUNT_A, ORG_ONE, self_access_key="key:conn-self"
            )
        )
        # The same credentials in another workspace are still a second connector.
        conflict = self.manager._find_account_conflict_sync(
            ACCOUNT_A, ORG_TWO, self_access_key="key:conn-self"
        )
        self.assertIsNotNone(conflict)
        self.assertEqual(conflict["scope"], "other_workspace")

    def test_conflict_messages_never_leak_workspace_or_member_details(self):
        held = {
            "scope": "same_workspace",
            "connectionId": "conn-secret",
            "orgId": ORG_TWO,
            "accountId": ACCOUNT_A,
        }
        same = connections.ConnectionManager.account_conflict_message(held)
        other = connections.ConnectionManager.account_conflict_message(
            {**held, "scope": "other_workspace"}
        )
        for message in (same, other):
            self.assertNotIn(ORG_TWO, message)
            self.assertNotIn("conn-secret", message)
            self.assertIn(ACCOUNT_A, message)
        self.assertTrue(same.endswith("Edit or remove the existing connector first."))
        self.assertTrue(other.endswith("Disconnect it there first before connecting it here."))


class ImportSkipReportTests(unittest.TestCase):
    """`import_org_bundle` skips connectors whose account is already connected or duplicated
    within the bundle, reports them non-fatally, and never leaks holding-workspace details."""

    def setUp(self):
        self.dst_db = new_db("import_skip.db")
        # A committed workspace already holds ACCOUNT_A, in a different org than the import.
        seed_org(self.dst_db, "holder-org", "Holder Org", "holder@tesserak.io")
        seed_connection_record(self.dst_db, "conn-holder", ACCOUNT_A, "holder-org")

    def tearDown(self):
        self.dst_db.engine.dispose()

    def build_bundle(self):
        def item(name, account_id=None, access_key="AKIA_X"):
            payload = {
                "accountName": name,
                "authMethod": "access_key",
                "accessKey": access_key,
                "secretKey": "",
                "region": "us-east-1",
                "type": "aws",
            }
            if account_id is not None:
                payload["accountId"] = account_id
            return payload

        return {
            "schemaVersion": "tesserak.org.bundle/v1",
            "organization": {
                "name": "Imported Org",
                "createdBy": "dst@tesserak.io",
                "accountType": "organization",
            },
            "includeSecrets": False,
            "exportedBy": "dst@tesserak.io",
            "data": {
                "awsConnections": [
                    item("Taken", ACCOUNT_A, "AKIA_TAKEN"),
                    item("Free", ACCOUNT_FREE, "AKIA_FREE"),
                    item("Taken Dup", ACCOUNT_A, "AKIA_TAKEN_DUP"),
                    item("Unresolvable", None, "AKIA_NO_ACCT"),
                ],
            },
        }

    def test_import_skips_connected_and_duplicate_accounts_and_reports_them(self):
        import org_portability

        result = org_portability.import_org_bundle(
            self.build_bundle(),
            owner_email="dst@tesserak.io",
            db=self.dst_db,
        )
        new_org_id = result["organization"]["id"]

        # ACCOUNT_FREE + the unresolvable connector import; ACCOUNT_A (already connected) and
        # its in-bundle duplicate are skipped.
        self.assertEqual(result["importedCounts"]["awsConnections"], 2)

        skipped = result["skippedAwsConnections"]
        self.assertEqual(len(skipped), 2)
        already = [s for s in skipped if s["reason"] == "already_connected"]
        dup = [s for s in skipped if s["reason"] == "duplicate_in_bundle"]
        self.assertEqual(len(already), 1)
        self.assertEqual(already[0]["accountId"], ACCOUNT_A)
        self.assertEqual(already[0]["accountName"], "Taken")
        self.assertEqual(len(dup), 1)
        self.assertEqual(dup[0]["accountId"], ACCOUNT_A)
        self.assertEqual(dup[0]["accountName"], "Taken Dup")

        # The unresolvable connector WAS imported (stored with a NULL account); the skipped
        # ones are absent.
        with self.dst_db.session_scope() as session:
            rows = {
                r.account_name: r
                for r in session.query(AwsConnectionRecord).filter_by(org_id=new_org_id).all()
            }
        self.assertIn("Free", rows)
        self.assertIn("Unresolvable", rows)
        self.assertNotIn("Taken", rows)
        self.assertNotIn("Taken Dup", rows)
        self.assertIsNone(rows["Unresolvable"].account_id)

        # Non-leaking: the report carries no holding-workspace org id/name or connector id.
        blob = json.dumps(result)
        self.assertNotIn("holder-org", blob)
        self.assertNotIn("Holder Org", blob)
        self.assertNotIn("conn-holder", blob)
        self.assertNotIn("holder@tesserak.io", blob)


class ConnectionTestWarningTests(unittest.IsolatedAsyncioTestCase):
    """`POST /api/connections/test` warns early when the verified account is already connected."""

    def setUp(self):
        import auth
        import main as backend_main
        import org_context
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        self.org_context = org_context
        self.backend_main = backend_main
        self.auth = auth

        app = FastAPI()
        app.include_router(org_context.router)
        app.include_router(backend_main.app.router)
        self.client = TestClient(app)

        self.db = new_db("warning.db")
        seed_org(self.db, ORG_ONE, "Uniq Org One", "owner@uniq.io")
        self.manager = connections.ConnectionManager(storage_path=tempfile.gettempdir(), db=self.db)
        self.headers = {"X-User-Email": "owner@uniq.io", "X-Org-Id": ORG_ONE}
        # Header-only identity is how the suite exercises authenticated routes.
        self._dev_auth = patch.dict(os.environ, {"TESSERAK_ALLOW_DEV_HEADER_AUTH": "true"})
        self._dev_auth.start()
        self.addCleanup(self._dev_auth.stop)

    def post(self, url, access_key):
        return self.client.post(
            url,
            headers=self.headers,
            json={
                "authMethod": "access_key",
                "accessKey": access_key,
                "secretKey": "SEC-UNIQ",
                "region": "us-east-1",
                "accountName": "Uniq Probe",
            },
        )

    def patched(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(self.org_context, "get_db", return_value=self.db))
        stack.enter_context(patch.object(self.backend_main, "get_db", return_value=self.db))
        stack.enter_context(patch.object(self.backend_main, "connection_manager", self.manager))
        # Skip the real Auth0 verifier while keeping header-only identity enabled.
        stack.enter_context(patch.object(self.auth, "_require_auth_dependency", None))
        stack.enter_context(
            patch.dict(
                os.environ,
                {
                    "TESSERAK_ALLOW_DEV_HEADER_AUTH": "true",
                    "TESSERAK_ASSUME_ROLE_ACCESS_KEY_ID": "AKIA_UNIQ_BASE",
                    "TESSERAK_ASSUME_ROLE_SECRET_ACCESS_KEY": "SEC-UNIQ-BASE",
                },
            )
        )
        stack.enter_context(patch("boto3.client", side_effect=fake_boto_client))
        return stack

    def test_free_account_reports_no_conflict(self):
        with self.patched():
            response = self.post("/api/connections/test", "AKIA_UNIQ_FREE")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["status"], "success")
        self.assertEqual(body["accountId"], ACCOUNT_FREE)
        self.assertFalse(body["alreadyConnected"])
        self.assertIsNone(body["conflictScope"])
        self.assertIsNone(body["conflictMessage"])

    def test_taken_account_warns_without_blocking_the_test(self):
        seed_connection_record(self.db, "conn-a", ACCOUNT_A, ORG_TWO)
        with self.patched():
            response = self.post("/api/connections/test", "AKIA_UNIQ_A")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["status"], "success")
        self.assertTrue(body["alreadyConnected"])
        self.assertEqual(body["conflictScope"], "other_workspace")
        self.assertIn(ACCOUNT_A, body["conflictMessage"])
        # The holding workspace's name and the connector id stay out of the response.
        self.assertNotIn(ORG_TWO, body["conflictMessage"])
        self.assertNotIn("conn-a", body["conflictMessage"])

    def test_editing_an_existing_connector_does_not_warn_about_itself(self):
        seed_connection_record(self.db, "conn-self", ACCOUNT_A, ORG_ONE)
        with self.patched():
            self_call = self.post("/api/connections/test?connectionId=conn-self", "AKIA_UNIQ_A")
        self.assertEqual(self_call.status_code, 200, self_call.text)
        self.assertFalse(self_call.json()["alreadyConnected"])
        self.assertIsNone(self_call.json()["conflictScope"])

        with self.patched():
            other_call = self.post("/api/connections/test", "AKIA_UNIQ_A")
        self.assertEqual(other_call.status_code, 200, other_call.text)
        self.assertTrue(other_call.json()["alreadyConnected"])
        self.assertEqual(other_call.json()["conflictScope"], "same_workspace")


if __name__ == "__main__":
    unittest.main()