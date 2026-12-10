"""Phase 2 multi-tenant organizations, per-org DEK, isolation, and portability tests."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

import auth
import cluster_access as ca
import cluster_explorer as explorer
import connections
from db import (
    ApprovalRecord,
    AwsConnectionRecord,
    ClusterStateRecord,
    DatabaseManager,
    GuardrailRuleRecord,
    IntegrationRecord,
    OrgAccessPolicyRecord,
    OrgGroupMemberRecord,
    OrgGroupRecord,
    OrgInviteRecord,
    OrgMembershipRecord,
    OrgPolicyBindingRecord,
    OrganizationRecord,
    PendingResourceRecord,
    PipelineRecord,
    UserRecord,
    _slugify_org_label,
    ensure_user_workspace,
)
import main as backend_main
import org_context
import org_portability
import resources_service
from state_manager import StateManager
import tesserak_router
import toolbox_connector as tc


class MultiTenantOrgsTests(unittest.TestCase):
    def setUp(self):
        dev_auth_patch = patch.dict(os.environ, {"TESSERAK_ALLOW_DEV_HEADER_AUTH": "true"})
        dev_auth_patch.start()
        self.addCleanup(dev_auth_patch.stop)
        connections._ACCOUNT_CONN_CACHE.clear()
        resources_service.invalidate_resource_cache()
        backend_main.invalidate_cluster_list_cache()
        ca._FLEET_CACHE.clear()

    def tearDown(self):
        connections._ACCOUNT_CONN_CACHE.clear()
        resources_service.invalidate_resource_cache()
        backend_main.invalidate_cluster_list_cache()
        ca._FLEET_CACHE.clear()

    def test_legacy_sqlite_migration_constraints_backfill_and_idempotency(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = f"{tmp}/legacy_tenant.db"
            raw_engine = create_engine(f"sqlite:///{db_path}")
            with raw_engine.begin() as conn:
                conn.execute(text("""
                    CREATE TABLE app_settings (
                        key VARCHAR(128) PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at DATETIME NOT NULL
                    )
                """))
                conn.execute(text("""
                    CREATE TABLE users (
                        email VARCHAR(255) PRIMARY KEY,
                        password_hash TEXT,
                        first_name VARCHAR(128) NOT NULL DEFAULT '',
                        last_name VARCHAR(128) NOT NULL DEFAULT '',
                        account_type VARCHAR(32) NOT NULL DEFAULT 'individual',
                        organization VARCHAR(255) NOT NULL DEFAULT 'Individual Workspace',
                        auth_provider VARCHAR(32) NOT NULL DEFAULT 'email',
                        mobile_country_code VARCHAR(16) NOT NULL DEFAULT '+1',
                        mobile_number VARCHAR(64) NOT NULL DEFAULT '',
                        avatar_url TEXT,
                        created_at INTEGER NOT NULL,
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
                conn.execute(text("""
                    CREATE TABLE cluster_states (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_email VARCHAR(255) NOT NULL,
                        cluster_name VARCHAR(255) NOT NULL,
                        last_updated VARCHAR(64) NOT NULL,
                        state_json JSON NOT NULL,
                        CONSTRAINT uq_cluster_state_user_cluster UNIQUE (user_email, cluster_name)
                    )
                """))
                conn.execute(text("""
                    CREATE TABLE integrations (
                        id VARCHAR(64) PRIMARY KEY,
                        user_email VARCHAR(255) NOT NULL,
                        name VARCHAR(255) NOT NULL,
                        provider VARCHAR(64) NOT NULL,
                        category VARCHAR(64) NOT NULL,
                        scope VARCHAR(255) NOT NULL DEFAULT '',
                        endpoint VARCHAR(512),
                        credential_hint VARCHAR(255) NOT NULL DEFAULT '',
                        status VARCHAR(32) NOT NULL DEFAULT 'connected',
                        last_checked_at VARCHAR(64) NOT NULL,
                        latency_ms INTEGER NOT NULL DEFAULT 0,
                        managed_by VARCHAR(32) NOT NULL DEFAULT 'tesserak',
                        metadata_json JSON NOT NULL DEFAULT '{}',
                        secret_payload_enc TEXT NOT NULL DEFAULT '',
                        created_at DATETIME NOT NULL
                    )
                """))
                conn.execute(text("""
                    CREATE TABLE guardrail_rules (
                        user_email VARCHAR(255) NOT NULL,
                        id VARCHAR(64) NOT NULL,
                        name VARCHAR(255) NOT NULL,
                        description TEXT NOT NULL DEFAULT '',
                        category VARCHAR(64) NOT NULL DEFAULT 'Security',
                        severity VARCHAR(32) NOT NULL DEFAULT 'warn',
                        enabled BOOLEAN NOT NULL DEFAULT 1,
                        threshold FLOAT,
                        violations INTEGER NOT NULL DEFAULT 0,
                        updated_at VARCHAR(64) NOT NULL,
                        sort_order INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (user_email, id)
                    )
                """))
                conn.execute(text("""
                    CREATE TABLE approvals (
                        id VARCHAR(64) PRIMARY KEY,
                        user_email VARCHAR(255) NOT NULL,
                        resource_id VARCHAR(64) NOT NULL,
                        resource_name VARCHAR(255) NOT NULL,
                        resource_kind VARCHAR(64) NOT NULL,
                        environment VARCHAR(32) NOT NULL,
                        requested_by VARCHAR(255) NOT NULL,
                        estimated_monthly_cost FLOAT NOT NULL DEFAULT 0.0,
                        triggered_rule VARCHAR(255) NOT NULL,
                        reason TEXT NOT NULL,
                        status VARCHAR(32) NOT NULL DEFAULT 'pending',
                        created_at VARCHAR(64) NOT NULL,
                        decided_at VARCHAR(64),
                        comment TEXT,
                        provision_spec_json JSON
                    )
                """))
                conn.execute(text("""
                    CREATE TABLE pending_resources (
                        id VARCHAR(64) PRIMARY KEY,
                        user_email VARCHAR(255) NOT NULL,
                        payload_json JSON NOT NULL,
                        created_at VARCHAR(64) NOT NULL
                    )
                """))
                conn.execute(text("""
                    CREATE TABLE pipelines (
                        id VARCHAR(64) PRIMARY KEY,
                        user_email VARCHAR(255) NOT NULL,
                        name VARCHAR(255) NOT NULL,
                        repository_url VARCHAR(512) NOT NULL,
                        branch VARCHAR(128) NOT NULL DEFAULT 'main',
                        target_cluster VARCHAR(255) NOT NULL,
                        namespace VARCHAR(128) NOT NULL DEFAULT 'default',
                        manifest_path VARCHAR(512) NOT NULL DEFAULT '.',
                        dockerfile_path VARCHAR(512),
                        image_tag VARCHAR(255),
                        git_integration_id VARCHAR(64),
                        verified_remote_sha VARCHAR(64),
                        last_run_number INTEGER NOT NULL DEFAULT 0,
                        status VARCHAR(32) NOT NULL DEFAULT 'Ready',
                        duration_sec FLOAT NOT NULL DEFAULT 0.0,
                        triggered_by VARCHAR(255) NOT NULL,
                        last_run_at VARCHAR(64) NOT NULL,
                        stages_json JSON NOT NULL DEFAULT '[]',
                        recent_runs_json JSON NOT NULL DEFAULT '[]',
                        created_at DATETIME NOT NULL
                    )
                """))
                conn.execute(text("""
                    CREATE TABLE connector_terminal_sessions (
                        id VARCHAR(32) PRIMARY KEY,
                        user_email VARCHAR(255) NOT NULL,
                        issuer VARCHAR(255) NOT NULL,
                        account_id VARCHAR(32) NOT NULL,
                        region VARCHAR(64) NOT NULL,
                        cluster_name VARCHAR(128) NOT NULL,
                        cluster_arn VARCHAR(512) NOT NULL,
                        namespace VARCHAR(63) NOT NULL DEFAULT 'default',
                        node VARCHAR(253),
                        preset_id VARCHAR(64),
                        image VARCHAR(512) NOT NULL,
                        shell VARCHAR(16) NOT NULL DEFAULT 'bash',
                        access_level VARCHAR(16) NOT NULL DEFAULT 'admin',
                        debug_mode BOOLEAN NOT NULL DEFAULT 0,
                        pod_name VARCHAR(63) NOT NULL,
                        sa_name VARCHAR(63) NOT NULL,
                        crb_name VARCHAR(128) NOT NULL,
                        pod_uid VARCHAR(64),
                        status VARCHAR(24) NOT NULL DEFAULT 'starting',
                        reason VARCHAR(512),
                        events_json JSON NOT NULL DEFAULT '[]',
                        manifest_json JSON,
                        ticket_hash VARCHAR(64),
                        ticket_exp FLOAT,
                        created_at FLOAT NOT NULL,
                        last_activity FLOAT NOT NULL,
                        hard_deadline FLOAT NOT NULL,
                        cleanup_done BOOLEAN NOT NULL DEFAULT 0
                    )
                """))
            raw_engine.dispose()

            master_fernet = Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"legacy-master-secret").digest()))
            v1_aws = "enc:v1:" + master_fernet.encrypt(b"legacy-aws-secret").decode("ascii")
            v1_int = "enc:v1:" + master_fernet.encrypt(json.dumps({"token": "ghp_legacy"}).encode("utf-8")).decode("ascii")

            db = DatabaseManager(f"sqlite:///{db_path}")
            with db.engine.begin() as conn:
                conn.execute(text("INSERT INTO app_settings VALUES ('session_secret', 'legacy-master-secret', '2026-01-01 00:00:00')"))
                conn.execute(text("INSERT INTO users (email, account_type, organization, created_at, updated_at) VALUES ('founder@acme.io', 'organization', 'Acme Cloud', 1, '2026-01-01 00:00:00')"))
                conn.execute(text("INSERT INTO aws_connections VALUES ('aws-1', 'founder@acme.io', 'Acme Prod', 'AKIAACME1', :sec, 'us-east-1', 'aws', 'connected', 't', 't')"), {"sec": v1_aws})
                conn.execute(text("INSERT INTO cluster_states (user_email, cluster_name, last_updated, state_json) VALUES ('founder@acme.io', 'acme-eks', 't', '{}')"))
                conn.execute(text("INSERT INTO integrations (id, user_email, name, provider, category, last_checked_at, secret_payload_enc, created_at) VALUES ('int-1', 'founder@acme.io', 'GH', 'github', 'scm', 't', :sec, '2026-01-01 00:00:00')"), {"sec": v1_int})
                conn.execute(text("INSERT INTO guardrail_rules (user_email, id, name, updated_at) VALUES ('solo@example.com', 'gr-1', 'Solo Rule', 't')"))
                conn.execute(text("INSERT INTO connector_terminal_sessions (id, user_email, issuer, account_id, region, cluster_name, cluster_arn, image, pod_name, sa_name, crb_name, created_at, last_activity, hard_deadline) VALUES ('sess1', 'founder@acme.io', 'urn:tesserak:connector', '111111111111', 'us-east-1', 'acme-eks', 'arn', 'ubuntu', 'pod1', 'sa1', 'crb1', 1.0, 1.0, 100.0)"))

            with patch.dict(os.environ, {"TESSERAK_SESSION_SECRET": ""}, clear=False):
                os.environ.pop("TESSERAK_SESSION_SECRET", None)
                db.init_schema()
                # Repeat call must be completely idempotent
                db.migrate_legacy_user_tenants()

                insp = inspect(db.engine)
                self.assertEqual(insp.get_pk_constraint("guardrail_rules")["constrained_columns"], ["org_id", "id"])
                aws_uqs = [u["column_names"] for u in insp.get_unique_constraints("aws_connections")]
                self.assertIn(["org_id", "type", "access_key"], aws_uqs)
                self.assertNotIn(["user_email", "type", "access_key"], aws_uqs)
                cs_uqs = [u["column_names"] for u in insp.get_unique_constraints("cluster_states")]
                self.assertIn(["org_id", "cluster_name"], cs_uqs)
                self.assertNotIn(["user_email", "cluster_name"], cs_uqs)
                self.assertIn("org_id", {c["name"] for c in insp.get_columns("connector_terminal_sessions")})
                self.assertIn("default_org_id", {c["name"] for c in insp.get_columns("users")})

                with db.session_scope() as session:
                    orgs = session.query(OrganizationRecord).all()
                    self.assertEqual(len(orgs), 2)
                    aws_row = session.get(AwsConnectionRecord, "aws-1")
                    self.assertTrue(aws_row.org_id)
                    self.assertTrue(aws_row.secret_key_enc.startswith("enc:v2:"))
                    self.assertEqual(db.decrypt_org_str(aws_row.org_id, aws_row.secret_key_enc), "legacy-aws-secret")

                    int_row = session.get(IntegrationRecord, "int-1")
                    self.assertEqual(int_row.org_id, aws_row.org_id)
                    self.assertTrue(int_row.secret_payload_enc.startswith("enc:v2:"))
                    self.assertEqual(db.decrypt_org_json(int_row.org_id, int_row.secret_payload_enc), {"token": "ghp_legacy"})

                    gr = session.query(GuardrailRuleRecord).filter_by(id="gr-1").one()
                    self.assertTrue(gr.org_id)
                    self.assertNotEqual(gr.org_id, aws_row.org_id)

                    # Org-level GuardrailRuleRecord insert omitting user_email succeeds
                    session.add(GuardrailRuleRecord(org_id=aws_row.org_id, id="gr-org-only", name="Org Rule", updated_at="t"))

                with db.engine.connect() as conn:
                    cts_org = conn.execute(text("SELECT org_id FROM connector_terminal_sessions WHERE id='sess1'")).scalar()
                    self.assertEqual(cts_org, aws_row.org_id)

            db.engine.dispose()

    def test_per_org_dek_isolation_and_v1_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/dek.db")
            db.init_schema()

            with db.session_scope() as session:
                org_a = OrganizationRecord(
                    id="org-a", slug="org-a", name="Org A", account_type="organization",
                    dek_enc=db.generate_wrapped_dek(), created_by="a@t.io",
                )
                org_b = OrganizationRecord(
                    id="org-b", slug="org-b", name="Org B", account_type="organization",
                    dek_enc=db.generate_wrapped_dek(), created_by="b@t.io",
                )
                session.add_all([org_a, org_b])

            ct_a = db.encrypt_org_str("org-a", "secret-for-a")
            self.assertTrue(ct_a.startswith("enc:v2:"))
            self.assertEqual(db.decrypt_org_str("org-a", ct_a), "secret-for-a")
            self.assertEqual(db.decrypt_org_str("org-b", ct_a), "")
            self.assertEqual(db.decrypt_org_str(None, ct_a), "")

            # enc:v1 fallback
            v1_ct = db.encrypt_str("legacy-v1-value")
            self.assertEqual(db.decrypt_org_str("org-a", v1_ct), "legacy-v1-value")

            # Cache invalidation still works cleanly
            db.invalidate_org_dek_cache("org-a")
            self.assertEqual(db.decrypt_org_str("org-a", ct_a), "secret-for-a")
            db.engine.dispose()

    def test_cross_org_403_isolation_and_org_crud_across_all_routers(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/multi_api.db")
            db.init_schema()
            mgr = connections.ConnectionManager(db=db)
            sm = StateManager(db=db)

            app = FastAPI()
            app.include_router(tesserak_router.public_router)
            app.include_router(tesserak_router.router)
            app.include_router(org_context.router)
            app.include_router(org_portability.router)
            app.include_router(ca.router)
            app.include_router(explorer.router)
            app.include_router(backend_main.app.router)
            client = TestClient(app)

            with patch.object(org_context, "get_db", return_value=db), \
                 patch.object(org_portability, "get_db", return_value=db), \
                 patch.object(tesserak_router, "get_db", return_value=db), \
                 patch.object(tesserak_router, "connection_manager", mgr), \
                 patch.object(backend_main, "get_db", return_value=db), \
                 patch.object(backend_main, "connection_manager", mgr), \
                 patch.object(backend_main, "state_manager", sm), \
                 patch.object(ca, "get_db", return_value=db), \
                 patch.object(ca, "_CONNECTOR_MANAGER", mgr), \
                 patch.object(ca, "_CONNECTOR_STATE", sm), \
                 patch.object(explorer, "get_db", return_value=db), \
                 patch.object(auth, "_require_auth_dependency", None):

                # Signup creates personal/org workspace + owner membership
                auth.upsert_user_profile(
                    "alice@acme.io", first_name="Alice", last_name="One",
                    account_type="organization", organization="Alice Primary", db=db,
                )
                auth.upsert_user_profile(
                    "bob@other.io", first_name="Bob", last_name="Two",
                    account_type="individual", db=db,
                )

                # GET /api/orgs with stale/non-member X-Org-Id must NOT 403
                orgs_a = client.get("/api/orgs", headers={"X-User-Email": "alice@acme.io", "X-Org-Id": "stale-nonexistent"})
                self.assertEqual(orgs_a.status_code, 200)
                alice_org_id = orgs_a.json()["activeOrgId"]
                self.assertTrue(alice_org_id)

                orgs_b = client.get("/api/orgs", headers={"X-User-Email": "bob@other.io"})
                self.assertEqual(orgs_b.status_code, 200)
                bob_org_id = orgs_b.json()["activeOrgId"]
                self.assertNotEqual(alice_org_id, bob_org_id)

                # POST /api/orgs, PATCH, DELETE
                created_res = client.post(
                    "/api/orgs",
                    headers={"X-User-Email": "alice@acme.io"},
                    json={"name": "Alice Team Two", "slug": "alice-team-two", "accountType": "organization"},
                )
                self.assertEqual(created_res.status_code, 201)
                alice_org2_id = created_res.json()["id"]

                # Duplicate slug -> 409
                self.assertEqual(
                    client.post(
                        "/api/orgs",
                        headers={"X-User-Email": "alice@acme.io"},
                        json={"name": "Dup", "slug": "alice-team-two"},
                    ).status_code,
                    409,
                )

                # PATCH by owner succeeds; PATCH by non-member -> 403
                self.assertEqual(
                    client.patch(
                        f"/api/orgs/{alice_org2_id}",
                        headers={"X-User-Email": "alice@acme.io"},
                        json={"name": "Alice Team Renamed"},
                    ).json()["name"],
                    "Alice Team Renamed",
                )
                self.assertEqual(
                    client.patch(
                        f"/api/orgs/{alice_org2_id}",
                        headers={"X-User-Email": "bob@other.io"},
                        json={"name": "Hack"},
                    ).status_code,
                    403,
                )

                # Non-member X-Org-Id rejected with 403 across /api/..., /clusters, /api/kubernetes/...
                for method, path in (
                    ("GET", "/api/overview"),
                    ("GET", "/api/integrations"),
                    ("GET", "/api/guardrails"),
                    ("GET", "/api/resources"),
                    ("GET", "/api/pipelines"),
                    ("GET", "/api/connections"),
                    ("GET", "/clusters"),
                    ("GET", "/api/kubernetes/clusters"),
                    ("GET", "/api/kubernetes/fleet-summary"),
                    ("GET", "/api/kubernetes/111111111111/us-east-1/demo-eks/summary"),
                ):
                    r = client.request(method, path, headers={"X-User-Email": "bob@other.io", "X-Org-Id": alice_org_id})
                    self.assertEqual(r.status_code, 403, msg=f"Expected 403 for {method} {path}, got {r.status_code}: {r.text}")

                # Create AWS connection in alice_org_id -> invisible in alice_org2_id
                fake_sts = MagicMock()
                fake_sts.get_caller_identity.return_value = {"Account": "111122223333"}
                with patch("boto3.client", return_value=fake_sts):
                    conn_res = client.post(
                        "/api/connections",
                        headers={"X-User-Email": "alice@acme.io", "X-Org-Id": alice_org_id},
                        json={"accessKey": "AKIAORGONE", "secretKey": "SECORGONE", "region": "us-east-1", "accountName": "Org1"},
                    )
                    self.assertEqual(conn_res.status_code, 200)

                self.assertEqual(
                    len(client.get("/api/connections", headers={"X-User-Email": "alice@acme.io", "X-Org-Id": alice_org_id}).json()),
                    1,
                )
                self.assertEqual(
                    len(client.get("/api/connections", headers={"X-User-Email": "alice@acme.io", "X-Org-Id": alice_org2_id}).json()),
                    0,
                )

                # Sole remaining workspace deletion blocked (400); multi-org deletion succeeds (200)
                self.assertEqual(
                    client.delete(f"/api/orgs/{bob_org_id}", headers={"X-User-Email": "bob@other.io"}).status_code,
                    400,
                )
                self.assertEqual(
                    client.delete(f"/api/orgs/{alice_org2_id}", headers={"X-User-Email": "alice@acme.io"}).status_code,
                    200,
                )

            db.engine.dispose()

    def test_export_import_portability_across_different_session_secrets_and_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_db = DatabaseManager(f"sqlite:///{tmp}/src.db")
            dst_db = DatabaseManager(f"sqlite:///{tmp}/dst.db")

            with patch.dict(os.environ, {"TESSERAK_SESSION_SECRET": "source-platform-master-secret-AAA"}, clear=False):
                src_db.init_schema()
                src_app = FastAPI()
                src_app.include_router(org_context.router)
                src_app.include_router(org_portability.router)
                src_client = TestClient(src_app)

                with patch.object(org_context, "get_db", return_value=src_db), \
                     patch.object(org_portability, "get_db", return_value=src_db), \
                     patch.object(auth, "_require_auth_dependency", None):

                    c_res = src_client.post(
                        "/api/orgs",
                        headers={"X-User-Email": "owner@src.io"},
                        json={"name": "Source Platform", "slug": "source-platform", "accountType": "organization"},
                    )
                    self.assertEqual(c_res.status_code, 201)
                    src_org_id = c_res.json()["id"]

                    with src_db.session_scope() as session:
                        session.add(
                            AwsConnectionRecord(
                                id="aws-src-1",
                                org_id=src_org_id,
                                user_email="owner@src.io",
                                account_name="Prod AWS",
                                access_key="AKIAPROD1",
                                secret_key_enc=src_db.encrypt_org_str(src_org_id, "prod-secret-value-xyz"),
                                region="us-east-1",
                                type="aws",
                                status="connected",
                                created_at="2026-12-06T00:00:00Z",
                                last_updated="2026-12-06T00:00:00Z",
                            )
                        )
                        session.add(
                            IntegrationRecord(
                                id="int-src-1",
                                org_id=src_org_id,
                                user_email="owner@src.io",
                                name="GitHub Repo",
                                provider="github",
                                category="scm",
                                last_checked_at="2026-12-06T00:00:00Z",
                                secret_payload_enc=src_db.encrypt_org_json(src_org_id, {"token": "ghp_secret_abc"}),
                            )
                        )
                        session.add(
                            PendingResourceRecord(
                                id="pend-src-1",
                                org_id=src_org_id,
                                user_email="owner@src.io",
                                payload_json={"id": "pend-src-1", "name": "rds-prod"},
                                created_at="2026-12-06T00:00:00Z",
                            )
                        )
                        session.add(
                            ApprovalRecord(
                                id="apr-src-1",
                                org_id=src_org_id,
                                user_email="owner@src.io",
                                resource_id="pend-src-1",
                                resource_name="rds-prod",
                                resource_kind="RDS PostgreSQL",
                                environment="prod",
                                requested_by="owner@src.io",
                                triggered_rule="gr-cost-ceiling",
                                reason="high cost",
                                created_at="2026-12-06T00:00:00Z",
                            )
                        )
                        session.add(
                            PipelineRecord(
                                id="pip-src-1",
                                org_id=src_org_id,
                                user_email="owner@src.io",
                                name="API Deploy",
                                repository_url="https://github.com/acme/api.git",
                                target_cluster="eks:prod",
                                git_integration_id="int-src-1",
                                triggered_by="owner@src.io",
                                last_run_at="2026-12-06T00:00:00Z",
                            )
                        )

                    # Export validation & non-owner check
                    self.assertEqual(
                        src_client.post(
                            f"/api/orgs/{src_org_id}/export",
                            headers={"X-User-Email": "intruder@src.io"},
                            json={"includeSecrets": False},
                        ).status_code,
                        403,
                    )
                    self.assertEqual(
                        src_client.post(
                            f"/api/orgs/{src_org_id}/export",
                            headers={"X-User-Email": "owner@src.io"},
                            json={"includeSecrets": True, "passphrase": "short"},
                        ).status_code,
                        422,
                    )

                    exp_sec = src_client.post(
                        f"/api/orgs/{src_org_id}/export",
                        headers={"X-User-Email": "owner@src.io"},
                        json={"includeSecrets": True, "passphrase": "export-passphrase-123"},
                    )
                    self.assertEqual(exp_sec.status_code, 200)
                    sec_bundle = exp_sec.json()
                    self.assertEqual(sec_bundle["schemaVersion"], "tesserak.org.bundle/v1")
                    self.assertEqual(sec_bundle["crypto"]["iterations"], 600000)
                    self.assertNotIn("source-platform-master-secret-AAA", json.dumps(sec_bundle))
                    self.assertNotIn("dek_enc", json.dumps(sec_bundle))

                    exp_red = src_client.post(
                        f"/api/orgs/{src_org_id}/export",
                        headers={"X-User-Email": "owner@src.io"},
                        json={"includeSecrets": False},
                    )
                    self.assertEqual(exp_red.status_code, 200)
                    red_bundle = exp_red.json()
                    self.assertEqual(red_bundle["data"]["awsConnections"][0]["secretKey"], "[REDACTED]")

            # Import into destination DB with a DIFFERENT TESSERAK_SESSION_SECRET
            with patch.dict(os.environ, {"TESSERAK_SESSION_SECRET": "target-platform-master-secret-ZZZ"}, clear=False):
                dst_db.init_schema()
                dst_app = FastAPI()
                dst_app.include_router(org_context.router)
                dst_app.include_router(org_portability.router)
                dst_client = TestClient(dst_app)

                with patch.object(org_context, "get_db", return_value=dst_db), \
                     patch.object(org_portability, "get_db", return_value=dst_db), \
                     patch.object(auth, "_require_auth_dependency", None):

                    # Wrong passphrase -> 400 with zero DB writes
                    self.assertEqual(
                        dst_client.post(
                            "/api/orgs/import",
                            headers={"X-User-Email": "importer@dst.io"},
                            json={"bundle": sec_bundle, "passphrase": "wrong-passphrase"},
                        ).status_code,
                        400,
                    )
                    with dst_db.session_scope() as session:
                        self.assertEqual(session.query(OrganizationRecord).count(), 0)

                    # First import succeeds with exact slug "source-platform"
                    imp1 = dst_client.post(
                        "/api/orgs/import",
                        headers={"X-User-Email": "importer@dst.io"},
                        json={"bundle": sec_bundle, "passphrase": "export-passphrase-123"},
                    )
                    self.assertEqual(imp1.status_code, 201)
                    org1 = imp1.json()["organization"]
                    org1_id = org1["id"]
                    self.assertEqual(org1["slug"], "source-platform")

                    # Second import without explicit targetSlug auto-suffixes colliding slug
                    imp2 = dst_client.post(
                        "/api/orgs/import",
                        headers={"X-User-Email": "importer@dst.io"},
                        json={"bundle": sec_bundle, "passphrase": "export-passphrase-123"},
                    )
                    self.assertEqual(imp2.status_code, 201)
                    self.assertTrue(imp2.json()["organization"]["slug"].startswith("source-platform-imported-"))

                    # Explicit targetSlug collision -> 409
                    self.assertEqual(
                        dst_client.post(
                            "/api/orgs/import",
                            headers={"X-User-Email": "importer@dst.io"},
                            json={"bundle": sec_bundle, "passphrase": "export-passphrase-123", "targetSlug": "source-platform"},
                        ).status_code,
                        409,
                    )

                    # Verify secrets re-encrypted under new DEK & cross-table IDs remapped
                    with dst_db.session_scope() as session:
                        aws_new = session.query(AwsConnectionRecord).filter_by(org_id=org1_id).one()
                        self.assertTrue(aws_new.secret_key_enc.startswith("enc:v2:"))
                        self.assertEqual(dst_db.decrypt_org_str(org1_id, aws_new.secret_key_enc), "prod-secret-value-xyz")
                        int_new = session.query(IntegrationRecord).filter_by(org_id=org1_id).one()
                        self.assertNotEqual(int_new.id, "int-src-1")
                        self.assertEqual(dst_db.decrypt_org_json(org1_id, int_new.secret_payload_enc), {"token": "ghp_secret_abc"})
                        pip_new = session.query(PipelineRecord).filter_by(org_id=org1_id).one()
                        self.assertEqual(pip_new.git_integration_id, int_new.id)
                        pend_new = session.query(PendingResourceRecord).filter_by(org_id=org1_id).one()
                        self.assertNotEqual(pend_new.id, "pend-src-1")
                        self.assertEqual(pend_new.payload_json["id"], pend_new.id)
                        apr_new = session.query(ApprovalRecord).filter_by(org_id=org1_id).one()
                        self.assertEqual(apr_new.resource_id, pend_new.id)
                        imp_mem = session.query(OrgMembershipRecord).filter_by(org_id=org1_id, user_email="importer@dst.io").one()
                        self.assertEqual(imp_mem.base_role, "owner")

                    # Redacted import sets "" + status="needs_credentials"
                    imp_red = dst_client.post(
                        "/api/orgs/import",
                        headers={"X-User-Email": "importer@dst.io"},
                        json={"bundle": red_bundle},
                    )
                    self.assertEqual(imp_red.status_code, 201)
                    red_org_id = imp_red.json()["organization"]["id"]
                    with dst_db.session_scope() as session:
                        red_aws = session.query(AwsConnectionRecord).filter_by(org_id=red_org_id).one()
                        self.assertEqual(red_aws.secret_key_enc, "")
                        self.assertEqual(red_aws.status, "needs_credentials")
                        red_int = session.query(IntegrationRecord).filter_by(org_id=red_org_id).one()
                        self.assertEqual(red_int.secret_payload_enc, "")
                        self.assertEqual(red_int.status, "needs_credentials")

                    # Regression: the bundle crypto header is untrusted metadata, so a
                    # caller-chosen PBKDF2 cost must be rejected BEFORE any KDF work.
                    # Without this, one small request could ask the server to run
                    # attacker-chosen rounds of hashlib.pbkdf2_hmac on the shared
                    # single-process default executor. See
                    # org-portability/import/unbounded-pbkdf2-iterations.
                    for hostile_iterations in (1, 100_000, 600_001, 1_000_000_000):
                        tampered = json.loads(json.dumps(sec_bundle))
                        tampered["crypto"]["iterations"] = hostile_iterations
                        with patch.object(hashlib, "pbkdf2_hmac") as kdf:
                            resp = dst_client.post(
                                "/api/orgs/import",
                                headers={"X-User-Email": "importer@dst.io"},
                                json={"bundle": tampered, "passphrase": "export-passphrase-123"},
                            )
                        self.assertEqual(resp.status_code, 422, msg=f"iterations={hostile_iterations}")
                        self.assertIn("Unsupported bundle KDF cost", resp.json()["detail"])
                        kdf.assert_not_called()
                    with dst_db.session_scope() as session:
                        self.assertEqual(session.query(OrganizationRecord).count(), 3)

                    # A non-integer cost is a clean 422, not an unhandled 500.
                    for bad_iterations in ("notanint", [], {}):
                        tampered = json.loads(json.dumps(sec_bundle))
                        tampered["crypto"]["iterations"] = bad_iterations
                        with patch.object(hashlib, "pbkdf2_hmac") as kdf:
                            resp = dst_client.post(
                                "/api/orgs/import",
                                headers={"X-User-Email": "importer@dst.io"},
                                json={"bundle": tampered, "passphrase": "export-passphrase-123"},
                            )
                        self.assertEqual(resp.status_code, 422, msg=f"iterations={bad_iterations!r}")
                        kdf.assert_not_called()

                    # The platform's own cost still imports, and an absent/zero cost
                    # still falls back to PBKDF2_ITERATIONS rather than being refused.
                    for ok_iterations in (600_000, None, 0):
                        tampered = json.loads(json.dumps(sec_bundle))
                        if ok_iterations is None:
                            tampered["crypto"].pop("iterations")
                        else:
                            tampered["crypto"]["iterations"] = ok_iterations
                        resp = dst_client.post(
                            "/api/orgs/import",
                            headers={"X-User-Email": "importer@dst.io"},
                            json={"bundle": tampered, "passphrase": "export-passphrase-123"},
                        )
                        self.assertEqual(resp.status_code, 201, msg=f"iterations={ok_iterations!r}")

                    # A redacted export carries crypto.iterations == 0 (export only
                    # writes the real cost when includeSecrets is true). The equality
                    # check lives inside the includeSecrets branch, so that bundle must
                    # still import instead of being rejected as a bad KDF cost.
                    self.assertEqual(red_bundle["crypto"]["iterations"], 0)
                    with patch.object(hashlib, "pbkdf2_hmac") as kdf:
                        self.assertEqual(
                            dst_client.post(
                                "/api/orgs/import",
                                headers={"X-User-Email": "importer@dst.io"},
                                json={"bundle": red_bundle},
                            ).status_code,
                            201,
                        )
                        kdf.assert_not_called()

        # CLI import verification under target secret
                bundle_file = Path(tmp) / "export.json"
                bundle_file.write_text(json.dumps(sec_bundle), encoding="utf-8")
                cli_proc = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "org_portability",
                        "import",
                        str(bundle_file),
                        "--passphrase",
                        "export-passphrase-123",
                        "--owner",
                        "cli@dst.io",
                        "--name",
                        "CLI Imported",
                        "--slug",
                        "cli-imported-dst",
                    ],
                    cwd=str(Path(__file__).resolve().parent),
                    env={
                        **os.environ,
                        "DATABASE_URL": f"sqlite:///{tmp}/dst.db",
                        "TESSERAK_SESSION_SECRET": "target-platform-master-secret-ZZZ",
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(cli_proc.returncode, 0, msg=cli_proc.stderr)
                cli_out = json.loads(cli_proc.stdout)
                cli_org_id = cli_out["organization"]["id"]
                self.assertEqual(cli_out["organization"]["slug"], "cli-imported-dst")
                with dst_db.session_scope() as session:
                    cli_aws = session.query(AwsConnectionRecord).filter_by(org_id=cli_org_id).one()
                    self.assertEqual(dst_db.decrypt_org_str(cli_org_id, cli_aws.secret_key_enc), "prod-secret-value-xyz")

            src_db.engine.dispose()
            dst_db.engine.dispose()

    def test_toolbox_connector_and_explorer_org_isolation(self):
        from types import SimpleNamespace
        from fastapi import HTTPException
        import cache_backend

        cache_backend.reset_cache_for_tests()
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/tc_org.db")
            db.init_schema()
            tc._INITIALIZED_ENGINE_ID = None
            tc._OPTIONS_CACHE.clear()

            class _FakeAccess:
                mode = "connector"
                requires_ssar = False

                def __init__(self, org_id: str):
                    self.org_id = org_id
                    self.user_email = "ops@acme.io"
                    self.issuer = "urn:tesserak:connector"
                    self.subject = "sub-ops"
                    self.account_id = "111111111111"
                    self.region = "us-east-1"
                    self.cluster_name = "demo-eks"
                    self.cluster_arn = "arn:aws:eks:us-east-1:111111111111:cluster/demo-eks"
                    self.connection = SimpleNamespace(accessKey="AKIAOPS1", secretKey="SEC1")

                async def api_request(self, method, path, *, params=None, json=None, **kwargs):
                    if method == "GET" and path == "/api/v1/namespaces":
                        return {"items": [{"metadata": {"name": "default"}}]}
                    if method == "GET" and path == "/api/v1/nodes":
                        return {"items": [{"metadata": {"name": "node-1"}}]}
                    if method == "GET" and "/pods/" in path:
                        return {
                            "metadata": {"name": json["metadata"]["name"] if json else "pod-1", "uid": "uid-1"},
                            "status": {"phase": "Running", "containerStatuses": [{"name": tc.CONTAINER_NAME, "ready": True}]},
                        }
                    if method == "POST":
                        return {"metadata": {"name": (json or {}).get("metadata", {}).get("name", "res"), "uid": "uid-1"}}
                    return {}

            acc1 = _FakeAccess("org-one")
            acc2 = _FakeAccess("org-two")
            self.assertTrue(explorer._caller_scope(acc1).startswith("org-one:"))
            self.assertTrue(explorer._caller_scope(acc2).startswith("org-two:"))
            self.assertNotEqual(explorer._caller_scope(acc1), explorer._caller_scope(acc2))

            async def _run():
                with patch.object(tc, "get_db", return_value=db), \
                     patch.object(explorer, "get_db", return_value=db):
                    launch_payload = SimpleNamespace(
                        preset="ubuntu", image=None, namespace="default", node=None,
                        shell="bash", accessLevel="admin", debugMode=False, forceNew=False,
                    )
                    sess = await tc.connector_launch(acc1, "111111111111", "us-east-1", "demo-eks", launch_payload)
                    sid = sess["id"]

                    # Same user in org-two must not see org-one's activeSession or access sid
                    opts1 = await tc.connector_options(acc1)
                    opts2 = await tc.connector_options(acc2)
                    self.assertIsNotNone(opts1["activeSession"])
                    self.assertIsNone(opts2["activeSession"])

                    with self.assertRaises(HTTPException) as err_st:
                        await tc.connector_status(acc2, sid)
                    self.assertEqual(err_st.exception.status_code, 404)

                    with self.assertRaises(HTTPException) as err_tkt:
                        await tc.connector_issue_ticket(acc2, sid)
                    self.assertEqual(err_tkt.exception.status_code, 404)

                    with self.assertRaises(HTTPException) as err_end:
                        await tc.connector_end(acc2, sid)
                    self.assertEqual(err_end.exception.status_code, 404)

                    # exec_ticket stores org_id
                    tkt_res = await explorer.create_pod_exec_ticket("default", "api-0", access=acc1)
                    meta = await cache_backend.get_cache().pop_once(f"exec_ticket:{tkt_res['ticket']}")
                    self.assertEqual(meta["org_id"], "org-one")

            asyncio.run(_run())
            tc._INITIALIZED_ENGINE_ID = None
            tc._OPTIONS_CACHE.clear()
            db.engine.dispose()

    def test_aws_metadata_and_cluster_endpoint_caches_do_not_leak_cross_org(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/meta_leak.db")
            db.init_schema()
            mgr = connections.ConnectionManager(db=db)
            sm = StateManager(db=db)

            app = FastAPI()
            app.include_router(org_context.router)
            app.include_router(backend_main.app.router)
            client = TestClient(app)
            backend_main._EKS_META_CACHE.clear()

            with patch.object(org_context, "get_db", return_value=db), \
                 patch.object(backend_main, "get_db", return_value=db), \
                 patch.object(backend_main, "connection_manager", mgr), \
                 patch.object(backend_main, "state_manager", sm), \
                 patch.object(auth, "_require_auth_dependency", None):
                from db import ensure_user_workspace
                with db.session_scope() as session:
                    org_a = ensure_user_workspace("alice@acme.io", account_type="organization", org_name="Org A", db=db, session=session)
                    org_b = ensure_user_workspace("bob@other.io", account_type="organization", org_name="Org B", db=db, session=session)
                    org_a_id, org_b_id = org_a.id, org_b.id

                fake_sts = MagicMock()
                fake_sts.get_caller_identity.return_value = {"Account": "111122223333"}
                fake_ec2 = MagicMock()
                fake_ec2.describe_regions.return_value = {"Regions": [{"RegionName": "us-east-1"}]}
                fake_ec2.describe_vpcs.return_value = {
                    "Vpcs": [{"VpcId": "vpc-alice-priv", "CidrBlock": "10.99.0.0/16", "Tags": [{"Key": "Name", "Value": "alice-vpc"}], "IsDefault": False}]
                }
                fake_ec2.describe_availability_zones.return_value = {
                    "AvailabilityZones": [{"ZoneId": "use1-az1", "ZoneName": "us-east-1a", "State": "available", "RegionName": "us-east-1"}]
                }
                fake_ec2.describe_subnets.return_value = {
                    "Subnets": [{"SubnetId": "subnet-alice-1", "CidrBlock": "10.99.1.0/24", "AvailabilityZone": "us-east-1a", "MapPublicIpOnLaunch": False, "AvailableIpAddressCount": 250, "Tags": [{"Key": "Name", "Value": "alice-sub"}]}]
                }

                def _boto(service, **kwargs):
                    return fake_sts if service == "sts" else fake_ec2

                with patch("connections.boto3.client", side_effect=_boto):
                    r_conn = client.post(
                        "/api/connections",
                        headers={"X-User-Email": "alice@acme.io", "X-Org-Id": org_a_id},
                        json={"accessKey": "AKIAALICE1", "secretKey": "SECALICE1", "region": "us-east-1", "accountName": "Alice"},
                    )
                    self.assertEqual(r_conn.status_code, 200)

                    for path in (
                        "/api/aws/regions/111122223333",
                        "/api/aws/vpcs/111122223333/us-east-1",
                        "/api/aws/zones/111122223333/us-east-1",
                        "/api/aws/subnets/111122223333/us-east-1/vpc-alice-priv",
                    ):
                        ra = client.get(path, headers={"X-User-Email": "alice@acme.io", "X-Org-Id": org_a_id})
                        self.assertEqual(ra.status_code, 200)
                        rb = client.get(path, headers={"X-User-Email": "bob@other.io", "X-Org-Id": org_b_id})
                        self.assertEqual(rb.status_code, 400, msg=f"Cross-org cache leak on {path}: {rb.status_code} {rb.text}")

                # _get_cluster_endpoint_info must not collide on shared cluster names across connections/orgs
                conn_a = connections.Connection(
                    id="c1", accessKey="AKIA_A", secretKey="SEC_A", region="us-east-1",
                    accountName="A", type="aws", status="connected", createdAt="x", createdBy="alice@acme.io", lastUpdated="x",
                )
                conn_b = connections.Connection(
                    id="c2", accessKey="AKIA_B", secretKey="SEC_B", region="us-east-1",
                    accountName="B", type="aws", status="connected", createdAt="x", createdBy="bob@other.io", lastUpdated="x",
                )
                eks_a = MagicMock()
                eks_a.describe_cluster.return_value = {"cluster": {"endpoint": "https://org-a.eks.local", "certificateAuthority": {"data": "Q0FB"}, "status": "ACTIVE"}}
                eks_b = MagicMock()
                eks_b.describe_cluster.return_value = {"cluster": {"endpoint": "https://org-b.eks.local", "certificateAuthority": {"data": "Q0FC"}, "status": "ACTIVE"}}
                with patch.object(backend_main, "_pooled_boto_client", side_effect=lambda svc, c, **kw: eks_a if c.accessKey == "AKIA_A" else eks_b):
                    ep_a = backend_main._get_cluster_endpoint_info(conn_a, "us-east-1", "shared-eks")
                    ep_b = backend_main._get_cluster_endpoint_info(conn_b, "us-east-1", "shared-eks")
                    self.assertEqual(ep_a["endpoint"], "https://org-a.eks.local")
                    self.assertEqual(ep_b["endpoint"], "https://org-b.eks.local")

            backend_main._EKS_META_CACHE.clear()
            db.engine.dispose()

    def test_integration_aws_iam_inheritance_scoped_to_active_org(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/integ_scope.db")
            db.init_schema()
            mgr = connections.ConnectionManager(db=db)
            sm = StateManager(db=db)

            app = FastAPI()
            app.include_router(org_context.router)
            app.include_router(tesserak_router.router)
            client = TestClient(app)

            with patch.object(org_context, "get_db", return_value=db), \
                 patch.object(tesserak_router, "get_db", return_value=db), \
                 patch.object(tesserak_router, "connection_manager", mgr), \
                 patch.object(auth, "_require_auth_dependency", None):
                org_a = client.post("/api/orgs", headers={"X-User-Email": "alice@acme.io"}, json={"name": "Org A"}).json()
                org_b = client.post("/api/orgs", headers={"X-User-Email": "alice@acme.io"}, json={"name": "Org B"}).json()

                fake_sts = MagicMock()
                fake_sts.get_caller_identity.return_value = {"Account": "111122223333"}
                with patch("connections.boto3.client", return_value=fake_sts):
                    asyncio.run(mgr.create_connection(
                        connections.ConnectionBase(accessKey="AKIAORG1", secretKey="SECORG1", region="us-east-1", accountName="Org1"),
                        "alice@acme.io",
                        org_id=org_a["id"],
                    ))

                with patch("integrations_service.boto3.Session") as mock_sess:
                    mock_sess.return_value.client.return_value.get_caller_identity.return_value = {"Account": "111122223333"}
                    mock_sess.return_value.client.return_value.list_secrets.return_value = {"SecretList": [{"Name": "prod-secret"}]}
                    res_b = client.post(
                        "/api/integrations",
                        headers={"X-User-Email": "alice@acme.io", "X-Org-Id": org_b["id"]},
                        json={"name": "Inherited Secrets", "provider": "aws-secrets", "category": "secrets", "region": "us-east-1"},
                    )
                    self.assertEqual(
                        res_b.status_code,
                        400,
                        msg=f"Org B without AWS connector inherited Org A credentials: {res_b.status_code} {res_b.text}",
                    )

            db.engine.dispose()

    def test_connector_identity_ignores_spoofed_header_on_verified_jwt(self):
        from starlette.requests import Request

        async def fake_auth0(_req):
            return {"email": "real-auth0@acme.io", "sub": "auth0|123", "exp": 9999999999, "iss": "https://acme.auth0.com/"}

        req = Request({
            "type": "http",
            "method": "GET",
            "path": "/api/kubernetes/clusters",
            "headers": [
                (b"authorization", b"Bearer header.payload.sig"),
                (b"x-user-email", b"victim@other.io"),
            ],
        })
        with patch.object(auth, "_require_auth_dependency", fake_auth0):
            ca_email, _, _ = asyncio.run(ca._connector_identity(req))
            oc_email = asyncio.run(org_context.resolve_caller_email(req))
        self.assertEqual(oc_email, "real-auth0@acme.io")
        self.assertEqual(ca_email, "real-auth0@acme.io")

    def test_cluster_summary_records_org_id_in_active_fleet_users(self):
        from types import SimpleNamespace
        import cluster_explorer as explorer

        explorer._ACTIVE_FLEET_USERS.clear()
        access = SimpleNamespace(
            mode="connector",
            user_email="alice@acme.io",
            issuer="urn:tesserak:connector",
            org_id="org_fleet_b",
            namespace=None,
            cluster_arn="arn:aws:eks:us-east-1:111122223333:cluster/demo",
            subject="alice@acme.io",
            iam_digest="abc123",
        )

        async def fake_compute(_access, _ns, refresh=False):
            return {"version": "1.29", "nodes": {"total": 1}, "pods": {"total": 1}}, True

        with patch.object(explorer, "_compute_cluster_summary", side_effect=fake_compute), patch.object(
            explorer, "_db_cache_set", return_value=None
        ):
            asyncio.run(explorer.cluster_summary(refresh=True, access=access))

        recorded = [(entry[1], entry[2], entry[3]) for entry in explorer._ACTIVE_FLEET_USERS.values()]
        self.assertIn(("alice@acme.io", "urn:tesserak:connector", "org_fleet_b"), recorded)
        self.assertTrue(all(org_id is not None for _, _, org_id in recorded))
        explorer._ACTIVE_FLEET_USERS.clear()

    def test_sts_cache_isolates_distinct_secret_keys_for_same_access_key(self):
        from types import SimpleNamespace
        from connections import ConnectionBase, ConnectionManager

        cm = ConnectionManager(db=SimpleNamespace(engine=object()))

        def fake_sts(ak: str, sk: str, region=None) -> str:
            if sk == "VALID-SECRET":
                return "111122223333"
            raise Exception("SignatureDoesNotMatch: bad secret")

        valid_conn = ConnectionBase(
            accessKey="AKIA_SHARED_STS",
            secretKey="VALID-SECRET",
            region="us-east-1",
            accountName="valid",
            type="aws",
        )
        bad_conn = ConnectionBase(
            accessKey="AKIA_SHARED_STS",
            secretKey="BAD-SECRET",
            region="us-east-1",
            accountName="bad",
            type="aws",
        )

        with patch.object(ConnectionManager, "_test_sts_sync", side_effect=fake_sts):
            ok_good, msg_good, acct_good = asyncio.run(cm.test_connection(valid_conn, use_cache=True))
            ok_bad, msg_bad, acct_bad = asyncio.run(cm.test_connection(bad_conn, use_cache=True))

        self.assertTrue(ok_good)
        self.assertEqual(msg_good, "Connection successful")
        self.assertEqual(acct_good, "111122223333")
        self.assertFalse(ok_bad)
        self.assertEqual(msg_bad, "Invalid AWS Secret Access Key")
        self.assertIsNone(acct_bad)

        cm.invalidate_cache("AKIA_SHARED_STS")
        self.assertFalse(any(k[0] == "AKIA_SHARED_STS" for k in cm._sts_cache))

    def test_reconcile_legacy_sub_identity_case_a_inplace_upgrade_and_custom_slug(self):
        org_context.clear_reconciled_sub_cache()
        self.addCleanup(org_context.clear_reconciled_sub_cache)

        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/reconcile_case_a.db")
            db.init_schema()
            with patch.object(tc, "get_db", return_value=db):
                tc._INITIALIZED_ENGINE_ID = None
                tc._ensure_tables()

            # 1. github|123456 with auto-generated sub slug (collision-suffixed) -> upgraded in place
            sub_gh = "github|123456"
            sub_prefix = _slugify_org_label(sub_gh)[:40]
            with db.session_scope() as session:
                gh_org = OrganizationRecord(
                    id="org-gh-legacy",
                    slug=f"{sub_prefix}-ab12cd",
                    name="Personal Workspace",
                    account_type="personal",
                    dek_enc=db.generate_wrapped_dek(),
                    created_by=sub_gh,
                )
                session.add(gh_org)
                session.flush()
                session.add(OrgMembershipRecord(
                    org_id="org-gh-legacy", user_email=sub_gh, base_role="owner", invited_by=sub_gh
                ))
                session.add(UserRecord(
                    email=sub_gh, first_name="Octo", last_name="Cat",
                    account_type="individual", organization="Personal Workspace",
                    auth_provider="github", created_at=100,
                ))

            with db.session_scope() as session:
                session.add(AwsConnectionRecord(
                    id="conn-gh-1", org_id="org-gh-legacy", user_email=sub_gh,
                    account_name="GH AWS", access_key="AKIAGH1",
                    secret_key_enc=db.encrypt_org_str("org-gh-legacy", "gh-secret-val"),
                    region="us-east-1", type="aws", status="connected",
                    created_at="2026-01-01T00:00:00Z", last_updated="2026-01-01T00:00:00Z",
                ))
                session.add(ClusterStateRecord(
                    org_id="org-gh-legacy", user_email=sub_gh, cluster_name="gh-eks",
                    last_updated="2026-01-01T00:00:00Z", state_json={"status": "ok"},
                ))
                session.add(IntegrationRecord(
                    id="int-gh-1", org_id="org-gh-legacy", user_email=sub_gh,
                    name="GH", provider="github", category="scm",
                    last_checked_at="2026-01-01T00:00:00Z",
                    secret_payload_enc=db.encrypt_org_json("org-gh-legacy", {"token": "ghp_abc"}),
                ))
                session.add(GuardrailRuleRecord(
                    org_id="org-gh-legacy", id="gr-1", user_email=sub_gh,
                    name="Rule", updated_at="2026-01-01T00:00:00Z",
                ))
                session.add(PendingResourceRecord(
                    id="pend-gh-1", org_id="org-gh-legacy", user_email=sub_gh,
                    payload_json={"id": "pend-gh-1"}, created_at="2026-01-01T00:00:00Z",
                ))
                session.add(ApprovalRecord(
                    id="apr-gh-1", org_id="org-gh-legacy", user_email=sub_gh,
                    resource_id="pend-gh-1", resource_name="db", resource_kind="RDS",
                    environment="dev", requested_by=sub_gh, triggered_rule="gr-1",
                    reason="test", created_at="2026-01-01T00:00:00Z",
                ))
                session.add(PipelineRecord(
                    id="pip-gh-1", org_id="org-gh-legacy", user_email=sub_gh,
                    name="deploy", repository_url="https://github.com/a/b.git",
                    target_cluster="gh-eks", triggered_by=sub_gh,
                    last_run_at="2026-01-01T00:00:00Z",
                ))

            with db.session_scope() as session:
                session.add(tc.ConnectorSessionRecord(
                    id="ts-gh-1", org_id="org-gh-legacy", user_email=sub_gh,
                    issuer="urn:tesserak:connector", account_id="111122223333",
                    region="us-east-1", cluster_name="gh-eks", cluster_arn="arn",
                    image="ubuntu", pod_name="p", sa_name="s", crb_name="c",
                    created_at=1.0, last_activity=1.0, hard_deadline=100.0,
                ))

            # Non-sub or identical identity returns False
            self.assertFalse(org_context.reconcile_legacy_sub_identity(db, "plain-user", "dev@example.com"))
            self.assertFalse(org_context.reconcile_legacy_sub_identity(db, "dev@example.com", "dev@example.com"))

            changed = org_context.reconcile_legacy_sub_identity(db, "GitHub|123456", "Dev@Example.com")
            self.assertTrue(changed)
            # Repeat call hits memoized cache and returns False
            self.assertFalse(org_context.reconcile_legacy_sub_identity(db, "github|123456", "dev@example.com"))

            with db.session_scope() as session:
                org = session.get(OrganizationRecord, "org-gh-legacy")
                self.assertIsNotNone(org)
                self.assertEqual(org.created_by, "dev@example.com")
                self.assertTrue(org.slug.startswith("dev-personal"))
                mem = session.query(OrgMembershipRecord).filter_by(org_id="org-gh-legacy", user_email="dev@example.com").one()
                self.assertEqual(mem.invited_by, "dev@example.com")
                self.assertIsNone(session.query(OrgMembershipRecord).filter_by(org_id="org-gh-legacy", user_email=sub_gh).first())
                self.assertIsNone(session.get(UserRecord, sub_gh))
                migrated_user = session.get(UserRecord, "dev@example.com")
                self.assertIsNotNone(migrated_user)
                self.assertEqual(migrated_user.first_name, "Octo")

                conn_row = session.get(AwsConnectionRecord, "conn-gh-1")
                self.assertEqual(conn_row.user_email, "dev@example.com")
                self.assertEqual(db.decrypt_org_str("org-gh-legacy", conn_row.secret_key_enc), "gh-secret-val")
                self.assertEqual(session.get(ApprovalRecord, "apr-gh-1").requested_by, "dev@example.com")
                self.assertEqual(session.get(PipelineRecord, "pip-gh-1").triggered_by, "dev@example.com")

            with db.engine.connect() as conn:
                ts_email = conn.execute(
                    text("SELECT user_email FROM connector_terminal_sessions WHERE id='ts-gh-1'")
                ).scalar()
                self.assertEqual(ts_email, "dev@example.com")

            # 2. google-oauth2|998877 with user-edited custom slug -> preserves custom slug
            sub_ggl = "google-oauth2|998877"
            with db.session_scope() as session:
                session.add(OrganizationRecord(
                    id="org-ggl-custom",
                    slug="my-custom-workspace",
                    name="My Custom Workspace",
                    account_type="personal",
                    dek_enc=db.generate_wrapped_dek(),
                    created_by=sub_ggl,
                ))
                session.flush()
                session.add(OrgMembershipRecord(
                    org_id="org-ggl-custom", user_email=sub_ggl, base_role="owner", invited_by=sub_ggl
                ))

            self.assertTrue(org_context.reconcile_legacy_sub_identity(db, sub_ggl, "custom@example.com"))
            with db.session_scope() as session:
                custom_org = session.get(OrganizationRecord, "org-ggl-custom")
                self.assertEqual(custom_org.slug, "my-custom-workspace")
                self.assertEqual(custom_org.created_by, "custom@example.com")

            # 3. Custom slugs starting with sub_prefix (e.g. github-321-production or github-321-2024) are NOT overwritten
            sub_prefixed = "github|321"
            with db.session_scope() as session:
                session.add(OrganizationRecord(
                    id="org-gh-custom-prefix",
                    slug="github-321-production",
                    name="Production Personal",
                    account_type="personal",
                    dek_enc=db.generate_wrapped_dek(),
                    created_by=sub_prefixed,
                ))
                session.flush()
                session.add(OrgMembershipRecord(
                    org_id="org-gh-custom-prefix", user_email=sub_prefixed, base_role="owner", invited_by=sub_prefixed
                ))

            self.assertTrue(org_context.reconcile_legacy_sub_identity(db, sub_prefixed, "produser@example.com"))
            with db.session_scope() as session:
                pref_org = session.get(OrganizationRecord, "org-gh-custom-prefix")
                self.assertEqual(pref_org.slug, "github-321-production")
                self.assertEqual(pref_org.created_by, "produser@example.com")

            sub_numeric_custom = "github|654"
            with db.session_scope() as session:
                session.add(OrganizationRecord(
                    id="org-gh-custom-year",
                    slug="github-654-2024",
                    name="2024 Personal",
                    account_type="personal",
                    dek_enc=db.generate_wrapped_dek(),
                    created_by=sub_numeric_custom,
                ))
                session.flush()
                session.add(OrgMembershipRecord(
                    org_id="org-gh-custom-year", user_email=sub_numeric_custom, base_role="owner", invited_by=sub_numeric_custom
                ))

            self.assertTrue(org_context.reconcile_legacy_sub_identity(db, sub_numeric_custom, "yearuser@example.com"))
            with db.session_scope() as session:
                year_org = session.get(OrganizationRecord, "org-gh-custom-year")
                self.assertEqual(year_org.slug, "github-654-2024")
                self.assertEqual(year_org.created_by, "yearuser@example.com")

            tc._INITIALIZED_ENGINE_ID = None
            db.engine.dispose()

    def test_reconcile_legacy_sub_identity_case_b_merge_dek_reencryption_and_shared_org_dedup(self):
        org_context.clear_reconciled_sub_cache()
        self.addCleanup(org_context.clear_reconciled_sub_cache)

        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/reconcile_case_b.db")
            db.init_schema()
            with patch.object(tc, "get_db", return_value=db):
                tc._INITIALIZED_ENGINE_ID = None
                tc._ensure_tables()

            sub_id = "google-oauth2|1122334455"
            clean_email = "alice@acme.io"

            with db.session_scope() as session:
                src_org = OrganizationRecord(
                    id="org-src-personal",
                    slug="google-oauth2-1122334455",
                    name="Personal Workspace",
                    account_type="personal",
                    dek_enc=db.generate_wrapped_dek(),
                    created_by=sub_id,
                )
                dst_org = OrganizationRecord(
                    id="org-dst-personal",
                    slug="alice-personal",
                    name="Personal Workspace",
                    account_type="personal",
                    dek_enc=db.generate_wrapped_dek(),
                    created_by=clean_email,
                )
                shared_org = OrganizationRecord(
                    id="org-shared-team",
                    slug="acme-shared",
                    name="Acme Shared",
                    account_type="organization",
                    dek_enc=db.generate_wrapped_dek(),
                    created_by=sub_id,
                )
                session.add_all([src_org, dst_org, shared_org])
                session.flush()

                session.add_all([
                    OrgMembershipRecord(org_id="org-src-personal", user_email=sub_id, base_role="owner", invited_by=sub_id),
                    OrgMembershipRecord(org_id="org-dst-personal", user_email=clean_email, base_role="owner", invited_by=clean_email),
                    OrgMembershipRecord(org_id="org-shared-team", user_email=sub_id, base_role="owner", invited_by=sub_id),
                    OrgMembershipRecord(org_id="org-shared-team", user_email=clean_email, base_role="viewer", invited_by=sub_id),
                ])

                # Shared-org RBAC groups & policy bindings
                grp_dup = OrgGroupRecord(id="grp-dup", org_id="org-shared-team", name="shared-grp")
                grp_only = OrgGroupRecord(id="grp-only", org_id="org-shared-team", name="legacy-only-grp")
                grp_src = OrgGroupRecord(id="grp-src-p", org_id="org-src-personal", name="src-p-grp")
                pol_dup = OrgAccessPolicyRecord(id="pol-dup", org_id="org-shared-team", name="pol-dup", rules_json=[])
                pol_only = OrgAccessPolicyRecord(id="pol-only", org_id="org-shared-team", name="pol-only", rules_json=[])
                pol_src = OrgAccessPolicyRecord(id="pol-src-p", org_id="org-src-personal", name="src-p-pol", rules_json=[])
                session.add_all([grp_dup, grp_only, grp_src, pol_dup, pol_only, pol_src])
                session.flush()

                session.add_all([
                    OrgGroupMemberRecord(group_id="grp-dup", user_email=sub_id),
                    OrgGroupMemberRecord(group_id="grp-dup", user_email=clean_email),
                    OrgGroupMemberRecord(group_id="grp-only", user_email=sub_id),
                    OrgGroupMemberRecord(group_id="grp-src-p", user_email=sub_id),
                    OrgPolicyBindingRecord(id="b-dup-sub", org_id="org-shared-team", policy_id="pol-dup", subject_type="user", subject_id=sub_id),
                    OrgPolicyBindingRecord(id="b-dup-em", org_id="org-shared-team", policy_id="pol-dup", subject_type="user", subject_id=clean_email),
                    OrgPolicyBindingRecord(id="b-only-sub", org_id="org-shared-team", policy_id="pol-only", subject_type="user", subject_id=sub_id),
                    OrgPolicyBindingRecord(id="b-src-p", org_id="org-src-personal", policy_id="pol-src-p", subject_type="user", subject_id=sub_id),
                    OrgInviteRecord(
                        id="inv-shared-1", org_id="org-shared-team", email=sub_id, base_role="operator",
                        group_ids_json=[], token_hash="tok-hash-1", status="pending",
                        invited_by=sub_id, expires_at=datetime_future(),
                    ),
                    OrgInviteRecord(
                        id="inv-src-p", org_id="org-src-personal", email="teammate@acme.io", base_role="viewer",
                        group_ids_json=[], token_hash="tok-hash-2", status="pending",
                        invited_by=sub_id, expires_at=datetime_future(),
                    ),
                ])

                # Users (backfill empty fields on email_user)
                session.add_all([
                    UserRecord(
                        email=sub_id, first_name="Alice", last_name="Smith",
                        account_type="individual", organization="Personal Workspace",
                        auth_provider="google-oauth2", mobile_country_code="+44",
                        mobile_number="7700900123", avatar_url="https://img.example/alice.png",
                        created_at=100,
                    ),
                    UserRecord(
                        email=clean_email, first_name="", last_name="Existing",
                        account_type="individual", organization="Personal Workspace",
                        auth_provider="email", mobile_country_code="+1",
                        mobile_number="", avatar_url="", created_at=200,
                    ),
                ])

                # Tenant rows in target & source orgs (commit orgs first so DEKs are visible to get_org_fernet)
            src_fernet = db.get_org_fernet("org-src-personal")
            with db.session_scope() as session:
                session.add_all([
                    AwsConnectionRecord(
                        id="conn-dst-shared", org_id="org-dst-personal", user_email=clean_email,
                        account_name="Shared Dst", access_key="AKIASHARED",
                        secret_key_enc=db.encrypt_org_str("org-dst-personal", "target-wins-secret"),
                        region="us-east-1", type="aws", status="connected",
                        created_at="2026-01-01T00:00:00Z", last_updated="2026-01-01T00:00:00Z",
                    ),
                    AwsConnectionRecord(
                        id="conn-src-dup", org_id="org-src-personal", user_email=sub_id,
                        account_name="Shared Src Dup", access_key="AKIASHARED",
                        secret_key_enc=db.encrypt_org_str("org-src-personal", "dup-loses-secret"),
                        region="us-east-1", type="aws", status="connected",
                        created_at="2026-01-01T00:00:00Z", last_updated="2026-01-01T00:00:00Z",
                    ),
                    AwsConnectionRecord(
                        id="conn-src-uniq", org_id="org-src-personal", user_email=sub_id,
                        account_name="Legacy Unique", access_key="AKIALEGACYUNIQ",
                        secret_key_enc=db.encrypt_org_str("org-src-personal", "legacy-unique-secret"),
                        external_id_enc=db.encrypt_org_str("org-src-personal", "legacy-ext-id"),
                        auth_method="iam_role",
                        role_arn="arn:aws:iam::111122223333:role/TesserakRole",
                        region="us-west-2", type="aws", status="connected",
                        created_at="2026-01-01T00:00:00Z", last_updated="2026-01-01T00:00:00Z",
                    ),
                    AwsConnectionRecord(
                        id="conn-src-oidc", org_id="org-src-personal", user_email=sub_id,
                        account_name="Legacy OIDC", access_key="oidc:444455556666:abcd",
                        secret_key_enc="",
                        auth_method="oidc_role",
                        role_arn="arn:aws:iam::444455556666:role/TesserakRole-oidc",
                        account_id="444455556666",
                        region="us-east-1", type="aws", status="connected",
                        created_at="2026-01-01T00:00:00Z", last_updated="2026-01-01T00:00:00Z",
                    ),
                    ClusterStateRecord(
                        org_id="org-dst-personal", user_email=clean_email, cluster_name="shared-eks",
                        last_updated="2026-01-01T00:00:00Z", state_json={"owner": "dst"},
                    ),
                    ClusterStateRecord(
                        org_id="org-src-personal", user_email=sub_id, cluster_name="shared-eks",
                        last_updated="2026-01-01T00:00:00Z", state_json={"owner": "src"},
                    ),
                    ClusterStateRecord(
                        org_id="org-src-personal", user_email=sub_id, cluster_name="legacy-eks",
                        last_updated="2026-01-01T00:00:00Z", state_json={"owner": "src-uniq"},
                    ),
                    IntegrationRecord(
                        id="int-src-uniq", org_id="org-src-personal", user_email=sub_id,
                        name="Legacy GH", provider="github", category="scm",
                        last_checked_at="2026-01-01T00:00:00Z",
                        secret_payload_enc=db.encrypt_org_json("org-src-personal", {"token": "ghp_reencrypted"}),
                    ),
                    GuardrailRuleRecord(
                        org_id="org-dst-personal", id="gr-cost-ceiling", user_email=clean_email,
                        name="Target Ceiling", updated_at="2026-01-01T00:00:00Z",
                    ),
                    GuardrailRuleRecord(
                        org_id="org-src-personal", id="gr-cost-ceiling", user_email=sub_id,
                        name="Legacy Dup Ceiling", updated_at="2026-01-01T00:00:00Z",
                    ),
                    GuardrailRuleRecord(
                        org_id="org-src-personal", id="gr-legacy-only", user_email=sub_id,
                        name="Legacy Only Rule", updated_at="2026-01-01T00:00:00Z",
                    ),
                    PendingResourceRecord(
                        id="pend-src-uniq", org_id="org-src-personal", user_email=sub_id,
                        payload_json={"id": "pend-src-uniq"}, created_at="2026-01-01T00:00:00Z",
                    ),
                    ApprovalRecord(
                        id="apr-src-uniq", org_id="org-src-personal", user_email=sub_id,
                        resource_id="pend-src-uniq", resource_name="s3-leg", resource_kind="S3",
                        environment="staging", requested_by=sub_id, triggered_rule="gr-legacy-only",
                        reason="check", created_at="2026-01-01T00:00:00Z",
                    ),
                    PipelineRecord(
                        id="pip-src-uniq", org_id="org-src-personal", user_email=sub_id,
                        name="leg-pipe", repository_url="https://github.com/a/b.git",
                        target_cluster="legacy-eks", triggered_by=sub_id,
                        last_run_at="2026-01-01T00:00:00Z",
                    ),
                ])

            with db.session_scope() as session:
                session.add(tc.ConnectorSessionRecord(
                    id="ts-src-1", org_id="org-src-personal", user_email=sub_id,
                    issuer="urn:tesserak:connector", account_id="111122223333",
                    region="us-east-1", cluster_name="legacy-eks", cluster_arn="arn",
                    image="ubuntu", pod_name="p", sa_name="s", crb_name="c",
                    created_at=1.0, last_activity=1.0, hard_deadline=100.0,
                ))

            # Seed caches to verify invalidation
            connections._ACCOUNT_CONN_CACHE[(id(db.engine), "org-src-personal", "111122223333")] = (time.monotonic() + 30.0, MagicMock())
            connections._ACCOUNT_CONN_CACHE[(id(db.engine), "org-dst-personal", "111122223333")] = (time.monotonic() + 30.0, MagicMock())
            resources_service._DISCOVERY_CACHE["org-src-personal::us-east-1"] = (time.monotonic() + 30.0, {})
            resources_service._DISCOVERY_CACHE["org-dst-personal::us-east-1"] = (time.monotonic() + 30.0, {})

            changed = org_context.reconcile_legacy_sub_identity(db, sub_id, clean_email)
            self.assertTrue(changed)

            # Caches invalidated and source DEK evicted
            self.assertNotIn((id(db.engine), "org-src-personal", "111122223333"), connections._ACCOUNT_CONN_CACHE)
            self.assertNotIn((id(db.engine), "org-dst-personal", "111122223333"), connections._ACCOUNT_CONN_CACHE)
            self.assertNotIn("org-src-personal::us-east-1", resources_service._DISCOVERY_CACHE)
            self.assertNotIn("org-dst-personal::us-east-1", resources_service._DISCOVERY_CACHE)
            from db import _ORG_DEK_CACHE
            self.assertNotIn((id(db.engine), "org-src-personal"), _ORG_DEK_CACHE)

            with db.session_scope() as session:
                # Source personal org and its RBAC rows removed
                self.assertIsNone(session.get(OrganizationRecord, "org-src-personal"))
                self.assertEqual(session.query(OrgMembershipRecord).filter_by(org_id="org-src-personal").count(), 0)
                self.assertEqual(session.query(OrgGroupRecord).filter_by(org_id="org-src-personal").count(), 0)
                self.assertEqual(session.query(OrgAccessPolicyRecord).filter_by(org_id="org-src-personal").count(), 0)
                self.assertEqual(session.query(OrgInviteRecord).filter_by(org_id="org-src-personal").count(), 0)

                # AWS connections deduplicated and secrets re-encrypted under target DEK; oidc_role invalidated
                conns = {c.id: c for c in session.query(AwsConnectionRecord).filter_by(org_id="org-dst-personal").all()}
                self.assertEqual(set(conns.keys()), {"conn-dst-shared", "conn-src-uniq", "conn-src-oidc"})
                self.assertEqual(db.decrypt_org_str("org-dst-personal", conns["conn-dst-shared"].secret_key_enc), "target-wins-secret")
                self.assertEqual(conns["conn-src-uniq"].user_email, clean_email)
                self.assertEqual(conns["conn-src-uniq"].status, "connected")
                self.assertTrue(conns["conn-src-uniq"].secret_key_enc.startswith("enc:v2:"))
                self.assertEqual(db.decrypt_org_str("org-dst-personal", conns["conn-src-uniq"].secret_key_enc), "legacy-unique-secret")
                self.assertEqual(db.decrypt_org_str("org-dst-personal", conns["conn-src-uniq"].external_id_enc), "legacy-ext-id")
                self.assertEqual(conns["conn-src-oidc"].user_email, clean_email)
                self.assertEqual(conns["conn-src-oidc"].status, "needs_credentials")
                from cryptography.fernet import InvalidToken
                with self.assertRaises(InvalidToken):
                    src_fernet.decrypt(conns["conn-src-uniq"].secret_key_enc[len("enc:v2:"):].encode("ascii"))

                # Cluster states deduplicated
                cs_rows = {c.cluster_name: c for c in session.query(ClusterStateRecord).filter_by(org_id="org-dst-personal").all()}
                self.assertEqual(set(cs_rows.keys()), {"shared-eks", "legacy-eks"})
                self.assertEqual(cs_rows["shared-eks"].state_json, {"owner": "dst"})
                self.assertEqual(cs_rows["legacy-eks"].user_email, clean_email)

                # Integration migrated & re-encrypted under target DEK
                int_row = session.get(IntegrationRecord, "int-src-uniq")
                self.assertEqual(int_row.org_id, "org-dst-personal")
                self.assertEqual(int_row.user_email, clean_email)
                self.assertEqual(db.decrypt_org_json("org-dst-personal", int_row.secret_payload_enc), {"token": "ghp_reencrypted"})

                # Guardrails deduplicated
                gr_rows = {g.id: g for g in session.query(GuardrailRuleRecord).filter_by(org_id="org-dst-personal").all()}
                self.assertEqual(set(gr_rows.keys()), {"gr-cost-ceiling", "gr-legacy-only"})
                self.assertEqual(gr_rows["gr-cost-ceiling"].name, "Target Ceiling")
                self.assertEqual(gr_rows["gr-legacy-only"].user_email, clean_email)

                # Approvals, pending resources, pipelines migrated
                apr = session.get(ApprovalRecord, "apr-src-uniq")
                self.assertEqual(apr.org_id, "org-dst-personal")
                self.assertEqual(apr.user_email, clean_email)
                self.assertEqual(apr.requested_by, clean_email)
                self.assertEqual(session.get(PendingResourceRecord, "pend-src-uniq").org_id, "org-dst-personal")
                pip = session.get(PipelineRecord, "pip-src-uniq")
                self.assertEqual(pip.org_id, "org-dst-personal")
                self.assertEqual(pip.triggered_by, clean_email)

                # Shared-org membership upgraded from viewer -> owner & deduplicated
                shared_mems = session.query(OrgMembershipRecord).filter_by(org_id="org-shared-team").all()
                self.assertEqual(len(shared_mems), 1)
                self.assertEqual(shared_mems[0].user_email, clean_email)
                self.assertEqual(shared_mems[0].base_role, "owner")
                self.assertEqual(shared_mems[0].invited_by, clean_email)
                self.assertEqual(session.get(OrganizationRecord, "org-shared-team").created_by, clean_email)

                # Group memberships, policy bindings, invites deduplicated/re-keyed
                self.assertEqual(session.query(OrgGroupMemberRecord).filter_by(group_id="grp-dup").count(), 1)
                self.assertEqual(session.query(OrgGroupMemberRecord).filter_by(group_id="grp-only", user_email=clean_email).count(), 1)
                self.assertEqual(session.query(OrgPolicyBindingRecord).filter_by(org_id="org-shared-team", policy_id="pol-dup").count(), 1)
                self.assertEqual(session.query(OrgPolicyBindingRecord).filter_by(org_id="org-shared-team", policy_id="pol-only", subject_id=clean_email).count(), 1)
                inv = session.get(OrgInviteRecord, "inv-shared-1")
                self.assertEqual(inv.email, clean_email)
                self.assertEqual(inv.invited_by, clean_email)

                # UserRecord backfilled & legacy user deleted
                self.assertIsNone(session.get(UserRecord, sub_id))
                u = session.get(UserRecord, clean_email)
                self.assertEqual(u.first_name, "Alice")
                self.assertEqual(u.last_name, "Existing")
                self.assertEqual(u.avatar_url, "https://img.example/alice.png")
                self.assertEqual(u.mobile_number, "7700900123")
                self.assertEqual(u.mobile_country_code, "+44")

            with db.engine.connect() as conn:
                row = conn.execute(
                    text("SELECT org_id, user_email FROM connector_terminal_sessions WHERE id='ts-src-1'")
                ).one()
                self.assertEqual((row[0], row[1]), ("org-dst-personal", clean_email))

            tc._INITIALIZED_ENGINE_ID = None
            db.engine.dispose()

    def test_reconcile_legacy_sub_identity_does_not_touch_non_owner_personal_workspace(self):
        org_context.clear_reconciled_sub_cache()
        self.addCleanup(org_context.clear_reconciled_sub_cache)

        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/reconcile_non_owner.db")
            db.init_schema()
            legacy_sub = "github|40404"
            clean_email = "guest@acme.io"
            owner_email = "realowner@acme.io"

            with db.session_scope() as session:
                other_personal = OrganizationRecord(
                    id="org-other-personal",
                    slug="realowner-personal",
                    name="Real Owner Personal",
                    account_type="personal",
                    dek_enc=db.generate_wrapped_dek(),
                    created_by=owner_email,
                )
                own_personal = OrganizationRecord(
                    id="org-own-personal",
                    slug="guest-personal",
                    name="Guest Personal",
                    account_type="personal",
                    dek_enc=db.generate_wrapped_dek(),
                    created_by=clean_email,
                )
                session.add_all([other_personal, own_personal])
                session.flush()
                session.add_all([
                    OrgMembershipRecord(
                        org_id="org-other-personal",
                        user_email=owner_email,
                        base_role="owner",
                        invited_by=owner_email,
                    ),
                    # Non-owner membership for legacy_sub on someone else's personal workspace
                    OrgMembershipRecord(
                        org_id="org-other-personal",
                        user_email=legacy_sub,
                        base_role="viewer",
                        invited_by=owner_email,
                    ),
                    OrgMembershipRecord(
                        org_id="org-own-personal",
                        user_email=clean_email,
                        base_role="owner",
                        invited_by=clean_email,
                    ),
                ])

            changed = org_context.reconcile_legacy_sub_identity(db, legacy_sub, clean_email)
            self.assertTrue(changed)

            with db.session_scope() as session:
                # Other owner's personal workspace was NOT upgraded, reassigned, merged, or deleted
                preserved = session.get(OrganizationRecord, "org-other-personal")
                self.assertIsNotNone(preserved)
                self.assertEqual(preserved.created_by, owner_email)
                self.assertEqual(preserved.slug, "realowner-personal")

                # Own personal workspace intact
                self.assertIsNotNone(session.get(OrganizationRecord, "org-own-personal"))

                # Non-owner membership migrated cleanly to clean_email without privilege escalation
                migrated_mem = (
                    session.query(OrgMembershipRecord)
                    .filter_by(org_id="org-other-personal", user_email=clean_email)
                    .one()
                )
                self.assertEqual(migrated_mem.base_role, "viewer")
                self.assertIsNone(
                    session.query(OrgMembershipRecord)
                    .filter_by(org_id="org-other-personal", user_email=legacy_sub)
                    .first()
                )

            db.engine.dispose()

    def test_admin_reconcile_legacy_email_recovers_noreply_workspace(self):
        org_context.clear_reconciled_sub_cache()
        self.addCleanup(org_context.clear_reconciled_sub_cache)

        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/recover_noreply.db")
            db.init_schema()
            legacy_noreply = "octocat@users.noreply.github.com"
            verified_email = "octo.real@acme.io"
            raw_sub = "github|778899"

            with db.session_scope() as session:
                ensure_user_workspace(legacy_noreply, account_type="personal", db=db, session=session)

            # First admin recovery without raw_sub moves workspace
            self.assertTrue(
                org_context.admin_reconcile_legacy_email(
                    db, legacy_noreply, verified_email
                )
            )
            # Second admin recovery with raw_sub still persists the link despite memoized workspace recovery
            self.assertFalse(
                org_context.admin_reconcile_legacy_email(
                    db, legacy_noreply, verified_email, raw_sub=raw_sub
                )
            )
            with db.session_scope() as session:
                self.assertEqual(
                    session.query(OrgMembershipRecord).filter_by(user_email=legacy_noreply).count(),
                    0,
                )
                self.assertEqual(
                    session.query(OrgMembershipRecord).filter_by(user_email=verified_email).count(),
                    1,
                )
            self.assertEqual(org_context.lookup_linked_email_for_subject(db, raw_sub), verified_email)

            # A stale token for raw_sub claiming a different email cannot hijack/move an un-reconciled sub workspace
            with db.session_scope() as session:
                ensure_user_workspace(raw_sub, account_type="personal", db=db, session=session)
            self.assertFalse(
                org_context.reconcile_legacy_sub_identity(
                    db, raw_sub, "stale-hijack@acme.io", verified_at=100.0
                )
            )
            with db.session_scope() as session:
                self.assertEqual(
                    session.query(OrgMembershipRecord).filter_by(user_email="stale-hijack@acme.io").count(),
                    0,
                )
            self.assertEqual(org_context.lookup_linked_email_for_subject(db, raw_sub), verified_email)
            db.engine.dispose()

    def test_reconcile_legacy_sub_identity_concurrency_and_resolve_caller_email_resilience(self):
        from concurrent.futures import ThreadPoolExecutor
        from sqlalchemy.exc import OperationalError
        from starlette.requests import Request

        org_context.clear_reconciled_sub_cache()
        self.addCleanup(org_context.clear_reconciled_sub_cache)

        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/reconcile_conc.db")
            db.init_schema()
            with db.session_scope() as session:
                ensure_user_workspace("github|777", account_type="personal", db=db, session=session)
                ensure_user_workspace("github|888", account_type="personal", db=db, session=session)

            # Concurrent callers for the same identity serialize cleanly; only one mutates
            with ThreadPoolExecutor(max_workers=6) as pool:
                futures = [
                    pool.submit(org_context.reconcile_legacy_sub_identity, db, "github|777", "multi@acme.io")
                    for _ in range(6)
                ]
                results = [f.result() for f in futures]
            self.assertEqual(sum(1 for r in results if r), 1)
            self.assertEqual(len(results), 6)

            # resolve_caller_email resilience when DB is unavailable (RuntimeError or SQLAlchemyError)
            async def fake_auth0(_req):
                return {"email": "octo@acme.io", "sub": "github|888", "exp": 9999999999, "iss": "https://acme.auth0.com/"}

            req = Request({
                "type": "http",
                "method": "GET",
                "path": "/api/orgs",
                "headers": [(b"authorization", b"Bearer header.payload.sig")],
            })

            with patch.object(auth, "_require_auth_dependency", fake_auth0):
                with patch.object(org_context, "get_db", side_effect=RuntimeError("no db configured")):
                    self.assertEqual(asyncio.run(org_context.resolve_caller_email(req)), "octo@acme.io")
                self.assertEqual(len(org_context._RECONCILED_SUB_IDENTITIES), 1)

                broken_db = MagicMock()
                broken_db.database_url = f"sqlite:///{tmp}/reconcile_conc.db"
                broken_db.engine = db.engine
                broken_db.session_scope.side_effect = OperationalError("stmt", {}, Exception("db down"))
                with patch.object(org_context, "get_db", return_value=broken_db):
                    self.assertEqual(asyncio.run(org_context.resolve_caller_email(req)), "octo@acme.io")

                # Once DB recovers, reconciliation runs and upgrades github|888 -> octo@acme.io
                with patch.object(org_context, "get_db", return_value=db):
                    self.assertEqual(asyncio.run(org_context.resolve_caller_email(req)), "octo@acme.io")

            with db.session_scope() as session:
                self.assertEqual(
                    session.query(OrgMembershipRecord).filter_by(user_email="octo@acme.io").count(),
                    1,
                )
                self.assertEqual(
                    session.query(OrgMembershipRecord).filter_by(user_email="github|888").count(),
                    0,
                )

            db.engine.dispose()

    def test_default_workspace_persistence_resolution_deletion_and_sub_reconciliation(self):
        from starlette.requests import Request

        org_context.clear_reconciled_sub_cache()
        self.addCleanup(org_context.clear_reconciled_sub_cache)

        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/default_org.db")
            db.init_schema()

            app = FastAPI()
            app.include_router(org_context.router)
            client = TestClient(app)

            with patch.object(org_context, "get_db", return_value=db), \
                 patch.object(ca, "get_db", return_value=db), \
                 patch.object(auth, "_require_auth_dependency", None):

                # 1. SSO user without a UserRecord yet creates orgs and sets second org as default
                sso_hdr = {"X-User-Email": "sso-user@acme.io"}
                initial = client.get("/api/orgs", headers=sso_hdr)
                self.assertEqual(initial.status_code, 200)
                personal_id = initial.json()["orgs"][0]["id"]
                self.assertEqual(initial.json()["defaultOrgId"], personal_id)
                self.assertTrue(initial.json()["orgs"][0]["isDefault"])

                team_res = client.post(
                    "/api/orgs",
                    headers=sso_hdr,
                    json={"name": "Acme Prod", "slug": "acme-prod", "accountType": "organization"},
                )
                self.assertEqual(team_res.status_code, 201)
                team_id = team_res.json()["id"]

                # Non-member PUT /api/orgs/{org_id}/default -> 403
                outsider_res = client.put(
                    f"/api/orgs/{team_id}/default",
                    headers={"X-User-Email": "outsider@other.io"},
                )
                self.assertEqual(outsider_res.status_code, 403)

                # Set Acme Prod as default -> upserts UserRecord.default_org_id & marks isDefault=True
                set_def = client.put(f"/api/orgs/{team_id}/default", headers=sso_hdr)
                self.assertEqual(set_def.status_code, 200, set_def.text)
                self.assertEqual(set_def.json()["defaultOrgId"], team_id)
                self.assertTrue(set_def.json()["org"]["isDefault"])
                self.assertEqual(set_def.json()["org"]["id"], team_id)

                # GET /api/orgs without X-Org-Id returns defaultOrgId and activeOrgId == team_id
                after_list = client.get("/api/orgs", headers=sso_hdr)
                self.assertEqual(after_list.status_code, 200)
                body = after_list.json()
                self.assertEqual(body["defaultOrgId"], team_id)
                self.assertEqual(body["activeOrgId"], team_id)
                flags = {o["id"]: o["isDefault"] for o in body["orgs"]}
                self.assertEqual(flags, {personal_id: False, team_id: True})

                # resolve_tenant_context and _resolve_connector_org_id without X-Org-Id pick team_id
                req_no_hdr = Request({"type": "http", "method": "GET", "path": "/api/overview", "headers": [(b"x-user-email", b"sso-user@acme.io")]})
                tenant = asyncio.run(org_context.resolve_tenant_context(req_no_hdr, db=db))
                self.assertEqual(tenant.org_id, team_id)
                conn_org_id = asyncio.run(ca._resolve_connector_org_id(req_no_hdr, "sso-user@acme.io"))
                self.assertEqual(conn_org_id, team_id)

                # Deleting the default org clears UserRecord.default_org_id and falls back to personal_id
                del_res = client.delete(f"/api/orgs/{team_id}", headers=sso_hdr)
                self.assertEqual(del_res.status_code, 200)
                with db.session_scope() as session:
                    user_row = session.get(UserRecord, "sso-user@acme.io")
                    self.assertIsNotNone(user_row)
                    self.assertIsNone(user_row.default_org_id)

                fallback_list = client.get("/api/orgs", headers=sso_hdr)
                self.assertEqual(fallback_list.json()["defaultOrgId"], personal_id)
                self.assertEqual(fallback_list.json()["activeOrgId"], personal_id)
                self.assertTrue(fallback_list.json()["orgs"][0]["isDefault"])
                fallback_tenant = asyncio.run(org_context.resolve_tenant_context(req_no_hdr, db=db))
                self.assertEqual(fallback_tenant.org_id, personal_id)

                # 2. reconcile_legacy_sub_identity preserves/remaps default_org_id across Case B merge and UserRecord migration
                sub_id = "github|445566"
                target_email = "merged@acme.io"
                with db.session_scope() as session:
                    src_org = OrganizationRecord(
                        id="org-def-src",
                        slug="github-445566",
                        name="Legacy Personal",
                        account_type="personal",
                        dek_enc=db.generate_wrapped_dek(),
                        created_by=sub_id,
                    )
                    dst_org = OrganizationRecord(
                        id="org-def-dst",
                        slug="merged-personal",
                        name="Email Personal",
                        account_type="personal",
                        dek_enc=db.generate_wrapped_dek(),
                        created_by=target_email,
                    )
                    session.add_all([src_org, dst_org])
                    session.flush()
                    session.add_all([
                        OrgMembershipRecord(org_id="org-def-src", user_email=sub_id, base_role="owner", invited_by=sub_id),
                        OrgMembershipRecord(org_id="org-def-dst", user_email=target_email, base_role="owner", invited_by=target_email),
                        UserRecord(
                            email=sub_id,
                            account_type="individual",
                            organization="Legacy Personal",
                            auth_provider="github",
                            default_org_id="org-def-src",
                            created_at=100,
                        ),
                    ])

                self.assertTrue(org_context.reconcile_legacy_sub_identity(db, sub_id, target_email))
                with db.session_scope() as session:
                    migrated = session.get(UserRecord, target_email)
                    self.assertIsNotNone(migrated)
                    self.assertEqual(migrated.default_org_id, "org-def-dst")

                # Case A preserves default_org_id when migrating legacy UserRecord without merging personal workspace
                sub_case_a = "google-oauth2|991122"
                case_a_email = "casea@acme.io"
                with db.session_scope() as session:
                    ca_personal = OrganizationRecord(
                        id="org-ca-personal",
                        slug="google-oauth2-991122",
                        name="CA Personal",
                        account_type="personal",
                        dek_enc=db.generate_wrapped_dek(),
                        created_by=sub_case_a,
                    )
                    ca_team = OrganizationRecord(
                        id="org-ca-team",
                        slug="ca-team",
                        name="CA Team",
                        account_type="organization",
                        dek_enc=db.generate_wrapped_dek(),
                        created_by=sub_case_a,
                    )
                    session.add_all([ca_personal, ca_team])
                    session.flush()
                    session.add_all([
                        OrgMembershipRecord(org_id="org-ca-personal", user_email=sub_case_a, base_role="owner", invited_by=sub_case_a),
                        OrgMembershipRecord(org_id="org-ca-team", user_email=sub_case_a, base_role="owner", invited_by=sub_case_a),
                        UserRecord(
                            email=sub_case_a,
                            account_type="individual",
                            organization="CA Personal",
                            auth_provider="google-oauth2",
                            default_org_id="org-ca-team",
                            created_at=100,
                        ),
                    ])

                self.assertTrue(org_context.reconcile_legacy_sub_identity(db, sub_case_a, case_a_email))
                with db.session_scope() as session:
                    migrated_a = session.get(UserRecord, case_a_email)
                    self.assertIsNotNone(migrated_a)
                    self.assertEqual(migrated_a.default_org_id, "org-ca-team")

            db.engine.dispose()


def datetime_future():
    from datetime import datetime, timedelta, timezone
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=7)


if __name__ == "__main__":
    unittest.main()
