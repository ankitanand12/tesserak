"""Phase 1 unit tests for multi-method AWS connector schema, STS resolver, pooling, redaction, and updates."""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from botocore import UNSIGNED
from pydantic import ValidationError
from sqlalchemy import create_engine, inspect, text

import connections
from db import AwsConnectionRecord, DatabaseManager, OrganizationRecord


class AwsAuthSchemaMigrationTests(unittest.TestCase):
    def test_fresh_schema_and_existing_sqlite_column_migration_idempotency(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Fresh schema includes all Phase 1 columns and indexes
            fresh_db = DatabaseManager(f"sqlite:///{tmp}/fresh.db")
            fresh_db.init_schema()
            insp = inspect(fresh_db.engine)
            cols = {c["name"]: c for c in insp.get_columns("aws_connections")}
            for expected in (
                "auth_method",
                "role_arn",
                "external_id_enc",
                "account_id",
                "cluster_role_arn",
                "node_role_arn",
                "permission_tier",
            ):
                self.assertIn(expected, cols)
            self.assertFalse(cols["auth_method"]["nullable"])
            indexes = [ix["column_names"] for ix in insp.get_indexes("aws_connections")]
            self.assertIn(["account_id"], indexes)
            fresh_db.engine.dispose()

            # 2. Existing pre-Phase-1 SQLite DB (already has org_id + uq_aws_conn_org_type_key, missing new columns)
            pre_path = f"{tmp}/pre_phase1.db"
            raw_engine = create_engine(f"sqlite:///{pre_path}")
            with raw_engine.begin() as conn:
                conn.execute(text("""
                    CREATE TABLE aws_connections (
                        id VARCHAR(128) PRIMARY KEY,
                        org_id VARCHAR(64),
                        user_email VARCHAR(255) NOT NULL,
                        account_name VARCHAR(255) NOT NULL,
                        access_key VARCHAR(128) NOT NULL,
                        secret_key_enc TEXT NOT NULL,
                        region VARCHAR(64),
                        type VARCHAR(32) NOT NULL,
                        status VARCHAR(32) NOT NULL,
                        created_at VARCHAR(64) NOT NULL,
                        last_updated VARCHAR(64) NOT NULL,
                        CONSTRAINT uq_aws_conn_org_type_key UNIQUE (org_id, type, access_key)
                    )
                """))
                conn.execute(text("""
                    INSERT INTO aws_connections
                    VALUES ('aws-legacy-1', NULL, 'ops@acme.io', 'Legacy Acct', 'AKIALEGACY1', 'plain-sec', 'us-east-1', 'aws', 'connected', 't', 't')
                """))
            raw_engine.dispose()

            pre_db = DatabaseManager(f"sqlite:///{pre_path}")
            pre_db.init_schema()
            pre_db.migrate_legacy_user_tenants()  # Repeat call must be idempotent

            insp2 = inspect(pre_db.engine)
            cols2 = {c["name"] for c in insp2.get_columns("aws_connections")}
            self.assertTrue(
                {"auth_method", "role_arn", "external_id_enc", "account_id", "cluster_role_arn", "node_role_arn", "permission_tier"}
                <= cols2
            )
            indexes2 = [ix["column_names"] for ix in insp2.get_indexes("aws_connections")]
            self.assertIn(["account_id"], indexes2)
            with pre_db.session_scope() as session:
                row = session.get(AwsConnectionRecord, "aws-legacy-1")
                self.assertEqual(row.auth_method, "access_key")
                self.assertTrue(row.org_id)
            pre_db.engine.dispose()

    def test_legacy_pre_multitenant_sqlite_migrates_and_reencrypts_external_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            legacy_path = f"{tmp}/legacy_pre_org.db"
            raw_engine = create_engine(f"sqlite:///{legacy_path}")
            with raw_engine.begin() as conn:
                conn.execute(text("""
                    CREATE TABLE app_settings (
                        key VARCHAR(128) PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at DATETIME NOT NULL
                    )
                """))
                conn.execute(text("""
                    CREATE TABLE aws_connections (
                        id VARCHAR(128) PRIMARY KEY,
                        user_email VARCHAR(255) NOT NULL,
                        account_name VARCHAR(255) NOT NULL,
                        access_key VARCHAR(128) NOT NULL,
                        secret_key_enc TEXT NOT NULL,
                        region VARCHAR(64),
                        type VARCHAR(32) NOT NULL,
                        status VARCHAR(32) NOT NULL,
                        created_at VARCHAR(64) NOT NULL,
                        last_updated VARCHAR(64) NOT NULL,
                        CONSTRAINT uq_aws_conn_user_type_key UNIQUE (user_email, type, access_key)
                    )
                """))
            raw_engine.dispose()

            db = DatabaseManager(f"sqlite:///{legacy_path}")
            with patch.dict(os.environ, {"TESSERAK_SESSION_SECRET": "test-legacy-secret-123456"}):
                v1_secret = db.encrypt_str("SEC-LEGACY-V1")
                v1_ext = db.encrypt_str("EXT-LEGACY-V1")
                with db.engine.begin() as conn:
                    conn.execute(
                        text("""
                            INSERT INTO aws_connections
                            (id, user_email, account_name, access_key, secret_key_enc, region, type, status, created_at, last_updated)
                            VALUES ('aws-pre-org-1', 'founder@acme.io', 'Legacy Acct', 'AKIALEGACY2', :sec, 'us-east-1', 'aws', 'connected', 't', 't')
                        """),
                        {"sec": v1_secret},
                    )
                    # Simulate an existing row that already had external_id_enc added before org migration
                    conn.execute(text("ALTER TABLE aws_connections ADD COLUMN external_id_enc TEXT"))
                    conn.execute(
                        text("UPDATE aws_connections SET external_id_enc = :ext WHERE id = 'aws-pre-org-1'"),
                        {"ext": v1_ext},
                    )

                db.init_schema()
                insp = inspect(db.engine)
                uqs = [u["column_names"] for u in insp.get_unique_constraints("aws_connections")]
                self.assertIn(["org_id", "type", "access_key"], uqs)
                cols = {c["name"] for c in insp.get_columns("aws_connections")}
                self.assertTrue({"auth_method", "role_arn", "external_id_enc", "account_id"} <= cols)

                with db.session_scope() as session:
                    row = session.get(AwsConnectionRecord, "aws-pre-org-1")
                    self.assertTrue(row.org_id)
                    self.assertTrue(row.secret_key_enc.startswith("enc:v2:"))
                    self.assertTrue(row.external_id_enc.startswith("enc:v2:"))
                    self.assertEqual(db.decrypt_org_str(row.org_id, row.secret_key_enc), "SEC-LEGACY-V1")
                    self.assertEqual(db.decrypt_org_str(row.org_id, row.external_id_enc), "EXT-LEGACY-V1")
            db.engine.dispose()

    def test_postgresql_migration_ddl_adds_missing_columns_and_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/pg_sim.db")
            executed_sql = []

            class _FakeConn:
                def execute(self, stmt, *args, **kwargs):
                    executed_sql.append(str(stmt))

            class _FakeCtx:
                def __enter__(self):
                    return _FakeConn()

                def __exit__(self, *args):
                    return False

            fake_insp = MagicMock()
            fake_insp.get_columns.return_value = [
                {"name": "id"},
                {"name": "org_id"},
                {"name": "user_email"},
                {"name": "account_name"},
                {"name": "access_key"},
                {"name": "secret_key_enc"},
                {"name": "region"},
                {"name": "type"},
                {"name": "status"},
                {"name": "created_at"},
                {"name": "last_updated"},
            ]
            fake_insp.get_indexes.return_value = [{"column_names": ["org_id"]}]

            with patch.object(db.engine, "begin", return_value=_FakeCtx()):
                db._migrate_aws_connections_schema(fake_insp, {"aws_connections"})

            joined = "\n".join(executed_sql)
            self.assertIn("ADD COLUMN auth_method VARCHAR(32) NOT NULL DEFAULT 'access_key'", joined)
            self.assertIn("ADD COLUMN role_arn VARCHAR(512)", joined)
            self.assertIn("ADD COLUMN external_id_enc TEXT", joined)
            self.assertIn("ADD COLUMN account_id VARCHAR(32)", joined)
            self.assertIn("ADD COLUMN cluster_role_arn VARCHAR(512)", joined)
            self.assertIn("ADD COLUMN node_role_arn VARCHAR(512)", joined)
            self.assertIn("ADD COLUMN permission_tier VARCHAR(32)", joined)
            self.assertIn("ix_aws_connections_account_id", joined)
            db.engine.dispose()


class AwsAuthCredentialsAndPoolingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_mgr = DatabaseManager(f"sqlite:///{os.path.join(self.tmp.name, 'auth_methods.db')}")
        self.db_mgr.init_schema()
        connections._ACCOUNT_CONN_CACHE.clear()
        connections._clear_boto_pool_for_tests()
        self.mgr = connections.ConnectionManager(db=self.db_mgr)

        with self.db_mgr.session_scope() as session:
            session.add(
                OrganizationRecord(
                    id="org-a",
                    slug="org-a",
                    name="Org A",
                    account_type="organization",
                    dek_enc=self.db_mgr.generate_wrapped_dek(),
                    created_by="ops@tesserak.io",
                )
            )
            session.add(
                OrganizationRecord(
                    id="org-b",
                    slug="org-b",
                    name="Org B",
                    account_type="organization",
                    dek_enc=self.db_mgr.generate_wrapped_dek(),
                    created_by="other@tesserak.io",
                )
            )

    async def asyncTearDown(self):
        connections._ACCOUNT_CONN_CACHE.clear()
        connections._clear_boto_pool_for_tests()
        self.db_mgr.engine.dispose()
        self.tmp.cleanup()

    def test_synthetic_keys_and_rejected_session_token_auth_method(self):
        role_ro = "arn:aws:iam::123456789012:role/TesserakReadOnly"
        role_adm = "arn:aws:iam::123456789012:role/TesserakAdmin"

        k_ro = connections.build_synthetic_access_key("iam_role", account_id="123456789012", role_arn=role_ro)
        k_adm = connections.build_synthetic_access_key("iam_role", account_id="123456789012", role_arn=role_adm)
        k_oidc = connections.build_synthetic_access_key("oidc_role", account_id="123456789012", role_arn=role_ro)
        k_host = connections.build_synthetic_access_key("host_role", account_id="123456789012")

        self.assertTrue(k_ro.startswith("role:123456789012:"))
        self.assertEqual(len(k_ro), len("role:123456789012:") + 16)
        self.assertNotEqual(k_ro, k_adm)
        self.assertTrue(k_oidc.startswith("oidc:123456789012:"))
        self.assertNotEqual(k_ro, k_oidc)
        self.assertEqual(k_host, "host:123456789012")

        with self.assertRaises(ValidationError):
            connections.ConnectionBase(
                authMethod="session_token",  # type: ignore[arg-type]
                accessKey="ASIA...",
                secretKey="SEC",
                accountName="Temp",
            )

    async def test_iam_role_sts_resolution_caching_and_300s_auto_refresh(self):
        now_utc = datetime.now(timezone.utc)
        assume_calls = []

        def fake_boto_client(service, **kwargs):
            client = MagicMock()
            if service == "sts" and "aws_access_key_id" not in kwargs:
                def _assume_role(**assume_kwargs):
                    assume_calls.append(assume_kwargs)
                    idx = len(assume_calls)
                    # 1st call returns credentials expiring in 3600s; 2nd returns refreshed credentials
                    exp = now_utc + timedelta(seconds=3600)
                    return {
                        "Credentials": {
                            "AccessKeyId": f"ASIA_TEMP_{idx}",
                            "SecretAccessKey": f"SEC_TEMP_{idx}",
                            "SessionToken": f"TOK_TEMP_{idx}",
                            "Expiration": exp,
                        },
                        "AssumedRoleUser": {
                            "Arn": "arn:aws:sts::123456789012:assumed-role/TesserakRole/tesserak-Prod"
                        },
                    }

                client.assume_role.side_effect = _assume_role
                return client
            client.get_caller_identity.return_value = {"Account": "123456789012"}
            return client

        with patch("boto3.client", side_effect=fake_boto_client):
            created = await self.mgr.create_connection(
                connections.ConnectionBase(
                    authMethod="iam_role",
                    accountName="Prod Role",
                    region="us-west-2",
                    roleArn="arn:aws:iam::123456789012:role/TesserakRole",
                    externalId="ext-secret-999",
                    clusterRoleArn="arn:aws:iam::123456789012:role/EksClusterRole",
                    nodeRoleArn="arn:aws:iam::123456789012:role/EksNodeRole",
                    permissionTier="eks_admin",
                ),
                "ops@tesserak.io",
                org_id="org-a",
            )

            self.assertEqual(created.authMethod, "iam_role")
            self.assertEqual(created.accountId, "123456789012")
            self.assertTrue(created.accessKey.startswith("role:123456789012:"))
            self.assertEqual(created.secretKey, "")
            self.assertEqual(created.externalId, "ext-secret-999")
            self.assertEqual(created.permissionTier, "eks_admin")

            # Verify external_id_enc uses per-org enc:v2: encryption and cannot be decrypted by org-b
            with self.db_mgr.session_scope() as session:
                row = session.get(AwsConnectionRecord, created.id)
                self.assertEqual(row.secret_key_enc, "")
                self.assertTrue(row.external_id_enc.startswith("enc:v2:"))
                self.assertNotIn("ext-secret-999", row.external_id_enc)
                self.assertEqual(self.db_mgr.decrypt_org_str("org-b", row.external_id_enc), "")

            # Verify ConnectionPublic redacts raw secrets
            pub = created.to_public()
            pub_json = json.dumps(pub.model_dump())
            self.assertNotIn("ext-secret-999", pub_json)
            self.assertNotIn("secretKey", pub.model_dump())
            self.assertNotIn("externalId", pub.model_dump())
            self.assertFalse(pub.hasSecretKey)
            self.assertTrue(pub.hasExternalId)
            self.assertEqual(pub.roleArn, "arn:aws:iam::123456789012:role/TesserakRole")

            # create_connection called AssumeRole once during pre-save test and invalidated pre-save cache
            self.assertEqual(len(assume_calls), 1)
            self.assertEqual(assume_calls[0]["DurationSeconds"], 3600)
            self.assertEqual(assume_calls[0]["ExternalId"], "ext-secret-999")

            # First resolve_credentials for persisted connection populates cache; repeat hits cache
            r1 = await self.mgr.resolve_credentials(created)
            self.assertEqual(r1.access_key, "ASIA_TEMP_2")
            self.assertEqual(r1.session_token, "TOK_TEMP_2")
            self.assertEqual(len(assume_calls), 2)

            r1_cached = await self.mgr.resolve_credentials(created)
            self.assertEqual(r1_cached.access_key, "ASIA_TEMP_2")
            self.assertEqual(len(assume_calls), 2)

            # Still > 300s before expiry (e.g. +3290s -> 310s remaining) -> still cached
            t_3290 = now_utc.timestamp() + 3290
            with patch.object(connections.time, "time", return_value=t_3290):
                r2 = await self.mgr.resolve_credentials(created)
                self.assertEqual(r2.access_key, "ASIA_TEMP_2")
                self.assertEqual(len(assume_calls), 2)

            # Within 300s of expiry (e.g. +3301s -> 299s remaining) -> auto-refreshes via STS AssumeRole
            t_3301 = now_utc.timestamp() + 3301
            with patch.object(connections.time, "time", return_value=t_3301):
                r3 = await self.mgr.resolve_credentials(created)
                self.assertEqual(r3.access_key, "ASIA_TEMP_3")
                self.assertEqual(r3.session_token, "TOK_TEMP_3")
                self.assertEqual(len(assume_calls), 3)

            # Explicit invalidate_cache forces refresh on next call
            self.mgr.invalidate_cache(created.accessKey)
            r4 = await self.mgr.resolve_credentials(created)
            self.assertEqual(r4.access_key, "ASIA_TEMP_4")
            self.assertEqual(len(assume_calls), 4)

    async def test_oidc_role_and_host_role_resolution_and_multiple_roles_per_account(self):
        token_file = os.path.join(self.tmp.name, "oidc-jwt")
        with open(token_file, "w", encoding="utf-8") as fh:
            fh.write("eyJhbGciOiJSUzI1NiJ9.oidc.payload\n")

        seen_configs = []
        web_identity_calls = []

        def fake_boto_client(service, **kwargs):
            seen_configs.append((service, kwargs.get("config"), kwargs.get("aws_access_key_id")))
            client = MagicMock()
            unsigned_cfg = getattr(kwargs.get("config"), "signature_version", None) is UNSIGNED
            if service == "sts" and "aws_access_key_id" not in kwargs:
                if not unsigned_cfg:
                    # Host-role STS call: give this connector its own AWS account so it can
                    # coexist with the OIDC connector under one-connector-per-account.
                    client.get_caller_identity.return_value = {"Account": "333344445555"}
                    return client
                def _assume_web_id(**wi_kwargs):
                    web_identity_calls.append(wi_kwargs)
                    return {
                        "Credentials": {
                            "AccessKeyId": "ASIA_OIDC_1",
                            "SecretAccessKey": "SEC_OIDC_1",
                            "SessionToken": "TOK_OIDC_1",
                            "Expiration": datetime.now(timezone.utc) + timedelta(seconds=3600),
                        },
                        "AssumedRoleUser": {
                            "Arn": "arn:aws:sts::222233334444:assumed-role/OidcRole/sess"
                        },
                    }

                client.assume_role_with_web_identity.side_effect = _assume_web_id
                client.get_caller_identity.return_value = {"Account": "222233334444"}
                return client
            client.get_caller_identity.return_value = {"Account": "222233334444"}
            return client

        with patch.dict(
            os.environ,
            {"AWS_WEB_IDENTITY_TOKEN_FILE": token_file, "TESSERAK_ENABLE_HOST_ROLE": "true"},
        ), patch(
            "boto3.client", side_effect=fake_boto_client
        ):
            oidc_conn = await self.mgr.create_connection(
                connections.ConnectionBase(
                    authMethod="oidc_role",
                    accountName="OIDC Prod",
                    region="us-east-1",
                    roleArn="arn:aws:iam::222233334444:role/OidcRole",
                    permissionTier="readonly",
                ),
                "ops@tesserak.io",
                org_id="org-a",
            )
            self.assertTrue(oidc_conn.accessKey.startswith("oidc:222233334444:"))
            self.assertEqual(len(web_identity_calls), 1)
            self.assertEqual(web_identity_calls[0]["WebIdentityToken"], "eyJhbGciOiJSUzI1NiJ9.oidc.payload")
            self.assertEqual(web_identity_calls[0]["DurationSeconds"], 3600)
            # First STS call for assume_role_with_web_identity used UNSIGNED signature
            self.assertIs(seen_configs[0][1].signature_version, UNSIGNED)

            # Host role connector for a second account coexists cleanly via host:<account_id>
            host_conn = await self.mgr.create_connection(
                connections.ConnectionBase(
                    authMethod="host_role",
                    accountName="Host Instance Role",
                    region="us-east-1",
                ),
                "ops@tesserak.io",
                org_id="org-a",
            )
            self.assertEqual(host_conn.accessKey, "host:333344445555")
            self.assertEqual(host_conn.accountId, "333344445555")

        # Host role resolve_credentials reads boto3.Session().get_credentials() with auto-refresh
        fake_frozen = SimpleNamespace(access_key="ASIA_HOST_1", secret_key="SEC_HOST_1", token="TOK_HOST_1")
        fake_raw_creds = MagicMock()
        fake_raw_creds.get_frozen_credentials.return_value = fake_frozen
        fake_raw_creds._expiry_time = datetime.now(timezone.utc) + timedelta(seconds=3600)
        fake_session = MagicMock()
        fake_session.get_credentials.return_value = fake_raw_creds

        with patch.dict(os.environ, {"TESSERAK_ENABLE_HOST_ROLE": "true"}), patch(
            "boto3.Session", return_value=fake_session
        ):
            h_res = await self.mgr.resolve_credentials(host_conn)
            self.assertEqual(h_res.access_key, "ASIA_HOST_1")
            self.assertEqual(h_res.session_token, "TOK_HOST_1")
            self.assertEqual(fake_raw_creds.get_frozen_credentials.call_count, 1)
            # Cached until 300s before expiry
            h_res2 = await self.mgr.resolve_credentials(host_conn)
            self.assertEqual(h_res2.access_key, "ASIA_HOST_1")
            self.assertEqual(fake_raw_creds.get_frozen_credentials.call_count, 1)

        # Missing OIDC token fails cleanly
        with patch.dict(os.environ, {"AWS_WEB_IDENTITY_TOKEN_FILE": "", "TESSERAK_OIDC_TOKEN_FILE": "", "TESSERAK_OIDC_TOKEN": ""}):
            ok, msg, acct = await self.mgr.test_connection(
                connections.ConnectionBase(
                    authMethod="oidc_role",
                    accountName="Missing Token",
                    roleArn="arn:aws:iam::222233334444:role/OidcRole",
                )
            )
            self.assertFalse(ok)
            self.assertIn("OIDC", msg)
            self.assertIsNone(acct)

    async def test_boto_client_pool_keys_by_session_token_and_signed_vs_unsigned(self):
        created = []

        def fake_boto(service, **kwargs):
            c = MagicMock()
            c.service = service
            c.kwargs = kwargs
            created.append(c)
            return c

        with patch("boto3.client", side_effect=fake_boto):
            c_no_tok = connections.get_boto_client("eks", access_key="AKIA1", secret_key="SEC1", region="us-east-1")
            c_tok1 = connections.get_boto_client(
                "eks", access_key="AKIA1", secret_key="SEC1", session_token="tok-1", region="us-east-1"
            )
            c_tok1_again = connections.get_boto_client(
                "eks", access_key="AKIA1", secret_key="SEC1", session_token="tok-1", region="us-east-1"
            )
            c_tok2 = connections.get_boto_client(
                "eks", access_key="AKIA1", secret_key="SEC1", session_token="tok-2", region="us-east-1"
            )

            self.assertIs(c_tok1, c_tok1_again)
            self.assertIsNot(c_no_tok, c_tok1)
            self.assertIsNot(c_tok1, c_tok2)
            self.assertNotIn("aws_session_token", c_no_tok.kwargs)
            self.assertEqual(c_tok1.kwargs["aws_session_token"], "tok-1")
            self.assertEqual(c_tok2.kwargs["aws_session_token"], "tok-2")

            # Signed vs unsigned default-chain STS clients never collide
            sts_signed = connections.get_boto_client("sts", region="us-east-1", config=connections.STS_BOTO_CONFIG)
            sts_unsigned = connections.get_boto_client(
                "sts", region="us-east-1", config=connections.STS_UNSIGNED_BOTO_CONFIG
            )
            self.assertIsNot(sts_signed, sts_unsigned)

        # Partial or empty explicit keys never escalate to host default chain
        with self.assertRaises(ValueError):
            connections.get_boto_client("sts", access_key="", secret_key="")
        with self.assertRaises(ValueError):
            connections.get_boto_client("sts", session_token="tok-only")

    async def test_update_connection_and_backward_compatibility(self):
        def fake_boto(service, **kwargs):
            c = MagicMock()
            if service == "sts" and "aws_access_key_id" not in kwargs:
                c.assume_role.return_value = {
                    "Credentials": {
                        "AccessKeyId": "ASIA_UPD_1",
                        "SecretAccessKey": "SEC_UPD_1",
                        "SessionToken": "TOK_UPD_1",
                        "Expiration": datetime.now(timezone.utc) + timedelta(seconds=3600),
                    },
                    "AssumedRoleUser": {"Arn": "arn:aws:sts::555566667777:assumed-role/NewRole/s"},
                }
                return c
            if kwargs.get("aws_access_key_id") == "AKIABAD":
                c.get_caller_identity.side_effect = RuntimeError("InvalidClientTokenId")
                return c
            if kwargs.get("aws_access_key_id") == "ASIA_UPD_1":
                c.get_caller_identity.return_value = {"Account": "555566667777"}
                return c
            c.get_caller_identity.return_value = {"Account": "111122223333"}
            return c

        with patch("boto3.client", side_effect=fake_boto):
            # Legacy ConnectionBase creation still works identically
            conn = await self.mgr.create_connection(
                connections.ConnectionBase(
                    accessKey="AKIAORIG1",
                    secretKey="SECORIG1",
                    region="us-east-1",
                    accountName="Legacy Key",
                ),
                "ops@tesserak.io",
                org_id="org-a",
            )
            self.assertEqual(conn.authMethod, "access_key")
            self.assertEqual(conn.accountId, "111122223333")

            # Metadata-only update succeeds without STS call & preserves secretKey
            meta_updated = await self.mgr.update_connection(
                conn.id,
                connections.ConnectionUpdate(
                    accountName="Renamed Key",
                    clusterRoleArn="arn:aws:iam::111122223333:role/EksCluster",
                    permissionTier="full_admin",
                ),
                org_id="org-a",
            )
            self.assertEqual(meta_updated.accountName, "Renamed Key")
            self.assertEqual(meta_updated.secretKey, "SECORIG1")
            self.assertEqual(meta_updated.clusterRoleArn, "arn:aws:iam::111122223333:role/EksCluster")
            self.assertEqual(meta_updated.permissionTier, "full_admin")

            # Cross-org update returns None
            self.assertIsNone(
                await self.mgr.update_connection(conn.id, {"accountName": "Hack"}, org_id="org-b")
            )

            # Invalid credential update raises ValueError and does not mutate DB
            with self.assertRaises(ValueError):
                await self.mgr.update_connection(
                    conn.id,
                    connections.ConnectionUpdate(accessKey="AKIABAD"),
                    org_id="org-a",
                )
            still_old = await self.mgr.get_connection(conn.id, org_id="org-a")
            self.assertEqual(still_old.accessKey, "AKIAORIG1")

            # Switch authMethod from access_key -> iam_role validates, clears old secret_key_enc, updates synthetic key
            switched = await self.mgr.update_connection(
                conn.id,
                connections.ConnectionUpdate(
                    authMethod="iam_role",
                    roleArn="arn:aws:iam::555566667777:role/NewRole",
                    externalId="new-ext-id",
                ),
                org_id="org-a",
            )
            self.assertEqual(switched.authMethod, "iam_role")
            self.assertEqual(switched.secretKey, "")
            self.assertEqual(switched.externalId, "new-ext-id")
            self.assertEqual(switched.accountId, "555566667777")
            self.assertTrue(switched.accessKey.startswith("role:555566667777:"))

            # get_valid_connection and get_connection_for_account work cleanly for iam_role
            valid_conn = await self.mgr.get_valid_connection("ops@tesserak.io", org_id="org-a")
            self.assertIsNotNone(valid_conn)
            self.assertEqual(valid_conn.id, switched.id)
            acct_conn = await self.mgr.get_connection_for_account(
                "ops@tesserak.io", "555566667777", org_id="org-a"
            )
            self.assertIsNotNone(acct_conn)
            self.assertEqual(acct_conn.id, switched.id)

            # get_aws_client uses resolved temporary creds with session_token
            eks_client = await self.mgr.get_aws_client(
                "ops@tesserak.io",
                service="eks",
                region="us-west-2",
                account_id="555566667777",
                org_id="org-a",
            )
            self.assertIsNotNone(eks_client)

            # Public list & single lookup redact secretKey and externalId
            pub_list = await self.mgr.list_connections_public("ops@tesserak.io", org_id="org-a")
            self.assertEqual(len(pub_list), 1)
            self.assertTrue(pub_list[0].hasExternalId)
            self.assertFalse(pub_list[0].hasSecretKey)
            pub_one = await self.mgr.get_connection_public(switched.id, org_id="org-a")
            self.assertIsNotNone(pub_one)
            self.assertTrue(pub_one.hasExternalId)

    async def test_update_connection_validation_and_role_arn_and_race_edge_cases(self):
        # Role ARN regex accepts valid paths/partitions and rejects malformed ARNs
        self.assertEqual(
            connections.extract_account_id_from_role_arn(
                "arn:aws-us-gov:iam::123456789012:role/service-role/Tesserak_Role+1"
            ),
            "123456789012",
        )
        for bad_arn in (
            "arn:aws:iam::123456789012:role/",
            "arn:aws:iam::123456789012:role/path//Role",
            "arn:aws:iam::123456789012:role/bad role spaces",
            "arn:aws:iam::123456789012:role/Role/",
        ):
            self.assertIsNone(connections.extract_account_id_from_role_arn(bad_arn))

        def fake_boto(service, **kwargs):
            c = MagicMock()
            if service == "sts" and "aws_access_key_id" not in kwargs:
                def _assume(**assume_kwargs):
                    ext = assume_kwargs.get("ExternalId")
                    if ext == "bad-ext":
                        raise RuntimeError("AccessDenied: invalid external id")
                    return {
                        "Credentials": {
                            "AccessKeyId": f"ASIA_{ext or 'NONE'}",
                            "SecretAccessKey": "SEC_ROLE",
                            "SessionToken": "TOK_ROLE",
                            "Expiration": datetime.now(timezone.utc) + timedelta(seconds=3600),
                        },
                        "AssumedRoleUser": {"Arn": "arn:aws:sts::111122223333:assumed-role/R/s"},
                    }

                c.assume_role.side_effect = _assume
                # Only the host-role probe reads an identity off this no-credential client, so
                # keep it on an account distinct from the access-key connectors below.
                c.get_caller_identity.return_value = {"Account": "555566667777"}
                return c
            if kwargs.get("aws_access_key_id") == "AKIA_HOST_ACCT":
                c.get_caller_identity.return_value = {"Account": "111122223333"}
                return c
            if kwargs.get("aws_access_key_id") == "AKIA_B":
                # Distinct verified account: one connector per AWS account is enforced now,
                # so conn_b must not resolve to conn_a's account.
                c.get_caller_identity.return_value = {"Account": "444455556666"}
                return c
            c.get_caller_identity.return_value = {"Account": "111122223333"}
            return c

        with patch("boto3.client", side_effect=fake_boto):
            # _sts_cache must isolate distinct externalId values even if secretKey is non-empty
            role_ext1 = connections.ConnectionBase(
                authMethod="iam_role",
                accountName="Role Ext 1",
                roleArn="arn:aws:iam::111122223333:role/R",
                externalId="good-ext",
                secretKey="leftover-secret",
            )
            role_ext2 = connections.ConnectionBase(
                authMethod="iam_role",
                accountName="Role Ext 2",
                roleArn="arn:aws:iam::111122223333:role/R",
                externalId="bad-ext",
                secretKey="leftover-secret",
            )
            ok1, _, _ = await self.mgr.test_connection(role_ext1, use_cache=True)
            ok2, _, _ = await self.mgr.test_connection(role_ext2, use_cache=True)
            self.assertTrue(ok1)
            self.assertFalse(ok2)

            # host_role create_connection must not leave host:unknown in _sts_cache
            with patch.dict(os.environ, {"TESSERAK_ENABLE_HOST_ROLE": "true"}):
                await self.mgr.create_connection(
                    connections.ConnectionBase(authMethod="host_role", accountName="Host Clean"),
                    "ops@tesserak.io",
                    org_id="org-a",
                )
            self.assertFalse(any(k[0] == "host:unknown" for k in self.mgr._sts_cache))

            conn_a = await self.mgr.create_connection(
                connections.ConnectionBase(
                    authMethod="access_key",
                    accessKey="AKIA_A",
                    secretKey="SEC_A",
                    accountName="Acct A",
                ),
                "ops@tesserak.io",
                org_id="org-a",
            )
            conn_b = await self.mgr.create_connection(
                connections.ConnectionBase(
                    authMethod="access_key",
                    accessKey="AKIA_B",
                    secretKey="SEC_B",
                    accountName="Acct B",
                ),
                "ops@tesserak.io",
                org_id="org-a",
            )

            # Updating conn_b to collide with conn_a's key raises ValueError cleanly
            with self.assertRaises(ValueError):
                await self.mgr.update_connection(
                    conn_b.id,
                    connections.ConnectionUpdate(accessKey="AKIA_A", secretKey="SEC_A"),
                    org_id="org-a",
                    validate=False,
                )

            # validate=False still enforces structural validation & rejects dict session_token
            with self.assertRaises(ValidationError):
                await self.mgr.update_connection(
                    conn_a.id,
                    {"authMethod": "session_token"},
                    org_id="org-a",
                    validate=False,
                )
            with self.assertRaises(ValueError):
                await self.mgr.update_connection(
                    conn_a.id,
                    connections.ConnectionUpdate(authMethod="iam_role", roleArn="arn:aws:iam::111122223333:role/bad role"),
                    org_id="org-a",
                    validate=False,
                )

            # Switching access_key (111122223333) -> iam_role (999988887777) with validate=False
            # updates accountId and synthetic key rather than retaining stale 111122223333
            role_upd = await self.mgr.update_connection(
                conn_a.id,
                connections.ConnectionUpdate(
                    authMethod="iam_role",
                    roleArn="arn:aws:iam::999988887777:role/SwitchedRole",
                ),
                org_id="org-a",
                validate=False,
            )
            self.assertEqual(role_upd.accountId, "999988887777")
            self.assertTrue(role_upd.accessKey.startswith("role:999988887777:"))

            # Switching iam_role -> access_key without supplying accessKey must fail (not inherit role:... key)
            with self.assertRaises(ValueError):
                await self.mgr.update_connection(
                    role_upd.id,
                    connections.ConnectionUpdate(authMethod="access_key", secretKey="NEW_SEC"),
                    org_id="org-a",
                    validate=False,
                )

    def test_resolve_credentials_sync_does_not_resurrect_stale_creds_after_invalidate_cache(self):
        in_flight = threading.Event()
        allow_return = threading.Event()
        call_count = 0

        def fake_boto(service, **kwargs):
            c = MagicMock()

            def _assume(**assume_kwargs):
                nonlocal call_count
                call_count += 1
                idx = call_count
                if idx == 1:
                    in_flight.set()
                    allow_return.wait(timeout=5.0)
                return {
                    "Credentials": {
                        "AccessKeyId": f"ASIA_RACE_{idx}",
                        "SecretAccessKey": f"SEC_RACE_{idx}",
                        "SessionToken": f"TOK_RACE_{idx}",
                        "Expiration": datetime.now(timezone.utc) + timedelta(seconds=3600),
                    },
                    "AssumedRoleUser": {"Arn": "arn:aws:sts::123456789012:assumed-role/Race/s"},
                }

            c.assume_role.side_effect = _assume
            return c

        conn = connections.Connection(
            id="conn-race-1",
            authMethod="iam_role",
            accessKey="role:123456789012:deadbeef12345678",
            secretKey="",
            region="us-east-1",
            accountName="Race",
            roleArn="arn:aws:iam::123456789012:role/Race",
            accountId="123456789012",
            status="connected",
            createdAt="t",
            createdBy="ops@tesserak.io",
            lastUpdated="t",
        )

        results = []
        with patch("boto3.client", side_effect=fake_boto):
            t = threading.Thread(target=lambda: results.append(self.mgr.resolve_credentials_sync(conn)))
            t.start()
            self.assertTrue(in_flight.wait(timeout=5.0))
            self.mgr.invalidate_cache(conn.accessKey)
            allow_return.set()
            t.join(timeout=5.0)

            self.assertEqual(results[0].access_key, "ASIA_RACE_1")
            # Next call must NOT get ASIA_RACE_1 from cache because invalidate_cache bumped _creds_epoch
            fresh = self.mgr.resolve_credentials_sync(conn)
            self.assertEqual(fresh.access_key, "ASIA_RACE_2")
            self.assertEqual(call_count, 2)


class Phase2SessionTokenPropagationTests(unittest.IsolatedAsyncioTestCase):
    """Phase 2 tests for STS SessionToken & resolve_credentials propagation across backend services."""

    async def asyncSetUp(self):
        self._dev_auth_patch = patch.dict(os.environ, {"TESSERAK_ALLOW_DEV_HEADER_AUTH": "true"})
        self._dev_auth_patch.start()
        self.addCleanup(self._dev_auth_patch.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.db_mgr = DatabaseManager(f"sqlite:///{os.path.join(self.tmp.name, 'phase2.db')}")
        self.db_mgr.init_schema()
        connections._ACCOUNT_CONN_CACHE.clear()
        connections._clear_boto_pool_for_tests()
        self.mgr = connections.ConnectionManager(db=self.db_mgr)
        with self.db_mgr.session_scope() as session:
            session.add(
                OrganizationRecord(
                    id="org-p2",
                    slug="org-p2",
                    name="Org P2",
                    account_type="organization",
                    dek_enc=self.db_mgr.generate_wrapped_dek(),
                    created_by="ops@tesserak.io",
                )
            )

    async def asyncTearDown(self):
        connections._ACCOUNT_CONN_CACHE.clear()
        connections._clear_boto_pool_for_tests()
        self.db_mgr.engine.dispose()
        self.tmp.cleanup()

    @staticmethod
    def _make_ca_b64() -> str:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
        import base64

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "tesserak-phase2-ca")])
        now = datetime.now(timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(1)
            .not_valid_before(now)
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256())
        )
        return base64.b64encode(cert.public_bytes(serialization.Encoding.PEM)).decode("ascii")

    @staticmethod
    def _make_iam_role_conn(
        *,
        conn_id: str = "conn-role-1",
        role_arn: str = "arn:aws:iam::123456789012:role/TesserakRole",
        cluster_role_arn: str | None = None,
        node_role_arn: str | None = None,
    ) -> connections.Connection:
        return connections.Connection(
            id=conn_id,
            authMethod="iam_role",
            accessKey=connections.build_synthetic_access_key(
                "iam_role", account_id="123456789012", role_arn=role_arn
            ),
            secretKey="",
            region="us-west-2",
            accountName="Prod IAM Role",
            roleArn=role_arn,
            accountId="123456789012",
            clusterRoleArn=cluster_role_arn,
            nodeRoleArn=node_role_arn,
            status="connected",
            createdAt="2026-12-06T00:00:00Z",
            createdBy="ops@tesserak.io",
            lastUpdated="2026-12-06T00:00:00Z",
        )

    async def test_main_pooled_boto_client_and_cluster_nodegroup_role_defaults(self):
        import main as backend_main

        backend_main._EKS_META_CACHE.clear()
        backend_main._CLUSTER_LIST_CACHE.clear()

        created_clients = []
        sts_counter = 0

        def fake_boto(service, **kwargs):
            nonlocal sts_counter
            c = MagicMock()
            c.service = service
            c.kwargs = kwargs
            if service == "sts" and "aws_access_key_id" not in kwargs:
                def _assume(**_kw):
                    nonlocal sts_counter
                    sts_counter += 1
                    return {
                        "Credentials": {
                            "AccessKeyId": f"ASIA_MAIN_{sts_counter}",
                            "SecretAccessKey": f"SEC_MAIN_{sts_counter}",
                            "SessionToken": f"TOK_MAIN_{sts_counter}",
                            "Expiration": datetime.now(timezone.utc) + timedelta(seconds=3600),
                        },
                        "AssumedRoleUser": {"Arn": "arn:aws:sts::123456789012:assumed-role/TesserakRole/s"},
                    }
                c.assume_role.side_effect = _assume
                return c
            if service == "sts":
                c.get_caller_identity.return_value = {"Account": "123456789012"}
            created_clients.append((service, kwargs))
            return c

        conn = self._make_iam_role_conn(
            cluster_role_arn="arn:aws:iam::123456789012:role/ConnClusterRole",
            node_role_arn="arn:aws:iam::123456789012:role/ConnNodeRole",
        )

        with patch.object(backend_main, "connection_manager", self.mgr), patch("boto3.client", side_effect=fake_boto):
            eks_1 = backend_main._pooled_boto_client("eks", conn, region="us-west-2")
            self.assertEqual(created_clients[-1][0], "eks")
            self.assertEqual(created_clients[-1][1]["aws_access_key_id"], "ASIA_MAIN_1")
            self.assertEqual(created_clients[-1][1]["aws_secret_access_key"], "SEC_MAIN_1")
            self.assertEqual(created_clients[-1][1]["aws_session_token"], "TOK_MAIN_1")

            # Rotating credentials via invalidate_cache must yield a fresh pooled client with new token
            self.mgr.invalidate_cache(conn.accessKey)
            eks_2 = backend_main._pooled_boto_client("eks", conn, region="us-west-2")
            self.assertIsNot(eks_1, eks_2)
            self.assertEqual(created_clients[-1][1]["aws_session_token"], "TOK_MAIN_2")

            # SimpleNamespace fallback remains compatible, while explicit empty authMethod='access_key' fails closed
            sn_ok = SimpleNamespace(accessKey="AKIA_SN", secretKey="SEC_SN", region="us-east-1")
            backend_main._pooled_boto_client("ec2", sn_ok)
            self.assertEqual(created_clients[-1][1]["aws_access_key_id"], "AKIA_SN")
            self.assertNotIn("aws_session_token", created_clients[-1][1])

            sn_default = SimpleNamespace(accessKey=None, secretKey=None, region="us-east-1")
            backend_main._pooled_boto_client("ec2", sn_default)
            self.assertNotIn("aws_access_key_id", created_clients[-1][1])

            with self.assertRaises(ValueError):
                backend_main._pooled_boto_client(
                    "ec2",
                    SimpleNamespace(authMethod="access_key", accessKey="", secretKey=""),
                )

            # _create_eks_cluster_sync defaults to conn.clusterRoleArn when cluster.roleArn omitted
            fake_eks = MagicMock()
            fake_eks.create_cluster.return_value = {
                "cluster": {"status": "CREATING", "version": "1.33", "endpoint": None}
            }
            fake_sts = MagicMock()
            fake_sts.get_caller_identity.return_value = {"Account": "123456789012"}
            fake_iam = MagicMock()
            fake_ec2 = MagicMock()
            fake_sm = MagicMock()
            fake_sd = MagicMock()
            fake_sd.create_initial_state.return_value = {"name": "demo", "region": "us-west-2", "history": []}
            fake_sd.record_state_change.return_value = {"name": "demo", "status": "CREATING", "history": []}

            cluster_req = backend_main.ClusterRequest(
                name="demo",
                region="us-west-2",
                accountId="123456789012",
                publicSubnets=["subnet-a", "subnet-b"],
                environment=backend_main.EnvironmentConfigModel(type="dev", kubernetesVersion="1.33"),
            )
            svc_map = {"sts": fake_sts, "eks": fake_eks, "ec2": fake_ec2, "iam": fake_iam}
            with patch.object(backend_main, "_pooled_boto_client", side_effect=lambda svc, c, **kw: svc_map[svc]), \
                 patch.object(backend_main, "state_manager", fake_sm), \
                 patch.object(backend_main, "state_data", fake_sd):
                backend_main._create_eks_cluster_sync(conn, cluster_req, "ops@tesserak.io", org_id="org-p2")
                self.assertEqual(
                    fake_eks.create_cluster.call_args.kwargs["roleArn"],
                    "arn:aws:iam::123456789012:role/ConnClusterRole",
                )
                # Explicit request roleArn overrides conn.clusterRoleArn
                cluster_req_override = cluster_req.model_copy(
                    update={"roleArn": "arn:aws:iam::123456789012:role/ExplicitClusterRole"}
                )
                backend_main._create_eks_cluster_sync(conn, cluster_req_override, "ops@tesserak.io", org_id="org-p2")
                self.assertEqual(
                    fake_eks.create_cluster.call_args.kwargs["roleArn"],
                    "arn:aws:iam::123456789012:role/ExplicitClusterRole",
                )

                # _create_nodegroup_sync defaults to conn.nodeRoleArn when req.nodeRoleArn omitted
                fake_eks.describe_cluster.return_value = {
                    "cluster": {"resourcesVpcConfig": {"subnetIds": ["subnet-a", "subnet-b"]}}
                }
                ng_req = backend_main.NodeGroupCreateRequest(nodegroupName="ng-1")
                backend_main._create_nodegroup_sync(conn, "demo", ng_req, "ops@tesserak.io", org_id="org-p2")
                self.assertEqual(
                    fake_eks.create_nodegroup.call_args.kwargs["nodeRole"],
                    "arn:aws:iam::123456789012:role/ConnNodeRole",
                )
                ng_req_override = backend_main.NodeGroupCreateRequest(
                    nodegroupName="ng-2",
                    nodeRoleArn="arn:aws:iam::123456789012:role/ExplicitNodeRole",
                )
                backend_main._create_nodegroup_sync(conn, "demo", ng_req_override, "ops@tesserak.io", org_id="org-p2")
                self.assertEqual(
                    fake_eks.create_nodegroup.call_args.kwargs["nodeRole"],
                    "arn:aws:iam::123456789012:role/ExplicitNodeRole",
                )

            # Distinct role-based connections without org_id do not collide on _get_cluster_endpoint_info
            conn_other = self._make_iam_role_conn(
                conn_id="conn-role-2",
                role_arn="arn:aws:iam::123456789012:role/OtherRole",
            )
            eks_r1 = MagicMock()
            eks_r1.describe_cluster.return_value = {
                "cluster": {"endpoint": "https://role1.eks.local", "certificateAuthority": {"data": "Q0Ex"}, "status": "ACTIVE"}
            }
            eks_r2 = MagicMock()
            eks_r2.describe_cluster.return_value = {
                "cluster": {"endpoint": "https://role2.eks.local", "certificateAuthority": {"data": "Q0Ey"}, "status": "ACTIVE"}
            }
            with patch.object(
                backend_main,
                "_pooled_boto_client",
                side_effect=lambda svc, c, **kw: eks_r1 if c.id == "conn-role-1" else eks_r2,
            ):
                ep1 = backend_main._get_cluster_endpoint_info(conn, "us-west-2", "shared")
                ep2 = backend_main._get_cluster_endpoint_info(conn_other, "us-west-2", "shared")
                self.assertEqual(ep1["endpoint"], "https://role1.eks.local")
                self.assertEqual(ep2["endpoint"], "https://role2.eks.local")

                # Distinct connectors within the SAME org_id also must not collide
                ep1_org = backend_main._get_cluster_endpoint_info(conn, "us-west-2", "shared", org_id="org-p2")
                ep2_org = backend_main._get_cluster_endpoint_info(conn_other, "us-west-2", "shared", org_id="org-p2")
                self.assertEqual(ep1_org["endpoint"], "https://role1.eks.local")
                self.assertEqual(ep2_org["endpoint"], "https://role2.eks.local")

    async def test_cluster_access_presigned_url_includes_security_token_and_stable_cache_key(self):
        import base64
        from urllib.parse import parse_qs, urlsplit
        import cluster_access as ca

        ca._DESCRIBE_CACHE.clear()
        ca._FLEET_CACHE.clear()
        ca._CONNECTOR_MANAGER.invalidate_cache()
        ca_b64 = self._make_ca_b64()

        role_conn = self._make_iam_role_conn(
            conn_id="ca-role-1",
            role_arn="arn:aws:iam::123456789012:role/EksViewer",
        )
        oidc_conn = connections.Connection(
            id="ca-oidc-1",
            authMethod="oidc_role",
            accessKey=connections.build_synthetic_access_key(
                "oidc_role", account_id="123456789012", role_arn="arn:aws:iam::123456789012:role/OidcViewer"
            ),
            secretKey="",
            region="us-west-2",
            accountName="OIDC Viewer",
            roleArn="arn:aws:iam::123456789012:role/OidcViewer",
            accountId="123456789012",
            status="connected",
            createdAt="t",
            createdBy="ops@tesserak.io",
            lastUpdated="t",
        )
        host_conn = connections.Connection(
            id="ca-host-1",
            authMethod="host_role",
            accessKey="host:123456789012",
            secretKey="",
            region="us-west-2",
            accountName="Host Viewer",
            accountId="123456789012",
            status="connected",
            createdAt="t",
            createdBy="ops@tesserak.io",
            lastUpdated="t",
        )
        key_conn = connections.Connection(
            id="ca-key-1",
            authMethod="access_key",
            accessKey="AKIAKEYVIEWER1",
            secretKey="SECKEYVIEWER1",
            region="us-west-2",
            accountName="Static Key",
            accountId="123456789012",
            status="connected",
            createdAt="t",
            createdBy="ops@tesserak.io",
            lastUpdated="t",
        )

        eks_calls = []

        def fake_boto(service, **kwargs):
            c = MagicMock()
            if service == "sts" and "aws_access_key_id" not in kwargs:
                c.assume_role.return_value = {
                    "Credentials": {
                        "AccessKeyId": "ASIA_ROLE_CA",
                        "SecretAccessKey": "SEC_ROLE_CA",
                        "SessionToken": "TOK_ROLE_CA",
                        "Expiration": datetime.now(timezone.utc) + timedelta(seconds=3600),
                    },
                    "AssumedRoleUser": {"Arn": "arn:aws:sts::123456789012:assumed-role/EksViewer/s"},
                }
                c.assume_role_with_web_identity.return_value = {
                    "Credentials": {
                        "AccessKeyId": "ASIA_OIDC_CA",
                        "SecretAccessKey": "SEC_OIDC_CA",
                        "SessionToken": "TOK_OIDC_CA",
                        "Expiration": datetime.now(timezone.utc) + timedelta(seconds=3600),
                    },
                    "AssumedRoleUser": {"Arn": "arn:aws:sts::123456789012:assumed-role/OidcViewer/s"},
                }
                return c
            if service == "eks":
                eks_calls.append(kwargs)
                c.list_clusters.return_value = {"clusters": ["demo-eks"]}
                c.describe_cluster.return_value = {
                    "cluster": {
                        "name": "demo-eks",
                        "status": "ACTIVE",
                        "version": "1.33",
                        "endpoint": "https://demo.gr1.us-west-2.eks.amazonaws.com",
                        "certificateAuthority": {"data": ca_b64},
                    }
                }
                return c
            return c

        fake_frozen = SimpleNamespace(access_key="ASIA_HOST_CA", secret_key="SEC_HOST_CA", token="TOK_HOST_CA")
        fake_raw = MagicMock()
        fake_raw.get_frozen_credentials.return_value = fake_frozen
        fake_raw._expiry_time = datetime.now(timezone.utc) + timedelta(seconds=3600)
        fake_session = MagicMock()
        fake_session.get_credentials.return_value = fake_raw

        def _decode_eks_token_query(token: str) -> dict[str, list[str]]:
            self.assertTrue(token.startswith("k8s-aws-v1."))
            encoded = token[len("k8s-aws-v1.") :]
            padded = encoded + ("=" * ((4 - len(encoded) % 4) % 4))
            presigned_url = base64.urlsafe_b64decode(padded.encode("ascii")).decode("ascii")
            return parse_qs(urlsplit(presigned_url).query)

        with patch.dict(
            os.environ,
            {"TESSERAK_OIDC_TOKEN": "oidc.jwt.token", "TESSERAK_ENABLE_HOST_ROLE": "true"},
        ), \
             patch("boto3.client", side_effect=fake_boto), \
             patch("boto3.Session", return_value=fake_session):
            for conn_obj, exp_ak, exp_tok in (
                (role_conn, "ASIA_ROLE_CA", "TOK_ROLE_CA"),
                (oidc_conn, "ASIA_OIDC_CA", "TOK_OIDC_CA"),
                (host_conn, "ASIA_HOST_CA", "TOK_HOST_CA"),
                (key_conn, "AKIAKEYVIEWER1", None),
            ):
                ctx = ca._build_connector_connection(
                    conn_obj, "us-west-2", "demo-eks", "https://demo.gr1.us-west-2.eks.amazonaws.com", ca_b64
                )
                qs = _decode_eks_token_query(ctx.token)
                self.assertTrue(qs["X-Amz-Credential"][0].startswith(f"{exp_ak}/"))
                if exp_tok is None:
                    self.assertNotIn("X-Amz-Security-Token", qs)
                else:
                    self.assertEqual(qs.get("X-Amz-Security-Token"), [exp_tok])

            # _describe_eks_cluster_cached isolates distinct connectors even if accessKey is empty
            sn_role_1 = SimpleNamespace(
                id="id-1", authMethod="iam_role", roleArn="arn:aws:iam::123456789012:role/R1", accessKey="", region="us-west-2"
            )
            sn_role_2 = SimpleNamespace(
                id="id-2", authMethod="iam_role", roleArn="arn:aws:iam::123456789012:role/R2", accessKey="", region="us-west-2"
            )
            ca._describe_eks_cluster_cached(sn_role_1, "123456789012", "us-west-2", "demo-eks")
            ca._describe_eks_cluster_cached(sn_role_2, "123456789012", "us-west-2", "demo-eks")
            self.assertEqual(len(ca._DESCRIBE_CACHE), 2)
            self.assertEqual(eks_calls[-1]["aws_session_token"], "TOK_ROLE_CA")

            # _list_connector_clusters resolves temporary creds and passes session_token to EKS client
            fake_cm = MagicMock()
            fake_cm.list_connections = MagicMock()

            async def _list_conns(*_a, **_kw):
                return [role_conn]

            async def _test_conn(*_a, **_kw):
                return (True, "ok", "123456789012")

            fake_cm.list_connections.side_effect = _list_conns
            fake_cm.test_connection.side_effect = _test_conn
            fake_cm.resolve_credentials_sync.side_effect = self.mgr.resolve_credentials_sync
            fake_state = MagicMock()
            fake_state.list_user_clusters.return_value = []

            with patch.object(ca, "_CONNECTOR_MANAGER", fake_cm), \
                 patch.object(ca, "_CONNECTOR_STATE", fake_state), \
                 patch.object(ca, "get_db", return_value=self.db_mgr):
                eks_calls.clear()
                clusters = await ca._list_connector_clusters("ops@tesserak.io", refresh=True, org_id="org-p2")
                self.assertEqual(len(clusters), 1)
                self.assertEqual(clusters[0]["name"], "demo-eks")
                self.assertTrue(any(c.get("aws_session_token") == "TOK_ROLE_CA" for c in eks_calls))

    async def test_pipelines_and_resources_propagate_and_rotate_session_tokens(self):
        from pathlib import Path
        import pipelines_service
        import resources_service

        token_idx = 0

        def fake_boto(service, **kwargs):
            nonlocal token_idx
            c = MagicMock()
            if service == "sts" and "aws_access_key_id" not in kwargs:
                def _assume(**_kw):
                    nonlocal token_idx
                    token_idx += 1
                    return {
                        "Credentials": {
                            "AccessKeyId": f"ASIA_PR_{token_idx}",
                            "SecretAccessKey": f"SEC_PR_{token_idx}",
                            "SessionToken": f"TOK_PR_{token_idx}",
                            "Expiration": datetime.now(timezone.utc) + timedelta(seconds=3600),
                        },
                        "AssumedRoleUser": {"Arn": "arn:aws:sts::123456789012:assumed-role/TesserakRole/s"},
                    }
                c.assume_role.side_effect = _assume
                return c
            if service == "eks":
                c.list_clusters.return_value = {"clusters": ["eks-prod"]}
                c.describe_cluster.return_value = {
                    "cluster": {"endpoint": "https://eks.local", "certificateAuthority": {"data": "Q0E="}}
                }
                c.kwargs = kwargs
                return c
            c.service = service
            c.kwargs = kwargs
            return c

        conn = self._make_iam_role_conn()
        key_conn = connections.Connection(
            id="conn-key-1",
            authMethod="access_key",
            accessKey="AKIA_KEY_ONLY",
            secretKey="SEC_KEY_ONLY",
            region="us-east-1",
            accountName="Static",
            status="connected",
            createdAt="t",
            createdBy="ops@tesserak.io",
            lastUpdated="t",
        )

        boto_calls = []
        session_calls = []

        def tracking_boto(service, **kwargs):
            boto_calls.append((service, kwargs))
            return fake_boto(service, **kwargs)

        def tracking_session(**kwargs):
            session_calls.append(kwargs)
            return MagicMock()

        with patch("boto3.client", side_effect=tracking_boto), patch("boto3.Session", side_effect=tracking_session):
            # 1. pipelines_service.build_eks_cli_env & _write_eks_kubeconfig
            kc_path = Path(self.tmp.name) / "kubeconfig"
            cli_env = pipelines_service.build_eks_cli_env(conn, kc_path, "us-west-2")
            self.assertEqual(cli_env["AWS_ACCESS_KEY_ID"], "ASIA_PR_1")
            self.assertEqual(cli_env["AWS_SECRET_ACCESS_KEY"], "SEC_PR_1")
            self.assertEqual(cli_env["AWS_SESSION_TOKEN"], "TOK_PR_1")

            key_env = pipelines_service.build_eks_cli_env(key_conn, kc_path, "us-east-1")
            self.assertNotIn("AWS_SESSION_TOKEN", key_env)

            kc_env = pipelines_service._write_eks_kubeconfig(conn, "eks-prod", kc_path)
            self.assertEqual(kc_env["AWS_SESSION_TOKEN"], "TOK_PR_1")
            eks_client_call = [kw for svc, kw in boto_calls if svc == "eks"][-1]
            self.assertEqual(eks_client_call["aws_session_token"], "TOK_PR_1")

            # list_deployable_clusters resolves STS creds and passes aws_session_token
            with patch.object(self.mgr, "get_valid_connection", return_value=conn), \
                 patch("subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="")):
                targets = await pipelines_service.list_deployable_clusters("ops@tesserak.io", self.mgr, org_id="org-p2")
                self.assertEqual(targets[0]["id"], "eks:eks-prod")
                self.assertEqual([kw for svc, kw in boto_calls if svc == "eks"][-1]["aws_session_token"], "TOK_PR_2")

            # 2. resources_service._aws_session and _thread_client cache invalidation on STS token refresh
            resources_service._thread_local.clients = {}
            resources_service._aws_session(conn, "us-west-2")
            self.assertEqual(session_calls[-1]["aws_session_token"], "TOK_PR_1")
            resources_service._aws_session(key_conn, "us-east-1")
            self.assertNotIn("aws_session_token", session_calls[-1])

            s3_first = resources_service._thread_client(conn, "s3", "us-west-2")
            s3_cached = resources_service._thread_client(conn, "s3", "us-west-2")
            self.assertIs(s3_first, s3_cached)
            self.assertEqual(s3_first.kwargs["aws_session_token"], "TOK_PR_1")

            # Invalidate STS cache -> new STS token TOK_PR_3 -> _thread_client must NOT return stale client
            self.mgr.invalidate_cache(conn.accessKey)
            s3_refreshed = resources_service._thread_client(conn, "s3", "us-west-2")
            self.assertIsNot(s3_first, s3_refreshed)
            self.assertEqual(s3_refreshed.kwargs["aws_session_token"], "TOK_PR_3")

    async def test_integrations_dynamic_inheritance_router_formatting_and_caller_scope(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import auth
        import cluster_explorer as explorer
        import integrations_service
        import org_context
        import tesserak_router
        from db import IntegrationRecord

        sts_seq = 0

        def fake_boto_client(service, **kwargs):
            nonlocal sts_seq
            c = MagicMock()
            if service == "sts" and "aws_access_key_id" not in kwargs:
                def _assume(**_kw):
                    nonlocal sts_seq
                    sts_seq += 1
                    return {
                        "Credentials": {
                            "AccessKeyId": f"ASIA_INT_{sts_seq}",
                            "SecretAccessKey": f"SEC_INT_{sts_seq}",
                            "SessionToken": f"TOK_INT_{sts_seq}",
                            "Expiration": datetime.now(timezone.utc) + timedelta(seconds=3600),
                        },
                        "AssumedRoleUser": {"Arn": "arn:aws:sts::123456789012:assumed-role/TesserakRole/s"},
                    }
                c.assume_role.side_effect = _assume
                return c
            c.get_caller_identity.return_value = {"Account": "123456789012"}
            return c

        session_kwargs_seen = []

        def fake_session(**kwargs):
            session_kwargs_seen.append(kwargs)
            s = MagicMock()

            def _svc(name):
                m = MagicMock()
                if name == "sts":
                    m.get_caller_identity.return_value = {"Account": "123456789012"}
                elif name == "ecr":
                    m.describe_repositories.return_value = {"repositories": [{"repositoryName": "api-svc"}]}
                elif name == "secretsmanager":
                    m.list_secrets.return_value = {"SecretList": [{"Name": "db-pass"}]}
                return m

            s.client.side_effect = _svc
            return s

        app = FastAPI()
        app.include_router(org_context.router)
        app.include_router(tesserak_router.router)
        client = TestClient(app)

        with patch.object(org_context, "get_db", return_value=self.db_mgr), \
             patch.object(tesserak_router, "get_db", return_value=self.db_mgr), \
             patch.object(tesserak_router, "connection_manager", self.mgr), \
             patch.object(auth, "_require_auth_dependency", None), \
             patch("boto3.client", side_effect=fake_boto_client), \
             patch("integrations_service.boto3.Session", side_effect=fake_session):
            org = client.post("/api/orgs", headers={"X-User-Email": "ops@tesserak.io"}, json={"name": "P2 Org"}).json()
            org_id = org["id"]

            await self.mgr.create_connection(
                connections.ConnectionBase(
                    authMethod="iam_role",
                    accountName="Prod Role",
                    region="us-west-2",
                    roleArn="arn:aws:iam::123456789012:role/TesserakRole",
                ),
                "ops@tesserak.io",
                org_id=org_id,
            )

            # Create aws-ecr inheriting active iam_role connector
            res = client.post(
                "/api/integrations",
                headers={"X-User-Email": "ops@tesserak.io", "X-Org-Id": org_id},
                json={
                    "name": "Prod ECR",
                    "provider": "aws-ecr",
                    "category": "registry",
                    "region": "us-west-2",
                    "useActiveAws": True,
                },
            )
            self.assertEqual(res.status_code, 200, res.text)
            body = res.json()
            self.assertIn("TesserakRole", body["credentialHint"])
            self.assertNotIn("ASIA_INT_", body["credentialHint"])
            self.assertEqual(session_kwargs_seen[-1]["aws_session_token"], "TOK_INT_2")

            # Verify DB secretPayload stores useActiveConnector=True and NO temporary keys
            with self.db_mgr.session_scope() as session:
                rec = session.get(IntegrationRecord, body["id"])
                stored = self.db_mgr.decrypt_org_json(org_id, rec.secret_payload_enc)
                self.assertEqual(stored, {"useActiveConnector": True, "region": "us-west-2"})

            # Testing the existing inherited integration rotates/re-resolves STS dynamically
            self.mgr.invalidate_cache()
            test_res = client.post(
                f"/api/integrations/{body['id']}/test",
                headers={"X-User-Email": "ops@tesserak.io", "X-Org-Id": org_id},
            )
            self.assertEqual(test_res.status_code, 200, test_res.text)
            self.assertEqual(session_kwargs_seen[-1]["aws_session_token"], "TOK_INT_3")

            # Explicit accessKey/secretKey remains backward compatible and stores explicit payload
            explicit_res = client.post(
                "/api/integrations",
                headers={"X-User-Email": "ops@tesserak.io", "X-Org-Id": org_id},
                json={
                    "name": "Explicit Secrets",
                    "provider": "aws-secrets",
                    "category": "secrets",
                    "accessKey": "AKIA_EXPLICIT_1",
                    "secretKey": "SEC_EXPLICIT_1",
                    "region": "us-east-1",
                    "useActiveAws": False,
                },
            )
            self.assertEqual(explicit_res.status_code, 200, explicit_res.text)
            self.assertNotIn("aws_session_token", session_kwargs_seen[-1])
            with self.db_mgr.session_scope() as session:
                rec_exp = session.get(IntegrationRecord, explicit_res.json()["id"])
                stored_exp = self.db_mgr.decrypt_org_json(org_id, rec_exp.secret_payload_enc)
                self.assertEqual(
                    stored_exp,
                    {"accessKey": "AKIA_EXPLICIT_1", "secretKey": "SEC_EXPLICIT_1", "region": "us-east-1"},
                )

            # _load_aws_connectors_as_integrations formats scope & credentialHint cleanly per authMethod
            sample_conns = [
                connections.Connection(
                    id="c-ak", authMethod="access_key", accessKey="AKIA12345678WXYZ", secretKey="SEC",
                    region="us-east-1", accountName="Key", status="connected", createdAt="t", createdBy="u", lastUpdated="t"
                ),
                connections.Connection(
                    id="c-ir", authMethod="iam_role", accessKey="role:123456789012:abcd", secretKey="",
                    region="us-west-2", accountName="Role", roleArn="arn:aws:iam::123456789012:role/Admin",
                    accountId="123456789012", status="connected", createdAt="t", createdBy="u", lastUpdated="t"
                ),
                connections.Connection(
                    id="c-od", authMethod="oidc_role", accessKey="oidc:123456789012:efgh", secretKey="",
                    region="eu-west-1", accountName="OIDC", roleArn="arn:aws:iam::123456789012:role/Oidc",
                    accountId="123456789012", status="connected", createdAt="t", createdBy="u", lastUpdated="t"
                ),
                connections.Connection(
                    id="c-hr", authMethod="host_role", accessKey="host:123456789012", secretKey="",
                    region="us-east-1", accountName="Host", accountId="123456789012",
                    status="connected", createdAt="t", createdBy="u", lastUpdated="t"
                ),
            ]
            with patch.object(self.mgr, "list_connections", return_value=sample_conns):
                formatted = await tesserak_router._load_aws_connectors_as_integrations("ops@tesserak.io", org_id=org_id)
                by_id = {x["id"]: x for x in formatted}
                self.assertEqual(by_id["c-ak"]["credentialHint"], "AKIA••••••••WXYZ")
                self.assertIn("IAM Role AssumeRole", by_id["c-ir"]["scope"])
                self.assertEqual(by_id["c-ir"]["credentialHint"], "arn:aws:iam::123456789012:role/Admin")
                self.assertIn("OIDC Web Identity", by_id["c-od"]["scope"])
                self.assertEqual(by_id["c-od"]["credentialHint"], "arn:aws:iam::123456789012:role/Oidc")
                self.assertIn("Host / Instance Role", by_id["c-hr"]["scope"])
                self.assertEqual(by_id["c-hr"]["credentialHint"], "host:123456789012")

        # cluster_explorer._caller_scope hashes stable connector identity (id/authMethod/roleArn/accessKey)
        acc_r1 = SimpleNamespace(
            subject="sub-1",
            org_id="org-p2",
            connection=SimpleNamespace(id="c1", authMethod="iam_role", roleArn="arn:aws:iam::123456789012:role/R1", accessKey=""),
        )
        acc_r2 = SimpleNamespace(
            subject="sub-1",
            org_id="org-p2",
            connection=SimpleNamespace(id="c2", authMethod="iam_role", roleArn="arn:aws:iam::123456789012:role/R2", accessKey=""),
        )
        acc_none = SimpleNamespace(subject="sub-1", org_id="org-p2", connection=None)
        self.assertNotEqual(explorer._caller_scope(acc_r1), explorer._caller_scope(acc_r2))
        self.assertNotIn(":none", explorer._caller_scope(acc_r1))
        self.assertTrue(explorer._caller_scope(acc_none).endswith(":none"))

    async def test_role_based_cluster_routes_and_oidc_host_edge_cases(self):
        from pathlib import Path
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import auth
        import cluster_access as ca
        import integrations_service
        import main as backend_main
        import org_context
        import pipelines_service
        import resources_service
        from state_manager import StateManager

        backend_main._EKS_META_CACHE.clear()
        backend_main._CLUSTER_LIST_CACHE.clear()
        sm = StateManager(db=self.db_mgr)

        oidc_conn = connections.Connection(
            id="edge-oidc-1",
            authMethod="oidc_role",
            accessKey=connections.build_synthetic_access_key(
                "oidc_role", account_id="123456789012", role_arn="arn:aws:iam::123456789012:role/OidcRole"
            ),
            secretKey="",
            region="us-east-1",
            accountName="OIDC Edge",
            roleArn="arn:aws:iam::123456789012:role/OidcRole",
            accountId="123456789012",
            status="connected",
            createdAt="t",
            createdBy="ops@tesserak.io",
            lastUpdated="t",
        )
        host_conn = connections.Connection(
            id="edge-host-1",
            authMethod="host_role",
            accessKey="host:123456789012",
            secretKey="",
            region="us-east-1",
            accountName="Host Edge",
            accountId="123456789012",
            status="connected",
            createdAt="t",
            createdBy="ops@tesserak.io",
            lastUpdated="t",
        )

        eks_token_calls = []

        def fake_boto(service, **kwargs):
            c = MagicMock()
            if service == "sts" and "aws_access_key_id" not in kwargs:
                c.assume_role_with_web_identity.return_value = {
                    "Credentials": {
                        "AccessKeyId": "ASIA_OIDC_EDGE",
                        "SecretAccessKey": "SEC_OIDC_EDGE",
                        "SessionToken": "TOK_OIDC_EDGE",
                        "Expiration": datetime.now(timezone.utc) + timedelta(seconds=3600),
                    },
                    "AssumedRoleUser": {"Arn": "arn:aws:sts::123456789012:assumed-role/OidcRole/s"},
                }
                c.get_caller_identity.return_value = {"Account": "123456789012"}
                return c
            if service == "sts":
                c.get_caller_identity.return_value = {"Account": "123456789012"}
                return c
            if service == "eks":
                eks_token_calls.append(kwargs.get("aws_session_token"))

                class _NotFound(Exception):
                    pass

                c.exceptions = SimpleNamespace(ResourceNotFoundException=_NotFound)
                c.list_clusters.return_value = {"clusters": ["role-cluster"]}
                c.describe_cluster.return_value = {
                    "cluster": {
                        "name": "role-cluster",
                        "arn": "arn:aws:eks:us-east-1:123456789012:cluster/role-cluster",
                        "status": "ACTIVE",
                        "version": "1.33",
                        "endpoint": "https://role-cluster.gr1.us-east-1.eks.amazonaws.com",
                        "certificateAuthority": {"data": self._make_ca_b64()},
                    }
                }
                c.list_nodegroups.return_value = {"nodegroups": []}
                return c
            return c

        fake_frozen = SimpleNamespace(access_key="ASIA_HOST_EDGE", secret_key="SEC_HOST_EDGE", token="TOK_HOST_EDGE")
        fake_raw = MagicMock()
        fake_raw.get_frozen_credentials.return_value = fake_frozen
        fake_raw._expiry_time = datetime.now(timezone.utc) + timedelta(seconds=3600)
        fake_session = MagicMock()
        fake_session.get_credentials.return_value = fake_raw
        fake_session.client.return_value.get_caller_identity.return_value = {"Account": "123456789012"}
        fake_session.client.return_value.list_secrets.return_value = {"SecretList": []}

        app = FastAPI()
        app.include_router(org_context.router)
        app.include_router(backend_main.app.router)
        client = TestClient(app)

        with patch.dict(
            os.environ,
            {"TESSERAK_OIDC_TOKEN": "oidc.edge.jwt", "TESSERAK_ENABLE_HOST_ROLE": "true"},
        ), \
             patch.object(org_context, "get_db", return_value=self.db_mgr), \
             patch.object(backend_main, "get_db", return_value=self.db_mgr), \
             patch.object(backend_main, "connection_manager", self.mgr), \
             patch.object(backend_main, "state_manager", sm), \
             patch.object(auth, "_require_auth_dependency", None), \
             patch("boto3.client", side_effect=fake_boto), \
             patch("boto3.Session", return_value=fake_session):
            org = client.post("/api/orgs", headers={"X-User-Email": "ops@tesserak.io"}, json={"name": "Edge Org"}).json()
            org_id = org["id"]
            await self.mgr.create_connection(
                connections.ConnectionBase(
                    authMethod="oidc_role",
                    accountName="OIDC Edge",
                    region="us-east-1",
                    roleArn="arn:aws:iam::123456789012:role/OidcRole",
                ),
                "ops@tesserak.io",
                org_id=org_id,
            )

            # GET /clusters works end-to-end for oidc_role (synthetic accessKey) and populates _CLUSTER_LIST_CACHE
            res = client.get(
                "/clusters?account_id=123456789012",
                headers={"X-User-Email": "ops@tesserak.io", "X-Org-Id": org_id},
            )
            self.assertEqual(res.status_code, 200, res.text)
            self.assertEqual(res.json()[0]["name"], "role-cluster")
            self.assertIn("TOK_OIDC_EDGE", eks_token_calls)
            self.assertIn(f"{org_id}::123456789012", backend_main._CLUSTER_LIST_CACHE)

            # Second GET hits cache without error
            res_cached = client.get(
                "/clusters?account_id=123456789012",
                headers={"X-User-Email": "ops@tesserak.io", "X-Org-Id": org_id},
            )
            self.assertEqual(res_cached.status_code, 200)

            # oidc_role and host_role propagate AWS_SESSION_TOKEN in pipelines_service.build_eks_cli_env
            kc_path = Path(self.tmp.name) / "kc"
            self.assertEqual(pipelines_service.build_eks_cli_env(oidc_conn, kc_path)["AWS_SESSION_TOKEN"], "TOK_OIDC_EDGE")
            self.assertEqual(pipelines_service.build_eks_cli_env(host_conn, kc_path)["AWS_SESSION_TOKEN"], "TOK_HOST_EDGE")

            # resources_service._thread_client passes session token for oidc_role and host_role
            resources_service._thread_local.clients = {}
            c_oidc = resources_service._thread_client(oidc_conn, "eks", "us-east-1")
            c_host = resources_service._thread_client(host_conn, "eks", "us-east-1")
            self.assertIsNot(c_oidc, c_host)
            self.assertIn("TOK_OIDC_EDGE", eks_token_calls)
            self.assertIn("TOK_HOST_EDGE", eks_token_calls)

            # _build_connector_connection caps token expiry to short STS credential expiration
            soon_exp = time.time() + 15
            ca_b64 = self._make_ca_b64()
            with patch.object(
                ca,
                "_resolve_connector_credentials",
                return_value=connections.ResolvedAwsCredentials(
                    access_key="ASIA_SHORT",
                    secret_key="SEC_SHORT",
                    session_token="TOK_SHORT",
                    region="us-east-1",
                    auth_method="iam_role",
                    expires_at=soon_exp,
                ),
            ):
                ctx = ca._build_connector_connection(
                    oidc_conn, "us-east-1", "role-cluster", "https://role-cluster.gr1.us-east-1.eks.amazonaws.com", ca_b64
                )
                self.assertLessEqual(ctx.expires_at, soon_exp)

        # integrations_service.verify_integration_credentials fails cleanly when host_role has no runtime creds
        empty_session = MagicMock()
        empty_session.get_credentials.return_value = None
        with patch.dict(os.environ, {"TESSERAK_ENABLE_HOST_ROLE": "true"}), \
             patch.object(self.mgr, "get_active_connection", return_value=host_conn), \
             patch("boto3.Session", return_value=empty_session):
            with self.assertRaises(ValueError) as ctx_err:
                await integrations_service.verify_integration_credentials(
                    provider="aws-secrets",
                    category="secrets",
                    scope="",
                    secret="",
                    connection_manager=self.mgr,
                    user_email="ops@tesserak.io",
                    org_id="org-p2",
                    use_active_connector=True,
                )
            self.assertIn("AWS SDK verification failed", str(ctx_err.exception))

    async def test_cli_env_token_isolation_pipeline_cleanup_resource_scan_and_integrations_edge_cases(self):
        from pathlib import Path
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import auth
        import integrations_service
        import org_context
        import pipelines_service
        import resources_service
        import tesserak_router

        role_conn = self._make_iam_role_conn()
        key_conn = connections.Connection(
            id="conn-key-iso",
            authMethod="access_key",
            accessKey="AKIA_ISO_1",
            secretKey="SEC_ISO_1",
            region="us-east-1",
            accountName="Static Iso",
            status="connected",
            createdAt="2026-12-06T00:00:00Z",
            createdBy="ops@tesserak.io",
            lastUpdated="2026-12-06T00:00:00Z",
        )

        sts_counter = 0

        def fake_boto(service, **kwargs):
            nonlocal sts_counter
            c = MagicMock()
            if service == "sts" and "aws_access_key_id" not in kwargs:
                def _assume(**_kw):
                    nonlocal sts_counter
                    sts_counter += 1
                    return {
                        "Credentials": {
                            "AccessKeyId": f"ASIA_EX_{sts_counter}",
                            "SecretAccessKey": f"SEC_EX_{sts_counter}",
                            "SessionToken": f"TOK_EX_{sts_counter}",
                            "Expiration": datetime.now(timezone.utc) + timedelta(seconds=3600),
                        },
                        "AssumedRoleUser": {"Arn": "arn:aws:sts::123456789012:assumed-role/TesserakRole/s"},
                    }
                c.assume_role.side_effect = _assume
                c.assume_role_with_web_identity.side_effect = _assume
                return c
            if service == "sts":
                c.get_caller_identity.return_value = {"Account": "123456789012"}
            elif service == "eks":
                c.list_clusters.return_value = {"clusters": ["eks-pipe"]}
                c.describe_cluster.return_value = {
                    "cluster": {"endpoint": "https://eks-pipe.local", "certificateAuthority": {"data": "Q0E="}}
                }
            elif service == "rds":
                c.describe_db_instances.return_value = {"DBInstances": []}
            elif service == "elasticache":
                c.describe_cache_clusters.return_value = {"CacheClusters": []}
            elif service == "s3":
                c.list_buckets.return_value = {"Buckets": []}
            elif service == "sqs":
                c.list_queues.return_value = {"QueueUrls": []}
            c.kwargs = kwargs
            return c

        # 1. _cli_env strips ambient host AWS_SESSION_TOKEN for access_key, preserves it for iam_role
        kc_path = Path(self.tmp.name) / "kubeconfig"
        with patch.dict(os.environ, {"AWS_SESSION_TOKEN": "AMBIENT_HOST_TOK", "AWS_SECURITY_TOKEN": "AMBIENT_SEC_TOK"}), \
             patch("boto3.client", side_effect=fake_boto):
            key_cli = pipelines_service._cli_env(pipelines_service.build_eks_cli_env(key_conn, kc_path, "us-east-1"))
            self.assertEqual(key_cli["AWS_ACCESS_KEY_ID"], "AKIA_ISO_1")
            self.assertNotIn("AWS_SESSION_TOKEN", key_cli)
            self.assertNotIn("AWS_SECURITY_TOKEN", key_cli)

            role_cli = pipelines_service._cli_env(pipelines_service.build_eks_cli_env(role_conn, kc_path, "us-west-2"))
            self.assertEqual(role_cli["AWS_ACCESS_KEY_ID"], "ASIA_EX_1")
            self.assertEqual(role_cli["AWS_SESSION_TOKEN"], "TOK_EX_1")

            # cleanup_pipeline_deployments_sync with eks:<cluster> target passes AWS_SESSION_TOKEN to kubectl
            captured_envs = []

            def fake_subproc(cmd, **kwargs):
                captured_envs.append((cmd, kwargs.get("env") or {}))
                return SimpleNamespace(returncode=0, stdout="deployment.apps/web deleted", stderr="")

            with patch("subprocess.run", side_effect=fake_subproc):
                cleanup_res = pipelines_service.cleanup_pipeline_deployments_sync(
                    {
                        "id": "pip-1",
                        "lastRunNumber": 1,
                        "targetCluster": "eks:eks-pipe",
                        "namespace": "apps",
                        "stages": [
                            {"name": "Deploy to Cluster", "status": "Succeeded", "log": "deployment.apps/web created"}
                        ],
                    },
                    None,
                    role_conn,
                )
                self.assertTrue(cleanup_res["cleaned"])
                self.assertTrue(any(env.get("AWS_SESSION_TOKEN") == "TOK_EX_1" for _cmd, env in captured_envs))

        # 2. list_deployable_clusters & integrations_service handle SimpleNamespace fallback through real ConnectionManager
        sn_default = SimpleNamespace(accessKey=None, secretKey=None, region="us-east-1")
        with patch.object(self.mgr, "get_valid_connection", return_value=sn_default), \
             patch("boto3.client", side_effect=fake_boto), \
             patch("subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="")):
            targets = await pipelines_service.list_deployable_clusters("ops@tesserak.io", self.mgr, org_id="org-p2")
            self.assertEqual(targets[0]["id"], "eks:eks-pipe")

        # 3. resources_service.discover_live_aws_resources & execute_aws_provision propagate STS SessionToken & bound thread pool
        resources_service._DISCOVERY_CACHE.clear()
        resources_service._thread_local.clients = {}
        session_kwargs_seen = []

        def fake_res_session(**kwargs):
            session_kwargs_seen.append(kwargs)
            s = MagicMock()
            s.client.return_value.create_queue.return_value = {"QueueUrl": "https://sqs.us-west-2.amazonaws.com/123/q1"}
            return s

        with patch.object(self.mgr, "get_valid_connection", return_value=role_conn), \
             patch("boto3.client", side_effect=fake_boto), \
             patch("resources_service.boto3.Session", side_effect=fake_res_session):
            disc = await resources_service.discover_live_aws_resources(
                "ops@tesserak.io", self.mgr, [], force_refresh=True, org_id="org-p2"
            )
            self.assertTrue(disc["awsConnected"])
            self.assertEqual(disc["accountId"], "123456789012")

            prov = resources_service.execute_aws_provision(
                role_conn,
                {"serviceType": "SQS Standard Queue", "name": "q1", "region": "us-west-2"},
            )
            self.assertEqual(prov["name"], "q1")
            self.assertTrue(session_kwargs_seen[-1]["aws_session_token"].startswith("TOK_EX_"))

            # _thread_client bounds per-thread client cache size and closes evicted clients
            evicted_clients = []
            for idx in range(resources_service._THREAD_CLIENT_MAX_PER_THREAD + 5):
                sn_tmp = SimpleNamespace(accessKey=f"AKIA_POOL_{idx}", secretKey=f"SEC_POOL_{idx}", region="us-east-1")
                cl = resources_service._thread_client(sn_tmp, "s3", "us-east-1")
                evicted_clients.append(cl)
            self.assertLessEqual(len(resources_service._thread_local.clients), resources_service._THREAD_CLIENT_MAX_PER_THREAD)
            self.assertTrue(any(c.close.called for c in evicted_clients[:5]))

        # 4. tesserak_router: useActiveAws=True with oidc_role, useActiveAws=False fail-closed, legacy test_integration
        fake_frozen = SimpleNamespace(access_key="ASIA_HOST_R", secret_key="SEC_HOST_R", token="TOK_HOST_R")
        fake_raw = MagicMock()
        fake_raw.get_frozen_credentials.return_value = fake_frozen
        fake_raw._expiry_time = datetime.now(timezone.utc) + timedelta(seconds=3600)
        fake_host_sess = MagicMock()
        fake_host_sess.get_credentials.return_value = fake_raw

        integ_sessions = []

        def fake_integ_session(**kwargs):
            integ_sessions.append(kwargs)
            s = MagicMock()
            s.client.return_value.get_caller_identity.return_value = {"Account": "123456789012"}
            s.client.return_value.describe_repositories.return_value = {"repositories": []}
            s.client.return_value.list_secrets.return_value = {"SecretList": []}
            return s

        app = FastAPI()
        app.include_router(org_context.router)
        app.include_router(tesserak_router.router)
        client = TestClient(app)

        with patch.dict(os.environ, {"TESSERAK_OIDC_TOKEN": "oidc.jwt.tok"}), \
             patch.object(org_context, "get_db", return_value=self.db_mgr), \
             patch.object(tesserak_router, "get_db", return_value=self.db_mgr), \
             patch.object(tesserak_router, "connection_manager", self.mgr), \
             patch.object(auth, "_require_auth_dependency", None), \
             patch("boto3.client", side_effect=fake_boto), \
             patch("integrations_service.boto3.Session", side_effect=fake_integ_session):
            org = client.post("/api/orgs", headers={"X-User-Email": "ops@tesserak.io"}, json={"name": "Edge P2"}).json()
            oid = org["id"]
            await self.mgr.create_connection(
                connections.ConnectionBase(
                    authMethod="oidc_role",
                    accountName="OIDC Integ",
                    region="us-east-1",
                    roleArn="arn:aws:iam::123456789012:role/OidcIntegRole",
                ),
                "ops@tesserak.io",
                org_id=oid,
            )
            res_oidc = client.post(
                "/api/integrations",
                headers={"X-User-Email": "ops@tesserak.io", "X-Org-Id": oid},
                json={"name": "OIDC ECR", "provider": "aws-ecr", "category": "registry", "useActiveAws": True},
            )
            self.assertEqual(res_oidc.status_code, 200, res_oidc.text)
            self.assertEqual(res_oidc.json()["credentialHint"], "Inherited (oidc_role: OidcIntegRole)")
            self.assertTrue(integ_sessions[-1].get("aws_session_token", "").startswith("TOK_EX_"))

            # useActiveAws=False with empty keys must fail closed (HTTP 400)
            res_bad = client.post(
                "/api/integrations",
                headers={"X-User-Email": "ops@tesserak.io", "X-Org-Id": oid},
                json={"name": "Bad ECR", "provider": "aws-ecr", "category": "registry", "useActiveAws": False},
            )
            self.assertEqual(res_bad.status_code, 400)

            # Backward-compatible explicit integration still tests with stored keys
            res_exp = client.post(
                "/api/integrations",
                headers={"X-User-Email": "ops@tesserak.io", "X-Org-Id": oid},
                json={
                    "name": "Legacy Secrets",
                    "provider": "aws-secrets",
                    "category": "secrets",
                    "accessKey": "AKIA_LEG",
                    "secretKey": "SEC_LEG",
                    "region": "us-east-1",
                },
            )
            self.assertEqual(res_exp.status_code, 200)
            res_exp_test = client.post(
                f"/api/integrations/{res_exp.json()['id']}/test",
                headers={"X-User-Email": "ops@tesserak.io", "X-Org-Id": oid},
            )
            self.assertEqual(res_exp_test.status_code, 200)
            self.assertEqual(integ_sessions[-1]["aws_access_key_id"], "AKIA_LEG")
            self.assertNotIn("aws_session_token", integ_sessions[-1])

    async def test_integration_caller_chosen_url_is_rejected_before_urlopen(self):
        """A caller-chosen integration URL must be validated before any request is built.

        A gcp serviceAccountJson.token_uri of file://... used to make the backend read
        a local file as its service user and reflect the contents back through the
        ValueError message; a gitlab endpoint of any host used to receive the caller's
        PRIVATE-TOKEN header. Both must now be rejected pre-fetch.
        """
        import urllib.request

        import integrations_service

        real_urlopen = urllib.request.urlopen
        seen = []

        def spy_urlopen(req, *args, **kwargs):
            url = getattr(req, "full_url", req)
            seen.append(url)
            if str(url).startswith("file://"):
                # Local reads need no network, so keep them real: this is what makes a
                # regression surface the leaked file contents rather than a stub.
                return real_urlopen(req, *args, **kwargs)
            raise AssertionError(f"test must not reach the network: {url}")

        with tempfile.TemporaryDirectory() as marker_dir:
            target = Path(marker_dir) / "target.txt"
            marker = "REGRESSION-MARKER-9f3a1c"
            target.write_text(f"{marker}\nsecond line of the target file\n", encoding="utf-8")

            sa = {
                "type": "service_account",
                "project_id": "proj-marker",
                "private_key_id": "kid-marker",
                "private_key": "-----BEGIN PRIVATE KEY-----\nnot-a-real-key\n-----END PRIVATE KEY-----\n",
                "client_email": "svc@proj-marker.iam.gserviceaccount.com",
                "token_uri": f"file://{target}",
            }

            # Signing runs before the fetch, so an unstubbed test would need a real RSA
            # PEM plus /usr/bin/openssl to reach the code under test at all.
            with patch("integrations_service._sign_rs256_with_openssl", return_value=b"sig"), \
                 patch("urllib.request.urlopen", new=spy_urlopen):
                # 1. file:// token_uri is rejected and no file contents leak.
                with self.assertRaises(ValueError) as ctx_file:
                    await integrations_service.verify_integration_credentials(
                        provider="gcp", category="cloud", scope="", secret=json.dumps(sa),
                    )
                self.assertEqual(seen, [], f"file:// token_uri reached urlopen: {seen}")
                self.assertNotIn(marker, str(ctx_file.exception))
                self.assertIn("must use https", str(ctx_file.exception))

                # 2. A non-allowlisted https host is rejected too — this is the SSRF and
                #    PRIVATE-TOKEN-exfiltration half of the same defect.
                with self.assertRaises(ValueError) as ctx_host:
                    await integrations_service.verify_integration_credentials(
                        provider="gitlab", category="scm", scope="",
                        secret="glpat-dummy-token", endpoint="https://gitlab.internal:8080",
                    )
                self.assertEqual(seen, [], f"non-allowlisted gitlab host reached urlopen: {seen}")
                self.assertIn("not an allowed host", str(ctx_host.exception))

                # 3. A base that already carries a scheme is validated as given and never
                #    re-prefixed: prefixing would yield "https://http://gitlab.internal",
                #    which urlparse reads as host "http" and so slips past a scheme check.
                self.assertEqual(
                    integrations_service._normalize_provider_base(
                        "http://gitlab.internal:8080", "https://gitlab.com",
                    ),
                    "http://gitlab.internal:8080",
                )

            # 4. Over-blocking guard — passes before AND after the fix, and is what catches
            #    a validator that rejects everything: the documented default is still fetched
            #    exactly once, at the provider's own host.
            seen.clear()
            default_sa = {k: v for k, v in sa.items() if k != "token_uri"}
            with patch("integrations_service._sign_rs256_with_openssl", return_value=b"sig"), \
                 patch("urllib.request.urlopen", new=spy_urlopen):
                try:
                    await integrations_service.verify_integration_credentials(
                        provider="gcp", category="cloud", scope="", secret=json.dumps(default_sa),
                    )
                except ValueError:
                    pass  # the stubbed fetch fails the exchange; only the URL matters here
            self.assertEqual(seen, ["https://oauth2.googleapis.com/token"])

            # 5. Same guard for gitlab with no endpoint configured.
            seen.clear()
            with patch("urllib.request.urlopen", new=spy_urlopen):
                try:
                    await integrations_service.verify_integration_credentials(
                        provider="gitlab", category="scm", scope="", secret="glpat-dummy-token",
                    )
                except ValueError:
                    pass
            self.assertEqual(seen, ["https://gitlab.com/api/v4/user"])

    async def test_integration_file_url_reflection_is_blocked_end_to_end(self):
        """The user-visible harm: POST /api/integrations must not reflect file contents in the 400 detail."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import urllib.request

        import auth
        import org_context
        import tesserak_router

        real_urlopen = urllib.request.urlopen

        with tempfile.TemporaryDirectory() as marker_dir:
            target = Path(marker_dir) / "target.txt"
            marker = "ROUTEMARKER-4b72de"
            target.write_text(f"{marker}\nsecond line\n", encoding="utf-8")

            sa = {
                "type": "service_account",
                "project_id": "proj-route",
                "private_key_id": "kid-route",
                "private_key": "-----BEGIN PRIVATE KEY-----\nnot-a-real-key\n-----END PRIVATE KEY-----\n",
                "client_email": "svc@proj-route.iam.gserviceaccount.com",
                "token_uri": f"file://{target}",
            }

            app = FastAPI()
            app.include_router(org_context.router)
            app.include_router(tesserak_router.router)
            client = TestClient(app)

            fetched = []

            def _spy(req, *args, **kwargs):
                fetched.append(getattr(req, "full_url", req))
                # Delegate for file:// so a regression reproduces the real leak — the
                # marker lands in the 400 detail — instead of a stub that would hide it.
                return real_urlopen(req, *args, **kwargs)

            with patch.object(org_context, "get_db", return_value=self.db_mgr), \
                 patch.object(tesserak_router, "get_db", return_value=self.db_mgr), \
                 patch.object(tesserak_router, "connection_manager", self.mgr), \
                 patch.object(auth, "_require_auth_dependency", None), \
                 patch("integrations_service._sign_rs256_with_openssl", return_value=b"sig"), \
                 patch("urllib.request.urlopen", new=_spy):
                org = client.post(
                    "/api/orgs", headers={"X-User-Email": "ops@tesserak.io"}, json={"name": "Marker Org"}
                ).json()

                res = client.post(
                    "/api/integrations",
                    headers={"X-User-Email": "ops@tesserak.io", "X-Org-Id": org["id"]},
                    json={
                        "name": "gcp-marker",
                        "provider": "gcp",
                        "category": "cloud",
                        "scope": "",
                        "secret": json.dumps(sa),
                    },
                )

            self.assertEqual(fetched, [], f"route fetched a caller-chosen URL: {fetched}")
            self.assertEqual(res.status_code, 400, res.text)
            detail = res.json().get("detail", "")
            self.assertNotIn(marker, detail, f"file contents reflected to caller: {detail}")
            self.assertIn("must use https", detail)


class Phase3CloudFormationAndIamRoleOnboardingTests(unittest.IsolatedAsyncioTestCase):
    """Phase 3 tests for CloudFormation template, base caller resolution, onboarding metadata, role auto-discovery, PATCH, and ConnectionPublic redaction."""

    async def asyncSetUp(self):
        self._dev_auth_patch = patch.dict(os.environ, {"TESSERAK_ALLOW_DEV_HEADER_AUTH": "true"})
        self._dev_auth_patch.start()
        self.addCleanup(self._dev_auth_patch.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.db_mgr = DatabaseManager(f"sqlite:///{os.path.join(self.tmp.name, 'phase3.db')}")
        self.db_mgr.init_schema()
        connections._ACCOUNT_CONN_CACHE.clear()
        connections._clear_boto_pool_for_tests()
        self.mgr = connections.ConnectionManager(db=self.db_mgr)
        with self.db_mgr.session_scope() as session:
            session.add(
                OrganizationRecord(
                    id="org-p3",
                    slug="org-p3",
                    name="Org P3",
                    account_type="organization",
                    dek_enc=self.db_mgr.generate_wrapped_dek(),
                    created_by="ops@tesserak.io",
                )
            )
            session.add(
                OrganizationRecord(
                    id="org-p3-b",
                    slug="org-p3-b",
                    name="Org P3 B",
                    account_type="organization",
                    dek_enc=self.db_mgr.generate_wrapped_dek(),
                    created_by="other@tesserak.io",
                )
            )

    async def asyncTearDown(self):
        connections._ACCOUNT_CONN_CACHE.clear()
        connections._clear_boto_pool_for_tests()
        self.db_mgr.engine.dispose()
        self.tmp.cleanup()

    @staticmethod
    def _load_cfn_template() -> tuple[str, dict]:
        import yaml

        tpl_path = Path(__file__).resolve().parent / "templates" / "tesserak-aws-role.yml"
        raw_text = tpl_path.read_text(encoding="utf-8")

        class _CfnLoader(yaml.SafeLoader):
            pass

        for tag in (
            "!Ref",
            "!Sub",
            "!GetAtt",
            "!If",
            "!Not",
            "!And",
            "!Or",
            "!Equals",
            "!Select",
            "!Split",
            "!Join",
            "!FindInMap",
            "!Base64",
            "!ImportValue",
            "!Condition",
        ):
            def _ctor(loader, node, t=tag):
                if isinstance(node, yaml.ScalarNode):
                    return {t: loader.construct_scalar(node)}
                if isinstance(node, yaml.SequenceNode):
                    return {t: loader.construct_sequence(node)}
                return {t: loader.construct_mapping(node)}

            _CfnLoader.add_constructor(tag, _ctor)

        return raw_text, yaml.load(raw_text, Loader=_CfnLoader)

    def test_cloudformation_template_structure_security_and_intrinsics(self):
        raw_text, doc = self._load_cfn_template()
        self.assertLess(len(raw_text.encode("utf-8")), 51200)
        self.assertEqual(doc["AWSTemplateFormatVersion"], "2010-09-09")
        self.assertLessEqual(len(doc["Description"].encode("utf-8")), 1024)
        self.assertEqual(
            doc["Metadata"]["AWSToolsMetrics"]["AWSAgentToolkit"],
            "aws-cloudformation@3",
        )
        self.assertIn("com.aws.cloudformation.Context", doc["Metadata"])

        params = doc["Parameters"]
        for req_param in (
            "TesserakIdentifier",
            "TrustMode",
            "TesserakTrustedPrincipalArn",
            "ExternalId",
            "TesserakOidcIssuerUrl",
            "TesserakOidcSubject",
            "ExistingOidcProviderArn",
            "PermissionTier",
        ):
            self.assertIn(req_param, params)
            self.assertEqual(params[req_param]["Type"], "String")

        self.assertTrue(params["ExternalId"]["NoEcho"])
        self.assertEqual(params["TrustMode"]["Default"], "AssumeRole")
        self.assertEqual(params["TrustMode"]["AllowedValues"], ["AssumeRole", "OIDC"])
        self.assertEqual(params["PermissionTier"]["Default"], "FullManagement")
        self.assertEqual(
            params["PermissionTier"]["AllowedValues"],
            ["FullManagement", "EksAndNetworking", "ReadOnlyAudit"],
        )

        # Verify TesserakOidcIssuerUrl AllowedPattern rejects trailing slashes while accepting valid issuers
        issuer_re = re.compile(params["TesserakOidcIssuerUrl"]["AllowedPattern"])
        self.assertIsNotNone(issuer_re.match(""))
        self.assertIsNotNone(issuer_re.match("https://token.actions.githubusercontent.com"))
        self.assertIsNotNone(issuer_re.match("https://oidc.eks.us-east-1.amazonaws.com/id/EXAMPLE123"))
        self.assertIsNone(issuer_re.match("https://token.actions.githubusercontent.com/"))
        self.assertIsNone(issuer_re.match("http://token.actions.githubusercontent.com"))

        conditions = doc["Conditions"]
        resources = doc["Resources"]
        for rname, rdef in resources.items():
            ctx = rdef.get("Metadata", {}).get("com.aws.cloudformation.Context")
            self.assertIsInstance(ctx, dict, f"Missing Context on resource {rname}")
            self.assertTrue(ctx.get("why"))
            self.assertTrue(ctx.get("must"))
            if "Condition" in rdef:
                self.assertIn(rdef["Condition"], conditions)

        # Verify EKS cluster & node roles
        cluster_role = resources["TesserakEKSClusterRole"]
        self.assertEqual(cluster_role["Condition"], "CreateWorkloadRoles")
        self.assertEqual(cluster_role["Properties"]["RoleName"], {"!Sub": "TesserakEKSClusterRole-${TesserakIdentifier}"})
        self.assertIn(
            {"!Sub": "arn:${AWS::Partition}:iam::aws:policy/AmazonEKSClusterPolicy"},
            cluster_role["Properties"]["ManagedPolicyArns"],
        )

        node_role = resources["TesserakEKSNodeGroupRole"]
        self.assertEqual(node_role["Condition"], "CreateWorkloadRoles")
        self.assertEqual(node_role["Properties"]["RoleName"], {"!Sub": "TesserakEKSNodeGroupRole-${TesserakIdentifier}"})
        node_managed = node_role["Properties"]["ManagedPolicyArns"]
        for expected_policy in (
            "AmazonEKSWorkerNodePolicy",
            "AmazonEKS_CNI_Policy",
            "AmazonEC2ContainerRegistryReadOnly",
            "AmazonSSMManagedInstanceCore",
        ):
            self.assertIn(
                {"!Sub": f"arn:${{AWS::Partition}}:iam::aws:policy/{expected_policy}"},
                node_managed,
            )

        # Verify TesserakAccessRole least-privilege policies
        access_role = resources["TesserakAccessRole"]
        access_props = access_role["Properties"]
        self.assertEqual(access_props["RoleName"], {"!Sub": "TesserakRole-${TesserakIdentifier}"})
        self.assertEqual(access_props["MaxSessionDuration"], 3600)
        managed_json = json.dumps(access_props["ManagedPolicyArns"])
        self.assertIn("job-function/ViewOnlyAccess", managed_json)
        self.assertIn("SecurityAudit", managed_json)
        self.assertNotIn("ReadOnlyAccess", managed_json)
        self.assertNotIn("AdministratorAccess", managed_json)

        policies_json = json.dumps(access_props["Policies"])
        for forbidden_action in ("s3:GetObject", "s3:PutObject", "s3:DeleteObject", '"*"'):
            if forbidden_action == '"*"':
                # Action must never be wildcard "*"
                for pol in access_props["Policies"]:
                    inner = pol["!If"][1] if "!If" in pol else pol
                    for stmt in inner["PolicyDocument"]["Statement"]:
                        self.assertNotEqual(stmt["Action"], "*")
            else:
                self.assertNotIn(forbidden_action, policies_json)

        for required_action in (
            "eks:AccessKubernetesApi",
            "ssm:GetParameter",
            "ssm:GetParameters",
            "s3:GetEncryptionConfiguration",
            "s3:GetBucketPublicAccessBlock",
            "sqs:GetQueueAttributes",
            "sqs:GetQueueUrl",
            "ecr:DescribeRepositories",
            "secretsmanager:ListSecrets",
            "iam:CreateOpenIDConnectProvider",
            "iam:CreateServiceLinkedRole",
            "iam:PassRole",
            "s3:CreateBucket",
            "s3:PutEncryptionConfiguration",
            "s3:PutBucketPublicAccessBlock",
            "rds:CreateDBInstance",
            "elasticache:CreateCacheCluster",
        ):
            self.assertIn(required_action, policies_json)

        # Verify iam:PassRole is strictly scoped to TesserakEKSClusterRole & TesserakEKSNodeGroupRole
        # and gated by the exact same CreateWorkloadRoles condition as the target roles
        self.assertEqual(access_props["Policies"][1]["!If"][0], "CreateWorkloadRoles")
        eks_pol = access_props["Policies"][1]["!If"][1]
        pass_stmts = [s for s in eks_pol["PolicyDocument"]["Statement"] if s["Action"] == "iam:PassRole"]
        self.assertEqual(len(pass_stmts), 1)
        self.assertEqual(
            pass_stmts[0]["Resource"],
            [
                {"!GetAtt": "TesserakEKSClusterRole.Arn"},
                {"!GetAtt": "TesserakEKSNodeGroupRole.Arn"},
            ],
        )

        # Verify OIDC JSON inside AssumeRolePolicyDocument parses cleanly
        oidc_sub_list = access_props["AssumeRolePolicyDocument"]["!If"][2]["Fn::Sub"]
        oidc_doc = json.loads(oidc_sub_list[0])
        oidc_stmt = oidc_doc["Statement"][0]
        self.assertEqual(oidc_stmt["Action"], "sts:AssumeRoleWithWebIdentity")
        self.assertEqual(
            oidc_stmt["Condition"]["StringEquals"],
            {
                "${OidcIssuerHost}:aud": "sts.amazonaws.com",
                "${OidcIssuerHost}:sub": "${OidcSubject}",
            },
        )

        # Walk entire template ensuring every !If / !Condition / !Ref / !GetAtt resolves
        pseudo_params = {
            "AWS::AccountId",
            "AWS::NotificationARNs",
            "AWS::NoValue",
            "AWS::Partition",
            "AWS::Region",
            "AWS::StackId",
            "AWS::StackName",
            "AWS::URLSuffix",
        }
        valid_refs = set(params) | set(resources) | pseudo_params

        def _walk(node):
            if isinstance(node, dict):
                if "!If" in node:
                    self.assertIn(node["!If"][0], conditions)
                if "!Condition" in node:
                    self.assertIn(node["!Condition"], conditions)
                if "!Ref" in node:
                    self.assertIn(node["!Ref"], valid_refs)
                if "!GetAtt" in node:
                    target = node["!GetAtt"]
                    res_name = target.split(".", 1)[0] if isinstance(target, str) else target[0]
                    self.assertIn(res_name, resources)
                for v in node.values():
                    _walk(v)
            elif isinstance(node, list):
                for item in node:
                    _walk(item)

        _walk(doc)

        outputs = doc["Outputs"]
        for out_key in ("TesserakRoleArn", "TesserakClusterRoleArn", "TesserakNodeRoleArn", "PermissionTier"):
            self.assertIn(out_key, outputs)
            self.assertTrue(outputs[out_key].get("Description"))

    async def test_base_caller_resolution_onboarding_metadata_and_role_discovery(self):
        from db import SettingRecord

        # 1. Explicit TESSERAK_ASSUME_ROLE_* credentials are used for base sts:AssumeRole and caller identity
        seen_sts_kwargs = []

        def fake_boto(service, **kwargs):
            c = MagicMock()
            if service == "sts":
                seen_sts_kwargs.append(kwargs)
                if kwargs.get("aws_access_key_id") == "AKIA_BASE_CALLER":
                    c.get_caller_identity.return_value = {
                        "Account": "999900001111",
                        "Arn": "arn:aws:iam::999900001111:user/tesserak-cp",
                    }
                    c.assume_role.return_value = {
                        "Credentials": {
                            "AccessKeyId": "ASIA_ASSUMED_1",
                            "SecretAccessKey": "SEC_ASSUMED_1",
                            "SessionToken": "TOK_ASSUMED_1",
                            "Expiration": datetime.now(timezone.utc) + timedelta(seconds=3600),
                        },
                        "AssumedRoleUser": {
                            "Arn": "arn:aws:sts::123456789012:assumed-role/TesserakRole-abc123def456/tesserak"
                        },
                    }
                elif kwargs.get("aws_access_key_id") == "ASIA_ASSUMED_1":
                    c.get_caller_identity.return_value = {"Account": "123456789012"}
                else:
                    c.get_caller_identity.return_value = {
                        "Account": "888877776666",
                        "Arn": "arn:aws:sts::888877776666:assumed-role/TesserakHostRole/i-0abcdef123456",
                    }
                return c
            if service == "iam":
                def _get_role(RoleName):
                    if RoleName == "TesserakEKSClusterRole-abc123def456":
                        return {"Role": {"Arn": "arn:aws:iam::123456789012:role/TesserakEKSClusterRole-abc123def456"}}
                    if RoleName == "TesserakEKSNodeGroupRole-abc123def456":
                        return {"Role": {"Arn": "arn:aws:iam::123456789012:role/TesserakEKSNodeGroupRole-abc123def456"}}
                    raise RuntimeError("NoSuchEntity")

                c.get_role.side_effect = _get_role
                return c
            return c

        with patch.dict(
            os.environ,
            {
                "TESSERAK_ASSUME_ROLE_ACCESS_KEY_ID": "AKIA_BASE_CALLER",
                "TESSERAK_ASSUME_ROLE_SECRET_ACCESS_KEY": "SEC_BASE_CALLER",
            },
        ), patch("boto3.client", side_effect=fake_boto):
            ident = self.mgr.get_assume_role_caller_identity("us-west-2")
            self.assertEqual(ident["callerArn"], "arn:aws:iam::999900001111:user/tesserak-cp")
            self.assertIsNone(ident["callerError"])

            created = await self.mgr.create_connection(
                connections.ConnectionBase(
                    authMethod="iam_role",
                    accountName="Customer CFN Role",
                    region="us-west-2",
                    roleArn="arn:aws:iam::123456789012:role/TesserakRole-abc123def456",
                    externalId="tsrk-ext123",
                    permissionTier="FullManagement",
                ),
                "ops@tesserak.io",
                org_id="org-p3",
            )
            self.assertEqual(created.accountId, "123456789012")
            self.assertEqual(
                created.clusterRoleArn,
                "arn:aws:iam::123456789012:role/TesserakEKSClusterRole-abc123def456",
            )
            self.assertEqual(
                created.nodeRoleArn,
                "arn:aws:iam::123456789012:role/TesserakEKSNodeGroupRole-abc123def456",
            )
            self.assertEqual(seen_sts_kwargs[1]["aws_access_key_id"], "AKIA_BASE_CALLER")

            # Custom user-specified clusterRoleArn is preserved while missing nodeRoleArn is auto-discovered
            details_partial = await self.mgr.test_connection_with_details(
                connections.ConnectionBase(
                    authMethod="iam_role",
                    accountName="Custom Cluster Role",
                    region="us-west-2",
                    roleArn="arn:aws:iam::123456789012:role/TesserakRole-abc123def456",
                    externalId="tsrk-ext123",
                    clusterRoleArn="arn:aws:iam::123456789012:role/MyCustomEksClusterRole",
                )
            )
            self.assertTrue(details_partial["valid"])
            self.assertEqual(
                details_partial["clusterRoleArn"],
                "arn:aws:iam::123456789012:role/MyCustomEksClusterRole",
            )
            self.assertEqual(
                details_partial["nodeRoleArn"],
                "arn:aws:iam::123456789012:role/TesserakEKSNodeGroupRole-abc123def456",
            )

        # 2. Ambient boto3.Session() fallback normalizes assumed-role ARN to stable IAM Role ARN
        fake_session_client = MagicMock()
        fake_session_client.get_caller_identity.return_value = {
            "Account": "888877776666",
            "Arn": "arn:aws:sts::888877776666:assumed-role/TesserakHostRole/i-0abcdef123456",
        }
        fake_session = MagicMock()
        fake_session.client.return_value = fake_session_client
        with patch.dict(
            os.environ,
            {"TESSERAK_ASSUME_ROLE_ACCESS_KEY_ID": "", "TESSERAK_ASSUME_ROLE_SECRET_ACCESS_KEY": ""},
        ), patch("boto3.Session", return_value=fake_session):
            ambient_ident = self.mgr.get_assume_role_caller_identity("us-east-1")
            self.assertEqual(ambient_ident["callerArn"], "arn:aws:iam::888877776666:role/TesserakHostRole")
            self.assertIsNone(ambient_ident["callerError"])

        # 3. Partial TESSERAK_ASSUME_ROLE_* env vars fail closed
        with patch.dict(
            os.environ,
            {"TESSERAK_ASSUME_ROLE_ACCESS_KEY_ID": "AKIA_ONLY", "TESSERAK_ASSUME_ROLE_SECRET_ACCESS_KEY": ""},
        ):
            bad_ident = self.mgr.get_assume_role_caller_identity("us-east-1")
            self.assertIsNone(bad_ident["callerArn"])
            self.assertIn("must be set together", bad_ident["callerError"])

        with patch.dict(
            os.environ,
            {
                "TESSERAK_ASSUME_ROLE_ACCESS_KEY_ID": "",
                "TESSERAK_ASSUME_ROLE_SECRET_ACCESS_KEY": "",
                "TESSERAK_ASSUME_ROLE_SESSION_TOKEN": "ORPHAN_TOKEN",
            },
        ):
            bad_tok_ident = self.mgr.get_assume_role_caller_identity("us-east-1")
            self.assertIsNone(bad_tok_ident["callerArn"])
            self.assertIn("TESSERAK_ASSUME_ROLE_SESSION_TOKEN", bad_tok_ident["callerError"])

        # 4. ReadOnlyAudit tier (no companion roles) & non-TesserakRole-* verify cleanly with None companion roles
        def fake_boto_readonly(service, **kwargs):
            c = MagicMock()
            if service == "sts" and "aws_access_key_id" not in kwargs:
                c.assume_role.return_value = {
                    "Credentials": {
                        "AccessKeyId": "ASIA_RO",
                        "SecretAccessKey": "SEC_RO",
                        "SessionToken": "TOK_RO",
                        "Expiration": datetime.now(timezone.utc) + timedelta(seconds=3600),
                    },
                    "AssumedRoleUser": {"Arn": "arn:aws:sts::123456789012:assumed-role/TesserakRole-ro123/s"},
                }
                return c
            if service == "sts":
                c.get_caller_identity.return_value = {"Account": "123456789012"}
                return c
            if service == "iam":
                c.get_role.side_effect = RuntimeError("NoSuchEntityException")
                return c
            return c

        with patch.dict(
            os.environ,
            {"TESSERAK_ASSUME_ROLE_ACCESS_KEY_ID": "", "TESSERAK_ASSUME_ROLE_SECRET_ACCESS_KEY": ""},
        ), patch("boto3.client", side_effect=fake_boto_readonly):
            ro_details = await self.mgr.test_connection_with_details(
                connections.ConnectionBase(
                    authMethod="iam_role",
                    accountName="ReadOnlyAudit Role",
                    region="us-east-1",
                    roleArn="arn:aws:iam::123456789012:role/TesserakRole-ro123",
                    permissionTier="ReadOnlyAudit",
                )
            )
            self.assertTrue(ro_details["valid"])
            self.assertIsNone(ro_details["clusterRoleArn"])
            self.assertIsNone(ro_details["nodeRoleArn"])

        # 5. get_org_onboarding_metadata persists stable per-org encrypted identifier & externalId
        m1 = await self.mgr.get_org_onboarding_metadata("org-p3")
        m1_repeat = await self.mgr.get_org_onboarding_metadata("org-p3")
        m2 = await self.mgr.get_org_onboarding_metadata("org-p3-b")
        self.assertEqual(m1, m1_repeat)
        self.assertRegex(m1["tesserakIdentifier"], r"^[a-z0-9]{12}$")
        self.assertRegex(m1["externalId"], r"^tsrk-[a-z0-9]{32}$")
        self.assertNotEqual(m1["tesserakIdentifier"], m2["tesserakIdentifier"])
        self.assertNotEqual(m1["externalId"], m2["externalId"])

        with self.db_mgr.session_scope() as session:
            rec = session.get(SettingRecord, "aws_onboarding:org-p3")
            self.assertIsNotNone(rec)
            self.assertTrue(rec.value.startswith("enc:v2:"))
            self.assertNotIn(m1["externalId"], rec.value)
            self.assertEqual(self.db_mgr.decrypt_org_json("org-p3-b", rec.value), {})

    async def test_phase3_connection_endpoints_redaction_and_patch(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import auth
        import main as backend_main
        import org_context
        import resources_service
        from db import OrgMembershipRecord

        backend_main._CLUSTER_LIST_CACHE.clear()
        resources_service._DISCOVERY_CACHE.clear()

        def fake_boto(service, **kwargs):
            c = MagicMock()
            if service == "sts":
                if kwargs.get("aws_access_key_id") == "AKIA_CP":
                    c.get_caller_identity.return_value = {
                        "Account": "999900001111",
                        "Arn": "arn:aws:iam::999900001111:role/TesserakControlPlane",
                    }
                    c.assume_role.return_value = {
                        "Credentials": {
                            "AccessKeyId": "ASIA_EP_1",
                            "SecretAccessKey": "SEC_EP_1",
                            "SessionToken": "TOK_EP_1",
                            "Expiration": datetime.now(timezone.utc) + timedelta(seconds=3600),
                        },
                        "AssumedRoleUser": {
                            "Arn": "arn:aws:sts::123456789012:assumed-role/TesserakRole-unit12345678/s"
                        },
                    }
                elif kwargs.get("aws_access_key_id") == "ASIA_EP_1":
                    c.get_caller_identity.return_value = {"Account": "123456789012"}
                else:
                    c.get_caller_identity.return_value = {"Account": "222233334444"}
                return c
            if service == "iam":
                def _get_role(RoleName):
                    if RoleName == "TesserakEKSClusterRole-unit12345678":
                        return {"Role": {"Arn": "arn:aws:iam::123456789012:role/TesserakEKSClusterRole-unit12345678"}}
                    if RoleName == "TesserakEKSNodeGroupRole-unit12345678":
                        return {"Role": {"Arn": "arn:aws:iam::123456789012:role/TesserakEKSNodeGroupRole-unit12345678"}}
                    raise RuntimeError("NoSuchEntity")

                c.get_role.side_effect = _get_role
                return c
            return c

        app = FastAPI()
        app.include_router(org_context.router)
        app.include_router(backend_main.app.router)
        client = TestClient(app)

        with self.db_mgr.session_scope() as session:
            session.add(
                OrgMembershipRecord(
                    org_id="org-p3",
                    user_email="owner@p3.io",
                    base_role="owner",
                )
            )
            session.add(
                OrgMembershipRecord(
                    org_id="org-p3",
                    user_email="viewer@p3.io",
                    base_role="viewer",
                )
            )
            session.add(
                OrgMembershipRecord(
                    org_id="org-p3-b",
                    user_email="other@tesserak.io",
                    base_role="owner",
                )
            )

        owner_hdr = {"X-User-Email": "owner@p3.io", "X-Org-Id": "org-p3"}
        viewer_hdr = {"X-User-Email": "viewer@p3.io", "X-Org-Id": "org-p3"}
        outsider_hdr = {"X-User-Email": "outsider@other.io", "X-Org-Id": "org-p3"}

        with patch.object(org_context, "get_db", return_value=self.db_mgr), \
             patch.object(backend_main, "get_db", return_value=self.db_mgr), \
             patch.object(backend_main, "connection_manager", self.mgr), \
             patch.object(auth, "_require_auth_dependency", None), \
             patch("boto3.client", side_effect=fake_boto):
            # 1. GET /api/connections/onboarding-config (with S3 URL & host_role flag)
            with patch.dict(
                os.environ,
                {
                    "TESSERAK_ASSUME_ROLE_ACCESS_KEY_ID": "AKIA_CP",
                    "TESSERAK_ASSUME_ROLE_SECRET_ACCESS_KEY": "SEC_CP",
                    "TESSERAK_CFN_TEMPLATE_S3_URL": "https://tesserak-cfn.s3.amazonaws.com/tesserak-aws-role.yml",
                    "TESSERAK_ENABLE_HOST_ROLE": "true",
                    "TESSERAK_DEFAULT_AWS_REGION": "us-west-2",
                },
            ):
                cfg_res = client.get("/api/connections/onboarding-config", headers=owner_hdr)
                self.assertEqual(cfg_res.status_code, 200, cfg_res.text)
                cfg = cfg_res.json()
                self.assertEqual(cfg["callerArn"], "arn:aws:iam::999900001111:role/TesserakControlPlane")
                self.assertIsNone(cfg["callerError"])
                self.assertTrue(cfg["tesserakIdentifier"])
                self.assertTrue(cfg["externalId"].startswith("tsrk-"))
                self.assertTrue(cfg["cfnQuickCreateAvailable"])
                self.assertEqual(cfg["cfnTemplateS3Url"], "https://tesserak-cfn.s3.amazonaws.com/tesserak-aws-role.yml")
                self.assertTrue(cfg["hostRoleEnabled"])
                self.assertEqual(cfg["defaultRegion"], "us-west-2")

                # Viewer cannot fetch onboarding secrets (requires connectors:write)
                self.assertEqual(
                    client.get("/api/connections/onboarding-config", headers=viewer_hdr).status_code,
                    403,
                )

            # Degrades gracefully with callerError when base caller fails & rejects non-https S3 URL
            with patch.dict(
                os.environ,
                {
                    "TESSERAK_ASSUME_ROLE_ACCESS_KEY_ID": "AKIA_ONLY",
                    "TESSERAK_ASSUME_ROLE_SECRET_ACCESS_KEY": "",
                    "TESSERAK_CFN_TEMPLATE_S3_URL": "http://insecure.example.com/tpl.yml",
                    "TESSERAK_ENABLE_HOST_ROLE": "false",
                },
            ):
                cfg_err = client.get("/api/connections/onboarding-config", headers=owner_hdr)
                self.assertEqual(cfg_err.status_code, 200)
                err_body = cfg_err.json()
                self.assertIsNone(err_body["callerArn"])
                self.assertTrue(err_body["callerError"])
                self.assertFalse(err_body["cfnQuickCreateAvailable"])
                self.assertIsNone(err_body["cfnTemplateS3Url"])
                self.assertFalse(err_body["hostRoleEnabled"])

            # 2. GET /api/connections/cloudformation-template
            tpl_res = client.get("/api/connections/cloudformation-template", headers=viewer_hdr)
            self.assertEqual(tpl_res.status_code, 200, tpl_res.text)
            self.assertIn("TesserakAccessRole:", tpl_res.text)
            self.assertIn("tesserak-aws-role.yml", tpl_res.headers.get("content-disposition", ""))
            self.assertEqual(
                client.get("/api/connections/cloudformation-template", headers=outsider_hdr).status_code,
                403,
            )

            # 3. POST /api/connections/test, POST /api/connections, GET /api/connections, GET /api/connections/status
            with patch.dict(
                os.environ,
                {
                    "TESSERAK_ASSUME_ROLE_ACCESS_KEY_ID": "AKIA_CP",
                    "TESSERAK_ASSUME_ROLE_SECRET_ACCESS_KEY": "SEC_CP",
                },
            ):
                test_res = client.post(
                    "/api/connections/test",
                    headers=owner_hdr,
                    json={
                        "authMethod": "iam_role",
                        "accountName": "Prod CFN Role",
                        "region": "us-west-2",
                        "roleArn": "arn:aws:iam::123456789012:role/TesserakRole-unit12345678",
                        "externalId": cfg["externalId"],
                        "permissionTier": "FullManagement",
                    },
                )
                self.assertEqual(test_res.status_code, 200, test_res.text)
                tb = test_res.json()
                self.assertEqual(tb["accountId"], "123456789012")
                self.assertEqual(tb["authMethod"], "iam_role")
                self.assertEqual(tb["permissionTier"], "FullManagement")
                self.assertEqual(
                    tb["clusterRoleArn"],
                    "arn:aws:iam::123456789012:role/TesserakEKSClusterRole-unit12345678",
                )
                self.assertEqual(
                    tb["nodeRoleArn"],
                    "arn:aws:iam::123456789012:role/TesserakEKSNodeGroupRole-unit12345678",
                )
                self.assertEqual(tb["credentialHint"], "arn:aws:iam::123456789012:role/TesserakRole-unit12345678")
                self.assertNotIn("externalId", tb)

                create_role_res = client.post(
                    "/api/connections",
                    headers=owner_hdr,
                    json={
                        "authMethod": "iam_role",
                        "accountName": "Prod CFN Role",
                        "region": "us-west-2",
                        "roleArn": "arn:aws:iam::123456789012:role/TesserakRole-unit12345678",
                        "externalId": cfg["externalId"],
                        "permissionTier": "FullManagement",
                    },
                )
                self.assertEqual(create_role_res.status_code, 200, create_role_res.text)
                cr = create_role_res.json()
                self.assertNotIn("secretKey", cr)
                self.assertNotIn("externalId", cr)
                self.assertFalse(cr["hasSecretKey"])
                self.assertTrue(cr["hasExternalId"])
                self.assertEqual(
                    cr["clusterRoleArn"],
                    "arn:aws:iam::123456789012:role/TesserakEKSClusterRole-unit12345678",
                )

                # Create access_key connector too and verify redaction across POST, GET, and /status
                create_ak_res = client.post(
                    "/api/connections",
                    headers=owner_hdr,
                    json={
                        "authMethod": "access_key",
                        "accountName": "Legacy AK",
                        "accessKey": "AKIA12345678WXYZ",
                        "secretKey": "SUPER_RAW_SECRET_VALUE",
                        "region": "us-east-1",
                    },
                )
                self.assertEqual(create_ak_res.status_code, 200, create_ak_res.text)
                ak_body = create_ak_res.json()
                self.assertNotIn("secretKey", ak_body)
                self.assertNotIn("externalId", ak_body)
                self.assertEqual(ak_body["accessKey"], "AKIA••••••••WXYZ")
                self.assertEqual(ak_body["accessKeyMasked"], "AKIA••••••••WXYZ")
                self.assertTrue(ak_body["hasSecretKey"])
                self.assertFalse(ak_body["hasExternalId"])

                list_res = client.get("/api/connections", headers=viewer_hdr)
                self.assertEqual(list_res.status_code, 200)
                list_text = list_res.text
                self.assertNotIn("SUPER_RAW_SECRET_VALUE", list_text)
                self.assertNotIn(cfg["externalId"], list_text)
                self.assertEqual(len(list_res.json()), 2)

                status_res = client.get("/api/connections/status", headers=viewer_hdr)
                self.assertEqual(status_res.status_code, 200, status_res.text)
                by_id = {item["id"]: item for item in status_res.json()}
                self.assertEqual(by_id[cr["id"]]["authMethod"], "iam_role")
                self.assertEqual(by_id[cr["id"]]["permissionTier"], "FullManagement")
                self.assertEqual(
                    by_id[cr["id"]]["clusterRoleArn"],
                    "arn:aws:iam::123456789012:role/TesserakEKSClusterRole-unit12345678",
                )
                self.assertEqual(
                    by_id[cr["id"]]["credentialHint"],
                    "arn:aws:iam::123456789012:role/TesserakRole-unit12345678",
                )
                self.assertEqual(by_id[ak_body["id"]]["authMethod"], "access_key")
                self.assertEqual(by_id[ak_body["id"]]["credentialHint"], "AKIA••••••••WXYZ")

                # 4. PATCH /api/connections/{connection_id} invalidates caches and returns ConnectionPublic
                resources_service._DISCOVERY_CACHE["org-p3"] = (time.monotonic() + 60.0, {"awsConnected": True})
                backend_main._CLUSTER_LIST_CACHE["org-p3::default"] = (time.monotonic() + 60.0, [])

                self.assertEqual(
                    client.patch(
                        f"/api/connections/{cr['id']}",
                        headers=viewer_hdr,
                        json={"accountName": "Nope"},
                    ).status_code,
                    403,
                )
                patch_res = client.patch(
                    f"/api/connections/{cr['id']}",
                    headers=owner_hdr,
                    json={"accountName": "Prod CFN Renamed", "permissionTier": "EksAndNetworking"},
                )
                self.assertEqual(patch_res.status_code, 200, patch_res.text)
                pb = patch_res.json()
                self.assertEqual(pb["accountName"], "Prod CFN Renamed")
                self.assertEqual(pb["permissionTier"], "EksAndNetworking")
                self.assertNotIn("secretKey", pb)
                self.assertNotIn("externalId", pb)
                self.assertNotIn("org-p3", resources_service._DISCOVERY_CACHE)
                self.assertNotIn("org-p3::default", backend_main._CLUSTER_LIST_CACHE)

                # Unknown or cross-org connection ID returns 404
                self.assertEqual(
                    client.patch(
                        "/api/connections/does-not-exist",
                        headers=owner_hdr,
                        json={"accountName": "Missing"},
                    ).status_code,
                    404,
                )
                self.assertEqual(
                    client.patch(
                        f"/api/connections/{cr['id']}",
                        headers={"X-User-Email": "other@tesserak.io", "X-Org-Id": "org-p3-b"},
                        json={"accountName": "CrossOrgHijack"},
                    ).status_code,
                    404,
                )

                # Switching roleArn to a new TesserakRole-<suffix> clears stale companion roles and auto-discovers new ones
                def fake_boto_switch(service, **kwargs):
                    c = MagicMock()
                    if service == "sts":
                        if kwargs.get("aws_access_key_id") == "AKIA_CP":
                            c.assume_role.return_value = {
                                "Credentials": {
                                    "AccessKeyId": "ASIA_EP_2",
                                    "SecretAccessKey": "SEC_EP_2",
                                    "SessionToken": "TOK_EP_2",
                                    "Expiration": datetime.now(timezone.utc) + timedelta(seconds=3600),
                                },
                                "AssumedRoleUser": {
                                    "Arn": "arn:aws:sts::123456789012:assumed-role/TesserakRole-new999/s"
                                },
                            }
                        else:
                            c.get_caller_identity.return_value = {"Account": "123456789012"}
                        return c
                    if service == "iam":
                        def _get_role_new(RoleName):
                            if RoleName == "TesserakEKSClusterRole-new999":
                                return {"Role": {"Arn": "arn:aws:iam::123456789012:role/TesserakEKSClusterRole-new999"}}
                            raise RuntimeError("NoSuchEntity")

                        c.get_role.side_effect = _get_role_new
                        return c
                    return c

                with patch("boto3.client", side_effect=fake_boto_switch):
                    switch_res = client.patch(
                        f"/api/connections/{cr['id']}",
                        headers=owner_hdr,
                        json={
                            "roleArn": "arn:aws:iam::123456789012:role/TesserakRole-new999",
                        },
                    )
                    self.assertEqual(switch_res.status_code, 200, switch_res.text)
                    sw_body = switch_res.json()
                    self.assertEqual(
                        sw_body["clusterRoleArn"],
                        "arn:aws:iam::123456789012:role/TesserakEKSClusterRole-new999",
                    )
                    # Stale old nodeRoleArn from unit12345678 must be cleared rather than retained
                    self.assertIsNone(sw_body["nodeRoleArn"])

                    # Resubmitting the exact same roleArn preserves custom companion roles
                    custom_patch = client.patch(
                        f"/api/connections/{cr['id']}",
                        headers=owner_hdr,
                        json={
                            "clusterRoleArn": "arn:aws:iam::123456789012:role/CustomClusterOverride",
                        },
                    )
                    self.assertEqual(custom_patch.status_code, 200, custom_patch.text)
                    same_role_patch = client.patch(
                        f"/api/connections/{cr['id']}",
                        headers=owner_hdr,
                        json={
                            "accountName": "Form Resubmit Same Role",
                            "roleArn": "arn:aws:iam::123456789012:role/TesserakRole-new999",
                        },
                    )
                    self.assertEqual(same_role_patch.status_code, 200, same_role_patch.text)
                    self.assertEqual(
                        same_role_patch.json()["clusterRoleArn"],
                        "arn:aws:iam::123456789012:role/CustomClusterOverride",
                    )

    async def test_phase5_aws_oidc_key_persistence_issuer_and_token_verification(self):
        import concurrent.futures
        import jwt
        import aws_oidc
        from db import SettingRecord

        aws_oidc.clear_oidc_key_cache()
        try:
            # Concurrent key generation safely produces a single persisted RSA-2048 key
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                jwks_results = list(pool.map(lambda _: aws_oidc.get_jwks_document(db=self.db_mgr), range(6)))

            first_jwks = jwks_results[0]
            self.assertEqual(len(first_jwks["keys"]), 1)
            jwk = first_jwks["keys"][0]
            self.assertEqual(jwk["kty"], "RSA")
            self.assertEqual(jwk["use"], "sig")
            self.assertEqual(jwk["alg"], "RS256")
            self.assertTrue(jwk["kid"])
            self.assertNotIn("=", jwk["n"])
            self.assertNotIn("=", jwk["e"])
            for res in jwks_results[1:]:
                self.assertEqual(res, first_jwks)

            # Verify encrypted persistence in SettingRecord
            with self.db_mgr.session_scope() as session:
                rec = session.get(SettingRecord, aws_oidc.OIDC_KEY_SETTING_KEY)
                self.assertIsNotNone(rec)
                self.assertTrue(rec.value.startswith("enc:v1:"))
                self.assertNotIn("BEGIN PRIVATE KEY", rec.value)
                decrypted_pem = self.db_mgr.decrypt_str(rec.value)
                self.assertIn("BEGIN PRIVATE KEY", decrypted_pem)

            # Clearing in-memory cache and reloading via a fresh DatabaseManager reuses the exact same key
            aws_oidc.clear_oidc_key_cache()
            reloaded_db = DatabaseManager(self.db_mgr.database_url)
            try:
                reloaded_jwks = aws_oidc.get_jwks_document(db=reloaded_db)
                self.assertEqual(reloaded_jwks, first_jwks)
            finally:
                reloaded_db.engine.dispose()

            # Issuer URL resolution, trailing slash stripping, and readiness checks
            with patch.dict(
                os.environ,
                {"TESSERAK_OIDC_ISSUER_URL": "https://tesserak.example.com/", "FRONTEND_URL": "http://localhost:3000"},
            ):
                self.assertEqual(aws_oidc.get_oidc_issuer_url(), "https://tesserak.example.com")
                self.assertTrue(aws_oidc.is_oidc_ready())
                self.assertFalse(aws_oidc.get_oidc_localhost_warning())
                cfg = aws_oidc.get_openid_configuration()
                self.assertEqual(cfg["issuer"], "https://tesserak.example.com")
                self.assertEqual(cfg["jwks_uri"], "https://tesserak.example.com/.well-known/jwks.json")
                self.assertEqual(cfg["id_token_signing_alg_values_supported"], ["RS256"])

                # Subject format and RS256 token verification via exported JWKS
                self.assertEqual(aws_oidc.build_oidc_subject("org-a", "123456789012"), "org:org-a:aws:123456789012")
                token = aws_oidc.mint_aws_web_identity_token("org-a", "123456789012", ttl_seconds=300, db=self.db_mgr)
                header = jwt.get_unverified_header(token)
                self.assertEqual(header["alg"], "RS256")
                self.assertEqual(header["kid"], jwk["kid"])

                public_key = jwt.PyJWK.from_dict(jwk).key
                claims = jwt.decode(
                    token,
                    public_key,
                    algorithms=["RS256"],
                    audience="sts.amazonaws.com",
                    issuer="https://tesserak.example.com",
                )
                self.assertEqual(claims["sub"], "org:org-a:aws:123456789012")
                self.assertEqual(claims["aud"], "sts.amazonaws.com")
                self.assertEqual(claims["iss"], "https://tesserak.example.com")
                self.assertEqual(claims["exp"] - claims["iat"], 300)
                self.assertTrue(claims["jti"])

                # Wrong audience / issuer / tampered signature fail verification
                with self.assertRaises(jwt.InvalidAudienceError):
                    jwt.decode(token, public_key, algorithms=["RS256"], audience="other-aud", issuer="https://tesserak.example.com")
                with self.assertRaises(jwt.InvalidIssuerError):
                    jwt.decode(token, public_key, algorithms=["RS256"], audience="sts.amazonaws.com", issuer="https://evil.example.com")
                parts = token.split(".")
                tampered_sig = ("A" if parts[2][0] != "A" else "B") + parts[2][1:]
                with self.assertRaises(jwt.InvalidSignatureError):
                    jwt.decode(".".join([parts[0], parts[1], tampered_sig]), public_key, algorithms=["RS256"], audience="sts.amazonaws.com")

            # FRONTEND_URL fallback (comma-separated) & localhost/http readiness checks
            with patch.dict(os.environ, {"TESSERAK_OIDC_ISSUER_URL": "", "FRONTEND_URL": "https://app.tesserak.io/,http://localhost:3000"}):
                self.assertEqual(aws_oidc.get_oidc_issuer_url(), "https://app.tesserak.io")
                self.assertTrue(aws_oidc.is_oidc_ready())

            with patch.dict(os.environ, {"TESSERAK_OIDC_ISSUER_URL": "", "FRONTEND_URL": ""}):
                self.assertEqual(aws_oidc.get_oidc_issuer_url(), "http://localhost:8000")
                self.assertFalse(aws_oidc.is_oidc_ready())
                self.assertTrue(aws_oidc.get_oidc_localhost_warning())

            for non_ready in (
                "http://tesserak.example.com",
                "https://localhost:8443",
                "https://127.0.0.1:8000",
                "https://0.0.0.0:8000",
                "https://tesserak.local",
            ):
                self.assertFalse(aws_oidc.is_oidc_ready(non_ready), non_ready)
                self.assertTrue(aws_oidc.get_oidc_localhost_warning(non_ready), non_ready)
        finally:
            aws_oidc.clear_oidc_key_cache()

    async def test_phase5_oidc_role_dynamic_minting_and_env_override_compatibility(self):
        import jwt
        import aws_oidc

        aws_oidc.clear_oidc_key_cache()
        web_identity_calls = []

        def fake_boto_client(service, **kwargs):
            client = MagicMock()
            if service == "sts" and "aws_access_key_id" not in kwargs:
                def _assume_web_id(**wi_kwargs):
                    web_identity_calls.append(wi_kwargs)
                    idx = len(web_identity_calls)
                    return {
                        "Credentials": {
                            "AccessKeyId": f"ASIA_OIDC_DYN_{idx}",
                            "SecretAccessKey": f"SEC_OIDC_DYN_{idx}",
                            "SessionToken": f"TOK_OIDC_DYN_{idx}",
                            "Expiration": datetime.now(timezone.utc) + timedelta(seconds=3600),
                        },
                        "AssumedRoleUser": {
                            "Arn": "arn:aws:sts::222233334444:assumed-role/TesserakRole-oidc1234/sess"
                        },
                    }

                client.assume_role_with_web_identity.side_effect = _assume_web_id
                return client
            if service == "iam":
                client.get_role.side_effect = RuntimeError("NoSuchEntity")
                return client
            client.get_caller_identity.return_value = {"Account": "222233334444"}
            return client

        try:
            with patch.dict(
                os.environ,
                {
                    "AWS_WEB_IDENTITY_TOKEN_FILE": "",
                    "TESSERAK_OIDC_TOKEN_FILE": "",
                    "TESSERAK_OIDC_TOKEN": "",
                    "TESSERAK_OIDC_ISSUER_URL": "https://id.tesserak.example.com/",
                },
            ), patch("boto3.client", side_effect=fake_boto_client):
                oidc_conn = await self.mgr.create_connection(
                    connections.ConnectionBase(
                        authMethod="oidc_role",
                        accountName="Dynamic OIDC",
                        region="us-east-1",
                        roleArn="arn:aws:iam::222233334444:role/TesserakRole-oidc1234",
                        permissionTier="EksAndNetworking",
                    ),
                    "ops@tesserak.io",
                    org_id="org-a",
                )
                self.assertEqual(oidc_conn.orgId, "org-a")
                self.assertEqual(oidc_conn.accountId, "222233334444")
                pub = oidc_conn.to_public()
                self.assertEqual(pub.orgId, "org-a")
                self.assertEqual(
                    connections.format_credential_hint(oidc_conn),
                    "arn:aws:iam::222233334444:role/TesserakRole-oidc1234",
                )

                # Verify minted RS256 token passed to AWS STS AssumeRoleWithWebIdentity
                self.assertEqual(len(web_identity_calls), 1)
                minted_jwt = web_identity_calls[0]["WebIdentityToken"]
                jwk = aws_oidc.get_jwks_document(db=self.db_mgr)["keys"][0]
                public_key = jwt.PyJWK.from_dict(jwk).key
                claims = jwt.decode(
                    minted_jwt,
                    public_key,
                    algorithms=["RS256"],
                    audience="sts.amazonaws.com",
                    issuer="https://id.tesserak.example.com",
                )
                self.assertEqual(claims["sub"], "org:org-a:aws:222233334444")

                # Resolving credentials populates cache; cache hit avoids extra STS calls
                r1 = self.mgr.resolve_credentials_sync(oidc_conn)
                r1_cached = self.mgr.resolve_credentials_sync(oidc_conn)
                self.assertEqual(r1.access_key, "ASIA_OIDC_DYN_2")
                self.assertEqual(r1_cached.access_key, "ASIA_OIDC_DYN_2")
                self.assertEqual(len(web_identity_calls), 2)

                # Account cache & credential cache invalidation on explicit invalidate_cache + delete
                cached_conn = await self.mgr.get_connection_for_account(
                    "ops@tesserak.io", "222233334444", org_id="org-a"
                )
                self.assertIsNotNone(cached_conn)
                self.assertEqual(cached_conn.orgId, "org-a")

                self.mgr.invalidate_cache(oidc_conn.accessKey)
                r2 = self.mgr.resolve_credentials_sync(oidc_conn)
                self.assertEqual(r2.access_key, "ASIA_OIDC_DYN_3")
                self.assertEqual(len(web_identity_calls), 3)

                # Explicit env token override takes precedence over dynamic minting
                with patch.dict(os.environ, {"TESSERAK_OIDC_TOKEN": "override.inline.jwt"}):
                    r_override = self.mgr.resolve_credentials_sync(oidc_conn)
                    self.assertEqual(r_override.access_key, "ASIA_OIDC_DYN_4")
                    self.assertEqual(web_identity_calls[-1]["WebIdentityToken"], "override.inline.jwt")

                deleted = await self.mgr.delete_connection(oidc_conn.id, org_id="org-a")
                self.assertTrue(deleted)
                self.assertIsNone(
                    await self.mgr.get_connection_for_account("ops@tesserak.io", "222233334444", org_id="org-a")
                )

                # Neither override nor orgId + accountId fails clearly
                ok_bad, msg_bad, acct_bad = await self.mgr.test_connection(
                    connections.ConnectionBase(
                        authMethod="oidc_role",
                        accountName="No Org OIDC",
                        roleArn="arn:aws:iam::222233334444:role/NoOrgRole",
                    )
                )
                self.assertFalse(ok_bad)
                self.assertIn("OIDC", msg_bad)
                self.assertIsNone(acct_bad)
        finally:
            aws_oidc.clear_oidc_key_cache()

    async def test_phase5_oidc_discovery_endpoints_bundle_and_onboarding_config(self):
        from fastapi import FastAPI, HTTPException
        from fastapi.testclient import TestClient
        import jwt
        import auth
        import aws_oidc
        import main as backend_main
        import org_context
        from db import OrgMembershipRecord

        aws_oidc.clear_oidc_key_cache()
        seen_web_tokens = []

        def fake_boto(service, **kwargs):
            c = MagicMock()
            if service == "sts" and "aws_access_key_id" not in kwargs:
                def _assume_web_id(**wi_kwargs):
                    seen_web_tokens.append(wi_kwargs["WebIdentityToken"])
                    return {
                        "Credentials": {
                            "AccessKeyId": "ASIA_P5_EP",
                            "SecretAccessKey": "SEC_P5_EP",
                            "SessionToken": "TOK_P5_EP",
                            "Expiration": datetime.now(timezone.utc) + timedelta(seconds=3600),
                        },
                        "AssumedRoleUser": {
                            "Arn": "arn:aws:sts::123456789012:assumed-role/TesserakRole-p5id1234/s"
                        },
                    }

                c.assume_role_with_web_identity.side_effect = _assume_web_id
                return c
            if service == "sts":
                c.get_caller_identity.return_value = {"Account": "123456789012"}
                return c
            if service == "iam":
                c.get_role.side_effect = RuntimeError("NoSuchEntity")
                return c
            return c

        app = FastAPI()
        app.include_router(org_context.router)
        app.include_router(backend_main.app.router)
        client = TestClient(app)

        with self.db_mgr.session_scope() as session:
            session.add(
                OrganizationRecord(
                    id="org-p5",
                    slug="org-p5",
                    name="Org P5",
                    account_type="organization",
                    dek_enc=self.db_mgr.generate_wrapped_dek(),
                    created_by="owner@p5.io",
                )
            )
            session.add(OrgMembershipRecord(org_id="org-p5", user_email="owner@p5.io", base_role="owner"))
            session.add(OrgMembershipRecord(org_id="org-p5", user_email="viewer@p5.io", base_role="viewer"))

        owner_hdr = {"X-User-Email": "owner@p5.io", "X-Org-Id": "org-p5"}
        viewer_hdr = {"X-User-Email": "viewer@p5.io", "X-Org-Id": "org-p5"}
        outsider_hdr = {"X-User-Email": "outsider@other.io", "X-Org-Id": "org-p5"}

        # First verify .well-known routes stay publicly unauthenticated even if auth dependency rejects requests
        async def _reject_unauth(request):
            raise HTTPException(status_code=401, detail="Authentication required")

        try:
            with patch.object(org_context, "get_db", return_value=self.db_mgr), \
                 patch.object(backend_main, "get_db", return_value=self.db_mgr), \
                 patch.object(backend_main, "connection_manager", self.mgr), \
                 patch.dict(
                     os.environ,
                     {
                         "TESSERAK_OIDC_ISSUER_URL": "https://auth.tesserak.example.com/",
                         "AWS_WEB_IDENTITY_TOKEN_FILE": "",
                         "TESSERAK_OIDC_TOKEN_FILE": "",
                         "TESSERAK_OIDC_TOKEN": "",
                     },
                 ):
                with patch.object(auth, "_require_auth_dependency", _reject_unauth):
                    # Protected endpoint is blocked without auth
                    self.assertEqual(client.get("/api/connections/oidc-bundle").status_code, 401)
                    # Discovery routes remain public
                    for path in ("/.well-known/openid-configuration", "/api/aws/oidc/.well-known/openid-configuration"):
                        res = client.get(path)
                        self.assertEqual(res.status_code, 200, res.text)
                        body = res.json()
                        self.assertEqual(body["issuer"], "https://auth.tesserak.example.com")
                        self.assertEqual(body["jwks_uri"], "https://auth.tesserak.example.com/.well-known/jwks.json")
                        self.assertIn("RS256", body["id_token_signing_alg_values_supported"])
                        self.assertEqual(res.headers.get("cache-control"), "public, max-age=300")

                    for path in ("/.well-known/jwks.json", "/api/aws/oidc/.well-known/jwks.json"):
                        res = client.get(path)
                        self.assertEqual(res.status_code, 200, res.text)
                        self.assertEqual(len(res.json()["keys"]), 1)
                        self.assertEqual(res.headers.get("cache-control"), "public, max-age=300")

                with patch.object(auth, "_require_auth_dependency", None), patch("boto3.client", side_effect=fake_boto):
                    jwks_doc = client.get("/.well-known/jwks.json").json()

                    # onboarding-config exposes HTTPS OIDC fields
                    cfg_res = client.get("/api/connections/onboarding-config", headers=owner_hdr)
                    self.assertEqual(cfg_res.status_code, 200, cfg_res.text)
                    cfg = cfg_res.json()
                    self.assertEqual(cfg["oidcIssuerUrl"], "https://auth.tesserak.example.com")
                    self.assertTrue(cfg["oidcReady"])
                    self.assertFalse(cfg["oidcLocalhostWarning"])
                    self.assertEqual(cfg["oidcSubjectTemplate"], "org:<orgId>:aws:<accountId>")
                    self.assertEqual(cfg["orgId"], "org-p5")

                    # oidc-bundle allows viewer/owner (connectors:read) and denies outsider
                    self.assertEqual(client.get("/api/connections/oidc-bundle", headers=outsider_hdr).status_code, 403)
                    bundle_res = client.get("/api/connections/oidc-bundle", headers=viewer_hdr)
                    self.assertEqual(bundle_res.status_code, 200, bundle_res.text)
                    bundle = bundle_res.json()
                    self.assertEqual(bundle["issuerUrl"], "https://auth.tesserak.example.com")
                    self.assertEqual(bundle["openidConfiguration"]["jwks_uri"], "https://auth.tesserak.example.com/.well-known/jwks.json")
                    self.assertEqual(bundle["jwks"], jwks_doc)

                    # Localhost fallback sets oidcReady=False and oidcLocalhostWarning=True
                    with patch.dict(os.environ, {"TESSERAK_OIDC_ISSUER_URL": "", "FRONTEND_URL": ""}):
                        local_cfg = client.get("/api/connections/onboarding-config", headers=owner_hdr).json()
                        self.assertEqual(local_cfg["oidcIssuerUrl"], "http://localhost:8000")
                        self.assertFalse(local_cfg["oidcReady"])
                        self.assertTrue(local_cfg["oidcLocalhostWarning"])

                    # End-to-end test + create + status with oidc_role minting a token verified against /.well-known/jwks.json
                    test_res = client.post(
                        "/api/connections/test",
                        headers=owner_hdr,
                        json={
                            "authMethod": "oidc_role",
                            "accountName": "OIDC Prod",
                            "region": "us-east-1",
                            "roleArn": "arn:aws:iam::123456789012:role/TesserakRole-p5id1234",
                            "permissionTier": "ReadOnlyAudit",
                        },
                    )
                    self.assertEqual(test_res.status_code, 200, test_res.text)
                    self.assertEqual(test_res.json()["accountId"], "123456789012")
                    self.assertEqual(len(seen_web_tokens), 1)
                    public_key = jwt.PyJWK.from_dict(jwks_doc["keys"][0]).key
                    verified = jwt.decode(
                        seen_web_tokens[0],
                        public_key,
                        algorithms=["RS256"],
                        audience="sts.amazonaws.com",
                        issuer="https://auth.tesserak.example.com",
                    )
                    self.assertEqual(verified["sub"], "org:org-p5:aws:123456789012")

                    create_res = client.post(
                        "/api/connections",
                        headers=owner_hdr,
                        json={
                            "authMethod": "oidc_role",
                            "accountName": "OIDC Prod",
                            "region": "us-east-1",
                            "roleArn": "arn:aws:iam::123456789012:role/TesserakRole-p5id1234",
                            "permissionTier": "ReadOnlyAudit",
                        },
                    )
                    self.assertEqual(create_res.status_code, 200, create_res.text)
                    created_body = create_res.json()
                    self.assertEqual(created_body["authMethod"], "oidc_role")
                    self.assertEqual(created_body["orgId"], "org-p5")
                    self.assertFalse(created_body["hasExternalId"])

                    status_res = client.get("/api/connections/status", headers=viewer_hdr)
                    self.assertEqual(status_res.status_code, 200, status_res.text)
                    self.assertEqual(status_res.json()[0]["status"], "connected")
                    self.assertEqual(status_res.json()[0]["authMethod"], "oidc_role")
        finally:
            aws_oidc.clear_oidc_key_cache()

    async def test_phase5_oidc_readiness_edge_cases_and_corrupted_key_recovery(self):
        import jwt
        import aws_oidc
        from db import SettingRecord

        aws_oidc.clear_oidc_key_cache()
        try:
            # Strict issuer readiness checks: reject loopback CIDR/IPv6, link-local, userinfo, query, fragment, .local, http
            for bad_issuer in (
                "",
                "http://id.example.com",
                "https://localhost",
                "https://127.0.0.1",
                "https://127.0.0.2",
                "https://[::1]",
                "https://0.0.0.0",
                "https://169.254.169.254",
                "https://tesserak.local",
                "https://sub.localhost",
                "https://user@id.example.com",
                "https://id.example.com?foo=bar",
                "https://id.example.com#frag",
            ):
                self.assertFalse(aws_oidc.is_oidc_ready(bad_issuer), f"Expected False for {bad_issuer!r}")
                self.assertTrue(aws_oidc.get_oidc_localhost_warning(bad_issuer))

            for good_issuer in (
                "https://id.example.com",
                "https://id.example.com/",
                "https://id.example.com/tenant/oidc",
            ):
                self.assertTrue(aws_oidc.is_oidc_ready(good_issuer), f"Expected True for {good_issuer!r}")
                self.assertFalse(aws_oidc.get_oidc_localhost_warning(good_issuer))

            # Corrupted encrypted value in SettingRecord recovers automatically by regenerating an RSA-2048 key
            with self.db_mgr.session_scope() as session:
                session.merge(
                    SettingRecord(
                        key=aws_oidc.OIDC_KEY_SETTING_KEY,
                        value="not-a-valid-fernet-or-pem-blob",
                    )
                )
            aws_oidc.clear_oidc_key_cache()
            jwks = aws_oidc.get_jwks_document(db=self.db_mgr)
            self.assertEqual(len(jwks["keys"]), 1)
            token = aws_oidc.mint_aws_web_identity_token(
                "org-recover",
                "123456789012",
                db=self.db_mgr,
                issuer_url="https://id.example.com/",
            )
            pub_key = jwt.PyJWK.from_dict(jwks["keys"][0]).key
            claims = jwt.decode(
                token,
                pub_key,
                algorithms=["RS256"],
                audience="sts.amazonaws.com",
                issuer="https://id.example.com",
            )
            self.assertEqual(claims["sub"], "org:org-recover:aws:123456789012")
        finally:
            aws_oidc.clear_oidc_key_cache()

    async def test_phase5_oidc_patch_method_switching_and_org_id_propagation(self):
        import jwt
        import aws_oidc
        from unittest.mock import AsyncMock

        aws_oidc.clear_oidc_key_cache()
        with self.db_mgr.session_scope() as session:
            session.add(
                OrganizationRecord(
                    id="org-switch",
                    slug="org-switch",
                    name="Org Switch",
                    account_type="organization",
                    dek_enc=self.db_mgr.generate_wrapped_dek(),
                    created_by="ops@tesserak.io",
                )
            )
        assume_role_calls = []
        web_identity_calls = []

        def fake_boto(service, **kwargs):
            c = MagicMock()
            if service == "sts" and "aws_access_key_id" not in kwargs:
                def _assume_role(**ar_kwargs):
                    assume_role_calls.append(ar_kwargs)
                    return {
                        "Credentials": {
                            "AccessKeyId": f"ASIA_AR_{len(assume_role_calls)}",
                            "SecretAccessKey": "SEC_AR",
                            "SessionToken": "TOK_AR",
                            "Expiration": datetime.now(timezone.utc) + timedelta(seconds=3600),
                        },
                        "AssumedRoleUser": {"Arn": "arn:aws:sts::333344445555:assumed-role/TesserakRole-sw1234/s"},
                    }

                def _assume_web_id(**wi_kwargs):
                    web_identity_calls.append(wi_kwargs)
                    return {
                        "Credentials": {
                            "AccessKeyId": f"ASIA_WI_{len(web_identity_calls)}",
                            "SecretAccessKey": "SEC_WI",
                            "SessionToken": "TOK_WI",
                            "Expiration": datetime.now(timezone.utc) + timedelta(seconds=3600),
                        },
                        "AssumedRoleUser": {"Arn": "arn:aws:sts::333344445555:assumed-role/TesserakRole-sw1234/s"},
                    }

                c.assume_role.side_effect = _assume_role
                c.assume_role_with_web_identity.side_effect = _assume_web_id
                return c
            if service == "sts":
                c.get_caller_identity.return_value = {"Account": "333344445555"}
                return c
            if service == "iam":
                c.get_role.side_effect = RuntimeError("NoSuchEntity")
                return c
            return c

        try:
            with patch.dict(
                os.environ,
                {
                    "AWS_WEB_IDENTITY_TOKEN_FILE": "",
                    "TESSERAK_OIDC_TOKEN_FILE": "",
                    "TESSERAK_OIDC_TOKEN": "",
                    "TESSERAK_OIDC_ISSUER_URL": "https://id.tesserak.example.com",
                },
            ), patch("boto3.client", side_effect=fake_boto):
                created = await self.mgr.create_connection(
                    connections.ConnectionBase(
                        authMethod="iam_role",
                        accountName="Switchable Role",
                        region="us-east-1",
                        roleArn="arn:aws:iam::333344445555:role/TesserakRole-sw1234",
                        externalId="ext-initial-1",
                        permissionTier="ReadOnlyAudit",
                    ),
                    "ops@tesserak.io",
                    org_id="org-switch",
                )
                self.assertEqual(created.authMethod, "iam_role")
                self.assertTrue(created.to_public().hasExternalId)

                # Switch iam_role -> oidc_role via update_connection
                switched_oidc = await self.mgr.update_connection(
                    created.id,
                    {"authMethod": "oidc_role"},
                    org_id="org-switch",
                )
                self.assertIsNotNone(switched_oidc)
                self.assertEqual(switched_oidc.authMethod, "oidc_role")
                self.assertIsNone(switched_oidc.externalId)
                self.assertFalse(switched_oidc.to_public().hasExternalId)
                self.assertTrue(switched_oidc.accessKey.startswith("oidc:"))
                self.assertEqual(len(web_identity_calls), 1)

                jwks = aws_oidc.get_jwks_document(db=self.db_mgr)
                pub_key = jwt.PyJWK.from_dict(jwks["keys"][0]).key
                claims = jwt.decode(
                    web_identity_calls[0]["WebIdentityToken"],
                    pub_key,
                    algorithms=["RS256"],
                    audience="sts.amazonaws.com",
                    issuer="https://id.tesserak.example.com",
                )
                self.assertEqual(claims["sub"], "org:org-switch:aws:333344445555")

                # Verify get_valid_connection & get_connection_for_account attach orgId even if a row/mock lacked it
                no_org_conn = switched_oidc.model_copy(update={"orgId": None})
                with patch.object(self.mgr, "list_connections", new=AsyncMock(return_value=[no_org_conn])):
                    valid_conn = await self.mgr.get_valid_connection("ops@tesserak.io", org_id="org-switch")
                    self.assertIsNotNone(valid_conn)
                    self.assertEqual(valid_conn.orgId, "org-switch")
                    resolved_from_valid = connections.resolve_connection_credentials_sync(valid_conn)
                    self.assertEqual(resolved_from_valid.auth_method, "oidc_role")

                    acct_conn = await self.mgr.get_connection_for_account(
                        "ops@tesserak.io",
                        account_id="333344445555",
                        org_id="org-switch",
                    )
                    self.assertIsNotNone(acct_conn)
                    self.assertEqual(acct_conn.orgId, "org-switch")

                # Switch back oidc_role -> iam_role via update_connection
                switched_back = await self.mgr.update_connection(
                    created.id,
                    {"authMethod": "iam_role", "externalId": "ext-restored-2"},
                    org_id="org-switch",
                )
                self.assertIsNotNone(switched_back)
                self.assertEqual(switched_back.authMethod, "iam_role")
                self.assertEqual(switched_back.externalId, "ext-restored-2")
                self.assertTrue(switched_back.accessKey.startswith("role:"))
                self.assertEqual(assume_role_calls[-1]["ExternalId"], "ext-restored-2")
        finally:
            aws_oidc.clear_oidc_key_cache()


class Phase6HostGatingAndPortabilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._dev_auth_patch = patch.dict(os.environ, {"TESSERAK_ALLOW_DEV_HEADER_AUTH": "true"})
        self._dev_auth_patch.start()
        self.addCleanup(self._dev_auth_patch.stop)
        self.tmp = tempfile.TemporaryDirectory()
        db_path = os.path.join(self.tmp.name, "phase6.db")
        self.db_mgr = DatabaseManager(database_url=f"sqlite:///{db_path}")
        self.db_mgr.init_schema()
        self.mgr = connections.ConnectionManager(db=self.db_mgr)
        connections._clear_boto_pool_for_tests()

    async def asyncTearDown(self):
        connections._clear_boto_pool_for_tests()
        self.db_mgr.engine.dispose()
        self.tmp.cleanup()

    async def test_host_role_fail_closed_gating_across_validation_crud_and_resolution(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import auth
        import main as backend_main
        import org_context
        from cryptography.fernet import Fernet
        from db import OrgMembershipRecord, OrganizationRecord

        app = FastAPI()
        app.include_router(org_context.router)
        app.include_router(backend_main.app.router)
        client = TestClient(app)

        with self.db_mgr.session_scope() as session:
            session.add(
                OrganizationRecord(
                    id="org-p6",
                    slug="org-p6",
                    name="Org P6",
                    account_type="organization",
                    dek_enc=self.db_mgr.encrypt_str(Fernet.generate_key().decode("ascii")),
                    created_by="owner@p6.io",
                )
            )
            session.add(
                OrgMembershipRecord(
                    org_id="org-p6",
                    user_email="owner@p6.io",
                    base_role="owner",
                )
            )

        fake_frozen = SimpleNamespace(access_key="ASIA_HOST_P6", secret_key="SEC_HOST_P6", token="TOK_HOST_P6")
        fake_raw = MagicMock()
        fake_raw.get_frozen_credentials.return_value = fake_frozen
        fake_raw._expiry_time = datetime.now(timezone.utc) + timedelta(seconds=3600)
        fake_session = MagicMock()
        fake_session.get_credentials.return_value = fake_raw

        def fake_boto(service, **kwargs):
            c = MagicMock()
            if service == "sts":
                # Distinct verified account per connector kind: one connector per AWS account
                # is enforced globally, so the access-key, host and role connectors must not
                # all resolve to the same account.
                bound_ak = kwargs.get("aws_access_key_id")
                account = (
                    "666677778888" if bound_ak == "AKIA_P6_1"
                    else "777788889999" if bound_ak is None
                    else "123456789012"
                )
                c.get_caller_identity.return_value = {"Account": account}
                c.assume_role.return_value = {
                    "Credentials": {
                        "AccessKeyId": "ASIA_ROLE_P6",
                        "SecretAccessKey": "SEC_ROLE_P6",
                        "SessionToken": "TOK_ROLE_P6",
                        "Expiration": datetime.now(timezone.utc) + timedelta(seconds=3600),
                    },
                    "AssumedRoleUser": {
                        "Arn": "arn:aws:sts::123456789012:assumed-role/TesserakRole-p6/sess"
                    },
                }
            return c

        hdr = {"X-User-Email": "owner@p6.io", "X-Org-Id": "org-p6"}

        with patch.object(org_context, "get_db", return_value=self.db_mgr), \
             patch.object(backend_main, "get_db", return_value=self.db_mgr), \
             patch.object(backend_main, "connection_manager", self.mgr), \
             patch.object(auth, "_require_auth_dependency", None), \
             patch("boto3.client", side_effect=fake_boto), \
             patch("boto3.Session", return_value=fake_session):
            # 1. Default / false -> host_role fails closed everywhere
            with patch.dict(os.environ, {"TESSERAK_ENABLE_HOST_ROLE": "false"}):
                self.assertFalse(connections.is_host_role_enabled())
                ok, msg, acct = await self.mgr.test_connection(
                    connections.ConnectionBase(authMethod="host_role", accountName="Host Blocked"),
                    org_id="org-p6",
                )
                self.assertFalse(ok)
                self.assertIsNone(acct)
                self.assertIn("TESSERAK_ENABLE_HOST_ROLE", msg)

                with self.assertRaises(ValueError):
                    await self.mgr.create_connection(
                        connections.ConnectionBase(authMethod="host_role", accountName="Host Blocked"),
                        "owner@p6.io",
                        org_id="org-p6",
                    )

                with self.assertRaises(ValueError):
                    await self.mgr.resolve_credentials(
                        connections.Connection(
                            id="h-disabled",
                            authMethod="host_role",
                            accessKey="host:123456789012",
                            secretKey="",
                            accountName="Host Disabled",
                            accountId="123456789012",
                            status="connected",
                            createdAt="t",
                            createdBy="owner@p6.io",
                            lastUpdated="t",
                        )
                    )

                self.assertEqual(
                    client.post(
                        "/api/connections/test",
                        headers=hdr,
                        json={"authMethod": "host_role", "accountName": "Host Blocked"},
                    ).status_code,
                    400,
                )
                self.assertEqual(
                    client.post(
                        "/api/connections",
                        headers=hdr,
                        json={"authMethod": "host_role", "accountName": "Host Blocked"},
                    ).status_code,
                    400,
                )

                # Switching an access_key connector -> host_role with validate=False also blocked
                ak_conn = await self.mgr.create_connection(
                    connections.ConnectionBase(
                        authMethod="access_key",
                        accessKey="AKIA_P6_1",
                        secretKey="SEC_P6_1",
                        accountName="Key P6",
                    ),
                    "owner@p6.io",
                    org_id="org-p6",
                )
                with self.assertRaises(ValueError):
                    await self.mgr.update_connection(
                        ak_conn.id,
                        {"authMethod": "host_role"},
                        org_id="org-p6",
                        validate=False,
                    )

            # 2. Opt-in -> host_role creates & resolves; toggling back to false immediately invalidates use
            with patch.dict(os.environ, {"TESSERAK_ENABLE_HOST_ROLE": "true"}):
                self.assertTrue(connections.is_host_role_enabled())
                host_conn = await self.mgr.create_connection(
                    connections.ConnectionBase(authMethod="host_role", accountName="Host OptIn"),
                    "owner@p6.io",
                    org_id="org-p6",
                )
                res_ok = self.mgr.resolve_credentials_sync(host_conn)
                self.assertEqual(res_ok.access_key, "ASIA_HOST_P6")

            with patch.dict(os.environ, {"TESSERAK_ENABLE_HOST_ROLE": "false"}):
                # Even though host_conn was resolved/cached above, disabling host_role immediately fails closed
                with self.assertRaises(ValueError):
                    self.mgr.resolve_credentials_sync(host_conn)
                status_res = client.get("/api/connections/status", headers=hdr)
                self.assertEqual(status_res.status_code, 200)
                by_id = {x["id"]: x for x in status_res.json()}
                self.assertEqual(by_id[host_conn.id]["status"], "disconnected")
                self.assertIn("TESSERAK_ENABLE_HOST_ROLE", by_id[host_conn.id]["message"])

                # Admin CAN migrate away from host_role -> iam_role while host_role is disabled
                patch_res = client.patch(
                    f"/api/connections/{host_conn.id}",
                    headers=hdr,
                    json={
                        "authMethod": "iam_role",
                        "roleArn": "arn:aws:iam::123456789012:role/TesserakRole-p6",
                        "externalId": "ext-p6-1",
                    },
                )
                self.assertEqual(patch_res.status_code, 200, patch_res.text)
                self.assertEqual(patch_res.json()["authMethod"], "iam_role")

    def test_org_portability_multi_method_aws_connectors_and_secrets(self):
        from cryptography.fernet import Fernet
        import org_portability
        from db import AwsConnectionRecord, OrgMembershipRecord, OrganizationRecord

        src_db = self.db_mgr
        dst_db = DatabaseManager(database_url=f"sqlite:///{os.path.join(self.tmp.name, 'dst_p6.db')}")
        # The redacted bundle carries the same AWS accounts as the secret bundle. Importing it
        # into the same dst_db would now trip the global one-connector-per-account rule (the
        # accounts are already connected by imp_sec) and skip every connector, so it goes into
        # its own fresh DB to keep the redaction assertions independent of import order.
        dst_red_db = DatabaseManager(database_url=f"sqlite:///{os.path.join(self.tmp.name, 'dst_red_p6.db')}")
        try:
            with patch.dict(os.environ, {"TESSERAK_SESSION_SECRET": "src-master-secret-p6"}):
                raw_dek = Fernet.generate_key().decode("ascii")
                org_fernet = Fernet(raw_dek.encode("ascii"))

                def _enc_src(val: str) -> str:
                    return f"enc:v2:{org_fernet.encrypt(val.encode('utf-8')).decode('ascii')}"

                src_org_id = "org-src-p6"
                with src_db.session_scope() as s:
                    s.add(
                        OrganizationRecord(
                            id=src_org_id,
                            slug="src-p6",
                            name="Source P6",
                            account_type="organization",
                            dek_enc=src_db.encrypt_str(raw_dek),
                            created_by="owner@p6.io",
                        )
                    )
                    s.add(OrgMembershipRecord(org_id=src_org_id, user_email="owner@p6.io", base_role="owner"))
                    s.add(
                        AwsConnectionRecord(
                            id="conn-ak",
                            org_id=src_org_id,
                            user_email="owner@p6.io",
                            account_name="Key Account",
                            auth_method="access_key",
                            access_key="AKIA_SRC_P6",
                            secret_key_enc=_enc_src("SEC_KEY_SRC_P6"),
                            account_id="111122223333",
                            region="us-east-1",
                            type="aws",
                            status="connected",
                            created_at="2026-12-06T00:00:00Z",
                            last_updated="2026-12-06T00:00:00Z",
                        )
                    )
                    s.add(
                        AwsConnectionRecord(
                            id="conn-role-ext",
                            org_id=src_org_id,
                            user_email="owner@p6.io",
                            account_name="IAM Role Ext",
                            auth_method="iam_role",
                            access_key=connections.build_synthetic_access_key(
                                "iam_role",
                                account_id="222233334444",
                                role_arn="arn:aws:iam::222233334444:role/TesserakRole-p6a",
                            ),
                            secret_key_enc="",
                            role_arn="arn:aws:iam::222233334444:role/TesserakRole-p6a",
                            external_id_enc=_enc_src("ext-secret-p6"),
                            account_id="222233334444",
                            cluster_role_arn="arn:aws:iam::222233334444:role/TesserakEKSClusterRole-p6a",
                            node_role_arn="arn:aws:iam::222233334444:role/TesserakEKSNodeGroupRole-p6a",
                            permission_tier="FullManagement",
                            region="us-west-2",
                            type="aws",
                            status="connected",
                            created_at="2026-12-06T00:01:00Z",
                            last_updated="2026-12-06T00:01:00Z",
                        )
                    )
                    s.add(
                        AwsConnectionRecord(
                            id="conn-role-noext",
                            org_id=src_org_id,
                            user_email="owner@p6.io",
                            account_name="IAM Role NoExt",
                            auth_method="iam_role",
                            access_key=connections.build_synthetic_access_key(
                                "iam_role",
                                account_id="333344445555",
                                role_arn="arn:aws:iam::333344445555:role/OpenRole",
                            ),
                            secret_key_enc="",
                            role_arn="arn:aws:iam::333344445555:role/OpenRole",
                            external_id_enc=None,
                            account_id="333344445555",
                            permission_tier="ReadOnlyAudit",
                            region="eu-west-1",
                            type="aws",
                            status="connected",
                            created_at="2026-12-06T00:02:00Z",
                            last_updated="2026-12-06T00:02:00Z",
                        )
                    )
                    s.add(
                        AwsConnectionRecord(
                            id="conn-oidc",
                            org_id=src_org_id,
                            user_email="owner@p6.io",
                            account_name="OIDC Role",
                            auth_method="oidc_role",
                            access_key=connections.build_synthetic_access_key(
                                "oidc_role",
                                account_id="444455556666",
                                role_arn="arn:aws:iam::444455556666:role/TesserakRole-oidc",
                            ),
                            secret_key_enc="",
                            role_arn="arn:aws:iam::444455556666:role/TesserakRole-oidc",
                            account_id="444455556666",
                            permission_tier="EksAndNetworking",
                            region="us-east-1",
                            type="aws",
                            status="connected",
                            created_at="2026-12-06T00:03:00Z",
                            last_updated="2026-12-06T00:03:00Z",
                        )
                    )
                    s.add(
                        AwsConnectionRecord(
                            id="conn-host",
                            org_id=src_org_id,
                            user_email="owner@p6.io",
                            account_name="Host Role",
                            auth_method="host_role",
                            access_key="host:555566667777",
                            secret_key_enc="",
                            account_id="555566667777",
                            region="us-east-1",
                            type="aws",
                            status="connected",
                            created_at="2026-12-06T00:04:00Z",
                            last_updated="2026-12-06T00:04:00Z",
                        )
                    )

                sec_bundle = org_portability.export_org_bundle(
                    src_org_id,
                    "owner@p6.io",
                    include_secrets=True,
                    passphrase="p6-bundle-password",
                    db=src_db,
                )
                red_bundle = org_portability.export_org_bundle(
                    src_org_id,
                    "owner@p6.io",
                    include_secrets=False,
                    db=src_db,
                )

                sec_by_name = {c["accountName"]: c for c in sec_bundle["data"]["awsConnections"]}
                self.assertEqual(sec_by_name["IAM Role Ext"]["authMethod"], "iam_role")
                self.assertTrue(sec_by_name["IAM Role Ext"]["externalId"].startswith("bundle:v1:"))
                self.assertEqual(sec_by_name["IAM Role Ext"]["secretKey"], "")
                self.assertEqual(
                    sec_by_name["IAM Role Ext"]["clusterRoleArn"],
                    "arn:aws:iam::222233334444:role/TesserakEKSClusterRole-p6a",
                )
                self.assertNotIn("ext-secret-p6", json.dumps(sec_bundle))
                self.assertNotIn("SEC_KEY_SRC_P6", json.dumps(sec_bundle))

                red_by_name = {c["accountName"]: c for c in red_bundle["data"]["awsConnections"]}
                self.assertEqual(red_by_name["Key Account"]["secretKey"], "[REDACTED]")
                self.assertEqual(red_by_name["IAM Role Ext"]["externalId"], "[REDACTED]")
                self.assertEqual(red_by_name["IAM Role Ext"]["secretKey"], "")
                self.assertIsNone(red_by_name["IAM Role NoExt"]["externalId"])

            # Import into destination DB with different master secret
            with patch.dict(
                os.environ,
                {"TESSERAK_SESSION_SECRET": "dst-master-secret-p6", "TESSERAK_ENABLE_HOST_ROLE": "false"},
            ):
                dst_db.init_schema()
                # Wrong passphrase aborts cleanly without partial writes
                from fastapi import HTTPException
                with self.assertRaises(HTTPException) as bad_ctx:
                    org_portability.import_org_bundle(
                        sec_bundle,
                        passphrase="wrong-password",
                        owner_email="dst@p6.io",
                        db=dst_db,
                    )
                self.assertEqual(bad_ctx.exception.status_code, 400)

                imp_sec = org_portability.import_org_bundle(
                    sec_bundle,
                    passphrase="p6-bundle-password",
                    owner_email="dst@p6.io",
                    db=dst_db,
                )
                new_org_id = imp_sec["organization"]["id"]
                self.assertNotEqual(new_org_id, src_org_id)

                with dst_db.session_scope() as s:
                    rows = {
                        r.account_name: r
                        for r in s.query(AwsConnectionRecord).filter_by(org_id=new_org_id).all()
                    }
                    self.assertEqual(rows["Key Account"].status, "connected")
                    self.assertEqual(
                        dst_db.decrypt_org_str(new_org_id, rows["Key Account"].secret_key_enc),
                        "SEC_KEY_SRC_P6",
                    )
                    self.assertEqual(rows["IAM Role Ext"].status, "connected")
                    self.assertEqual(rows["IAM Role Ext"].auth_method, "iam_role")
                    self.assertEqual(
                        dst_db.decrypt_org_str(new_org_id, rows["IAM Role Ext"].external_id_enc),
                        "ext-secret-p6",
                    )
                    self.assertEqual(
                        rows["IAM Role Ext"].cluster_role_arn,
                        "arn:aws:iam::222233334444:role/TesserakEKSClusterRole-p6a",
                    )
                    self.assertEqual(rows["IAM Role Ext"].permission_tier, "FullManagement")
                    self.assertEqual(rows["IAM Role NoExt"].status, "connected")
                    # OIDC imported into a new org_id must require re-trust/re-verification
                    self.assertEqual(rows["OIDC Role"].status, "needs_credentials")
                    self.assertEqual(rows["OIDC Role"].permission_tier, "EksAndNetworking")
                    # host_role disabled on target -> needs_credentials
                    self.assertEqual(rows["Host Role"].status, "needs_credentials")

                # Redacted bundle import sets needs_credentials for Key Account & IAM Role Ext (redacted externalId), keeps NoExt connected
                dst_red_db.init_schema()
                imp_red = org_portability.import_org_bundle(
                    red_bundle,
                    owner_email="dst@p6.io",
                    target_slug="dst-redacted-p6",
                    db=dst_red_db,
                )
                red_org_id = imp_red["organization"]["id"]
                with dst_red_db.session_scope() as s:
                    rows_r = {
                        r.account_name: r
                        for r in s.query(AwsConnectionRecord).filter_by(org_id=red_org_id).all()
                    }
                    self.assertEqual(rows_r["Key Account"].status, "needs_credentials")
                    self.assertEqual(rows_r["IAM Role Ext"].status, "needs_credentials")
                    self.assertIsNone(rows_r["IAM Role Ext"].external_id_enc)
                    self.assertEqual(rows_r["IAM Role NoExt"].status, "connected")
                    self.assertEqual(rows_r["OIDC Role"].status, "needs_credentials")
                    self.assertEqual(rows_r["Host Role"].status, "needs_credentials")

                # Unsupported authMethod -> 422
                bad_bundle = json.loads(json.dumps(red_bundle))
                bad_bundle["data"]["awsConnections"][0]["authMethod"] = "session_token"
                with self.assertRaises(HTTPException) as bad_m:
                    org_portability.import_org_bundle(bad_bundle, owner_email="dst@p6.io", db=dst_db)
                self.assertEqual(bad_m.exception.status_code, 422)
        finally:
            dst_db.engine.dispose()
            dst_red_db.engine.dispose()

    async def test_cwe287_fail_closed_auth_and_database_url_required(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import auth
        import main as backend_main
        import org_context
        from db import OrgMembershipRecord, OrganizationRecord

        # 1. Missing DATABASE_URL fails fast instead of falling back to hardcoded password
        with patch.dict(os.environ, {"DATABASE_URL": ""}):
            with self.assertRaises(RuntimeError) as db_err:
                DatabaseManager()
            self.assertIn("DATABASE_URL", str(db_err.exception))

        # 2. Fail-closed header auth when TESSERAK_ALLOW_DEV_HEADER_AUTH is unset or false
        app = FastAPI()
        app.include_router(org_context.router)
        app.include_router(backend_main.app.router)
        client = TestClient(app)

        with self.db_mgr.session_scope() as session:
            session.add(
                OrganizationRecord(
                    id="org-cwe287",
                    slug="org-cwe287",
                    name="Org CWE287",
                    account_type="organization",
                    dek_enc=self.db_mgr.generate_wrapped_dek(),
                    created_by="victim@cwe287.io",
                )
            )
            session.add(
                OrgMembershipRecord(
                    org_id="org-cwe287",
                    user_email="victim@cwe287.io",
                    base_role="owner",
                )
            )
            session.add(
                OrgMembershipRecord(
                    org_id="org-cwe287",
                    user_email="attacker@cwe287.io",
                    base_role="viewer",
                )
            )

        with patch.object(org_context, "get_db", return_value=self.db_mgr), \
             patch.object(backend_main, "get_db", return_value=self.db_mgr), \
             patch.object(backend_main, "connection_manager", self.mgr), \
             patch.object(auth, "_require_auth_dependency", None), \
             patch.dict(os.environ, {"TESSERAK_ALLOW_DEV_HEADER_AUTH": "false"}):
            self.assertFalse(auth.is_dev_header_auth_enabled())
            # Bare X-User-Email header without token fails closed with 401
            self.assertEqual(
                client.get("/api/orgs", headers={"X-User-Email": "victim@cwe287.io"}).status_code,
                401,
            )
            self.assertEqual(
                client.get(
                    "/api/connections",
                    headers={"X-User-Email": "victim@cwe287.io", "X-Org-Id": "org-cwe287"},
                ).status_code,
                401,
            )

            # Signed tesserak.* session token succeeds and ignores spoofed X-User-Email
            attacker_tok = auth.issue_email_session_token(
                {"email": "attacker@cwe287.io", "accountType": "organization", "organization": "Org CWE287"},
                db=self.db_mgr,
            )
            with patch.object(auth, "get_db", return_value=self.db_mgr):
                orgs_res = client.get(
                    "/api/orgs",
                    headers={
                        "Authorization": f"Bearer {attacker_tok}",
                        "X-User-Email": "victim@cwe287.io",
                    },
                )
                self.assertEqual(orgs_res.status_code, 200, orgs_res.text)
                org_entries = orgs_res.json().get("orgs", [])
                self.assertTrue(org_entries)
                self.assertTrue(
                    any(o.get("id") == "org-cwe287" and o.get("baseRole") == "viewer" for o in org_entries)
                )
                self.assertTrue(all(o.get("baseRole") == "viewer" for o in org_entries))

            # Verified Auth0 JWT missing 'email' claim never falls back to spoofed X-User-Email
            async def _jwt_no_email(_req):
                return {"sub": "auth0|noemail", "exp": int(time.time()) + 300}

            with patch.object(auth, "_require_auth_dependency", _jwt_no_email):
                req_obj = SimpleNamespace(
                    headers={"authorization": "Bearer eyFake.jwt.sig", "x-user-email": "victim@cwe287.io"}
                )
                resolved = await org_context.resolve_caller_email(req_obj)
                self.assertEqual(resolved, "auth0|noemail")

    async def test_batch2_s3_bucket_owner_k8s_path_validation_and_helpers(self):
        from fastapi import HTTPException
        import auth
        import cluster_access as ca
        import main as backend_main
        import resources_service

        # 1. cluster_access._build_k8s_target_url rejects SSRF / path traversal
        self.assertEqual(
            ca._build_k8s_target_url("https://eks.us-east-1.amazonaws.com", "/api/v1/pods", "limit=10"),
            "https://eks.us-east-1.amazonaws.com/api/v1/pods?limit=10",
        )
        for bad_path in ("//evil.com/pods", "/api/../secrets", "/api/v1/@evil", "/api/v1/pods\r\n", "pods"):
            with self.assertRaises(HTTPException):
                ca._build_k8s_target_url("https://eks.us-east-1.amazonaws.com", bad_path)

        # 2. resources_service passes ExpectedBucketOwner when accountId is 12-digit
        s3_mock = MagicMock()
        sess_mock = MagicMock()
        sess_mock.client.return_value = s3_mock
        role_conn = connections.Connection(
            id="s3-owner-1",
            authMethod="iam_role",
            accessKey="role:123456789012:abcd",
            secretKey="",
            accountName="S3 Owner",
            accountId="123456789012",
            roleArn="arn:aws:iam::123456789012:role/TesserakRole-test",
            region="us-east-1",
            status="connected",
            createdAt="t",
            createdBy="ops@tesserak.io",
            lastUpdated="t",
        )
        with patch("resources_service._aws_session", return_value=sess_mock):
            resources_service.execute_aws_provision(
                role_conn,
                {"serviceType": "S3 Bucket", "name": "my-safe-bucket", "encrypted": True, "publicAccess": False},
            )
            self.assertEqual(s3_mock.put_bucket_encryption.call_args.kwargs["ExpectedBucketOwner"], "123456789012")
            self.assertEqual(s3_mock.put_public_access_block.call_args.kwargs["ExpectedBucketOwner"], "123456789012")
            resources_service.execute_aws_reconcile(role_conn, "aws-s3-my-safe-bucket")
            self.assertEqual(s3_mock.put_bucket_encryption.call_args.kwargs["ExpectedBucketOwner"], "123456789012")
            resources_service.execute_aws_delete(role_conn, "aws-s3-my-safe-bucket")
            self.assertEqual(s3_mock.delete_bucket.call_args.kwargs["ExpectedBucketOwner"], "123456789012")

        mismatched_conn = connections.Connection(
            id="s3-owner-mismatch",
            authMethod="iam_role",
            accessKey="role:111111111111:abcd",
            secretKey="",
            accountName="Mismatched Imported Role",
            accountId="111111111111",
            roleArn="arn:aws:iam::222222222222:role/TesserakRole-test",
            region="us-east-1",
            status="connected",
            createdAt="t",
            createdBy="ops@tesserak.io",
            lastUpdated="t",
        )
        s3_mismatch_mock = MagicMock()
        sess_mismatch_mock = MagicMock()
        sess_mismatch_mock.client.return_value = s3_mismatch_mock
        with patch("resources_service._aws_session", return_value=sess_mismatch_mock):
            with self.assertRaises(ValueError):
                resources_service.execute_aws_provision(
                    mismatched_conn,
                    {"serviceType": "S3 Bucket", "name": "mismatch-bucket", "encrypted": True, "publicAccess": False},
                )
            s3_mismatch_mock.create_bucket.assert_not_called()

        # 3. Chart suffix stripper & email validator run linearly and preserve semantics
        self.assertEqual(backend_main._strip_chart_version_suffix("ingress-nginx-4.12.1"), "ingress-nginx")
        self.assertEqual(backend_main._strip_chart_version_suffix("argo-cd"), "argo-cd")
        self.assertTrue(auth._is_valid_email_syntax("ops+dev@sub.tesserak.io"))
        self.assertFalse(auth._is_valid_email_syntax("not-an-email"))
        self.assertFalse(auth._is_valid_email_syntax("bad@domain..com"))


if __name__ == "__main__":
    unittest.main()
